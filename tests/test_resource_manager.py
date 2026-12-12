"""Regression tests for centralized memory reservation admission."""
from __future__ import annotations

import asyncio
import unittest

from core.resources.manager import (
    MemoryPressure,
    MemoryPressureError,
    MemoryResourceManager,
    ResourceManagerConfig,
)


class MemoryResourceManagerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.environment = {
            "system_available_bytes": 4 * 1024**3,
            "cgroup_available_bytes": None,
            "effective_available_bytes": 4 * 1024**3,
            "process_rss_bytes": 20 * 1024**2,
            "system_total_bytes": 8 * 1024**3,
        }
        self.config = ResourceManagerConfig(
            budget_bytes=512 * 1024**2,
            emergency_headroom_bytes=256 * 1024**2,
            minimum_available_bytes=64 * 1024**2,
            elevated_available_bytes=64 * 1024**2,
            high_available_bytes=32 * 1024**2,
            critical_available_bytes=16 * 1024**2,
            elevated_process_rss_bytes=96 * 1024**2,
            high_process_rss_bytes=112 * 1024**2,
            critical_process_rss_bytes=120 * 1024**2,
            sample_interval_seconds=1,
        )
        self.manager = MemoryResourceManager(self.config, memory_reader=lambda: self.environment.copy())

    def test_config_rejects_emergency_headroom_below_low_memory_floor(self):
        with self.assertRaisesRegex(ValueError, "at least 200 MiB"):
            ResourceManagerConfig(emergency_headroom_bytes=199 * 1024 * 1024)

    def test_config_rejects_misordered_pressure_thresholds(self):
        with self.assertRaisesRegex(ValueError, "CRITICAL < HIGH < ELEVATED"):
            ResourceManagerConfig(critical_available_bytes=512 * 1024 * 1024)
        with self.assertRaisesRegex(ValueError, "ELEVATED < HIGH < CRITICAL"):
            ResourceManagerConfig(elevated_process_rss_bytes=512 * 1024 * 1024)

    async def test_reservations_are_global_and_do_not_oversubscribe(self):
        first = await self.manager.reserve(80 * 1024**2, category="test")
        with self.assertRaises(asyncio.TimeoutError):
            await self.manager.reserve(64 * 1024**2, category="test", timeout=0.01)
        self.assertEqual(self.manager.reserved_bytes, 80 * 1024**2)
        await self.manager.release(first)
        self.assertEqual(self.manager.reserved_bytes, 0)

    async def test_waiter_is_woken_when_capacity_is_released(self):
        first = await self.manager.reserve(80 * 1024**2, category="active")
        waiter = asyncio.create_task(self.manager.reserve(64 * 1024**2, category="waiting"))
        await asyncio.sleep(0)
        self.assertFalse(waiter.done())
        await self.manager.release(first)
        second = await asyncio.wait_for(waiter, 1)
        self.assertEqual(second.reserved_bytes, 64 * 1024**2)
        await self.manager.release(second)

    async def test_priority_orders_waiters(self):
        first = await self.manager.reserve(64 * 1024**2, category="active")
        low = asyncio.create_task(self.manager.reserve(64 * 1024**2, category="low", priority=10))
        await asyncio.sleep(0)
        high = asyncio.create_task(self.manager.reserve(64 * 1024**2, category="high", priority=90))
        await asyncio.sleep(0)
        await self.manager.release(first)
        granted = await asyncio.wait_for(high, 1)
        self.assertEqual(granted.category, "high")
        await self.manager.release(granted)
        lower = await asyncio.wait_for(low, 1)
        await self.manager.release(lower)

    async def test_growth_waits_behind_higher_priority_reservation(self):
        first = await self.manager.reserve(96 * 1024**2, category="active", priority=10)
        grow = asyncio.create_task(self.manager.grow(first, 48 * 1024**2))
        await asyncio.sleep(0)
        higher = asyncio.create_task(self.manager.reserve(64 * 1024**2, category="high", priority=90))
        await asyncio.sleep(0)
        await self.manager.release(first)
        granted = await asyncio.wait_for(higher, 1)
        self.assertEqual(granted.category, "high")
        await self.manager.release(granted)
        # The grow request is tied to an already released reservation and
        # must fail rather than acquiring orphaned bytes.
        with self.assertRaises(RuntimeError):
            await asyncio.wait_for(grow, 1)
        self.assertEqual(self.manager.reserved_bytes, 0)

    async def test_growth_preserves_critical_pressure_continuation(self):
        self.config.minimum_available_bytes = 4 * 1024**2
        self.config.continuation_min_available_bytes = 4 * 1024**2
        self.environment["effective_available_bytes"] = 8 * 1024**2
        self.manager._sampled_at = 0
        reservation = await self.manager.reserve(
            1024, category="active-send", priority=90, continuation=True,
        )
        self.assertEqual(self.manager.pressure, MemoryPressure.CRITICAL)
        await self.manager.grow(reservation, 1024)
        self.assertEqual(reservation.reserved_bytes, 2048)
        self.assertTrue(reservation.continuation)
        await self.manager.release(reservation)
        self.assertEqual(self.manager.reserved_bytes, 0)
    async def test_growth_and_observed_bytes(self):
        item = await self.manager.reserve(8 * 1024**2, category="grow")
        await self.manager.grow(item, 4 * 1024**2)
        await self.manager.observe(item, 10 * 1024**2)
        snapshot = await self.manager.snapshot()
        self.assertEqual(snapshot["reserved_bytes"], 12 * 1024**2)
        self.assertEqual(snapshot["reservations"][0]["observed_bytes"], 10 * 1024**2)
        await self.manager.release(item, actual_bytes=11 * 1024**2)
        self.assertEqual(self.manager.reserved_bytes, 0)

    async def test_future_reserved_bytes_are_incremental_across_observe_growth_and_release(self):
        first = await self.manager.reserve(12 * 1024**2, category="accounting")
        second = await self.manager.reserve(8 * 1024**2, category="accounting-second")
        self.assertEqual(self.manager._future_reserved_bytes, 20 * 1024**2)

        await self.manager.observe(first, 5 * 1024**2)
        self.assertEqual(self.manager._future_reserved_bytes, 15 * 1024**2)

        await self.manager.grow(first, 4 * 1024**2)
        self.assertEqual(first.reserved_bytes, 16 * 1024**2)
        self.assertEqual(self.manager._future_reserved_bytes, 19 * 1024**2)

        await self.manager.observe(first, 25 * 1024**2)
        self.assertEqual(self.manager._future_reserved_bytes, 8 * 1024**2)

        await self.manager.release(second)
        self.assertEqual(self.manager._future_reserved_bytes, 0)
        await self.manager.release(first)
        self.assertEqual(self.manager._future_reserved_bytes, 0)
        self.assertEqual(self.manager.reserved_bytes, 0)

    async def test_growth_after_observed_bytes_exceed_estimate_updates_future_accounting(self):
        item = await self.manager.reserve(8 * 1024**2, category="observed-growth")
        await self.manager.observe(item, 12 * 1024**2)
        self.assertEqual(self.manager._future_reserved_bytes, 0)

        await self.manager.grow(item, 8 * 1024**2)
        self.assertEqual(item.reserved_bytes, 16 * 1024**2)
        self.assertEqual(self.manager._future_reserved_bytes, 4 * 1024**2)

        await self.manager.observe(item, 20 * 1024**2)
        self.assertEqual(self.manager._future_reserved_bytes, 0)
        await self.manager.release(item)
        self.assertEqual(self.manager._future_reserved_bytes, 0)

    async def test_admission_reuses_os_sample_within_configured_interval(self):
        calls = 0

        def read_environment():
            nonlocal calls
            calls += 1
            return self.environment.copy()

        manager = MemoryResourceManager(self.config, memory_reader=read_environment)
        manager._sampled_at = 0
        first = await manager.reserve(1024, category="sample-one")
        initial_calls = calls
        self.assertGreater(initial_calls, 0)

        second = await manager.reserve(1024, category="sample-two")
        self.assertEqual(calls, initial_calls)
        await manager.release(second)
        await manager.release(first)

    async def test_cancellation_removes_waiter_or_releases_owned_reservation(self):
        first = await self.manager.reserve(100 * 1024**2, category="active")
        waiting = asyncio.create_task(self.manager.reserve(40 * 1024**2, category="waiting"))
        for _ in range(20):
            if (await self.manager.snapshot())["waiting_count"] == 1:
                break
            await asyncio.sleep(0)
        self.assertEqual((await self.manager.snapshot())["waiting_count"], 1)
        waiting.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiting
        self.assertEqual((await self.manager.snapshot())["waiting_count"], 0)
        await self.manager.release(first)

        async def cancel_inside():
            async with self.manager.reservation(8 * 1024**2, category="context"):
                raise asyncio.CancelledError()
        task = asyncio.create_task(cancel_inside())
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.manager.reserved_bytes, 0)

    async def test_critical_pressure_blocks_new_work_but_keeps_active(self):
        active = await self.manager.reserve(8 * 1024**2, category="active")
        self.environment["effective_available_bytes"] = 8 * 1024**2
        self.manager._sampled_at = 0
        self.assertEqual(self.manager.pressure, MemoryPressure.CRITICAL)
        with self.assertRaises(asyncio.TimeoutError):
            await self.manager.reserve(8 * 1024**2, category="new", timeout=0.01)
        self.assertFalse(active.released)
        await self.manager.release(active)

    async def test_duplicate_ids_and_invalid_growth_are_rejected(self):
        item = await self.manager.reserve(8 * 1024**2, category="identity", operation_id="same")
        with self.assertRaises(ValueError):
            await self.manager.reserve(1, category="duplicate", operation_id="same")
        with self.assertRaises(ValueError):
            await self.manager.grow(item, 0)
        await self.manager.release(item)

    async def test_elevated_pressure_defers_low_priority_work(self):
        self.environment["effective_available_bytes"] = 48 * 1024**2
        self.manager._sampled_at = 0
        self.assertEqual(self.manager.pressure, MemoryPressure.ELEVATED)
        with self.assertRaises(asyncio.TimeoutError):
            await self.manager.reserve(1024, category="speculative", priority=30, timeout=0.01)
        normal = await self.manager.reserve(1024, category="normal", priority=50, timeout=0.1)
        await self.manager.release(normal)

    async def test_high_pressure_only_admits_high_priority_new_work(self):
        self.environment["effective_available_bytes"] = 24 * 1024**2
        self.manager._sampled_at = 0
        self.assertEqual(self.manager.pressure, MemoryPressure.HIGH)
        with self.assertRaises(asyncio.TimeoutError):
            await self.manager.reserve(1024, category="ordinary", priority=60, timeout=0.01)
        urgent = await self.manager.reserve(1024, category="urgent", priority=90, timeout=0.1)
        await self.manager.release(urgent)

    async def test_critical_pressure_allows_only_safe_continuations(self):
        self.config.minimum_available_bytes = 4 * 1024**2
        self.config.continuation_min_available_bytes = 4 * 1024**2
        self.environment["effective_available_bytes"] = 8 * 1024**2
        self.manager._sampled_at = 0
        self.assertEqual(self.manager.pressure, MemoryPressure.CRITICAL)
        with self.assertRaises(asyncio.TimeoutError):
            await self.manager.reserve(1024, category="new-work", timeout=0.01)
        with self.assertRaises(asyncio.TimeoutError):
            await self.manager.reserve(1024, category="low-priority-continuation", priority=90, continuation=False, timeout=0.01)
        active = await self.manager.reserve(
            1024, category="active-send", priority=90, continuation=True, timeout=0.1,
        )
        self.assertTrue(active.continuation)
        await self.manager.release(active)
        self.assertEqual(self.manager.reserved_bytes, 0)

    async def test_continuation_still_preserves_emergency_floor(self):
        self.config.minimum_available_bytes = 4 * 1024**2
        self.config.continuation_min_available_bytes = 4 * 1024**2
        self.environment["effective_available_bytes"] = 4 * 1024**2 + 512
        self.manager._sampled_at = 0
        with self.assertRaises(asyncio.TimeoutError):
            await self.manager.reserve(
                1024, category="continuation-floor", priority=90, continuation=True, timeout=0.01,
            )
        self.assertEqual(self.manager.reserved_bytes, 0)

    async def test_unavailable_system_and_process_metrics_fail_closed(self):
        manager = MemoryResourceManager(self.config, memory_reader=lambda: {
            "system_available_bytes": None, "cgroup_available_bytes": None,
            "effective_available_bytes": None, "process_rss_bytes": None,
            "system_total_bytes": None,
        })
        with self.assertRaises(asyncio.TimeoutError):
            await manager.reserve(1, category="unknown-memory", timeout=0.01)
        self.assertEqual(manager.reserved_bytes, 0)

    async def test_memory_pressure_monitor_starts_and_stops(self):
        await self.manager.start()
        self.assertIsNotNone(self.manager._monitor_task)
        await self.manager.stop()
        self.assertIsNone(self.manager._monitor_task)

    async def test_release_is_idempotent_for_already_released_reservation(self):
        reservation = await self.manager.reserve(1024, category="idempotent")
        await self.manager.release(reservation)
        await self.manager.release(reservation)
        self.assertEqual(self.manager.reserved_bytes, 0)

    async def test_reservation_snapshot_includes_creation_timestamp(self):
        reservation = await self.manager.reserve(1024, category="created-at")
        snapshot = await self.manager.snapshot()
        entry = next(item for item in snapshot["reservations"] if item["operation_id"] == reservation.operation_id)
        self.assertTrue(entry["created_at"].endswith("+00:00"))
        self.assertGreaterEqual(entry["age_seconds"], 0)
        await self.manager.release(reservation)

    async def test_close_refuses_while_reservations_are_still_active(self):
        reservation = await self.manager.reserve(1024, category="active-owner")
        with self.assertRaisesRegex(RuntimeError, "reservations remain active"):
            await self.manager.close()
        self.assertFalse(self.manager._closed)
        await self.manager.release(reservation)
        await self.manager.close()
        await self.manager.close()
        self.assertTrue(self.manager._closed)

    async def test_snapshot_after_manager_close_is_safe(self):
        await self.manager.close()
        with self.assertRaises(MemoryPressureError):
            await self.manager.reserve(1, category="closed")
        self.assertEqual((await self.manager.snapshot())["pressure"], MemoryPressure.NORMAL)


if __name__ == "__main__":
    unittest.main()
