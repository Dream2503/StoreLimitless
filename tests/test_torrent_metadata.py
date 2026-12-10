"""Torrent metadata discovery helper regressions."""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from core.torrent.metadata import metadata_parameters


class TorrentMetadataParameterTests(unittest.TestCase):
    def test_metadata_discovery_is_paused_and_payload_disabled(self):
        flags = SimpleNamespace(
            upload_mode=1,
            default_dont_download=2,
            auto_managed=4,
            paused=8,
        )
        class Engine:
            torrent_flags = flags

            @staticmethod
            def parse_magnet_uri(_link):
                return SimpleNamespace(flags=0, save_path="")

        with TemporaryDirectory() as directory:
            params = metadata_parameters(Engine, "magnet:?xt=urn:btih:test", Path(directory))
            self.assertEqual(params.save_path, str(Path(directory).resolve()))
            self.assertEqual(params.flags, flags.upload_mode | flags.default_dont_download)
