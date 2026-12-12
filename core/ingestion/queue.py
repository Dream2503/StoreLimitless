"""The single staging-disk admission authority for every ingestion source.

UploadManager owns file-task and parent-job lifecycle. Its private admission
scheduler owns the only staging-disk queue, capacity policy, and active leases.
A short admission lock serializes capacity decisions, not transfers. Active
leases reserve future disk growth until producers and staging cleanup finish.
"""
from __future__ import annotations

import os
from asyncio import Task, CancelledError, TimeoutError as AsyncTimeoutError, Lock, Event as AsyncEvent, Future, create_task, gather, sleep, current_task, to_thread, shield, wait_for, get_running_loop, run_coroutine_threadsafe
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from shutil import disk_usage, rmtree
from threading import Event, RLock
from time import monotonic, time
from datetime import datetime, timezone
from uuid import uuid4

from core.ingestion.task_models import FileTask, FileTaskStatus, ParentSourceJob, TERMINAL_TASK_STATUSES

from core.config import TRANSFER_PATH, IS_ANDROID
from filelock import FileLock
from core.storage import Database
from core.utils import write_log

_HEARTBEAT = 5.0
# One API backend owns a transfer filesystem and its process-local registry.
# FileLock lives outside the staging directory so cleanup cannot remove it.
_process_lock = FileLock(str(TRANSFER_PATH.parent / 'disk-scheduler.lock'))
_admission = Lock()
_wakeup = AsyncEvent()
_scheduler: Task | None = None
_scheduler_stopping = False
_waiting: dict[str, _IngestionUploadTicket] = {}
_active_leases: dict[str, DiskLease] = {}
_tickets: dict[str, _IngestionUploadTicket] = {}
# A blocked head task gets priority after this bounded bypass window.
MAX_BYPASS_WAIT_SECONDS: float | None = 30.0
# Soft fairness cap: applied only while multiple accounts are competing.
# A sole account may use every lease that fits the global byte budget.
MAX_ACTIVE_PER_USER = max(3, min(32, int(os.environ.get("STORELIMITLESS_MAX_ACTIVE_PER_USER", "16"))))
INSTANCE_ID = uuid4().hex
_MIB = 1024 ** 2
_GIB = 1024 ** 3
# Local group worker bound only. Global task admission has no fixed count.
UPLOAD_CONCURRENCY = 4
UNKNOWN_INITIAL_RESERVATION = 64 * _MIB


