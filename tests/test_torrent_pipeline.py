"""Deterministic integration simulations for the complete torrent transfer pipeline.

The tests use local fake native handles and the real shared FairUploadScheduler.
No public torrent peers, trackers, Discord endpoints, or real disk writes are used.
"""
from __future__ import annotations

import asyncio
import math
import unittest

from core.ingestion.queue import reservation_bytes, choose_fitting
from core.torrent.performance import enable_torrent_alert_categories
from core.torrent.pieces import (
    ProgressiveTorrentUploader,
    TorrentPieceLayout,
    torrent_peak_staging_requirement,
)
from core.transfers.upload_scheduler import FairUploadScheduler



class _AlertCategoriesLegacy:
    storage_notification = 1
    error_notification = 2
    status_notification = 4


class _AlertCategoriesModern:
    storage = 8
    error = 16
    status = 32


class _FakeAlert:
    def __init__(self, categories):
        self.category_t = categories


class _AlertMaskSession:
    def __init__(self):
        self.settings = {"alert_mask": 0}

    def get_settings(self):
        return dict(self.settings)

    def apply_settings(self, changes):
        self.settings.update(changes)


class TorrentAlertCategoryCompatibilityTests(unittest.TestCase):
    def test_enables_legacy_python_libtorrent_category_names(self):
        session = _AlertMaskSession()
        engine = type("Engine", (), {"alert": _FakeAlert(_AlertCategoriesLegacy)})()
        enabled = enable_torrent_alert_categories(session, engine)
        self.assertIn("storage_notification", enabled)
        self.assertEqual(session.settings["alert_mask"], 7)

    def test_enables_modern_cpp_category_names(self):
        session = _AlertMaskSession()
        engine = type("Engine", (), {"alert": _FakeAlert(_AlertCategoriesModern)})()
        enabled = enable_torrent_alert_categories(session, engine)
        self.assertIn("storage", enabled)
        self.assertEqual(session.settings["alert_mask"], 56)

    def test_fails_fast_when_storage_alert_category_is_missing(self):
        session = _AlertMaskSession()
        categories = type("Categories", (), {"error": 1, "status": 2})()
        engine = type("Engine", (), {"alert": _FakeAlert(categories)})()
        with self.assertRaisesRegex(RuntimeError, "no storage alert category"):
            enable_torrent_alert_categories(session, engine)

    def test_session_factory_enables_storage_alerts_before_handle_creation(self):
        from core.torrent.performance import create_torrent_session

        class FakeEngine:
            alert = _FakeAlert(_AlertCategoriesLegacy)

            def __init__(self):
                self.created = _AlertMaskSession()

            def session(self, settings):
                self.created.apply_settings(settings)
                return self.created

        engine = FakeEngine()
        session = create_torrent_session(engine, profile="parallel_file")
        mask = session.get_settings()["alert_mask"]
        self.assertEqual(mask & 1, 1)
        self.assertEqual(mask & 2, 2)
        self.assertEqual(mask & 4, 4)


class read_piece_alert:
    def __init__(self, piece, data):
        self.piece = piece
        self.buffer = data
        self.size = len(data)
        self.error = None


class cache_flushed_alert:
    pass


class _Session:
    def __init__(self):
        self.alerts = []

    def pop_alerts(self):
        alerts, self.alerts = self.alerts, []
        return alerts


class _Handle:
    def __init__(self, session, torrent_bytes, piece_length):
        self.session = session
        self.torrent_bytes = torrent_bytes
        self.piece_length = piece_length
        self.ready = set()
        self.reads = []
        self.priorities = [0] * math.ceil(len(torrent_bytes) / piece_length)

    def prioritize_pieces(self, priorities):
        if len(priorities) != len(self.priorities):
            raise ValueError("incorrect piece priority count")
        self.priorities = list(map(int, priorities))

    def have_piece(self, piece):
        return piece in self.ready

    def flush_cache(self):
        self.session.alerts.append(cache_flushed_alert())

    def read_piece(self, piece):
        if piece not in self.ready:
            raise AssertionError(f"read of unverified piece {piece}")
        self.reads.append(piece)
        start = piece * self.piece_length
        payload = self.torrent_bytes[start:start + self.piece_length]
        self.session.alerts.append(read_piece_alert(piece, payload))


