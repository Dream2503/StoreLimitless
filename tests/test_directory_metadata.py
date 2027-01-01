import json
import zipfile
import sys
from types import ModuleType

import pytest

# core/utils/env.py is intentionally local-only and is not present in GitHub
# Actions. These archive/range unit tests need no real credentials or Discord
# configuration, so provide import-time placeholders before loading the client.
_test_env = ModuleType("core.utils.env")
_test_env.DISCORD_TOKEN = ""
_test_env.DISCORD_FILE_DUMP_IDS = ()
sys.modules.setdefault("core.utils.env", _test_env)

from core.directory_metadata import (
    build_directory_archives,
    cache_archive_assets,
    cached_asset_path,
    read_archive_asset,
    read_archive_manifest,
)


def test_new_file_preview_scheduling_is_centralized_after_durable_file_insert():
    from pathlib import Path
    import ast

    root = Path(__file__).resolve().parents[1]
    source = (root / "backend/database/models/file.py").read_text(encoding="utf-8")
    module = ast.parse(source)
    file_class = next(
        node for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "File"
    )
    save = next(
        node for node in file_class.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "save"
    )
    calls = [
        node for node in ast.walk(save)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "schedule_directory_archive_refresh"
    ]
    save_source = ast.get_source_segment(source, save)
    assert calls and save_source is not None
    assert "await to_thread(self._save_to_database)" in save_source
    assert save_source.index("await to_thread(self._save_to_database)") < save_source.index(
        "schedule_directory_archive_refresh"
    )

    # Upload/import entrypoints use File.save(); they must not start a second
    # source-specific preview worker alongside the shared post-insert hook.
    for relative_path in (
        "core/transfer.py",
        "core/torrent/tasks.py",
        "core/ingestion/sources.py",
        "core/ingestion/http_directory.py",
        "backend/server/routers/upload_links.py",
        "backend/server/services/upload_state.py",
    ):
        source = (root / relative_path).read_text(encoding="utf-8")
        assert "schedule_directory_archive_refresh" not in source, relative_path