def safety_bytes(total: int) -> int:
    return min(2 * _GIB, max(512 * _MIB, total // 50))


def reservation_bytes(size: int) -> int:
    # File-system allocation, temporary metadata and modest rounding overhead.
    return max(0, size) + max(16 * _MIB, max(0, size) // 100)


def usable_disk_capacity() -> int:
    """Maximum transfer-space budget after the filesystem safety reserve."""
    usage = disk_usage(TRANSFER_PATH)
    return max(0, usage.total - safety_bytes(usage.total))


def max_staging_file_size(overhead: int = 0) -> int:
    """Largest individual staged file that fits the configured transfer filesystem."""
    overhead = max(0, int(overhead))
    capacity = usable_disk_capacity()
    low, high = 0, capacity
    while low < high:
        middle = (low + high + 1) // 2
        if reservation_bytes(middle + overhead) <= capacity:
            low = middle
        else:
            high = middle - 1
    return low


def choose_fitting(waiting: list[tuple[str, int | None]], available: int,
                   active_count: int, *, shared_unknown_ids: set[str] | None = None,
                   unknown_active: bool = False,
                   blocked_ids: set[str] | None = None) -> str | None:
    """Oldest eligible job that fits; guarded HTTP may borrow unreserved capacity."""
    blocked_ids = blocked_ids or set()
    for tid, size in waiting:
        if tid in blocked_ids:
            continue
        if size is None:
            guarded_unknown = tid in (shared_unknown_ids or ())
            if available >= UNKNOWN_INITIAL_RESERVATION and (
                guarded_unknown or (not unknown_active and active_count == 0)
            ):
                return tid
        elif reservation_bytes(size) <= available:
            return tid
    return None



def eligible_for_user(
        ticket_id: str, active_by_user: dict[str, int], *, competing_users: int = 2,
) -> bool:
    """Apply a soft per-account cap only when multiple accounts compete for disk."""
    ticket = _tickets.get(ticket_id)
    if ticket is None:
        return False
    if not ticket.username or competing_users <= 1:
        return True
    return active_by_user.get(ticket.username, 0) < MAX_ACTIVE_PER_USER


def _cleanup_staging_root(root: Path) -> None:
    """Remove one task's staging root safely; callers invoke this only after writers drain."""
    base = TRANSFER_PATH.resolve()
    candidate = Path(root)
    if candidate.is_symlink():
        candidate.unlink(missing_ok=True)
        return
    resolved = candidate.resolve()
    if resolved == base or not resolved.is_relative_to(base):
        raise ValueError("Refusing to clean a staging path outside its task root")
    if resolved.is_dir():
        rmtree(resolved)
    else:
        resolved.unlink(missing_ok=True)


def _allocated(root: Path, *, logical: bool = False) -> int:
    total = 0
    try:
        for parent, _, names in os.walk(root):
            for name in names:
                try:
                    st = (Path(parent) / name).stat(follow_symlinks=False)
                    total += st.st_size if logical else getattr(st, "st_blocks", (st.st_size + 511) // 512) * 512
                except FileNotFoundError:
                    continue
    except FileNotFoundError:
        pass
    return total


@dataclass(slots=True)
class DiskLease:
    ticket_id: str
    root: Path
    budget: int
    stop: Event = field(default_factory=Event)
    guard: RLock = field(default_factory=RLock)


_held: ContextVar[DiskLease | None] = ContextVar("disk_upload_lease", default=None)
_staging_loop: ContextVar[object | None] = ContextVar("disk_staging_loop", default=None)


@dataclass(slots=True)
class _IngestionUploadTicket:
    """Compatibility handle for a canonical Upload Manager file task."""

    ticket_id: str
    label: str = "upload"
    username: str = ""
    size: int | None = None
    root: Path | None = None
    heartbeat: Task[None] | None = None
    claimed: bool = False
    closed: bool = False
    inherited: bool = False
    ready: Future | None = None
    queued_at: float = field(default_factory=time)
    shared_unknown: bool = False
    manager_task: bool = False


def staging_root(fallback: Path) -> Path:
    lease = _held.get()
    return lease.root if lease is not None else fallback


def disk_lease_budget() -> int:
    """Return the current process-local file-task lease budget."""
    lease = _held.get()
    if lease is None:
        raise RuntimeError("The current file task has no active disk reservation")
    return max(0, int(lease.budget))


def stop_staging() -> None:
    lease = _held.get()
    if lease is not None:
        lease.stop.set()


def _check_disk_space(extra: int = 0) -> None:
    usage = disk_usage(TRANSFER_PATH)
    if usage.free - extra < safety_bytes(usage.total):
        raise OSError("Server disk safety reserve reached; transfer stopped")


def guard_disk_space(extra: int = 0) -> None:
    lease = _held.get()
    if lease is not None and lease.stop.is_set():
        raise OSError("Transfer cancelled")
    _check_disk_space(extra)


def guard_reserved_space() -> None:
    guard_disk_space()
    lease = _held.get()
    if lease is not None and _allocated(lease.root) > lease.budget:
        raise OSError("Native download exceeded reserved disk capacity")


def guard_media_progress(*, merging: bool = False) -> None:
    """Grow the current media task's lease before downloads or muxing need more space."""
    lease = _held.get()
    guard_disk_space()
    if lease is None:
        return
    with lease.guard:
        used = _allocated(lease.root, logical=True)
        # Separate streams and a merged output can coexist. Keep the same
        # conservative peak estimate, but grow through the global scheduler
        # instead of failing merely because the initial estimate was low.
        needed = used + max(16 * _MIB, used // 20)
        required_total = used + needed
        current_budget = lease.budget
    if required_total > current_budget:
        grow_staging_reservation_sync(required_total)
    guard_disk_space(needed)


class ReservationSizeChanged(OSError):
    """A source needs a different reservation before any payload is staged."""

    def __init__(self, size: int | None, budget: int):
        self.size = size
        super().__init__(f"Source requires {'unknown' if size is None else size} bytes; reserved={budget} bytes")


async def require_staging_size(size: int | None) -> None:
    """Validate the real response against its lease before starting the writer."""
    lease = _held.get()
    if lease is None:
        raise RuntimeError("Download has no disk reservation")
    if size is None:
        if lease.ticket_id not in _unknown_active:
            raise ReservationSizeChanged(None, lease.budget)
    elif reservation_bytes(size) > lease.budget:
        raise ReservationSizeChanged(size, lease.budget)
    elif lease.ticket_id in _unknown_active:
        # Headers now supply a real size. No producer has started, so return
        # unused capacity to the scheduler without releasing this file's lease.
        async with _admission:
            if lease.stop.is_set() or _active_leases.get(lease.ticket_id) is not lease:
                raise OSError("Transfer cancelled")
            budget = reservation_bytes(size)
            lease.budget = budget
            _unknown_active.discard(lease.ticket_id)
            _shared_unknown_active.discard(lease.ticket_id)
        _wakeup.set()
        write_log("INFO", Database, "UPLOAD QUEUE", "server",
                  f"Resolved unknown size ticket={lease.ticket_id} reserved_bytes={budget}")


async def _grow_lease_reservation(lease: DiskLease, required_total: int) -> int:
    required_total = max(0, int(required_total))
    if required_total <= lease.budget:
        return lease.budget
    while True:
        if lease.stop.is_set():
            raise OSError("Transfer cancelled")
        async with _admission:
            if _active_leases.get(lease.ticket_id) is not lease:
                raise OSError("Upload reservation is no longer active")
            active = [(tid, {"root": str(item.root), "budget": item.budget})
                      for tid, item in _active_leases.items()]
            available, _ = await _capacity(active)
            additional = required_total - lease.budget
            if additional <= available:
                lease.budget = required_total
                _unknown_active.discard(lease.ticket_id)
                _shared_unknown_active.discard(lease.ticket_id)
                _wakeup.set()
                return lease.budget
        try:
            await wait_for(_wakeup.wait(), timeout=1.0)
        except AsyncTimeoutError:
            pass
        _wakeup.clear()


async def grow_staging_reservation(required_total: int) -> int:
    """Grow the active file task's reservation before allocating more staging bytes."""
    lease = _held.get()
    if lease is None:
        raise RuntimeError("Reservation growth requires an active upload task")
    return await _grow_lease_reservation(lease, required_total)


def grow_staging_reservation_sync(required_total: int) -> int:
    """Thread-safe reservation growth for synchronous yt-dlp/FFmpeg hooks."""
    lease = _held.get()
    loop = _staging_loop.get()
    if lease is None or loop is None or getattr(loop, "is_closed", lambda: True)():
        raise RuntimeError("Synchronous reservation growth requires an active async file task")
    future = run_coroutine_threadsafe(_grow_lease_reservation(lease, required_total), loop)
    return future.result()


def guarded_write(destination, data: bytes):
    lease = _held.get()
    if lease is None:
        guard_disk_space(len(data))
        return destination.write(data)
    with lease.guard:
        guard_disk_space(len(data))
        required = _allocated(lease.root, logical=True) + len(data)
        if required > lease.budget:
            # Guarded native/file-like writers can discover a larger source while
            # streaming. Wait for global capacity before allowing this write.
            grow_staging_reservation_sync(required)
        if required > lease.budget:
            raise OSError(
                f"Source exceeded its reserved disk capacity (required={required} bytes, reserved={lease.budget} bytes)"
            )
        return destination.write(data)


class GuardedWriter:
    """A file-like destination used by gdown so writes remain bounded."""
    def __init__(self, destination):
        self.destination = destination

    def write(self, data):
        return guarded_write(self.destination, data)

    def __getattr__(self, name):
        return getattr(self.destination, name)


async def run_staging_thread(func, *args, **kwargs):
    """Do not release a reservation while a cancelled thread can still write."""
    loop = get_running_loop()
    token = _staging_loop.set(loop)
    worker = create_task(to_thread(func, *args, **kwargs))
    try:
        return await shield(worker)
    except CancelledError:
        stop_staging()
        await drain_task(worker)
        raise
    finally:
        _staging_loop.reset(token)


async def drain_task(worker: Task) -> None:
    """A second cancellation must not abandon a native producer."""
    while not worker.done():
        try:
            await shield(worker)
        except CancelledError:
            continue
        except Exception:
            break
    if not worker.cancelled():
        worker.exception()


async def _capacity(active: list[tuple[str, dict]]) -> tuple[int, int]:
    def sample():
        # Files may grow or be removed between sampling free space and allocation.
        # Use lower observed values on both sides instead of crediting all bytes
        # from one potentially optimistic measurement.
        before = disk_usage(TRANSFER_PATH)
        first = [_allocated(Path(str(data["root"]))) for _, data in active]
        second = [_allocated(Path(str(data["root"]))) for _, data in active]
        after = disk_usage(TRANSFER_PATH)
        outstanding = sum(max(0, int(data["budget"]) - min(a, b))
                          for (_, data), a, b in zip(active, first, second))
        return max(0, min(before.free, after.free) - safety_bytes(after.total) - outstanding), after.total
    return await to_thread(sample)


async def available_disk_capacity() -> int:
    """Return currently unreserved staging capacity after sampling real free space."""
    async with _admission:
        active = [(tid, {"root": str(lease.root), "budget": lease.budget})
                  for tid, lease in _active_leases.items()]
        available, _ = await _capacity(active)
        return available


@asynccontextmanager
async def cache_disk_space(size: int):
    """Hold admission during a bounded cache write, without claiming upload capacity."""
    async with _admission:
        if _unknown_active - _shared_unknown_active:
            yield False
            return
        active = [(tid, {"root": str(lease.root), "budget": lease.budget})
                  for tid, lease in _active_leases.items()]
        available, _ = await _capacity(active)
        yield size <= available


async def is_active_ticket(ticket_id: str) -> bool:
    lease = _active_leases.get(ticket_id)
    return lease is not None and not lease.stop.is_set()


async def _queue_positions() -> dict[str, int]:
    """Snapshot only the live scheduler state; no remote round trip per rank."""
    return {**{tid: i for i, tid in enumerate(_waiting, 1)},
            **{tid: 0 for tid in _active_leases}}


async def _schedule() -> None:
    last_blocked_log = 0.0
    while True:
        try:
            async with _admission:
                available = None
                while _waiting:
                    active = [(tid, {"root": str(lease.root), "budget": lease.budget})
                              for tid, lease in _active_leases.items()]
                    if available is None:
                        available, _ = await _capacity(active)
                    # Unguarded unknown sources retain conservative exclusive admission.
                    # Guarded unknown sources use a small seed lease and grow before each write.
                    if _unknown_active - _shared_unknown_active:
                        if time() - last_blocked_log >= 30:
                            last_blocked_log = time()
                            write_log("INFO", Database, "UPLOAD QUEUE", "server",
                                      f"Admission waiting: unknown-size active lease; available_bytes={available} waiting={len(_waiting)}")
                        break
                    waiting = [(tid, ticket.size) for tid, ticket in _waiting.items()
                               if not ticket.closed and ticket.ready is not None and not ticket.ready.done()]
                    if not waiting:
                        break
                    oldest = _waiting[waiting[0][0]]
                    aged_head = (MAX_BYPASS_WAIT_SECONDS is not None
                                 and time() - oldest.queued_at >= MAX_BYPASS_WAIT_SECONDS)
                    active_by_user: dict[str, int] = {}
                    for lease_id in _active_leases:
                        active_ticket = _tickets.get(lease_id)
                        if active_ticket is not None and active_ticket.username:
                            active_by_user[active_ticket.username] = active_by_user.get(active_ticket.username, 0) + 1
                    competing_users = len({
                        _waiting[tid].username for tid, _ in waiting
                        if _waiting[tid].username
                    })
                    blocked_ids = {
                        tid for tid, _ in waiting
                        if not eligible_for_user(
                            tid, active_by_user, competing_users=competing_users,
                        )
                    }
                    if aged_head and waiting[0][0] not in blocked_ids:
                        # Do not let newer tasks bypass an aged, eligible head.
                        # Per-account limits still apply to prevent monopolization.
                        waiting = waiting[:1]
                    candidate = choose_fitting(
                        waiting, available, len(active),
                        blocked_ids=blocked_ids,
                        shared_unknown_ids={tid for tid, size in waiting
                                            if size is None and _waiting[tid].shared_unknown},
                        unknown_active=bool(_unknown_active),
                    )
                    if candidate is None:
                        if time() - last_blocked_log >= 30:
                            last_blocked_log = time()
                            write_log("INFO", Database, "UPLOAD QUEUE", "server",
                                      f"Admission waiting: available_bytes={available} active={len(active)} "
                                      f"reserved_bytes={sum(int(data['budget']) for _, data in active)} "
                                      f"unknown_waiting={sum(size is None for _, size in waiting)} "
                                      f"smallest_known_required_bytes={min((reservation_bytes(size) for _, size in waiting if size is not None), default=0)}")
                        break
                    ticket = _waiting[candidate]
                    budget = (
                        min(available, UNKNOWN_INITIAL_RESERVATION)
                        if ticket.size is None and ticket.shared_unknown
                        else available if ticket.size is None
                        else reservation_bytes(ticket.size)
                    )
                    lease = DiskLease(ticket.ticket_id, ticket.root, budget)
                    # Track unknown status separately; its real budget remains usable.
                    _active_leases[candidate] = lease
                    _waiting.pop(candidate)
                    ticket.claimed = True
                    ticket.ready.set_result(lease)
                    available -= budget
                    if ticket.size is None:
                        _unknown_active.add(candidate)
                        if ticket.shared_unknown:
                            _shared_unknown_active.add(candidate)
                            # Guarded unknown-size writers grow their lease before
                            # each write, so a small seed reservation can coexist
                            # with other fitting tasks instead of monopolizing disk.
                            continue
                        break
        except CancelledError:
            raise
        except Exception as error:
            write_log("WARNING", Database, "UPLOAD QUEUE", "server",
                      f"Admission deferred ({type(error).__name__})")
        try:
            await wait_for(_wakeup.wait(), timeout=1.0)
        except AsyncTimeoutError:
            pass
        _wakeup.clear()


_unknown_active: set[str] = set()
_shared_unknown_active: set[str] = set()


def disk_scheduler_running() -> bool:
    """Check readiness on the event loop that owns disk admission."""
    return (
        _scheduler is not None
        and not _scheduler.done()
        and not _scheduler_stopping
        and not getattr(_scheduler, "cancelling", lambda: 0)()
        and _scheduler.get_loop() is get_running_loop()
    )


async def start_disk_scheduler() -> None:
    global _scheduler, _scheduler_stopping, _admission, _wakeup
    if disk_scheduler_running():
        return
    if _scheduler is not None or _active_leases or _waiting:
        # Never reset reservations to recover a dead scheduler while writers
        # may still be alive. Require a clean shutdown/restart instead.
        raise RuntimeError("Previous disk scheduler has not shut down cleanly")
    # Android can restart its embedded server on a fresh asyncio event loop.
    _admission = Lock()
    _wakeup = AsyncEvent()
    if not IS_ANDROID:
        # The supported architecture is one backend process per local
        # transfer filesystem. Refuse a second writer rather than overcommit.
        _process_lock.acquire(timeout=0)
    try:
        # The exclusive process lock proves the previous backend has exited.
        # Its old reservations are no longer eligible; user job history is
        # reconciled separately against this new instance ID.
        _scheduler_stopping = False
        _scheduler = create_task(_schedule(), name="disk-admission-scheduler")
        write_log("INFO", Database, "UPLOAD QUEUE", "server",
                  "Disk scheduler initialized; global capacity admission ready")
    except BaseException:
        if _scheduler is not None:
            _scheduler.cancel()
            await gather(_scheduler, return_exceptions=True)
            _scheduler = None
        if not IS_ANDROID:
            _process_lock.release()
        raise


async def stop_disk_scheduler() -> None:
    global _scheduler, _scheduler_stopping
    if _scheduler is None:
        return
    _scheduler_stopping = True
    _scheduler.cancel()
    await gather(_scheduler, return_exceptions=True)
    # Caller must first drain all background jobs. Keep the scheduler reference
    # and ownership lock if a writer survives; do not allow unsafe reinitialization.
    if _active_leases:
        write_log("ERROR", Database, "UPLOAD QUEUE", "server",
                  "Disk scheduler stopped with active reservations; restart required")
        return
    for ticket in list(_waiting.values()):
        await _release(ticket)
    _scheduler = None
    _scheduler_stopping = False
    if not IS_ANDROID:
        _process_lock.release()


async def _heartbeat(ticket: _IngestionUploadTicket, owner: Task, lease: DiskLease):
    try:
        while not ticket.closed:
            await sleep(_HEARTBEAT)
            if _active_leases.get(ticket.ticket_id) is not lease or lease.stop.is_set():
                raise RuntimeError("Disk reservation lost")
    except CancelledError:
        raise
    except Exception:
        lease.stop.set()
        if not owner.done() and not getattr(owner, "cancelling", lambda: 0)():
            owner.cancel()


async def _enqueue_ingestion_ticket(label: str = "upload", username: str = "",
                                   *, size: int | None = None, ticket_id: str | None = None,
                                   root: Path | None = None,
                                   shared_unknown: bool = False,
                                   independent: bool = False) -> _IngestionUploadTicket:
    inherited = _held.get()
    if inherited is not None and not independent:
        return _IngestionUploadTicket(inherited.ticket_id, claimed=True, inherited=True)
    if not disk_scheduler_running():
        raise RuntimeError("Disk scheduler is unavailable; restart the backend")
    tid = ticket_id or uuid4().hex
    root = (root or (TRANSFER_PATH / "reserved-imports" / tid)).resolve()
    transfer_root = TRANSFER_PATH.resolve()
    if root == transfer_root or not root.is_relative_to(transfer_root):
        raise ValueError("Invalid transfer staging directory")
    size = None if size is None else max(0, int(size))
    ticket = _IngestionUploadTicket(tid, label=str(label)[:160],
                                   username=username, size=size, root=root,
                                   shared_unknown=shared_unknown)
    ticket.ready = get_running_loop().create_future()
    async with _admission:
        usage = disk_usage(TRANSFER_PATH)
        if size is not None and reservation_bytes(size) > usage.total - safety_bytes(usage.total):
            raise OSError("Transfer is larger than this server's usable disk capacity")
        if tid in _waiting or tid in _active_leases:
            raise RuntimeError("Duplicate disk reservation")
        _waiting[tid] = ticket
        _tickets[tid] = ticket
    _wakeup.set()
    write_log("INFO", Database, "UPLOAD QUEUE", username or "system",
              f"Queued ticket={tid} name={ticket.label!r} expected_bytes={size if size is not None else 'unknown'} "
              f"shared_unknown={shared_unknown}")
    return ticket


async def _release(ticket: _IngestionUploadTicket) -> None:
    async with _admission:
        ticket.closed = True
        _waiting.pop(ticket.ticket_id, None)
        _active_leases.pop(ticket.ticket_id, None)
        _unknown_active.discard(ticket.ticket_id)
        _shared_unknown_active.discard(ticket.ticket_id)
        _tickets.pop(ticket.ticket_id, None)
        if ticket.ready is not None and not ticket.ready.done():
            ticket.ready.cancel()
    _wakeup.set()


async def _cancel_ingestion_ticket(ticket: _IngestionUploadTicket) -> None:
    if not ticket.inherited and not ticket.closed:
        # A job can be granted before its coroutine first runs. Its done
        # callback may release that unused grant, but never an entered lease.
        if ticket.heartbeat is None:
            await _release(ticket)


@asynccontextmanager
async def _ingestion_upload_slot(ticket: _IngestionUploadTicket) -> AsyncIterator[None]:
    if ticket.inherited:
        yield
        return
    token = None
    lease = None
    try:
        lease = await shield(ticket.ready)
        if ticket.closed:
            raise RuntimeError("Disk queue reservation cancelled")
        ticket.heartbeat = create_task(_heartbeat(ticket, current_task(), lease))
        token = _held.set(lease)
        write_log("INFO", Database, "UPLOAD QUEUE", ticket.username or "system",
                  f"Admitted ticket={ticket.ticket_id} reserved_bytes={lease.budget}")
        yield
    finally:
        if lease is not None:
            lease.stop.set()
        if token is not None:
            _held.reset(token)
        if ticket.heartbeat is not None:
            ticket.heartbeat.cancel()
            await drain_task(ticket.heartbeat)
        cleanup_error: Exception | None = None
        if lease is not None:
            try:
                # A reservation is not reusable until the producer is stopped and
                # every byte in its private staging root has been removed.
                await to_thread(_cleanup_staging_root, lease.root)
            except Exception as error:
                cleanup_error = error
                write_log("ERROR", Database, "UPLOAD QUEUE", ticket.username or "system",
                          f"Staging cleanup failed; reservation retained ticket={ticket.ticket_id} "
                          f"error={type(error).__name__}")
        if cleanup_error is None:
            release = create_task(_release(ticket))
            await drain_task(release)
            if lease is not None:
                write_log("INFO", Database, "UPLOAD QUEUE", ticket.username or "system",
                          f"Released disk reservation ticket={ticket.ticket_id}")
        else:
            # Fail closed: leave the active lease in the registry so another
            # task cannot consume space still occupied by an undeleted artifact.
            raise RuntimeError("Staging cleanup failed; disk reservation retained") from cleanup_error


class UploadManager:
    """Single process-wide authority for file tasks, parent jobs, and staging-disk admission."""

    def __init__(self) -> None:
        # Transient orchestration records intentionally live only in this process.
        self._file_tasks: dict[str, FileTask] = {}
        self._parent_jobs: dict[str, ParentSourceJob] = {}
        self._task_tickets: dict[str, _IngestionUploadTicket] = {}
        # The owning coroutine is cancelled directly; the lease still remains
        # reserved until its context drains writers and removes staging files.
        self._task_owners: dict[str, Task] = {}
        # Cache stable serialized state by mutation version. Live queue rank and
        # lease bytes are refreshed separately for every response.
        self._task_versions: dict[str, int] = {}
        self._task_serialized_cache: dict[str, tuple[int, dict[str, object]]] = {}
        self._task_metadata_versions: dict[str, int] = {}
        self._task_metadata_cache: dict[str, tuple[int, dict[str, object]]] = {}
        self._parent_versions: dict[str, int] = {}
        self._parent_serialized_cache: dict[str, tuple[int, dict[str, object]]] = {}
        self._parent_metadata_versions: dict[str, int] = {}
        self._parent_metadata_cache: dict[str, tuple[int, dict[str, object]]] = {}
        self._parent_refresh_probe: dict[str, float | int] | None = None
        # Context-local batch sets defer only aggregate recomputation; they do
        # not lock task mutation or serialize progress updates from other workers.
        self._parent_refresh_batch: ContextVar[set[str] | None] = ContextVar(
            f"upload-manager-parent-refresh-batch-{id(self)}", default=None,
        )
        # Opt-in Phase-1 diagnostics. No logging, allocations, or timers on the
        # normal path while disabled. Tests/benchmarks may enable explicitly.

    def _invalidate_task_snapshot(self, task_id: str) -> None:
        self._task_versions[task_id] = self._task_versions.get(task_id, 0) + 1

    def _invalidate_parent_snapshot(self, parent_id: str) -> None:
        self._parent_versions[parent_id] = self._parent_versions.get(parent_id, 0) + 1

    def _serialize_task(self, task: FileTask) -> dict[str, object]:
        version = self._task_versions.get(task.task_id, 0)
        cached = self._task_serialized_cache.get(task.task_id)
        if cached is None or cached[0] != version:
            metadata_version = self._task_metadata_versions.get(task.task_id, 0)
            metadata_cache = self._task_metadata_cache.get(task.task_id)
            if metadata_cache is None or metadata_cache[0] != metadata_version:
                from copy import deepcopy
                metadata = deepcopy(task.metadata)
                self._task_metadata_cache[task.task_id] = (metadata_version, metadata)
            else:
                metadata = metadata_cache[1]
            value = task.to_dict(metadata=metadata)
            self._task_serialized_cache[task.task_id] = (version, value)
            return value
        return cached[1]

    def _serialize_parent(self, parent: ParentSourceJob) -> dict[str, object]:
        version = self._parent_versions.get(parent.job_id, 0)
        cached = self._parent_serialized_cache.get(parent.job_id)
        if cached is None or cached[0] != version:
            metadata_version = self._parent_metadata_versions.get(parent.job_id, 0)
            metadata_cache = self._parent_metadata_cache.get(parent.job_id)
            if metadata_cache is None or metadata_cache[0] != metadata_version:
                from copy import deepcopy
                metadata = deepcopy(parent.metadata)
                self._parent_metadata_cache[parent.job_id] = (metadata_version, metadata)
            else:
                metadata = metadata_cache[1]
            value = parent.to_dict(metadata=metadata)
            self._parent_serialized_cache[parent.job_id] = (version, value)
            return value
        return cached[1]

    def enable_parent_refresh_probe(self) -> dict[str, float | int]:
        """Enable lightweight counters for a bounded audit/benchmark window."""
        if self._parent_refresh_probe is None:
            self._parent_refresh_probe = {
                "refreshes": 0,
                "child_inspections": 0,
                "existing_children": 0,
                "elapsed_seconds": 0.0,
                "progress_updates": 0,
                "progress_elapsed_seconds": 0.0,
            }
        return self._parent_refresh_probe

    def disable_parent_refresh_probe(self) -> dict[str, float | int]:
        """Stop collection and return a detached counter snapshot."""
        snapshot = dict(self._parent_refresh_probe or {})
        self._parent_refresh_probe = None
        return snapshot

    def _record_progress_update_duration(self, started: float) -> None:
        probe = self._parent_refresh_probe
        if probe is not None:
            probe["progress_updates"] += 1
            probe["progress_elapsed_seconds"] += monotonic() - started

    @staticmethod
    def _parent_task_bucket(status: FileTaskStatus) -> str:
        if status == FileTaskStatus.COMPLETED:
            return "completed"
        if status == FileTaskStatus.FAILED:
            return "failed"
        if status == FileTaskStatus.CANCELLED:
            return "cancelled"
        if status == FileTaskStatus.SKIPPED:
            return "skipped"
        if status in {
            FileTaskStatus.ADMITTED, FileTaskStatus.DOWNLOADING,
            FileTaskStatus.PROCESSING, FileTaskStatus.UPLOADING,
        }:
            return "active"
        return "pending"

    @staticmethod
    def _parent_task_effective_total(task: FileTask) -> int:
        return max(0, int(task.progress_total or task.estimated_size or 0))

    def _capture_parent_task_state(self, task: FileTask) -> tuple[FileTaskStatus, int, int]:
        return (
            task.status,
            max(0, int(task.progress_bytes)),
            self._parent_task_effective_total(task),
        )

    def _apply_parent_task_delta(
        self, parent: ParentSourceJob, task: FileTask,
        before: tuple[FileTaskStatus, int, int] | None = None,
    ) -> None:
        """Apply one child's contribution delta without scanning siblings."""
        old_bucket = self._parent_task_bucket(before[0]) if before is not None else None
        new_bucket = self._parent_task_bucket(task.status)
        if old_bucket != new_bucket:
            for bucket, attr in (
                ("completed", "completed_tasks"), ("failed", "failed_tasks"),
                ("cancelled", "cancelled_tasks"), ("skipped", "skipped_tasks"),
                ("active", "_active_tasks"), ("pending", "_pending_tasks"),
            ):
                if old_bucket == bucket:
                    setattr(parent, attr, getattr(parent, attr) - 1)
                if new_bucket == bucket:
                    setattr(parent, attr, getattr(parent, attr) + 1)
        old_bytes = before[1] if before is not None else 0
        old_total = before[2] if before is not None else 0
        parent.progress_bytes = max(
            0, parent.progress_bytes + max(0, int(task.progress_bytes)) - old_bytes,
        )
        parent.progress_total = max(
            0, parent.progress_total + self._parent_task_effective_total(task) - old_total,
        )
        if before is None:
            parent._child_count += 1
        if task.started_at is not None and parent.started_at is None:
            parent.started_at = task.started_at
        self._mark_parent_dirty(parent.job_id)
        self._invalidate_parent_snapshot(parent.job_id)

    def _mark_parent_dirty(self, parent_id: str) -> None:
        if not parent_id:
            return
        # Parent counters/bytes are updated immediately. Phase-2 batching only
        # defers derived status and percentage finalization to a report boundary.
        pending = self._parent_refresh_batch.get()
        if pending is not None:
            pending.add(parent_id)
        else:
            self._finalize_parent(parent_id)

    def _finalize_parent(self, parent_id: str) -> None:
        parent = self._parent_jobs.get(parent_id)
        if parent is None:
            return
        previous = (
            parent.total_tasks, parent.progress_percent, parent.status, parent.completed_at,
        )
        parent.total_tasks = parent._child_count
        parent.progress_percent = (
            min(100.0, parent.progress_bytes * 100.0 / parent.progress_total)
            if parent.progress_total else 0.0
        )
        terminal_count = (
            parent.completed_tasks + parent.failed_tasks
            + parent.cancelled_tasks + parent.skipped_tasks
        )
        if parent._child_count and terminal_count == parent._child_count:
            if parent.failed_tasks and parent.completed_tasks:
                parent.status = "completed_with_errors"
            elif parent.failed_tasks:
                parent.status = "failed"
            elif parent.cancelled_tasks == parent._child_count:
                parent.status = "cancelled"
            elif parent.skipped_tasks == parent._child_count:
                parent.status = "skipped"
            elif parent.cancelled_tasks or parent.skipped_tasks:
                parent.status = "completed_with_skips"
            else:
                parent.status = "completed"
            parent.completed_at = parent.completed_at or datetime.now(timezone.utc)
        elif parent._active_tasks:
            parent.status = "active"
            parent.completed_at = None
        elif parent._pending_tasks:
            parent.status = "waiting"
            parent.completed_at = None
        elif parent._child_count:
            parent.status = "waiting"
            parent.completed_at = None
        else:
            parent.status = "pending"
            parent.completed_at = None

        current = (
            parent.total_tasks, parent.progress_percent, parent.status, parent.completed_at,
        )
        if current != previous:
            self._invalidate_parent_snapshot(parent_id)

    def _apply_task_state_change(
        self, task: FileTask, before: tuple[FileTaskStatus, int, int],
    ) -> None:
        parent = self._parent_jobs.get(task.parent_source_job_id) if task.parent_source_job_id else None
        if parent is not None:
            self._apply_parent_task_delta(parent, task, before)

    def _apply_transition(
        self, task: FileTask, status: FileTaskStatus | str, *,
        error: str = "", error_type: str = "", message: str = "",
    ) -> None:
        before = self._capture_parent_task_state(task)
        task.transition(status, error=error, error_type=error_type, message=message)
        self._apply_task_state_change(task, before)
        self._invalidate_task_snapshot(task.task_id)

    def _seed_parent_task(self, parent: ParentSourceJob, task: FileTask) -> None:
        self._apply_parent_task_delta(parent, task)

    def register_parent_job(self, job_id: str, *, user_id: str = "", username: str = "",
                            source_type: str = "unknown", name: str = "",
                            destination_directory: str = "",
                            metadata: dict[str, object] | None = None) -> ParentSourceJob:
        if not job_id or job_id in self._parent_jobs:
            raise ValueError("Parent source-job ID must be non-empty and unique")
        parent = ParentSourceJob(
            job_id=job_id, user_id=user_id, username=username,
            source_type=str(source_type or "unknown"),
            name=str(name)[:500], destination_directory=str(destination_directory),
            metadata=dict(metadata or {}),
        )
        self._parent_jobs[job_id] = parent
        self._parent_versions[job_id] = 0
        self._parent_metadata_versions[job_id] = 0
        return parent

    def held_file_task_id(self) -> str | None:
        """Return the canonical task currently owning this context's disk lease."""
        lease = _held.get()
        return lease.ticket_id if lease is not None else None

    async def cancel_current_file_task(self, *, message: str = "Cancelled") -> None:
        """Cancel the task whose staging lease is inherited by this context."""
        task_id = self.held_file_task_id()
        if task_id is not None:
            await self.cancel_file_task(task_id, message=message)

    @asynccontextmanager
    async def file_task_slot(
            self, *, label: str, username: str, size: int | None,
            root: Path | None = None, shared_unknown: bool = False,
            task_id: str | None = None, source_type: str = "staging",
    ) -> AsyncIterator[FileTask | None]:
        """Admit a standalone task, or inherit the currently held task lease."""
        inherited = self.held_file_task_id()
        if inherited is not None:
            yield self.get_file_task(inherited)
            return
        identifier = task_id or uuid4().hex
        task = await self.register_file_task(
            task_id=identifier, username=username, source_type=source_type,
            original_filename=str(label)[:500], estimated_size=size,
            peak_staging_requirement=size, root=root, shared_unknown=shared_unknown,
        )
        try:
            async with self.admit_file_task(identifier) as admitted:
                yield admitted
                if admitted.status not in TERMINAL_TASK_STATUSES:
                    self.transition_task(identifier, FileTaskStatus.COMPLETED, message="Completed")
        except ReservationSizeChanged:
            raise
        except CancelledError:
            if task.status not in TERMINAL_TASK_STATUSES:
                self.transition_task(identifier, FileTaskStatus.CANCELLED, message="Cancelled")
            raise
        except Exception as error:
            if task.status not in TERMINAL_TASK_STATUSES:
                await self.fail_file_task(
                    identifier, error=str(error), error_type=type(error).__name__,
                    message="Transfer failed",
                )
            raise

    async def register_file_task(self, *, task_id: str | None = None,
                                 parent_source_job_id: str = "", user_id: str = "",
                                 username: str = "", source_type: str = "unknown",
                                 original_filename: str = "",
                                 destination_directory: str = "",
                                 estimated_size: int | None = None,
                                 peak_staging_requirement: int | None = None,
                                 root: Path | None = None,
                                 source_metadata: dict[str, object] | None = None,
                                 shared_unknown: bool = False,
                                 defer_admission: bool = False) -> FileTask:
        """Create one canonical file task and optionally enqueue its disk ticket."""
        identifier = task_id or uuid4().hex
        if identifier in self._file_tasks:
            raise RuntimeError("Duplicate file-task ID")
        parent = self._parent_jobs.get(parent_source_job_id) if parent_source_job_id else None
        if parent_source_job_id and parent is None:
            raise KeyError(f"Unknown parent source job: {parent_source_job_id}")
        if parent is not None and (
            (parent.username and username and parent.username != username)
            or (parent.user_id and user_id and parent.user_id != user_id)
        ):
            raise PermissionError("File task owner does not match parent source job")
        peak = peak_staging_requirement if peak_staging_requirement is not None else estimated_size
        peak = None if peak is None else max(0, int(peak))
        estimated = None if estimated_size is None else max(0, int(estimated_size))
        task = FileTask(
            task_id=identifier, parent_source_job_id=parent_source_job_id,
            user_id=user_id, username=username, source_type=str(source_type or "unknown"),
            original_filename=str(original_filename)[:500],
            destination_directory=str(destination_directory),
            estimated_size=estimated, peak_staging_requirement=peak,
            status=FileTaskStatus.PENDING, queue_position=0,
            message="Registered", metadata=dict(source_metadata or {}),
        )
        self._file_tasks[identifier] = task
        self._task_versions[identifier] = 0
        self._task_metadata_versions[identifier] = 0
        if parent is not None:
            parent.task_ids.append(identifier)
            self._seed_parent_task(parent, task)
        if not defer_admission:
            try:
                await self.enqueue_file_task(
                    identifier, estimated_size=estimated,
                    peak_staging_requirement=peak, root=root,
                    shared_unknown=shared_unknown,
                )
            except Exception as error:
                self._apply_transition(
                    task, FileTaskStatus.FAILED, error=str(error),
                    error_type=type(error).__name__, message="Admission failed",
                )
                raise
        return task

    async def enqueue_file_task(self, task_id: str, *,
                                estimated_size: int | None = None,
                                peak_staging_requirement: int | None = None,
                                root: Path | None = None,
                                shared_unknown: bool = False,
                                unknown_size: bool = False) -> FileTask:
        """Queue or re-queue a file task after its source size is known or corrected."""
        task = self._require_task(task_id)
        if task_id in self._task_tickets:
            raise RuntimeError("File task already has a disk admission ticket")
        if task.status not in {FileTaskStatus.PENDING, FileTaskStatus.WAITING_FOR_DISK_CAPACITY}:
            raise RuntimeError(f"Cannot enqueue file task in state {task.status.value}")
        before = self._capture_parent_task_state(task)
        estimated = None if unknown_size else (
            task.estimated_size if estimated_size is None else max(0, int(estimated_size))
        )
        peak = None if unknown_size else peak_staging_requirement
        if peak is None and not unknown_size:
            peak = estimated
        peak = None if peak is None else max(0, int(peak))
        ticket = await _enqueue_ingestion_ticket(
            task.original_filename or "upload", task.username, size=peak,
            ticket_id=task_id, root=root, shared_unknown=shared_unknown, independent=True,
        )
        task.estimated_size = estimated
        task.peak_staging_requirement = peak
        self._invalidate_task_snapshot(task_id)
        self._apply_task_state_change(task, before)
        if task.status == FileTaskStatus.PENDING:
            self._apply_transition(
                task, FileTaskStatus.WAITING_FOR_DISK_CAPACITY,
                message="Waiting for disk capacity",
            )
        task.queue_position = 1
        task.message = "Waiting for disk capacity"
        self._invalidate_task_snapshot(task_id)
        self._task_tickets[task_id] = ticket
        self._refresh_parent(task.parent_source_job_id)
        return task

    async def retry_file_task(self, task_id: str, *, estimated_size: int | None,
                              peak_staging_requirement: int | None = None,
                              root: Path | None = None,
                              shared_unknown: bool = False) -> FileTask:
        """Retry a size-corrected task or reset a drained failed/cancelled attempt.

        Completed and skipped tasks are immutable so a retry cannot redownload
        a file that already has a durable metadata record.
        """
        task = self._require_task(task_id)
        if task.status in {FileTaskStatus.FAILED, FileTaskStatus.CANCELLED}:
            if (task_id in self._task_tickets or task_id in _active_leases
                    or task_id in self._task_owners):
                raise RuntimeError("Cannot retry a task before its previous attempt has drained")
            before = self._capture_parent_task_state(task)
            task.reset_for_retry()
            self._invalidate_task_snapshot(task_id)
            self._apply_task_state_change(task, before)
        elif task.status != FileTaskStatus.WAITING_FOR_DISK_CAPACITY:
            raise RuntimeError("Only a size-corrected waiting, failed, or cancelled task can be retried")
        try:
            return await self.enqueue_file_task(
                task_id, estimated_size=estimated_size,
                peak_staging_requirement=peak_staging_requirement,
                root=root, shared_unknown=shared_unknown or estimated_size is None,
                unknown_size=estimated_size is None,
            )
        except Exception as error:
            if task.status in {FileTaskStatus.PENDING, FileTaskStatus.WAITING_FOR_DISK_CAPACITY}:
                self._apply_transition(
                    task, FileTaskStatus.FAILED, error=str(error),
                    error_type=type(error).__name__, message="Retry admission failed",
                )
            raise

    async def resize_waiting_file_task(self, task_id: str, *, estimated_size: int,
                                        peak_staging_requirement: int | None = None,
                                        root: Path | None = None) -> FileTask:
        """Replace a pre-admitted browser ticket before its writer has entered."""
        task = self._require_task(task_id)
        ticket = self._task_tickets.get(task_id)
        if task.status != FileTaskStatus.WAITING_FOR_DISK_CAPACITY or ticket is None:
            raise RuntimeError("Only a waiting file task can have its reservation resized")
        if ticket.heartbeat is not None:
            raise RuntimeError("Cannot resize a file task after its writer has entered")
        await _cancel_ingestion_ticket(ticket)
        self._task_tickets.pop(task_id, None)
        task.current_reserved_bytes = 0
        self._invalidate_task_snapshot(task_id)
        return await self.enqueue_file_task(
            task_id, estimated_size=estimated_size,
            peak_staging_requirement=peak_staging_requirement,
            root=root or ticket.root,
        )

    def get_file_task(self, task_id: str) -> FileTask | None:
        return self._file_tasks.get(task_id)

    def get_parent_job(self, job_id: str) -> ParentSourceJob | None:
        return self._parent_jobs.get(job_id)

    def has_file_task_ticket(self, task_id: str) -> bool:
        """Return whether a canonical task currently owns a queued/admitted ticket."""
        return task_id in self._task_tickets

    def transition_task(self, task_id: str, status: FileTaskStatus | str, *,
                        error: str = "", error_type: str = "",
                        message: str = "") -> FileTask:
        task = self._require_task(task_id)
        self._apply_transition(task, status, error=error, error_type=error_type, message=message)
        return task

    def transition_task_instance(
        self, task: FileTask, status: FileTaskStatus | str, *,
        error: str = "", error_type: str = "", message: str = "",
    ) -> FileTask:
        """Transition a resolved task while maintaining its parent aggregate."""
        registered = self._require_task(task.task_id)
        if registered is not task:
            raise RuntimeError("File task instance does not belong to this manager")
        self._apply_transition(task, status, error=error, error_type=error_type, message=message)
        return task

    def update_task_progress(self, task_id: str, transferred: int,
                             total: int | None = None, message: str = "", *,
                             refresh_parent: bool = True) -> FileTask:
        pending = self._parent_refresh_batch.get()
        if not refresh_parent and pending is None:
            raise RuntimeError(
                "refresh_parent=False requires an active batch_parent_refreshes() scope"
            )
        probe = self._parent_refresh_probe
        started = monotonic() if probe is not None else 0.0
        task = self._require_task(task_id)
        before = self._capture_parent_task_state(task)
        task.update_progress(transferred, total, message)
        self._apply_task_state_change(task, before)
        self._invalidate_task_snapshot(task.task_id)
        if probe is not None:
            self._record_progress_update_duration(started)
        return task

    async def fail_file_task(self, task_id: str, *, error: str,
                             error_type: str = "UploadFailed",
                             message: str = "Upload failed") -> None:
        """Fail a task and interrupt its owner without releasing a live writer's lease."""
        task = self._require_task(task_id)
        if task.status in TERMINAL_TASK_STATUSES:
            return
        ticket = self._task_tickets.get(task_id)
        lease = _active_leases.get(task_id)
        owner = self._task_owners.get(task_id)
        if lease is not None:
            lease.stop.set()
            if ticket is not None and ticket.heartbeat is None:
                await _cancel_ingestion_ticket(ticket)
                self._task_tickets.pop(task_id, None)
                lease = None
        elif ticket is not None:
            await _cancel_ingestion_ticket(ticket)
            self._task_tickets.pop(task_id, None)
        self._apply_transition(
            task, FileTaskStatus.FAILED, error=error,
            error_type=error_type, message=message,
        )
        task.current_reserved_bytes = lease.budget if lease is not None else 0
        self._invalidate_task_snapshot(task_id)
        _wakeup.set()
        if owner is not None and owner is not current_task() and not owner.done():
            owner.cancel()
            await drain_task(owner)
        remaining = _active_leases.get(task_id)
        task.current_reserved_bytes = remaining.budget if remaining is not None else 0
        self._invalidate_task_snapshot(task_id)

    async def cancel_file_task(self, task_id: str, *, message: str = "Cancelled") -> None:
        task = self._require_task(task_id)
        if task.status in TERMINAL_TASK_STATUSES:
            return
        task.cancellation_requested = True
        ticket = self._task_tickets.get(task_id)
        lease = _active_leases.get(task_id)
        owner = self._task_owners.get(task_id)
        if lease is not None:
            lease.stop.set()
            if ticket is not None and ticket.heartbeat is None:
                # Capacity was granted but no admission context has entered.
                await _cancel_ingestion_ticket(ticket)
                self._task_tickets.pop(task_id, None)
                lease = None
        elif ticket is not None:
            await _cancel_ingestion_ticket(ticket)
            self._task_tickets.pop(task_id, None)

        self._apply_transition(task, FileTaskStatus.CANCELLED, message=message)
        task.current_reserved_bytes = lease.budget if lease is not None else 0
        self._invalidate_task_snapshot(task_id)
        _wakeup.set()

        # Interrupt the actual file-task coroutine instead of waiting for the
        # five-second lease heartbeat. Its context drains threaded/native
        # producers and performs staging cleanup before releasing capacity.
        if owner is not None and owner is not current_task() and not owner.done():
            owner.cancel()
            await drain_task(owner)

    def _require_task(self, task_id: str) -> FileTask:
        task = self._file_tasks.get(task_id)
        if task is None:
            raise KeyError(f"Unknown file task: {task_id}")
        return task

    @contextmanager
    def batch_parent_refreshes(self):
        """Refresh each affected parent once after an outer logical batch.

        Nested batches reuse the same pending-parent set. Refreshes happen in
        finally so exceptions and cancellation cannot leave stale parents.
        """
        pending = self._parent_refresh_batch.get()
        if pending is not None:
            yield pending
            return

        pending = set()
        token = self._parent_refresh_batch.set(pending)
        try:
            yield pending
        finally:
            self._parent_refresh_batch.reset(token)
            for parent_id in pending:
                self._refresh_parent_now(parent_id)

    def parent_refresh_batch_active(self) -> bool:
        """Return whether the current task is inside a parent-refresh batch."""
        return self._parent_refresh_batch.get() is not None

    def flush_parent_refresh_batch(self) -> int:
        """Flush and clear the current context's deduplicated parent set."""
        pending = self._parent_refresh_batch.get()
        if not pending:
            return 0
        parent_ids = tuple(pending)
        pending.clear()
        for parent_id in parent_ids:
            self._refresh_parent_now(parent_id)
        return len(parent_ids)

    def _refresh_parent(self, parent_id: str) -> None:
        if not parent_id:
            return
        pending = self._parent_refresh_batch.get()
        if pending is not None:
            pending.add(parent_id)
            return
        self._refresh_parent_now(parent_id)

    def _refresh_parent_now(self, parent_id: str) -> None:
        """Finalize cached parent aggregates in constant time."""
        probe = self._parent_refresh_probe
        if probe is not None:
            probe["refreshes"] += 1
            started = monotonic()
        else:
            started = 0.0
        self._finalize_parent(parent_id)
        if probe is not None:
            probe["elapsed_seconds"] += monotonic() - started

    @asynccontextmanager
    async def admit_file_task(self, task_id: str) -> AsyncIterator[FileTask]:
        task = self._require_task(task_id)
        ticket = self._task_tickets.get(task_id)
        if ticket is None:
            raise RuntimeError("File task has no disk admission ticket")
        owner = current_task()
        if owner is not None:
            self._task_owners[task_id] = owner
        try:
            async with _ingestion_upload_slot(ticket):
                task.current_reserved_bytes = disk_lease_budget()
                self._invalidate_task_snapshot(task_id)
                if task.status in {FileTaskStatus.PENDING, FileTaskStatus.WAITING_FOR_DISK_CAPACITY}:
                    self._apply_transition(task, FileTaskStatus.ADMITTED, message="Admitted")
                yield task
        except ReservationSizeChanged:
            if task.status not in TERMINAL_TASK_STATUSES:
                self._apply_transition(
                    task, FileTaskStatus.WAITING_FOR_DISK_CAPACITY,
                    message="Source size changed; re-queued for disk capacity",
                )
            raise
        except CancelledError:
            if task.status not in TERMINAL_TASK_STATUSES:
                self._apply_transition(task, FileTaskStatus.CANCELLED, message="Cancelled")
            raise
        finally:
            task.current_reserved_bytes = 0
            self._invalidate_task_snapshot(task_id)
            if task.status not in TERMINAL_TASK_STATUSES and task.status != FileTaskStatus.WAITING_FOR_DISK_CAPACITY:
                self._apply_transition(
                    task, FileTaskStatus.FAILED, error="Task exited without a terminal status",
                    error_type="IncompleteTask", message="Task failed",
                )
            self._task_tickets.pop(task_id, None)
            if self._task_owners.get(task_id) is owner:
                self._task_owners.pop(task_id, None)
            self._finalize_parent(task.parent_source_job_id)

    async def snapshot(self, *, username: str | None = None,
                       user_id: str | None = None) -> dict[str, object]:
        """Return detached API records with live queue ranks and reservation values."""
        positions = await _queue_positions()
        active: list[dict[str, object]] = []
        waiting: list[dict[str, object]] = []
        tasks: list[dict[str, object]] = []
        for task in self._file_tasks.values():
            if ((username is not None and task.username != username)
                    or (user_id is not None and task.user_id != user_id)):
                continue
            position = positions.get(task.task_id, 0)
            lease = _active_leases.get(task.task_id)
            reserved = lease.budget if lease is not None else 0
            if task.queue_position != position:
                task.queue_position = position
                self._invalidate_task_snapshot(task.task_id)
            if task.current_reserved_bytes != reserved:
                task.current_reserved_bytes = reserved
                self._invalidate_task_snapshot(task.task_id)
            value = dict(self._serialize_task(task))
            # The cached metadata must not be exposed to API callers or other
            # in-process consumers that may mutate nested response values.
            from copy import deepcopy
            value["metadata"] = deepcopy(value["metadata"])
            tasks.append(value)
            if lease is not None or task.status in {
                FileTaskStatus.ADMITTED, FileTaskStatus.DOWNLOADING,
                FileTaskStatus.PROCESSING, FileTaskStatus.UPLOADING,
            }:
                active.append(value)
            elif task.status not in TERMINAL_TASK_STATUSES:
                waiting.append(value)

        parents: list[dict[str, object]] = []
        for parent in self._parent_jobs.values():
            if ((username is not None and parent.username != username)
                    or (user_id is not None and parent.user_id != user_id)):
                continue
            value = dict(self._serialize_parent(parent))
            from copy import deepcopy
            value["metadata"] = deepcopy(value["metadata"])
            parents.append(value)

        return {
            "active_tasks": active,
            "waiting_tasks": waiting,
            "tasks": tasks,
            "parent_jobs": parents,
            "captured_at": datetime.now(timezone.utc).isoformat(),
        }

    async def queue_positions(self) -> dict[str, int]:
        return await _queue_positions()

    async def grow_reservation(self, required_total: int) -> int:
        return await grow_staging_reservation(required_total)

    async def capacity(self) -> int:
        return await available_disk_capacity()

    def current_reservation(self) -> int:
        return disk_lease_budget()


# One process-wide manager owns all task and disk-admission state.
upload_manager = UploadManager()
