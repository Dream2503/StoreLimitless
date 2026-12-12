"""Opt-in, bounded process memory diagnostics for StoreLimitless.

The sampler is deliberately read-only and has no mandatory third-party
dependencies. Linux /proc provides RSS/PSS/anonymous memory where available;
tracemalloc is enabled only by an explicit request. A small ring buffer bounds
sampling history. No payloads, user data, URLs, or credentials are retained.
"""
from __future__ import annotations

import asyncio
import gc
import os
import platform
import threading
import tracemalloc
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_DEFAULT_HISTORY = 120
_MAX_HISTORY = 600
_MAX_SNAPSHOT_FRAMES = 25
_TRACEMALLOC_EXCLUSIONS = (
    tracemalloc.Filter(False, "*/core/memory_profile.py", all_frames=True),
    tracemalloc.Filter(False, "*/scripts/benchmarks/memory_profile.py", all_frames=True),
    tracemalloc.Filter(False, "*/tracemalloc.py", all_frames=True),
)


def _read_proc_status() -> dict[str, int]:
    """Read Linux VmRSS and thread count without importing psutil."""
    result: dict[str, int] = {}
    try:
        for line in Path("/proc/self/status").read_text(encoding="ascii").splitlines():
            key, _, value = line.partition(":")
            if key in {"VmRSS", "VmSize"}:
                fields = value.split()
                if fields:
                    result[key.casefold()] = int(fields[0]) * 1024
            elif key == "Threads":
                fields = value.split()
                if fields:
                    result["threads"] = int(fields[0])
    except (OSError, ValueError):
        pass
    return result


def _read_smaps_rollup() -> dict[str, int]:
    """Read aggregate PSS and anonymous resident pages on Linux."""
    result: dict[str, int] = {}
    try:
        for line in Path("/proc/self/smaps_rollup").read_text(encoding="ascii").splitlines():
            key, _, value = line.partition(":")
            if key in {"Rss", "Pss", "Pss_Anon", "Private_Anon", "Anonymous"}:
                fields = value.split()
                if fields:
                    result[key.casefold()] = int(fields[0]) * 1024
    except (OSError, ValueError):
        pass
    return result


def _memory_manager_counts() -> dict[str, int] | None:
    """Return process-local key/lock cardinalities without traversing values."""
    try:
        from backend.database.state_store import MemoryManager
        state = getattr(MemoryManager, "_state", None)
        if state is None:
            return None
        return {
            "process_memory_initialized": True,
            "process_memory_entries": len(getattr(state, "_values", ())),
            "process_memory_expiry_entries": len(getattr(state, "_expires_at", ())),
            "process_memory_locks": len(getattr(state, "_locks", ())),
            "account_cache_locks": len(getattr(MemoryManager, "_account_cache_locks", ())),
        }
    except Exception:
        return None


def _upload_metrics() -> dict[str, int | None]:
    """Read the existing Discord scheduler's counters; never create its scheduler."""
    try:
        from core.discord_storage import Discord
        scheduler = Discord._upload_scheduler
        return {
            "discord_upload_limit": int(Discord.MAX_PARALLEL_UPLOADS),
            "discord_upload_active_slots": int(scheduler.active_count) if scheduler else 0,
            "discord_upload_waiting_admissions": int(scheduler.admitting_count) if scheduler else 0,
            "discord_upload_active_payloads": int(scheduler.active_payload_count) if scheduler else 0,
            "discord_upload_pending_parts": int(scheduler.pending_count) if scheduler else 0,
            "discord_upload_active_payload_bytes": int(scheduler.active_payload_bytes) if scheduler else 0,
            "discord_upload_peak_payload_bytes": int(scheduler.peak_payload_bytes) if scheduler else 0,
        }
    except Exception:
        return {
            "discord_upload_limit": 8,
            "discord_upload_active_slots": None,
            "discord_upload_active_payloads": None,
            "discord_upload_pending_parts": None,
            "discord_upload_active_payload_bytes": None,
            "discord_upload_peak_payload_bytes": None,
        }