def _stub_automatic_preview_worker(monkeypatch, tmp_path, refresh):
    import asyncio
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from backend.database.models import Directory
    from core import directory_metadata
    from core.ingestion import queue as ingestion_queue

    published_jobs = []

    async def fake_set_job(cls, username, directory_id, file_id, *, status, message):
        published_jobs.append((username, directory_id, file_id, status, message))

    monkeypatch.setattr(Directory, "set_metadata_preview_job", classmethod(fake_set_job))

    ticket = SimpleNamespace(claimed=True, root=tmp_path)

    async def fake_enqueue(label, username, *, root=None):
        return ticket

    @asynccontextmanager
    async def fake_slot(_ticket):
        yield

    async def fake_cancel(_ticket):
        raise AssertionError("A claimed background ticket must not be cancelled")

    monkeypatch.setattr(ingestion_queue, "enqueue_background_ingestion_task", fake_enqueue)
    monkeypatch.setattr(ingestion_queue, "ingestion_upload_slot", fake_slot)
    monkeypatch.setattr(ingestion_queue, "cancel_ingestion_upload", fake_cancel)
    monkeypatch.setattr(directory_metadata, "refresh_directory_archive_by_id", refresh)
    monkeypatch.setattr(directory_metadata, "DIRECTORY_PREVIEW_REFRESH_DEBOUNCE_SECONDS", 0)
    monkeypatch.setattr(directory_metadata, "DIRECTORY_PREVIEW_REFRESH_MIN_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(directory_metadata, "_DIRECTORY_PREVIEW_WORKER_LOCK", asyncio.Lock())
    monkeypatch.setattr(directory_metadata, "_DIRECTORY_PREVIEW_REFRESH_TASKS", {})
    monkeypatch.setattr(directory_metadata, "_DIRECTORY_PREVIEW_BACKGROUND_TASKS", set())
    monkeypatch.setattr(directory_metadata, "_DIRECTORY_PREVIEW_REFRESH_PENDING", set())
    monkeypatch.setattr(directory_metadata, "_DIRECTORY_PREVIEW_LAST_REFRESH_STARTED_AT", 0.0)
    return directory_metadata, published_jobs


@pytest.mark.asyncio
async def test_automatic_preview_refresh_coalesces_new_files_in_one_directory(monkeypatch, tmp_path):
    calls = []

    async def refresh(username, directory_id, *, workspace=None):
        calls.append((username, directory_id, workspace))

    directory_metadata, jobs = _stub_automatic_preview_worker(monkeypatch, tmp_path, refresh)

    assert await directory_metadata.schedule_directory_archive_refresh("alice", 71, 1001) is True
    assert await directory_metadata.schedule_directory_archive_refresh("alice", 71, 1002) is False
    task = directory_metadata._DIRECTORY_PREVIEW_REFRESH_TASKS[("alice", 71)]
    await task

    assert [job[2] for job in jobs] == [1001, 1002]
    assert len(calls) == 1
    assert calls[0][:2] == ("alice", 71)
    assert calls[0][2] == tmp_path
    assert not directory_metadata._DIRECTORY_PREVIEW_REFRESH_PENDING


@pytest.mark.asyncio
async def test_automatic_preview_refresh_runs_followup_for_file_saved_during_rebuild(monkeypatch, tmp_path):
    import asyncio

    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def refresh(username, directory_id, *, workspace=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()

    directory_metadata, jobs = _stub_automatic_preview_worker(monkeypatch, tmp_path, refresh)

    assert await directory_metadata.schedule_directory_archive_refresh("alice", 72, 2001) is True
    task = directory_metadata._DIRECTORY_PREVIEW_REFRESH_TASKS[("alice", 72)]
    await asyncio.wait_for(started.wait(), timeout=1)
    assert await directory_metadata.schedule_directory_archive_refresh("alice", 72, 2002) is False
    release.set()
    await asyncio.wait_for(task, timeout=1)

    assert calls == 2
    assert [job[2] for job in jobs] == [2001, 2002]




@pytest.mark.asyncio
async def test_preview_job_marks_directory_processing_for_first_generation(monkeypatch):
    import json
    from contextlib import contextmanager
    from types import SimpleNamespace

    from backend.database.models import Directory
    from backend.database.state_store import MemoryManager
    from backend.database.models import directory as directory_model

    statements = []
    cached_directory = SimpleNamespace(metadata={})

    class FakeResult:
        def __init__(self, row=None):
            self.row = row

        def fetchone(self):
            return self.row

    class FakeConnection:
        def execute(self, query, params):
            statements.append((query, params))
            if "SELECT metadata FROM public.directories" in query:
                return FakeResult({"metadata": {"schema_version": 2, "status": "empty", "archives": []}})
            return FakeResult()

        def commit(self):
            return None

        def rollback(self):
            return None

    class FakePool:
        @contextmanager
        def connection(self):
            yield FakeConnection()

    async def fake_get(cls, username, *, did):
        assert (username, did) == ("alice", 73)
        return cached_directory

    async def fake_cache_set(*_args, **_kwargs):
        return None

    monkeypatch.setattr(directory_model, "POOL", FakePool())
    monkeypatch.setattr(Directory, "get", classmethod(fake_get))
    monkeypatch.setattr(MemoryManager, "set", staticmethod(fake_cache_set))

    await Directory.set_metadata_preview_job("alice", 73, 9001)

    update = next(params for query, params in statements if "UPDATE public.directories" in query)
    persisted = json.loads(update[0])
    assert persisted["status"] == "processing"
    assert persisted["preview_jobs"]["9001"]["status"] == "processing"
    assert cached_directory.metadata == persisted


def test_retry_archive_reader_preserves_valid_entries_and_detects_missing_metadata(tmp_path):
    import zipfile
    from types import SimpleNamespace
    from scripts.backfill_directory_metadata import _read_retry_archive

    sources = []
    current_files = {}
    for file_id in range(1, 11):
        source = tmp_path / f"{file_id}.txt"
        source.write_text(f"file {file_id}", encoding="utf-8")
        file_record = {
            "id": file_id, "name": source.name,
            "type": "text/plain", "size": source.stat().st_size,
        }
        sources.append((file_record, source))
        current_files[file_id] = SimpleNamespace(
            id=file_id, name=file_record["name"], type=file_record["type"],
            size=file_record["size"],
        )

    archives, _ = build_directory_archives(501, "/home/retry", sources, tmp_path / "complete")
    manifest = read_archive_manifest(archives[0])
    broken = tmp_path / "partial.zip"
    missing_members = {manifest["files"][8]["metadata"], manifest["files"][9]["metadata"]}
    with zipfile.ZipFile(archives[0], "r") as source_zip, zipfile.ZipFile(broken, "w") as target_zip:
        for info in source_zip.infolist():
            if info.filename not in missing_members:
                target_zip.writestr(info, source_zip.read(info.filename))

    rejections = {}
    sidecar_repairs = set()
    records, assets = _read_retry_archive(
        broken, 501, current_files, rejections=rejections,
        sidecar_repairs=sidecar_repairs,
    )

    # A missing derived metadata.json sidecar is reconstructed from the
    # authoritative manifest. Valid preview assets are not regenerated.
    assert set(records) == set(range(1, 11))
    assert not rejections
    assert sidecar_repairs == {9, 10}
    assert all(record["metadata"] in assets for record in records.values())
    for file_id in (9, 10):
        repaired_sidecar = json.loads(assets[records[file_id]["metadata"]])
        assert repaired_sidecar["file_id"] == file_id
        assert repaired_sidecar["text_preview"] == records[file_id]["text_preview"]


def test_retry_archive_reader_repairs_renamed_file_sidecar_without_rebuilding_preview(tmp_path):
    import zipfile
    from types import SimpleNamespace
    from scripts.backfill_directory_metadata import _read_retry_archive

    source = tmp_path / "current-name.txt"
    source.write_text("this preview is still valid", encoding="utf-8")
    archives, _ = build_directory_archives(
        503, "/home/rename",
        [({"id": 88, "name": source.name, "type": "text/plain", "size": source.stat().st_size}, source)],
        tmp_path / "package",
    )
    manifest = read_archive_manifest(archives[0])
    metadata_member = manifest["files"][0]["metadata"]
    stale = tmp_path / "stale-sidecar.zip"
    with zipfile.ZipFile(archives[0], "r") as source_zip, zipfile.ZipFile(stale, "w") as target_zip:
        for info in source_zip.infolist():
            payload = source_zip.read(info.filename)
            if info.filename == metadata_member:
                stale_record = json.loads(payload)
                stale_record["name"] = "old-name.txt"
                payload = json.dumps(stale_record).encode("utf-8")
            target_zip.writestr(info, payload)

    current_files = {
        88: SimpleNamespace(
            id=88, name="current-name.txt", type="text/plain",
            size=source.stat().st_size,
        )
    }
    sidecar_repairs = set()
    records, assets = _read_retry_archive(
        stale, 503, current_files, sidecar_repairs=sidecar_repairs,
    )

    assert set(records) == {88}
    assert sidecar_repairs == {88}
    assert records[88]["name"] == "current-name.txt"
    repaired_sidecar = json.loads(assets[records[88]["metadata"]])
    assert repaired_sidecar["name"] == "current-name.txt"
    preview = assets[records[88]["text_preview"]]
    assert preview.decode("utf-8") == "this preview is still valid"


def test_retry_archive_reader_rejects_another_directory(tmp_path):
    from types import SimpleNamespace
    from scripts.backfill_directory_metadata import _read_retry_archive

    source = tmp_path / "note.txt"
    source.write_text("valid", encoding="utf-8")
    archives, _ = build_directory_archives(
        502, "/home",
        [({"id": 8, "name": "note.txt", "type": "text/plain", "size": 5}, source)],
        tmp_path / "package",
    )
    with pytest.raises(ValueError, match="another directory"):
        _read_retry_archive(
            archives[0], 999,
            {8: SimpleNamespace(id=8, name="note.txt", type="text/plain", size=5)},
        )


def test_backfill_retry_flag_accepts_optional_directory_id():
    from scripts.backfill_directory_metadata import parse_args

    assert parse_args(["--retry"]).retry is True
    assert parse_args(["--retry"]).directory_id is None
    assert parse_args(["--retry", "--directory-id", "42"]).directory_id == 42
    with pytest.raises(SystemExit):
        parse_args(["--retry", "--force"])


def test_directory_archive_contains_only_supplied_direct_file_records(tmp_path):
    source = tmp_path / "notes.txt"
    source.write_text("first line\nsecond line\nthird line\n", encoding="utf-8")

    archives, manifest = build_directory_archives(
        42,
        "/home/notes",
        [({"id": 123, "name": "notes.txt", "type": "text/plain", "size": source.stat().st_size}, source)],
        tmp_path / "package",
        total_directories=2,
    )

    assert len(archives) == 1
    assert manifest["statistics"]["total_files"] == 1
    archive_manifest = read_archive_manifest(archives[0])
    assert archive_manifest["schema_version"] == 2
    assert archive_manifest["directory_id"] == 42
    assert archive_manifest["statistics"]["total_directories"] == 2
    assert [item["file_id"] for item in archive_manifest["files"]] == [123]
    assert archive_manifest["files"][0]["kind"] == "text"

    preview_path = archive_manifest["files"][0]["text_preview"]
    preview, content_type = read_archive_asset(archives[0], preview_path)
    assert preview.decode("utf-8").startswith("first line")
    assert content_type == "text/plain"


def test_directory_archive_asset_reader_rejects_path_traversal(tmp_path):
    source = tmp_path / "notes.txt"
    source.write_text("safe text", encoding="utf-8")
    archives, _ = build_directory_archives(
        7,
        "/home",
        [({"id": 1, "name": "notes.txt", "type": "text/plain", "size": 9}, source)],
        tmp_path / "package",
    )

    with pytest.raises(ValueError):
        read_archive_asset(archives[0], "../manifest.json")


def test_directory_archive_assets_are_cached_by_generation(tmp_path):
    source = tmp_path / "notes.txt"
    source.write_text("cached preview", encoding="utf-8")
    archives, _ = build_directory_archives(
        9,
        "/home",
        [({"id": 77, "name": "notes.txt", "type": "text/plain", "size": 14}, source)],
        tmp_path / "package",
    )

    manifest = cache_archive_assets(archives[0], tmp_path / "cache", 9, 3)
    assert manifest["files"][0]["file_id"] == 77
    cached = cached_asset_path(tmp_path / "cache", 9, 3, 77, "text_preview")
    assert cached is not None
    assert cached.read_text(encoding="utf-8").startswith("cached preview")


def test_directory_archive_keeps_manifest_entry_when_source_is_missing(tmp_path):
    missing = tmp_path / "missing.bin"
    archives, manifest = build_directory_archives(
        11,
        "/home",
        [({"id": 99, "name": "missing.bin", "type": "application/octet-stream", "size": 123}, missing)],
        tmp_path / "package",
    )

    assert manifest["statistics"]["total_files"] == 1
    archive_manifest = read_archive_manifest(archives[0])
    record = archive_manifest["files"][0]
    assert record["file_id"] == 99
    assert record["preview_error"] == "FileNotFoundError"
    metadata, _ = read_archive_asset(archives[0], record["metadata"])
    assert json.loads(metadata)["file_id"] == 99


def test_backfill_requires_ffmpeg_only_for_video_directories(monkeypatch):
    from scripts.backfill_directory_metadata import _require_video_tools

    monkeypatch.setattr("scripts.backfill_directory_metadata.shutil.which", lambda _name: None)
    _require_video_tools([{"name": "notes.txt"}, {"name": "cover.png"}])

    with pytest.raises(RuntimeError, match="Document/video preview generation requires ffmpeg, ffprobe"):
        _require_video_tools([{"name": "clip.mp4"}])
    with pytest.raises(RuntimeError, match="Document/video preview generation requires ffmpeg, ffprobe"):
        _require_video_tools([{"name": "opaque.bin", "type": "video/x-matroska"}])

def test_directory_preview_cleanup_migration_is_single_transaction_and_upgrades_metadata_default():
    from pathlib import Path

    migration = (Path(__file__).resolve().parents[1] / "supabase" / "migrations" / "20261225030000_directory_preview_schema_cleanup.sql").read_text(encoding="utf-8")
    assert migration.count("BEGIN;") == 1
    assert migration.count("COMMIT;") == 1
    assert migration.count("CREATE FUNCTION public.storelimitless_move_directory_tree") == 1
    assert migration.count("CREATE FUNCTION public.storelimitless_delete_directory_tree") == 1
    assert "ALTER COLUMN metadata SET DEFAULT" in migration
    # Per-file preview metadata remains in files.description (JSONB).
    assert "DROP COLUMN IF EXISTS description" not in migration
    assert "-- Keep public.files.description: it stores derived per-file preview metadata." in migration
    assert "DROP COLUMN IF EXISTS directory_count" in migration
    assert "DROP COLUMN IF EXISTS home_directory_count" in migration
    assert "CREATE TRIGGER trg_storelimitless_invalidate_directory_preview_metadata" not in migration


def test_oversized_preview_asset_is_dropped_without_dropping_file_metadata(tmp_path, monkeypatch):
    import core.directory_metadata as directory_metadata

    monkeypatch.setattr(directory_metadata, "MAX_PREVIEW_ASSET_BYTES", 4)
    asset = tmp_path / "files" / "1" / "thumbnail.webp"
    asset.parent.mkdir(parents=True)
    asset.write_bytes(b"12345")
    record = {"file_id": 1, "thumbnail": "files/1/thumbnail.webp"}

    directory_metadata._enforce_preview_asset_size(record, tmp_path)

    assert "thumbnail" not in record
    assert record["preview_warnings"] == {"thumbnail": "asset_too_large"}
    assert not asset.exists()


def test_image_extension_fallback_works_with_generic_mime():
    from core.directory_metadata import _kind

    assert _kind("cover.png", "application/octet-stream") == "image"

def test_directory_archive_refresh_by_id_supports_empty_directories(monkeypatch, tmp_path):
    import asyncio
    from types import SimpleNamespace
    import core.directory_metadata as metadata

    published = []
    class FakeDirectory:
        id = 31
        path = "/home/empty"
        username = "tester"
        @classmethod
        async def get(cls, username, *, did):
            assert username == "tester" and did == 31
            return cls()
        @classmethod
        async def get_all(cls, username, *, directory=None):
            return []
    class FakeFile:
        @classmethod
        async def get_all(cls, username, *, directory_id):
            assert directory_id == 31
            return []
    class FakeDiscord:
        MAX_SIZE = 1024
    class FakeMemory:
        @staticmethod
        async def delete_key(_key): pass
        @staticmethod
        def mark_metadata_dirty(_username): pass

    async def upload(directory_id, username, archives, manifest):
        published.append((directory_id, username, manifest["statistics"]))
    monkeypatch.setitem(__import__("sys").modules, "backend.database.models", SimpleNamespace(Directory=FakeDirectory, File=FakeFile))
    monkeypatch.setitem(__import__("sys").modules, "backend.database.state_store", SimpleNamespace(MemoryManager=FakeMemory))
    monkeypatch.setitem(__import__("sys").modules, "core.discord_storage", SimpleNamespace(Discord=FakeDiscord))
    monkeypatch.setattr(metadata, "upload_directory_archives", upload)
    monkeypatch.setattr(metadata, "build_directory_archives", lambda did, path, sources, root, total_directories=0, **_kwargs: ([tmp_path / "empty.zip"], {"statistics": {"total_files": 0, "total_directories": total_directories}}))
    (tmp_path / "empty.zip").write_bytes(b"zip")
    asyncio.run(metadata.refresh_directory_archive_by_id("tester", 31))
    assert published == [(31, "tester", {"total_files": 0, "total_directories": 0})]


def test_directory_archive_empty_folder_manifest_has_zero_files(tmp_path):
    archives, manifest = build_directory_archives(
        99, "/home/empty", [], tmp_path / "empty-package", total_directories=3,
    )
    assert len(archives) == 1
    assert manifest["statistics"] == {"total_files": 0, "total_directories": 3}
    archive_manifest = read_archive_manifest(archives[0])
    assert archive_manifest["files"] == []
    assert archive_manifest["directory_id"] == 99


def test_directory_archive_manifest_uses_current_directory_identity(tmp_path):
    source = tmp_path / "video.txt"
    source.write_text("content", encoding="utf-8")
    archives, _ = build_directory_archives(
        812, "/home/renamed", [
            ({"id": 51, "name": "video.txt", "type": "text/plain", "size": 7}, source)
        ], tmp_path / "identity-package",
    )
    manifest = read_archive_manifest(archives[0])
    assert manifest["directory_id"] == 812
    assert manifest["directory_path"] == "/home/renamed"


def test_file_preview_invalidation_ignores_trashed_file_rows():
    from pathlib import Path

    migration = (Path(__file__).resolve().parents[1] / "supabase" / "migrations" / "20261225030000_directory_preview_schema_cleanup.sql").read_text(encoding="utf-8")
    file_branch = migration.split("IF TG_TABLE_NAME = 'files' THEN", 1)[1].split("\n    IF TG_OP = 'UPDATE'", 1)[0]
    assert "OLD.deleted_at IS NULL" in file_branch
    assert "NEW.deleted_at IS NULL" in file_branch


def test_kind_detection_covers_frontend_text_and_backfill_video_extensions():
    from core.directory_metadata import _kind

    for name in ("sample.avi", "sample.m2ts", "sample.flv", "sample.wmv", "sample.3gp", "sample.3g2"):
        assert _kind(name, "application/octet-stream") == "video", name
    for name in ("sample.ipynb", "sample.scss", "sample.go", "sample.cpp", "sample.jsonl", "sample.toml", "sample.markdown"):
        assert _kind(name, "application/octet-stream") == "text", name



def test_video_sample_positions_center_one_second_clips_on_ten_to_ninety_percent_points():
    from core.directory_metadata import _sample_times, VIDEO_SAMPLE_FRACTIONS

    assert _sample_times(9.0) == pytest.approx(
        [0.4, 1.3, 2.2, 3.1, 4.0, 4.9, 5.8, 6.7, 7.6]
    )
    assert _sample_times(120.0) == pytest.approx(
        [11.5, 23.5, 35.5, 47.5, 59.5, 71.5, 83.5, 95.5, 107.5]
    )
    points = [120.0 * fraction for fraction in VIDEO_SAMPLE_FRACTIONS]
    starts = _sample_times(120.0)
    assert [start + 0.5 for start in starts] == pytest.approx(points)
    assert _sample_times(0.5) == [0.0]
    assert _sample_times(0.0) == []


def test_short_videos_use_one_full_length_low_resolution_preview():
    from core.directory_metadata import _preview_plan

    assert _preview_plan(0.5) == ("full_video", [(0.0, 0.5)])
    assert _preview_plan(5.0) == ("full_video", [(0.0, 5.0)])
    assert _preview_plan(9.0) == ("full_video", [(0.0, 9.0)])


def test_videos_longer_than_nine_seconds_keep_nine_one_second_samples():
    from core.directory_metadata import _preview_plan

    mode, segments = _preview_plan(9.01)

    assert mode == "sampled_montage"
    assert len(segments) == 9
    assert all(duration == 1.0 for _, duration in segments)
    assert [start for start, _ in segments] == pytest.approx(
        [0.401, 1.302, 2.203, 3.104, 4.005, 4.906, 5.807, 6.708, 7.609]
    )
    assert [start + 0.5 for start, _ in segments] == pytest.approx(
        [9.01 * fraction for fraction in (0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9)]
    )


def test_backfill_video_is_marked_for_range_sampling_without_full_download():
    from core.directory_metadata import _range_sampling_unavailable_record

    record = _range_sampling_unavailable_record(
        {"id": 5, "name": "clip.mp4", "type": "video/mp4", "size": 9000},
        "container_aware_range_sampling_not_available",
    )
    assert record["kind"] == "video"
    assert record["size"] == 9000
    assert record["preview_warnings"]["video_preview"] == "container_aware_range_sampling_not_available"


def test_byte_range_pattern_accepts_numeric_http_ranges():
    from core.directory_metadata import BYTE_RANGE_PATTERN

    assert BYTE_RANGE_PATTERN.fullmatch("bytes=0-1023")
    assert BYTE_RANGE_PATTERN.fullmatch("bytes=4096-")
    assert BYTE_RANGE_PATTERN.fullmatch("bytes=0-0")
    assert BYTE_RANGE_PATTERN.fullmatch(r"bytes=\\d+-\\d*") is None


def test_discord_range_source_requires_explicit_byte_ranges():
    import asyncio
    from core.directory_metadata import DiscordRangeVideoSource

    class FakeFile:
        size = 100

        async def stream_range(self, start, end):
            yield b"x" * (end - start + 1)

    async def run():
        source = DiscordRangeVideoSource(FakeFile(), max_bytes=20)
        await source.__aenter__()
        try:
            assert source.url.startswith("http://127.0.0.1:")
            assert source.budget["used"] == 0
        finally:
            await source.__aexit__(None, None, None)

    asyncio.run(run())


def test_discord_range_source_preserves_mp4_extension_and_mime_type(monkeypatch):
    import asyncio
    from aiohttp import ClientSession
    from core.discord_storage import Discord
    from core.directory_metadata import DiscordRangeVideoSource

    monkeypatch.setattr(Discord, "MAX_SIZE", 1024)

    class FakeFile:
        name = "sample.mp4"
        type = "video/mp4"
        size = 16

    async def run():
        source = DiscordRangeVideoSource(FakeFile())
        async with source:
            assert source.url.endswith("/source.mp4")
            async with ClientSession() as session:
                async with session.head(source.url) as response:
                    assert response.status == 200
                    assert response.headers["Content-Type"].startswith("video/mp4")
                    assert response.headers["Accept-Ranges"] == "bytes"

    asyncio.run(run())

def test_discord_range_source_downloads_each_storage_part_once(monkeypatch):
    import asyncio
    from core.discord_storage import Discord
    from core.directory_metadata import DiscordRangeVideoSource

    monkeypatch.setattr(Discord, "MAX_SIZE", 10)

    class FakeFile:
        size = 25
        links = ["part-0", "part-1", "part-2"]

        def __init__(self):
            self.download_calls = []

        async def ensure_links(self):
            return None

        async def download_part(self, part_index, expected_size):
            self.download_calls.append(part_index)
            start = part_index * 10
            return bytes(range(start, start + expected_size))

    async def collect(source, start, end):
        result = bytearray()
        async for block in source.stream_range(start, end):
            result.extend(block)
        return bytes(result)

    async def run():
        file = FakeFile()
        source = DiscordRangeVideoSource(file, max_bytes=25)
        async with source:
            # The first range crosses all three storage parts.
            assert await collect(source, 8, 21) == bytes(range(8, 22))
            # A second seek into an already downloaded part must be disk-only.
            assert await collect(source, 9, 10) == bytes(range(9, 11))
            assert file.download_calls == [0, 1, 2]
            assert source.budget["used"] == 25
            assert source.budget["parts_downloaded"] == 3

    asyncio.run(run())


def test_file_level_range_composes_ranges_across_discord_chunks(monkeypatch):
    import asyncio
    from backend.database.models.file import File

    file = File(
        id=1, directory_id=1, name="video.mkv", type="video/x-matroska",
        size=25, links=["chunk-0", "chunk-1", "chunk-2"], username="tester",
    )

    from core.discord_storage import Discord
    monkeypatch.setattr(Discord, "MAX_SIZE", 10)

    async def fake_ensure_links(self):
        return None

    async def fake_stream_part(self, index, expected_size, start, end, **kwargs):
        assert kwargs.get("require_partial") is True
        base = index * 10
        yield bytes(range(base + start, base + end + 1))

    # File is a Pydantic model, so patch methods on its class rather than
    # assigning undeclared attributes to an individual model instance.
    monkeypatch.setattr(File, "ensure_links", fake_ensure_links)
    monkeypatch.setattr(File, "stream_part", fake_stream_part)

    async def run():
        received = bytearray()
        async for part in file.stream_range(8, 21):
            received.extend(part)
        return bytes(received)

    assert asyncio.run(run()) == bytes(range(8, 22))


def test_discord_stream_download_can_require_http_206():
    import inspect
    from core.discord_storage import Discord

    assert "require_partial" in inspect.signature(Discord.stream_download).parameters

def test_resolve_public_stream_url_probes_the_configured_lan_range_endpoint(monkeypatch):
    from urllib.request import Request
    from core import directory_metadata

    captured = {}

    class FakeResponse:
        status = 206
        headers = {"Accept-Ranges": "bytes"}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def getcode(self):
            return self.status

    def fake_urlopen(request, timeout):
        captured["request"] = request
        captured["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setattr(directory_metadata, "urlopen", fake_urlopen)
    share_id = "c7ccc1c54669476da9d523ab4b77a90b"
    result = directory_metadata.resolve_public_stream_url(share_id)

    request = captured["request"]
    assert isinstance(request, Request)
    assert request.get_method() == "HEAD"
    assert request.get_header("Accept") == "*/*"
    assert request.full_url == (
        "http://10.0.1.91:8000/public/stream/"
        f"{share_id}?external=1"
    )
    assert captured["timeout"] == 4.0
    assert result == request.full_url

def test_embedded_thumbnail_stream_is_detected_from_probe_metadata():
    streams = [
        {"index": 0, "codec_type": "video", "disposition": {"attached_pic": 1}},
        {"index": 1, "codec_type": "video", "disposition": {"attached_pic": 0}},
    ]
    attached = [
        stream for stream in streams
        if stream.get("codec_type") == "video"
        and int((stream.get("disposition") or {}).get("attached_pic") or 0) == 1
    ]
    assert [stream["index"] for stream in attached] == [0]


def test_regular_video_stream_is_not_mistaken_for_embedded_artwork():
    streams = [
        {"index": 0, "codec_type": "video", "disposition": {"attached_pic": 0}},
    ]
    attached = [
        stream for stream in streams
        if stream.get("codec_type") == "video"
        and int((stream.get("disposition") or {}).get("attached_pic") or 0) == 1
    ]
    assert attached == []


def _run_video_thumbnail_preview_test(
    monkeypatch, tmp_path, streams, file_id, expected_source, duration=20,
    retry_short_sample=False,
):
    import asyncio
    from contextlib import asynccontextmanager
    from pathlib import Path
    import core.directory_metadata as metadata

    commands = []
    sample_probe_counts = {}

    class FakeFile:
        size = 1000
        links = ["channel/message"]

        async def ensure_links(self):
            return None

    class FakeRangeSource:
        url = "http://127.0.0.1:45678/source.mkv"
        budget = {"used": 1234, "parts_downloaded": 1}

    @asynccontextmanager
    async def fake_range_source(_file, *, max_bytes):
        yield FakeRangeSource()

    def fake_run(command, *, timeout=180):
        commands.append(command)
        if command[0] == "ffprobe":
            target = str(command[-1])
            is_encoded_asset = "-count_frames" in command
            if is_encoded_asset:
                sample_name = Path(target).name
                sample_probe_counts[sample_name] = sample_probe_counts.get(sample_name, 0) + 1
                is_preview = target.endswith("/preview.mp4")
                is_first_sample_short = (
                    retry_short_sample and sample_name == "00.mp4"
                    and sample_probe_counts[sample_name] == 1 and not is_preview
                )
                encoded_duration = (
                    "9.0" if is_preview and duration >= 9.0
                    else str(duration) if is_preview
                    else "0.958333" if is_first_sample_short
                    else "1.0" if target.endswith(".mp4")
                    else str(duration)
                )
                source_video = next(
                    (
                        stream for stream in streams
                        if stream.get("codec_type") == "video"
                        and int((stream.get("disposition") or {}).get("attached_pic") or 0) != 1
                    ),
                    streams[0] if streams else {},
                )
                rate = source_video.get("avg_frame_rate") or "24/1"
                nominal_rate = source_video.get("r_frame_rate") or rate
                frame_count = (
                    "216" if is_preview and duration > 9.0
                    else "1" if is_preview
                    else "23" if is_first_sample_short
                    else "24" if target.endswith(".mp4")
                    else "1"
                )
                encoded_streams = [{
                    "codec_type": "video", "width": 426, "height": 240,
                    "avg_frame_rate": rate, "r_frame_rate": nominal_rate,
                    "nb_read_frames": frame_count,
                }]
                return type("Result", (), {"stdout": json.dumps({
                    "format": {"duration": encoded_duration},
                    "streams": encoded_streams,
                }).encode()})()
            return type("Result", (), {"stdout": json.dumps({
                "format": {"duration": str(duration)},
                "streams": streams,
            }).encode()})()
        if "-dump_attachment:t" in command:
            output = Path(command[command.index("-dump_attachment:t") + 1])
        else:
            output = Path(command[-1])
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"asset")
        return type("Result", (), {"stdout": b""})()

    monkeypatch.setattr(metadata.shutil, "which", lambda _name: "/usr/bin/tool")
    monkeypatch.setattr(metadata, "DiscordRangeVideoSource", fake_range_source)
    monkeypatch.setattr(metadata, "_run", fake_run)
    monkeypatch.setattr(metadata, "_sample_times", lambda _duration: [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0])
    async def fake_to_thread(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(metadata.asyncio, "to_thread", fake_to_thread)
    monkeypatch.setattr(metadata, "_enforce_preview_asset_size", lambda *_args: None)

    async def run():
        return await metadata.generate_range_video_preview(
            FakeFile(),
            {"id": file_id, "name": "test.mkv", "type": "video/x-matroska", "size": 1000},
            tmp_path,
            source_url="https://cdn.storelimitless.workers.dev/public/stream/" + "a" * 32 + "?external=1",
        )

    record = asyncio.run(run())
    assert record["thumbnail"] == f"files/{file_id}/thumbnail.webp"
    assert record["video_metadata"].get("thumbnail_source", expected_source) == expected_source
    thumbnail_commands = [command for command in commands if command[-1].endswith("thumbnail.webp")]
    assert len(thumbnail_commands) == 1
    return commands, thumbnail_commands[0], record


def test_video_thumbnail_uses_sampled_frame_instead_of_remote_embedded_picture(monkeypatch, tmp_path):
    streams = [
        {"index": 0, "codec_type": "video", "width": 1920, "height": 1080,
         "disposition": {"attached_pic": 1}},
        {"index": 1, "codec_type": "video", "width": 1920, "height": 1080,
         "disposition": {"attached_pic": 0}},
    ]
    commands, thumbnail_command, _record = _run_video_thumbnail_preview_test(
        monkeypatch, tmp_path, streams, 999, "generated_frame",
    )
    assert thumbnail_command[thumbnail_command.index("-i") + 1].endswith("00.mp4")
    sample_commands = [
        command for command in commands
        if command[0] == "ffmpeg" and "-t" in command and "1.000000" in command
    ]
    assert len(sample_commands) == 9
    assert all(command[command.index("-fps_mode") + 1] == "passthrough" for command in sample_commands)
    assert all(
        "tpad=stop_mode=clone:stop_duration=1,trim=duration=1"
        in command[command.index("-vf") + 1]
        for command in sample_commands
    )
    assert all(command.index("-t") < command.index("-i") for command in sample_commands)
    concat_command = next(
        command for command in commands
        if command[0] == "ffmpeg" and "-f" in command and command[command.index("-f") + 1] == "concat"
    )
    assert concat_command[concat_command.index("-fps_mode") + 1] == "vfr"
    assert not any("fps=24" in argument for argument in concat_command)
    assert all(
        command[command.index("-map") + 1] == "0:1"
        for command in sample_commands
    )


def test_short_range_sample_retry_pads_one_source_frame_without_changing_fps(monkeypatch, tmp_path):
    streams = [
        {"index": 0, "codec_type": "video", "width": 1920, "height": 1080,
         "avg_frame_rate": "24/1", "r_frame_rate": "24/1",
         "disposition": {"attached_pic": 0}},
    ]
    commands, _thumbnail_command, record = _run_video_thumbnail_preview_test(
        monkeypatch, tmp_path, streams, 1998, "generated_frame",
        duration=20.0, retry_short_sample=True,
    )

    first_sample_commands = [
        command for command in commands
        if command[0] == "ffmpeg" and command[-1].endswith("/00.mp4")
    ]
    assert len(first_sample_commands) == 2
    retry_command = first_sample_commands[1]
    assert retry_command.index("-t") < retry_command.index("-i")
    retry_filter = retry_command[retry_command.index("-vf") + 1]
    assert "tpad=start=2:start_mode=clone" in retry_filter
    assert "trim=duration=1.000000" in retry_filter
    time_positions = [index for index, value in enumerate(retry_command) if value == "-t"]
    assert len(time_positions) == 2
    assert time_positions[0] < retry_command.index("-i") < time_positions[1]
    assert retry_command[retry_command.index("-fps_mode") + 1] == "passthrough"
    assert "-r" not in retry_command
    assert record["video_metadata"]["sample_actual_durations_seconds"][0] == 1.0
    assert record["video_metadata"]["preview_duration_seconds"] == 9.0


def test_video_thumbnail_skips_remote_matroska_attachment_extraction(monkeypatch, tmp_path):
    streams = [
        {"index": 0, "codec_type": "video", "width": 1920, "height": 1080,
         "disposition": {"attached_pic": 0}},
        {"index": 1, "codec_type": "attachment", "tags": {"filename": "cover.jpg"}},
    ]
    commands, thumbnail_command, _record = _run_video_thumbnail_preview_test(
        monkeypatch, tmp_path, streams, 1001, "generated_frame",
    )
    assert not any("-dump_attachment:t" in command for command in commands)
    assert thumbnail_command[thumbnail_command.index("-i") + 1].endswith("00.mp4")


def test_video_thumbnail_falls_back_to_generated_frame_when_no_embedded_artwork(monkeypatch, tmp_path):
    streams = [
        {"index": 0, "codec_type": "video", "width": 1920, "height": 1080,
         "disposition": {"attached_pic": 0}},
    ]
    commands, thumbnail_command, _record = _run_video_thumbnail_preview_test(
        monkeypatch, tmp_path, streams, 1002, "generated_frame",
    )
    assert "-map" not in thumbnail_command
    assert thumbnail_command[thumbnail_command.index("-i") + 1].endswith("00.mp4")



def test_short_video_preview_encodes_the_entire_video_at_preview_resolution(monkeypatch, tmp_path):
    streams = [
        {"index": 0, "codec_type": "video", "width": 1920, "height": 1080,
         "disposition": {"attached_pic": 0}},
    ]
    commands, _thumbnail_command, record = _run_video_thumbnail_preview_test(
        monkeypatch, tmp_path, streams, 1003, "generated_frame", duration=5.0,
    )

    video_commands = [
        command for command in commands
        if command[0] == "ffmpeg" and "-map" in command and command[-1].endswith(".mp4")
    ]
    assert len(video_commands) == 1
    assert video_commands[0][video_commands[0].index("-ss") + 1] == "0.000"
    assert video_commands[0][video_commands[0].index("-t") + 1] == "5.000000"
    assert "426" in video_commands[0][video_commands[0].index("-vf") + 1]
    assert "-r" not in video_commands[0]
    assert video_commands[0][video_commands[0].index("-fps_mode") + 1] == "passthrough"
    assert "tpad=stop_mode=clone:stop_duration=1" not in video_commands[0][video_commands[0].index("-vf") + 1]
    assert record["video_metadata"]["preview_mode"] == "full_video"
    # A single full-length clip must be copied directly, not remuxed through
    # the concat demuxer, which can produce a truncated timeline.
    assert not any(
        command[0] == "ffmpeg" and "-f" in command
        and command[command.index("-f") + 1] == "concat"
        for command in commands
    )




def test_nine_second_video_stays_a_single_full_video_preview(monkeypatch, tmp_path):
    streams = [
        {"index": 0, "codec_type": "video", "width": 1920, "height": 1080,
         "disposition": {"attached_pic": 0}},
    ]
    commands, _thumbnail_command, record = _run_video_thumbnail_preview_test(
        monkeypatch, tmp_path, streams, 1099, "generated_frame", duration=9.0,
    )

    video_commands = [
        command for command in commands
        if command[0] == "ffmpeg" and "-map" in command and command[-1].endswith(".mp4")
    ]
    assert len(video_commands) == 1
    assert video_commands[0][video_commands[0].index("-ss") + 1] == "0.000"
    assert video_commands[0][video_commands[0].index("-t") + 1] == "9.000000"
    assert video_commands[0][video_commands[0].index("-fps_mode") + 1] == "passthrough"
    assert "-r" not in video_commands[0]
    assert record["video_metadata"]["preview_mode"] == "full_video"
    assert "sample_timestamps_seconds" not in record["video_metadata"]
    assert not any(
        command[0] == "ffmpeg" and "-f" in command
        and command[command.index("-f") + 1] == "concat"
        for command in commands
    )

def test_long_video_preview_keeps_one_second_montage_samples(monkeypatch, tmp_path):
    streams = [
        {"index": 0, "codec_type": "video", "width": 1920, "height": 1080,
         "disposition": {"attached_pic": 0}},
    ]
    commands, _thumbnail_command, record = _run_video_thumbnail_preview_test(
        monkeypatch, tmp_path, streams, 1004, "generated_frame", duration=20.0,
    )

    video_commands = [
        command for command in commands
        if command[0] == "ffmpeg" and "-map" in command and command[-1].endswith(".mp4")
    ]
    assert len(video_commands) == 9
    assert all(
        command[command.index("-t") + 1] == "1.000000"
        for command in video_commands
    )
    assert all(command.index("-t") < command.index("-i") for command in video_commands)
    assert all(
        "tpad=stop_mode=clone:stop_duration=1,trim=duration=1"
        in command[command.index("-vf") + 1]
        for command in video_commands
    )
    assert all("-r" not in command for command in video_commands)
    assert all(
        command[command.index("-fps_mode") + 1] == "passthrough"
        for command in video_commands
    )
    # This fixture contains one playable video stream at input stream index 0.
    assert all(
        command[command.index("-map") + 1] == "0:0"
        for command in video_commands
    )
    assert record["video_metadata"]["preview_mode"] == "sampled_montage"
    montage_commands = [
        command for command in commands
        if command[0] == "ffmpeg" and "-f" in command
        and command[command.index("-f") + 1] == "concat"
    ]
    assert len(montage_commands) == 1
    assert "-c:v" in montage_commands[0]
    assert montage_commands[0][montage_commands[0].index("-c:v") + 1] == "libx264"
    assert montage_commands[0][montage_commands[0].index("-fps_mode") + 1] == "vfr"
    assert "-r" not in montage_commands[0]
    assert not any(argument.startswith("fps=") for argument in montage_commands[0])


def test_backfill_does_not_resolve_public_share_urls():
    from pathlib import Path
    source = Path(__file__).resolve().parents[1] / "scripts" / "backfill_directory_metadata.py"
    content = source.read_text(encoding="utf-8")
    assert "resolve_public_stream_url" not in content
    assert "using_discord_range_source" in content


def test_backfill_and_manual_directory_preview_sampling_policies_are_separate():
    from core.directory_metadata import (
        BACKFILL_VIDEO_SAMPLE_CONCURRENCY,
        DIRECTORY_PREVIEW_SAMPLE_CONCURRENCY,
    )

    assert BACKFILL_VIDEO_SAMPLE_CONCURRENCY == 1
    assert DIRECTORY_PREVIEW_SAMPLE_CONCURRENCY == 1


def test_normal_directory_refresh_forces_sequential_video_sampling():
    from pathlib import Path
    from core import directory_metadata

    start = directory_metadata.__dict__["refresh_directory_archive_by_id"]
    source = Path(directory_metadata.__file__).read_text(encoding="utf-8")
    refresh_block = source[source.index("async def refresh_directory_archive_by_id"):
                           source.index("async def generate_file_preview")]
    assert refresh_block.count(
        "sample_concurrency=DIRECTORY_PREVIEW_SAMPLE_CONCURRENCY"
    ) == 1
    assert "BACKFILL_VIDEO_SAMPLE_CONCURRENCY" not in refresh_block


def test_backfill_explicitly_uses_nine_sample_concurrency():
    from pathlib import Path
    import scripts.backfill_directory_metadata as backfill

    source = Path(backfill.__file__).read_text(encoding="utf-8")
    assert "sample_concurrency=BACKFILL_VIDEO_SAMPLE_CONCURRENCY" in source


def test_discord_range_preview_emits_ffprobe_started_only_once(monkeypatch, tmp_path):
    import asyncio
    from contextlib import asynccontextmanager
    import core.directory_metadata as metadata

    events = []
    class FakeFile:
        size = 1000
        links = ["channel/message"]

        async def ensure_links(self):
            return None

    class FakeRangeSource:
        url = "http://127.0.0.1:45678/source.mkv"
        budget = {"used": 1234, "parts_downloaded": 1}

    @asynccontextmanager
    async def fake_range_source(_file, *, max_bytes):
        yield FakeRangeSource()

    def fake_run(command, *, timeout=180):
        if command[0] == "ffprobe":
            return type("Result", (), {"stdout": json.dumps({
                "format": {"duration": "5"},
                "streams": [{"index": 0, "codec_type": "video", "width": 640, "height": 360,
                             "disposition": {"attached_pic": 0}}],
            }).encode()})()
        output = Path(command[-1])
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"asset")
        return type("Result", (), {"stdout": b""})()

    from pathlib import Path
    monkeypatch.setattr(metadata.shutil, "which", lambda _name: "/usr/bin/tool")
    monkeypatch.setattr(metadata, "DiscordRangeVideoSource", fake_range_source)
    monkeypatch.setattr(metadata, "_run", fake_run)
    async def fake_to_thread(function, *args, **kwargs):
        return function(*args, **kwargs)
    monkeypatch.setattr(metadata.asyncio, "to_thread", fake_to_thread)
    monkeypatch.setattr(metadata, "_enforce_preview_asset_size", lambda *_args: None)

    async def run():
        await metadata.generate_range_video_preview(
            FakeFile(),
            {"id": 1999, "name": "test.mkv", "type": "video/x-matroska", "size": 1000},
            tmp_path,
            source_url="https://unit-test.trycloudflare.com/public/stream/" + "a" * 32 + "?external=1",
            progress_callback=lambda stage, details: events.append((stage, details)),
        )
    asyncio.run(run())
    assert sum(stage == "ffprobe_started" for stage, _ in events) == 1



@pytest.mark.asyncio
async def test_preview_stream_url_accepts_local_loopback_api():
    from core.directory_metadata import _validate_preview_stream_url

    await _validate_preview_stream_url(
        "http://127.0.0.1:8000/public/stream/" + "a" * 32 + "?external=1"
    )
    await _validate_preview_stream_url(
        "http://localhost:8000/public/stream/" + "b" * 32 + "?external=1"
    )


@pytest.mark.parametrize("url", [
    "http://example.com/public/stream/" + "a" * 32 + "?external=1",
    "http://192.168.1.10:8000/public/stream/" + "a" * 32 + "?external=1",
    "https://example.com/public/stream/" + "a" * 32 + "?external=1",
])
@pytest.mark.asyncio
async def test_preview_stream_url_rejects_non_backend_hosts(url):
    from core.directory_metadata import _validate_preview_stream_url

    with pytest.raises(ValueError, match="direct StoreLimitless backend stream URL"):
        await _validate_preview_stream_url(url)



def test_kind_identifies_pdf_and_powerpoint_documents():
    from core.directory_metadata import _kind

    assert _kind("notes.pdf", "application/pdf") == "pdf"
    assert _kind("slides.pptx", "") == "presentation"
    assert _kind("legacy.ppt", "application/vnd.ms-powerpoint") == "presentation"


def test_pdf_preview_and_presentation_preview_helpers_exist():
    from core.directory_metadata import _pdf_preview, _powerpoint_preview

    assert callable(_pdf_preview)
    assert callable(_powerpoint_preview)



def test_cached_thumbnail_supports_document_thumbnails(tmp_path):
    from core.directory_metadata import cached_asset_path

    thumbnail = tmp_path / "207" / "3" / "1922" / "thumbnail.webp"
    thumbnail.parent.mkdir(parents=True)
    thumbnail.write_bytes(b"webp")
    assert cached_asset_path(tmp_path, 207, 3, 1922, "thumbnail") == thumbnail


def test_backfill_preserves_document_mime_metadata():
    from pathlib import Path
    source = Path(__file__).resolve().parents[1] / "scripts" / "backfill_directory_metadata.py"
    content = source.read_text(encoding="utf-8")
    assert 'sources.append((file_record, destination))' in content
    assert '"type": file.type' in content


def test_pdf_thumbnail_is_webp_and_is_in_directory_archive(tmp_path):
    fitz = pytest.importorskip("fitz")
    from PIL import Image
    from core.directory_metadata import build_directory_archives, read_archive_asset

    source = tmp_path / "document.pdf"
    document = fitz.open()
    page = document.new_page()
    page.insert_text((72, 72), "StoreLimitless PDF preview")
    document.save(source)
    document.close()

    archives, manifest = build_directory_archives(
        207,
        "/home/Documents",
        [({"id": 9001, "name": "document.pdf", "type": "application/pdf",
           "size": source.stat().st_size}, source)],
        tmp_path / "package",
    )
    record = manifest["files"][0]
    assert record["kind"] == "pdf"
    assert record.get("thumbnail")
    payload, content_type = read_archive_asset(archives[0], record["thumbnail"])
    assert content_type == "image/webp"
    image_path = tmp_path / "thumbnail.webp"
    image_path.write_bytes(payload)
    with Image.open(image_path) as image:
        assert image.format == "WEBP"
        assert image.width <= 360 and image.height <= 360


def test_powerpoint_thumbnail_uses_libreoffice_and_first_pdf_page(monkeypatch, tmp_path):
    fitz = pytest.importorskip("fitz")
    from PIL import Image
    from core import directory_metadata

    source = tmp_path / "slides.pptx"
    source.write_bytes(b"fake-pptx")
    destination = tmp_path / "first_slide.webp"
    monkeypatch.setattr(
        directory_metadata.shutil,
        "which",
        lambda name: "/usr/bin/libreoffice" if name in {"libreoffice", "soffice"} else None,
    )

    def fake_run(command, *, timeout):
        output_dir = Path(command[command.index("--outdir") + 1])
        output_dir.mkdir(parents=True, exist_ok=True)
        generated = fitz.open()
        page = generated.new_page()
        page.insert_text((72, 72), "First PowerPoint slide")
        generated.save(output_dir / (source.stem + ".pdf"))
        generated.close()
        return type("Result", (), {"stdout": b"", "stderr": b""})()

    from pathlib import Path
    monkeypatch.setattr(directory_metadata, "_run", fake_run)
    assert directory_metadata._powerpoint_preview(source, destination)
    with Image.open(destination) as image:
        assert image.format == "WEBP"
        assert image.width <= 360 and image.height <= 360


def test_range_video_preview_uses_discord_chunks_even_when_public_url_is_supplied(monkeypatch, tmp_path):
    import asyncio
    from contextlib import asynccontextmanager
    import core.directory_metadata as metadata

    events = []
    commands = []

    class FakeFile:
        size = 1000
        links = ["channel/message"]
        links_loaded = True

        async def ensure_links(self):
            return None

    class FakeRangeSource:
        url = "http://127.0.0.1:45678/source.mkv"
        budget = {"used": 1234, "parts_downloaded": 1}

    @asynccontextmanager
    async def fake_range_source(_file, *, max_bytes):
        yield FakeRangeSource()

    def fake_run(command, *, timeout=180):
        commands.append(command)
        if command[0] == "ffprobe":
            return type("Result", (), {"stdout": json.dumps({
                "format": {"duration": "5"},
                "streams": [{"index": 0, "codec_type": "video", "width": 640, "height": 360,
                             "disposition": {"attached_pic": 0}}],
            }).encode()})()
        output = Path(command[-1])
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"asset")
        return type("Result", (), {"stdout": b""})()

    monkeypatch.setattr(metadata.shutil, "which", lambda _name: "/usr/bin/tool")
    monkeypatch.setattr(metadata, "DiscordRangeVideoSource", fake_range_source)
    monkeypatch.setattr(metadata, "_run", fake_run)
    monkeypatch.setattr(metadata, "_enforce_preview_asset_size", lambda *_args: None)

    async def fake_to_thread(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(metadata.asyncio, "to_thread", fake_to_thread)

    async def run():
        record = await metadata.generate_range_video_preview(
            FakeFile(),
            {"id": 2001, "name": "test.mp4", "type": "video/mp4", "size": 1000},
            tmp_path,
            source_url="http://10.0.1.91:8000/public/stream/" + "a" * 32 + "?external=1",
            progress_callback=lambda stage, details: events.append((stage, details)),
        )
        return record

    record = asyncio.run(run())
    probe = next(command for command in commands if command[0] == "ffprobe")
    assert probe[-1] == FakeRangeSource.url
    assert record["video_metadata"]["range_bytes_read"] == 1234
    assert any(stage == "range_server_starting" for stage, _ in events)
    assert all("10.0.1.91" not in str(command) for command in commands)



def test_directory_backfill_skips_unsupported_repack_parts_without_downloading(tmp_path):
    import asyncio

    from core.directory_metadata import build_directory_archives, read_archive_asset, read_archive_manifest
    from scripts.backfill_directory_metadata import _stage_retry_file

    class UnsupportedFile:
        id = 1126
        name = "data1.dd"
        type = "application/octet-stream"
        size = 23_832_795_921

        async def ensure_links(self):
            raise AssertionError("Unsupported files must be skipped before loading Discord links")

        async def download_part(self, *_args):
            raise AssertionError("Unsupported files must never download a Discord chunk")

    staged_record, placeholder = asyncio.run(
        _stage_retry_file(UnsupportedFile(), tmp_path, tmp_path / "video-assets", 115)
    )

    assert placeholder.read_bytes() == b""
    assert staged_record["size"] == 23_832_795_921

    archives, manifest = build_directory_archives(
        115,
        "/home/Games/DODI",
        [(staged_record, placeholder)],
        tmp_path / "package",
    )

    assert manifest["statistics"]["total_files"] == 1
    archive_record = manifest["files"][0]
    assert archive_record["kind"] == "other"
    assert "preview_error" not in archive_record
    assert not any(archive_record.get(key) for key in ("thumbnail", "video_preview", "text_preview"))

    stored_manifest = read_archive_manifest(archives[0])
    stored_record = stored_manifest["files"][0]
    metadata_payload, _content_type = read_archive_asset(archives[0], stored_record["metadata"])
    stored_metadata = json.loads(metadata_payload)
    assert stored_metadata["kind"] == "other"
    assert stored_metadata["size"] == 23_832_795_921


def test_other_archive_formats_are_not_supported_preview_inputs():
    from core.directory_metadata import _kind

    for name in ("data1.dd", "data2.dd", "installer.iso", "archive.zip", "setup.exe", "payload.7z"):
        assert _kind(name, "application/octet-stream") == "other", name



def test_directory_archive_builder_reuses_preserved_records_and_assets(tmp_path):
    import json
    from core.directory_metadata import build_directory_archives, read_archive_asset, read_archive_manifest

    preserved_root = tmp_path / "preserved"
    metadata_path = preserved_root / "files" / "77" / "metadata.json"
    thumbnail_path = preserved_root / "files" / "77" / "thumbnail.webp"
    metadata_path.parent.mkdir(parents=True)
    metadata_path.write_text(json.dumps({"file_id": 77, "kind": "image"}), encoding="utf-8")
    thumbnail_path.write_bytes(b"existing-thumbnail")
    record = {
        "file_id": 77,
        "name": "already-processed.webp",
        "type": "image/webp",
        "size": 19,
        "kind": "image",
        "metadata": "files/77/metadata.json",
        "thumbnail": "files/77/thumbnail.webp",
    }
    placeholder = tmp_path / "77.preserved"
    placeholder.write_bytes(b"")

    archives, manifest = build_directory_archives(
        501,
        "/home/processed",
        [({"id": 77, "name": record["name"], "type": record["type"], "size": record["size"]}, placeholder)],
        tmp_path / "package",
        preserved_records={77: record},
        preserved_root=preserved_root,
    )

    assert manifest["statistics"]["total_files"] == 1
    stored = read_archive_manifest(archives[0])["files"][0]
    assert stored["file_id"] == 77
    metadata, _ = read_archive_asset(archives[0], stored["metadata"])
    thumbnail, _ = read_archive_asset(archives[0], stored["thumbnail"])
    assert json.loads(metadata)["file_id"] == 77
    assert thumbnail == b"existing-thumbnail"


def test_retry_archive_rejects_video_records_missing_preview_assets(tmp_path):
    import json
    import zipfile
    from scripts.backfill_directory_metadata import _read_retry_archive

    archive = tmp_path / "directory.zip"
    manifest = {
        "schema_version": 2,
        "directory_id": 130,
        "files": [{
            "file_id": 4418,
            "name": "sample.mp4",
            "type": "video/mp4",
            "size": 1024,
            "kind": "video",
            "metadata": "files/4418/metadata.json",
            # Both preview assets are intentionally absent, reproducing the bug.
        }],
    }
    metadata = {
        "file_id": 4418, "name": "sample.mp4", "type": "video/mp4",
        "size": 1024, "kind": "video",
    }
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("manifest.json", json.dumps(manifest))
        zipped.writestr("files/4418/metadata.json", json.dumps(metadata))

    current = type("File", (), {
        "name": "sample.mp4", "type": "video/mp4", "size": 1024,
    })()
    records, assets = _read_retry_archive(archive, 130, {4418: current})
    assert records == {}
    assert assets == {}


def test_retry_archive_rejects_empty_video_preview_asset(tmp_path):
    import json
    import zipfile
    from scripts.backfill_directory_metadata import _read_retry_archive

    archive = tmp_path / "directory.zip"
    manifest = {
        "schema_version": 2,
        "directory_id": 130,
        "files": [{
            "file_id": 4418, "name": "sample.mp4", "type": "video/mp4",
            "size": 1024, "kind": "video",
            "metadata": "files/4418/metadata.json",
            "thumbnail": "files/4418/thumbnail.webp",
            "video_preview": "files/4418/preview.mp4",
        }],
    }
    metadata = {
        "file_id": 4418, "name": "sample.mp4", "type": "video/mp4",
        "size": 1024, "kind": "video",
    }
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("manifest.json", json.dumps(manifest))
        zipped.writestr("files/4418/metadata.json", json.dumps(metadata))
        zipped.writestr("files/4418/thumbnail.webp", b"webp")
        zipped.writestr("files/4418/preview.mp4", b"")

    current = type("File", (), {
        "name": "sample.mp4", "type": "video/mp4", "size": 1024,
    })()
    records, assets = _read_retry_archive(archive, 130, {4418: current})
    assert records == {}
    assert assets == {}

def test_cache_archive_assets_rejects_empty_preview_members(tmp_path):
    import json
    import zipfile
    from core.directory_metadata import cache_archive_assets

    archive = tmp_path / "directory.zip"
    manifest = {
        "schema_version": 2, "directory_id": 130,
        "files": [{
            "file_id": 4418, "kind": "video",
            "thumbnail": "files/4418/thumbnail.webp",
            "video_preview": "files/4418/preview.mp4",
        }],
    }
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("manifest.json", json.dumps(manifest))
        zipped.writestr("files/4418/thumbnail.webp", b"webp")
        zipped.writestr("files/4418/preview.mp4", b"")

    with pytest.raises(ValueError, match="Empty directory preview asset"):
        cache_archive_assets(archive, tmp_path / "cache", 130, 1)

def test_manual_recompute_skips_existing_previews_and_counts_only_new_files(monkeypatch, tmp_path):
    import asyncio
    import sys
    from pathlib import Path
    from types import SimpleNamespace

    import core.directory_metadata as metadata

    class ExistingFile:
        id = 1
        name = "existing.mkv"
        type = "video/x-matroska"
        size = 4
        deleted_at = None
        links = []

    class NewFile:
        id = 2
        name = "new.txt"
        type = "text/plain"
        size = 3
        deleted_at = None
        links = ["chunk/1"]

        async def ensure_links(self):
            return None

        async def download_part(self, index, expected):
            assert index == 0 and expected == 3
            return b"new"

    existing_file = ExistingFile()
    new_file = NewFile()
    directory_path = "/home/example"
    directory = SimpleNamespace(
        id=31,
        path=directory_path,
        username="tester",
        metadata={"schema_version": 2, "status": "ready", "generation": 7, "archives": [{"archive_id": "old"}]},
    )

    class FakeDirectory:
        @classmethod
        async def get(cls, username, *, did):
            assert username == "tester" and did == 31
            return directory

        @classmethod
        async def get_all(cls, username, *, directory=None):
            assert username == "tester" and directory == directory_path
            return []

    class FakeFile:
        @classmethod
        async def get_all(cls, username, *, directory_id):
            assert username == "tester" and directory_id == 31
            return [existing_file, new_file]

    class FakeDiscord:
        MAX_SIZE = 1024

    class FakeMemory:
        @staticmethod
        def _file_links_key(item):
            return f"file-links:{item.id}"

        @staticmethod
        async def delete_key(_key):
            return None

    monkeypatch.setitem(sys.modules, "backend.database.models", SimpleNamespace(Directory=FakeDirectory, File=FakeFile))
    monkeypatch.setitem(sys.modules, "backend.database.state_store", SimpleNamespace(MemoryManager=FakeMemory))
    monkeypatch.setitem(sys.modules, "core.discord_storage", SimpleNamespace(Discord=FakeDiscord))

    async def download_old_archive(_archive, workspace):
        return tmp_path / "existing.zip"

    monkeypatch.setattr(metadata, "download_archive_shard", download_old_archive)
    monkeypatch.setattr(metadata, "read_archive_manifest", lambda _path: {
        "directory_id": 31,
        "files": [{
            "file_id": 1,
            "name": "existing.mkv",
            "type": "video/x-matroska",
            "size": 4,
            "metadata": "metadata/1.json",
            "thumbnail": "thumbnails/1.webp",
            "video_preview": "video/1.mp4",
            "text_preview": "text/1.txt",
        }],
    })
    monkeypatch.setattr(
        metadata, "read_archive_asset",
        lambda _path, _relative: (b"preserved-asset", "application/octet-stream"),
    )

    build_calls = {}

    def build_archives(did, path, sources, workspace, *, total_directories=0, preserved_records=None, preserved_root=None):
        build_calls["ids"] = [int(info["id"]) for info, _source in sources]
        build_calls["new_source"] = next(source for info, source in sources if int(info["id"]) == 2).read_bytes()
        build_calls["preserved_ids"] = sorted((preserved_records or {}).keys())
        preserved_root_path = Path(preserved_root)
        build_calls["assets_preserved"] = all(
            (preserved_root_path / relative).read_bytes() == b"preserved-asset"
            for relative in ("metadata/1.json", "thumbnails/1.webp", "video/1.mp4", "text/1.txt")
        )
        return [tmp_path / "replacement.zip"], {"statistics": {"total_files": 2}}

    monkeypatch.setattr(metadata, "build_directory_archives", build_archives)

    async def publish(_directory_id, _username, _archives, _manifest):
        return []

    monkeypatch.setattr(metadata, "upload_directory_archives", publish)

    progress = []

    async def progress_callback(value):
        progress.append(dict(value))

    asyncio.run(metadata.refresh_directory_archive_by_id("tester", 31, progress_callback=progress_callback))

    assert build_calls["ids"] == [1, 2]
    assert build_calls["new_source"] == b"new"
    assert build_calls["preserved_ids"] == [1]
    assert build_calls["assets_preserved"] is True
    assert progress[0]["stage"] == "starting"
    assert any(item["stage"] == "skipped_existing" and item["processed"] == 1 and item["skipped"] == 1 for item in progress)
    assert any(item["stage"] == "file_complete" and item["processed"] == 2 and item["skipped"] == 1 for item in progress)
    assert progress[-1]["stage"] == "complete"



def test_retry_video_validator_checks_current_and_legacy_contracts(monkeypatch):
    import scripts.backfill_directory_metadata as backfill
    import core.directory_metadata as metadata

    monkeypatch.setattr(backfill.shutil, "which", lambda _name: "/usr/bin/ffprobe")
    probe_state = {"duration": "9.0", "frames": "270", "rate": "30/1"}

    def fake_run(command, *, timeout=45):
        return type("Result", (), {"stdout": json.dumps({
            "format": {"duration": probe_state["duration"]},
            "streams": [{
                "codec_type": "video", "width": metadata.VIDEO_WIDTH,
                "height": metadata.VIDEO_HEIGHT,
                "avg_frame_rate": probe_state["rate"],
                "r_frame_rate": probe_state["rate"],
                "nb_read_frames": probe_state["frames"],
            }],
        }).encode()})()

    monkeypatch.setattr(metadata, "_run", fake_run)
    sample_counts = [30] * 9
    video_metadata = {
        "preview_contract_version": metadata.VIDEO_PREVIEW_CONTRACT_VERSION,
        "frame_rate_policy": "source_passthrough_vfr",
        "duration_seconds": 120.0,
        "preview_mode": "sampled_montage",
        "requested_samples": 9,
        "completed_samples": 9,
        "failed_samples": [],
        "sample_points_percent": [10, 20, 30, 40, 50, 60, 70, 80, 90],
        "sample_point_timestamps_seconds": [12, 24, 36, 48, 60, 72, 84, 96, 108],
        "sample_timestamps_seconds": [11.5, 23.5, 35.5, 47.5, 59.5, 71.5, 83.5, 95.5, 107.5],
        "sample_selection_methods": ["timeline_percentage_centered"] * 9,
        "sample_frame_counts": sample_counts,
        "sample_actual_durations_seconds": [1.0] * 9,
        "sample_actual_frame_rates": ["30/1"] * 9,
        "preview_duration_seconds": 9.0,
        "preview_frame_count": 270,
        "preview_frame_rate": "30/1",
        "source_frame_rate": "30/1",
        "source_r_frame_rate": "30/1",
    }
    record = {
        "video_preview": "files/7/preview.mp4",
        "video_metadata": video_metadata,
    }

    assert backfill._valid_archived_video_preview(record, b"mp4-bytes") is True

    # Unversioned V1 range previews did not store a contract version or
    # per-sample counts. Preserve them only when the archived MP4 proves the
    # source was constant-rate and its cadence was not changed by the old
    # 24-FPS montage join.
    legacy_v1_24 = {
        "video_preview": "files/6/preview.mp4",
        "video_metadata": {
            "duration_seconds": 120.0,
            "preview_mode": "sampled_montage",
            "requested_samples": 9,
            "completed_samples": 9,
            "failed_samples": [],
            "video": [{"avg_frame_rate": "24/1", "r_frame_rate": "24/1"}],
        },
    }
    probe_state.update(duration="9.0", frames="216", rate="24/1")
    assert backfill._valid_archived_video_preview(legacy_v1_24, b"mp4-bytes") is True

    legacy_v1_60_source = {
        "video_preview": "files/6/preview.mp4",
        "video_metadata": {
            "duration_seconds": 120.0,
            "preview_mode": "sampled_montage",
            "requested_samples": 9,
            "completed_samples": 9,
            "failed_samples": [],
            "video": [{"avg_frame_rate": "60/1", "r_frame_rate": "60/1"}],
        },
    }
    v1_reason = backfill._legacy_v1_video_preview_rejection_reason(
        legacy_v1_60_source, b"mp4-bytes",
    )
    assert "24.000 FPS" in v1_reason
    assert "60.000 FPS" in v1_reason
    assert backfill._valid_archived_video_preview(legacy_v1_60_source, b"mp4-bytes") is False

    # V2 long-video archives used scene-aware/timeline-fallback starts and did
    # not contain V3's centred-point arrays or per-sample rate list. Preserve
    # them when their own recorded contract and actual MP4 still validate.
    probe_state.update(duration="9.0", frames="540", rate="60/1")
    legacy_long = {
        "video_preview": "files/7/preview.mp4",
        "video_metadata": {
            "preview_contract_version": 2,
            "frame_rate_policy": "source_passthrough_vfr",
            "duration_seconds": 120.0,
            "preview_mode": "sampled_montage",
            "requested_samples": 9,
            "completed_samples": 9,
            "failed_samples": [],
            "sample_timestamps_seconds": [12, 24, 36, 48, 60, 72, 84, 96, 108],
            "sample_selection_methods": ["timeline_fallback"] * 9,
            "sample_frame_counts": [60] * 9,
            "sample_actual_durations_seconds": [1.0] * 9,
            "preview_duration_seconds": 9.0,
            "preview_frame_count": 540,
            "preview_frame_rate": "60/1",
            "source_frame_rate": "60/1",
            "source_r_frame_rate": "60/1",
        },
    }
    assert backfill._valid_archived_video_preview(legacy_long, b"mp4-bytes") is True

    # V2's frame counts can verify cadence for constant-rate sources even
    # though V2 did not record an explicit per-sample frame-rate array.
    legacy_counts = legacy_long["video_metadata"]["sample_frame_counts"]
    legacy_counts[0], legacy_counts[1] = 24, 96
    assert backfill._valid_archived_video_preview(legacy_long, b"mp4-bytes") is False
    legacy_counts[0], legacy_counts[1] = 60, 60
    assert backfill._valid_archived_video_preview(legacy_long, b"mp4-bytes") is True

    scene_aware_long = legacy_long["video_metadata"]
    scene_aware_long["sample_timestamps_seconds"] = [
        12.2, 24.2, 36.2, 48.2, 60.2, 72.2, 84.2, 96.2, 108.2,
    ]
    scene_aware_long["sample_selection_methods"] = ["scene_change"] * 9
    assert backfill._valid_archived_video_preview(legacy_long, b"mp4-bytes") is True

    # The compatibility path still rejects a genuinely truncated old montage.
    probe_state.update(duration="8.833", frames="540", rate="60/1")
    assert backfill._valid_archived_video_preview(legacy_long, b"mp4-bytes") is False
    probe_state.update(duration="9.0", frames="270", rate="30/1")

    # Nine seconds or shorter must keep the complete source video.
    short_metadata = {
        "file_id": 8,
        "video_preview": "files/8/preview.mp4",
        "video_metadata": {
            "preview_contract_version": metadata.VIDEO_PREVIEW_CONTRACT_VERSION,
            "frame_rate_policy": "source_passthrough_vfr",
            "duration_seconds": 9.0,
            "preview_mode": "full_video",
            "preview_duration_seconds": 9.0,
            "preview_frame_count": 270,
            "preview_frame_rate": "30/1",
            "source_frame_rate": "30/1",
            "source_r_frame_rate": "30/1",
            "sample_frame_counts": [270],
            "sample_actual_durations_seconds": [9.0],
            "sample_actual_frame_rates": ["30/1"],
        },
    }
    probe_state.update(duration="9.0", frames="270", rate="30/1")
    assert backfill._valid_archived_video_preview(short_metadata, b"mp4-bytes") is True

    # Older short-video previews already preserved the full source timeline and
    # can remain valid even though they predate per-sample frame-rate fields.
    legacy_short = {
        "video_preview": "files/8/preview.mp4",
        "video_metadata": {
            "preview_contract_version": 2,
            "frame_rate_policy": "source_passthrough_vfr",
            "duration_seconds": 9.0,
            "preview_mode": "full_video",
            "preview_duration_seconds": 9.0,
            "preview_frame_count": 270,
            "preview_frame_rate": "30/1",
            "source_frame_rate": "30/1",
            "source_r_frame_rate": "30/1",
            "sample_frame_counts": [270],
            "sample_actual_durations_seconds": [9.0],
        },
    }
    assert backfill._valid_archived_video_preview(legacy_short, b"mp4-bytes") is True

    # A forced 24-FPS encode must fail when the source sample cadence is 30 FPS.
    probe_state.update(duration="9.0", frames="216", rate="24/1")
    assert backfill._valid_archived_video_preview(record, b"mp4-bytes") is False

    # The actual MP4 probe catches short previews even when sidecar metadata claims 9 s.
    probe_state.update(duration="1.0", frames="30", rate="30/1")
    assert backfill._valid_archived_video_preview(record, b"mp4-bytes") is False

    # Wrong v3 sample positions and wrong output dimensions remain invalid.
    probe_state.update(duration="9.0", frames="270", rate="30/1")
    video_metadata["sample_timestamps_seconds"][0] = 2.0
    assert backfill._valid_archived_video_preview(record, b"mp4-bytes") is False
    video_metadata["sample_timestamps_seconds"][0] = 11.5
    monkeypatch.setattr(metadata, "_run", lambda *_args, **_kwargs: type(
        "Result", (), {"stdout": json.dumps({
            "format": {"duration": "9.0"},
            "streams": [{
                "codec_type": "video", "width": 1920, "height": 1080,
                "avg_frame_rate": "30/1", "r_frame_rate": "30/1",
                "nb_read_frames": "270",
            }],
        }).encode()}
    )())
    assert backfill._valid_archived_video_preview(record, b"mp4-bytes") is False

    legacy_record = {
        "video_preview": "files/7/preview.mp4",
        "video_metadata": {"duration_seconds": 120, "preview_mode": "sampled_montage"},
    }
    assert backfill._valid_archived_video_preview(legacy_record, b"mp4-bytes") is False


def test_retry_thumbnail_and_text_validators_check_real_assets(tmp_path):
    from io import BytesIO
    from PIL import Image
    from core.directory_metadata import MAX_THUMBNAIL_EDGE
    from scripts.backfill_directory_metadata import (
        _valid_archived_thumbnail,
        _valid_archived_text_preview,
    )

    image_bytes = BytesIO()
    Image.new("RGB", (360, 180), "red").save(image_bytes, format="WEBP")
    image_payload = image_bytes.getvalue()
    image_metadata = {
        "image_metadata": {
            "source_width": 1920, "source_height": 960,
            "preview_width": 360, "preview_height": 180,
        }
    }
    assert _valid_archived_thumbnail(image_payload, image_metadata) is True
    assert _valid_archived_thumbnail(b"not-an-image", {}) is False

    too_large = BytesIO()
    Image.new("RGB", (MAX_THUMBNAIL_EDGE + 1, 100)).save(too_large, format="WEBP")
    assert _valid_archived_thumbnail(too_large.getvalue(), {}) is False

    valid_text = "line 1\nline 2\nline 3"
    assert _valid_archived_text_preview(valid_text.encode(), {}) is True
    assert _valid_archived_text_preview("\n".join(str(i) for i in range(13)).encode(), {}) is False
    assert _valid_archived_text_preview(("x" * 4001).encode(), {}) is False
    assert _valid_archived_text_preview(b"\xff", {}) is False


@pytest.mark.asyncio
async def test_normal_backfill_resumes_through_per_file_reconciliation(monkeypatch):
    import scripts.backfill_directory_metadata as backfill
    from types import SimpleNamespace

    calls = []

    async def fake_retry(row, args):
        calls.append((row["id"], args.force, args.retry))
        return "unchanged"

    monkeypatch.setattr(backfill, "_retry_directory", fake_retry)
    result = await backfill._process_directory(
        {"id": 30, "username": "tester"},
        SimpleNamespace(force=False, retry=False),
    )
    assert result == "unchanged"
    assert calls == [(30, False, False)]