class _SharedStorage:
    NAME = "simulated-discord"

    def __init__(self, *, delay=0.0, fail_once=(), fail_permanent=(), block=False):
        self.scheduler = FairUploadScheduler(limit=48)
        self.delay = delay
        self.fail_once = set(fail_once);
        self.fail_permanent = set(fail_permanent)
        self.block = block
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        if not block:
            self.release.set()
        self.active_uploads = 0
        self.peak_uploads = 0
        self.peak_scheduler_slots = 0
        self.attempts = {}

    async def upload_part(self, payload_factory, filename, progress, *, producer=None):
        part_number = int(filename.rsplit(".part", 1)[1])
        key = (filename.rsplit(".part", 1)[0], part_number)

        async def load():
            self.peak_scheduler_slots = max(
                self.peak_scheduler_slots, self.scheduler.active_count,
            )
            return await payload_factory()

        async def send(payload):
            self.active_uploads += 1
            self.peak_uploads = max(self.peak_uploads, self.active_uploads)
            self.started.set()
            try:
                await asyncio.sleep(self.delay)
                await self.release.wait()
                if key in self.fail_permanent:
                    raise RuntimeError('injected permanent per-file upload failure')
                attempt = self.attempts.get(key, 0) + 1
                self.attempts[key] = attempt
                if key in self.fail_once and attempt == 1:
                    raise OSError("injected transient CDN failure")
                return f"channel/{key[0]}/{part_number}"
            finally:
                self.active_uploads -= 1

        return await self.scheduler.submit(producer, load, send)


class _SimulatedDiskBudget:
    """Reservation ledger that only returns capacity after physical cleanup."""

    def __init__(self, capacity):
        self.capacity = int(capacity)
        self.reservations = {}
        self.actual = {}

    @property
    def reserved(self):
        return sum(self.reservations.values())

    @property
    def used(self):
        return sum(self.actual.values())

    def admit(self, task_id, peak):
        cost = reservation_bytes(peak)
        if cost > self.capacity - self.reserved:
            return False
        self.reservations[task_id] = cost
        self.actual[task_id] = 0
        return True

    def write(self, task_id, amount):
        self.actual[task_id] += int(amount)
        if self.actual[task_id] > self.reservations[task_id]:
            raise AssertionError("task exceeded its admitted peak reservation")
        if self.used > self.capacity:
            raise AssertionError("simulated staging usage exceeded the disk budget")

    def release(self, task_id, *, native_detached, uploads_drained, root_removed):
        if not (native_detached and uploads_drained and root_removed):
            raise RuntimeError("reservation cannot be released before native, upload, and cleanup drain")
        self.actual.pop(task_id)
        self.reservations.pop(task_id)


async def _run_file(
    storage,
    *,
    name,
    size,
    piece_length,
    chunk_size,
    file_offset=0,
    download_batch=64,
    download_delay=0.0,
):
    prefix = bytes((index % 251 for index in range(file_offset)))
    payload = bytes((index % 239 for index in range(size)))
    suffix = b"Z" * (piece_length * 2)
    torrent_bytes = prefix + payload + suffix
    session = _Session()
    handle = _Handle(session, torrent_bytes, piece_length)
    layout = TorrentPieceLayout(file_offset, size, piece_length, chunk_size)
    progress = object()
    producer = object()
    state = {"downloaded": 0, "upload_started_early": False}

    uploader = ProgressiveTorrentUploader(
        handle=handle,
        session=session,
        layout=layout,
        storage=storage,
        filename=name,
        progress=progress,
        producer=producer,
        retry_delay=0.001,
    )
    file_start = file_offset
    file_end = file_offset + size

    def downloaded_file_bytes():
        total = 0
        for piece in handle.ready:
            start = piece * piece_length
            end = start + piece_length
            total += max(0, min(file_end, end) - max(file_start, start))
        return min(size, total)

    try:
        iterations = 0
        while not uploader.complete:
            iterations += 1
            if iterations > 20000:
                raise TimeoutError(f"simulated torrent worker stalled: {name}")
            # Simulate libtorrent's freedom to select any piece in the
            # admitted file, including a piece at either end of the file.
            missing = [
                piece for piece in layout.file_pieces
                if piece not in handle.ready
            ]
            if missing:
                piece = missing[-1] if iterations % 2 else missing[0]
                handle.ready.add(piece)
            await uploader.submit_ready_parts()
            await uploader.collect_completed()

            downloaded = downloaded_file_bytes()
            state["downloaded"] = downloaded
            if uploader.submitted and not layout.all_pieces_ready(handle):
                state["upload_started_early"] = True
            if download_delay:
                await asyncio.sleep(download_delay)
            else:
                await asyncio.sleep(0)

        references = uploader.ordered_references()
        return {
            "name": name,
            "size": size,
            "references": references,
            "uploaded": uploader.uploaded_bytes,
            "downloaded": state["downloaded"],
            "upload_started_early": state["upload_started_early"],
            "piece_length": piece_length,
        }
    finally:
        await uploader.close()


class TorrentPipelineIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_parent_refresh_batch_is_shared_by_concurrent_torrent_workers(self):
        from core.ingestion.queue import UploadManager

        manager = UploadManager()
        parent = manager.register_parent_job("torrent-shared-batch", username="alice")
        tasks = []
        for index in range(5):
            tasks.append(await manager.register_file_task(
                task_id=f"torrent-shared-{index}",
                parent_source_job_id=parent.job_id, username="alice",
                source_type="torrent", original_filename=f"{index}.bin",
                estimated_size=100, defer_admission=True,
            ))
        probe = manager.enable_parent_refresh_probe()

        async def update_child(task, amount):
            manager.update_task_progress(
                task.task_id, amount, 100, refresh_parent=False,
            )
            await asyncio.sleep(0)

        with manager.batch_parent_refreshes():
            workers = [
                asyncio.create_task(update_child(task, (index + 1) * 10))
                for index, task in enumerate(tasks)
            ]
            await asyncio.gather(*workers)
            self.assertEqual(parent.progress_bytes, 150)
            self.assertEqual(manager.flush_parent_refresh_batch(), 1)
            self.assertEqual(parent.progress_bytes, 150)
        result = manager.disable_parent_refresh_probe()
        self.assertEqual(result["refreshes"], 1)
        self.assertEqual(result["child_inspections"], 0)

    async def test_parent_refresh_batch_deduplicates_torrent_style_sibling_updates(self):
        from core.ingestion.queue import UploadManager

        manager = UploadManager()
        parent = manager.register_parent_job("torrent-batch", username="alice")
        tasks = []
        for index in range(5):
            tasks.append(await manager.register_file_task(
                task_id=f"torrent-batch-{index}",
                parent_source_job_id=parent.job_id, username="alice",
                source_type="torrent", original_filename=f"{index}.bin",
                estimated_size=100, defer_admission=True,
            ))
        with manager.batch_parent_refreshes():
            for index, task in enumerate(tasks):
                manager.update_task_progress(
                    task.task_id, (index + 1) * 10, 100,
                    refresh_parent=False,
                )
            with manager.batch_parent_refreshes():
                manager.update_task_progress(
                    tasks[0].task_id, 90, 100, refresh_parent=False,
                )
        self.assertEqual(parent.progress_bytes, 90 + 20 + 30 + 40 + 50)
        self.assertEqual(parent.progress_total, 500)

    async def test_group_sync_skips_repeated_rows_but_accepts_revised_progress(self):
        from core.ingestion.queue import UploadManager
        from core.ingestion.task_models import FileTaskStatus
        import core.ingestion.groups as groups

        manager = UploadManager()
        original_manager = groups.upload_manager
        groups.upload_manager = manager
        try:
            parent = manager.register_parent_job("torrent-dirty-signature", username="alice")
            item = {
                "file_index": 0, "name": "parts.bin", "status": "downloading",
                "message": "Downloading", "size": 100,
                "download_total": 100, "upload_total": 100,
                "download_transfer": 15, "upload_transfer": 0,
            }
            task = await manager.register_file_task(
                task_id="torrent-signature-child", parent_source_job_id=parent.job_id,
                username="alice", source_type="torrent", original_filename="parts.bin",
                estimated_size=100, defer_admission=True,
            )
            item["_task_id"] = task.task_id
            manager.transition_task(task.task_id, FileTaskStatus.ADMITTED)
            manager.transition_task(task.task_id, FileTaskStatus.DOWNLOADING)
            from unittest.mock import patch
            with patch.object(manager, "update_task_progress", wraps=manager.update_task_progress) as update:
                self.assertTrue(groups.sync_group_file_task(item))
                self.assertFalse(groups.sync_group_file_task(item))
                self.assertEqual(update.call_count, 1)
                item["download_transfer"] = 70
                self.assertTrue(groups.sync_group_file_task(item))
                self.assertEqual(task.progress_bytes, 70)
                self.assertFalse(groups.sync_group_file_task(item))
                item["download_transfer"] = 30
                self.assertTrue(groups.sync_group_file_task(item))
                self.assertEqual(task.progress_bytes, 30)
                self.assertEqual(parent.progress_bytes, 30)
        finally:
            groups.upload_manager = original_manager

    async def test_torrent_batch_sync_skips_unchanged_children(self):
        from core.ingestion.queue import UploadManager
        from core.ingestion.task_models import FileTaskStatus
        import core.ingestion.groups as groups

        manager = UploadManager()
        original_manager = groups.upload_manager
        groups.upload_manager = manager
        try:
            parent = manager.register_parent_job("torrent-batched-signatures", username="alice")
            items = []
            for index in range(10):
                item = {
                    "file_index": index, "name": f"{index}.bin",
                    "status": "downloading", "message": "Downloading",
                    "size": 100, "download_total": 100, "upload_total": 100,
                    "download_transfer": 0, "upload_transfer": 0,
                }
                task = await manager.register_file_task(
                    task_id=f"torrent-batched-child-{index}",
                    parent_source_job_id=parent.job_id, username="alice",
                    source_type="torrent", original_filename=item["name"],
                    estimated_size=100, defer_admission=True,
                )
                item["_task_id"] = task.task_id
                manager.transition_task(task.task_id, FileTaskStatus.ADMITTED)
                manager.transition_task(task.task_id, FileTaskStatus.DOWNLOADING)
                items.append(item)

            with manager.batch_parent_refreshes():
                for item in items:
                    self.assertTrue(groups.sync_group_file_task(item, refresh_parent=False))
                changed = items[4]
                changed["download_transfer"] = 50
                self.assertTrue(groups.sync_group_file_task(changed, refresh_parent=False))
                self.assertFalse(groups.sync_group_file_task(changed, refresh_parent=False))
            self.assertEqual(parent.progress_bytes, 50)
            self.assertEqual(parent.progress_total, 1000)
        finally:
            groups.upload_manager = original_manager

    async def test_group_sync_reconciles_external_retry_and_force_resync(self):
        from core.ingestion.queue import UploadManager
        from core.ingestion.task_models import FileTaskStatus
        import core.ingestion.groups as groups

        manager = UploadManager()
        original_manager = groups.upload_manager
        groups.upload_manager = manager
        try:
            parent = manager.register_parent_job("torrent-retry-signature", username="alice")
            item = {
                "file_index": 0, "name": "retry.bin", "status": "downloading",
                "message": "Downloading", "size": 100,
                "download_total": 100, "upload_total": 100,
                "download_transfer": 80, "upload_transfer": 0,
            }
            task = await manager.register_file_task(
                task_id="torrent-retry-signature-child",
                parent_source_job_id=parent.job_id, username="alice",
                source_type="torrent", original_filename="retry.bin",
                estimated_size=100, defer_admission=True,
            )
            item["_task_id"] = task.task_id
            manager.transition_task(task.task_id, FileTaskStatus.ADMITTED)
            manager.transition_task(task.task_id, FileTaskStatus.DOWNLOADING)
            groups.sync_group_file_task(item)
            # Simulate manager-owned retry/reset while the source's mutable row
            # still contains its previous projection signature.
            manager.transition_task(task.task_id, FileTaskStatus.COMPLETED)
            self.assertTrue(groups.sync_group_file_task(item))
            self.assertEqual(task.status, FileTaskStatus.COMPLETED)
            task.status = FileTaskStatus.DOWNLOADING
            # The row signature still matches, so the fast path skips this
            # unchanged projection. A forced refresh bypasses that shortcut.
            self.assertFalse(groups.sync_group_file_task(item))
            forced = groups.sync_group_file_task(item, force=True)
            self.assertTrue(forced)
        finally:
            groups.upload_manager = original_manager

    async def test_parent_reporting_refresh_does_not_sync_children(self):
        """Parent reporting remains separate from canonical worker synchronization."""
        import core.ingestion.groups as groups

        self.assertTrue(callable(groups.sync_group_file_task))
        source = __import__("pathlib").Path("core/torrent/tasks.py").read_text(encoding="utf-8")
        refresh_block = source.split("    async def wait_alert", 1)[0]
        refresh_start = refresh_block.index("    def refresh(stage: str | None = None) -> None:")
        refresh_function = refresh_block[refresh_start:]
        self.assertNotIn("sync_group_file_task", refresh_function)

    async def test_worker_syncs_cover_progress_ack_and_terminal_paths(self):
        """Worker lifecycle and acknowledgement boundaries retain child synchronization."""
        source = __import__("pathlib").Path("core/torrent/tasks.py").read_text(encoding="utf-8")
        self.assertIn("sync_group_file_task(item)", source)
        self.assertIn("def acknowledge_upload(uploaded_bytes: int)", source)
        self.assertIn('status="completed"', source)
        self.assertIn('item.update(status="cancelled", message="Cancelled")', source)
        self.assertIn('status="error"', source)

    async def test_mixed_files_progressively_download_and_upload_with_different_layouts(self):
        storage = _SharedStorage(delay=0.002, fail_once={("slow.bin", 1)})
        specs = [
            dict(name="fast.bin", size=121, piece_length=8, chunk_size=10,
                 file_offset=3, download_batch=64),
            dict(name="slow.bin", size=67, piece_length=6, chunk_size=7,
                 file_offset=5, download_batch=1, download_delay=0.001),
            dict(name="wide-pieces.bin", size=153, piece_length=16, chunk_size=19,
                 file_offset=0, download_batch=2, download_delay=0.0005),
        ]
        results = await asyncio.gather(*(
            _run_file(storage, **spec) for spec in specs
        ))
        self.assertEqual({item["name"] for item in results}, {spec["name"] for spec in specs})
        for result in results:
            self.assertEqual(result["uploaded"], result["size"])
            self.assertEqual(len(result["references"]), math.ceil(
                result["size"] / next(spec["chunk_size"] for spec in specs if spec["name"] == result["name"])
            ))
        self.assertTrue(any(result["upload_started_early"] for result in results))
        self.assertEqual(storage.attempts[("slow.bin", 1)], 2)
        self.assertLessEqual(storage.peak_scheduler_slots, 48)
        self.assertLessEqual(storage.peak_uploads, 48)

    async def test_all_file_pieces_download_before_slow_upload_acknowledgements(self):
        storage = _SharedStorage(block=True)
        task = asyncio.create_task(_run_file(
            storage, name="all-pieces.bin", size=4096,
            piece_length=32, chunk_size=64, download_batch=10000,
        ))
        await asyncio.wait_for(storage.started.wait(), 2)
        await asyncio.sleep(0.05)
        self.assertFalse(task.done())
        storage.release.set()
        result = await asyncio.wait_for(task, 3)
        self.assertEqual(result["downloaded"], result["size"])
        self.assertEqual(result["uploaded"], result["size"])

    async def test_slow_download_keeps_uploading_each_ready_part_without_waiting_for_eof(self):
        storage = _SharedStorage(delay=0.0)
        result = await _run_file(
            storage, name="slow-source.bin", size=257,
            piece_length=16, chunk_size=32, download_batch=1,
            download_delay=0.001,
        )
        self.assertEqual(result["uploaded"], 257)
        self.assertTrue(result["upload_started_early"])

    async def test_shared_scheduler_never_exceeds_48_slots_across_many_files(self):
        storage = _SharedStorage(delay=0.01)
        specs = [
            dict(
                name=f"file-{index:02d}.bin",
                size=16,
                piece_length=4,
                chunk_size=4,
                file_offset=0,
                download_batch=100,
            )
            for index in range(30)
        ]
        results = await asyncio.gather(*(_run_file(storage, **spec) for spec in specs))
        self.assertEqual(len(results), 30)
        self.assertEqual(storage.peak_scheduler_slots, 48)
        self.assertLessEqual(storage.peak_uploads, 48)
        self.assertEqual(storage.scheduler.active_count, 0)
        self.assertEqual(storage.scheduler.pending_count, 0)

    async def test_one_file_upload_failure_does_not_stop_sibling_pipeline(self):
        storage = _SharedStorage(fail_permanent={("broken.bin", 1)}, delay=0.001)
        failed, sibling = await asyncio.gather(
            _run_file(
                storage, name="broken.bin", size=96,
                piece_length=8, chunk_size=16, download_batch=64,
            ),
            _run_file(
                storage, name="healthy.bin", size=113,
                piece_length=16, chunk_size=19, download_batch=64,
            ),
            return_exceptions=True,
        )
        self.assertIsInstance(failed, RuntimeError)
        self.assertIsInstance(sibling, dict)
        self.assertEqual(sibling["uploaded"], sibling["size"])
        self.assertEqual(storage.scheduler.active_count, 0)

    async def test_cancelling_one_file_keeps_admitted_sibling_running(self):
        storage = _SharedStorage(block=True)
        cancelled = asyncio.create_task(_run_file(
            storage, name="cancel-one.bin", size=64,
            piece_length=4, chunk_size=4, download_batch=64,
        ))
        sibling = asyncio.create_task(_run_file(
            storage, name="keep-going.bin", size=64,
            piece_length=8, chunk_size=8, download_batch=64,
        ))
        await asyncio.wait_for(storage.started.wait(), 1)
        deadline = asyncio.get_running_loop().time() + 1
        while storage.active_uploads < 2 and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.001)
        self.assertGreaterEqual(storage.active_uploads, 2)
        cancelled.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await cancelled
        self.assertFalse(sibling.done())
        storage.release.set()
        result = await asyncio.wait_for(sibling, 2)
        self.assertEqual(result["uploaded"], result["size"])
        self.assertEqual(storage.scheduler.active_count, 0)
    async def test_cancellation_drains_scheduler_workers_before_staging_release(self):
        storage = _SharedStorage(block=True)
        task = asyncio.create_task(_run_file(
            storage, name="cancel.bin", size=64,
            piece_length=4, chunk_size=4, download_batch=100,
        ))
        await asyncio.wait_for(storage.started.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0)
        self.assertEqual(storage.active_uploads, 0)
        self.assertEqual(storage.scheduler.active_count, 0)
        self.assertEqual(storage.scheduler.pending_count, 0)