def _application_counts() -> dict[str, int | None]:
    """Read cardinalities from existing registries without allocating copies."""
    result: dict[str, int | None] = {
        "file_tasks": None,
        "retained_file_tasks": None,
        "parent_tasks": None,
        "cache_index_entries": None,
        "cache_index_bytes": None,
        "torrent_sessions": None,
        "download_active_buffers": None,
        "download_buffer_bytes": None,
        "download_buffer_reserved_bytes": None,
        "source_download_active_buffers": None,
        "source_download_reserved_bytes": None,
        "torrent_session_reserved_bytes": None,
        "python_gc_tracked_objects": None,
    }
    try:
        from core.ingestion.queue import upload_manager
        result["file_tasks"] = len(upload_manager._file_tasks)
        result["retained_file_tasks"] = sum(
            1 for task in upload_manager._file_tasks.values()
            if getattr(getattr(task, "status", None), "value", "") in {
                "completed", "failed", "cancelled", "skipped",
            }
        )
        result["parent_tasks"] = len(upload_manager._parent_jobs)
    except Exception:
        pass
    try:
        memory_counts = _memory_manager_counts()
        if memory_counts:
            result.update(memory_counts)
    except Exception:
        pass
    try:
        from core import cache
        result["cache_index_entries"] = len(cache.CACHE)
        result["cache_index_bytes"] = int(cache.CACHE_SIZE)
    except Exception:
        pass
    try:
        from importlib.util import module_from_spec, spec_from_file_location
        executor_path = Path(__file__).resolve().parent / "runtime" / "io_executor.py"
        spec = spec_from_file_location("_storelimitless_io_executor_metrics", executor_path)
        if spec is not None and spec.loader is not None:
            module = module_from_spec(spec)
            spec.loader.exec_module(module)
            result.update(module.metrics())
    except Exception:
        pass
    # Resource reservations expose safe subsystem counts for the lifetime of
    # each worker/session/buffer. Reading these counters does not retain native
    # objects or change admission behavior.
    try:
        result["python_gc_tracked_objects"] = len(gc.get_objects())
    except (MemoryError, RuntimeError):
        result["python_gc_tracked_objects"] = None
    try:
        from core.resources.manager import ReservationState, resource_manager

        counts: dict[str, int] = {
            "torrent_sessions": 0,
            "torrent_session_reserved_bytes": 0,
            "download_active_buffers": 0,
            "download_buffer_reserved_bytes": 0,
            "source_download_active_buffers": 0,
            "source_download_reserved_bytes": 0,
        }
        for item in resource_manager._reservations.values():
            if item.state is not ReservationState.RESERVED:
                continue
            if item.category == "libtorrent_session":
                counts["torrent_sessions"] += 1
                counts["torrent_session_reserved_bytes"] += item.reserved_bytes
            elif item.category in {"discord_attachment_download", "discord_attachment_stream"}:
                counts["download_active_buffers"] += 1
                counts["download_buffer_reserved_bytes"] += item.reserved_bytes
            elif item.category == "source_download_buffer":
                counts["source_download_active_buffers"] += 1
                counts["source_download_reserved_bytes"] += item.reserved_bytes
        result.update(counts)
    except Exception:
        # Keep the fields unavailable during early startup/platform failures.
        pass
    return result

def _tracemalloc_summary(limit: int = _MAX_SNAPSHOT_FRAMES) -> dict[str, Any] | None:
    if not tracemalloc.is_tracing():
        return None
    try:
        current, peak = tracemalloc.get_traced_memory()
        snapshot = tracemalloc.take_snapshot().filter_traces(_TRACEMALLOC_EXCLUSIONS)
        top = snapshot.statistics("lineno")[:max(1, min(limit, 100))]
        return {
            "current_bytes": current,
            "peak_bytes": peak,
            "top_locations": [
                {
                    "location": str(item.traceback[0]),
                    "size_bytes": item.size,
                    "allocation_count": item.count,
                }
                for item in top
            ],
        }
    except (RuntimeError, MemoryError):
        return {"error": "tracemalloc snapshot unavailable"}


