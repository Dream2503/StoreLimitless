"""Shared on-disk stored-chunk cache and its synchronized LRU index."""
from __future__ import annotations

from asyncio import Lock, to_thread
from collections import OrderedDict
from pathlib import Path
from shutil import rmtree
from time import monotonic

from core.resources.manager import resource_manager
from typing import cast

CACHE: OrderedDict[str, tuple[int, float]] = OrderedDict()
CACHE_SIZE: int = 0
CACHE_LOCK: Lock | None = None
# Serializes cache-file creation with an explicit cache clear operation.
CACHE_IO_LOCK: Lock = Lock()


def lock() -> Lock:
    """Return the lazily initialized async lock protecting cache metadata."""

    global CACHE_LOCK

    if CACHE_LOCK is None:
        CACHE_LOCK = Lock()

    return cast("Lock", CACHE_LOCK)


def part_path(cache_dir: Path, fid: str, part: int) -> Path:
    """Build the deterministic on-disk path for one cached file part."""

    if part < 0:
        raise ValueError("Cache part index cannot be negative")

    if not fid or Path(fid).name != fid or fid in {".", ".."}:
        raise ValueError("Invalid file cache identifier")

    return cache_dir / fid / f"part_{part:08d}"


async def update_cache_entry(path: str, size: int | None, cache_limit: int) -> None:
    """Insert, refresh, or remove a cache-index entry and enforce the cache size limit."""

    global CACHE_SIZE

    async with lock():
        old: tuple[int, float] | None = CACHE.pop(path, None)

        if old is not None:
            CACHE_SIZE -= old[0]

        if size is None:
            return

        CACHE[path] = (size, monotonic())
        CACHE_SIZE += size
        await evict(cache_limit)


async def evict(cache_limit: int) -> None:
    """Remove least-recently-used cached parts until the cache fits within its limit."""

    global CACHE_SIZE

    while CACHE_SIZE > cache_limit and CACHE:
        key: str
        size: int
        key, (size, _) = CACHE.popitem(last=False)
        path: Path = Path(key)

        try:
            path.unlink(missing_ok=True)

            try:
                path.parent.rmdir()

            except OSError:
                pass

        finally:
            CACHE_SIZE -= size


async def restore_cache_index(cache_dir: Path, cache_limit: int) -> None:
    """Restore an LRU index bounded by the disk-cache byte limit."""
    global CACHE_SIZE

    def scan_cache() -> list[tuple[float, str, int]]:
        """Keep newest eligible entries that fit without reading payload bytes."""
        newest: list[tuple[float, str, int]] = []
        retained_bytes = 0
        if cache_limit <= 0:
            return newest
        try:
            for parent in cache_dir.iterdir():
                if not parent.is_dir():
                    continue
                try:
                    for path in parent.iterdir():
                        try:
                            if not path.is_file():
                                continue
                            stat_result = path.stat()
                            size = stat_result.st_size
                            if size <= 0 or size > cache_limit:
                                continue
                        except OSError:
                            continue
                        entry = (stat_result.st_mtime, str(path), size)
                        index = 0
                        while index < len(newest) and newest[index][0] > entry[0]:
                            index += 1
                        newest.insert(index, entry)
                        retained_bytes += size
                        while retained_bytes > cache_limit and newest:
                            _, _, removed_size = newest.pop()
                            retained_bytes -= removed_size
                except OSError:
                    continue
        except OSError:
            pass
        newest.reverse()
        return newest

    cache_dir.mkdir(parents=True, exist_ok=True)
    estimated_bytes = max(1 * 1024 * 1024, min(max(0, cache_limit), 64 * 1024 * 1024))
    async with resource_manager.reservation(
        estimated_bytes,
        category="cache_index_restore",
        priority=40,
    ) as memory_reservation:
        entries = await to_thread(scan_cache)
        actual_estimate = min(estimated_bytes, len(entries) * 512)
        async with lock():
            CACHE.clear()
            CACHE_SIZE = 0
            for _, path, size in entries:
                CACHE[path] = (size, monotonic())
                CACHE_SIZE += size
            await evict(cache_limit)
        await resource_manager.observe(memory_reservation, actual_estimate)




async def clear_cache_directory(cache_dir: Path) -> tuple[int, int]:
    """Remove only disposable downloaded chunks and reset the in-memory LRU index."""

    global CACHE_SIZE

    def clear_directory() -> tuple[int, int]:
        file_count = 0
        total_bytes = 0
        if cache_dir.is_dir():
            for parent in cache_dir.iterdir():
                if not parent.is_dir():
                    continue
                try:
                    for path in parent.iterdir():
                        try:
                            if path.is_file():
                                file_count += 1
                                total_bytes += path.stat().st_size
                        except OSError:
                            continue
                except OSError:
                    continue
        if cache_dir.exists():
            rmtree(cache_dir)
        cache_dir.mkdir(parents=True, exist_ok=True)
        return file_count, total_bytes

    # Serialize against active cache writes, then reset the LRU index. This
    # This lock is intentionally separate from transfer/session and process-memory state locks.
    async with CACHE_IO_LOCK:
        file_count, total_bytes = await to_thread(clear_directory)
        async with lock():
            CACHE.clear()
            CACHE_SIZE = 0

    return file_count, total_bytes
