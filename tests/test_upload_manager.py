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
        ticket = queue._IngestionUploadTicket("fairness", username="alice")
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

class GroupMemberRegistryTests(unittest.IsolatedAsyncioTestCase):
    async def test_group_member_registry_is_removed_after_worker_completion(self):
        import core.ingestion.groups as groups

        group_id = "member-cleanup-complete"
        item = {"file_index": 4, "status": "queued"}
        finished = asyncio.Event()

        async def run():
            item["status"] = "completed"
            finished.set()

        task = groups.start_group_member(group_id, item, run)
        self.assertIs(groups._members_by_task.get(task), groups._members[(group_id, 4)])
        await asyncio.wait_for(finished.wait(), timeout=1)
        await task
        await asyncio.sleep(0)
        self.assertNotIn(task, groups._members_by_task)
        self.assertNotIn((group_id, 4), groups._members)

    async def test_drain_group_members_uses_direct_task_lookup_and_cleans_registry(self):
        import core.ingestion.groups as groups

        group_id = "member-cleanup-cancel"
        item = {"file_index": 2, "status": "downloading"}
        started = asyncio.Event()
        never = asyncio.Event()

        async def run():
            started.set()
            await never.wait()

        task = groups.start_group_member(group_id, item, run)
        await asyncio.wait_for(started.wait(), timeout=1)
        await groups.drain_group_members([task])
        await asyncio.sleep(0)
        self.assertTrue(task.done())
        self.assertNotIn(task, groups._members_by_task)
        self.assertNotIn((group_id, 2), groups._members)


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
            await queue.upload_manager.cancel_file_task(ticket.ticket_id)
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

    async def test_single_account_can_use_more_than_three_disk_leases(self):
        tickets = [
            await self.register_task(f"single-user-{index}", "alice", size=32 * queue._MIB)
            for index in range(max(8, queue.MAX_ACTIVE_PER_USER + 1))
        ]
        release = asyncio.Event()
        entered = [asyncio.Event() for _ in tickets]

        async def hold(ticket, signal):
            async with queue.upload_manager.admit_file_task(ticket.task_id):
                signal.set()
                await release.wait()

        workers = [asyncio.create_task(hold(ticket, entered[index]))
                   for index, ticket in enumerate(tickets)]
        try:
            await asyncio.wait_for(asyncio.gather(*(event.wait() for event in entered)), timeout=2)
            self.assertGreater(len(queue._active_leases), queue.MAX_ACTIVE_PER_USER)
        finally:
            release.set()
            await asyncio.gather(*workers)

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
            self.assertEqual(snapshot["active_tasks"][0]["current_reserved_bytes"],
                             queue.reservation_bytes(900 * queue._MIB))
            self.assertEqual(first.metadata["custom"]["index"], 1)
            self.assertEqual(parent.total_tasks, 2)
            self.assertEqual(parent.progress_bytes, 450 * queue._MIB)
            queue.upload_manager.transition_task(first.task_id, FileTaskStatus.COMPLETED)
        await queue.upload_manager.cancel_file_task(second.task_id)
        self.assertEqual(parent.completed_tasks, 1)
        self.assertEqual(parent.cancelled_tasks, 1)
        self.assertEqual(parent.status, "completed_with_skips")

    async def test_versioned_snapshot_reuses_stable_serialization_and_refreshes_progress(self):
        parent = queue.upload_manager.register_parent_job(
            "snapshot-cache-parent", username="alice",
            metadata={"source": "http", "nested": {"id": 7}},
        )
        task = await queue.upload_manager.register_file_task(
            task_id="snapshot-cache-task", parent_source_job_id=parent.job_id,
            username="alice", source_type="http", original_filename="cached.bin",
            estimated_size=100,
            defer_admission=True,
            source_metadata={"nested": {"source_id": "stable"}},
        )
        first = await queue.upload_manager.snapshot(username="alice")
        cached_task = queue.upload_manager._task_serialized_cache[task.task_id][1]
        cached_parent = queue.upload_manager._parent_serialized_cache[parent.job_id][1]
        second = await queue.upload_manager.snapshot(username="alice")
        self.assertIs(queue.upload_manager._task_serialized_cache[task.task_id][1], cached_task)
        self.assertIs(queue.upload_manager._parent_serialized_cache[parent.job_id][1], cached_parent)
        self.assertIsNot(first["tasks"][0], second["tasks"][0])
        self.assertEqual(second["tasks"][0]["metadata"], {"nested": {"source_id": "stable"}})
        self.assertNotIn("_child_count", second["parent_jobs"][0])
        self.assertEqual(second["parent_jobs"][0]["task_ids"], [task.task_id])

        queue.upload_manager.transition_task(task.task_id, FileTaskStatus.ADMITTED)
        queue.upload_manager.transition_task(task.task_id, FileTaskStatus.DOWNLOADING)
        queue.upload_manager.update_task_progress(task.task_id, 50, 100, "Receiving")
        third = await queue.upload_manager.snapshot(username="alice")
        self.assertEqual(third["tasks"][0]["progress_bytes"], 50)
        self.assertEqual(third["tasks"][0]["status"], "downloading")
        self.assertEqual(third["parent_jobs"][0]["progress_bytes"], 50)
        self.assertEqual(third["parent_jobs"][0]["progress_percent"], 50.0)
        self.assertIsNot(queue.upload_manager._task_serialized_cache[task.task_id][1], cached_task)
        self.assertIsNot(queue.upload_manager._parent_serialized_cache[parent.job_id][1], cached_parent)

        foreign = await queue.upload_manager.register_file_task(
            task_id="snapshot-cache-foreign", username="bob",
            original_filename="private.bin", estimated_size=10, defer_admission=True,
        )
        alice = await queue.upload_manager.snapshot(username="alice")
        self.assertNotIn(foreign.task_id, {row["task_id"] for row in alice["tasks"]})
        bob = await queue.upload_manager.snapshot(username="bob")
        self.assertIn(foreign.task_id, {row["task_id"] for row in bob["tasks"]})

    async def test_snapshot_metadata_is_detached_and_reused_across_progress(self):
        parent = queue.upload_manager.register_parent_job(
            "snapshot-metadata-parent", username="alice",
            metadata={"nested": {"value": 1}},
        )
        task = await queue.upload_manager.register_file_task(
            task_id="snapshot-metadata-task", parent_source_job_id=parent.job_id,
            username="alice", original_filename="metadata.bin",
            estimated_size=100, defer_admission=True,
            source_metadata={"nested": {"value": 2}},
        )
        first = await queue.upload_manager.snapshot(username="alice")
        first["tasks"][0]["metadata"]["nested"]["value"] = 99
        first["parent_jobs"][0]["metadata"]["nested"]["value"] = 99
        self.assertEqual(task.metadata["nested"]["value"], 2)
        self.assertEqual(parent.metadata["nested"]["value"], 1)
        queue.upload_manager.transition_task(task.task_id, FileTaskStatus.ADMITTED)
        queue.upload_manager.transition_task(task.task_id, FileTaskStatus.DOWNLOADING)
        queue.upload_manager.update_task_progress(task.task_id, 25, 100)
        second = await queue.upload_manager.snapshot(username="alice")
        self.assertEqual(second["tasks"][0]["metadata"]["nested"]["value"], 2)
        self.assertEqual(second["parent_jobs"][0]["metadata"]["nested"]["value"], 1)
        self.assertEqual(second["tasks"][0]["progress_bytes"], 25)

    async def test_snapshot_cache_tracks_retry_and_dynamic_queue_positions(self):
        task = await queue.upload_manager.register_file_task(
            task_id="snapshot-retry-task", username="alice",
            original_filename="retry.bin", estimated_size=32 * queue._MIB,
            defer_admission=True,
        )
        first = await queue.upload_manager.snapshot(username="alice")
        self.assertEqual(first["tasks"][0]["queue_position"], 0)
        queue.upload_manager.transition_task(task.task_id, FileTaskStatus.CANCELLED)
        await queue.upload_manager.retry_file_task(
            task.task_id, estimated_size=64 * queue._MIB,
        )
        retried = await queue.upload_manager.snapshot(username="alice")
        self.assertEqual(retried["tasks"][0]["status"], "waiting_for_disk_capacity")
        self.assertEqual(retried["tasks"][0]["estimated_size"], 64 * queue._MIB)
        self.assertGreater(retried["tasks"][0]["queue_position"], 0)
        await queue.upload_manager.cancel_file_task(task.task_id)
        cancelled = await queue.upload_manager.snapshot(username="alice")
        self.assertEqual(cancelled["tasks"][0]["status"], "cancelled")
        self.assertEqual(cancelled["tasks"][0]["queue_position"], 0)
        self.assertEqual(cancelled["tasks"][0]["current_reserved_bytes"], 0)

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


    async def test_browser_file_reservation_can_be_resized_before_writer_entry(self):
        task = await queue.upload_manager.register_file_task(
            task_id="browser-resize", username="alice", source_type="browser",
            original_filename="resized.bin", estimated_size=32 * queue._MIB,
        )
        original_ticket = queue.upload_manager._task_tickets[task.task_id]
        await queue.upload_manager.resize_waiting_file_task(
            task.task_id, estimated_size=80 * queue._MIB,
            peak_staging_requirement=80 * queue._MIB,
        )
        replacement = queue.upload_manager._task_tickets[task.task_id]
        self.assertIsNot(original_ticket, replacement)
        self.assertEqual(replacement.size, 80 * queue._MIB)
        self.assertEqual(task.estimated_size, 80 * queue._MIB)
        self.assertEqual(task.status, FileTaskStatus.WAITING_FOR_DISK_CAPACITY)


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



    async def test_grouped_child_size_correction_requeues_same_file_task(self):
        parent_id = "http-directory-retry"
        ensure_group_parent(
            parent_id, username="alice", source_type="http_directory",
            name="Remote folder", destination_directory="/home",
        )
        item = {"file_index": 2, "name": "large.bin", "status": "queued"}
        root = queue.TRANSFER_PATH / "http-directory" / "retry"
        task_id = member_ticket_id(parent_id, 2)
        with self.assertRaises(queue.ReservationSizeChanged):
            async with group_file_slot(
                parent_id, item, "alice", 24 * queue._MIB,
                source_type="http_directory", destination_directory="/home", root=root,
            ):
                raise queue.ReservationSizeChanged(48 * queue._MIB, queue.disk_lease_budget())
        task = queue.upload_manager.get_file_task(task_id)
        self.assertEqual(task.status, FileTaskStatus.WAITING_FOR_DISK_CAPACITY)
        self.assertFalse(queue.upload_manager.has_file_task_ticket(task_id))
        async with group_file_slot(
            parent_id, item, "alice", 48 * queue._MIB,
            source_type="http_directory", destination_directory="/home", root=root,
        ) as managed_task:
            managed_task.transition(FileTaskStatus.COMPLETED)
            item.update(status="completed", message="Completed")
        self.assertEqual(task.task_id, task_id)
        self.assertEqual(task.status, FileTaskStatus.COMPLETED)

    async def test_grouped_sync_updates_parent_counters_through_manager_transition(self):
        parent_id = "grouped-sync-parent-delta"
        parent = ensure_group_parent(
            parent_id, username="alice", source_type="http_directory",
            name="Remote folder", destination_directory="/home",
        )
        item = {
            "file_index": 1, "name": "clip.bin", "status": "queued", "message": "",
            "size": 100, "download_total": 100, "upload_total": 100,
        }
        task = await register_group_file_task(
            parent_id, item, username="alice", source_type="http_directory",
            destination_directory="/home", estimated_size=100,
            root=queue.TRANSFER_PATH / "grouped-sync" / "delta",
        )
        item.update(
            status="completed", message="Already uploaded; skipped",
            download_transfer=100, upload_transfer=100,
        )
        sync_group_file_task(item)
        self.assertEqual(task.status, FileTaskStatus.SKIPPED)
        self.assertEqual(parent.skipped_tasks, 1)
        self.assertEqual(parent.completed_tasks, 0)
        self.assertEqual(parent.progress_bytes, 100)

    async def test_grouped_progress_only_snapshots_skip_repeated_lifecycle_transitions(self):
        parent_id = "grouped-progress-only"
        parent = ensure_group_parent(
            parent_id, username="alice", source_type="torrent",
            name="Progress only", destination_directory="/home",
        )
        item = {
            "file_index": 3, "name": "progress.bin", "status": "downloading",
            "message": "Downloading selected file", "size": 100,
            "download_total": 100, "upload_total": 100,
            "download_transfer": 10, "upload_transfer": 0,
        }
        task = await register_group_file_task(
            parent_id, item, username="alice", source_type="torrent",
            destination_directory="/home", estimated_size=100,
            root=queue.TRANSFER_PATH / "grouped-sync" / "progress-only",
        )
        queue.upload_manager.transition_task(task.task_id, FileTaskStatus.ADMITTED)
        queue.upload_manager.transition_task(
            task.task_id, FileTaskStatus.DOWNLOADING, message="Downloading",
        )
        transitions = []
        original_transition = queue.upload_manager.transition_task

        def record_transition(*args, **kwargs):
            transitions.append((args, kwargs))
            return original_transition(*args, **kwargs)

        with patch.object(queue.upload_manager, "transition_task", side_effect=record_transition):
            for transferred in (10, 20, 20, 45, 45):
                item["download_transfer"] = transferred
                sync_group_file_task(item)

        self.assertEqual(transitions, [])
        self.assertEqual(task.status, FileTaskStatus.DOWNLOADING)
        self.assertEqual(task.progress_bytes, 45)
        self.assertEqual(task.progress_total, 100)
        self.assertEqual(parent.progress_bytes, 45)
        self.assertEqual(parent.progress_total, 100)
        self.assertEqual(parent._active_tasks, 1)

    async def test_grouped_terminal_transition_is_not_deferred_with_progress_reporting(self):
        parent_id = "grouped-structural-change"
        parent = ensure_group_parent(
            parent_id, username="alice", source_type="torrent",
            name="Structural", destination_directory="/home",
        )
        item = {
            "file_index": 4, "name": "complete.bin", "status": "downloading",
            "message": "Downloading", "size": 100,
            "download_total": 100, "upload_total": 100,
            "download_transfer": 100, "upload_transfer": 100,
        }
        task = await register_group_file_task(
            parent_id, item, username="alice", source_type="torrent",
            destination_directory="/home", estimated_size=100,
            root=queue.TRANSFER_PATH / "grouped-sync" / "structural",
        )
        queue.upload_manager.transition_task(task.task_id, FileTaskStatus.ADMITTED)
        queue.upload_manager.transition_task(task.task_id, FileTaskStatus.DOWNLOADING)
        with queue.upload_manager.batch_parent_refreshes():
            item.update(status="completed", message="Completed")
            sync_group_file_task(item, refresh_parent=False)
            # Structural counters change immediately; derived parent presentation
            # is finalized when the current batch is flushed.
            self.assertEqual(parent.completed_tasks, 1)
            self.assertEqual(parent._active_tasks, 0)
            self.assertEqual(task.status, FileTaskStatus.COMPLETED)
        self.assertEqual(parent.status, "completed")
        self.assertEqual(parent.progress_bytes, 100)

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



    async def test_three_torrent_files_are_admitted_concurrently_when_capacity_allows(self):
        self.disk = DiskUsage(200 * queue._GIB, 0, 200 * queue._GIB)
        parent_id = "torrent-three-active"
        ensure_group_parent(
            parent_id, username="alice", source_type="torrent",
            name="Three-file torrent", destination_directory="/home",
            metadata={"torrent_size": 1024 * queue._GIB},
        )
        release = asyncio.Event()
        entered: set[int] = set()

        async def hold(index: int, size: int):
            item = {"file_index": index, "name": f"file-{index}.bin", "status": "queued"}
            async with group_file_slot(
                parent_id, item, "alice", size * queue._GIB,
                source_type="torrent", destination_directory="/home",
                root=queue.TRANSFER_PATH / "torrent-three-active" / f"file-{index}",
                peak_staging_requirement=size * queue._GIB + 2 * 16 * queue._MIB,
            ):
                entered.add(index)
                await release.wait()

        workers = [
            asyncio.create_task(hold(0, 30)),
            asyncio.create_task(hold(1, 50)),
            asyncio.create_task(hold(2, 80)),
        ]
        try:
            for _ in range(100):
                if len(entered) == 3:
                    break
                await asyncio.sleep(.01)
            self.assertEqual(entered, {0, 1, 2})
            self.assertEqual(len(queue._active_leases), 3)
        finally:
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
            queue.upload_manager.transition_task(task.task_id, FileTaskStatus.ADMITTED)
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
        self.assertEqual(task.status, FileTaskStatus.WAITING_FOR_DISK_CAPACITY)
        self.assertIn(task.task_id, queue.upload_manager._task_tickets)
        async with queue.upload_manager.admit_file_task(task.task_id):
            queue.upload_manager.transition_task(task.task_id, FileTaskStatus.DOWNLOADING)
            queue.upload_manager.transition_task(task.task_id, FileTaskStatus.COMPLETED)

    async def test_direct_http_size_mismatch_requeues_same_task(self):
        task = await queue.upload_manager.register_file_task(
            task_id="http-retry", username="alice", source_type="http",
            original_filename="remote.bin", estimated_size=32 * queue._MIB,
        )
        with self.assertRaises(queue.ReservationSizeChanged):
            async with queue.upload_manager.admit_file_task(task.task_id):
                queue.upload_manager.transition_task(task.task_id, FileTaskStatus.DOWNLOADING)
                raise queue.ReservationSizeChanged(80 * queue._MIB, queue.disk_lease_budget())
        self.assertEqual(task.status, FileTaskStatus.WAITING_FOR_DISK_CAPACITY)
        self.assertNotIn(task.task_id, queue.upload_manager._task_tickets)
        await queue.upload_manager.retry_file_task(
            task.task_id, estimated_size=80 * queue._MIB,
            peak_staging_requirement=80 * queue._MIB,
        )
        self.assertIn(task.task_id, queue.upload_manager._task_tickets)
        async with queue.upload_manager.admit_file_task(task.task_id):
            queue.upload_manager.transition_task(task.task_id, FileTaskStatus.DOWNLOADING)
            queue.upload_manager.transition_task(task.task_id, FileTaskStatus.COMPLETED)
        self.assertEqual(task.status, FileTaskStatus.COMPLETED)
        self.assertNotIn(task.task_id, queue._active_leases)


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


    async def test_large_aggregate_and_simultaneous_torrents_use_individual_global_tasks(self):
        self.disk = DiskUsage(200 * queue._GIB, 0, 200 * queue._GIB)
        first_parent = queue.upload_manager.register_parent_job(
            "torrent-one", username="alice", source_type="torrent",
            name="Large aggregate torrent",
            metadata={"torrent_size": 1024 * queue._GIB},
        )
        second_parent = queue.upload_manager.register_parent_job(
            "torrent-two", username="bob", source_type="torrent",
            name="Second simultaneous torrent",
            metadata={"torrent_size": 600 * queue._GIB},
        )
        selected = []
        for index, size_gib in enumerate((30, 50, 80)):
            selected.append(await queue.upload_manager.register_file_task(
                task_id=f"torrent-one-file-{index}",
                parent_source_job_id=first_parent.job_id,
                username="alice", source_type="torrent",
                original_filename=f"file-{index}.bin",
                estimated_size=size_gib * queue._GIB,
                peak_staging_requirement=size_gib * queue._GIB + 32 * queue._MIB,
                root=queue.TRANSFER_PATH / "torrent-one" / f"file-{index}",
            ))
        selected.append(await queue.upload_manager.register_file_task(
            task_id="torrent-two-file-0",
            parent_source_job_id=second_parent.job_id,
            username="bob", source_type="torrent",
            original_filename="other-torrent.bin",
            estimated_size=20 * queue._GIB,
            peak_staging_requirement=20 * queue._GIB + 32 * queue._MIB,
            root=queue.TRANSFER_PATH / "torrent-two" / "file-0",
        ))

        with self.assertRaisesRegex(OSError, "larger than this server"):
            await queue.upload_manager.register_file_task(
                task_id="torrent-two-oversized",
                parent_source_job_id=second_parent.job_id,
                username="bob", source_type="torrent",
                original_filename="oversized.bin",
                estimated_size=300 * queue._GIB,
                peak_staging_requirement=300 * queue._GIB + 32 * queue._MIB,
                root=queue.TRANSFER_PATH / "torrent-two" / "oversized",
            )
        oversized = queue.upload_manager.get_file_task("torrent-two-oversized")
        self.assertEqual(oversized.status, FileTaskStatus.FAILED)
        self.assertEqual(first_parent.total_tasks, 3)
        self.assertEqual(second_parent.total_tasks, 2)
        self.assertFalse(queue.upload_manager.has_file_task_ticket(first_parent.job_id))
        self.assertFalse(queue.upload_manager.has_file_task_ticket(second_parent.job_id))

        release = asyncio.Event()
        entered = [asyncio.Event() for _ in selected]

        async def hold(task, signal):
            async with queue.upload_manager.admit_file_task(task.task_id):
                queue.upload_manager.transition_task(task.task_id, FileTaskStatus.DOWNLOADING)
                signal.set()
                await release.wait()
                if task.status not in queue.TERMINAL_TASK_STATUSES:
                    queue.upload_manager.transition_task(task.task_id, FileTaskStatus.COMPLETED)

        workers = [
            asyncio.create_task(hold(task, entered[index]))
            for index, task in enumerate(selected)
        ]
        try:
            await asyncio.wait_for(
                asyncio.gather(*(signal.wait() for signal in entered)),
                timeout=3,
            )
            snapshot = await queue.upload_manager.snapshot()
            self.assertEqual({item["task_id"] for item in snapshot["active_tasks"]},
                             {task.task_id for task in selected})
            self.assertEqual(len(queue._active_leases), 4)
            await queue.upload_manager.cancel_file_task(selected[0].task_id)
            self.assertEqual(selected[0].status, FileTaskStatus.CANCELLED)
            self.assertNotIn(selected[0].task_id, queue._active_leases)
        finally:
            release.set()
            await asyncio.gather(*workers, return_exceptions=True)

        self.assertEqual(len(queue._active_leases), 0)
        self.assertEqual(first_parent.completed_tasks, 2)
        self.assertEqual(first_parent.cancelled_tasks, 1)
        self.assertEqual(first_parent.status, "completed_with_skips")
        self.assertEqual(second_parent.completed_tasks, 1)
        self.assertEqual(second_parent.failed_tasks, 1)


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
        self.assertGreater(row["current_reserved_bytes"], 0)
        queue._cleanup_staging_root(root)
        await queue._release(queue._tickets[task_id])
        self.assertNotIn(task_id, queue._active_leases)

    async def test_growth_waits_for_capacity_and_resumes_after_release(self):
        self.disk = DiskUsage(queue._GIB, 0, queue._GIB)
        first = await self.register_task(
            "growth-owner", "alice", size=300 * queue._MIB,
        )
        second = await self.register_task(
            "capacity-holder", "bob", size=100 * queue._MIB,
        )
        entered_first = asyncio.Event()
        entered_second = asyncio.Event()
        release_second = asyncio.Event()
        growth_done = asyncio.Event()

        async def hold_first():
            async with queue.upload_manager.admit_file_task(first.task_id):
                entered_first.set()
                await queue.upload_manager.grow_reservation(500 * queue._MIB)
                growth_done.set()

        async def hold_second():
            async with queue.upload_manager.admit_file_task(second.task_id):
                entered_second.set()
                await release_second.wait()

        first_worker = asyncio.create_task(hold_first())
        second_worker = asyncio.create_task(hold_second())
        try:
            await asyncio.wait_for(
                asyncio.gather(entered_first.wait(), entered_second.wait()), timeout=2,
            )
            await asyncio.sleep(0.05)
            self.assertFalse(growth_done.is_set())
            release_second.set()
            await asyncio.wait_for(growth_done.wait(), timeout=3)
            self.assertEqual(queue._active_leases[first.task_id].budget, 500 * queue._MIB)
        finally:
            release_second.set()
            await asyncio.gather(first_worker, second_worker, return_exceptions=True)

    async def test_thousands_of_one_users_tasks_do_not_block_another_user(self):
        alice_tasks = []
        for index in range(1000):
            alice_tasks.append(await queue.upload_manager.register_file_task(
                task_id=f"alice-bulk-{index}", username="alice",
                source_type="http_directory", original_filename=f"{index}.bin",
                estimated_size=8 * queue._MIB,
            ))
        bob = await queue.upload_manager.register_file_task(
            task_id="bob-fairness", username="bob", source_type="browser",
            original_filename="bob.bin", estimated_size=8 * queue._MIB,
        )
        release = asyncio.Event()
        bob_entered = asyncio.Event()

        async def hold(task, signal=None):
            async with queue.upload_manager.admit_file_task(task.task_id):
                if signal is not None:
                    signal.set()
                await release.wait()

        alice_workers = [
            asyncio.create_task(hold(item))
            for item in alice_tasks[:queue.MAX_ACTIVE_PER_USER]
        ]
        bob_worker = asyncio.create_task(hold(bob, bob_entered))
        try:
            await asyncio.wait_for(bob_entered.wait(), timeout=3)
            alice_active = sum(
                lease.ticket_id.startswith("alice-bulk-")
                for lease in queue._active_leases.values()
            )
            # The fairness cap is not retroactive: Alice's already admitted
            # leases remain valid, while Bob must still receive a fitting lease.
            self.assertGreaterEqual(alice_active, queue.MAX_ACTIVE_PER_USER)
            self.assertIn(bob.task_id, queue._active_leases)
        finally:
            release.set()
            await asyncio.gather(*alice_workers, bob_worker, return_exceptions=True)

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
        self.assertEqual(task.status, FileTaskStatus.WAITING_FOR_DISK_CAPACITY)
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

    async def test_incremental_parent_aggregates_cover_progress_status_and_size_deltas(self):
        parent = queue.upload_manager.register_parent_job(
            "incremental-deltas-parent", username="alice", source_type="torrent",
        )
        children = []
        for index in range(4):
            children.append(await queue.upload_manager.register_file_task(
                task_id=f"delta-child-{index}", parent_source_job_id=parent.job_id,
                username="alice", source_type="torrent",
                original_filename=f"{index}.bin", estimated_size=100,
                defer_admission=True,
            ))
        self.assertEqual((parent.total_tasks, parent.progress_total), (4, 400))
        first = children[0]
        queue.upload_manager.update_task_progress(first.task_id, 25, 80)
        queue.upload_manager.update_task_progress(first.task_id, 40, 90)
        queue.upload_manager.transition_task(first.task_id, FileTaskStatus.ADMITTED)
        queue.upload_manager.transition_task(first.task_id, FileTaskStatus.DOWNLOADING)
        queue.upload_manager.transition_task(first.task_id, FileTaskStatus.COMPLETED)
        queue.upload_manager.transition_task(children[1].task_id, FileTaskStatus.ADMITTED)
        queue.upload_manager.transition_task(children[1].task_id, FileTaskStatus.FAILED)
        queue.upload_manager.transition_task(children[2].task_id, FileTaskStatus.CANCELLED)
        self.assertEqual(parent.completed_tasks, 1)
        self.assertEqual(parent.failed_tasks, 1)
        self.assertEqual(parent.cancelled_tasks, 1)
        self.assertEqual(parent.skipped_tasks, 0)
        self.assertEqual(parent.progress_bytes, 40)
        self.assertEqual(parent.progress_total, 390)
        self.assertEqual(parent.status, "waiting")
        queue.upload_manager.update_task_progress(first.task_id, 50, 100)
        self.assertEqual(parent.progress_bytes, 50)
        self.assertEqual(parent.progress_total, 400)

    async def test_incremental_parent_retry_removes_old_contributions_and_restores_waiting(self):
        parent = queue.upload_manager.register_parent_job(
            "incremental-retry-parent", username="alice",
        )
        task = await queue.upload_manager.register_file_task(
            task_id="incremental-retry-child", parent_source_job_id=parent.job_id,
            username="alice", source_type="http", original_filename="retry.bin",
            estimated_size=100, defer_admission=True,
        )
        queue.upload_manager.transition_task(task.task_id, FileTaskStatus.FAILED)
        self.assertEqual((parent.failed_tasks, parent.status), (1, "failed"))
        await queue.upload_manager.retry_file_task(task.task_id, estimated_size=160)
        self.assertEqual(parent.failed_tasks, 0)
        self.assertEqual(parent.total_tasks, 1)
        self.assertEqual(parent.progress_bytes, 0)
        self.assertEqual(parent.progress_total, 160)
        self.assertEqual(parent.status, "waiting")

    async def test_incremental_parent_batch_uses_zero_child_inspections(self):
        parent = queue.upload_manager.register_parent_job(
            "incremental-batch-parent", username="alice",
        )
        tasks = []
        for index in range(25):
            tasks.append(await queue.upload_manager.register_file_task(
                task_id=f"incremental-batch-{index}",
                parent_source_job_id=parent.job_id, username="alice",
                source_type="torrent", original_filename=f"{index}.bin",
                estimated_size=100, defer_admission=True,
            ))
        probe = queue.upload_manager.enable_parent_refresh_probe()
        try:
            with queue.upload_manager.batch_parent_refreshes():
                for index, task in enumerate(tasks):
                    queue.upload_manager.update_task_progress(
                        task.task_id, index + 1, 100, refresh_parent=False,
                    )
            result = queue.upload_manager.disable_parent_refresh_probe()
        finally:
            queue.upload_manager._parent_refresh_probe = None
        self.assertEqual(result["refreshes"], 1)
        self.assertEqual(result["child_inspections"], 0)
        self.assertEqual(parent.progress_bytes, sum(range(1, 26)))
        self.assertEqual(parent.progress_total, 2500)

    def test_parent_internal_counters_are_not_serialized(self):
        from core.ingestion.task_models import ParentSourceJob
        parent = ParentSourceJob("internal-counters")
        parent._child_count = 3
        parent._active_tasks = 1
        parent._pending_tasks = 2
        payload = parent.to_dict()
        self.assertNotIn("_child_count", payload)
        self.assertNotIn("_active_tasks", payload)
        self.assertNotIn("_pending_tasks", payload)

    async def test_parent_refresh_batch_updates_children_and_refreshes_once(self):
        parent = queue.upload_manager.register_parent_job(
            "parent-refresh-batch", username="alice", source_type="torrent",
        )
        for index in range(20):
            await queue.upload_manager.register_file_task(
                task_id=f"batch-child-{index}", parent_source_job_id=parent.job_id,
                username="alice", source_type="torrent",
                original_filename=f"child-{index}.bin", estimated_size=100,
                defer_admission=True,
            )
        probe = queue.upload_manager.enable_parent_refresh_probe()
        try:
            with queue.upload_manager.batch_parent_refreshes():
                for index in range(20):
                    queue.upload_manager.update_task_progress(
                        f"batch-child-{index}", index + 1, 100,
                        refresh_parent=False,
                    )
                with queue.upload_manager.batch_parent_refreshes():
                    queue.upload_manager.update_task_progress(
                        "batch-child-0", 50, 100, refresh_parent=False,
                    )
                self.assertEqual(parent.progress_bytes, 259)
                self.assertEqual(queue.upload_manager.flush_parent_refresh_batch(), 1)
                self.assertEqual(parent.progress_bytes, 50 + sum(range(2, 21)))
                queue.upload_manager.update_task_progress(
                    "batch-child-1", 60, 100, refresh_parent=False,
                )
                self.assertEqual(queue.upload_manager.flush_parent_refresh_batch(), 1)
            result = queue.upload_manager.disable_parent_refresh_probe()
        finally:
            queue.upload_manager._parent_refresh_probe = None

        self.assertEqual(result["progress_updates"], 22)
        self.assertEqual(result["refreshes"], 2)
        self.assertEqual(result["child_inspections"], 0)
        self.assertEqual(parent.progress_bytes, 50 + 60 + sum(range(3, 21)))
        self.assertEqual(parent.progress_total, 20 * 100)

    async def test_parent_refresh_batch_only_refreshes_affected_parents(self):
        first = queue.upload_manager.register_parent_job(
            "parent-refresh-first", username="alice",
        )
        second = queue.upload_manager.register_parent_job(
            "parent-refresh-second", username="alice",
        )
        for parent, task_id in ((first, "refresh-first-child"), (second, "refresh-second-child")):
            await queue.upload_manager.register_file_task(
                task_id=task_id, parent_source_job_id=parent.job_id,
                username="alice", source_type="torrent",
                original_filename=f"{task_id}.bin", estimated_size=100,
                defer_admission=True,
            )
        probe = queue.upload_manager.enable_parent_refresh_probe()
        try:
            with queue.upload_manager.batch_parent_refreshes():
                queue.upload_manager.update_task_progress(
                    "refresh-first-child", 25, 100, refresh_parent=False,
                )
                queue.upload_manager.update_task_progress(
                    "refresh-second-child", 50, 100, refresh_parent=False,
                )
            result = queue.upload_manager.disable_parent_refresh_probe()
        finally:
            queue.upload_manager._parent_refresh_probe = None
        self.assertEqual(result["refreshes"], 2)
        self.assertEqual(result["child_inspections"], 0)
        self.assertEqual(first.progress_bytes, 25)
        self.assertEqual(second.progress_bytes, 50)

    async def test_deferred_parent_refresh_requires_active_batch(self):
        parent = queue.upload_manager.register_parent_job(
            "parent-refresh-no-batch", username="alice",
        )
        task = await queue.upload_manager.register_file_task(
            task_id="refresh-no-batch-child", parent_source_job_id=parent.job_id,
            username="alice", source_type="torrent",
            original_filename="no-batch.bin", estimated_size=100,
            defer_admission=True,
        )
        with self.assertRaisesRegex(RuntimeError, "requires an active batch"):
            queue.upload_manager.update_task_progress(
                task.task_id, 25, 100, refresh_parent=False,
            )
        self.assertEqual(task.progress_bytes, 0)
        self.assertEqual(parent.progress_bytes, 0)

    async def test_parent_refresh_batch_flushes_after_exception(self):
        parent = queue.upload_manager.register_parent_job(
            "parent-refresh-exception", username="alice",
        )
        task = await queue.upload_manager.register_file_task(
            task_id="refresh-exception-child", parent_source_job_id=parent.job_id,
            username="alice", source_type="torrent",
            original_filename="exception.bin", estimated_size=100,
            defer_admission=True,
        )
        probe = queue.upload_manager.enable_parent_refresh_probe()
        try:
            with self.assertRaisesRegex(RuntimeError, "batch aborted"):
                with queue.upload_manager.batch_parent_refreshes():
                    queue.upload_manager.update_task_progress(
                        task.task_id, 75, 100, refresh_parent=False,
                    )
                    raise RuntimeError("batch aborted")
            result = queue.upload_manager.disable_parent_refresh_probe()
        finally:
            queue.upload_manager._parent_refresh_probe = None
        self.assertEqual(result["refreshes"], 1)
        self.assertEqual(parent.progress_bytes, 75)
        self.assertEqual(parent.progress_percent, 75.0)

    async def test_parent_refresh_baseline_counts_one_full_scan_per_progress_update(self):
        parent = queue.upload_manager.register_parent_job(
            "parent-refresh-baseline", username="alice", source_type="http_directory",
        )
        for index in range(12):
            await queue.upload_manager.register_file_task(
                task_id=f"baseline-child-{index}",
                parent_source_job_id=parent.job_id,
                username="alice", source_type="http",
                original_filename=f"child-{index}.bin",
                estimated_size=100,
            )

        probe = queue.upload_manager.enable_parent_refresh_probe()
        try:
            for index in range(12):
                queue.upload_manager.update_task_progress(
                    f"baseline-child-{index}", index + 1, 100,
                )
            result = queue.upload_manager.disable_parent_refresh_probe()
        finally:
            queue.upload_manager._parent_refresh_probe = None

        # Incremental parent deltas do not scan child IDs on progress updates.
        self.assertEqual(result["progress_updates"], 12)
        self.assertEqual(result["refreshes"], 0)
        self.assertEqual(result["child_inspections"], 0)
        self.assertEqual(result["existing_children"], 0)
        self.assertEqual(parent.progress_bytes, sum(range(1, 13)))
        self.assertEqual(parent.progress_total, 12 * 100)

    async def test_parent_refresh_baseline_records_transition_and_registration_scans(self):
        parent = queue.upload_manager.register_parent_job(
            "parent-refresh-transition-baseline", username="alice",
            source_type="http_directory",
        )
        probe = queue.upload_manager.enable_parent_refresh_probe()
        try:
            task = await queue.upload_manager.register_file_task(
                task_id="transition-baseline-child",
                parent_source_job_id=parent.job_id,
                username="alice", source_type="http",
                original_filename="child.bin", estimated_size=100,
            )
            queue.upload_manager.transition_task(
                task.task_id, FileTaskStatus.ADMITTED,
            )
            queue.upload_manager.transition_task(task.task_id, FileTaskStatus.DOWNLOADING)
            queue.upload_manager.transition_task(task.task_id, FileTaskStatus.COMPLETED)
            result = queue.upload_manager.disable_parent_refresh_probe()
        finally:
            queue.upload_manager._parent_refresh_probe = None

        self.assertEqual(result["refreshes"], 1)
        self.assertEqual(result["child_inspections"], 0)
        self.assertEqual(parent.total_tasks, 1)
        self.assertEqual(parent.completed_tasks, 1)
        self.assertEqual(parent.status, "completed")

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


    async def test_guarded_writer_waits_for_incremental_capacity_before_writing(self):
        self.disk = DiskUsage(queue._GIB, 0, queue._GIB)
        root = queue.TRANSFER_PATH / "guarded-growth" / "test-guarded-growth"
        first = await queue.upload_manager.register_file_task(
            task_id="test-guarded-growth", username="alice", source_type="test",
            original_filename="guarded-growth", estimated_size=0,
            peak_staging_requirement=0, root=root,
        )
        second = await self.register_task(
            "growth-capacity-holder", "bob", size=480 * queue._MIB,
        )
        second_entered = asyncio.Event()
        release_second = asyncio.Event()

        async def hold_capacity():
            async with queue.upload_manager.admit_file_task(second.task_id):
                second_entered.set()
                await release_second.wait()

        second_worker = asyncio.create_task(hold_capacity())
        output_path = root / "payload.bin"
        writer_started = threading.Event()

        def write_payload():
            root.mkdir(parents=True, exist_ok=True)
            with output_path.open("wb", buffering=0) as output:
                writer_started.set()
                queue.guarded_write(output, b"x" * (20 * queue._MIB))

        try:
            await asyncio.wait_for(second_entered.wait(), timeout=2)
            async with queue.upload_manager.admit_file_task(first.task_id):
                writer = asyncio.create_task(queue.run_staging_thread(write_payload))
                self.assertTrue(await asyncio.to_thread(writer_started.wait, 2))
                await asyncio.sleep(0.05)
                self.assertFalse(writer.done())
                self.assertEqual(output_path.stat().st_size, 0)
                release_second.set()
                await asyncio.wait_for(writer, timeout=3)
                self.assertEqual(output_path.stat().st_size, 20 * queue._MIB)
                self.assertGreaterEqual(queue.upload_manager.current_reservation(), 20 * queue._MIB)
        finally:
            release_second.set()
            await asyncio.gather(second_worker, return_exceptions=True)

    async def test_file_task_slot_registers_completes_and_cleans_up(self):
        async with queue.upload_manager.file_task_slot(
            label="managed.bin", username="alice", size=32 * queue._MIB,
            source_type="test",
        ) as task:
            self.assertIsNotNone(task)
            queue.upload_manager.transition_task(task.task_id, FileTaskStatus.DOWNLOADING)
            task_id = task.task_id
            self.assertEqual(queue.upload_manager.held_file_task_id(), task_id)
            self.assertGreaterEqual(queue.upload_manager.current_reservation(), 32 * queue._MIB)
        self.assertEqual(task.status, FileTaskStatus.COMPLETED)
        self.assertIsNone(queue.upload_manager.held_file_task_id())
        self.assertNotIn(task_id, queue.upload_manager._task_tickets)
        self.assertNotIn(task_id, queue._active_leases)

    async def test_nested_file_task_slot_inherits_one_manager_lease(self):
        async with queue.upload_manager.file_task_slot(
            label="outer.bin", username="alice", size=32 * queue._MIB,
            source_type="test",
        ) as outer:
            async with queue.upload_manager.file_task_slot(
                label="nested.bin", username="alice", size=16 * queue._MIB,
                source_type="test",
            ) as nested:
                self.assertIs(nested, outer)
                self.assertEqual(queue.upload_manager.held_file_task_id(), outer.task_id)
            self.assertEqual(len(queue.upload_manager._file_tasks), 1)
        self.assertEqual(outer.status, FileTaskStatus.COMPLETED)

    async def test_cancel_current_file_task_updates_manager_state(self):
        async with queue.upload_manager.file_task_slot(
            label="cancel-current.bin", username="alice", size=32 * queue._MIB,
            source_type="test",
        ) as task:
            await queue.upload_manager.cancel_current_file_task(message="Test cancellation")
            self.assertEqual(task.status, FileTaskStatus.CANCELLED)
        self.assertNotIn(task.task_id, queue.upload_manager._task_tickets)
        self.assertNotIn(task.task_id, queue._active_leases)

    async def test_guarded_unknown_tasks_use_small_growth_seeds_and_share_capacity(self):
        self.disk = DiskUsage(2 * queue._GIB, 0, 2 * queue._GIB)
        tasks = []
        for task_id in ("unknown-a", "unknown-b"):
            tasks.append(await queue.upload_manager.register_file_task(
                task_id=task_id, username="alice", source_type="http",
                original_filename=f"{task_id}.bin", estimated_size=None,
                peak_staging_requirement=None, shared_unknown=True,
            ))
        known = await queue.upload_manager.register_file_task(
            task_id="known-alongside-unknown", username="bob", source_type="browser",
            original_filename="known.bin", estimated_size=100 * queue._MIB,
        )
        tasks.append(known)
        entered = [asyncio.Event() for _ in tasks]
        release = asyncio.Event()

        async def hold(task, signal):
            async with queue.upload_manager.admit_file_task(task.task_id):
                signal.set()
                await release.wait()

        workers = [
            asyncio.create_task(hold(task, signal))
            for task, signal in zip(tasks, entered)
        ]
        try:
            await asyncio.wait_for(
                asyncio.gather(*(signal.wait() for signal in entered)), timeout=3,
            )
            self.assertEqual(len(queue._active_leases), 3)
            self.assertEqual(
                queue._active_leases["unknown-a"].budget,
                queue.UNKNOWN_INITIAL_RESERVATION,
            )
            self.assertEqual(
                queue._active_leases["unknown-b"].budget,
                queue.UNKNOWN_INITIAL_RESERVATION,
            )
            self.assertEqual(
                queue._active_leases["known-alongside-unknown"].budget,
                queue.reservation_bytes(100 * queue._MIB),
            )
        finally:
            release.set()
            await asyncio.gather(*workers, return_exceptions=True)
if __name__ == "__main__":
    unittest.main()
