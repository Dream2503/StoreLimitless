"""Regression tests for byte-accurate torrent download progress."""
from __future__ import annotations

import unittest

from core.torrent.progress import selected_file_downloaded_bytes


class _ProgressHandle:
    def __init__(self, values):
        self.values = values
        self.flags = None

    def file_progress(self, flags=0):
        self.flags = flags
        return self.values


class TorrentProgressTests(unittest.TestCase):
    def test_uses_default_byte_granularity_including_partial_pieces(self):
        handle = _ProgressHandle([0, 1_572_864, 0])

        received = selected_file_downloaded_bytes(handle, 1, 2_000_000)

        self.assertEqual(received, 1_572_864)
        self.assertEqual(handle.flags, 0)

    def test_clamps_progress_to_selected_file_size(self):
        handle = _ProgressHandle([0, 2_500_000])

        self.assertEqual(selected_file_downloaded_bytes(handle, 1, 2_000_000), 2_000_000)

    def test_rejects_missing_file_progress_entry(self):
        handle = _ProgressHandle([100])

        with self.assertRaisesRegex(RuntimeError, "no progress entry"):
            selected_file_downloaded_bytes(handle, 2, 1_000)


if __name__ == "__main__":
    unittest.main()
