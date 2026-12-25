"""Authenticated live host and StoreLimitless process metrics."""

from __future__ import annotations

import os
import platform
import shutil
import time
from pathlib import Path
from threading import Lock

from fastapi import APIRouter, Depends

from backend.server.jwt_handler import get_current_username

router = APIRouter()
_lock = Lock()
_previous: dict[str, object] = {}


def _read_proc_stat() -> tuple[int, int] | None:
    try:
        fields = Path("/proc/stat").read_text().splitlines()[0].split()[1:]
        values = [int(value) for value in fields]
        total = sum(values)
        idle = values[3] + (values[4] if len(values) > 4 else 0)
        return total, idle
    except (OSError, ValueError, IndexError):
        return None


def _read_process() -> dict[str, object]:
    """Read this Python process with procfs and portable Android fallbacks."""
    pid = os.getpid()
    result: dict[str, object] = {
        "pid": pid, "name": "StoreLimitless", "cpu_percent": None,
        "memory_bytes": None, "virtual_memory_bytes": None,
        "threads": None, "open_fds": None, "uptime_seconds": None,
        "state": "UNKNOWN", "process_state": None,
    }
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                result["memory_bytes"] = int(line.split()[1]) * 1024
            elif line.startswith("VmSize:"):
                result["virtual_memory_bytes"] = int(line.split()[1]) * 1024
            elif line.startswith("Threads:"):
                result["threads"] = int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    try:
        result["threads"] = len(os.listdir("/proc/self/task"))
    except OSError:
        try:
            import threading
            result["threads"] = threading.active_count()
        except Exception:
            pass
    try:
        result["open_fds"] = len(os.listdir("/proc/self/fd"))
    except OSError:
        pass
    try:
        stat = Path("/proc/self/stat").read_text().strip()
        close = stat.rfind(")")
        fields = stat[close + 2:].split() if close >= 0 else []
        if len(fields) >= 20:
            state = fields[0]
            result["process_state"] = state
            result["state"] = "running" if state not in {"Z", "X"} else "stopped"
            clock_ticks = int(os.sysconf("SC_CLK_TCK"))
            start_ticks = int(fields[19])
            uptime_fields = Path("/proc/uptime").read_text().split()
            if clock_ticks > 0 and uptime_fields:
                result["uptime_seconds"] = max(0, int(float(uptime_fields[0]) - start_ticks / clock_ticks))
            ticks = int(fields[11]) + int(fields[12])
            now = time.monotonic()
            with _lock:
                previous = _previous.get("process_cpu")
                _previous["process_cpu"] = (ticks, now)
            if isinstance(previous, tuple):
                old_ticks, old_time = previous
                elapsed = max(0.001, now - old_time)
                result["cpu_percent"] = round(max(0.0, (ticks - old_ticks) / clock_ticks / elapsed * 100), 1)
            result["virtual_memory_bytes"] = max(0, int(fields[20]))
    except (OSError, ValueError, IndexError, KeyError, TypeError):
        pass
    try:
        import resource
        usage = resource.getrusage(resource.RUSAGE_SELF)
        now = time.monotonic()
        cpu_seconds = float(usage.ru_utime) + float(usage.ru_stime)
        with _lock:
            previous = _previous.get("process_cpu_seconds")
            _previous["process_cpu_seconds"] = (cpu_seconds, now)
            started = _previous.setdefault("process_started_monotonic", now)
        if isinstance(previous, tuple):
            old_cpu, old_time = previous
            elapsed = max(0.001, now - old_time)
            result["cpu_percent"] = round(max(0.0, (cpu_seconds - old_cpu) / elapsed * 100), 1)
        if result["uptime_seconds"] is None:
            result["uptime_seconds"] = max(0, int(now - float(started)))
        if result["memory_bytes"] is None:
            rss = max(0, int(getattr(usage, "ru_maxrss", 0) or 0))
            result["memory_bytes"] = rss * 1024
    except (ImportError, OSError, ValueError, AttributeError, TypeError):
        pass
    if result["state"] == "UNKNOWN":
        result["state"] = "running"
        result["process_state"] = "running"
    return result

def _read_memory() -> dict[str, int | float]:
    values: dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, raw = line.split(":", 1)
            if key in {"MemTotal", "MemAvailable", "SwapTotal", "SwapFree"}:
                values[key] = int(raw.strip().split()[0]) * 1024
    except (OSError, ValueError, IndexError):
        return {}
    total = values.get("MemTotal", 0)
    available = values.get("MemAvailable", 0)
    swap_total = values.get("SwapTotal", 0)
    swap_free = values.get("SwapFree", 0)
    return {
        "total_bytes": total,
        "used_bytes": max(0, total - available),
        "percent": round((total - available) / total * 100, 1) if total else 0.0,
        "swap_total_bytes": swap_total,
        "swap_used_bytes": max(0, swap_total - swap_free),
        "swap_percent": round((swap_total - swap_free) / swap_total * 100, 1) if swap_total else 0.0,
    }


