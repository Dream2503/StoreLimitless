"""Deterministic piece-aware torrent upload regressions; no public peers or trackers."""

from __future__ import annotations

import asyncio
import shutil
import tempfile
import unittest
from unittest.mock import patch
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace

from core.torrent.performance import DISK_QUEUE_LIMIT, torrent_performance_settings
from core.torrent.pieces import (
    ProgressiveTorrentUploader,
    TorrentDownloadWindow,
    TorrentPieceLayout,
    TorrentPieceReader,
)


class read_piece_alert:
    def __init__(self, piece, data, handle):
        self.piece = piece
        self.handle = handle
        self.buffer = data
        self.size = len(data)
        self.error = None


class _Session:
    def __init__(self):
        self.alerts = []

    def pop_alerts(self):
        alerts, self.alerts = self.alerts, []
        return alerts


class cache_flushed_alert:
    def __init__(self, handle):
        self.handle = handle


class _Handle:
    def __init__(self, session, torrent_bytes, piece_length, ready=()):
        self.session = session
        self.torrent_bytes = torrent_bytes
        self.piece_length = piece_length
        self.ready = set(ready)
        self.reads = []
        self.piece_priorities = [0] * ((len(torrent_bytes) + piece_length - 1) // piece_length)

    def prioritize_pieces(self, priorities):
        if len(priorities) != len(self.piece_priorities):
            raise ValueError("piece priority vector has the wrong length")
        self.piece_priorities = list(map(int, priorities))

    def flush_cache(self):
        self.session.alerts.append(cache_flushed_alert(self))

    def have_piece(self, piece):
        return piece in self.ready

    def read_piece(self, piece):
        if not self.have_piece(piece):
            raise AssertionError(f"attempted to read incomplete piece {piece}")
        self.reads.append(piece)
        start = piece * self.piece_length
        data = self.torrent_bytes[start:start + self.piece_length]
        self.session.alerts.append(read_piece_alert(piece, data, self))


class _Storage:
    NAME = "test-storage"

    def __init__(self, *, delays=None, fail_once=(), block=False):
        self.delays = delays or {}
        self.fail_once = set(fail_once)
        self.block = block
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        if not block:
            self.release.set()
        self.active = 0
        self.peak = 0
        self.attempts = {}
        self.payloads = {}
        self.cancelled = 0

    async def upload_part(self, payload_factory, filename, progress, *, producer=None):
        payload = await payload_factory()
        part_number = int(filename.rsplit(".part", 1)[1])
        index = part_number - 1
        self.payloads[index] = payload
        self.attempts[index] = self.attempts.get(index, 0) + 1
        if index in self.fail_once and self.attempts[index] == 1:
            raise OSError("injected transient upload failure")
        self.active += 1
        self.peak = max(self.peak, self.active)
        self.started.set()
        try:
            await asyncio.sleep(self.delays.get(index, 0))
            await self.release.wait()
            return f"channel/message-{part_number}"
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        finally:
            self.active -= 1


async def _drain(uploader, timeout=2):
    deadline = asyncio.get_running_loop().time() + timeout
    while not uploader.complete and asyncio.get_running_loop().time() < deadline:
        await uploader.submit_ready_parts()
        await uploader.collect_completed()
        await asyncio.sleep(0.005)
    return uploader.complete


class TorrentLowMemoryProfileTests(unittest.TestCase):
    def test_single_file_profile_bounds_peer_disk_and_file_cache(self):
        settings = torrent_performance_settings(profile="single_file")
        self.assertEqual(settings["connections_limit"], 24)
        self.assertEqual(settings["max_out_request_queue"], 96)
        self.assertEqual(settings["request_queue_time"], 2)
        self.assertEqual(settings["file_pool_size"], 16)
        self.assertEqual(settings["cache_size"], 256)
        self.assertEqual(DISK_QUEUE_LIMIT, 8 * 1024 * 1024)


class TorrentPieceLayoutTests(unittest.TestCase):
    def test_chunk_spanning_multiple_pieces_maps_every_required_piece(self):
        layout = TorrentPieceLayout(0, 13, 4, 9)
        self.assertEqual(layout.parts[0].pieces, (0, 1, 2))
        self.assertEqual(layout.parts[1].pieces, (2, 3))

    def test_file_offset_not_aligned_to_piece_boundary(self):
        layout = TorrentPieceLayout(3, 7, 4, 4)
        self.assertEqual(layout.parts[0].pieces, (0, 1))
        self.assertEqual(layout.parts[1].pieces, (1, 2))

    def test_small_and_empty_files_have_correct_part_layouts(self):
        small = TorrentPieceLayout(2, 3, 16, 10)
        empty = TorrentPieceLayout(7, 0, 16, 10)
        self.assertEqual([(p.offset, p.length) for p in small.parts], [(0, 3)])
        self.assertEqual(small.parts[0].pieces, (0,))
        self.assertEqual(empty.parts, ())
        self.assertEqual(empty.file_pieces, ())


class TorrentDownloadWindowTests(unittest.TestCase):
    def test_all_selected_file_pieces_are_requested_at_equal_priority(self):
        session = _Session()
        handle = _Handle(session, bytes(range(128)), 8)
        layout = TorrentPieceLayout(0, 128, 8, 8)
        window = TorrentDownloadWindow(handle, layout, 16, chunks_ahead=2, pieces_ahead=3)
        self.assertEqual(window.active_pieces, frozenset(range(16)))
        self.assertEqual(handle.piece_priorities, [4] * 16)

    def test_later_verified_part_is_eligible_while_first_part_is_missing(self):
        session = _Session()
        handle = _Handle(session, bytes(range(128)), 8)
        layout = TorrentPieceLayout(0, 128, 8, 8)
        window = TorrentDownloadWindow(handle, layout, 16)
        handle.ready.update({8, 9, 10, 11, 12, 13, 14, 15})
        window.piece_completed(15)
        self.assertTrue(layout.part_ready(handle, layout.parts[8]))
        self.assertFalse(layout.part_ready(handle, layout.parts[0]))
        self.assertEqual(handle.piece_priorities, [4] * 16)

    def test_out_of_order_acknowledgements_are_counted_by_part_index(self):
        session = _Session()
        handle = _Handle(session, b"abcdefghijklmnopqrstuvwx", 4)
        layout = TorrentPieceLayout(0, 24, 4, 4)
        window = TorrentDownloadWindow(handle, layout, 6)
        self.assertEqual(window.acknowledge_part(3), 4)
        self.assertEqual(window.acknowledge_part(1), 8)
        self.assertEqual(window.acknowledge_part(0), 12)
        self.assertEqual(window.acknowledged_parts, {0, 1, 3})

    def test_piece_priorities_exclude_unselected_neighbor_pieces(self):
        session = _Session()
        handle = _Handle(session, bytes(range(96)), 8)
        layout = TorrentPieceLayout(16, 24, 8, 8)
        TorrentDownloadWindow(handle, layout, 12)
        self.assertEqual(handle.piece_priorities, [0, 0, 4, 4, 4, 0, 0, 0, 0, 0, 0, 0])




class TorrentPieceReaderTests(unittest.IsolatedAsyncioTestCase):
    async def test_chunk_waits_for_every_piece_before_reading(self):
        session = _Session()
        data = b"abcdefghijkl"
        handle = _Handle(session, data, 4, ready={0})
        layout = TorrentPieceLayout(0, 8, 4, 8)
        reader = TorrentPieceReader(handle, session, layout)
        with self.assertRaisesRegex(OSError, "waiting for hash-verified pieces"):
            await reader.read_part(layout.parts[0])
        self.assertEqual(handle.reads, [])

        handle.ready.add(1)
        await reader.flush_verified_pieces(set(layout.parts[0].pieces))
        self.assertEqual(await reader.read_part(layout.parts[0]), b"abcdefgh")
        self.assertEqual(handle.reads, [0, 1])

    async def test_chunk_spanning_three_pieces_is_assembled_exactly(self):
        session = _Session()
        data = b"abcdefghijkl"
        handle = _Handle(session, data, 4, ready={0, 1, 2})
        layout = TorrentPieceLayout(0, 10, 4, 10)
        reader = TorrentPieceReader(handle, session, layout)
        await reader.flush_verified_pieces(set(layout.parts[0].pieces))
        self.assertEqual(await reader.read_part(layout.parts[0]), b"abcdefghij")

    async def test_non_aligned_file_offset_slices_shared_boundary_pieces(self):
        session = _Session()
        data = b"0123456789ABCDEFGHIJ"
        handle = _Handle(session, data, 4, ready={0, 1, 2, 3})
        layout = TorrentPieceLayout(3, 7, 4, 4)
        reader = TorrentPieceReader(handle, session, layout)
        await reader.flush_verified_pieces(set(layout.file_pieces))
        first = await reader.read_part(layout.parts[0])
        second = await reader.read_part(layout.parts[1])
        self.assertEqual(first, b"3456")
        self.assertEqual(second, b"789")
        self.assertEqual(first + second, data[3:10])

    async def test_incomplete_piece_is_never_read_even_if_progress_was_reported(self):
        session = _Session()
        handle = _Handle(session, b"abcdefgh", 4, ready={0})
        layout = TorrentPieceLayout(0, 8, 4, 8)
        reader = TorrentPieceReader(handle, session, layout)
        with self.assertRaises(OSError):
            await reader.read_part(layout.parts[0])
        self.assertEqual(handle.reads, [])


    async def test_foreign_handle_storage_and_hash_alerts_do_not_poison_reader(self):
        session = _Session()
        data = b"abcdefgh"
        handle = _Handle(session, data, 4, ready={0, 1})
        foreign = _Handle(session, data, 4, ready={0, 1})
        layout = TorrentPieceLayout(0, 8, 4, 8)
        reader = TorrentPieceReader(handle, session, layout)
        await reader.flush_verified_pieces({0, 1})

        class file_error_alert:
            def __init__(self):
                self.handle = foreign
                self.error = "disk error"
                self.op = "write"
                self.filename = lambda: "foreign.part"
            def message(self):
                return "foreign storage failure"

        class hash_failed_alert:
            def __init__(self):
                self.handle = foreign
                self.piece_index = 0
            def message(self):
                return "foreign hash mismatch"

        session.alerts.extend([file_error_alert(), hash_failed_alert()])
        self.assertEqual(await reader.read_part(layout.parts[0]), b"abcdefgh")

    async def test_hash_failure_waits_for_libtorrent_to_redownload_piece(self):
        session = _Session()
        handle = _Handle(session, b"abcdefgh", 4, ready={0, 1})
        layout = TorrentPieceLayout(0, 8, 4, 8)
        reader = TorrentPieceReader(handle, session, layout)
        await reader.flush_verified_pieces({0, 1})

        class hash_failed_alert:
            def __init__(self):
                self.handle = handle
                self.piece_index = 1
            def message(self):
                return "50f72e hash for piece 1 failed"

        session.alerts.append(hash_failed_alert())
        handle.ready.remove(1)
        async def redownload():
            await asyncio.sleep(0.03)
            handle.ready.add(1)
        retry = asyncio.create_task(redownload())
        await reader.flush_verified_pieces({0, 1})
        await retry
        self.assertEqual(await reader.read_part(layout.parts[0]), b"abcdefgh")
        self.assertEqual(handle.reads, [0, 1])


    async def test_matching_storage_failure_preserves_native_error_details(self):
        session = _Session()
        handle = _Handle(session, b"abcdefgh", 4, ready={0, 1})
        layout = TorrentPieceLayout(0, 8, 4, 8)
        reader = TorrentPieceReader(handle, session, layout)

        class file_error_alert:
            def __init__(self):
                self.handle = handle
                self.error = "no space left on device"
                self.op = "write"
                self.filename = lambda: "movie.mkv"
            def message(self):
                return "native disk write failed"

        session.alerts.append(file_error_alert())
        with self.assertRaisesRegex(OSError, "no space left on device"):
            await reader.flush_verified_pieces({0, 1})

    async def test_read_piece_alert_error_is_reported_for_its_piece(self):
        session = _Session()
        layout = TorrentPieceLayout(0, 8, 4, 8)

        class failing_handle(_Handle):
            def read_piece(self, piece):
                self.reads.append(piece)
                class read_piece_alert:
                    def __init__(self, piece, native_handle):
                        self.piece = piece
                        self.buffer = None
                        self.size = 0
                        self.error = "permission denied"
                        self.handle = native_handle
                self.session.alerts.append(read_piece_alert(piece, self))

        handle = failing_handle(session, b"abcdefgh", 4, ready={0, 1})
        reader = TorrentPieceReader(handle, session, layout)
        await reader.flush_verified_pieces({0, 1})
        with self.assertRaisesRegex(RuntimeError, "could not read verified torrent piece 0"):
            await reader.read_part(layout.parts[0])


class ProgressiveTorrentUploaderTests(unittest.IsolatedAsyncioTestCase):
    def make_uploader(self, *, size=12, chunk=4, ready=(), storage=None, data=None, offset=0):
        session = _Session()
        data = data if data is not None else bytes(range(offset + size + 8))
        handle = _Handle(session, data, 4, ready=ready)
        layout = TorrentPieceLayout(offset, size, 4, chunk)
        storage = storage or _Storage()
        progress = SimpleNamespace()
        uploader = ProgressiveTorrentUploader(
            handle=handle,
            session=session,
            layout=layout,
            storage=storage,
            filename="movie.mkv",
            progress=progress,
            producer=object(),
            retry_delay=0.001,
        )
        return uploader, handle, storage

    async def test_disk_backed_reader_uses_verified_staging_range_without_piece_buffers(self):
        session = _Session()
        torrent_bytes = b"0123456789ABCDEFGHIJ"
        handle = _Handle(session, torrent_bytes, 4, ready={0, 1, 2, 3})
        layout = TorrentPieceLayout(3, 7, 4, 4)
        with tempfile.TemporaryDirectory() as directory:
            staged = Path(directory) / "selected.bin"
            staged.write_bytes(torrent_bytes[3:10])
            reader = TorrentPieceReader(
                handle, session, layout, staged_path=staged,
            )
            await reader.flush_verified_pieces(set(layout.file_pieces))
            self.assertEqual(await reader.read_part(layout.parts[0]), b"3456")
            self.assertEqual(await reader.read_part(layout.parts[1]), b"789")
            self.assertEqual(handle.reads, [])
            self.assertEqual(reader._piece_cache, {})

    async def test_torrent_part_logs_actual_out_of_order_upload_numbers(self):
        size = 200
        session = _Session()
        handle = _Handle(session, bytes(range(200)), 1)
        layout = TorrentPieceLayout(0, size, 1, 1)
        storage = _Storage()
        progress = SimpleNamespace()
        with tempfile.TemporaryDirectory() as directory:
            staged = Path(directory) / "selected.bin"
            staged.write_bytes(bytes(range(200)))
            uploader = ProgressiveTorrentUploader(
                handle=handle, session=session, layout=layout, storage=storage,
                filename="episode.mkv", progress=progress, producer=object(),
                staged_path=staged, max_in_flight_parts=1, retry_delay=0.001,
            )
            logged = []
            try:
                with patch("core.torrent.pieces.write_log", side_effect=lambda *args: logged.append(args)):
                    for index in (154, 19, 86):
                        handle.ready.add(index)
                        await uploader.submit_ready_parts()
                        deadline = asyncio.get_running_loop().time() + 1
                        while index not in uploader.references and asyncio.get_running_loop().time() < deadline:
                            await uploader.collect_completed()
                            await asyncio.sleep(0.001)
                        self.assertIn(index, uploader.references)
                messages = [str(call[4]) for call in logged if len(call) > 4]
                self.assertEqual(
                    [message for message in messages if "Uploaded torrent part=" in message],
                    [
                        "Uploaded torrent part=155/200 bytes=1 file=episode.mkv",
                        "Uploaded torrent part=20/200 bytes=1 file=episode.mkv",
                        "Uploaded torrent part=87/200 bytes=1 file=episode.mkv",
                    ],
                )
                self.assertEqual(uploader.uploaded_bytes, 3)
                self.assertEqual(uploader.references[154], "channel/message-155")
                self.assertEqual(uploader.references[19], "channel/message-20")
                self.assertEqual(uploader.references[86], "channel/message-87")
            finally:
                await uploader.close()

    async def test_disk_backed_torrent_uploader_uses_eight_in_flight_parts(self):
        session = _Session()
        payload = bytes(range(32))
        handle = _Handle(session, payload, 1, ready=set(range(32)))
        layout = TorrentPieceLayout(0, len(payload), 1, 1)
        storage = _Storage(block=True)
        with tempfile.TemporaryDirectory() as directory:
            staged = Path(directory) / "selected.bin"
            staged.write_bytes(payload)
            uploader = ProgressiveTorrentUploader(
                handle=handle, session=session, layout=layout, storage=storage,
                filename="memory-bound.mkv", progress=SimpleNamespace(),
                producer=object(), staged_path=staged, max_in_flight_parts=8,
            )
            try:
                self.assertEqual(await uploader.submit_ready_parts(), 8)
                deadline = asyncio.get_running_loop().time() + 1
                while storage.active < 8 and asyncio.get_running_loop().time() < deadline:
                    await asyncio.sleep(0.001)
                self.assertEqual(len(uploader._tasks), 8)
                self.assertEqual(storage.active, 8)
                self.assertEqual(storage.peak, 8)
                self.assertEqual(set(storage.payloads), set(range(8)))
                self.assertEqual(await uploader.submit_ready_parts(), 0)
                storage.release.set()
                self.assertTrue(await _drain(uploader))
                self.assertEqual(uploader.uploaded_bytes, len(payload))
                self.assertEqual(len(uploader.ordered_references()), len(payload))
            finally:
                await uploader.close()

    async def test_upload_starts_before_entire_file_finishes_downloading(self):
        uploader, handle, storage = self.make_uploader(size=12, chunk=4, ready={0})
        self.assertEqual(await uploader.submit_ready_parts(), 1)
        await asyncio.wait_for(storage.started.wait(), 1)
        self.assertFalse(uploader.layout.all_pieces_ready(handle))
        self.assertEqual(storage.payloads[0], bytes(range(4)))
        handle.ready.update({1, 2})
        storage.release.set()
        self.assertTrue(await _drain(uploader))
        await uploader.close()

    async def test_one_file_uploads_while_sibling_file_is_still_downloading(self):
        storage = _Storage(block=True)
        first, first_handle, _ = self.make_uploader(
            size=4, chunk=4, ready={0}, storage=storage,
        )
        sibling, sibling_handle, _ = self.make_uploader(
            size=4, chunk=4, ready=set(), storage=storage,
        )
        await first.submit_ready_parts()
        await asyncio.wait_for(storage.started.wait(), 1)
        self.assertEqual(first.submitted, {0})
        self.assertFalse(sibling.layout.all_pieces_ready(sibling_handle))
        self.assertEqual(sibling.submitted, set())
        self.assertEqual(storage.active, 1)

        # The sibling receives its first verified piece while the first file's
        # Discord part is still in flight.
        sibling_handle.ready.add(0)
        await sibling.submit_ready_parts()
        await asyncio.sleep(0.01)
        self.assertEqual(sibling.submitted, {0})
        self.assertEqual(storage.active, 2)

        storage.release.set()
        self.assertTrue(await _drain(first))
        self.assertTrue(await _drain(sibling))
        await first.close()
        await sibling.close()
        self.assertEqual(first.uploaded_bytes, 4)
        self.assertEqual(sibling.uploaded_bytes, 4)

    async def test_ready_part_is_submitted_only_once(self):
        uploader, handle, storage = self.make_uploader(size=8, chunk=4, ready={0, 1})
        self.assertEqual(await uploader.submit_ready_parts(), 2)
        self.assertEqual(await uploader.submit_ready_parts(), 0)
        await asyncio.wait_for(_drain(uploader), 1)
        self.assertEqual(uploader.submitted, {0, 1})
        await uploader.close()

    async def test_out_of_order_upload_completion_keeps_final_references_ordered(self):
        storage = _Storage(delays={0: 0.04, 1: 0.01, 2: 0.0})
        uploader, handle, _ = self.make_uploader(size=12, chunk=4, ready={0, 1, 2}, storage=storage)
        await uploader.submit_ready_parts()
        self.assertTrue(await _drain(uploader))
        self.assertEqual(uploader.ordered_references(), [
            "channel/message-1", "channel/message-2", "channel/message-3",
        ])
        self.assertEqual(uploader.uploaded_bytes, 12)
        await uploader.close()

    async def test_retry_after_upload_failure_reacquires_scheduler_and_counts_once(self):
        storage = _Storage(fail_once={0})
        uploader, _, _ = self.make_uploader(size=4, chunk=4, ready={0}, storage=storage)
        await uploader.submit_ready_parts()
        self.assertTrue(await _drain(uploader))
        self.assertEqual(storage.attempts[0], 2)
        self.assertEqual(uploader.uploaded_bytes, 4)
        self.assertEqual(len(uploader.ordered_references()), 1)
        await uploader.close()

    async def test_cancellation_during_download_drains_without_submitting_unready_parts(self):
        uploader, handle, storage = self.make_uploader(size=8, chunk=4, ready=set())
        async def monitor():
            while True:
                await uploader.submit_ready_parts()
                await asyncio.sleep(0.005)
        worker = asyncio.create_task(monitor())
        await asyncio.sleep(0.02)
        self.assertEqual(uploader.submitted, set())
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        await uploader.close()
        self.assertEqual(handle.reads, [])
        self.assertEqual(storage.active, 0)

    async def test_cancellation_during_upload_cancels_and_drains_active_part(self):
        storage = _Storage(block=True)
        uploader, _, _ = self.make_uploader(size=4, chunk=4, ready={0}, storage=storage)
        await uploader.submit_ready_parts()
        await asyncio.wait_for(storage.started.wait(), 1)
        await uploader.close()
        self.assertEqual(storage.active, 0)
        self.assertEqual(storage.cancelled, 1)
        self.assertFalse(uploader._tasks)

    async def test_partial_upload_cleanup_never_reports_completion(self):
        storage = _Storage(block=True)
        uploader, _, _ = self.make_uploader(size=8, chunk=4, ready={0, 1}, storage=storage)
        await uploader.submit_ready_parts()
        await asyncio.wait_for(storage.started.wait(), 1)
        await uploader.close()
        with self.assertRaises(RuntimeError):
            uploader.ordered_references()
        self.assertEqual(uploader.uploaded_bytes, 0)
        self.assertEqual(storage.active, 0)

    async def test_final_byte_count_validation_rejects_missing_acknowledgement(self):
        uploader, _, _ = self.make_uploader(size=8, chunk=4, ready={0, 1})
        await uploader.submit_ready_parts()
        await uploader.collect_completed()
        with self.assertRaises(RuntimeError):
            uploader.ordered_references()
        await uploader.close()

    async def test_empty_file_finalizes_without_piece_or_upload_tasks(self):
        uploader, handle, _ = self.make_uploader(size=0, chunk=4, ready=set())
        self.assertEqual(await uploader.submit_ready_parts(), 0)
        self.assertTrue(uploader.layout.all_pieces_ready(handle))
        self.assertEqual(uploader.ordered_references(), [])
        self.assertTrue(uploader.complete)
        await uploader.close()

    async def test_cleanup_after_partial_upload_removes_task_staging_root(self):
        storage = _Storage(block=True)
        uploader, _, _ = self.make_uploader(size=8, chunk=4, ready={0, 1}, storage=storage)
        with tempfile.TemporaryDirectory() as parent:
            root = Path(parent) / "task-root"
            root.mkdir()
            (root / "partial.bin").write_bytes(b"partial")
            await uploader.submit_ready_parts()
            await asyncio.wait_for(storage.started.wait(), 1)
            await uploader.close()
            shutil.rmtree(root)
            self.assertFalse(root.exists())
            self.assertEqual(storage.active, 0)


if __name__ == "__main__":
    unittest.main()
