"""Subprocess output, timeout, cancellation and media-admission regressions."""
from __future__ import annotations

import asyncio
import os
import sys
import unittest
from unittest.mock import patch

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

_media_spec = spec_from_file_location(
    "_storelimitless_media_process_suite",
    Path(__file__).resolve().parents[1] / "core" / "runtime" / "media_process.py",
)
media_process = module_from_spec(_media_spec)
sys.modules[_media_spec.name] = media_process
_media_spec.loader.exec_module(media_process)


class MediaProcessSupervisorTests(unittest.IsolatedAsyncioTestCase):
    async def test_stdout_and_stderr_retention_are_bounded(self):
        script = "import sys; sys.stdout.write('x' * 2000000); sys.stderr.write('y' * 2000000)"
        result = await media_process.run_media_process(
            sys.executable,
            "-c",
            script,
            timeout=10,
            log_tail_bytes=4096,
            stdout_limit=2048,
        )
        self.assertEqual(result.returncode, 0)
        self.assertLessEqual(len(result.stdout), 2048)
        self.assertLessEqual(len(result.stderr), 4096)
        self.assertTrue(result.stdout_truncated)
        self.assertTrue(result.stderr_truncated)

    async def test_timeout_terminates_and_reaps_child(self):
        with self.assertRaises(asyncio.TimeoutError):
            await media_process.run_media_process(
                sys.executable,
                "-c",
                "import time; time.sleep(30)",
                timeout=0.1,
            )

    async def test_cancellation_terminates_and_reaps_child(self):
        task = asyncio.create_task(media_process.run_media_process(
            sys.executable,
            "-c",
            "import time; time.sleep(30)",
            timeout=30,
        ))
        await asyncio.sleep(0.1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_blocking_thread_is_drained_after_cancellation(self):
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        finished = asyncio.Event()

        def work():
            import time
            loop.call_soon_threadsafe(started.set)
            time.sleep(0.15)
            loop.call_soon_threadsafe(finished.set)

        task = asyncio.create_task(media_process.run_blocking_drained(work))
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(finished.is_set())

    async def test_media_admission_enforces_shared_slot_limit(self):
        manager = media_process.resource_manager
        original = os.environ.get("STORELIMITLESS_MEDIA_CONCURRENCY")
        active = 0
        peak = 0
        entered = asyncio.Event()
        release = asyncio.Event()

        async def operation(category):
            nonlocal active, peak
            async with media_process.media_operation(category=category, reservation_bytes=1024):
                active += 1
                peak = max(peak, active)
                entered.set()
                await release.wait()
                active -= 1

        try:
            os.environ["STORELIMITLESS_MEDIA_CONCURRENCY"] = "1"
            with patch.object(media_process, "resource_manager", manager):
                first = asyncio.create_task(operation("media_test_1"))
                await entered.wait()
                second = asyncio.create_task(operation("media_test_2"))
                await asyncio.sleep(0.05)
                self.assertEqual(peak, 1)
                self.assertFalse(second.done())
                release.set()
                await asyncio.gather(first, second)
        finally:
            if original is None:
                os.environ.pop("STORELIMITLESS_MEDIA_CONCURRENCY", None)
            else:
                os.environ["STORELIMITLESS_MEDIA_CONCURRENCY"] = original
        self.assertEqual(peak, 1)


if __name__ == "__main__":
    unittest.main()
