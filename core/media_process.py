"""Shared subprocess supervision and bounded media-process admission.

Acquire the Upload Manager staging-disk lease first. Media operations then take
one process-wide slot and a Resource Manager reservation immediately before
starting yt-dlp, FFmpeg, FFprobe, or Android's native muxer.
"""
from __future__ import annotations

import asyncio
import os
import signal
import subprocess
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable, TypeVar

from core.resources.manager import resource_manager

MIB = 1024 * 1024
DEFAULT_MEDIA_SLOTS = 2
MAX_MEDIA_SLOTS = 4
DEFAULT_LOG_TAIL_BYTES = 64 * 1024
MAX_LOG_TAIL_BYTES = 256 * 1024
MAX_METADATA_STDOUT_BYTES = 1024 * 1024
T = TypeVar("T")

_media_slots: asyncio.Semaphore | None = None
_media_slots_loop: asyncio.AbstractEventLoop | None = None
_media_slots_limit = 0
_media_active = 0


def _bounded_env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


def media_slot_limit() -> int:
    """Global upper bound for all simultaneous media and metadata operations."""
    return _bounded_env_int("STORELIMITLESS_MEDIA_CONCURRENCY", DEFAULT_MEDIA_SLOTS, 1, MAX_MEDIA_SLOTS)


def media_metrics() -> dict[str, int]:
    """Expose scalar media admission counts without retaining tasks or processes."""
    return {
        "media_concurrency_limit": media_slot_limit(),
        "media_active_operations": _media_active,
    }


def _semaphore() -> asyncio.Semaphore:
    global _media_slots, _media_slots_loop, _media_slots_limit
    loop = asyncio.get_running_loop()
    limit = media_slot_limit()
    if _media_slots is None or _media_slots_loop is not loop:
        _media_slots = asyncio.Semaphore(limit)
        _media_slots_loop = loop
        _media_slots_limit = limit
    elif _media_slots_limit != limit:
        # Runtime changes take effect only when no operation owns a slot.
        # Otherwise retain the existing semaphore until the current group drains.
        if _media_active == 0:
            _media_slots = asyncio.Semaphore(limit)
            _media_slots_limit = limit
    return _media_slots


@asynccontextmanager
async def media_operation(
    *,
    category: str,
    reservation_bytes: int,
    priority: int = 50,
    timeout: float | None = None,
) -> AsyncIterator[None]:
    """Acquire one global media slot and its RAM reservation, cancellation-safe."""
    global _media_active
    semaphore = _semaphore()
    if timeout is None:
        await semaphore.acquire()
    else:
        await asyncio.wait_for(semaphore.acquire(), timeout=max(0.0, timeout))
    _media_active += 1
    try:
        async with resource_manager.reservation(
            reservation_bytes,
            category=category,
            priority=priority,
            timeout=timeout,
        ):
            yield
    finally:
        _media_active = max(0, _media_active - 1)
        semaphore.release()


async def run_blocking_drained(function: Callable[..., T], /, *args: Any, **kwargs: Any) -> T:
    """Run synchronous media work in a thread and drain it before cancellation exits.

    Cancelling asyncio.to_thread() does not stop the worker thread. Keep the
    caller's admission slot and RAM reservation until the native/third-party
    operation has truly returned.
    """
    task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


class BoundedTail:
    """Retain only the most recent bytes from a potentially chatty child process."""

    __slots__ = ("limit", "_data", "truncated")

    def __init__(self, limit: int = DEFAULT_LOG_TAIL_BYTES) -> None:
        self.limit = max(1024, min(MAX_LOG_TAIL_BYTES, int(limit)))
        self._data = bytearray()
        self.truncated = False

    def append(self, chunk: bytes) -> None:
        if not chunk:
            return
        if len(chunk) >= self.limit:
            self._data[:] = chunk[-self.limit:]
            self.truncated = True
            return
        excess = len(self._data) + len(chunk) - self.limit
        if excess > 0:
            del self._data[:excess]
            self.truncated = True
        self._data.extend(chunk)

    def getvalue(self) -> bytes:
        return bytes(self._data)