class MemoryProfiler:
    """Low-frequency sampler with bounded history and opt-in tracemalloc."""

    def __init__(self, *, interval_seconds: float = 30.0, history_limit: int = _DEFAULT_HISTORY):
        self.interval_seconds = max(5.0, float(interval_seconds))
        self.history_limit = max(1, min(int(history_limit), _MAX_HISTORY))
        self._history: deque[dict[str, Any]] = deque(maxlen=self.history_limit)
        self._task: asyncio.Task[None] | None = None
        self._lock = threading.Lock()

    @property
    def history_count(self) -> int:
        return len(self._history)

    def enable_tracemalloc(self, *, frames: int = 10) -> bool:
        """Enable tracing only when explicitly requested; never reset an active tracer."""
        if tracemalloc.is_tracing():
            return False
        tracemalloc.start(max(1, min(int(frames), 25)))
        return True

    def stop_tracemalloc(self) -> None:
        """Stop optional allocation tracing and discard its internal history."""
        if tracemalloc.is_tracing():
            tracemalloc.stop()

    def snapshot(self, *, include_tracemalloc: bool = False) -> dict[str, Any]:
        """Collect one bounded point-in-time sample; safe to call after cancellation."""
        proc = _read_proc_status()
        smaps = _read_smaps_rollup()
        try:
            counts = _application_counts()
        except Exception:
            counts = {
                "file_tasks": None, "parent_tasks": None,
                "cache_index_entries": None, "cache_index_bytes": None,
                "torrent_sessions": None, "download_active_buffers": None,
                "download_buffer_bytes": None,
            }
        try:
            counts.update(_upload_metrics())
        except Exception:
            counts["discord_upload_active_payloads"] = None
            counts["discord_upload_active_payload_bytes"] = None
        try:
            loop = asyncio.get_running_loop()
            task_count: int | None = len(asyncio.all_tasks(loop))
        except RuntimeError:
            task_count = None

        rss = smaps.get("rss", proc.get("vmrss"))
        sample: dict[str, Any] = {
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "platform": platform.system(),
            "pid": os.getpid(),
            "rss_bytes": rss,
            "pss_bytes": smaps.get("pss"),
            "anonymous_bytes": smaps.get("pss_anon", smaps.get("private_anon", smaps.get("anonymous"))),
            "private_anonymous_bytes": smaps.get("private_anon"),
            "python_gc_generation_counts": list(gc.get_count()),
            "python_gc_tracked_objects": len(gc.get_objects()),
            "active_threads": threading.active_count(),
            "os_thread_count": proc.get("threads"),
            "active_asyncio_tasks": task_count,
            "native_memory_attribution": "not_available_from_python_tracing",
            "resource_manager": self._resource_metrics(),
            "metrics": counts,
            "tracemalloc": _tracemalloc_summary() if include_tracemalloc else None,
        }
        return sample

    def _resource_metrics(self) -> dict[str, Any] | None:
        try:
            from core.resources.manager import ReservationState, resource_manager
            env = resource_manager._environment()
            reservations = [
                item for item in resource_manager._reservations.values()
                if item.state is ReservationState.RESERVED
            ]
            categories: dict[str, dict[str, int]] = {}
            for item in reservations:
                metric = categories.setdefault(item.category, {"count": 0, "reserved_bytes": 0, "observed_bytes": 0})
                metric["count"] += 1
                metric["reserved_bytes"] += item.reserved_bytes
                metric["observed_bytes"] += item.observed_bytes
            download = [
                item for item in reservations
                if item.category in {"discord_attachment_download", "discord_attachment_stream"}
            ]
            upload = [item for item in reservations if item.category == "discord_upload_payload"]
            torrent = [item for item in reservations if item.category == "libtorrent_session"]
            source = [item for item in reservations if item.category == "source_download_buffer"]
            media = [item for item in reservations if item.category in {
                "youtube_media_processing", "youtube_playlist_metadata", "youtube_size_metadata",
            "ffprobe_remote_metadata", "ffprobe_local_metadata",
            }]
            return {
                **env,
                "pressure": resource_manager.pressure.value,
                "budget_bytes": resource_manager.config.budget_bytes,
                "reserved_bytes": resource_manager.reserved_bytes,
                "reservation_count": len(reservations),
                "waiting_reservations_count": sum(
                    item.state.value == "WAITING" for item in resource_manager._reservations.values()
                ),
                "active_download_buffers": len(download),
                "download_reserved_bytes": sum(item.reserved_bytes for item in download),
                "active_upload_payload_reservations": len(upload),
                "upload_payload_reserved_bytes": sum(item.reserved_bytes for item in upload),
                "active_torrent_sessions": len(torrent),
                "torrent_session_reserved_bytes": sum(item.reserved_bytes for item in torrent),
                "active_source_download_buffers": len(source),
                "source_download_reserved_bytes": sum(item.reserved_bytes for item in source),
                "active_media_processing_reservations": len(media),
                "media_processing_reserved_bytes": sum(item.reserved_bytes for item in media),
                "reservation_categories": categories,
            }
        except Exception:
            return None
    def sample(self, *, include_tracemalloc: bool = False) -> dict[str, Any]:
        sample = self.snapshot(include_tracemalloc=include_tracemalloc)
        with self._lock:
            self._history.append(sample)
        return sample

    def history(self) -> list[dict[str, Any]]:
        """Return a bounded copy of sample metadata."""
        with self._lock:
            return list(self._history)

    def compare_tracemalloc(self, before: tracemalloc.Snapshot, *, limit: int = 20) -> list[dict[str, Any]]:
        """Compare a caller-owned snapshot to current allocations by source line."""
        if not tracemalloc.is_tracing():
            raise RuntimeError("tracemalloc must be enabled before taking allocation snapshots")
        after = tracemalloc.take_snapshot().filter_traces(_TRACEMALLOC_EXCLUSIONS)
        baseline = before.filter_traces(_TRACEMALLOC_EXCLUSIONS)
        differences = after.compare_to(baseline, "lineno")
        return [
            {
                "location": str(stat.traceback[0]),
                "size_diff_bytes": stat.size_diff,
                "allocation_count_diff": stat.count_diff,
            }
            for stat in differences[:max(1, min(int(limit), 100))]
        ]

    def allocation_snapshot(self) -> tracemalloc.Snapshot:
        """Take an explicit Python allocation snapshot; caller controls its lifetime."""
        if not tracemalloc.is_tracing():
            raise RuntimeError("Enable tracemalloc before requesting an allocation snapshot")
        return tracemalloc.take_snapshot()

    async def start(self) -> None:
        """Start opt-in periodic sampling; no task is created unless requested."""
        if self._task is not None and not self._task.done():
            return

        async def run() -> None:
            try:
                while True:
                    self.sample()
                    await asyncio.sleep(self.interval_seconds)
            except asyncio.CancelledError:
                raise

        self._task = asyncio.create_task(run(), name="storelimitless-memory-profiler")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


memory_profiler = MemoryProfiler()
