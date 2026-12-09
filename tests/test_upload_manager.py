"""Focused tests for the process-wide upload manager and admission policy."""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

from core.ingestion import queue

DiskUsage = namedtuple("DiskUsage", "total used free")


class UploadManagerPolicyTests(unittest.TestCase):
    def test_reservation_includes_peak_overhead(self):
        self.assertEqual(queue.reservation_bytes(0), 16 * queue._MIB)
        self.assertEqual(queue.reservation_bytes(100 * queue._MIB), 116 * queue._MIB)

    def test_size_aware_admission_prefers_oldest_fitting_task(self):
        waiting = [("large", 400 * queue._MIB), ("small", 20 * queue._MIB)]
        self.assertEqual(
            queue.choose_fitting(waiting, 64 * queue._MIB, 0),
            "small",
        )

    def test_bypass_limit_blocks_newer_tasks_after_head_ages(self):
        waiting = [("large", 400 * queue._MIB), ("small", 20 * queue._MIB)]
        # The scheduler narrows the candidate list to the aged head.
        self.assertIsNone(queue.choose_fitting(waiting[:1], 64 * queue._MIB, 1))

    def test_per_user_active_limit_is_enforced(self):
        ticket = queue.IngestionUploadTicket("fairness", username="alice")
        queue._tickets[ticket.ticket_id] = ticket
        try:
            self.assertTrue(queue.eligible_for_user("fairness", {"alice": 1}))
            self.assertFalse(queue.eligible_for_user("fairness", {"alice": queue.MAX_ACTIVE_PER_USER}))
        finally:
            queue._tickets.pop(ticket.ticket_id, None)


class UploadManagerLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_transfer_path = queue.TRANSFER_PATH
        self.old_android = queue.IS_ANDROID
        queue.TRANSFER_PATH = Path(self.temp.name)
        queue.IS_ANDROID = True
        queue._waiting.clear()
        queue._active_leases.clear()
        queue._tickets.clear()
        queue._unknown_active.clear()
        queue._shared_unknown_active.clear()
        queue._scheduler = None
        queue._scheduler_stopping = False
        queue._admission = asyncio.Lock()
        queue._wakeup = asyncio.Event()
        self.disk = DiskUsage(2 * queue._GIB, 0, 2 * queue._GIB)
        self.disk_patch = patch.object(queue, "disk_usage", side_effect=lambda _path: self.disk)
        self.disk_patch.start()
        await queue.start_disk_scheduler()

    async def asyncTearDown(self):
        for ticket in list(queue._waiting.values()):
            await queue.cancel_ingestion_upload(ticket)
        # Tests must leave no active writer/lease before stopping the scheduler.
        for ticket in list(queue._tickets.values()):
            if ticket.ticket_id in queue._active_leases:
                lease = queue._active_leases[ticket.ticket_id]
                lease.stop.set()
                await queue._release(ticket)
        await queue.stop_disk_scheduler()
        self.disk_patch.stop()
        queue.TRANSFER_PATH = self.old_transfer_path
        queue.IS_ANDROID = self.old_android
        self.temp.cleanup()

    async def test_register_admit_and_release(self):
        ticket = await queue.upload_manager.register_task(
            "unit test", "alice", size=32 * queue._MIB
        )
        async with queue.upload_manager.admit(ticket):
            self.assertEqual((await queue.upload_manager.queue_positions())[ticket.ticket_id], 0)
            self.assertEqual(
                queue.upload_manager.current_reservation(),
                queue.reservation_bytes(32 * queue._MIB),
            )
        self.assertNotIn(ticket.ticket_id, await queue.upload_manager.queue_positions())

    async def test_capacity_exhaustion_keeps_second_task_waiting(self):
        self.disk = DiskUsage(queue._GIB, 0, queue._GIB)
        first = await queue.upload_manager.register_task(
            "large", "alice", size=480 * queue._MIB
        )
        second = await queue.upload_manager.register_task(
            "waiting", "bob", size=32 * queue._MIB
        )
        async with queue.upload_manager.admit(first):
            positions = await queue.upload_manager.queue_positions()
            self.assertEqual(positions[first.ticket_id], 0)
            self.assertGreater(positions[second.ticket_id], 0)
            await queue.upload_manager.cancel(second)

    async def test_reservation_growth_is_atomic_and_bounded(self):
        ticket = await queue.upload_manager.register_task(
            "grow", "alice", size=32 * queue._MIB
        )
        async with queue.upload_manager.admit(ticket):
            grown = await queue.upload_manager.grow_reservation(80 * queue._MIB)
            self.assertEqual(grown, 80 * queue._MIB)
            self.assertEqual(queue.upload_manager.current_reservation(), 80 * queue._MIB)

    async def test_capacity_snapshot_accounts_for_active_reservations(self):
        ticket = await queue.upload_manager.register_task("capacity", "alice", size=32 * queue._MIB)
        async with queue.upload_manager.admit(ticket):
            available = await queue.upload_manager.capacity()
            self.assertLess(available, queue.usable_disk_capacity())

    async def test_account_cannot_occupy_more_than_two_active_leases(self):
        tickets = [
            await queue.upload_manager.register_task(f"member-{index}", "alice", size=32 * queue._MIB)
            for index in range(3)
        ]
        release = asyncio.Event()
        entered = [asyncio.Event() for _ in tickets]

        async def hold(ticket, signal):
            async with queue.upload_manager.admit(ticket):
                signal.set()
                await release.wait()

        workers = [asyncio.create_task(hold(ticket, entered[index]))
                   for index, ticket in enumerate(tickets)]
        try:
            await asyncio.wait_for(asyncio.gather(entered[0].wait(), entered[1].wait()), timeout=2)
            await asyncio.sleep(0.1)
            self.assertFalse(entered[2].is_set())
            self.assertGreater((await queue.upload_manager.queue_positions())[tickets[2].ticket_id], 0)
        finally:
            release.set()
            await asyncio.gather(*workers)
        self.assertTrue(entered[2].is_set())

    async def test_cancelling_active_worker_releases_after_context_cleanup(self):
        ticket = await queue.upload_manager.register_task("active-cancel", "alice", size=32 * queue._MIB)
        entered = asyncio.Event()
        never = asyncio.Event()

        async def hold():
            async with queue.upload_manager.admit(ticket):
                entered.set()
                await never.wait()

        worker = asyncio.create_task(hold())
        await asyncio.wait_for(entered.wait(), timeout=2)
        worker.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await worker
        self.assertNotIn(ticket.ticket_id, await queue.upload_manager.queue_positions())
        self.assertNotIn(ticket.ticket_id, queue._active_leases)

    async def test_cancel_waiting_task_releases_queue_entry(self):
        self.disk = DiskUsage(queue._GIB, 0, queue._GIB)
        first = await queue.upload_manager.register_task("large", "alice", size=480 * queue._MIB)
        second = await queue.upload_manager.register_task("cancel", "bob", size=32 * queue._MIB)
        async with queue.upload_manager.admit(first):
            await queue.upload_manager.cancel(second)
            self.assertNotIn(second.ticket_id, await queue.upload_manager.queue_positions())


if __name__ == "__main__":
    unittest.main()
