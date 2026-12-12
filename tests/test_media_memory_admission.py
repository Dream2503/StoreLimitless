"""Regression tests for Resource Manager admission on media and metadata paths."""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

# Test-local placeholders prevent this module from initializing PostgreSQL.
_test_connection = ModuleType("backend.database.connection")
_test_connection.POOL = object()
_test_connection.UserDict = dict
_test_connection.DirectoryDict = dict
_test_connection.FileDict = dict

# Production credentials/configuration are intentionally local-only. Keep this
# test isolated with the same harmless placeholders used by transfer tests.
_test_env = ModuleType("core.utils.env")
_test_env.DATABASE_URL = ""
_test_env.GOOGLE_API_KEY = ""
_test_env.DISCORD_TOKEN = ""
_test_env.DISCORD_FILE_DUMP_IDS = ()
_MISSING = object()
_previous_modules = {
    name: sys.modules.get(name, _MISSING)
    for name in ("core.utils.env", "backend.database.connection")
}
sys.modules["core.utils.env"] = _test_env
sys.modules["backend.database.connection"] = _test_connection
try:
    from core.resources.manager import MemoryResourceManager, ResourceManagerConfig
finally:
    for _name, _module in _previous_modules.items():
        if _module is _MISSING:
            sys.modules.pop(_name, None)
        else:
            sys.modules[_name] = _module

import importlib
import importlib.util


def _import_with_test_stubs(module_name: str):
    with patch.dict(sys.modules, {
        "core.utils.env": _test_env,
        "backend.database.connection": _test_connection,
    }):
        return importlib.import_module(module_name)


_media_spec = importlib.util.spec_from_file_location(
    "core.media_process",
    Path(__file__).resolve().parents[1] / "core" / "media_process.py",
)
media_process = sys.modules.get("core.media_process")
if media_process is None:
    media_process = importlib.util.module_from_spec(_media_spec)
    sys.modules["core.media_process"] = media_process
    _media_spec.loader.exec_module(media_process)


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
        space_estimate = _import_with_test_stubs("core.ingestion.space_estimate")

        async def fake_to_thread(function, *args, **kwargs):
            if getattr(function, "__name__", "") == "validate_public_url":
                return None
            active = [item for item in media_process.resource_manager._reservations.values()
                      if item.state.value == "RESERVED" and item.category == "youtube_size_metadata"]
            self.assertEqual(sum(item.reserved_bytes for item in active), 48 * MIB)
            return 123456

        with (
            patch.object(media_process, "resource_manager", manager),
            patch.object(space_estimate, "run_blocking_drained", side_effect=fake_to_thread),
        ):
            value = await space_estimate.estimate_link_space(
                "https://www.youtube.com/watch?v=abcdefghijk", "user", None, None
            )
        self.assertEqual(value, 123456)
        self.assertEqual(manager.reserved_bytes, 0)

    async def test_playlist_preview_reserves_before_yt_dlp_runs(self):
        manager = make_manager()
        youtube_playlist = _import_with_test_stubs("core.ingestion.youtube_playlist")

        async def fake_to_thread(function, *args, **kwargs):
            active = [item for item in media_process.resource_manager._reservations.values()
                      if item.state.value == "RESERVED" and item.category == "youtube_playlist_metadata"]
            self.assertEqual(sum(item.reserved_bytes for item in active), 64 * MIB)
            return {"name": "playlist", "files": [{"index": 0}]}

        with (
            patch.object(media_process, "resource_manager", manager),
            patch.object(youtube_playlist, "run_blocking_drained", side_effect=fake_to_thread),
        ):
            value = await youtube_playlist.preview_youtube_playlist(
                "https://www.youtube.com/playlist?list=abcdefghijk", "user"
            )
        self.assertEqual(value["name"], "playlist")
        self.assertEqual(manager.reserved_bytes, 0)

    async def test_remote_ffprobe_uses_shared_supervisor(self):
        manager = make_manager()
        from core import metadata_probe
        observed = {}

        async def fake_probe(reader, name, mime, timeout):
            active = [
                item for item in media_process.resource_manager._reservations.values()
                if item.state.value == "RESERVED"
            ]
            observed["media_active"] = media_process.media_metrics()["media_active_operations"]
            observed["reservation_bytes"] = sum(item.reserved_bytes for item in active)
            return 12.5, 1920, 1080, "mocked ffprobe"

        with (
            patch.object(media_process, "resource_manager", manager),
            patch.object(metadata_probe, "_probe_remote_metadata_impl", side_effect=fake_probe),
        ):
            result = await metadata_probe.probe_remote_metadata(
                object(), "video.mp4", "video/mp4"
            )
        self.assertEqual(result, (12.5, 1920, 1080, "mocked ffprobe"))
        # The mocked inner implementation bypasses process admission. The
        # dedicated media_operation tests cover the reservation boundary.
        self.assertEqual(manager.reserved_bytes, 0)
        self.assertEqual(observed["media_active"], 0)
        self.assertEqual(observed["reservation_bytes"], 0)

    async def test_local_metadata_parser_reserves_ram_before_worker_thread(self):
        manager = make_manager()
        from core import file_metadata

        async def fake_to_thread(function, *args, **kwargs):
            self.assertEqual(manager.reserved_bytes, 32 * MIB)
            return "text description"

        with (
            patch.object(file_metadata, "resource_manager", manager),
            patch.object(media_process, "resource_manager", manager),
            patch.object(file_metadata, "run_blocking_drained", side_effect=fake_to_thread),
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
 
    async def test_media_admission_waits_for_shared_slot_and_ram(self):
        manager = make_manager()
        active = 0
        peak = 0
        entered = asyncio.Event()
        release = asyncio.Event()

        async def operation(name):
            nonlocal active, peak
            async with media_process.media_operation(category=name, reservation_bytes=MIB):
                active += 1
                peak = max(peak, active)
                entered.set()
                await release.wait()
                active -= 1

        with (
            patch.dict("os.environ", {"STORELIMITLESS_MEDIA_CONCURRENCY": "1"}),
            patch.object(media_process, "resource_manager", manager),
        ):
            first = asyncio.create_task(operation("media_one"))
            await entered.wait()
            second = asyncio.create_task(operation("media_two"))
            await asyncio.sleep(0.05)
            self.assertEqual(peak, 1)
            self.assertEqual(manager.reserved_bytes, MIB)
            release.set()
            await asyncio.gather(first, second)
        self.assertEqual(peak, 1)
        self.assertEqual(manager.reserved_bytes, 0)

    async def test_blocking_media_thread_is_drained_before_reservation_release(self):
        manager = make_manager()
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        finished = asyncio.Event()

        def worker():
            import time
            loop.call_soon_threadsafe(started.set)
            time.sleep(0.15)
            loop.call_soon_threadsafe(finished.set)

        async def run():
            async with media_process.media_operation(category="media_worker", reservation_bytes=MIB):
                await media_process.run_blocking_drained(worker)

        with patch.object(media_process, "resource_manager", manager):
            task = asyncio.create_task(run())
            await started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(finished.is_set())
        self.assertEqual(manager.reserved_bytes, 0)


if __name__ == "__main__":
    unittest.main()
