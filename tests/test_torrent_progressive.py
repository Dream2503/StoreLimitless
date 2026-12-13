"""Deterministic piece-aware torrent upload regressions; no public peers or trackers."""

from __future__ import annotations

import asyncio
import shutil
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace

from core.transfers import progress as progress_module
from core.torrent.pieces import (
    ProgressiveTorrentUploader,
    TorrentPieceLayout,
    TorrentPieceReader,
)


class read_piece_alert:
    def __init__(self, piece, data):
        self.piece = piece
        self.buffer = data
        self.size = len(data)
        self.error = None


class _Session:
    def __init__(self):
        self.alerts = []

    def pop_alerts(self):
        alerts, self.alerts = self.alerts, []
        return alerts


class _Handle:
    def __init__(self, session, torrent_bytes, piece_length, ready=()):
        self.session = session
        self.torrent_bytes = torrent_bytes
        self.piece_length = piece_length
        self.ready = set(ready)
        self.reads = []
        self.flush_calls = 0
        self.piece_priorities = [0] * ((len(torrent_bytes) + piece_length - 1) // piece_length)

    def prioritize_pieces(self, priorities):
        if len(priorities) != len(self.piece_priorities):
            raise ValueError("piece priority vector has the wrong length")
        self.piece_priorities = list(map(int, priorities))

    def flush_cache(self):
        self.flush_calls += 1
        # Progressive reads must not depend on cache_flushed_alert.

    def have_piece(self, piece):
        return piece in self.ready

    def read_piece(self, piece):
        if not self.have_piece(piece):
            raise AssertionError(f"attempted to read incomplete piece {piece}")
        self.reads.append(piece)
        start = piece * self.piece_length
        data = self.torrent_bytes[start:start + self.piece_length]
        self.session.alerts.append(read_piece_alert(piece, data))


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


class TorrentPieceEligibilityTests(unittest.TestCase):
    def test_part_five_can_be_ready_before_part_zero(self):
        session = _Session()
        handle = _Handle(session, bytes(range(80)), 4, ready={10, 11})
        layout = TorrentPieceLayout(0, 80, 4, 8)

        ready = layout.ready_parts(handle, set())
        self.assertEqual([part.index for part in ready], [5])

    def test_part_two_can_be_ready_while_parts_zero_and_one_are_incomplete(self):
        session = _Session()
        handle = _Handle(session, bytes(range(48)), 4, ready={4, 5})
        layout = TorrentPieceLayout(0, 48, 4, 8)

        ready = layout.ready_parts(handle, set())
        self.assertEqual([part.index for part in ready], [2])

    def test_multiple_non_adjacent_parts_become_ready_together(self):
        session = _Session()
        handle = _Handle(session, bytes(range(96)), 4, ready={0, 1, 6, 7, 14, 15})
        layout = TorrentPieceLayout(0, 96, 4, 8)

        ready = layout.ready_parts(handle, set())
        self.assertEqual([part.index for part in ready], [0, 3, 7])

    def test_piece_spanning_part_boundary_is_required_by_both_parts(self):
        session = _Session()
        # File-relative part ranges are [0, 6), [6, 12), [12, 18).
        # With a file offset of 2 and 8-byte pieces, piece 1 overlaps
        # both the first and second parts.
        handle = _Handle(session, bytes(range(32)), 8, ready={0})
        layout = TorrentPieceLayout(2, 18, 8, 6)
        self.assertEqual(layout.parts[0].pieces, (0,))
        self.assertEqual(layout.parts[1].pieces, (1,))
        self.assertEqual(layout.parts[2].pieces, (1, 2))

        handle.ready.add(1)
        ready = layout.ready_parts(handle, set())
        self.assertEqual([part.index for part in ready], [0, 1])

        handle.ready.add(2)
        self.assertEqual(
            [part.index for part in layout.ready_parts(handle, set())],
            [0, 1, 2],
        )

    def test_final_partial_part_becomes_ready_when_its_only_piece_is_verified(self):
        session = _Session()
        handle = _Handle(session, bytes(range(30)), 8, ready={2})
        layout = TorrentPieceLayout(0, 22, 8, 8)
        self.assertEqual(
            [(part.offset, part.length, part.pieces) for part in layout.parts],
            [(0, 8, (0,)), (8, 8, (1,)), (16, 6, (2,))],
        )
        self.assertEqual([part.index for part in layout.ready_parts(handle, set())], [2])

    def test_ready_part_is_not_returned_again_after_submission(self):
        session = _Session()
        handle = _Handle(session, bytes(range(32)), 4, ready={0, 1, 2, 3})
        layout = TorrentPieceLayout(0, 16, 4, 4)
        submitted = {1}
        self.assertEqual(
            [part.index for part in layout.ready_parts(handle, submitted)],
            [0, 2, 3],
        )
        submitted.update(part.index for part in layout.ready_parts(handle, submitted))
        self.assertEqual(layout.ready_parts(handle, submitted), ())

    def test_no_part_is_ready_until_every_overlapping_piece_is_verified(self):
        session = _Session()
        handle = _Handle(session, bytes(range(40)), 4, ready={1, 2})
        layout = TorrentPieceLayout(1, 20, 4, 8)
        part = layout.parts[0]
        self.assertEqual(part.pieces, (0, 1, 2))
        self.assertFalse(layout.part_ready(handle, part))
        self.assertEqual(layout.ready_parts(handle, set()), ())

        handle.ready.add(0)
        self.assertTrue(layout.part_ready(handle, part))
        self.assertEqual([part.index for part in layout.ready_parts(handle, set())], [0])

    def test_every_piece_in_the_selected_file_is_independently_eligible(self):
        session = _Session()
        handle = _Handle(session, b"abcdefghijklmnopqrstuvwxyz012345", 4)
        layout = TorrentPieceLayout(0, 32, 4, 4)
        handle.ready.update({3, 7})
        self.assertEqual(layout.file_pieces, tuple(range(8)))
        self.assertTrue(layout.part_ready(handle, layout.parts[3]))
        self.assertTrue(layout.part_ready(handle, layout.parts[7]))
        self.assertFalse(layout.part_ready(handle, layout.parts[0]))
        self.assertEqual(
            tuple(part.index for part in layout.ready_parts(handle, set())),
            (3, 7),
        )

    def test_upload_acknowledgement_does_not_control_piece_eligibility(self):
        session = _Session()
        handle = _Handle(session, b"abcdefghijklmnopqrstuvwx", 4)
        layout = TorrentPieceLayout(0, 24, 4, 4)
        handle.ready.update(layout.file_pieces)
        self.assertEqual(
            tuple(part.index for part in layout.ready_parts(handle, set())),
            tuple(range(len(layout.parts))),
        )
        self.assertEqual(handle.piece_priorities, [0, 0, 0, 0, 0, 0])



class TorrentPieceReaderTests(unittest.IsolatedAsyncioTestCase):
    async def test_progressive_reads_do_not_wait_for_or_trigger_cache_flush_alert(self):
        session = _Session()
        data = b"verified piece bytes"
        handle = _Handle(session, data, 4, ready=set(range(5)))
        layout = TorrentPieceLayout(0, len(data), 4, 8)
        reader = TorrentPieceReader(handle, session, layout)

        await reader.prepare_verified_pieces(set(layout.file_pieces))
        payload = await reader.read_part(layout.parts[0])

        self.assertEqual(payload.tobytes(), data[:8])
        self.assertEqual(handle.flush_calls, 0)
        await reader.close()

    async def test_piece_cache_retains_only_one_full_piece(self):
        session = _Session()
        data = bytes(range(64))
        handle = _Handle(session, data, 4, ready=set(range(16)))
        layout = TorrentPieceLayout(0, 64, 4, 8)
        reader = TorrentPieceReader(handle, session, layout)
        await reader.prepare_verified_pieces(set(layout.file_pieces))
        await reader.read_part(layout.parts[0])
        self.assertLessEqual(len(reader._piece_cache), 1)
        await reader.read_part(layout.parts[1])
        self.assertLessEqual(len(reader._piece_cache), 1)


    async def test_chunk_waits_for_every_piece_before_reading(self):
        session = _Session()
        data = b"abcdefghijkl"
        handle = _Handle(session, data, 4, ready={0})
        layout = TorrentPieceLayout(0, 8, 4, 8)
        reader = TorrentPieceReader(handle, session, layout)
        with self.assertRaisesRegex(RuntimeError, "before all pieces"):
            await reader.read_part(layout.parts[0])
        self.assertEqual(handle.reads, [])

        handle.ready.add(1)
        await reader.prepare_verified_pieces(set(layout.parts[0].pieces))
        self.assertEqual(await reader.read_part(layout.parts[0]), b"abcdefgh")
        self.assertEqual(handle.reads, [0, 1])

    async def test_read_part_returns_read_only_view_without_copying_full_payload(self):
        session = _Session()
        data = bytes(range(32))
        handle = _Handle(session, data, 4, ready=set(range(8)))
        layout = TorrentPieceLayout(0, 16, 4, 8)
        reader = TorrentPieceReader(handle, session, layout)
        await reader.prepare_verified_pieces(set(layout.file_pieces))
        payload = await reader.read_part(layout.parts[0])
        self.assertIsInstance(payload, memoryview)
        self.assertTrue(payload.readonly)
        self.assertEqual(payload.tobytes(), data[:8])
        with self.assertRaises(TypeError):
            payload[0] = 0
        payload.release()
        await reader.close()

    async def test_chunk_spanning_three_pieces_is_assembled_exactly(self):
        session = _Session()
        data = b"abcdefghijkl"
        handle = _Handle(session, data, 4, ready={0, 1, 2})
        layout = TorrentPieceLayout(0, 10, 4, 10)
        reader = TorrentPieceReader(handle, session, layout)
        await reader.prepare_verified_pieces(set(layout.parts[0].pieces))
        self.assertEqual(await reader.read_part(layout.parts[0]), b"abcdefghij")

    async def test_non_aligned_file_offset_slices_shared_boundary_pieces(self):
        session = _Session()
        data = b"0123456789ABCDEFGHIJ"
        handle = _Handle(session, data, 4, ready={0, 1, 2, 3})
        layout = TorrentPieceLayout(3, 7, 4, 4)
        reader = TorrentPieceReader(handle, session, layout)
        await reader.prepare_verified_pieces(set(layout.file_pieces))
        first = await reader.read_part(layout.parts[0])
        second = await reader.read_part(layout.parts[1])
        self.assertIsInstance(first, memoryview)
        self.assertIsInstance(second, memoryview)
        self.assertEqual(first.tobytes(), b"3456")
        self.assertEqual(second.tobytes(), b"789")
        self.assertEqual(first.tobytes() + second.tobytes(), data[3:10])

    async def test_piece_cache_retains_only_one_full_piece(self):
        session = _Session()
        data = bytes(range(64))
        handle = _Handle(session, data, 4, ready=set(range(16)))
        layout = TorrentPieceLayout(0, 64, 4, 8)
        reader = TorrentPieceReader(handle, session, layout)
        await reader.prepare_verified_pieces(set(layout.file_pieces))
        await reader.read_part(layout.parts[0])
        self.assertLessEqual(len(reader._piece_cache), 1)
        await reader.read_part(layout.parts[1])
        self.assertLessEqual(len(reader._piece_cache), 1)

    async def test_reader_close_releases_piece_cache_and_rejects_new_reads(self):
        session = _Session()
        data = bytes(range(32))
        handle = _Handle(session, data, 4, ready=set(range(8)))
        layout = TorrentPieceLayout(0, 16, 4, 8)
        reader = TorrentPieceReader(handle, session, layout)
        await reader.prepare_verified_pieces(set(layout.file_pieces))
        await reader.read_part(layout.parts[0])
        self.assertLessEqual(len(reader._piece_cache), 1)
        await reader.close()
        self.assertEqual(len(reader._piece_cache), 0)
        self.assertEqual(reader._pending_reads, {})
        self.assertIsNone(reader.handle)
        self.assertIsNone(reader.session)
        with self.assertRaisesRegex(RuntimeError, "closed"):
            await reader.read_part(layout.parts[0])

    async def test_reader_close_fails_pending_read_future(self):
        session = _Session()
        data = bytes(range(16))
        handle = _Handle(session, data, 4, ready=set(range(4)))
        layout = TorrentPieceLayout(0, 8, 4, 8)
        reader = TorrentPieceReader(handle, session, layout)
        await reader.prepare_verified_pieces(set(layout.parts[0].pieces))
        loop = asyncio.get_running_loop()
        pending = loop.create_future()
        reader._pending_reads[0] = pending
        await reader.close()
        self.assertTrue(pending.done())
        with self.assertRaisesRegex(RuntimeError, "closed before native storage detached"):
            pending.result()

    async def test_incomplete_piece_is_never_read_even_if_progress_was_reported(self):
        session = _Session()
        handle = _Handle(session, b"abcdefgh", 4, ready={0})
        layout = TorrentPieceLayout(0, 8, 4, 8)
        reader = TorrentPieceReader(handle, session, layout)
        with self.assertRaises(RuntimeError):
            await reader.read_part(layout.parts[0])
        self.assertEqual(handle.reads, [])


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

    async def test_part_nine_is_submitted_before_part_zero_is_ready(self):
        storage = _Storage(block=True)
        uploader, handle, _ = self.make_uploader(
            size=40, chunk=4, ready={9}, storage=storage,
        )
        self.assertEqual(await uploader.submit_ready_parts(), 1)
        await asyncio.wait_for(storage.started.wait(), 1)
        self.assertEqual(uploader.submitted, {9})
        self.assertNotIn(0, uploader.submitted)
        self.assertEqual(storage.payloads[9], bytes(range(36, 40)))

        handle.ready.update(range(10))
        storage.release.set()
        self.assertTrue(await _drain(uploader))
        self.assertEqual(len(uploader.ordered_references()), 10)
        await uploader.close()

    async def test_part_three_finishes_while_part_one_is_still_pending(self):
        storage = _Storage(delays={1: 0.2, 3: 0.0})
        uploader, handle, _ = self.make_uploader(
            size=20, chunk=4, ready={1, 3}, storage=storage,
        )
        self.assertEqual(await uploader.submit_ready_parts(), 2)
        await asyncio.sleep(0.04)
        await uploader.collect_completed()
        self.assertIn(3, uploader.references)
        self.assertNotIn(1, uploader.references)
        self.assertIn(1, uploader._tasks)

        handle.ready.update(range(5))
        self.assertTrue(await _drain(uploader))
        self.assertEqual(uploader.ordered_references(), [
            "channel/message-1", "channel/message-2", "channel/message-3",
            "channel/message-4", "channel/message-5",
        ])
        await uploader.close()

    async def test_all_non_adjacent_ready_parts_are_submitted_without_dependencies(self):
        uploader, _, _ = self.make_uploader(
            size=24, chunk=4, ready={0, 2, 5},
        )
        self.assertEqual(await uploader.submit_ready_parts(), 3)
        self.assertEqual(uploader.submitted, {0, 2, 5})
        self.assertEqual(set(uploader._tasks), {0, 2, 5})

        uploader.reader.handle.ready.update(range(6))
        self.assertTrue(await _drain(uploader))
        self.assertEqual(len(uploader.ordered_references()), 6)
        await uploader.close()

    async def test_dispatch_task_creation_is_bounded_and_refills_after_completion(self):
        storage = _Storage(block=True)
        uploader, handle, _ = self.make_uploader(
            size=60, chunk=1, ready=set(range(15)), storage=storage,
        )
        self.assertEqual(await uploader.submit_ready_parts(), 48)
        self.assertEqual(len(uploader._tasks), 48)
        self.assertEqual(len(uploader.submitted), 48)
        await asyncio.wait_for(storage.started.wait(), 1)
        storage.release.set()
        deadline = asyncio.get_running_loop().time() + 2
        while any(not task.done() for task in uploader._tasks.values()):
            if asyncio.get_running_loop().time() >= deadline:
                self.fail("first bounded upload batch did not drain")
            await asyncio.sleep(0.005)
        await uploader.collect_completed()
        self.assertEqual(await uploader.submit_ready_parts(), 12)
        self.assertEqual(len(uploader._tasks), 12)
        self.assertTrue(await _drain(uploader))
        self.assertEqual(len(uploader.ordered_references()), 60)
        await uploader.close()


    async def test_persistent_upload_failure_becomes_terminal_after_bounded_retries(self):
        class AlwaysFailStorage(_Storage):
            async def upload_part(self, payload_factory, filename, progress, *, producer=None):
                part_number = int(filename.rsplit(".part", 1)[1])
                index = part_number - 1
                await payload_factory()
                self.attempts[index] = self.attempts.get(index, 0) + 1
                raise OSError("Discord is unavailable")

        with patch.object(progress_module, "UPLOAD_PART_MAX_ATTEMPTS", 3), patch.object(
            progress_module, "UPLOAD_PART_ATTEMPT_TIMEOUT_SECONDS", 0.02
        ):
            storage = AlwaysFailStorage()
            uploader, _, _ = self.make_uploader(size=4, chunk=4, ready={0}, storage=storage)
            await uploader.reader.prepare_verified_pieces(set(uploader.layout.parts[0].pieces))
            with self.assertRaisesRegex(RuntimeError, "after 3 attempts"):
                await uploader._upload_part(uploader.layout.parts[0])
            self.assertEqual(storage.attempts[0], 3)
            await uploader.close()

    async def test_native_piece_read_failure_retries_same_original_part(self):
        from core.transfers.upload_scheduler import FairUploadScheduler

        class ScheduledStorage(_Storage):
            NAME = "scheduled-test-storage"
            MAX_PARALLEL_UPLOADS = 8

            def __init__(self):
                super().__init__()
                self.scheduler = FairUploadScheduler(limit=8)

            async def upload_part(self, payload_factory, filename, progress, *, producer=None):
                async def send(payload):
                    part_number = int(filename.rsplit(".part", 1)[1])
                    index = part_number - 1
                    self.payloads[index] = payload
                    self.attempts[index] = self.attempts.get(index, 0) + 1
                    self.active += 1
                    self.peak = max(self.peak, self.active)
                    try:
                        await asyncio.sleep(0)
                        return f"channel/message-{part_number}"
                    finally:
                        self.active -= 1

                return await self.scheduler.submit(
                    producer if producer is not None else progress,
                    payload_factory,
                    send,
                )

        storage = ScheduledStorage()
        uploader, handle, _ = self.make_uploader(
            size=8, chunk=4, ready={0, 1}, storage=storage,
        )
        original = uploader.reader._read_piece
        failures = {0}

        async def fail_once(piece):
            if piece in failures:
                failures.remove(piece)
                from core.torrent.pieces import TorrentPieceReadError
                raise TorrentPieceReadError("transient native read failure")
            return await original(piece)

        uploader.reader._read_piece = fail_once
        await uploader.submit_ready_parts()
        self.assertTrue(await _drain(uploader))
        self.assertEqual(set(uploader.references), {0, 1})
        self.assertEqual(uploader.uploaded_bytes, 8)
        self.assertEqual(uploader.submitted, {0, 1})
        self.assertEqual(uploader.ordered_references(), [
            "channel/message-1", "channel/message-2",
        ])
        self.assertEqual(storage.scheduler.active_count, 0)
        self.assertEqual(storage.scheduler.pending_count, 0)
        await uploader.close()

    async def test_transient_failure_does_not_change_reference_part_order(self):
        storage = _Storage(delays={0: 0.03, 1: 0.0, 2: 0.01}, fail_once={1})
        uploader, _, _ = self.make_uploader(
            size=12, chunk=4, ready={0, 1, 2}, storage=storage,
        )
        self.assertEqual(await uploader.submit_ready_parts(), 3)
        self.assertTrue(await _drain(uploader))
        self.assertEqual(storage.attempts[1], 2)
        self.assertEqual(uploader.ordered_references(), [
            "channel/message-1", "channel/message-2", "channel/message-3",
        ])
        self.assertEqual(set(uploader.references), {0, 1, 2})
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

    async def test_concurrent_dispatch_calls_do_not_duplicate_ready_parts(self):
        uploader, _, _ = self.make_uploader(
            size=24, chunk=4, ready={0, 2, 5},
        )
        submitted = await asyncio.gather(
            uploader.submit_ready_parts(),
            uploader.submit_ready_parts(),
        )
        self.assertEqual(sum(submitted), 3)
        self.assertEqual(uploader.submitted, {0, 2, 5})
        self.assertEqual(set(uploader._tasks), {0, 2, 5})

        # The first dispatch proves non-adjacent readiness; make the remaining
        # parts ready before asking the helper to drain the complete file.
        uploader.reader.handle.ready.update(range(6))
        self.assertTrue(await _drain(uploader))
        self.assertEqual(len(uploader.ordered_references()), 6)
        await uploader.close()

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

    async def test_terminal_upload_failure_releases_submitted_marker_and_task(self):
        class FailingStorage(_Storage):
            async def upload_part(self, payload_factory, filename, progress, *, producer=None):
                await payload_factory()
                raise RuntimeError("permanent upload failure")

        storage = FailingStorage()
        uploader, _, _ = self.make_uploader(size=4, chunk=4, ready={0}, storage=storage)
        await uploader.submit_ready_parts()
        await asyncio.sleep(0)
        with self.assertRaisesRegex(RuntimeError, "permanent upload failure"):
            await uploader.collect_completed()
        self.assertFalse(uploader._tasks)
        self.assertEqual(uploader.submitted, set())
        self.assertFalse(uploader.complete)
        await uploader.close()

    async def test_terminal_upload_failure_releases_submitted_marker_and_task(self):
        class FailingStorage(_Storage):
            async def upload_part(self, payload_factory, filename, progress, *, producer=None):
                await payload_factory()
                raise RuntimeError("permanent upload failure")

        storage = FailingStorage()
        uploader, _, _ = self.make_uploader(size=4, chunk=4, ready={0}, storage=storage)
        await uploader.submit_ready_parts()
        await asyncio.sleep(0)
        with self.assertRaisesRegex(RuntimeError, "permanent upload failure"):
            await uploader.collect_completed()
        self.assertFalse(uploader._tasks)
        self.assertEqual(uploader.submitted, set())
        self.assertFalse(uploader.complete)
        await uploader.close()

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
