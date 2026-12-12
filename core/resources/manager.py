"""Process-local memory admission and pressure management.

Memory reservations are independent of Upload Manager disk leases. The manager
uses a conservative estimate of headroom from system availability, process RSS,
and its own outstanding reservations. It never treats RSS minus reservations as
available RAM and never terminates work that already owns a reservation.
"""
from __future__ import annotations

import asyncio
import ctypes
import os
import threading
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from time import monotonic
from typing import Any, AsyncIterator, Callable

MIB = 1024 * 1024
GIB = 1024 * MIB


class MemoryPressure(str, Enum):
    NORMAL = "NORMAL"
    ELEVATED = "ELEVATED"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


class ReservationState(str, Enum):
    WAITING = "WAITING"
    RESERVED = "RESERVED"
    RELEASED = "RELEASED"
    CANCELLED = "CANCELLED"


@dataclass(slots=True)
class ResourceManagerConfig:
    """Runtime-tunable memory budget; environment values override safe defaults."""

    budget_bytes: int = 512 * MIB
    emergency_headroom_bytes: int = 256 * MIB
    minimum_available_bytes: int = 96 * MIB
    elevated_available_bytes: int = 512 * MIB
    high_available_bytes: int = 320 * MIB
    critical_available_bytes: int = 192 * MIB
    elevated_process_rss_bytes: int = 384 * MIB
    high_process_rss_bytes: int = 448 * MIB
    critical_process_rss_bytes: int = 512 * MIB
    sample_interval_seconds: float = 2.0
    max_waiters: int = 4096
    continuation_min_available_bytes: int = 64 * MIB
    torrent_session_reservation_bytes: int = 32 * MIB

    def __post_init__(self) -> None:
        positive = {
            "budget_bytes": self.budget_bytes,
            "emergency_headroom_bytes": self.emergency_headroom_bytes,
            "minimum_available_bytes": self.minimum_available_bytes,
            "elevated_available_bytes": self.elevated_available_bytes,
            "high_available_bytes": self.high_available_bytes,
            "critical_available_bytes": self.critical_available_bytes,
            "elevated_process_rss_bytes": self.elevated_process_rss_bytes,
            "high_process_rss_bytes": self.high_process_rss_bytes,
            "critical_process_rss_bytes": self.critical_process_rss_bytes,
            "continuation_min_available_bytes": self.continuation_min_available_bytes,
            "torrent_session_reservation_bytes": self.torrent_session_reservation_bytes,
            "max_waiters": self.max_waiters,
        }
        invalid = [name for name, value in positive.items() if value <= 0]
        if invalid:
            raise ValueError(f"Resource Manager values must be positive: {', '.join(invalid)}")
        if self.sample_interval_seconds < 1.0:
            raise ValueError("sample_interval_seconds must be >= 1")
        if not (self.critical_available_bytes < self.high_available_bytes < self.elevated_available_bytes):
            raise ValueError("Available-memory pressure thresholds must satisfy CRITICAL < HIGH < ELEVATED")
        if not (self.elevated_process_rss_bytes < self.high_process_rss_bytes < self.critical_process_rss_bytes):
            raise ValueError("Process RSS thresholds must satisfy ELEVATED < HIGH < CRITICAL")
        if self.emergency_headroom_bytes < 200 * MIB:
            raise ValueError("emergency_headroom_bytes must be at least 200 MiB for the low-memory deployment profile")
        if self.minimum_available_bytes < 64 * MIB:
            raise ValueError("minimum_available_bytes must be at least 64 MiB")
        if self.continuation_min_available_bytes < 32 * MIB:
            raise ValueError("continuation_min_available_bytes must be at least 32 MiB")

    @classmethod
    def from_environment(cls) -> ResourceManagerConfig:
        def integer(name: str, default: int, *, minimum: int = 1) -> int:
            raw = os.environ.get(name)
            if raw is None or not raw.strip():
                return default
            value = int(raw)
            if value < minimum:
                raise ValueError(f"{name} must be >= {minimum}")
            return value

        return cls(
            budget_bytes=integer("STORELIMITLESS_MEMORY_BUDGET_MIB", 512) * MIB,
            emergency_headroom_bytes=integer("STORELIMITLESS_MEMORY_EMERGENCY_MIB", 256) * MIB,
            minimum_available_bytes=integer("STORELIMITLESS_MEMORY_MIN_AVAILABLE_MIB", 96) * MIB,
            elevated_available_bytes=integer("STORELIMITLESS_MEMORY_ELEVATED_MIB", 512) * MIB,
            high_available_bytes=integer("STORELIMITLESS_MEMORY_HIGH_MIB", 320) * MIB,
            critical_available_bytes=integer("STORELIMITLESS_MEMORY_CRITICAL_MIB", 192) * MIB,
            elevated_process_rss_bytes=integer("STORELIMITLESS_MEMORY_ELEVATED_RSS_MIB", 384) * MIB,
            high_process_rss_bytes=integer("STORELIMITLESS_MEMORY_HIGH_RSS_MIB", 448) * MIB,
            critical_process_rss_bytes=integer("STORELIMITLESS_MEMORY_CRITICAL_RSS_MIB", 512) * MIB,
            sample_interval_seconds=max(1.0, float(os.environ.get("STORELIMITLESS_MEMORY_SAMPLE_SECONDS", "2"))),
            max_waiters=integer("STORELIMITLESS_MEMORY_MAX_WAITERS", 4096),
            continuation_min_available_bytes=integer("STORELIMITLESS_MEMORY_CONTINUATION_MIN_MIB", 64) * MIB,
            torrent_session_reservation_bytes=integer("STORELIMITLESS_TORRENT_SESSION_MEMORY_MIB", 32) * MIB,
        )