class TorrentPipelineDiskAdmissionTests(unittest.TestCase):
    GIB = 1024 ** 3

    def test_100_gib_budget_admits_real_peak_reservations_not_logical_sizes(self):
        budget = _SimulatedDiskBudget(100 * self.GIB)
        files = [
            ("A", 30 * self.GIB, 16 * 1024 ** 2),
            ("B", 40 * self.GIB, 8 * 1024 ** 2),
            ("C", 20 * self.GIB, 32 * 1024 ** 2),
        ]
        for name, size, piece_length in files:
            peak = torrent_peak_staging_requirement(size, piece_length)
            self.assertTrue(budget.admit(name, peak), name)
            budget.write(name, size)
        self.assertLessEqual(budget.reserved, 100 * self.GIB)
        self.assertLessEqual(budget.used, 100 * self.GIB)

        next_peak = torrent_peak_staging_requirement(20 * self.GIB, 16 * 1024 ** 2)
        self.assertFalse(budget.admit("D", next_peak))
        with self.assertRaisesRegex(RuntimeError, "before native"):
            budget.release("A", native_detached=False, uploads_drained=True, root_removed=True)

        budget.release("A", native_detached=True, uploads_drained=True, root_removed=True)
        self.assertTrue(budget.admit("D", next_peak))
        self.assertLessEqual(budget.reserved, 100 * self.GIB)

    def test_disk_admission_rejects_oversized_combination_then_admits_smaller_waiter(self):
        capacity = 100 * self.GIB
        large = torrent_peak_staging_requirement(70 * self.GIB, 16 * 1024 ** 2)
        too_large = torrent_peak_staging_requirement(40 * self.GIB, 16 * 1024 ** 2)
        smaller = torrent_peak_staging_requirement(20 * self.GIB, 16 * 1024 ** 2)
        available = capacity - reservation_bytes(large)
        self.assertIsNone(choose_fitting([("large", too_large)], available, 1))
        self.assertEqual(choose_fitting([("small", smaller)], available, 1), "small")

    def test_reservation_release_requires_upload_drain_and_physical_root_removal(self):
        budget = _SimulatedDiskBudget(2 * self.GIB)
        peak = torrent_peak_staging_requirement(512 * 1024 ** 2, 4 * 1024 ** 2)
        self.assertTrue(budget.admit("task", peak))
        budget.write("task", 128 * 1024 ** 2)
        with self.assertRaisesRegex(RuntimeError, "native, upload, and cleanup"):
            budget.release("task", native_detached=True, uploads_drained=False, root_removed=True)
        with self.assertRaisesRegex(RuntimeError, "native, upload, and cleanup"):
            budget.release("task", native_detached=True, uploads_drained=True, root_removed=False)
        self.assertIn("task", budget.reservations)
        budget.release("task", native_detached=True, uploads_drained=True, root_removed=True)
        self.assertEqual(budget.reserved, 0)
        self.assertEqual(budget.used, 0)


if __name__ == "__main__":
    unittest.main()
