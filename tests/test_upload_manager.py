"""Focused tests for the process-wide upload manager and admission policy."""
from __future__ import annotations

import asyncio
import tempfile
import shutil
import threading
import unittest
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

from core.ingestion import queue
from core.ingestion.task_models import FileTask, FileTaskStatus
from core.ingestion.groups import (
    ensure_group_parent, register_group_file_task, group_file_slot,
    sync_group_file_task, member_ticket_id, cancel_group_file_tasks,
)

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

    def test_per_user_active_limit_only_applies_when_accounts_compete(self):
        ticket = queue.IngestionUploadTicket("fairness", username="alice")
        queue._tickets[ticket.ticket_id] = ticket
        try:
            self.assertTrue(queue.eligible_for_user("fairness", {"alice": 1}, competing_users=2))
            self.assertFalse(queue.eligible_for_user(
                "fairness", {"alice": queue.MAX_ACTIVE_PER_USER}, competing_users=2,
            ))
            self.assertTrue(queue.eligible_for_user(
                "fairness", {"alice": 100}, competing_users=1,
            ))
        finally:
            queue._tickets.pop(ticket.ticket_id, None)



class FileTaskModelTests(unittest.TestCase):
    def test_lifecycle_transitions_are_explicit(self):
        task = FileTask("lifecycle")
        task.transition(FileTaskStatus.WAITING_FOR_DISK_CAPACITY)
        task.transition(FileTaskStatus.ADMITTED)
        task.transition(FileTaskStatus.DOWNLOADING)
        task.transition(FileTaskStatus.PROCESSING)
        task.transition(FileTaskStatus.UPLOADING)
        task.transition(FileTaskStatus.COMPLETED)
        self.assertIsNotNone(task.started_at)
        self.assertIsNotNone(task.completed_at)
        self.assertEqual(task.status, FileTaskStatus.COMPLETED)
        with self.assertRaises(ValueError):
            task.transition(FileTaskStatus.DOWNLOADING)

    def test_failure_records_structured_error_information(self):
        task = FileTask("failed")
        task.transition(FileTaskStatus.WAITING_FOR_DISK_CAPACITY)
        task.transition(FileTaskStatus.FAILED, error="Source unavailable", error_type="HTTPError")
        self.assertEqual(task.error, "Source unavailable")
        self.assertEqual(task.error_type, "HTTPError")
        self.assertIsNotNone(task.completed_at)

class UploadManagerLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def register_task(self, label, username, *, size, root=None):
        task_id = f"test-{label.replace(' ', '-')}"
        return await queue.upload_manager.register_file_task(
            task_id=task_id, username=username, source_type="test",
            original_filename=label, estimated_size=size,
            peak_staging_requirement=size, root=root,
        )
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
        queue.upload_manager._file_tasks.clear()
        queue.upload_manager._parent_jobs.clear()
        queue.upload_manager._task_tickets.clear()
        queue.upload_manager._task_owners.clear()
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

    async def test_strict_fifo_single_active_ignores_disk_capacity(self):
        first = await self.register_task("huge-first", "alice", size=10**12)
        second = await self.register_task("small-second", "alice", size=1)
        first_started = asyncio.Event()
        release_first = asyncio.Event()
        second_started = asyncio.Event()
        order = []

        async def run_first():
            async with queue.upload_manager.admit_file_task(first.task_id) as task:
                order.append(task.task_id)
                first_started.set()
                await release_first.wait()
                task.transition(FileTaskStatus.COMPLETED)

        async def run_second():
            async with queue.upload_manager.admit_file_task(second.task_id) as task:
                order.append(task.task_id)
                second_started.set()
                task.transition(FileTaskStatus.COMPLETED)

        first_worker = asyncio.create_task(run_first())
        await asyncio.wait_for(first_started.wait(), timeout=1)
        second_worker = asyncio.create_task(run_second())
        await asyncio.sleep(0.05)
        self.assertFalse(second_started.is_set())
        self.assertEqual(list(queue._active_leases), [first.task_id])
        self.assertIn(second.task_id, queue._waiting)
        self.assertEqual(second.status, FileTaskStatus.PENDING)
        self.assertIn("transfer slot", second.message.lower())

        release_first.set()
        await asyncio.wait_for(asyncio.gather(first_worker, second_worker), timeout=2)
        self.assertEqual(order, [first.task_id, second.task_id])
        self.assertFalse(queue._active_leases)
        self.assertFalse(queue._waiting)

    async def test_low_priority_maintenance_waits_behind_user_uploads(self):
        blocker = await self.register_task("priority-blocker", "alice", size=16 * queue._MIB)
        entered_blocker = asyncio.Event()
        release_blocker = asyncio.Event()
        normal_started = asyncio.Event()
        release_normal = asyncio.Event()
        background_started = asyncio.Event()
        order = []

        async def run_blocker():
            async with queue.upload_manager.admit_file_task(blocker.task_id) as task:
                entered_blocker.set()
                await release_blocker.wait()
                task.transition(FileTaskStatus.COMPLETED)

        blocker_worker = asyncio.create_task(run_blocker())
        await asyncio.wait_for(entered_blocker.wait(), timeout=1)

        background = await queue.enqueue_background_ingestion_task(
            "Directory preview refresh", "alice",
        )
        normal = await self.register_task("priority-normal", "alice", size=16 * queue._MIB)

        async def run_background():
            async with queue.ingestion_upload_slot(background):
                order.append("background")
                background_started.set()

        async def run_normal():
            async with queue.upload_manager.admit_file_task(normal.task_id) as task:
                order.append("normal")
                normal_started.set()
                await release_normal.wait()
                task.transition(FileTaskStatus.COMPLETED)

        background_worker = asyncio.create_task(run_background())
        normal_worker = asyncio.create_task(run_normal())
        release_blocker.set()
        await asyncio.wait_for(normal_started.wait(), timeout=1)

        self.assertEqual(order, ["normal"])
        self.assertFalse(background_started.is_set())

        release_normal.set()
        await asyncio.wait_for(background_started.wait(), timeout=1)
        await asyncio.wait_for(
            asyncio.gather(blocker_worker, normal_worker, background_worker),
            timeout=2,
        )
        self.assertEqual(order, ["normal", "background"])
        self.assertFalse(queue._active_leases)
        self.assertFalse(queue._waiting)

    async def test_low_priority_maintenance_waits_behind_user_uploads(self):
        blocker = await self.register_task("priority-blocker", "alice", size=16 * queue._MIB)
        entered_blocker = asyncio.Event()
        release_blocker = asyncio.Event()
        normal_started = asyncio.Event()
        release_normal = asyncio.Event()
        background_started = asyncio.Event()
        order = []

        async def run_blocker():
            async with queue.upload_manager.admit_file_task(blocker.task_id) as task:
                entered_blocker.set()
                await release_blocker.wait()
                task.transition(FileTaskStatus.COMPLETED)

        blocker_worker = asyncio.create_task(run_blocker())
        await asyncio.wait_for(entered_blocker.wait(), timeout=1)

        background = await queue.enqueue_background_ingestion_task(
            "Directory preview refresh", "alice",
        )
        self.assertTrue(background.low_priority)
        normal = await self.register_task("priority-normal", "alice", size=16 * queue._MIB)

        async def run_background():
            async with queue.ingestion_upload_slot(background):
                order.append("background")
                background_started.set()

        async def run_normal():
            async with queue.upload_manager.admit_file_task(normal.task_id) as task:
                order.append("normal")
                normal_started.set()
                await release_normal.wait()
                task.transition(FileTaskStatus.COMPLETED)

        background_worker = asyncio.create_task(run_background())
        normal_worker = asyncio.create_task(run_normal())
        release_blocker.set()
        await asyncio.wait_for(normal_started.wait(), timeout=1)

        self.assertEqual(order, ["normal"])
        self.assertFalse(background_started.is_set())

        release_normal.set()
        await asyncio.wait_for(background_started.wait(), timeout=1)
        await asyncio.wait_for(
            asyncio.gather(blocker_worker, normal_worker, background_worker),
            timeout=2,
        )
        self.assertEqual(order, ["normal", "background"])
        self.assertFalse(queue._active_leases)
        self.assertFalse(queue._waiting)

    async def test_register_admit_and_release(self):
        ticket = await self.register_task(
            "unit test", "alice", size=32 * queue._MIB
        )
        async with queue.upload_manager.admit_file_task(ticket.task_id):
            self.assertEqual((await queue.upload_manager.queue_positions())[ticket.task_id], 0)
            self.assertEqual(
                queue.upload_manager.current_reservation(),
                queue.reservation_bytes(32 * queue._MIB),
            )
        self.assertNotIn(ticket.task_id, await queue.upload_manager.queue_positions())

    async def test_capacity_exhaustion_keeps_second_task_waiting(self):
        self.disk = DiskUsage(queue._GIB, 0, queue._GIB)
        first = await self.register_task(
            "large", "alice", size=480 * queue._MIB
        )
        second = await self.register_task(
            "waiting", "bob", size=32 * queue._MIB
        )
        async with queue.upload_manager.admit_file_task(first.task_id):
            positions = await queue.upload_manager.queue_positions()
            self.assertEqual(positions[first.task_id], 0)
            self.assertGreater(positions[second.task_id], 0)
            await queue.upload_manager.cancel_file_task(second.task_id)

    async def test_reservation_growth_is_atomic_and_bounded(self):
        ticket = await self.register_task(
            "grow", "alice", size=32 * queue._MIB
        )
        async with queue.upload_manager.admit_file_task(ticket.task_id):
            grown = await queue.upload_manager.grow_reservation(80 * queue._MIB)
            self.assertEqual(grown, 80 * queue._MIB)
            self.assertEqual(queue.upload_manager.current_reservation(), 80 * queue._MIB)

    async def test_capacity_snapshot_accounts_for_active_reservations(self):
        ticket = await self.register_task("capacity", "alice", size=32 * queue._MIB)
        async with queue.upload_manager.admit_file_task(ticket.task_id):
            available = await queue.upload_manager.capacity()
            self.assertLess(available, queue.usable_disk_capacity())


    async def test_cancelling_active_worker_releases_after_context_cleanup(self):
        ticket = await self.register_task("active-cancel", "alice", size=32 * queue._MIB)
        entered = asyncio.Event()
        never = asyncio.Event()

        async def hold():
            async with queue.upload_manager.admit_file_task(ticket.task_id):
                entered.set()
                await never.wait()

        worker = asyncio.create_task(hold())
        await asyncio.wait_for(entered.wait(), timeout=2)
        worker.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await worker
        self.assertNotIn(ticket.task_id, await queue.upload_manager.queue_positions())
        self.assertNotIn(ticket.task_id, queue._active_leases)


    async def test_group_progress_sync_updates_canonical_task_and_parent(self):
        parent = ensure_group_parent(
            "torrent-progress-sync", username="alice", source_type="torrent",
            name="Example torrent", destination_directory="/home",
        )
        item = {
            "file_index": 0,
            "name": "Example/movie.mkv",
            "size": 100,
            "download_total": 100,
            "download_transfer": 60,
            "upload_total": 100,
            "upload_transfer": 20,
            "progress_transfer": 40,
            "status": "downloading",
            "message": "Downloading selected torrent file",
        }
        task = await register_group_file_task(
            parent.job_id, item, username="alice", source_type="torrent",
            destination_directory="/home",
            estimated_size=100, peak_staging_requirement=100,
        )
        queue.upload_manager.transition_task(task.task_id, FileTaskStatus.ADMITTED)
        sync_group_file_task(item)
        self.assertEqual(task.status, FileTaskStatus.DOWNLOADING)
        self.assertEqual(task.progress_bytes, 40)
        self.assertEqual(task.progress_total, 100)
        self.assertEqual(parent.progress_bytes, 40)
        self.assertEqual(parent.progress_total, 100)

        item["download_transfer"] = 80
        item["upload_transfer"] = 40
        item["progress_transfer"] = 60
        sync_group_file_task(item)
        self.assertEqual(task.progress_bytes, 60)
        self.assertEqual(parent.progress_bytes, 60)



    async def test_file_task_registration_parent_progress_and_snapshot(self):
        parent = queue.upload_manager.register_parent_job(
            "parent-1", user_id="user-1", username="alice",
            source_type="http_directory", name="Folder import",
            destination_directory="/home",
        )
        first = await queue.upload_manager.register_file_task(
            task_id="file-1", parent_source_job_id=parent.job_id,
            user_id="user-1", username="alice", source_type="http",
            original_filename="one.bin", destination_directory="/home",
            estimated_size=900 * queue._MIB,
            peak_staging_requirement=900 * queue._MIB,
            source_metadata={"url_host": "example.test", "custom": {"index": 1}},
        )
        second = None
        async with queue.upload_manager.admit_file_task(first.task_id):
            queue.upload_manager.transition_task(first.task_id, FileTaskStatus.DOWNLOADING)
            queue.upload_manager.update_task_progress(first.task_id, 450 * queue._MIB, 900 * queue._MIB)
            second = await queue.upload_manager.register_file_task(
                task_id="file-2", parent_source_job_id=parent.job_id,
                user_id="user-1", username="alice", source_type="http",
                original_filename="two.bin", destination_directory="/home",
                estimated_size=700 * queue._MIB,
                peak_staging_requirement=700 * queue._MIB,
                source_metadata={"url_host": "example.test"},
            )
            self.assertEqual(queue.upload_manager._task_tickets["file-2"].ticket_id, "file-2")
            self.assertFalse(queue.upload_manager._task_tickets["file-2"].inherited)
            snapshot = await queue.upload_manager.snapshot(username="alice")
            self.assertEqual([item["task_id"] for item in snapshot["active_tasks"]], ["file-1"])
            self.assertEqual([item["task_id"] for item in snapshot["waiting_tasks"]], ["file-2"])
            self.assertGreater(snapshot["waiting_tasks"][0]["queue_position"], 0)
            self.assertEqual(snapshot["active_tasks"][0]["current_reserved_bytes"], 0)
            self.assertEqual(first.metadata["custom"]["index"], 1)
            self.assertEqual(parent.total_tasks, 2)
            self.assertEqual(parent.progress_bytes, 450 * queue._MIB)
            queue.upload_manager.transition_task(first.task_id, FileTaskStatus.COMPLETED)
        await queue.upload_manager.cancel_file_task(second.task_id)
        self.assertEqual(parent.completed_tasks, 1)
        self.assertEqual(parent.cancelled_tasks, 1)
        self.assertEqual(parent.status, "completed_with_skips")


    async def test_parent_progress_updates_incrementally_without_scanning_children(self):
        parent = queue.upload_manager.register_parent_job(
            "incremental-progress", username="alice", source_type="torrent",
        )
        first = await queue.upload_manager.register_file_task(
            task_id="incremental-first", parent_source_job_id=parent.job_id,
            username="alice", source_type="torrent", original_filename="first.bin",
            estimated_size=100, defer_admission=True,
        )
        second = await queue.upload_manager.register_file_task(
            task_id="incremental-second", parent_source_job_id=parent.job_id,
            username="alice", source_type="torrent", original_filename="second.bin",
            estimated_size=200, defer_admission=True,
        )
        # The hot progress path must not walk the parent's children.
        with patch.object(queue.upload_manager, "_refresh_parent", side_effect=AssertionError("full parent scan")):
            queue.upload_manager.update_task_progress(first.task_id, 25, 100)
            queue.upload_manager.update_task_progress(second.task_id, 50, 200)
            queue.upload_manager.update_task_progress(first.task_id, 40, 120)
        self.assertEqual(parent.progress_bytes, 90)
        self.assertEqual(parent.progress_total, 320)
        self.assertAlmostEqual(parent.progress_percent, 90 * 100 / 320)

    async def test_identical_parent_progress_callbacks_are_noops(self):
        parent = queue.upload_manager.register_parent_job(
            "identical-progress", username="alice", source_type="torrent",
        )
        task = await queue.upload_manager.register_file_task(
            task_id="identical-progress-child",
            parent_source_job_id=parent.job_id, username="alice",
            source_type="torrent", original_filename="same.bin",
            estimated_size=100, defer_admission=True,
        )
        queue.upload_manager.transition_task(task.task_id, FileTaskStatus.ADMITTED)
        queue.upload_manager.transition_task(task.task_id, FileTaskStatus.DOWNLOADING)
        queue.upload_manager.update_task_progress(task.task_id, 25, 100, "Downloading")
        before = (
            parent.progress_bytes, parent.progress_total,
            parent.progress_percent, parent.status,
        )
        with patch.object(
            queue.upload_manager, "_refresh_parent",
            side_effect=AssertionError("unchanged progress must not refresh parent"),
        ):
            for _ in range(100):
                queue.upload_manager.update_task_progress(
                    task.task_id, 25, 100, "Downloading",
                )
        self.assertEqual(
            (parent.progress_bytes, parent.progress_total,
             parent.progress_percent, parent.status),
            before,
        )

    async def test_incremental_progress_marks_parent_active_without_full_scan(self):
        parent = queue.upload_manager.register_parent_job(
            "incremental-active", username="alice", source_type="torrent",
        )
        task = await queue.upload_manager.register_file_task(
            task_id="incremental-active-child",
            parent_source_job_id=parent.job_id, username="alice",
            source_type="torrent", original_filename="active.bin",
            estimated_size=100, defer_admission=True,
        )
        queue.upload_manager.transition_task(task.task_id, FileTaskStatus.ADMITTED)
        queue.upload_manager.transition_task(task.task_id, FileTaskStatus.DOWNLOADING)
        with patch.object(
            queue.upload_manager, "_refresh_parent",
            side_effect=AssertionError("progress path must remain O(1)"),
        ):
            queue.upload_manager.update_task_progress(task.task_id, 10, 100)
        self.assertEqual(parent.status, "active")
        self.assertIsNotNone(parent.started_at)
        self.assertEqual(parent.progress_bytes, 10)
        self.assertEqual(parent.progress_total, 100)

    async def test_incremental_parent_progress_preserves_unknown_and_estimated_totals(self):
        parent = queue.upload_manager.register_parent_job(
            "incremental-unknown", username="alice", source_type="torrent",
        )
        task = await queue.upload_manager.register_file_task(
            task_id="incremental-unknown-child", parent_source_job_id=parent.job_id,
            username="alice", source_type="torrent", original_filename="unknown.bin",
            estimated_size=None, defer_admission=True,
        )
        queue.upload_manager.update_task_progress(task.task_id, 12, None)
        self.assertEqual(parent.progress_bytes, 12)
        self.assertEqual(parent.progress_total, 0)
        queue.upload_manager.update_task_progress(task.task_id, 20, 80)
        self.assertEqual(parent.progress_bytes, 20)
        self.assertEqual(parent.progress_total, 80)

    async def test_parent_job_requires_existing_parent_and_matching_owner(self):
        with self.assertRaises(KeyError):
            await queue.upload_manager.register_file_task(
                task_id="orphan", parent_source_job_id="missing",
                username="alice", original_filename="orphan.bin",
            )
        queue.upload_manager.register_parent_job("owned", username="alice")
        with self.assertRaises(PermissionError):
            await queue.upload_manager.register_file_task(
                task_id="foreign", parent_source_job_id="owned",
                username="bob", original_filename="foreign.bin",
            )



    async def test_browser_and_direct_http_tasks_compete_in_one_global_queue(self):
        self.disk = DiskUsage(queue._GIB, 0, queue._GIB)
        browser = await queue.upload_manager.register_file_task(
            task_id="browser-alice", username="alice", source_type="browser",
            original_filename="browser.bin", estimated_size=480 * queue._MIB,
        )
        direct_http = await queue.upload_manager.register_file_task(
            task_id="http-bob", username="bob", source_type="http",
            original_filename="remote.bin", estimated_size=480 * queue._MIB,
        )
        torrent_parent = queue.upload_manager.register_parent_job(
            "torrent-queue-parent", username="charlie", source_type="torrent",
            name="Competing torrent",
        )
        torrent = await queue.upload_manager.register_file_task(
            task_id="torrent-queue-file", parent_source_job_id=torrent_parent.job_id,
            username="charlie", source_type="torrent",
            original_filename="movie.mkv", estimated_size=480 * queue._MIB,
        )
        async with queue.upload_manager.admit_file_task(browser.task_id):
            snapshot = await queue.upload_manager.snapshot()
            self.assertEqual([item["task_id"] for item in snapshot["active_tasks"]], ["browser-alice"])
            self.assertEqual(
                {item["task_id"] for item in snapshot["waiting_tasks"]},
                {"http-bob", "torrent-queue-file"},
            )
            self.assertTrue(all(item["queue_position"] > 0 for item in snapshot["waiting_tasks"]))
            await queue.upload_manager.cancel_file_task(direct_http.task_id)
        self.assertEqual(browser.status, FileTaskStatus.FAILED)
        async with queue.upload_manager.admit_file_task(torrent.task_id):
            self.assertEqual(torrent.status, FileTaskStatus.ADMITTED)

    async def test_pre_registered_browser_batch_task_reuses_existing_ticket(self):
        parent = queue.upload_manager.register_parent_job(
            "browser-pre-registered-parent", username="alice",
            source_type="browser_batch",
        )
        task = await queue.upload_manager.register_file_task(
            task_id="browser-pre-registered-child",
            parent_source_job_id=parent.job_id,
            username="alice", source_type="browser",
            original_filename="movie.mkv",
            destination_directory="/home",
            estimated_size=64 * queue._MIB,
            peak_staging_requirement=64 * queue._MIB,
            root=queue.TRANSFER_PATH / "alice" / "browser-pre-registered-child",
        )

        # Batch registration creates the ticket while the task remains PENDING.
        self.assertEqual(task.status, FileTaskStatus.PENDING)
        self.assertTrue(queue.upload_manager.has_file_task_ticket(task.task_id))
        existing_ticket = queue.upload_manager._task_tickets[task.task_id]

        # Mirror the /upload endpoint's admission guard: an already-ticketed
        # pending task must reuse its ticket instead of enqueueing it again.
        if (
            task.status == FileTaskStatus.PENDING
            and not queue.upload_manager.has_file_task_ticket(task.task_id)
        ):
            await queue.upload_manager.enqueue_file_task(
                task.task_id, estimated_size=64 * queue._MIB,
                peak_staging_requirement=64 * queue._MIB,
            )
        self.assertIs(queue.upload_manager._task_tickets[task.task_id], existing_ticket)

        async with queue.upload_manager.admit_file_task(task.task_id):
            queue.upload_manager.transition_task(task.task_id, FileTaskStatus.DOWNLOADING)
            queue.upload_manager.transition_task(task.task_id, FileTaskStatus.COMPLETED)
        self.assertEqual(task.status, FileTaskStatus.COMPLETED)
        self.assertFalse(queue.upload_manager.has_file_task_ticket(task.task_id))

    async def test_multiple_browser_batches_create_independent_file_tickets(self):
        first_parent = queue.upload_manager.register_parent_job(
            "batch-one", username="alice", source_type="browser_batch",
        )
        second_parent = queue.upload_manager.register_parent_job(
            "batch-two", username="bob", source_type="browser_batch",
        )
        for parent, task_id in (
            (first_parent, "batch-one-file-1"),
            (first_parent, "batch-one-file-2"),
            (second_parent, "batch-two-file-1"),
        ):
            await queue.upload_manager.register_file_task(
                task_id=task_id, parent_source_job_id=parent.job_id,
                username=parent.username, source_type="browser",
                original_filename=f"{task_id}.bin", estimated_size=16 * queue._MIB,
            )
        self.assertEqual(len(queue._tickets), 3)
        self.assertEqual(len({ticket.ticket_id for ticket in queue._tickets.values()}), 3)
        self.assertEqual(first_parent.total_tasks, 2)
        self.assertEqual(second_parent.total_tasks, 1)



    async def test_hundred_browser_files_are_one_hundred_global_tasks(self):
        parent = queue.upload_manager.register_parent_job(
            "hundred-file-batch", username="alice", source_type="browser_batch",
        )
        task_ids = []
        for index in range(100):
            task = await queue.upload_manager.register_file_task(
                task_id=f"browser-file-{index}", parent_source_job_id=parent.job_id,
                username="alice", source_type="browser",
                original_filename=f"file-{index}.bin",
                estimated_size=8 * queue._MIB,
            )
            task_ids.append(task.task_id)
        self.assertEqual(parent.total_tasks, 100)
        self.assertEqual(len(queue._tickets), 100)
        self.assertEqual(len(set(task_ids)), 100)
        self.assertTrue(all(task_id in queue.upload_manager._task_tickets for task_id in task_ids))
        # Registration alone creates waiting tickets; workers acquire leases
        # only after entering their admission contexts. The active concurrency
        # behavior is exercised by the single-account lease test above.


    async def test_http_drive_youtube_and_torrent_children_share_one_global_queue(self):
        self.disk = DiskUsage(1126 * queue._MIB, 0, 1126 * queue._MIB)
        sources = ("http_directory", "google_drive_folder", "youtube", "torrent")
        records = []
        for index, source_type in enumerate(sources):
            group_id = f"mixed-{source_type}"
            parent = ensure_group_parent(
                group_id, username=f"user-{index}", source_type=source_type,
                name=source_type, destination_directory="/home",
            )
            item = {
                "file_index": 0, "name": f"{source_type}.bin",
                "status": "queued", "download_transfer": 0,
                "download_total": 300 * queue._MIB,
                "upload_transfer": 0, "upload_total": 300 * queue._MIB,
            }
            root = queue.TRANSFER_PATH / source_type / member_ticket_id(group_id, 0)
            await register_group_file_task(
                group_id, item, username=f"user-{index}", source_type=source_type,
                destination_directory="/home", estimated_size=None, root=root,
            )
            records.append((group_id, item, source_type, f"user-{index}", root, parent))

        release_first = asyncio.Event()

        async def run_child(record, hold=None):
            group_id, item, source_type, username, root, _parent = record
            async with group_file_slot(
                group_id, item, username, 300 * queue._MIB,
                source_type=source_type, destination_directory="/home", root=root,
                shared_unknown=False,
            ) as task:
                task.transition(FileTaskStatus.DOWNLOADING)
                if hold is not None:
                    await hold.wait()
                item.update(status="completed", download_transfer=300 * queue._MIB,
                            upload_transfer=300 * queue._MIB)
                sync_group_file_task(item)

        first = asyncio.create_task(run_child(records[0], release_first))
        await asyncio.sleep(0.05)
        second = asyncio.create_task(run_child(records[1]))
        third = asyncio.create_task(run_child(records[2]))
        fourth = asyncio.create_task(run_child(records[3]))
        await asyncio.sleep(0.05)
        snapshot = await queue.upload_manager.snapshot()
        self.assertEqual(len(snapshot["active_tasks"]), 1)
        self.assertEqual(len(snapshot["waiting_tasks"]), 3)
        release_first.set()
        await first
        await asyncio.gather(second, third, fourth)
        self.assertTrue(all(record[5].completed_tasks == 1 for record in records))
        self.assertEqual(len(queue._active_leases), 0)




    async def test_completed_http_directory_record_is_skipped_without_admission(self):
        parent_id = "http-directory-skip"
        parent = ensure_group_parent(
            parent_id, username="alice", source_type="http_directory",
            name="Remote folder", destination_directory="/home",
        )
        item = {
            "file_index": 4, "name": "Remote folder/movie.mkv",
            "status": "completed", "message": "Already uploaded; skipped",
            "size": 128 * queue._MIB, "total": 128 * queue._MIB,
            "download_transfer": 128 * queue._MIB, "upload_transfer": 128 * queue._MIB,
        }
        task = await register_group_file_task(
            parent_id, item, username="alice", source_type="http_directory",
            destination_directory="/home", estimated_size=128 * queue._MIB,
            root=queue.TRANSFER_PATH / "http-directory" / "skip",
        )
        sync_group_file_task(item)
        self.assertEqual(task.status, FileTaskStatus.SKIPPED)
        self.assertEqual(parent.skipped_tasks, 1)
        self.assertFalse(queue.upload_manager.has_file_task_ticket(task.task_id))



    async def test_three_torrent_children_run_sequentially_even_when_capacity_allows(self):
        self.disk = DiskUsage(200 * queue._GIB, 0, 200 * queue._GIB)
        parent_id = "torrent-three-sequential"
        ensure_group_parent(
            parent_id, username="alice", source_type="torrent",
            name="Three-file torrent", destination_directory="/home",
            metadata={"torrent_size": 1024 * queue._GIB},
        )
        releases = [asyncio.Event() for _ in range(3)]
        entered: list[int] = []
        active = 0
        peak_active = 0

        async def hold(index: int, size: int):
            nonlocal active, peak_active
            item = {"file_index": index, "name": f"file-{index}.bin", "status": "queued"}
            async with group_file_slot(
                parent_id, item, "alice", size * queue._GIB,
                source_type="torrent", destination_directory="/home",
                root=queue.TRANSFER_PATH / "torrent-three-sequential" / f"file-{index}",
                peak_staging_requirement=size * queue._GIB + 2 * 16 * queue._MIB,
            ):
                active += 1
                peak_active = max(peak_active, active)
                entered.append(index)
                try:
                    await releases[index].wait()
                finally:
                    active -= 1
                item.update(status="completed", message="Completed")

        workers = [
            asyncio.create_task(hold(0, 30)),
            asyncio.create_task(hold(1, 50)),
            asyncio.create_task(hold(2, 80)),
        ]
        try:
            for expected in range(3):
                deadline = asyncio.get_running_loop().time() + 2
                while len(entered) <= expected and asyncio.get_running_loop().time() < deadline:
                    await asyncio.sleep(.01)
                self.assertEqual(entered, list(range(expected + 1)))
                self.assertEqual(active, 1)
                self.assertEqual(peak_active, 1)
                releases[expected].set()
            await asyncio.gather(*workers)
            self.assertEqual(entered, [0, 1, 2])
            self.assertEqual(peak_active, 1)
            self.assertEqual(len(queue._active_leases), 0)
        finally:
            for release in releases:
                release.set()
            await asyncio.gather(*workers, return_exceptions=True)

    async def test_parent_group_cancellation_cancels_all_waiting_children(self):
        parent_id = "cancel-all-group"
        ensure_group_parent(
            parent_id, username="alice", source_type="google_drive_folder",
            name="Drive folder", destination_directory="/home",
        )
        tasks = []
        for index in range(3):
            item = {"file_index": index, "name": f"file-{index}.bin", "status": "queued"}
            task = await register_group_file_task(
                parent_id, item, username="alice", source_type="google_drive_folder",
                destination_directory="/home",
                root=queue.TRANSFER_PATH / "drive" / f"child-{index}",
            )
            tasks.append(task)
        await cancel_group_file_tasks(parent_id)
        self.assertTrue(all(task.status == FileTaskStatus.CANCELLED for task in tasks))
        self.assertTrue(all(not queue.upload_manager.has_file_task_ticket(task.task_id) for task in tasks))
        self.assertEqual(queue.upload_manager.get_parent_job(parent_id).cancelled_tasks, 3)


    async def test_torrent_submission_registers_individual_child_tasks_only(self):
        parent_id = "torrent-parent-file-tasks"
        parent = ensure_group_parent(
            parent_id, username="alice", source_type="torrent",
            name="Large aggregate torrent", destination_directory="/home",
            metadata={"torrent_size": 1024 * queue._GIB},
        )
        tasks = []
        for index, size in enumerate((30, 50, 80, 300)):
            item = {
                "file_index": index, "name": f"file-{index}.bin",
                "size": size * queue._GIB, "status": "queued",
            }
            task = await register_group_file_task(
                parent_id, item, username="alice", source_type="torrent",
                destination_directory="/home",
                estimated_size=size * queue._GIB,
                peak_staging_requirement=size * queue._GIB + 2 * 16 * queue._MIB,
                root=queue.TRANSFER_PATH / "torrent-tasks" / parent_id / f"file-{index}",
            )
            tasks.append(task)
        self.assertEqual(len(parent.task_ids), 4)
        self.assertEqual(len({task.task_id for task in tasks}), 4)
        self.assertEqual({task.parent_source_job_id for task in tasks}, {parent_id})
        self.assertTrue(all(task.source_type == "torrent" for task in tasks))
        self.assertFalse(queue.upload_manager.has_file_task_ticket(parent_id))
        self.assertTrue(all(task.status == FileTaskStatus.PENDING for task in tasks))
        self.assertLess(queue.max_staging_file_size(2 * 16 * queue._MIB), 300 * queue._GIB)

    async def test_torrent_parent_cancellation_cancels_every_waiting_file_task(self):
        parent_id = "torrent-cancel-parent"
        ensure_group_parent(
            parent_id, username="alice", source_type="torrent",
            name="Torrent", destination_directory="/home",
        )
        tasks = []
        for index in range(3):
            item = {"file_index": index, "name": f"video-{index}.mkv", "status": "queued"}
            tasks.append(await register_group_file_task(
                parent_id, item, username="alice", source_type="torrent",
                destination_directory="/home",
                estimated_size=32 * queue._MIB,
                peak_staging_requirement=32 * queue._MIB + 2 * 16 * queue._MIB,
                root=queue.TRANSFER_PATH / "torrent-cancel" / f"file-{index}",
            ))
        await cancel_group_file_tasks(parent_id)
        self.assertTrue(all(task.status == FileTaskStatus.CANCELLED for task in tasks))
        self.assertEqual(queue.upload_manager.get_parent_job(parent_id).cancelled_tasks, 3)

    async def test_torrent_file_lease_stays_held_until_native_cleanup_finishes(self):
        parent_id = "torrent-native-cleanup-lease"
        ensure_group_parent(
            parent_id, username="alice", source_type="torrent",
            name="test-torrent", destination_directory="/",
        )
        root = Path(self.temp.name) / "torrent" / "file-0"
        cleanup_started = asyncio.Event()
        cleanup_release = asyncio.Event()
        item = {
            "file_index": 0, "name": "movie.mkv", "size": 32 * queue._MIB,
            "status": "queued", "message": "Waiting for disk space",
        }
        task_id = member_ticket_id(parent_id, 0)

        async def run_file():
            async with group_file_slot(
                parent_id, item, "alice", item["size"], source_type="torrent",
                destination_directory="/", root=root,
                peak_staging_requirement=item["size"] + 2 * queue._MIB,
            ):
                root.mkdir(parents=True, exist_ok=True)
                (root / "native.part").write_bytes(b"native staging")
                cleanup_started.set()
                await cleanup_release.wait()
                # Stands in for confirmed native handle/session detachment,
                # followed by removal of the complete private task root.
                shutil.rmtree(root)
                item.update(status="completed", message="Completed")

        worker = asyncio.create_task(run_file())
        await asyncio.wait_for(cleanup_started.wait(), timeout=2)
        self.assertIn(task_id, queue._active_leases)
        self.assertTrue(root.exists())
        cleanup_release.set()
        await asyncio.wait_for(worker, timeout=2)
        self.assertFalse(root.exists())
        self.assertNotIn(task_id, queue._active_leases)

    async def test_grouped_file_cancellation_releases_its_global_lease(self):
        parent_id = "cancel-group"
        ensure_group_parent(
            parent_id, username="alice", source_type="youtube_playlist",
            name="playlist", destination_directory="/home",
        )
        item = {"file_index": 0, "name": "video.mp4", "status": "queued"}
        root = queue.TRANSFER_PATH / "youtube" / member_ticket_id(parent_id, 0)
        entered = asyncio.Event()

        async def worker():
            async with group_file_slot(
                parent_id, item, "alice", 24 * queue._MIB,
                source_type="youtube", destination_directory="/home", root=root,
            ):
                root.mkdir(parents=True, exist_ok=True)
                payload = root / "partial.mp4"
                payload.write_bytes(b"partial")
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    payload.unlink(missing_ok=True)
                    root.rmdir()

        active = asyncio.create_task(worker())
        await asyncio.wait_for(entered.wait(), timeout=2)
        task_id = member_ticket_id(parent_id, 0)
        active.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await active
        self.assertEqual(queue.upload_manager.get_file_task(task_id).status, FileTaskStatus.CANCELLED)
        self.assertNotIn(task_id, queue._active_leases)
        self.assertNotIn(task_id, queue.upload_manager._task_tickets)
        self.assertFalse(root.exists())

    async def test_unknown_size_guarded_writer_grows_before_next_write(self):
        root = queue.TRANSFER_PATH / "youtube" / "unknown-growth"
        task = await queue.upload_manager.register_file_task(
            task_id="unknown-growth", username="alice", source_type="youtube",
            original_filename="unknown.mp4", root=root,
                defer_admission=True,
        )
        await queue.upload_manager.enqueue_file_task(
            task.task_id, estimated_size=None, peak_staging_requirement=None,
            root=root, shared_unknown=True, unknown_size=True,
        )
        async with queue.upload_manager.admit_file_task(task.task_id):
            queue.upload_manager.transition_task(task.task_id, FileTaskStatus.DOWNLOADING)
            lease = queue._active_leases[task.task_id]
            lease.budget = queue._MIB
            root.mkdir(parents=True, exist_ok=True)

            def write_payload():
                with (root / "payload.bin").open("wb", buffering=0) as output:
                    queue.guarded_write(output, b"x" * (2 * queue._MIB))

            await queue.run_staging_thread(write_payload)
            self.assertGreaterEqual(lease.budget, 2 * queue._MIB)
            # The yt-dlp progress hook reserves room for a coexisting merged output.
            await queue.run_staging_thread(queue.guard_media_progress)
            self.assertGreaterEqual(lease.budget, 20 * queue._MIB)
            queue.upload_manager.transition_task(task.task_id, FileTaskStatus.COMPLETED)
        self.assertNotIn(task.task_id, queue._active_leases)

    async def test_deferred_direct_http_task_is_enqueued_after_size_probe(self):
        task = await queue.upload_manager.register_file_task(
            task_id="http-deferred", username="alice", source_type="http",
            original_filename="remote.bin", defer_admission=True,
            source_metadata={"probe": "pending"},
        )
        self.assertEqual(task.status, FileTaskStatus.PENDING)
        self.assertNotIn(task.task_id, queue.upload_manager._task_tickets)
        await queue.upload_manager.enqueue_file_task(
            task.task_id, estimated_size=64 * queue._MIB,
            peak_staging_requirement=64 * queue._MIB,
        )
        self.assertEqual(task.status, FileTaskStatus.PENDING)
        self.assertIn(task.task_id, queue.upload_manager._task_tickets)
        async with queue.upload_manager.admit_file_task(task.task_id):
            queue.upload_manager.transition_task(task.task_id, FileTaskStatus.DOWNLOADING)
            queue.upload_manager.transition_task(task.task_id, FileTaskStatus.COMPLETED)


    async def test_file_task_cancellation_removes_waiting_ticket(self):
        task = await queue.upload_manager.register_file_task(
            task_id="cancelled-file", username="alice", source_type="browser",
            original_filename="cancelled.bin", estimated_size=24 * queue._MIB,
        )
        await queue.upload_manager.cancel_file_task(task.task_id)
        self.assertEqual(task.status, FileTaskStatus.CANCELLED)
        self.assertNotIn(task.task_id, queue._waiting)
        self.assertNotIn(task.task_id, queue.upload_manager._task_tickets)
        self.assertNotIn(task.task_id, queue._active_leases)

    async def test_failed_file_task_releases_active_reservation(self):
        task = await queue.upload_manager.register_file_task(
            task_id="failed-file", username="alice", source_type="http",
            original_filename="failed.bin", estimated_size=24 * queue._MIB,
        )
        with self.assertRaisesRegex(RuntimeError, "simulated source failure"):
            async with queue.upload_manager.admit_file_task(task.task_id):
                queue.upload_manager.transition_task(task.task_id, FileTaskStatus.DOWNLOADING)
                raise RuntimeError("simulated source failure")
        self.assertEqual(task.status, FileTaskStatus.FAILED)
        self.assertNotIn(task.task_id, queue._active_leases)
        self.assertNotIn(task.task_id, queue.upload_manager._task_tickets)
        self.assertEqual(task.current_reserved_bytes, 0)

    async def test_cancel_waiting_task_releases_queue_entry(self):
        self.disk = DiskUsage(queue._GIB, 0, queue._GIB)
        first = await self.register_task("large", "alice", size=480 * queue._MIB)
        second = await self.register_task("cancel", "bob", size=32 * queue._MIB)
        async with queue.upload_manager.admit_file_task(first.task_id):
            await queue.upload_manager.cancel_file_task(second.task_id)
            self.assertNotIn(second.task_id, await queue.upload_manager.queue_positions())



    async def test_manager_cancellation_drains_writer_before_cleanup_and_release(self):
        task_id = "cancel-drains-writer"
        root = queue.TRANSFER_PATH / "cancel-drains-writer"
        task = await queue.upload_manager.register_file_task(
            task_id=task_id, username="alice", source_type="http",
            original_filename="partial.bin", estimated_size=32 * queue._MIB,
            root=root,
        )
        writer_started = threading.Event()
        writer_release = threading.Event()

        def slow_writer():
            root.mkdir(parents=True, exist_ok=True)
            with (root / "partial.bin").open("wb") as output:
                output.write(b"before-cancel")
                writer_started.set()
                if not writer_release.wait(timeout=3):
                    raise TimeoutError("test writer was not released")
                output.write(b"-after-cancel")

        async def run_task():
            async with queue.upload_manager.admit_file_task(task_id):
                queue.upload_manager.transition_task(task_id, FileTaskStatus.DOWNLOADING)
                await queue.run_staging_thread(slow_writer)
                queue.upload_manager.transition_task(task_id, FileTaskStatus.COMPLETED)

        worker = asyncio.create_task(run_task())
        self.assertTrue(await asyncio.to_thread(writer_started.wait, 2))
        cancellation = asyncio.create_task(queue.upload_manager.cancel_file_task(task_id))
        await asyncio.sleep(0.05)
        self.assertIn(task_id, queue._active_leases)
        self.assertFalse(worker.done())
        self.assertTrue(root.exists())
        writer_release.set()
        await asyncio.wait_for(cancellation, timeout=3)
        await asyncio.gather(worker, return_exceptions=True)
        self.assertEqual(task.status, FileTaskStatus.CANCELLED)
        self.assertNotIn(task_id, queue._active_leases)
        self.assertFalse(root.exists())
        self.assertNotIn(task_id, queue.upload_manager._task_owners)

    async def test_staging_cleanup_is_idempotent(self):
        root = queue.TRANSFER_PATH / "idempotent-cleanup"
        root.mkdir(parents=True)
        (root / "temporary.bin").write_bytes(b"temporary")
        queue._cleanup_staging_root(root)
        queue._cleanup_staging_root(root)
        self.assertFalse(root.exists())

    async def test_cleanup_failure_keeps_disk_reservation_held(self):
        task_id = "cleanup-fails-closed"
        root = queue.TRANSFER_PATH / task_id
        task = await queue.upload_manager.register_file_task(
            task_id=task_id, username="alice", source_type="http",
            original_filename="cleanup.bin", estimated_size=16 * queue._MIB,
            root=root,
        )
        with patch.object(queue, "_cleanup_staging_root", side_effect=OSError("busy file")):
            with self.assertRaisesRegex(RuntimeError, "reservation retained"):
                async with queue.upload_manager.admit_file_task(task_id):
                    queue.upload_manager.transition_task(task_id, FileTaskStatus.DOWNLOADING)
                    root.mkdir(parents=True, exist_ok=True)
                    (root / "busy.bin").write_bytes(b"busy")
                    queue.upload_manager.transition_task(task_id, FileTaskStatus.COMPLETED)
        self.assertIn(task_id, queue._active_leases)
        snapshot = await queue.upload_manager.snapshot(username="alice")
        row = next(item for item in snapshot["tasks"] if item["task_id"] == task_id)
        self.assertEqual(row["current_reserved_bytes"], 0)
        self.assertIn(task_id, [item["task_id"] for item in snapshot["active_tasks"]])
        queue._cleanup_staging_root(root)
        await queue._release(queue._tickets[task_id])
        self.assertNotIn(task_id, queue._active_leases)



    async def test_failed_task_can_retry_after_cleanup_and_resets_attempt_state(self):
        parent = queue.upload_manager.register_parent_job(
            "retry-parent", username="alice", source_type="http_directory",
        )
        task = await queue.upload_manager.register_file_task(
            task_id="retry-failed", parent_source_job_id=parent.job_id,
            username="alice", source_type="http", original_filename="retry.bin",
            estimated_size=16 * queue._MIB,
        )
        with self.assertRaisesRegex(RuntimeError, "first attempt failed"):
            async with queue.upload_manager.admit_file_task(task.task_id):
                queue.upload_manager.transition_task(task.task_id, FileTaskStatus.DOWNLOADING)
                queue.upload_manager.update_task_progress(task.task_id, 8, 16)
                raise RuntimeError("first attempt failed")
        self.assertEqual(task.status, FileTaskStatus.FAILED)
        self.assertEqual(parent.failed_tasks, 1)
        await queue.upload_manager.retry_file_task(
            task.task_id, estimated_size=24 * queue._MIB,
            peak_staging_requirement=24 * queue._MIB,
        )
        self.assertEqual(task.status, FileTaskStatus.PENDING)
        self.assertEqual(task.progress_bytes, 0)
        self.assertEqual(task.error, "")
        self.assertIsNone(task.completed_at)
        self.assertEqual(parent.failed_tasks, 0)
        async with queue.upload_manager.admit_file_task(task.task_id):
            queue.upload_manager.transition_task(task.task_id, FileTaskStatus.COMPLETED)
        self.assertEqual(task.status, FileTaskStatus.COMPLETED)
        self.assertEqual(parent.completed_tasks, 1)

    async def test_completed_task_cannot_be_retried_or_admitted_again(self):
        task = await queue.upload_manager.register_file_task(
            task_id="completed-is-terminal", username="alice",
            source_type="http", original_filename="done.bin",
            estimated_size=8 * queue._MIB,
        )
        async with queue.upload_manager.admit_file_task(task.task_id):
            queue.upload_manager.transition_task(task.task_id, FileTaskStatus.DOWNLOADING)
            queue.upload_manager.transition_task(task.task_id, FileTaskStatus.COMPLETED)
        with self.assertRaisesRegex(RuntimeError, "size-corrected waiting, failed, or cancelled"):
            await queue.upload_manager.retry_file_task(
                task.task_id, estimated_size=8 * queue._MIB,
            )
        with self.assertRaisesRegex(RuntimeError, "Cannot enqueue file task"):
            await queue.upload_manager.enqueue_file_task(
                task.task_id, estimated_size=8 * queue._MIB,
            )
        self.assertEqual(task.status, FileTaskStatus.COMPLETED)
        self.assertNotIn(task.task_id, queue.upload_manager._task_tickets)

    async def test_parent_reports_partial_failures_after_mixed_outcomes(self):
        parent = queue.upload_manager.register_parent_job(
            "partial-failure-parent", username="alice", source_type="http_directory",
        )
        for task_id in ("partial-ok", "partial-fail", "partial-cancel"):
            await queue.upload_manager.register_file_task(
                task_id=task_id, parent_source_job_id=parent.job_id,
                username="alice", source_type="http", original_filename=task_id,
                estimated_size=8 * queue._MIB,
            )
        async with queue.upload_manager.admit_file_task("partial-ok"):
            queue.upload_manager.transition_task("partial-ok", FileTaskStatus.COMPLETED)
        await queue.upload_manager.fail_file_task(
            "partial-fail", error="upstream unavailable", error_type="HTTPError",
        )
        await queue.upload_manager.cancel_file_task("partial-cancel")
        self.assertEqual(parent.completed_tasks, 1)
        self.assertEqual(parent.failed_tasks, 1)
        self.assertEqual(parent.cancelled_tasks, 1)
        self.assertEqual(parent.status, "completed_with_errors")


    async def test_external_failure_interrupts_owner_and_unblocks_waiting_task(self):
        self.disk = DiskUsage(queue._GIB, 0, queue._GIB)
        failed = await queue.upload_manager.register_file_task(
            task_id="failing-owner", username="alice", source_type="http",
            original_filename="large.bin", estimated_size=480 * queue._MIB,
        )
        waiting = await queue.upload_manager.register_file_task(
            task_id="after-failure", username="bob", source_type="browser",
            original_filename="small.bin", estimated_size=32 * queue._MIB,
        )
        entered = asyncio.Event()
        waiting_entered = asyncio.Event()
        never = asyncio.Event()

        async def fail_worker():
            async with queue.upload_manager.admit_file_task(failed.task_id):
                queue.upload_manager.transition_task(failed.task_id, FileTaskStatus.DOWNLOADING)
                entered.set()
                await never.wait()

        async def waiting_worker():
            async with queue.upload_manager.admit_file_task(waiting.task_id):
                queue.upload_manager.transition_task(waiting.task_id, FileTaskStatus.DOWNLOADING)
                waiting_entered.set()
                queue.upload_manager.transition_task(waiting.task_id, FileTaskStatus.COMPLETED)

        owner = asyncio.create_task(fail_worker())
        follower = asyncio.create_task(waiting_worker())
        await asyncio.wait_for(entered.wait(), timeout=2)
        await asyncio.sleep(0.05)
        self.assertFalse(waiting_entered.is_set())
        await queue.upload_manager.fail_file_task(
            failed.task_id, error="simulated failure", error_type="RuntimeError",
        )
        await asyncio.wait_for(waiting_entered.wait(), timeout=3)
        await asyncio.gather(owner, follower, return_exceptions=True)
        self.assertEqual(failed.status, FileTaskStatus.FAILED)
        self.assertEqual(waiting.status, FileTaskStatus.COMPLETED)
        self.assertNotIn(failed.task_id, queue._active_leases)
        self.assertNotIn(waiting.task_id, queue._active_leases)



    async def test_legacy_ingestion_api_registers_a_canonical_manager_task(self):
        ticket = await queue.enqueue_ingestion_upload(
            "legacy-adapter.bin", "alice", size=32 * queue._MIB,
        )
        task = queue.upload_manager.get_file_task(ticket.ticket_id)
        self.assertTrue(ticket.manager_task)
        self.assertIsNotNone(task)
        self.assertEqual(task.source_type, "staging")
        self.assertEqual(task.username, "alice")
        async with queue.ingestion_upload_slot(ticket):
            queue.upload_manager.transition_task(
                task.task_id, FileTaskStatus.DOWNLOADING, message="Writing",
            )
        self.assertEqual(task.status, FileTaskStatus.COMPLETED)
        self.assertNotIn(task.task_id, queue.upload_manager._task_tickets)
        self.assertNotIn(task.task_id, queue._active_leases)

    async def test_nested_legacy_ingestion_api_inherits_one_manager_lease(self):
        ticket = await queue.enqueue_ingestion_upload(
            "outer.bin", "alice", size=32 * queue._MIB,
        )
        async with queue.ingestion_upload_slot(ticket):
            nested = await queue.enqueue_ingestion_upload(
                "nested.bin", "alice", size=16 * queue._MIB,
            )
            self.assertTrue(nested.inherited)
            self.assertEqual(nested.ticket_id, ticket.ticket_id)
            async with queue.ingestion_upload_slot(nested):
                pass
            self.assertEqual(len(queue.upload_manager._file_tasks), 1)
        self.assertEqual(
            queue.upload_manager.get_file_task(ticket.ticket_id).status,
            FileTaskStatus.COMPLETED,
        )

    async def test_legacy_ingestion_cancellation_updates_manager_task(self):
        ticket = await queue.enqueue_ingestion_upload(
            "cancel-adapter.bin", "alice", size=32 * queue._MIB,
        )
        await queue.cancel_ingestion_upload(ticket)
        task = queue.upload_manager.get_file_task(ticket.ticket_id)
        self.assertEqual(task.status, FileTaskStatus.CANCELLED)
        self.assertNotIn(ticket.ticket_id, queue._waiting)
        self.assertNotIn(ticket.ticket_id, queue.upload_manager._task_tickets)


class UploadTrayDeltaTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from backend.server.services import upload_state
        self.module = upload_state
        self.username = "delta-test-" + str(id(self))
        self.module.UPLOAD_TRAY_DELTA_STATE.pop(self.username, None)

    async def asyncTearDown(self):
        self.module.UPLOAD_TRAY_DELTA_STATE.pop(self.username, None)
        self.module.UPLOAD_TRAY_DELTA_LOCKS.pop(self.username, None)

    async def test_one_changed_item_does_not_send_sibling_items(self):
        initial = {"batch_id": "batch-a", "name": "Large queue", "status": "uploading",
                   "total_items": 3, "items": [
                       {"name": "a.bin", "status": "completed"},
                       {"name": "b.bin", "status": "uploading", "transfer": 10},
                       {"name": "c.bin", "status": "queued"},
                   ]}
        await self.module.build_upload_tray_delta(self.username, [initial], {"tasks": [], "parent_jobs": []}, 0)
        changed = {**initial, "items": [
            initial["items"][0],
            {**initial["items"][1], "transfer": 20},
            initial["items"][2],
        ]}
        delta = await self.module.build_upload_tray_delta(self.username, [changed], {"tasks": [], "parent_jobs": []}, 1)
        self.assertFalse(delta["full"])
        self.assertNotIn("items", delta["batches"][0])
        self.assertEqual(len(delta["batches"][0]["items_upsert"]), 1)
        self.assertEqual(delta["batches"][0]["items_upsert"][0]["index"], 1)
        self.assertEqual(delta["batches"][0]["items_upsert"][0]["fields"], {"transfer": 20})

    async def test_append_and_truncate_are_indexed_item_changes(self):
        initial = {"batch_id": "batch-b", "status": "uploading",
                   "items": [{"name": "a"}, {"name": "b"}]}
        await self.module.build_upload_tray_delta(self.username, [initial], {"tasks": [], "parent_jobs": []}, 0)
        appended = {**initial, "items": initial["items"] + [{"name": "c"}]}
        delta = await self.module.build_upload_tray_delta(self.username, [appended], {"tasks": [], "parent_jobs": []}, 1)
        change = delta["batches"][0]
        self.assertEqual(change["items_length"], 3)
        self.assertEqual([item["index"] for item in change["items_upsert"]], [2])
        truncated = {**appended, "items": appended["items"][:2]}
        delta = await self.module.build_upload_tray_delta(self.username, [truncated], {"tasks": [], "parent_jobs": []}, 2)
        self.assertEqual(delta["batches"][0]["items_length"], 2)
        self.assertEqual(delta["batches"][0]["items_upsert"], [])

    async def test_metadata_only_update_omits_item_records(self):
        initial = {"batch_id": "batch-c", "status": "uploading",
                   "message": "Working", "items": [{"name": "a", "status": "uploading"}]}
        await self.module.build_upload_tray_delta(self.username, [initial], {"tasks": [], "parent_jobs": []}, 0)
        changed = {**initial, "message": "Still working"}
        delta = await self.module.build_upload_tray_delta(self.username, [changed], {"tasks": [], "parent_jobs": []}, 1)
        change = delta["batches"][0]
        self.assertEqual(change["metadata"], {"message": "Still working"})
        self.assertEqual(change["items_upsert"], [])

    async def test_revision_gap_still_returns_full_recovery_snapshot(self):
        initial = {"batch_id": "batch-d", "status": "uploading", "items": [{"name": "a"}]}
        await self.module.build_upload_tray_delta(self.username, [initial], {"tasks": [], "parent_jobs": []}, 0)
        for index in range(1, 11):
            changed = {**initial, "message": str(index)}
            await self.module.build_upload_tray_delta(self.username, [changed], {"tasks": [], "parent_jobs": []}, index)
            initial = changed
        recovery = await self.module.build_upload_tray_delta(self.username, [initial], {"tasks": [], "parent_jobs": []}, 1)
        self.assertTrue(recovery["full"])
        self.assertEqual(recovery["batches"], [initial])

if __name__ == "__main__":
    unittest.main()