@dataclass(slots=True)
class MemoryReservation:
    operation_id: str
    category: str
    estimated_bytes: int
    created_at: float = field(default_factory=monotonic)
    created_at_utc: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    priority: int = 50
    state: ReservationState = ReservationState.WAITING
    observed_bytes: int = 0
    reserved_bytes: int = 0
    released: bool = False
    cancelled: bool = False
    granted_at: float | None = None
    continuation: bool = False


class MemoryPressureError(RuntimeError):
    """Raised when a new reservation cannot safely fit or is invalid."""


def _read_meminfo() -> dict[str, int]:
    values: dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            key, _, raw = line.partition(":")
            if key in {"MemAvailable", "MemTotal", "SwapFree"}:
                fields = raw.split()
                if fields:
                    values[key] = int(fields[0]) * 1024
    except (OSError, ValueError):
        pass
    return values


def _read_cgroup_available() -> int | None:
    """Return cgroup memory.max-current headroom when running in a bounded cgroup."""
    candidates = (
        (Path("/sys/fs/cgroup/memory.max"), Path("/sys/fs/cgroup/memory.current")),
        (Path("/sys/fs/cgroup/memory/memory.limit_in_bytes"), Path("/sys/fs/cgroup/memory/memory.usage_in_bytes")),
    )
    for limit_path, current_path in candidates:
        try:
            limit_text = limit_path.read_text(encoding="ascii").strip()
            current = int(current_path.read_text(encoding="ascii").strip())
            if limit_text == "max":
                continue
            limit = int(limit_text)
            if 0 < limit < (1 << 60):
                return max(0, limit - current)
        except (OSError, ValueError):
            continue
    return None


def _read_process_rss() -> int | None:
    try:
        for line in Path("/proc/self/status").read_text(encoding="ascii").splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def _read_windows_memory() -> dict[str, int | None]:
    """Read system availability and backend working set through Win32 APIs."""
    if os.name != "nt":
        return {}
    try:
        from ctypes import wintypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = MEMORYSTATUSEX()
        status.dwLength = ctypes.sizeof(status)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return {}
        result: dict[str, int | None] = {
            "system_available_bytes": int(status.ullAvailPhys),
            "system_total_bytes": int(status.ullTotalPhys),
            "process_rss_bytes": None,
        }

        class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
                ("PrivateUsage", ctypes.c_size_t),
            ]

        counters = PROCESS_MEMORY_COUNTERS_EX()
        counters.cb = ctypes.sizeof(counters)
        process = ctypes.windll.kernel32.GetCurrentProcess()
        if ctypes.windll.psapi.GetProcessMemoryInfo(process, ctypes.byref(counters), counters.cb):
            result["process_rss_bytes"] = int(counters.WorkingSetSize)
        return result
    except (AttributeError, OSError, TypeError, ValueError):
        return {}


