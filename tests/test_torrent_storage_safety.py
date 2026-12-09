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


if __name__ == "__main__":
    unittest.main()
