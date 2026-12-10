"""Regression tests for the compatibility payload-memory gate."""

from __future__ import annotations

import asyncio
import unittest

from core.transfers.progress import _payload_slots, chunk_payload_slot


class _StorageAdapter:
    MAX_PARALLEL_UPLOADS = 2


class ChunkPayloadSlotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.key = (asyncio.get_running_loop(), _StorageAdapter)
        _payload_slots.pop(self.key, None)

    async def asyncTearDown(self):
        _payload_slots.pop(self.key, None)

    async def test_payload_slots_share_the_configured_limit_across_producers(self):
        entered = 0
        peak = 0
        both_entered = asyncio.Event()
        release = asyncio.Event()

        async def worker():
            nonlocal entered, peak
            async with chunk_payload_slot(_StorageAdapter):
                entered += 1
                peak = max(peak, entered)
                if entered == _StorageAdapter.MAX_PARALLEL_UPLOADS:
                    both_entered.set()
                await release.wait()
                entered -= 1

        workers = [asyncio.create_task(worker()) for _ in range(7)]
        await asyncio.wait_for(both_entered.wait(), timeout=2)
        await asyncio.sleep(0)
        self.assertEqual(entered, 2)
        self.assertEqual(peak, 2)

        release.set()
        await asyncio.wait_for(asyncio.gather(*workers), timeout=2)
        self.assertEqual(entered, 0)
        self.assertEqual(peak, _StorageAdapter.MAX_PARALLEL_UPLOADS)

    async def test_cancellation_releases_payload_slot_for_next_waiter(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def holder():
            async with chunk_payload_slot(_StorageAdapter):
                entered.set()
                await release.wait()

        task = asyncio.create_task(holder())
        await asyncio.wait_for(entered.wait(), timeout=2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        async def acquire_after_cancel():
            async with chunk_payload_slot(_StorageAdapter):
                return True

        self.assertTrue(await asyncio.wait_for(acquire_after_cancel(), timeout=2))
        self.assertEqual(_payload_slots[self.key]._value, _StorageAdapter.MAX_PARALLEL_UPLOADS)


if __name__ == "__main__":
    unittest.main()
