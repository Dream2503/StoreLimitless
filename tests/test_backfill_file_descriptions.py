"""Tests for fast and safe file-description backfill decisions."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from scripts import backfill_file_descriptions as backfill


@pytest.mark.parametrize(
    ("name", "mime_type"),
    [
        ("COD01 - Call of Duty.zip", "application/zip"),
        ("dev-cod2.iso", "application/x-iso9660-image"),
        ("data1.dd", "application/octet-stream"),
        ("Setup.exe", "application/vnd.microsoft.portable-executable"),
        ("archive.7z", "application/x-7z-compressed"),
        ("payload.bin", "application/octet-stream"),
    ],
)
def test_unsupported_formats_are_skipped_before_any_download(name, mime_type):
    assert backfill._metadata_kind(name, mime_type) is None


@pytest.mark.parametrize(
    ("name", "mime_type", "expected"),
    [
        ("cover.png", "application/octet-stream", "image"),
        ("no-extension", "image/jpeg", "image"),
        ("clip.mkv", "application/octet-stream", "video"),
        ("no-extension", "video/mp4", "video"),
        ("song.flac", "application/octet-stream", "media"),
        ("no-extension", "audio/mpeg", "media"),
        ("manual.pdf", "application/octet-stream", "pdf"),
        ("slides.pptx", "application/octet-stream", "pptx"),
        ("notes.md", "application/octet-stream", "text"),
        ("verify.bat", "application/octet-stream", "text"),
        ("setup.inf", "application/octet-stream", "text"),
        ("checksums.md5", "application/octet-stream", "text"),
        ("disc.cue", "application/octet-stream", "text"),
        ("command.cmd", "application/octet-stream", "text"),
        ("no-extension", "text/plain", "text"),
    ],
)
def test_supported_formats_keep_their_existing_metadata_paths(name, mime_type, expected):
    assert backfill._metadata_kind(name, mime_type) == expected


def test_video_only_and_unsupported_rows_do_not_require_local_discord_runtime():
    rows = [
        {"name": "clip.mkv", "type": "video/x-matroska"},
        {"name": "backup.zip", "type": "application/zip"},
    ]

    assert backfill._needs_discord_runtime(rows) is False


@pytest.mark.parametrize(
    "row",
    [
        {"name": "cover.png", "type": "image/png"},
        {"name": "paper.pdf", "type": "application/pdf"},
        {"name": "notes.txt", "type": "text/plain"},
        {"name": "song.mp3", "type": "audio/mpeg"},
    ],
)
def test_non_video_supported_rows_still_require_discord_runtime(row):
    assert backfill._needs_discord_runtime([row]) is True


def test_file_model_kwargs_use_lazy_link_hydration_without_account_cache():
    row = {
        "id": 86,
        "directory_id": 10,
        "username": "owner",
        "name": "clip.mp4",
        "type": "video/mp4",
        "size": 123456,
        "description": None,
        "public_slug": "a" * 32,
        "modified_at": "2026-12-26T10:00:00+00:00",
        "total_parts": 13,
    }

    values = backfill._file_model_kwargs(row)

    assert values == {
        "id": 86,
        "directory_id": 10,
        "name": "clip.mp4",
        "type": "video/mp4",
        "size": 123456,
        "description": None,
        "modified_at": "2026-12-26T10:00:00+00:00",
        "links": [],
        "links_loaded": False,
        "cached_part_count": 13,
        "username": "owner",
        "public_slug": "a" * 32,
    }


def test_parallel_part_downloader_preserves_order_and_caps_concurrency(tmp_path):
    class FakeFile:
        id = 100
        size = 18
        links = ["p0", "p1", "p2", "p3", "p4"]
        active = 0
        max_active = 0

        async def ensure_links(self):
            return None

        async def download_part(self, index, expected_size):
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            try:
                await asyncio.sleep(0.01)
                return bytes([65 + index]) * expected_size
            finally:
                self.active -= 1

    file = FakeFile()
    destination = tmp_path / "assembled.bin"

    asyncio.run(backfill._download_file(file, destination, 4, max_concurrency=3))

    assert destination.read_bytes() == b"A" * 4 + b"B" * 4 + b"C" * 4 + b"D" * 4 + b"E" * 2
    assert file.max_active == 3


def test_parallel_part_downloader_checks_chunk_references_before_network(tmp_path):
    class FakeFile:
        id = 101
        size = 9
        links = ["only-one"]

        async def ensure_links(self):
            return None

        async def download_part(self, *_args):
            raise AssertionError("A malformed file must fail before a storage download")

    with pytest.raises(OSError, match="expected 3"):
        asyncio.run(backfill._download_file(FakeFile(), tmp_path / "unused.bin", 4, max_concurrency=3))


def test_parallel_part_downloader_rejects_short_chunk_response(tmp_path):
    class FakeFile:
        id = 102
        size = 8
        links = ["p0", "p1"]

        async def ensure_links(self):
            return None

        async def download_part(self, index, expected_size):
            return b"x" * (expected_size - 1) if index == 1 else b"a" * expected_size

    with pytest.raises(OSError, match="chunk 2: received 3 of 4 bytes"):
        asyncio.run(backfill._download_file(FakeFile(), tmp_path / "short.bin", 4, max_concurrency=2))


def test_parallel_part_downloader_rejects_non_positive_chunk_size(tmp_path):
    class FakeFile:
        id = 103
        size = 0
        links = []

    with pytest.raises(ValueError, match="chunk size must be positive"):
        asyncio.run(backfill._download_file(FakeFile(), tmp_path / "bad.bin", 0))


def test_image_description_keeps_existing_width_height_and_format_shape(tmp_path):
    from PIL import Image

    source = tmp_path / "image.png"
    Image.new("RGB", (320, 180)).save(source)

    assert backfill.describe_file(source, "image.png", "image/png") == {
        "width": 320,
        "height": 180,
        "format": "png",
    }


def test_video_metadata_keeps_only_dimensions_and_duration(tmp_path, monkeypatch):
    source = tmp_path / "video.mp4"
    source.write_bytes(b"not-read-by-mock-ffprobe")
    payload = {
        "format": {"duration": "2586.644"},
        "streams": [{
            "codec_type": "video",
            "width": 1920,
            "height": 1080,
            "codec_name": "hevc",
        }],
    }

    class Result:
        stdout = __import__("json").dumps(payload)

    monkeypatch.setattr(backfill.shutil, "which", lambda _name: "/usr/bin/ffprobe")
    monkeypatch.setattr(backfill.subprocess, "run", lambda *_args, **_kwargs: Result())

    assert backfill._probe_media(source) == {
        "width": 1920,
        "height": 1080,
        "duration_seconds": 2586.644,
    }


def test_audio_metadata_keeps_only_duration(tmp_path, monkeypatch):
    source = tmp_path / "audio.mp3"
    source.write_bytes(b"not-read-by-mock-ffprobe")
    payload = {
        "format": {"duration": "198.15"},
        "streams": [{"codec_type": "audio", "codec_name": "mp3", "channels": 2}],
    }

    class Result:
        stdout = __import__("json").dumps(payload)

    monkeypatch.setattr(backfill.shutil, "which", lambda _name: "/usr/bin/ffprobe")
    monkeypatch.setattr(backfill.subprocess, "run", lambda *_args, **_kwargs: Result())

    assert backfill._probe_media(source) == {"duration_seconds": 198.15}


def test_text_description_keeps_existing_line_statistics_shape(tmp_path):
    source = tmp_path / "notes.txt"
    source.write_text("first line\nsecond\n", encoding="utf-8")

    assert backfill.describe_file(source, "notes.txt", "text/plain") == {
        "lines": 2,
        "average_chars_per_line": 8,
    }


def test_presentation_description_counts_only_slide_xml_members(tmp_path):
    import zipfile

    source = tmp_path / "slides.pptx"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("ppt/slides/slide1.xml", "<slide/>")
        archive.writestr("ppt/slides/slide2.xml", "<slide/>")
        archive.writestr("ppt/slides/_rels/slide1.xml.rels", "<rels/>")
        archive.writestr("ppt/notesSlides/notesSlide1.xml", "<notes/>")

    assert backfill.describe_file(source, "slides.pptx", "") == {"slides": 2}


def test_pdf_description_keeps_page_count_shape(tmp_path):
    fitz = pytest.importorskip("fitz")
    source = tmp_path / "document.pdf"
    document = fitz.open()
    document.new_page()
    document.new_page()
    document.save(source)
    document.close()

    assert backfill.describe_file(source, "document.pdf", "application/pdf") == {"pages": 2}



@pytest.mark.parametrize("suffix", [".bat", ".cmd", ".inf", ".md5", ".cue"])
def test_text_sidecar_descriptions_keep_existing_line_statistics_shape(tmp_path, suffix):
    source = tmp_path / f"sidecar{suffix}"
    source.write_text("first line\nsecond\n", encoding="utf-8")

    assert backfill.describe_file(source, source.name, "application/octet-stream") == {
        "lines": 2,
        "average_chars_per_line": 8,
    }