@dataclass(slots=True)
class ProcessResult:
    returncode: int
    stdout: bytes
    stderr: bytes
    stdout_truncated: bool = False
    stderr_truncated: bool = False


class MediaProcessError(RuntimeError):
    def __init__(self, returncode: int, stderr: bytes = b"") -> None:
        self.returncode = int(returncode)
        self.stderr_tail = stderr
        super().__init__(f"Media process exited with status {self.returncode}")


async def _drain_pipe(
    stream: asyncio.StreamReader,
    tail: BoundedTail,
    *,
    retain_prefix: int = 0,
) -> bytes:
    prefix = bytearray()
    while True:
        chunk = await stream.read(16 * 1024)
        if not chunk:
            break
        tail.append(chunk)
        if retain_prefix > len(prefix):
            prefix.extend(chunk[:retain_prefix - len(prefix)])
    return bytes(prefix)


async def terminate_process(
    process: asyncio.subprocess.Process,
    *,
    grace_seconds: float = 2.0,
) -> None:
    """Terminate a media process group, escalate if necessary, and reap the child."""
    if process.returncode is not None:
        return
    try:
        if os.name == "nt":
            process.terminate()
        else:
            os.killpg(process.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            process.terminate()
        except ProcessLookupError:
            pass
    try:
        await asyncio.wait_for(process.wait(), timeout=max(0.1, grace_seconds))
    except asyncio.TimeoutError:
        try:
            if os.name == "nt":
                process.kill()
            else:
                os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.wait()


async def run_media_process(
    *command: str,
    timeout: float = 120.0,
    log_tail_bytes: int = DEFAULT_LOG_TAIL_BYTES,
    stdout_limit: int = 0,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    check: bool = False,
) -> ProcessResult:
    """Run a child with continuously drained pipes and bounded output retention.

    By default stdout is drained but not retained. FFprobe opts into a one-MiB
    stdout prefix for its small JSON metadata response. Stderr is always a
    bounded tail, so logs cannot grow with media duration or file size.
    """
    if not command or not command[0]:
        raise ValueError("A media executable is required")
    stdout_tail = BoundedTail(log_tail_bytes)
    stderr_tail = BoundedTail(log_tail_bytes)
    spawn_options: dict[str, object] = (
        {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
        if os.name == "nt" else {"start_new_session": True}
    )
    process = None
    stdout_task = None
    stderr_task = None
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=env,
            **spawn_options,
        )
        assert process.stdout is not None and process.stderr is not None
        stdout_task = asyncio.create_task(
            _drain_pipe(
                process.stdout,
                stdout_tail,
                retain_prefix=max(0, int(stdout_limit)),
            ),
            name="storelimitless-media-stdout",
        )
        stderr_task = asyncio.create_task(
            _drain_pipe(process.stderr, stderr_tail),
            name="storelimitless-media-stderr",
        )
        await asyncio.wait_for(process.wait(), timeout=max(0.1, timeout))
        stdout = await stdout_task
        await stderr_task
        result = ProcessResult(
            returncode=int(process.returncode or 0),
            stdout=stdout,
            stderr=stderr_tail.getvalue(),
            stdout_truncated=stdout_tail.truncated,
            stderr_truncated=stderr_tail.truncated,
        )
        if check and result.returncode:
            raise MediaProcessError(result.returncode, result.stderr)
        return result
    except BaseException:
        if process is not None and process.returncode is None:
            await asyncio.shield(terminate_process(process))
        tasks = [task for task in (stdout_task, stderr_task) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def run_ffprobe_json(*command: str, timeout: float = 20.0) -> ProcessResult:
    """Run FFprobe with bounded JSON stdout and a bounded diagnostic tail."""
    return await run_media_process(
        *command,
        timeout=timeout,
        stdout_limit=MAX_METADATA_STDOUT_BYTES,
        check=False,
    )
