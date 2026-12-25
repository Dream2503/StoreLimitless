import json
import zipfile

import pytest

from core.directory_metadata import (
    build_directory_archives,
    cache_archive_assets,
    cached_asset_path,
    read_archive_asset,
    read_archive_manifest,
)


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

    with pytest.raises(RuntimeError, match="Video preview generation requires ffmpeg, ffprobe"):
        _require_video_tools([{"name": "clip.mp4"}])
    with pytest.raises(RuntimeError, match="Video preview generation requires ffmpeg, ffprobe"):
        _require_video_tools([{"name": "opaque.bin", "type": "video/x-matroska"}])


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
