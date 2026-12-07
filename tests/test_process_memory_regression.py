"""Concurrency and lifecycle regression tests for process-local state."""

import asyncio
import unittest

from backend.database.memory_state import ProcessMemory


class ProcessMemoryRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.memory = ProcessMemory()
        await self.memory.initialize()

    async def asyncTearDown(self) -> None:
        await self.memory.aclose()

    async def test_initialize_is_idempotent(self) -> None:
        first_task = self.memory._cleanup_task
        await self.memory.initialize()
        self.assertIs(self.memory._cleanup_task, first_task)
        self.assertTrue(await self.memory.ping())

    async def test_concurrent_keyed_updates_are_serialized(self) -> None:
        workers = 40
        iterations = 25
        await self.memory.set_value("counter", 0)

        async def increment() -> None:
            async with self.memory.lock("counter"):
                current = int(await self.memory.get_value("counter") or "0")
                # Yield while holding the keyed lock to exercise contention.
                await asyncio.sleep(0)
                await self.memory.set_value("counter", current + 1)

        await asyncio.gather(
            *(increment() for _ in range(workers * iterations))
        )
        self.assertEqual(await self.memory.get_value("counter"), str(workers * iterations))

    async def test_independent_keys_do_not_share_keyed_lock(self) -> None:
        first = self.memory.lock("upload:first")
        second = self.memory.lock("upload:second")
        self.assertTrue(await first.acquire(blocking=False))
        self.assertTrue(await second.acquire(blocking=False))
        await first.release()
        await second.release()

    async def test_expired_session_and_progress_are_removed_on_read(self) -> None:
        await self.memory.set_value("session:expired", "active", ttl_seconds=0.01)
        await self.memory.set_mapping(
            "upload:expired",
            mapping={"status": "uploading"},
        )
        await self.memory.set_expiry("upload:expired", 0.01)
        await asyncio.sleep(0.03)

        self.assertIsNone(await self.memory.get_value("session:expired"))
        self.assertEqual(await self.memory.get_mapping("upload:expired"), {})

    async def test_restart_starts_with_empty_process_state(self) -> None:
        await self.memory.set_value("job:active", "uploading")
        await self.memory.set_mapping(
            "session:active",
            mapping={"status": "active"},
        )

        await self.memory.aclose()
        restarted = ProcessMemory()
        try:
            await restarted.initialize()
            self.assertIsNone(await restarted.get_value("job:active"))
            self.assertEqual(await restarted.get_mapping("session:active"), {})
        finally:
            await restarted.aclose()

    async def test_close_cancels_cleanup_and_rejects_reinitialization(self) -> None:
        cleanup_task = self.memory._cleanup_task
        await self.memory.aclose()
        self.assertIsNotNone(cleanup_task)
        self.assertTrue(cleanup_task.done())
        with self.assertRaisesRegex(RuntimeError, "closed"):
            await self.memory.initialize()


if __name__ == "__main__":
    unittest.main()