def _read_network() -> dict[str, object]:
    try:
        lines = Path("/proc/net/dev").read_text().splitlines()[2:]
    except OSError:
        return {"interface": None, "download_bytes_per_second": None, "upload_bytes_per_second": None}
    counters: dict[str, tuple[int, int]] = {}
    for line in lines:
        if ":" not in line:
            continue
        name, raw = line.split(":", 1)
        parts = raw.split()
        if len(parts) >= 9:
            counters[name.strip()] = (int(parts[0]), int(parts[8]))
    # Prefer the default route interface; otherwise select the busiest non-loopback interface.
    interface = None
    try:
        for line in Path("/proc/net/route").read_text().splitlines()[1:]:
            fields = line.split()
            if len(fields) > 3 and fields[1] == "00000000" and int(fields[3], 16) & 1:
                interface = fields[0]
                break
    except (OSError, ValueError):
        pass
    if interface not in counters:
        candidates = {key: value for key, value in counters.items() if key != "lo"}
        interface = max(candidates, key=lambda key: sum(candidates[key])) if candidates else None
    if interface is None:
        return {"interface": None, "download_bps": None, "upload_bps": None}
    rx, tx = counters[interface]
    now = time.monotonic()
    with _lock:
        previous = _previous.get("network")
        _previous["network"] = (rx, tx, now)
    download = upload = None
    if isinstance(previous, tuple):
        old_rx, old_tx, old_time = previous
        elapsed = now - old_time
        if elapsed > 0:
            download = max(0, int((rx - old_rx) / elapsed))
            upload = max(0, int((tx - old_tx) / elapsed))
    return {"interface": interface, "download_bytes_per_second": download, "upload_bytes_per_second": upload}


def _system_cpu_percent() -> float | None:
    current = _read_proc_stat()
    if current is None:
        return None
    with _lock:
        previous = _previous.get("system_cpu")
        _previous["system_cpu"] = current
    if not isinstance(previous, tuple):
        return None
    total_delta = current[0] - previous[0]
    idle_delta = current[1] - previous[1]
    return round(max(0.0, (total_delta - idle_delta) / total_delta * 100), 1) if total_delta > 0 else 0.0


def _health(cpu: float | None, memory: float, disk: float, swap: float, process: dict[str, object]) -> str:
    if process.get("state") not in {"running", "S", "R", "D", "I"}:
        return "degraded"
    disk_known = isinstance(disk, (int, float))
    if (disk_known and disk >= 95) or memory >= 95 or (cpu is not None and cpu >= 95):
        return "critical"
    if (disk_known and disk >= 85) or memory >= 85 or swap >= 75 or (cpu is not None and cpu >= 85):
        return "warning"
    return "healthy"


@router.get("/server-status")
async def server_status(_: str = Depends(get_current_username)) -> dict[str, object]:
    """Return read-only host and application metrics for the authenticated dashboard."""
    memory = _read_memory()
    # Android / is the app sandbox, not device-wide storage capacity.
    if os.environ.get("STORELIMITLESS_ANDROID_RUNTIME") == "1" or platform.system() == "Android":
        disk = {"total_bytes": None, "used_bytes": None, "free_bytes": None, "percent": None}
    else:
        try:
            disk_usage = shutil.disk_usage(Path("/"))
            disk = {
                "total_bytes": disk_usage.total,
                "used_bytes": disk_usage.used,
                "free_bytes": disk_usage.free,
                "percent": round(disk_usage.used / disk_usage.total * 100, 1) if disk_usage.total else None,
            }
        except OSError:
            disk = {"total_bytes": None, "used_bytes": None, "free_bytes": None, "percent": None}
    try:
        load = list(os.getloadavg())
    except (AttributeError, OSError):
        load = []
    try:
        uptime = float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        uptime = None
    process = _read_process()
    cpu = _system_cpu_percent()
    network = _read_network()
    health = _health(
        cpu,
        float(memory.get("percent", 0)),
        float(disk.get("percent", 0)),
        float(memory.get("swap_percent", 0)),
        process,
    )
    return {
        "service": "StoreLimitless",
        "status": health,
        "sampled_at": time.time(),
        "host": {
            "hostname": platform.node(),
            "os": platform.platform(),
            "uptime_seconds": int(uptime) if uptime is not None else None,
            "cpu_cores": os.cpu_count(),
            "load_average": load,
        },
        "application": process,
        "resources": {"cpu_percent": cpu, "memory": memory, "disk": disk, "network": network},
    }
