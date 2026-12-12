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
    def test_io_executor_reuses_bounded_workers_and_reports_metrics(self):
        import asyncio
        from importlib.util import module_from_spec, spec_from_file_location
        from pathlib import Path
        spec = spec_from_file_location(
            "_storelimitless_io_executor_test",
            Path(__file__).resolve().parents[1] / "core" / "runtime" / "io_executor.py",
        )
        io_executor = module_from_spec(spec)
        spec.loader.exec_module(io_executor)

        async def exercise():
            pool = io_executor.initialize()
            self.assertIs(pool, io_executor.initialize())
            before = io_executor.metrics()
            self.assertGreaterEqual(before["io_executor_workers_configured"], 2)
            self.assertLessEqual(before["io_executor_workers_configured"], 16)
            values = await asyncio.gather(*(io_executor.run(lambda value: value + 1, n) for n in range(12)))
            self.assertEqual(values, list(range(1, 13)))
            after = io_executor.metrics()
            self.assertEqual(after["io_executor_completed"] - before["io_executor_completed"], 12)
            self.assertEqual(after["io_executor_active"], 0)
            self.assertGreaterEqual(after["io_executor_threads"], 1)
            await io_executor.shutdown()
            self.assertFalse(io_executor.metrics()["io_executor_initialized"])

        asyncio.run(exercise())

    def test_io_executor_counts_failed_work_without_retaining_exceptions(self):
        import asyncio
        from importlib.util import module_from_spec, spec_from_file_location
        from pathlib import Path
        spec = spec_from_file_location(
            "_storelimitless_io_executor_test",
            Path(__file__).resolve().parents[1] / "core" / "runtime" / "io_executor.py",
        )
        io_executor = module_from_spec(spec)
        spec.loader.exec_module(io_executor)

        async def exercise():
            before = io_executor.metrics()
            def fail():
                raise ValueError("expected test failure")
            with self.assertRaises(ValueError):
                await io_executor.run(fail)
            after = io_executor.metrics()
            self.assertEqual(after["io_executor_failed"] - before["io_executor_failed"], 1)
            await io_executor.shutdown()

        asyncio.run(exercise())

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
                    counts = _application_counts()
                    profile = MemoryProfiler().snapshot()
                return counts, profile
            finally:
                for reservation in reservations:
                    await manager.release(reservation)

        counts, profile = asyncio.run(exercise())
        self.assertGreater(counts["python_gc_tracked_objects"], 0)
        self.assertEqual(counts["torrent_sessions"], 1)
        self.assertEqual(counts["torrent_session_reserved_bytes"], 8 * MIB)
        self.assertEqual(counts["download_active_buffers"], 1)
        self.assertEqual(counts["download_buffer_reserved_bytes"], 4 * MIB)
        self.assertEqual(counts["source_download_active_buffers"], 1)
        self.assertEqual(counts["source_download_reserved_bytes"], 2 * MIB)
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

    def test_memory_stress_comparison_requires_matching_workload(self):
        from scripts.benchmarks.memory_stress import compare_reports

        baseline = {
            "environment": {"python":"3.12", "implementation":"CPython", "platform":"linux"},
            "workload": {
                "batches":3, "tasks_per_batch":100,
                "scheduler_producers":24, "scheduler_parts_per_producer":3,
                "scheduler_upload_limit":8, "python_tracing_enabled":False,
            },
            "final": {"rss_bytes":100, "pss_bytes":80, "anonymous_bytes":40},
        }
        candidate = {
            **baseline,
            "final": {"rss_bytes":120, "pss_bytes":92, "anonymous_bytes":50},
        }
        comparison = compare_reports(baseline, candidate)
        self.assertTrue(comparison["comparable"])
        self.assertEqual(comparison["measured_process_memory"]["rss_bytes"]["delta_bytes"], 20)
        self.assertEqual(comparison["measured_process_memory"]["rss_bytes"]["delta_percent"], 20.0)
        self.assertTrue(comparison["reservation_accounting_is_not_process_memory"])

        candidate["workload"] = {**candidate["workload"], "tasks_per_batch":101}
        comparison = compare_reports(baseline, candidate)
        self.assertFalse(comparison["comparable"])
        self.assertFalse(comparison["comparison_valid"])

    def test_reservation_accounting_is_explicitly_not_rss_measurement(self):
        from scripts.benchmarks.memory_stress import _reservation_accounting

        report = _reservation_accounting({
            "resource_manager": {
                "reserved_bytes":4096,
                "categories":{"upload_payload":4096},
            },
        })
        self.assertEqual(report["reserved_estimated_bytes"], 4096)
        self.assertIsNone(report["observed_bytes"])
        self.assertIn("not a complete process/native allocation measurement", report["observed_bytes_note"])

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
