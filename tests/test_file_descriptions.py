"""Tests for consistent descriptions at file insert/update time."""
from __future__ import annotations

import asyncio

import pytest

from core.file_description import _metadata_kind, describe_file, populate_file_description


@pytest.mark.parametrize("suffix", [".bat", ".cmd", ".inf", ".md5", ".cue"])
def test_text_sidecars_keep_the_existing_description_shape(tmp_path, suffix):
    source = tmp_path / f"manifest{suffix}"
    source.write_text("first line\nsecond line\n", encoding="utf-8")

    assert describe_file(source, source.name, "application/octet-stream") == {
        "lines": 2,
        "average_chars_per_line": 10,
    }


def test_description_is_populated_from_the_local_source(tmp_path):
    class FakeFile:
        name = "notes.md"
        type = "text/markdown"
        description = None

    source = tmp_path / "notes.md"
    source.write_text("hello\nworld!\n", encoding="utf-8")
    file = FakeFile()

    result = asyncio.run(populate_file_description(file, source))

    assert result == {"lines": 2, "average_chars_per_line": 6}
    assert file.description == result


def test_unsupported_files_are_rejected_before_opening_the_source(tmp_path):
    class FakeFile:
        name = "data1.dd"
        type = "application/octet-stream"
        description = None

    file = FakeFile()
    source = tmp_path / "this-large-file-does-not-exist.dd"

    assert asyncio.run(populate_file_description(file, source)) is None
    assert file.description is None
    assert _metadata_kind(file.name, file.type) is None


def test_existing_description_is_preserved_unless_refresh_is_requested(tmp_path):
    class FakeFile:
        name = "notes.txt"
        type = "text/plain"
        description = {"lines": 99, "average_chars_per_line": 99}

    source = tmp_path / "notes.txt"
    source.write_text("new\ncontent\n", encoding="utf-8")
    file = FakeFile()

    assert asyncio.run(populate_file_description(file, source)) == {
        "lines": 99, "average_chars_per_line": 99
    }
    refreshed = asyncio.run(populate_file_description(file, source, overwrite=True))
    assert refreshed == {"lines": 2, "average_chars_per_line": 5}
    assert file.description == refreshed


def test_refreshing_to_unsupported_content_clears_a_stale_description(tmp_path):
    class FakeFile:
        name = "payload.bin"
        type = "application/octet-stream"
        description = {"lines": 12, "average_chars_per_line": 20}

    file = FakeFile()
    source = tmp_path / "payload.bin"

    assert asyncio.run(populate_file_description(file, source, overwrite=True)) is None
    assert file.description is None


@pytest.mark.asyncio
async def test_file_save_calculates_description_before_the_database_insert(tmp_path, monkeypatch):
    from backend.database.models.file import File
    from backend.database.state_store import MemoryManager
    from core import directory_metadata

    source = tmp_path / "readme.txt"
    source.write_text("one\ntwo\n", encoding="utf-8")
    file = File(
        directory_id=10,
        name="readme.txt",
        type="text/plain",
        size=8,
        links=[],
        username="description-test",
    )
    inserted_descriptions = []
    scheduled_previews = []

    async def fake_schedule(username, directory_id, file_id):
        scheduled_previews.append((username, directory_id, file_id))

    def fake_insert(instance):
        inserted_descriptions.append(instance.description)
        instance.id = 999_991
        instance.public_slug = "a" * 32

    async def fake_cache_set(*_args, **_kwargs):
        return None

    monkeypatch.setattr(File, "_save_to_database", fake_insert)
    monkeypatch.setattr(directory_metadata, "schedule_directory_archive_refresh", fake_schedule)
    monkeypatch.setattr(MemoryManager, "set", staticmethod(fake_cache_set))
    monkeypatch.setattr(MemoryManager, "mark_metadata_dirty", staticmethod(lambda *_args: None))

    await file.save(source_path=source)

    assert inserted_descriptions == [{"lines": 2, "average_chars_per_line": 3}]
    assert scheduled_previews == [("description-test", 10, 999_991)]

@pytest.mark.asyncio
async def test_file_description_survives_in_memory_file_hydration(monkeypatch):
    import json
    from datetime import datetime, timezone

    from backend.database.state_store import MemoryManager

    description = {"lines": 90, "average_chars_per_line": 41}
    record = {
        "id": 42,
        "directory_id": 7,
        "name": "manifest.txt",
        "type": "text/plain",
        "size": 1234,
        "favorite": False,
        "tags": [],
        "resume_state": {},
        "modified_at": datetime.now(timezone.utc).isoformat(),
        "deleted_at": None,
        "total_parts": 1,
        "username": "description-cache-test",
        "public_slug": "",
        "description": description,
    }

    class FakeState:
        async def get_mapping(self, key):
            assert key == "user:description-cache-test:files"
            return {"42": json.dumps(record)}

    async def skip_metadata_reload(cls, username):
        assert username == "description-cache-test"

    monkeypatch.setattr(MemoryManager, "_state", FakeState(), raising=False)
    monkeypatch.setattr(MemoryManager, "ensure_metadata", classmethod(skip_metadata_reload))

    files = await MemoryManager.get("user:description-cache-test:files", "File")

    assert len(files) == 1
    assert files[0].description == description

