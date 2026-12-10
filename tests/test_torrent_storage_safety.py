"""Native libtorrent tests for selective-file staging and piece-boundary writes.

These tests use a local in-process torrent and inject verified pieces directly.
No tracker, peer, or public network is involved.
"""
from __future__ import annotations

import hashlib
import tempfile
import time
import unittest
from pathlib import Path

try:
    import libtorrent as lt
except ImportError:  # pragma: no cover - exercised by environments without the optional engine
    lt = None


@unittest.skipIf(lt is None, "python-libtorrent is not installed")
class TorrentSelectiveStorageTests(unittest.TestCase):
    def test_only_selected_file_is_wanted_and_boundary_data_stays_bounded(self):
        self.assertTrue(hasattr(lt, "file_prio_alert"))
        self.assertTrue(hasattr(lt, "options_t"))
        with tempfile.TemporaryDirectory(prefix="sl-lt-seed-") as seed_name, \
                tempfile.TemporaryDirectory(prefix="sl-lt-stage-") as stage_name:
            seed_root = Path(seed_name)
            stage_root = Path(stage_name)
            bundle = seed_root / "bundle"
            bundle.mkdir()
            payloads = {
                "a.bin": b"A" * 10_000,
                "b.bin": bytes((index % 251 for index in range(30_000))),
                "c.bin": b"C" * 10_000,
            }
            for name, payload in payloads.items():
                (bundle / name).write_bytes(payload)

            storage = lt.file_storage()
            for name, payload in payloads.items():
                storage.add_file(f"bundle/{name}", len(payload))
            piece_length = 16 * 1024
            creator = lt.create_torrent(storage, piece_length)
            all_payload = b"".join(payloads[name] for name in ("a.bin", "b.bin", "c.bin"))
            for piece in range((len(all_payload) + piece_length - 1) // piece_length):
                start = piece * piece_length
                data = all_payload[start:start + piece_length]
                creator.set_hash(piece, hashlib.sha1(data).digest())
            info = lt.torrent_info(lt.bencode(creator.generate()))
            files = info.files()
            index_by_name = {
                Path(str(files.file_path(index))).name: index
                for index in range(files.num_files())
            }
            selected_index = index_by_name["b.bin"]
            unselected_indices = [index_by_name["a.bin"], index_by_name["c.bin"]]
            selected_offset = int(files.file_offset(selected_index))
            selected_size = int(files.file_size(selected_index))
            first_piece = selected_offset // piece_length
            last_piece = (selected_offset + selected_size - 1) // piece_length

            session = lt.session({
                "listen_interfaces": "127.0.0.1:0",
                "enable_dht": False,
                "enable_lsd": False,
                "enable_upnp": False,
                "enable_natpmp": False,
            })
            session.apply_settings({"alert_mask": int(lt.alert.category_t.all_categories)})
            handle = None
            try:
                params = lt.add_torrent_params()
                params.ti = info
                params.save_path = str(stage_root)
                params.storage_mode = lt.storage_mode_t.storage_mode_sparse
                params.file_priorities = [
                    4 if index == selected_index else 0
                    for index in range(files.num_files())
                ]
                flags = lt.torrent_flags
                params.flags = (
                    params.flags | flags.paused | flags.default_dont_download
                ) & ~flags.auto_managed & ~flags.upload_mode
                handle = session.add_torrent(params)

                # Explicitly apply and await the asynchronous priority operation.
                handle.prioritize_files(list(params.file_priorities))
                deadline = time.monotonic() + 15
                saw_priority_alert = False
                while time.monotonic() < deadline:
                    for alert in session.pop_alerts():
                        if type(alert).__name__ == "file_prio_alert":
                            saw_priority_alert = True
                        elif type(alert).__name__ == "file_error_alert":
                            self.fail(f"Native storage error: {alert}")
                    current = list(map(int, handle.get_file_priorities()))
                    if current == list(params.file_priorities) and saw_priority_alert:
                        break
                    time.sleep(0.01)
                else:
                    self.fail("libtorrent did not confirm file-priority application")

                # A piece shared by selected and unselected files is still wanted.
                # Its unselected bytes must remain within the selected task's
                # two-boundary-piece staging allowance.
                pieces = list(range(first_piece, last_piece + 1))
                piece_priorities = list(map(int, handle.get_piece_priorities()))
                self.assertTrue(all(piece_priorities[index] > 0 for index in pieces))
                for index in range(len(piece_priorities)):
                    if index not in pieces:
                        self.assertEqual(piece_priorities[index], 0)

                # Piece priorities are the native backpressure control. They
                # must override the file-derived priorities so a slow CDN does
                # not let this handle request the entire selected file.
                self.assertTrue(callable(getattr(handle, "prioritize_pieces", None)))
                window_priorities = [0] * len(piece_priorities)
                window_priorities[pieces[0]] = 7
                handle.prioritize_pieces(window_priorities)
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if list(map(int, handle.get_piece_priorities())) == window_priorities:
                        break
                    time.sleep(0.01)
                self.assertEqual(
                    list(map(int, handle.get_piece_priorities())),
                    window_priorities,
                    "libtorrent must apply bounded per-piece priorities",
                )

                for piece in pieces:
                    start = piece * piece_length
                    end = min(start + piece_length, len(all_payload))
                    handle.add_piece(piece, all_payload[start:end], lt.torrent_handle.overwrite_existing)

                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    if all(handle.have_piece(piece) for piece in pieces):
                        break
                    for alert in session.pop_alerts():
                        if type(alert).__name__ in {"hash_failed_alert", "file_error_alert"}:
                            self.fail(f"Native piece write failed: {alert}")
                    time.sleep(0.01)
                else:
                    self.fail("Native engine did not finish the selected file's pieces")

                handle.flush_cache()
                deadline = time.monotonic() + 15
                flushed = False
                while time.monotonic() < deadline:
                    for alert in session.pop_alerts():
                        if type(alert).__name__ == "cache_flushed_alert":
                            flushed = True
                        elif type(alert).__name__ == "file_error_alert":
                            self.fail(f"Native cache flush failed: {alert}")
                    if flushed:
                        break
                    time.sleep(0.01)
                self.assertTrue(flushed, "Native cache flush was not acknowledged")
                # read_piece() is the safe progressive read path: request a
                # completed, hash-verified piece while the native handle is active
                # and validate the exact buffer returned by read_piece_alert.
                for piece in pieces:
                    handle.read_piece(piece)
                pending_pieces = set(pieces)
                piece_buffers = {}
                deadline = time.monotonic() + 15
                while pending_pieces and time.monotonic() < deadline:
                    for alert in session.pop_alerts():
                        if type(alert).__name__ == "read_piece_alert":
                            piece = int(alert.piece)
                            if piece in pending_pieces:
                                error = getattr(alert, "error", None)
                                value = getattr(error, "value", None)
                                value = value() if callable(value) else value
                                if value is not None and int(value) != 0:
                                    message = getattr(error, "message", None)
                                    message = message() if callable(message) else str(error)
                                    self.fail(f"Native progressive piece read failed: {message} (code={value})")
                                elif value is None and error is not None:
                                    message = getattr(error, "message", None)
                                    message = message() if callable(message) else str(error)
                                    if str(message).strip().lower() not in {"success", "success: 0"} and bool(error):
                                        self.fail(f"Native progressive piece read failed: {message}")
                                piece_buffers[piece] = bytes(alert.buffer)[:int(alert.size)]
                                pending_pieces.remove(piece)
                        elif type(alert).__name__ in {"hash_failed_alert", "file_error_alert"}:
                            self.fail(f"Native progressive piece read failed: {alert}")
                    if pending_pieces:
                        time.sleep(0.01)
                self.assertFalse(pending_pieces, f"read_piece_alert missing for pieces {sorted(pending_pieces)}")
                for piece, data in piece_buffers.items():
                    piece_start = piece * piece_length
                    selected_start = max(piece_start, selected_offset)
                    selected_end = min(piece_start + piece_length, selected_offset + selected_size)
                    if selected_end > selected_start:
                        source_start = selected_start - piece_start
                        source_end = selected_end - piece_start
                        self.assertLessEqual(source_end, len(data))
                        self.assertEqual(
                            data[source_start:source_end],
                            all_payload[selected_start:selected_end],
                        )

                progress = list(map(int, handle.file_progress(1)))
                self.assertEqual(progress[selected_index], selected_size)
                for index in unselected_indices:
                    # Boundary-piece bytes may be represented by libtorrent's
                    # part-file, but unselected files must not become full files.
                    self.assertLessEqual(progress[index], piece_length)

                allocated = sum(
                    getattr(path.stat(), "st_blocks", (path.stat().st_size + 511) // 512) * 512
                    for path in stage_root.rglob("*")
                    if path.is_file() and not path.is_symlink()
                )
                allowance = selected_size + 2 * piece_length + 64 * 1024
                self.assertLessEqual(
                    allocated, allowance,
                    "Selected-file download wrote beyond its file plus two boundary pieces",
                )
                # Completion path: disable the selected file, wait for the
                # asynchronous priority acknowledgement, flush, and detach the
                # handle while retaining the completed file for the uploader.
                handle.pause()
                session.pop_alerts()
                disabled_priorities = [0] * files.num_files()
                handle.prioritize_files(disabled_priorities)
                deadline = time.monotonic() + 15
                saw_disabled_alert = False
                while time.monotonic() < deadline:
                    for alert in session.pop_alerts():
                        if type(alert).__name__ == "file_prio_alert":
                            saw_disabled_alert = True
                        elif type(alert).__name__ == "file_error_alert":
                            self.fail(f"Native priority shutdown failed: {alert}")
                    if (saw_disabled_alert
                            and list(map(int, handle.get_file_priorities())) == disabled_priorities):
                        break
                    time.sleep(0.01)
                else:
                    self.fail("libtorrent did not confirm priority shutdown")
                handle.flush_cache()
                deadline = time.monotonic() + 15
                flushed = False
                while time.monotonic() < deadline:
                    for alert in session.pop_alerts():
                        if type(alert).__name__ == "cache_flushed_alert":
                            flushed = True
                        elif type(alert).__name__ == "file_error_alert":
                            self.fail(f"Native completion flush failed: {alert}")
                    if flushed:
                        break
                    time.sleep(0.01)
                self.assertTrue(flushed)
                session.remove_torrent(handle)
                deadline = time.monotonic() + 15
                while (any(candidate == handle for candidate in session.get_torrents())
                       and time.monotonic() < deadline):
                    time.sleep(0.01)
                self.assertFalse(
                    any(candidate == handle for candidate in session.get_torrents()),
                    "Completed native handle was not detached",
                )
                completed_path = stage_root / str(files.file_path(selected_index))
                self.assertTrue(completed_path.is_file(), "Completed selected file was not staged")
                self.assertEqual(completed_path.stat().st_size, selected_size)
                handle = None
            finally:
                if handle is not None:
                    session.remove_torrent(handle, lt.options_t.delete_files)
                    deadline = time.monotonic() + 15
                    deleted = False
                    while time.monotonic() < deadline:
                        for alert in session.pop_alerts():
                            if type(alert).__name__ == "torrent_deleted_alert":
                                deleted = True
                        if deleted:
                            break
                        time.sleep(0.01)
                    self.assertTrue(deleted, "Native torrent storage did not finish deletion")

    def test_parallel_file_sessions_isolate_same_torrent_priorities_and_storage(self):
        """The same info-hash can run in separate sessions with isolated file priorities and roots."""
        self.assertTrue(callable(getattr(lt, "session", None)))
        self.assertTrue(hasattr(lt, "options_t"))
        with tempfile.TemporaryDirectory(prefix="sl-lt-parallel-seed-") as seed_name, \
                tempfile.TemporaryDirectory(prefix="sl-lt-parallel-a-") as stage_a_name, \
                tempfile.TemporaryDirectory(prefix="sl-lt-parallel-b-") as stage_b_name:
            seed_root = Path(seed_name)
            stage_a = Path(stage_a_name)
            stage_b = Path(stage_b_name)
            bundle = seed_root / "bundle"
            bundle.mkdir()
            payloads = {
                "a.bin": bytes((index % 241 for index in range(12_000))),
                "b.bin": bytes((index % 239 for index in range(12_000))),
            }
            for name, payload in payloads.items():
                (bundle / name).write_bytes(payload)

            storage = lt.file_storage()
            for name, payload in payloads.items():
                storage.add_file(f"bundle/{name}", len(payload))
            piece_length = 16 * 1024
            all_payload = payloads["a.bin"] + payloads["b.bin"]
            creator = lt.create_torrent(storage, piece_length, lt.create_torrent.v1_only)
            for piece in range((len(all_payload) + piece_length - 1) // piece_length):
                start = piece * piece_length
                creator.set_hash(piece, hashlib.sha1(all_payload[start:start + piece_length]).digest())
            info = lt.torrent_info(lt.bencode(creator.generate()))
            files = info.files()
            self.assertEqual(files.num_files(), 2, "v1-only fixture must retain shared-piece file boundaries")
            self.assertEqual(int(files.file_offset(0)), 0)
            self.assertEqual(int(files.file_offset(1)), len(payloads["a.bin"]))

            def make_session(root, selected_index):
                session = lt.session({
                    "listen_interfaces": "127.0.0.1:0",
                    "enable_dht": False,
                    "enable_lsd": False,
                    "enable_upnp": False,
                    "enable_natpmp": False,
                })
                session.apply_settings({"alert_mask": int(lt.alert.category_t.all_categories)})
                params = lt.add_torrent_params()
                params.ti = info
                params.save_path = str(root)
                params.storage_mode = lt.storage_mode_t.storage_mode_sparse
                priorities = [4 if index == selected_index else 0 for index in range(files.num_files())]
                params.file_priorities = priorities
                flags = lt.torrent_flags
                params.flags = (
                    params.flags | flags.paused | flags.default_dont_download
                ) & ~flags.auto_managed & ~flags.upload_mode
                handle = session.add_torrent(params)
                deadline = time.monotonic() + 15
                actual_priorities = list(map(int, handle.get_file_priorities()))
                if actual_priorities != priorities:
                    session.pop_alerts()
                    handle.prioritize_files(priorities)
                    saw_priority = False
                    while time.monotonic() < deadline:
                        for alert in session.pop_alerts():
                            alert_name = type(alert).__name__
                            if alert_name == "file_prio_alert":
                                saw_priority = True
                            elif alert_name == "file_error_alert":
                                self.fail(f"Isolated session priority failed: {alert}")
                        actual_priorities = list(map(int, handle.get_file_priorities()))
                        if saw_priority and actual_priorities == priorities:
                            break
                        time.sleep(0.01)
                if actual_priorities != priorities:
                    self.fail(
                        f"Isolated session priorities differ: actual={actual_priorities}, expected={priorities}"
                    )
                return session, handle, priorities

            session_a = handle_a = session_b = handle_b = None
            try:
                # Both sessions own the same info-hash simultaneously, but their
                # native handles and storage paths are independent.
                session_a, handle_a, priorities_a = make_session(stage_a, 0)
                session_b, handle_b, priorities_b = make_session(stage_b, 1)
                self.assertNotEqual(id(session_a), id(session_b))
                self.assertEqual(priorities_a, [4, 0])
                self.assertEqual(priorities_b, [0, 4])

                piece_priorities_a = list(map(int, handle_a.get_piece_priorities()))
                piece_priorities_b = list(map(int, handle_b.get_piece_priorities()))
                # Piece zero contains the end of A and the beginning of B.
                # Each session wants it for its own selected file.
                self.assertGreater(piece_priorities_a[0], 0)
                self.assertGreater(piece_priorities_b[0], 0)
                self.assertEqual(piece_priorities_a[1], 0)
                self.assertGreater(piece_priorities_b[1], 0)

                handle_a.add_piece(0, all_payload[:piece_length], lt.torrent_handle.overwrite_existing)
                handle_b.add_piece(0, all_payload[:piece_length], lt.torrent_handle.overwrite_existing)
                handle_b.add_piece(1, all_payload[piece_length:], lt.torrent_handle.overwrite_existing)
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    if handle_a.have_piece(0) and handle_b.have_piece(0) and handle_b.have_piece(1):
                        break
                    time.sleep(0.01)
                else:
                    self.fail("Independent sessions did not finish their selected file pieces")

                handle_a.flush_cache()
                handle_b.flush_cache()
                flushed = {id(session_a): False, id(session_b): False}
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline and not all(flushed.values()):
                    for session in (session_a, session_b):
                        for alert in session.pop_alerts():
                            if type(alert).__name__ == "cache_flushed_alert":
                                flushed[id(session)] = True
                            elif type(alert).__name__ == "file_error_alert":
                                self.fail(f"Isolated session flush failed: {alert}")
                    time.sleep(0.01)
                self.assertTrue(all(flushed.values()))

                file_a = stage_a / str(files.file_path(0))
                file_b = stage_b / str(files.file_path(1))
                self.assertTrue(file_a.is_file())
                self.assertTrue(file_b.is_file())
                self.assertEqual(file_a.read_bytes(), payloads["a.bin"])
                self.assertEqual(file_b.read_bytes(), payloads["b.bin"])

                progress_a = list(map(int, handle_a.file_progress(1)))
                progress_b = list(map(int, handle_b.file_progress(1)))
                self.assertEqual(progress_a[0], len(payloads["a.bin"]))
                self.assertLessEqual(progress_a[1], piece_length)
                self.assertLessEqual(progress_b[0], piece_length)
                self.assertEqual(progress_b[1], len(payloads["b.bin"]))

                for root, selected_size in (
                    (stage_a, len(payloads["a.bin"])),
                    (stage_b, len(payloads["b.bin"])),
                ):
                    allocated = sum(
                        getattr(path.stat(), "st_blocks", (path.stat().st_size + 511) // 512) * 512
                        for path in root.rglob("*")
                        if path.is_file() and not path.is_symlink()
                    )
                    self.assertLessEqual(
                        allocated, selected_size + 2 * piece_length + 64 * 1024,
                        "Per-file native storage exceeded its file plus two-piece reservation",
                    )

                # Cancelling/removing A must not detach B's handle or delete B's
                # independently staged file, even though they share piece zero.
                session_a.remove_torrent(handle_a, lt.options_t.delete_files)
                deadline = time.monotonic() + 15
                deleted = False
                while time.monotonic() < deadline:
                    for alert in session_a.pop_alerts():
                        if type(alert).__name__ == "torrent_deleted_alert":
                            deleted = True
                    if deleted:
                        break
                    time.sleep(0.01)
                self.assertTrue(deleted, "Cancelled file A native storage was not deleted")
                self.assertFalse(file_a.exists())
                self.assertTrue(file_b.is_file())
                self.assertEqual(file_b.read_bytes(), payloads["b.bin"])
                self.assertTrue(handle_b.have_piece(1))
                self.assertEqual(
                    len([candidate for candidate in session_b.get_torrents() if candidate == handle_b]),
                    1,
                )
            finally:
                for session, handle in ((session_a, handle_a), (session_b, handle_b)):
                    if session is None:
                        continue
                    session.pause()
                    if handle is not None and any(candidate == handle for candidate in session.get_torrents()):
                        session.remove_torrent(handle, lt.options_t.delete_files)
                        deadline = time.monotonic() + 15
                        while any(candidate == handle for candidate in session.get_torrents()) and time.monotonic() < deadline:
                            for _ in session.pop_alerts():
                                pass
                            time.sleep(0.01)


    def test_cancellation_after_partial_piece_disables_priorities_and_deletes_storage(self):
        self.assertTrue(hasattr(lt, "file_prio_alert"))
        with tempfile.TemporaryDirectory(prefix="sl-lt-cancel-seed-") as seed_name, tempfile.TemporaryDirectory(prefix="sl-lt-cancel-stage-") as stage_name:
            seed_root = Path(seed_name)
            stage_root = Path(stage_name)
            bundle = seed_root / "bundle"
            bundle.mkdir()
            payloads = {
                "a.bin": b"A" * 10_000,
                "b.bin": bytes((index % 239 for index in range(30_000))),
                "c.bin": b"C" * 10_000,
            }
            for name, payload in payloads.items():
                (bundle / name).write_bytes(payload)
            storage = lt.file_storage()
            for name, payload in payloads.items():
                storage.add_file(f"bundle/{name}", len(payload))
            piece_length = 16 * 1024
            creator = lt.create_torrent(storage, piece_length)
            all_payload = b"".join(payloads[name] for name in ("a.bin", "b.bin", "c.bin"))
            for piece in range((len(all_payload) + piece_length - 1) // piece_length):
                start = piece * piece_length
                creator.set_hash(piece, hashlib.sha1(all_payload[start:start + piece_length]).digest())
            info = lt.torrent_info(lt.bencode(creator.generate()))
            files = info.files()
            selected_index = next(
                index for index in range(files.num_files())
                if Path(str(files.file_path(index))).name == "b.bin"
            )
            selected_offset = int(files.file_offset(selected_index))
            session = lt.session({
                "listen_interfaces": "127.0.0.1:0",
                "enable_dht": False,
                "enable_lsd": False,
                "enable_upnp": False,
                "enable_natpmp": False,
            })
            session.apply_settings({"alert_mask": int(lt.alert.category_t.all_categories)})
            handle = None
            try:
                params = lt.add_torrent_params()
                params.ti = info
                params.save_path = str(stage_root)
                params.storage_mode = lt.storage_mode_t.storage_mode_sparse
                priorities = [4 if index == selected_index else 0 for index in range(files.num_files())]
                params.file_priorities = priorities
                flags = lt.torrent_flags
                params.flags = (
                    params.flags | flags.paused | flags.default_dont_download
                ) & ~flags.auto_managed & ~flags.upload_mode
                handle = session.add_torrent(params)
                session.pop_alerts()
                handle.prioritize_files(priorities)
                deadline = time.monotonic() + 15
                saw_priority_alert = False
                while time.monotonic() < deadline:
                    for alert in session.pop_alerts():
                        if type(alert).__name__ == "file_prio_alert":
                            saw_priority_alert = True
                        elif type(alert).__name__ == "file_error_alert":
                            self.fail(f"Native priority setup failed: {alert}")
                    if saw_priority_alert and list(map(int, handle.get_file_priorities())) == priorities:
                        break
                    time.sleep(0.01)
                else:
                    self.fail("libtorrent did not confirm selected-file priority")

                # Inject only the first required piece, leaving a partial
                # selected-file download active when cancellation is requested.
                first_piece = selected_offset // piece_length
                start = first_piece * piece_length
                end = min(start + piece_length, len(all_payload))
                handle.resume()
                handle.add_piece(first_piece, all_payload[start:end], lt.torrent_handle.overwrite_existing)
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline and not handle.have_piece(first_piece):
                    for alert in session.pop_alerts():
                        if type(alert).__name__ in {"hash_failed_alert", "file_error_alert"}:
                            self.fail(f"Native partial piece write failed: {alert}")
                    time.sleep(0.01)
                self.assertTrue(handle.have_piece(first_piece), "Partial selected piece was not written")

                # Mirror the production cancellation order: pause, disable all
                # priorities, await acknowledgement, flush, then delete storage.
                handle.pause()
                session.pop_alerts()
                handle.prioritize_files([0] * files.num_files())
                deadline = time.monotonic() + 15
                saw_disabled_alert = False
                while time.monotonic() < deadline:
                    for alert in session.pop_alerts():
                        if type(alert).__name__ == "file_prio_alert":
                            saw_disabled_alert = True
                        elif type(alert).__name__ == "file_error_alert":
                            self.fail(f"Native cancellation priority reset failed: {alert}")
                    if (saw_disabled_alert
                            and list(map(int, handle.get_file_priorities())) == [0] * files.num_files()):
                        break
                    time.sleep(0.01)
                else:
                    self.fail("libtorrent did not confirm cancellation priority reset")
                handle.flush_cache()
                deadline = time.monotonic() + 15
                flushed = False
                while time.monotonic() < deadline:
                    for alert in session.pop_alerts():
                        if type(alert).__name__ == "cache_flushed_alert":
                            flushed = True
                        elif type(alert).__name__ == "file_error_alert":
                            self.fail(f"Native cancellation flush failed: {alert}")
                    if flushed:
                        break
                    time.sleep(0.01)
                self.assertTrue(flushed, "Native cancellation flush was not acknowledged")
                session.remove_torrent(handle, lt.options_t.delete_files)
                deadline = time.monotonic() + 15
                deleted = False
                while time.monotonic() < deadline:
                    for alert in session.pop_alerts():
                        if type(alert).__name__ == "torrent_deleted_alert":
                            deleted = True
                        elif type(alert).__name__ == "torrent_delete_failed_alert":
                            self.fail(f"Native cancellation storage deletion failed: {alert}")
                    if deleted:
                        break
                    time.sleep(0.01)
                self.assertTrue(deleted, "Cancelled native storage was not deleted")
                self.assertFalse(
                    any(candidate == handle for candidate in session.get_torrents()),
                    "Cancelled native handle remained in the session",
                )
                handle = None
                self.assertEqual(list(stage_root.iterdir()), [])
            finally:
                if handle is not None:
                    session.remove_torrent(handle, lt.options_t.delete_files)
                    deadline = time.monotonic() + 15
                    deleted = False
                    while time.monotonic() < deadline:
                        for alert in session.pop_alerts():
                            if type(alert).__name__ == "torrent_deleted_alert":
                                deleted = True
                        if deleted:
                            break
                        time.sleep(0.01)
                    self.assertTrue(deleted, "Cancelled native storage did not finish deletion")


if __name__ == "__main__":
    unittest.main()
