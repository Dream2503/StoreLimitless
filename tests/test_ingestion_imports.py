"""Regression tests for ingestion module imports used during API startup."""
from __future__ import annotations

import importlib
import unittest


class IngestionImportRegressionTests(unittest.TestCase):
    def test_directory_ingestion_modules_import(self):
        for module_name in (
            "core.ingestion.http_directory",
            "core.ingestion.http_directory_listing",
            "core.ingestion.youtube_playlist",
        ):
            with self.subTest(module=module_name):
                module = importlib.import_module(module_name)
                self.assertIsNotNone(module)

    def test_torrent_directory_helper_is_exported(self):
        from core.ingestion.sources import ensure_torrent_directory

        self.assertTrue(callable(ensure_torrent_directory))


if __name__ == "__main__":
    unittest.main()
