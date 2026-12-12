"""Tests proving streaming obtains the process memory reservation before reads."""
from __future__ import annotations

import asyncio
import unittest

from core.ingestion.streaming import MemoryByteBudget, upload_binary_stream
from core.resources.manager import MemoryResourceManager, ResourceManagerConfig


class StreamingMemoryAdmissionTests(unittest.IsolatedAsyncioTestCase):
    def _manager(self, available: int = 1024 * 1024 * 1024):
        config = ResourceManagerConfig(
            budget_bytes=512 * 1024 * 1024,
            emergency_headroom_bytes=256 * 1024 * 1024,
            minimum_available_bytes=64 * 1024 * 1024,
            elevated_available_bytes=512 * 1024 * 1024,
            high_available_bytes=320 * 1024 * 1024,
            critical_available_bytes=192 * 1024 * 1024,
            elevated_process_rss_bytes=384 * 1024 * 1024,
            high_process_rss_bytes=448 * 1024 * 1024,
            critical_process_rss_bytes=512 * 1024 * 1024,
        )
        env = {
            "system_available_bytes": available,
            "cgroup_available_bytes": None,
            "effective_available_bytes": available,
            "process_rss_bytes": 1 * 1024 * 1024,
            "system_total_bytes": 2 * 1024 * 1024 * 1024,
        }
        return MemoryResourceManager(config, memory_reader=lambda: env.copy())

    async def test_streaming_reserves_before_first_source_read_and_releases(self):
        manager = self._manager()
        budget = MemoryByteBudget(8 * 1024 * 1024)
        read = asyncio.Event()

        async def source():
            read.set()
            yield b"payload"

        async def send(index, payload):
            self.assertGreater(manager.reserved_bytes, 0)
            return f"reference-{index}"

        async def acknowledge(part):
            return None

        result = await upload_binary_stream(
            source(), chunk_size=1024 * 1024, block_size=256 * 1024,
            send=send, acknowledge=acknowledge, budget=budget, resources=manager,
        )
        self.assertTrue(read.is_set())
        self.assertEqual(result.size, len(b"payload"))
        self.assertEqual(manager.reserved_bytes, 0)
        self.assertEqual(budget.used, 0)

    async def test_memory_reservation_is_released_after_source_error(self):
        manager = self._manager()
        budget = MemoryByteBudget(8 * 1024 * 1024)

        async def source():
            yield b"part"
            raise OSError("source failure")

        async def send(index, payload):
            return f"reference-{index}"

        async def acknowledge(part):
            return None

        with self.assertRaises(Exception):
            await upload_binary_stream(
                source(), chunk_size=1024 * 1024, block_size=256 * 1024,
                send=send, acknowledge=acknowledge, budget=budget, resources=manager,
            )
        self.assertEqual(manager.reserved_bytes, 0)
        self.assertEqual(budget.used, 0)

    async def test_memory_admission_waits_before_reading_source(self):
        available = 8 * 1024 * 1024
        manager = self._manager(available)
        budget = MemoryByteBudget(8 * 1024 * 1024)
        # The streaming estimate is larger than the available memory plus
        # emergency headroom, so source iteration must never begin.
        entered = False

        async def source():
            nonlocal entered
            entered = True
            yield b"x"

        async def send(index, payload):
            return "ref"

        async def acknowledge(part):
            return None

        task = asyncio.create_task(upload_binary_stream(
            source(), chunk_size=1024 * 1024, block_size=256 * 1024,
            send=send, acknowledge=acknowledge, budget=budget, resources=manager,
        ))
        await asyncio.sleep(0.02)
        self.assertFalse(entered)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(manager.reserved_bytes, 0)


if __name__ == "__main__":
    unittest.main()