def _read_psutil_memory() -> dict[str, int | None]:
    """Optional cross-platform fallback; psutil is never a required dependency."""
    try:
        import psutil
        virtual = psutil.virtual_memory()
        rss = psutil.Process(os.getpid()).memory_info().rss
        return {
            "system_available_bytes": int(virtual.available),
            "system_total_bytes": int(virtual.total),
            "process_rss_bytes": int(rss),
        }
    except Exception:
        return {}


def read_memory_environment() -> dict[str, int | None]:
    """Read current system/cgroup/process headroom with platform fallbacks."""
    meminfo = _read_meminfo()
    system_available = meminfo.get("MemAvailable")
    system_total = meminfo.get("MemTotal")
    cgroup_available = _read_cgroup_available()
    process_rss = _read_process_rss()
    if system_available is None or process_rss is None:
        fallback = _read_windows_memory() if os.name == "nt" else {}
        system_available = system_available if system_available is not None else fallback.get("system_available_bytes")
        system_total = system_total if system_total is not None else fallback.get("system_total_bytes")
        process_rss = process_rss if process_rss is not None else fallback.get("process_rss_bytes")
    if system_available is None or process_rss is None:
        fallback = _read_psutil_memory()
        system_available = system_available if system_available is not None else fallback.get("system_available_bytes")
        system_total = system_total if system_total is not None else fallback.get("system_total_bytes")
        process_rss = process_rss if process_rss is not None else fallback.get("process_rss_bytes")
    limits = [v for v in (system_available, cgroup_available) if v is not None]
    return {
        "system_available_bytes": system_available,
        "cgroup_available_bytes": cgroup_available,
        "effective_available_bytes": min(limits) if limits else None,
        "process_rss_bytes": process_rss,
        "system_total_bytes": system_total,
    }


