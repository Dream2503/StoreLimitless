"""Bounded, reusable executors for synchronous blocking I/O.

The default asyncio executor remains available for long-lived stream iterator
reads. This pool is for finite filesystem, PostgreSQL and metadata operations.
"""
from __future__ import annotations

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from threading import Lock, current_thread
from typing import Any, Callable, TypeVar

T = TypeVar("T")
_MIN_WORKERS = 2
_MAX_WORKERS = 16
_DEFAULT_WORKERS = 6
_executor: ThreadPoolExecutor | None = None
_executor_guard = Lock()
_pending = 0
_active = 0
_completed = 0
_failed = 0


def configured_worker_count() -> int:
    """Return a conservative multi-worker pool size, bounded for small hosts."""
    try:
        requested = int(os.environ.get("STORELIMITLESS_IO_THREADS", _DEFAULT_WORKERS))
    except (TypeError, ValueError):
        requested = _DEFAULT_WORKERS
    cpu_count = os.cpu_count() or _MIN_WORKERS
    automatic = max(_MIN_WORKERS, min(_DEFAULT_WORKERS, cpu_count))
    return max(_MIN_WORKERS, min(_MAX_WORKERS, requested if requested > 0 else automatic))


def initialize() -> ThreadPoolExecutor:
    """Create one reusable process-wide blocking-I/O pool."""
    global _executor
    with _executor_guard:
        if _executor is None:
            _executor = ThreadPoolExecutor(
                max_workers=configured_worker_count(),
                thread_name_prefix="storelimitless-io",
            )
        return _executor


def metrics() -> dict[str, int | bool]:
    """Return bounded scalar counters without retaining futures or worker objects."""
    with _executor_guard:
        executor = _executor
        thread_count = len(getattr(executor, "_threads", ())) if executor else 0
        queue = getattr(executor, "_work_queue", None) if executor else None
        pending = max(0, int(queue.qsize())) if queue is not None else 0
        return {
            "io_executor_initialized": executor is not None,
            "io_executor_workers_configured": executor._max_workers if executor else configured_worker_count(),
            "io_executor_threads": thread_count,
            "io_executor_active": _active,
            "io_executor_pending": pending,
            "io_executor_submitted": _completed + _failed + _active + pending,
            "io_executor_completed": _completed,
            "io_executor_failed": _failed,
        }


async def run(function: Callable[..., T], /, *args: Any, **kwargs: Any) -> T:
    """Execute one finite blocking-I/O operation on the reusable bounded pool."""
    global _active, _completed, _failed
    loop = asyncio.get_running_loop()
    executor = initialize()
    call = partial(function, *args, **kwargs)

    def invoke() -> T:
        global _active, _completed, _failed
        with _executor_guard:
            _active += 1
        try:
            value = call()
        except BaseException:
            with _executor_guard:
                _failed += 1
            raise
        else:
            with _executor_guard:
                _completed += 1
            return value
        finally:
            with _executor_guard:
                _active -= 1

    return await loop.run_in_executor(executor, invoke)


async def shutdown(*, wait: bool = True) -> None:
    """Drain and close the pool; safe to call repeatedly."""
    global _executor
    with _executor_guard:
        executor, _executor = _executor, None
    if executor is not None:
        await asyncio.to_thread(executor.shutdown, wait=wait, cancel_futures=False)


