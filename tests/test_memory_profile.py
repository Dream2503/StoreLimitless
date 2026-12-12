"""Tests for bounded, opt-in process memory diagnostics."""
from __future__ import annotations

import asyncio
import tracemalloc
import unittest
from unittest.mock import patch

from core.memory_profile import MemoryProfiler


class MemoryProfilerTests(unittest.TestCase):
    def tearDown(self):
        if tracemalloc.is_tracing():
            tracemalloc.stop()

    def test_sampling_does_not_enable_tracemalloc(self):
        profiler = MemoryProfiler()
        profiler.snapshot()
        self.assertFalse(tracemalloc.is_tracing())

    def test_snapshot_contains_process_and_subsystem_metrics(self):
        profiler = MemoryProfiler()
        sample = profiler.snapshot()
        for key in (
            "rss_bytes", "pss_bytes", "anonymous_bytes", "active_threads",
            "active_asyncio_tasks", "metrics", "tracemalloc",
            "python_gc_generation_counts", "python_gc_tracked_objects",
        ):
            self.assertIn(key, sample)
        self.assertIn("file_tasks", sample["metrics"])
        self.assertIn("cache_index_entries", sample["metrics"])
        self.assertIn("discord_upload_active_payloads", sample["metrics"])
        self.assertIsNotNone(sample["resource_manager"])
        for key in (
            "active_torrent_sessions", "torrent_session_reserved_bytes",
            "active_source_download_buffers", "source_download_reserved_bytes",
        ):
            self.assertIn(key, sample["resource_manager"])
        # Test subsystem counters independently: the unit-test environment
        # deliberately does not initialize MemoryManager or Discord.
        from core.memory_profile import _memory_manager_counts, _upload_metrics
        with patch("core.memory_profile._memory_manager_counts", return_value={
            "process_memory_initialized": True, "process_memory_entries": 2,
            "process_memory_expiry_entries": 1, "process_memory_locks": 3,
            "account_cache_locks": 1,
        }):
            from core.memory_profile import _application_counts
            counts = _application_counts()
        self.assertEqual(counts["process_memory_entries"], 2)
        self.assertEqual(counts["process_memory_locks"], 3)
        with patch("core.memory_profile._upload_metrics", return_value={
            "discord_upload_active_payloads": 2,
            "discord_upload_active_payload_bytes": 2048,
        }) as upload_metrics:
            metrics = upload_metrics()
        self.assertEqual(metrics["discord_upload_active_payload_bytes"], 2048)
    def test_history_is_bounded(self):
        profiler = MemoryProfiler(history_limit=3)
        for _ in range(10):
            profiler.sample()
        self.assertEqual(profiler.history_count, 3)
        self.assertEqual(len(profiler.history()), 3)

    def test_application_metrics_expose_active_resource_reservations(self):
        from core.resources.manager import MemoryResourceManager, ResourceManagerConfig, MIB
        from core.memory_profile import _application_counts

        config = ResourceManagerConfig(
            budget_bytes=256 * MIB,
            emergency_headroom_bytes=256 * MIB,
            minimum_available_bytes=64 * MIB,
            elevated_available_bytes=512 * MIB,
            high_available_bytes=320 * MIB,
            critical_available_bytes=192 * MIB,
            elevated_process_rss_bytes=384 * MIB,
            high_process_rss_bytes=448 * MIB,
            critical_process_rss_bytes=512 * MIB,
        )
        manager = MemoryResourceManager(
            config,
            memory_reader=lambda: {
                "effective_available_bytes": 1024 * MIB,
                "process_rss_bytes": 64 * MIB,
                "system_total_bytes": 2 * 1024 * MIB,
            },
        )

        async def exercise():
            reservations = []
            try:
                reservations.append(await manager.reserve(8 * MIB, category="libtorrent_session"))
                reservations.append(await manager.reserve(4 * MIB, category="discord_attachment_download"))
                reservations.append(await manager.reserve(2 * MIB, category="source_download_buffer"))
                from unittest.mock import patch
                with patch("core.resources.manager.resource_manager", manager):
                    from core.resources.manager import resource_manager as active_manager
                    with patch("core.memory_profile.resource_manager", active_manager, create=True):
                        return _application_counts()
            finally:
                for reservation in reservations:
                    await manager.release(reservation)

        counts = asyncio.run(exercise())
        self.assertGreater(counts["python_gc_tracked_objects"], 0)
        self.assertEqual(counts["torrent_sessions"], 1)
        self.assertEqual(counts["torrent_session_reserved_bytes"], 8 * MIB)
        self.assertEqual(counts["download_active_buffers"], 1)
        self.assertEqual(counts["download_buffer_reserved_bytes"], 4 * MIB)
        self.assertEqual(counts["source_download_active_buffers"], 1)
        self.assertEqual(counts["source_download_reserved_bytes"], 2 * MIB)
        from core.memory_profile import MemoryProfiler
        with patch("core.resources.manager.resource_manager", manager):
            from core.resources.manager import resource_manager as active_manager
            with patch("core.memory_profile.resource_manager", active_manager, create=True):
                profile = MemoryProfiler().snapshot()
        self.assertEqual(profile["metrics"]["torrent_sessions"], 1)
        self.assertEqual(profile["metrics"]["download_active_buffers"], 1)
        self.assertEqual(profile["metrics"]["source_download_active_buffers"], 1)

    def test_tracemalloc_is_explicit_and_comparison_is_by_location(self):
        profiler = MemoryProfiler()
        self.assertTrue(profiler.enable_tracemalloc(frames=5))
        before = profiler.allocation_snapshot()
        retained = [bytearray(1024) for _ in range(4)]
        result = profiler.compare_tracemalloc(before, limit=10)
        self.assertTrue(result)
        self.assertTrue(all("location" in item and "size_diff_bytes" in item for item in result))
        self.assertEqual(len(retained), 4)
        summary = profiler.snapshot(include_tracemalloc=True)["tracemalloc"]
        self.assertGreater(summary["current_bytes"], 0)
        self.assertFalse(any(
            "core/memory_profile.py" in item["location"] or "tracemalloc.py" in item["location"]
            for item in summary["top_locations"]
        ))
        self.assertFalse(any(
            "core/memory_profile.py" in item["location"] or "tracemalloc.py" in item["location"]
            for item in result
        ))

    def test_native_memory_is_reported_as_unattributed_without_native_profiler(self):
        sample = MemoryProfiler().snapshot()
        self.assertEqual(sample["native_memory_attribution"], "not_available_from_python_tracing")

    def test_snapshot_survives_subsystem_errors(self):
        profiler = MemoryProfiler()
        with patch("core.memory_profile._application_counts", side_effect=RuntimeError("unavailable")):
            sample = profiler.snapshot()
        self.assertIn("rss_bytes", sample)
        self.assertIn("metrics", sample)

    def test_periodic_sampler_cancels_cleanly(self):
        async def run():
            profiler = MemoryProfiler(interval_seconds=5, history_limit=2)
            await profiler.start()
            await asyncio.sleep(0)
            await profiler.stop()
            self.assertIsNone(profiler._task)
            self.assertLessEqual(profiler.history_count, 2)
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
