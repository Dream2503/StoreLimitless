"""Regression tests for cancellation-safe, idempotent application cleanup."""
from __future__ import annotations

import asyncio
import unittest

from core.runtime.lifecycle import (
    CleanupFailure,
    drain_cleanup,
    raise_cleanup_failures,
    run_cleanup_steps,
)


class LifecycleCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_drain_cleanup_finishes_after_repeated_cancellation(self):
        started = asyncio.Event()
        finished = asyncio.Event()

        async def cleanup():
            started.set()
            await asyncio.sleep(0.08)
            finished.set()

        owner = asyncio.create_task(drain_cleanup(cleanup()))
        await started.wait()
        owner.cancel()
        await asyncio.sleep(0)
        owner.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await owner
        self.assertTrue(finished.is_set())

    async def test_every_cleanup_owner_is_attempted_after_failure(self):
        called = []

        async def fail():
            called.append("first")
            raise OSError("close failed")

        async def succeed():
            called.append("second")

        report = await run_cleanup_steps([
            ("first", fail),
            ("second", succeed),
        ])
        self.assertEqual(called, ["first", "second"])
        self.assertEqual(len(report.failures), 1)
        self.assertEqual(report.failures[0].owner, "first")
        with self.assertRaisesRegex(RuntimeError, "first=OSError"):
            raise_cleanup_failures(report, context="test shutdown")

    async def test_cancellation_is_deferred_until_all_cleanup_owners_finish(self):
        started = asyncio.Event()
        finished = []

        async def first():
            started.set()
            await asyncio.sleep(0.04)
            finished.append("first")

        async def second():
            finished.append("second")

        owner = asyncio.create_task(run_cleanup_steps([
            ("first", first),
            ("second", second),
        ]))
        await started.wait()
        owner.cancel()
        report = await owner
        self.assertTrue(report.cancelled)
        self.assertEqual(finished, ["first", "second"])
        with self.assertRaises(asyncio.CancelledError):
            raise_cleanup_failures(report, context="test shutdown")

    async def test_cleanup_task_self_cancellation_is_reported(self):
        async def cancelled():
            raise asyncio.CancelledError

        report = await run_cleanup_steps([("self_cancel", cancelled)])
        self.assertEqual(len(report.failures), 1)
        self.assertIsInstance(report.failures[0].error, asyncio.CancelledError)


if __name__ == "__main__":
    unittest.main()
