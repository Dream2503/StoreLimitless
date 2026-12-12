"""Regression tests for Resource Manager admission on media and metadata paths."""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

# Production credentials/configuration are intentionally local-only. Keep this
# test isolated with the same harmless placeholders used by transfer tests.
_test_env = ModuleType("core.utils.env")
_test_env.DATABASE_URL = ""
_test_env.GOOGLE_API_KEY = ""
_test_env.DISCORD_TOKEN = ""
_test_env.DISCORD_FILE_DUMP_IDS = ()
_test_connection = ModuleType("backend.database.connection")
_test_connection.POOL = object()
_test_connection.UserDict = dict
_test_connection.DirectoryDict = dict
_test_connection.FileDict = dict
_env_patch = patch.dict(sys.modules, {
    "core.utils.env": _test_env,
    "backend.database.connection": _test_connection,
})
_env_patch.start()
from core.resources.manager import MemoryResourceManager, ResourceManagerConfig

MIB = 1024 * 1024


def make_manager() -> MemoryResourceManager:
    config = ResourceManagerConfig(
        budget_bytes=512 * MIB,
        emergency_headroom_bytes=256 * MIB,
        minimum_available_bytes=64 * MIB,
        elevated_available_bytes=512 * MIB,
        high_available_bytes=320 * MIB,
        critical_available_bytes=192 * MIB,
        elevated_process_rss_bytes=384 * MIB,
        high_process_rss_bytes=448 * MIB,
        critical_process_rss_bytes=512 * MIB,
    )
    environment = {
        "system_available_bytes": 2 * 1024**3,
        "cgroup_available_bytes": None,
        "effective_available_bytes": 2 * 1024**3,
        "process_rss_bytes": 24 * MIB,
        "system_total_bytes": 4 * 1024**3,
    }
    return MemoryResourceManager(config, memory_reader=lambda: environment.copy())


class MediaMemoryAdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def test_youtube_size_probe_reserves_before_yt_dlp_runs(self):
        manager = make_manager()
        from core.ingestion import space_estimate

        async def fake_to_thread(function, *args, **kwargs):
            if getattr(function, "__name__", "") == "validate_public_url":
                return None
            self.assertEqual(manager.reserved_bytes, 48 * MIB)
            self.assertEqual(space_estimate.resource_manager, manager)
            return 123456

        with (
            patch.object(space_estimate, "resource_manager", manager),
            patch.object(space_estimate, "to_thread", side_effect=fake_to_thread),
        ):
            value = await space_estimate.estimate_link_space(
                "https://www.youtube.com/watch?v=abcdefghijk", "user", None, None
            )
        self.assertEqual(value, 123456)
        self.assertEqual(manager.reserved_bytes, 0)

    async def test_playlist_preview_reserves_before_yt_dlp_runs(self):
        manager = make_manager()
        from core.ingestion import youtube_playlist

        async def fake_to_thread(function, *args, **kwargs):
            self.assertEqual(manager.reserved_bytes, 64 * MIB)
            return {"name": "playlist", "files": [{"index": 0}]}

        with (
            patch.object(youtube_playlist, "resource_manager", manager),
            patch.object(youtube_playlist, "to_thread", side_effect=fake_to_thread),
        ):
            value = await youtube_playlist.preview_youtube_playlist(
                "https://www.youtube.com/playlist?list=abcdefghijk", "user"
            )
        self.assertEqual(value["name"], "playlist")
        self.assertEqual(manager.reserved_bytes, 0)

    async def test_remote_ffprobe_reservation_wraps_child_process_lifecycle(self):
        manager = make_manager()
        from core import metadata_probe

        async def fake_probe(reader, name, mime, timeout):
            self.assertEqual(manager.reserved_bytes, 64 * MIB)
            return 12.5, 1920, 1080, "mocked ffprobe"

        with (
            patch.object(metadata_probe, "resource_manager", manager),
            patch.object(metadata_probe, "_probe_remote_metadata_impl", side_effect=fake_probe),
        ):
            result = await metadata_probe.probe_remote_metadata(
                object(), "video.mp4", "video/mp4"
            )
        self.assertEqual(result, (12.5, 1920, 1080, "mocked ffprobe"))
        self.assertEqual(manager.reserved_bytes, 0)

    async def test_local_metadata_parser_reserves_ram_before_worker_thread(self):
        manager = make_manager()
        from core import file_metadata

        async def fake_to_thread(function, *args, **kwargs):
            self.assertEqual(manager.reserved_bytes, 32 * MIB)
            return "text description"

        with (
            patch.object(file_metadata, "resource_manager", manager),
            patch.object(file_metadata.asyncio, "to_thread", side_effect=fake_to_thread),
        ):
            value = await file_metadata.describe_local(
                Path("/nonexistent/test.txt"), "test.txt", "text/plain", 12
            )
        self.assertEqual(value, "text description")
        self.assertEqual(manager.reserved_bytes, 0)

    async def test_remote_metadata_parser_reserves_ram_and_releases(self):
        manager = make_manager()
        from core import file_metadata

        async def fake_impl(file, budget, *, diagnostic):
            self.assertEqual(manager.reserved_bytes, 40 * MIB)
            return "remote description"

        with (
            patch.object(file_metadata, "resource_manager", manager),
            patch.object(file_metadata, "_describe_remote_impl", side_effect=fake_impl),
        ):
            value = await file_metadata.describe_remote(
                object(), budget=32 * MIB
            )
        self.assertEqual(value, "remote description")
        self.assertEqual(manager.reserved_bytes, 0)


if __name__ == "__main__":
    unittest.main()
