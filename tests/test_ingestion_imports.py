"""Regression tests for ingestion module imports used during API startup."""
from __future__ import annotations

import importlib
import sys
import unittest
from types import ModuleType
from unittest.mock import patch


class IngestionImportRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # env.py is intentionally local-only; these imports need placeholders,
        # not production credentials or a configured database.
        env = ModuleType("core.utils.env")
        env.DISCORD_TOKEN = ""
        env.DISCORD_FILE_DUMP_IDS = ()
        env.DATABASE_URL = ""
        connection = ModuleType("backend.database.connection")
        connection.POOL = object()
        connection.UserDict = dict
        connection.DirectoryDict = dict
        connection.FileDict = dict
        cls._env_patch = patch.dict(
            sys.modules,
            {
                "core.utils.env": env,
                "backend.database.connection": connection,
            },
        )
        cls._env_patch.start()

    @classmethod
    def tearDownClass(cls):
        cls._env_patch.stop()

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
