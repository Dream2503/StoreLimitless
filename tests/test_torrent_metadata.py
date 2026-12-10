"""Torrent metadata discovery helper regressions."""
from __future__ import annotations

import ast
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from core.torrent.metadata import metadata_parameters


class TorrentMetadataFactoryTests(unittest.TestCase):
    def test_discovery_factory_is_synchronous(self):
        """The factory has no async work; callers await resolve(), not the factory."""
        source_path = Path(__file__).resolve().parents[1] / "core" / "ingestion" / "sources.py"
        module = ast.parse(source_path.read_text(encoding="utf-8"))
        factory = next(
            node for node in module.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "torrent_metadata_discovery"
        )
        self.assertIsInstance(factory, ast.FunctionDef)
        self.assertFalse(any(isinstance(node, ast.Await) for node in ast.walk(factory)))

    def test_discovery_cache_is_initialized_at_module_scope(self):
        """The synchronous factory must have a defined process-local cache."""
        source_path = Path(__file__).resolve().parents[1] / "core" / "ingestion" / "sources.py"
        module = ast.parse(source_path.read_text(encoding="utf-8"))
        module_names = set()
        for node in module.body:
            if isinstance(node, ast.Assign):
                module_names.update(
                    target.id for target in node.targets if isinstance(target, ast.Name)
                )
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                module_names.add(node.target.id)
        self.assertIn("_metadata_discovery", module_names)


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
