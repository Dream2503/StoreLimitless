"""The global transfer gate serializes complete top-level source jobs."""
from __future__ import annotations

import asyncio
import unittest

from core.ingestion.groups import GlobalTransferScheduler


class GlobalTransferSchedulerTests(unittest.IsolatedAsyncioTestCase):
    async def test_mixed_source_jobs_are_fifo_and_never_overlap(self):
        scheduler = GlobalTransferScheduler()
        release = asyncio.Event()
        entered: list[str] = []
        active = 0
        peak_active = 0

        async def run(task_id: str):
            nonlocal active, peak_active
            await scheduler.acquire(task_id, username="alice")
            try:
                active += 1
                peak_active = max(peak_active, active)
                entered.append(task_id)
                if task_id == "browser-file":
                    await release.wait()
            finally:
                active -= 1
                await scheduler.release(task_id)

        first = asyncio.create_task(run("browser-file"))
        await asyncio.sleep(0)
        others = [
            asyncio.create_task(run("google-drive-link")),
            asyncio.create_task(run("youtube-link")),
            asyncio.create_task(run("http-directory")),
            asyncio.create_task(run("torrent")),
        ]
        await asyncio.sleep(0.02)
        self.assertEqual(entered, ["browser-file"])
        self.assertEqual(scheduler.snapshot(username="alice")["waiting_count"], 4)
        release.set()
        await asyncio.gather(first, *others)
        self.assertEqual(entered, [
            "browser-file", "google-drive-link", "youtube-link",
            "http-directory", "torrent",
        ])
        self.assertEqual(peak_active, 1)
        self.assertEqual(scheduler.snapshot(username="alice")["active_count"], 0)

    async def test_cancelled_waiter_is_removed_without_blocking_following_jobs(self):
        scheduler = GlobalTransferScheduler()
        release = asyncio.Event()
        entered: list[str] = []

        async def run(task_id: str, wait: bool = False):
            await scheduler.acquire(task_id, username="alice")
            try:
                entered.append(task_id)
                if wait:
                    await release.wait()
            finally:
                await scheduler.release(task_id)

        first = asyncio.create_task(run("active", True))
        await asyncio.sleep(0)
        cancelled = asyncio.create_task(run("cancelled"))
        following = asyncio.create_task(run("following"))
        await asyncio.sleep(0.01)
        cancelled.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await cancelled
        self.assertEqual(scheduler.snapshot(username="alice")["waiting_count"], 1)
        release.set()
        await asyncio.gather(first, following)
        self.assertEqual(entered, ["active", "following"])


if __name__ == "__main__":
    unittest.main()
