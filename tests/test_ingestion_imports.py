"""Regression tests for ingestion module imports used during API startup."""
from __future__ import annotations

import asyncio
import importlib
import sys
import unittest
from datetime import datetime, timezone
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


    def test_file_bulk_lookup_normalizes_null_tags(self):
        from backend.database.models import file as file_module

        row = {
            "id": 17,
            "directory_id": 4,
            "name": "episode.mkv",
            "type": "video/x-matroska",
            "size": 1234,
            "description": None,
            "favorite": False,
            "tags": None,
            "resume_state": {},
            "modified_at": datetime.now(timezone.utc),
            "deleted_at": None,
            "username": "tester",
            "public_slug": "",
            "stored_links": ["channel/message"],
        }

        class FakeConnection:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def execute(self, *_args, **_kwargs):
                return self

            def fetchall(self):
                return [row.copy()]

            def commit(self):
                return None

        class FakePool:
            def connection(self):
                return FakeConnection()

        with patch.object(file_module, "POOL", FakePool()):
            result = asyncio.run(
                file_module.File.get_many_by_directory_names(
                    "tester", {4: {"episode.mkv"}}
                )
            )

        saved = result[(4, "episode.mkv")]
        self.assertEqual(saved.tags, [])
        self.assertEqual(saved.links, ["channel/message"])

    def test_torrent_directory_helper_is_exported(self):
        from core.ingestion.sources import ensure_torrent_directory

        self.assertTrue(callable(ensure_torrent_directory))


if __name__ == "__main__":
    unittest.main()
