"""Tests for cache-index restoration under global RAM admission."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import cache
from core.resources.manager import MemoryResourceManager, ResourceManagerConfig

MIB = 1024 * 1024


class CacheMemoryAdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        config = ResourceManagerConfig(
            budget_bytes=512 * MIB,
            emergency_headroom_bytes=256 * MIB,
            minimum_available_bytes=64 * MIB,
            elevated_available_bytes=512 * MIB,
            high_available_bytes=320 * MIB,
            critical_available_bytes=192 * MIB,
            elevated_process_rss_bytes=384 * MIB,
            high_process_rss_bytes=448 * MIB,
            critical_process_rss_bytes=512 * MIB,
        )
        self.environment = {
            "system_available_bytes": 1024 * MIB,
            "cgroup_available_bytes": None,
            "effective_available_bytes": 1024 * MIB,
            "process_rss_bytes": 2 * MIB,
            "system_total_bytes": 2048 * MIB,
        }
        self.manager = MemoryResourceManager(config, memory_reader=lambda: self.environment.copy())
        self.original_manager = cache.resource_manager
        cache.resource_manager = self.manager
        async with cache.lock():
            cache.CACHE.clear()
            cache.CACHE_SIZE = 0
        self.temp = tempfile.TemporaryDirectory()
        self.cache_dir = Path(self.temp.name)

    async def asyncTearDown(self):
        async with cache.lock():
            cache.CACHE.clear()
            cache.CACHE_SIZE = 0
        cache.resource_manager = self.original_manager
        self.temp.cleanup()

    async def test_cache_index_restore_reserves_before_scan_and_releases_after_index(self):
        first = self.cache_dir / "file-a" / "part_00000001"
        second = self.cache_dir / "file-b" / "part_00000002"
        first.parent.mkdir()
        second.parent.mkdir()
        first.write_bytes(b"payload-a")
        second.write_bytes(b"payload-b")

        original_to_thread = cache.to_thread
        calls = 0

        async def observe_scan(function, *args, **kwargs):
            nonlocal calls
            calls += 1
            if getattr(function, "__name__", "") == "scan_cache":
                self.assertEqual(self.manager.reserved_bytes, MIB)
            return await original_to_thread(function, *args, **kwargs)

        with patch.object(cache, "to_thread", side_effect=observe_scan):
            await cache.restore_cache_index(self.cache_dir, 1024)

        self.assertEqual(calls, 2)
        self.assertEqual(len(cache.CACHE), 2)
        self.assertEqual(cache.CACHE_SIZE, len(b"payload-a") + len(b"payload-b"))
        self.assertEqual(self.manager.reserved_bytes, 0)

    async def test_empty_cache_still_uses_small_bounded_restore_reservation(self):
        original_to_thread = cache.to_thread
        async def observe_scan(function, *args, **kwargs):
            if getattr(function, "__name__", "") == "scan_cache":
                self.assertEqual(self.manager.reserved_bytes, MIB)
            return await original_to_thread(function, *args, **kwargs)

        with patch.object(cache, "to_thread", side_effect=observe_scan):
            await cache.restore_cache_index(self.cache_dir, 1024)
        self.assertEqual(self.manager.reserved_bytes, 0)
        self.assertEqual(cache.CACHE_SIZE, 0)


    async def test_restore_keeps_newest_entries_within_disk_limit_without_reading(self):
        oldest = self.cache_dir / "old" / "part_00000001"
        newest = self.cache_dir / "new" / "part_00000002"
        oldest.parent.mkdir()
        newest.parent.mkdir()
        oldest.write_bytes(b"old!")
        newest.write_bytes(b"new!")
        import os
        os.utime(oldest, (100, 100))
        os.utime(newest, (200, 200))

        with patch.object(Path, "read_bytes", side_effect=AssertionError("cache restore read payload")):
            await cache.restore_cache_index(self.cache_dir, 4)

        self.assertEqual(list(cache.CACHE), [str(newest)])
        self.assertEqual(cache.CACHE_SIZE, 4)
        self.assertTrue(oldest.exists())
        self.assertTrue(newest.exists())

    async def test_clear_directory_counts_incrementally(self):
        first = self.cache_dir / "a" / "part"
        second = self.cache_dir / "b" / "part"
        first.parent.mkdir()
        second.parent.mkdir()
        first.write_bytes(b"123")
        second.write_bytes(b"4567")
        self.assertEqual(await cache.clear_cache_directory(self.cache_dir), (2, 7))
        self.assertEqual(list(self.cache_dir.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