class MemoryResourceManager:
    """Priority-aware, cancellation-safe global memory reservation manager."""

    def __init__(
        self,
        config: ResourceManagerConfig | None = None,
        *,
        memory_reader: Callable[[], dict[str, int | None]] = read_memory_environment,
    ) -> None:
        self.config = config or ResourceManagerConfig.from_environment()
        self._memory_reader = memory_reader
        self._condition = asyncio.Condition()
        self._reservations: dict[str, MemoryReservation] = {}
        self._waiters: dict[int, list[MemoryReservation]] = {}
        self._reserved_bytes = 0
        # Remaining reserved bytes not yet reflected in process/system samples.
        # Maintain this aggregate incrementally instead of scanning every active
        # reservation and allocating a generator/list on each admission attempt.
        self._future_reserved_bytes = 0
        self._sample_cache: dict[str, int | None] = {}
        self._sampled_at = 0.0
        self._pressure = MemoryPressure.NORMAL
        self._closed = False
        self._monitor_task: asyncio.Task[None] | None = None

    @property
    def pressure(self) -> MemoryPressure:
        self._refresh_pressure()
        return self._pressure

    @property
    def reserved_bytes(self) -> int:
        return self._reserved_bytes

    def _environment(self, *, force: bool = False) -> dict[str, int | None]:
        now = monotonic()
        if force or now - self._sampled_at >= self.config.sample_interval_seconds or not self._sample_cache:
            try:
                self._sample_cache = self._memory_reader()
            except Exception:
                self._sample_cache = {}
            self._sampled_at = now
        return self._sample_cache

    def _refresh_pressure(self, *, force: bool = False) -> None:
        env = self._environment(force=force)
        available = env.get("effective_available_bytes")
        rss = env.get("process_rss_bytes")
        if available is not None and available <= self.config.critical_available_bytes:
            pressure = MemoryPressure.CRITICAL
        elif rss is not None and rss >= self.config.critical_process_rss_bytes:
            pressure = MemoryPressure.CRITICAL
        elif available is not None and available <= self.config.high_available_bytes:
            pressure = MemoryPressure.HIGH
        elif rss is not None and rss >= self.config.high_process_rss_bytes:
            pressure = MemoryPressure.HIGH
        elif available is not None and available <= self.config.elevated_available_bytes:
            pressure = MemoryPressure.ELEVATED
        elif rss is not None and rss >= self.config.elevated_process_rss_bytes:
            pressure = MemoryPressure.ELEVATED
        else:
            pressure = MemoryPressure.NORMAL
        self._pressure = pressure

    def _can_admit(self, amount: int, priority: int = 50, *, continuation: bool = False) -> bool:
        if self._closed or amount <= 0 or amount > self.config.budget_bytes:
            return False
        # Respect the configured sample interval. The monitor and explicit
        # memory-change notifications refresh OS metrics; avoid repeated /proc
        # and cgroup reads for every waiter retry.
        self._refresh_pressure()
        if self._pressure is MemoryPressure.CRITICAL and not (continuation and priority >= 80):
            return False
        if self._pressure is MemoryPressure.HIGH and priority < 80:
            return False
        if self._pressure is MemoryPressure.ELEVATED and priority < 40:
            return False
        if self._reserved_bytes + amount > self.config.budget_bytes:
            return False

        env = self._environment()
        available = env.get("effective_available_bytes")
        rss = env.get("process_rss_bytes")
        # Reservations remain counted against the app budget above. For host
        # headroom/RSS, subtract only the not-yet-observed portion: observed
        # bytes are already represented by current process/system memory and
        # must not be counted a second time.
        future_reserved = self._future_reserved_bytes
        # Priority gates apply in ELEVATED/HIGH without waiving the minimum
        # free-memory floor. CRITICAL rejects new non-continuation work above;
        # admitted continuations keep their stricter dedicated headroom floor.
        safe_headroom = (
            max(self.config.minimum_available_bytes, self.config.continuation_min_available_bytes)
            if continuation else self.config.minimum_available_bytes
        )
        process_ceiling = min(
            self.config.critical_process_rss_bytes,
            self.config.budget_bytes + self.config.emergency_headroom_bytes,
        )
        # Unknown host memory is not treated as unlimited. At least one of
        # system/cgroup headroom or process RSS must be measurable.
        if available is None and rss is None:
            return False
        if available is not None and available - future_reserved - amount < safe_headroom:
            return False
        if rss is not None and rss + future_reserved + amount > process_ceiling:
            return False
        return True

    def _next_waiter(self) -> MemoryReservation | None:
        candidates = [item for group in self._waiters.values() for item in group if item.state is ReservationState.WAITING]
        return min(candidates, key=lambda item: (-item.priority, item.created_at), default=None)

    async def reserve(
        self,
        amount: int,
        *,
        category: str,
        operation_id: str | None = None,
        priority: int = 50,
        timeout: float | None = None,
        continuation: bool = False,
    ) -> MemoryReservation:
        if not category or len(category) > 80:
            raise ValueError("A non-empty resource category (max 80 chars) is required")
        if amount <= 0 or amount > self.config.budget_bytes:
            raise MemoryPressureError("Requested memory reservation exceeds the configured budget")
        reservation = MemoryReservation(
            operation_id=operation_id or uuid.uuid4().hex,
            category=category,
            estimated_bytes=amount,
            priority=int(priority),
            continuation=bool(continuation),
        )

        async def wait_for_admission() -> MemoryReservation:
            async with self._condition:
                while True:
                    if self._closed:
                        raise MemoryPressureError("Resource Manager is shutting down")
                    if self._next_waiter() is reservation and self._can_admit(
                        amount, reservation.priority, continuation=reservation.continuation,
                    ):
                        self._remove_waiter(reservation)
                        self._reserved_bytes += amount
                        self._future_reserved_bytes += amount
                        reservation.reserved_bytes = amount
                        reservation.state = ReservationState.RESERVED
                        reservation.granted_at = monotonic()
                        self._condition.notify_all()
                        return reservation
                    await self._condition.wait()

        try:
            async with self._condition:
                if self._closed:
                    raise MemoryPressureError("Resource Manager is shutting down")
                if reservation.operation_id in self._reservations:
                    raise ValueError("Memory reservation operation_id already exists")
                if sum(len(items) for items in self._waiters.values()) >= self.config.max_waiters:
                    raise MemoryPressureError("Resource Manager wait queue is full")
                self._reservations[reservation.operation_id] = reservation
                self._waiters.setdefault(reservation.priority, []).append(reservation)
                self._condition.notify_all()

            if timeout is None:
                return await wait_for_admission()
            return await asyncio.wait_for(wait_for_admission(), timeout=max(0.0, timeout))
        except BaseException:
            async with self._condition:
                reservation.cancelled = True
                if reservation.state is ReservationState.RESERVED:
                    reservation_future = max(
                        0, reservation.reserved_bytes - min(
                            reservation.observed_bytes, reservation.reserved_bytes,
                        ),
                    )
                    self._future_reserved_bytes = max(
                        0, self._future_reserved_bytes - reservation_future,
                    )
                    self._reserved_bytes = max(0, self._reserved_bytes - reservation.reserved_bytes)
                    reservation.reserved_bytes = 0
                    reservation.released = True
                reservation.state = ReservationState.CANCELLED
                self._remove_waiter(reservation)
                if self._reservations.get(reservation.operation_id) is reservation:
                    self._reservations.pop(reservation.operation_id, None)
                self._condition.notify_all()
            raise
    def _remove_waiter(self, reservation: MemoryReservation) -> None:
        group = self._waiters.get(reservation.priority)
        if group is not None:
            try:
                group.remove(reservation)
            except ValueError:
                pass
            if not group:
                self._waiters.pop(reservation.priority, None)

    async def grow(self, reservation: MemoryReservation, amount: int) -> None:
        if amount <= 0:
            raise ValueError("Reservation growth must be positive")
        waiter_id = f"{reservation.operation_id}:grow:{uuid.uuid4().hex}"
        waiter = MemoryReservation(
            operation_id=waiter_id, category=reservation.category,
            estimated_bytes=amount, priority=reservation.priority,
            continuation=reservation.continuation,
        )
        async with self._condition:
            self._assert_active(reservation)
            target = reservation.reserved_bytes + amount
            if target > self.config.budget_bytes:
                raise MemoryPressureError("Grown memory reservation exceeds the configured budget")
            if sum(len(items) for items in self._waiters.values()) >= self.config.max_waiters:
                raise MemoryPressureError("Resource Manager wait queue is full")
            self._reservations[waiter_id] = waiter
            self._waiters.setdefault(waiter.priority, []).append(waiter)
            self._condition.notify_all()
        try:
            while True:
                async with self._condition:
                    self._assert_active(reservation)
                    if self._closed:
                        raise MemoryPressureError("Resource Manager is shutting down")
                    if self._next_waiter() is waiter and self._can_admit(
                        amount, waiter.priority, continuation=reservation.continuation,
                    ):
                        self._remove_waiter(waiter)
                        self._reservations.pop(waiter_id, None)
                        self._reserved_bytes += amount
                        previous_future = max(
                            0, reservation.reserved_bytes - min(
                                reservation.observed_bytes, reservation.reserved_bytes,
                            ),
                        )
                        reservation.estimated_bytes += amount
                        reservation.reserved_bytes = target
                        current_future = max(
                            0, target - min(reservation.observed_bytes, target),
                        )
                        self._future_reserved_bytes = max(
                            0, self._future_reserved_bytes + current_future - previous_future,
                        )
                        self._condition.notify_all()
                        return
                    await self._condition.wait()
        except BaseException:
            async with self._condition:
                waiter.cancelled = True
                waiter.state = ReservationState.CANCELLED
                self._remove_waiter(waiter)
                self._reservations.pop(waiter_id, None)
                self._condition.notify_all()
            raise
    async def observe(self, reservation: MemoryReservation, amount: int) -> None:
        if amount < 0:
            raise ValueError("Observed bytes cannot be negative")
        async with self._condition:
            self._assert_active(reservation)
            previous_future = max(
                0, reservation.reserved_bytes - min(
                    reservation.observed_bytes, reservation.reserved_bytes,
                ),
            )
            reservation.observed_bytes = amount
            current_future = max(
                0, reservation.reserved_bytes - min(amount, reservation.reserved_bytes),
            )
            self._future_reserved_bytes = max(
                0, self._future_reserved_bytes + current_future - previous_future,
            )

    def _assert_active(self, reservation: MemoryReservation) -> None:
        current = self._reservations.get(reservation.operation_id)
        if current is not reservation or reservation.released or reservation.state is not ReservationState.RESERVED:
            raise RuntimeError("Memory reservation is not active")

    async def release(
        self,
        reservation: MemoryReservation,
        *,
        cancelled: bool = False,
        actual_bytes: int | None = None,
    ) -> None:
        async with self._condition:
            if reservation.released:
                return
            self._assert_active(reservation)
            if actual_bytes is not None:
                reservation.observed_bytes = max(0, int(actual_bytes))
            reservation_future = max(
                0, reservation.reserved_bytes - min(
                    reservation.observed_bytes, reservation.reserved_bytes,
                ),
            )
            self._future_reserved_bytes = max(
                0, self._future_reserved_bytes - reservation_future,
            )
            self._reserved_bytes = max(0, self._reserved_bytes - reservation.reserved_bytes)
            reservation.reserved_bytes = 0
            reservation.released = True
            reservation.cancelled = bool(cancelled)
            reservation.state = ReservationState.CANCELLED if cancelled else ReservationState.RELEASED
            self._reservations.pop(reservation.operation_id, None)
            self._condition.notify_all()

    @asynccontextmanager
    async def reservation(
        self,
        amount: int,
        *,
        category: str,
        operation_id: str | None = None,
        priority: int = 50,
        timeout: float | None = None,
        continuation: bool = False,
    ) -> AsyncIterator[MemoryReservation]:
        item = await self.reserve(
            amount, category=category, operation_id=operation_id, priority=priority,
            timeout=timeout, continuation=continuation,
        )
        try:
            yield item
        except asyncio.CancelledError:
            await asyncio.shield(self.release(item, cancelled=True))
            raise
        except BaseException:
            await asyncio.shield(self.release(item))
            raise
        else:
            await asyncio.shield(self.release(item))

    async def snapshot(self) -> dict[str, Any]:
        async with self._condition:
            self._refresh_pressure()
            return {
                "pressure": self._pressure.value,
                "budget_bytes": self.config.budget_bytes,
                "emergency_headroom_bytes": self.config.emergency_headroom_bytes,
                "continuation_min_available_bytes": self.config.continuation_min_available_bytes,
                "torrent_session_reservation_bytes": self.config.torrent_session_reservation_bytes,
                "reserved_bytes": self._reserved_bytes,
                "future_reserved_bytes": self._future_reserved_bytes,
                "reservation_count": len(self._reservations),
                "waiting_count": sum(len(items) for items in self._waiters.values()),
                "reservations": [
                    {
                        "operation_id": item.operation_id,
                        "category": item.category,
                        "estimated_bytes": item.estimated_bytes,
                        "observed_bytes": item.observed_bytes,
                        "reserved_bytes": item.reserved_bytes,
                        "state": item.state.value,
                        "priority": item.priority,
                        "created_at": item.created_at_utc.isoformat(),
                        "age_seconds": max(0.0, monotonic() - item.created_at),
                        "cancelled": item.cancelled,
                        "continuation": item.continuation,
                    }
                    for item in self._reservations.values()
                ],
                **self._environment(),
            }

    async def notify_memory_change(self) -> None:
        """Wake admission waiters after an externally observed memory release."""
        async with self._condition:
            self._sampled_at = 0.0
            self._condition.notify_all()

    async def start(self) -> None:
        """Start lightweight periodic pressure sampling for the API lifecycle."""
        if self._monitor_task is not None and not self._monitor_task.done():
            return

        async def monitor() -> None:
            try:
                while True:
                    async with self._condition:
                        self._sampled_at = 0.0
                        self._refresh_pressure()
                        self._condition.notify_all()
                    await asyncio.sleep(self.config.sample_interval_seconds)
            except asyncio.CancelledError:
                raise

        self._monitor_task = asyncio.create_task(monitor(), name="storelimitless-memory-resource-monitor")

    async def stop(self) -> None:
        """Stop the monitor without changing reservation ownership."""
        task = self._monitor_task
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            finally:
                if self._monitor_task is task:
                    self._monitor_task = None

    async def close(self) -> None:
        """Close admission idempotently after every reservation owner has drained."""
        async with self._condition:
            if self._closed:
                return
            active = [
                item for item in self._reservations.values()
                if item.state is ReservationState.RESERVED
            ]
            if active:
                summary = ", ".join(
                    f"{item.category}:{item.reserved_bytes}" for item in active[:8]
                )
                raise RuntimeError(
                    f"Cannot close Resource Manager while reservations remain active: {summary}"
                )
            self._closed = True
            self._condition.notify_all()
        await self.stop()


resource_manager = MemoryResourceManager()
