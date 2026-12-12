"""Regression tests for ProcessMemory expiry, lock references and cleanup lifecycle."""
from __future__ import annotations

import asyncio
import unittest

from backend.database.memory_state import ProcessMemory, StateLockError


class ProcessMemoryLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        memory = getattr(self, "memory", None)
        if memory is not None:
            await memory.aclose()

    async def test_expiry_sweep_is_bounded_and_preserves_non_ttl_state(self):
        self.memory = ProcessMemory()
        for index in range(300):
            await self.memory.set_value(f"temporary:{index}", index, ttl_seconds=0.001)
        await self.memory.set_value("account-cache", "still here")
        await asyncio.sleep(0.01)
        async with self.memory._guard:
            removed = await self.memory._sweep_expired_locked(now=10**12, limit=64)
        self.assertEqual(removed, 64)
        self.assertEqual(len(self.memory._values), 237)
        async with self.memory._guard:
            removed = await self.memory._sweep_expired_locked(now=10**12, limit=512)
        self.assertEqual(removed, 236)
        self.assertEqual(await self.memory.get_value("account-cache"), "still here")

    async def test_lock_entry_survives_while_handles_are_waiting(self):
        self.memory = ProcessMemory()
        first = self.memory.lock("shared")
        second = self.memory.lock("shared")
        self.assertIs(first._lock, second._lock)
        self.assertEqual(self.memory._lock_handles["shared"], 2)
        await first.acquire()
        waiting = asyncio.create_task(second.acquire())
        await asyncio.sleep(0)
        self.assertEqual(self.memory._lock_handles["shared"], 2)
        await first.release()
        self.assertTrue(await waiting)
        await second.release()
        self.assertNotIn("shared", self.memory._locks)
        self.assertNotIn("shared", self.memory._lock_handles)

    async def test_failed_acquisition_releases_reference(self):
        self.memory = ProcessMemory()
        first = self.memory.lock("busy", blocking_timeout=1)
        second = self.memory.lock("busy", blocking_timeout=0.001)
        await first.acquire()
        with self.assertRaises(StateLockError):
            async with second:
                self.fail("lock should not be acquired")
        self.assertEqual(self.memory._lock_handles["busy"], 1)
        await first.release()
        self.assertNotIn("busy", self.memory._locks)

    async def test_cleanup_is_singleton_and_close_is_idempotent(self):
        self.memory = ProcessMemory()
        await self.memory.initialize()
        first = self.memory._cleanup_task
        await self.memory.initialize()
        self.assertIs(self.memory._cleanup_task, first)
        await self.memory.aclose()
        self.assertIsNone(self.memory._cleanup_task)
        await self.memory.aclose()
        self.assertIsNone(self.memory._cleanup_task)
        self.assertTrue(self.memory._closed)
        with self.assertRaisesRegex(RuntimeError, "Process memory is closed"):
            await self.memory.initialize()

    async def test_cancelled_cleanup_task_can_be_restarted(self):
        self.memory = ProcessMemory()
        await self.memory.initialize()
        task = self.memory._cleanup_task
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await self.memory.initialize()
        self.assertIsNot(self.memory._cleanup_task, task)


if __name__ == "__main__":
    unittest.main()
