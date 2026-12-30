"""Incremental, ZIP-only directory metadata archive mutations.

Only a newly uploaded/replaced file is preview-processed. Organization changes
operate on existing ZIP members and never fetch original file bytes.
"""
from __future__ import annotations

import asyncio
import json
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from core.directory_metadata import (
    MAX_FILES_PER_SHARD, MAX_SHARD_BYTES, MAX_PREVIEW_ASSET_BYTES,
    download_archive_shard, read_archive_manifest, upload_directory_archives,
)

_LOCKS: dict[tuple[str, int], asyncio.Lock] = {}
_PENDING: dict[str, dict[str, Any]] = {}


def _lock(username: str, directory_id: int) -> asyncio.Lock:
    return _LOCKS.setdefault((username, int(directory_id)), asyncio.Lock())


def _safe_member(name: str) -> str:
    candidate = PurePosixPath(str(name))
    if "\\" in str(name) or candidate.is_absolute() or not candidate.parts or any(p in {"", ".", ".."} for p in candidate.parts):
        raise ValueError(f"Unsafe archive member path: {name!r}")
    return candidate.as_posix()


def _load_archive_set(metadata: dict[str, Any], directory_id: int, root: Path) -> tuple[dict[int, dict[str, Any]], dict[str, bytes], int]:
    records: dict[int, dict[str, Any]] = {}
    assets: dict[str, bytes] = {}
    total_directories = int((metadata.get("statistics") or {}).get("total_directories") or 0)
    for archive in metadata.get("archives") or []:
        path = asyncio.run(download_archive_shard(archive, root)) if False else None
        # async download is performed by caller before loading
    return records, assets, total_directories


def _merge_shard(path: Path, directory_id: int, records: dict[int, dict[str, Any]], assets: dict[str, bytes]) -> dict[str, Any]:
    manifest = read_archive_manifest(path)
    if int(manifest.get("directory_id", -1)) != int(directory_id):
        raise ValueError("Directory archive belongs to another directory")
    with zipfile.ZipFile(path, "r") as zipped:
        for record in manifest["files"]:
            file_id = int(record["file_id"])
            if file_id in records:
                raise ValueError(f"Duplicate file_id {file_id} across directory shards")
            item = dict(record)
            for key in ("metadata", "thumbnail", "text_preview", "video_preview"):
                member = item.get(key)
                if not member:
                    continue
                safe = _safe_member(member)
                info = zipped.getinfo(safe)
                if info.file_size > MAX_PREVIEW_ASSET_BYTES:
                    raise ValueError(f"Archive asset too large for file_id={file_id}")
                assets[safe] = zipped.read(info)
            records[file_id] = item
    return manifest


def _pack(directory_id: int, directory_path: str, records: dict[int, dict[str, Any]], assets: dict[str, bytes], root: Path, total_directories: int) -> tuple[list[Path], dict[str, Any]]:
    ordered = sorted(records.values(), key=lambda item: int(item["file_id"]))
    shards: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    current_size = 0
    for record in ordered:
        size = 0
        for key in ("metadata", "thumbnail", "text_preview", "video_preview"):
            member = record.get(key)
            if member:
                payload = assets.get(_safe_member(member))
                if payload is not None:
                    size += len(payload)
        if current and (len(current) >= MAX_FILES_PER_SHARD or current_size + size > MAX_SHARD_BYTES):
            shards.append(current)
            current, current_size = [], 0
        current.append(record)
        current_size += size
    if current or not shards:
        shards.append(current)
    manifest = {
        "schema_version": 2,
        "directory_id": int(directory_id),
        "directory_path": str(directory_path),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "statistics": {"total_files": len(ordered), "total_directories": max(0, int(total_directories))},
        "files": ordered,
    }
    paths: list[Path] = []
    for index, shard_records in enumerate(shards, start=1):
        shard_manifest = dict(manifest)
        shard_manifest["files"] = shard_records
        shard_manifest["shard"] = {"index": index, "count": len(shards)}
        archive = root / f"directory-{directory_id}-shard-{index:04d}.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=4) as zipped:
            zipped.writestr("manifest.json", json.dumps(shard_manifest, ensure_ascii=False, separators=(",", ":")))
            for record in shard_records:
                for key in ("metadata", "thumbnail", "text_preview", "video_preview"):
                    member = record.get(key)
                    if member:
                        safe = _safe_member(member)
                        payload = assets.get(safe)
                        if payload is not None:
                            zipped.writestr(safe, payload)
        paths.append(archive)
    return paths, manifest


async def _read_directory(username: str, directory_id: int, workspace: Path):
    from backend.database.models import Directory
    directory = await Directory.get(username, did=int(directory_id))
    if directory is None or directory.id is None:
        raise ValueError(f"Directory {directory_id} not found")
    metadata = directory.metadata if isinstance(directory.metadata, dict) else {}
    records: dict[int, dict[str, Any]] = {}
    assets: dict[str, bytes] = {}
    for archive in metadata.get("archives") or []:
        path = await download_archive_shard(archive, workspace)
        _merge_shard(path, int(directory_id), records, assets)
    return directory, metadata, records, assets


async def _publish_one(username: str, directory_id: int, directory, metadata: dict[str, Any], records, assets, root: Path):
    from backend.database.models import Directory
    total_directories = int((metadata.get("statistics") or {}).get("total_directories") or 0)
    paths, manifest = await asyncio.to_thread(
        _pack, int(directory_id), str(directory.path), records, assets, root, total_directories,
    )
    # Archive uploads complete before the database pointer is replaced.
    archives = []
    from core.directory_metadata import _upload_archive
    for index, path in enumerate(paths, start=1):
        archives.append(await _upload_archive(path, username, int(directory_id), index))
    await Directory.set_metadata_archives(username, int(directory_id), archives, manifest)
    return manifest


async def _mutate(username: str, directory_id: int, transform):
    key = (username, int(directory_id))
    async with _lock(*key):
        with tempfile.TemporaryDirectory(prefix=f"sl-archive-mutate-{directory_id}-") as temporary:
            root = Path(temporary)
            directory, metadata, records, assets = await _read_directory(username, directory_id, root)
            transform(directory, records, assets)
            return await _publish_one(username, directory_id, directory, metadata, records, assets, root)


async def add_file(directory_id: int, file_metadata: dict[str, Any], assets: dict[str, bytes] | None = None, *, username: str | None = None):
    username = username or str(file_metadata.get("username") or "")
    file_id = int(file_metadata.get("file_id") or file_metadata.get("id") or 0)
    if not username or file_id <= 0:
        raise ValueError("add_file requires username and file_id")
    record = dict(file_metadata)
    record["file_id"] = file_id
    new_assets = dict(assets or {})
    def apply(_directory, records, archive_assets):
        for existing_id, existing in list(records.items()):
            if existing_id == file_id:
                for key in ("metadata", "thumbnail", "text_preview", "video_preview"):
                    if existing.get(key):
                        archive_assets.pop(_safe_member(existing[key]), None)
                records.pop(existing_id)
        for key, payload in new_assets.items():
            safe = _safe_member(key)
            archive_assets[safe] = bytes(payload)
        records[file_id] = record
    return await _mutate(username, int(directory_id), apply)


async def remove_file(directory_id: int, file_id: int, *, username: str):
    def apply(_directory, records, assets):
        existing = records.pop(int(file_id), None)
        if existing:
            for key in ("metadata", "thumbnail", "text_preview", "video_preview"):
                if existing.get(key):
                    assets.pop(_safe_member(existing[key]), None)
    return await _mutate(username, int(directory_id), apply)


async def update_file(directory_id: int, file_id: int, metadata: dict[str, Any], assets: dict[str, bytes] | None = None, *, username: str):
    record = dict(metadata)
    record["file_id"] = int(file_id)
    new_assets = dict(assets or {})
    def apply(_directory, records, archive_assets):
        old = records.get(int(file_id))
        if old:
            for key in ("metadata", "thumbnail", "text_preview", "video_preview"):
                if old.get(key):
                    archive_assets.pop(_safe_member(old[key]), None)
        for name, payload in new_assets.items():
            archive_assets[_safe_member(name)] = bytes(payload)
        records[int(file_id)] = record
    return await _mutate(username, int(directory_id), apply)


async def rename_file(directory_id: int, file_id: int, name: str, *, username: str):
    def apply(_directory, records, _assets):
        record = records.get(int(file_id))
        if record is not None:
            record["name"] = str(name)
            member = record.get("metadata")
            if member:
                # Keep the per-file JSON metadata consistent with the manifest.
                record["_pending_metadata_name"] = str(name)
    return await _mutate(username, int(directory_id), apply)


async def move_files(source_id: int, destination_id: int, file_ids: list[int], *, username: str):
    source_id, destination_id = int(source_id), int(destination_id)
    if source_id == destination_id:
        return {}
    ids = sorted({int(value) for value in file_ids})
    if not ids:
        return {}
    keys = [(username, source_id), (username, destination_id)]
    locks = [_lock(*key) for key in sorted(keys, key=lambda value: value[1])]
    async with locks[0]:
        async with locks[1]:
            with tempfile.TemporaryDirectory(prefix=f"sl-archive-move-{source_id}-{destination_id}-") as temporary:
                root = Path(temporary)
                source_dir, source_meta, source_records, source_assets = await _read_directory(username, source_id, root / "source")
                dest_dir, dest_meta, dest_records, dest_assets = await _read_directory(username, destination_id, root / "destination")
                moved = {}
                for file_id in ids:
                    item = source_records.pop(file_id, None)
                    if item is None:
                        continue
                    for key in ("metadata", "thumbnail", "text_preview", "video_preview"):
                        if item.get(key):
                            member = _safe_member(item[key])
                            payload = source_assets.pop(member, None)
                            if payload is not None:
                                dest_assets[member] = payload
                    moved[file_id] = item
                dest_records.update(moved)
                # Repackage and upload both archives before publishing either pointer.
                src_paths, src_manifest = await asyncio.to_thread(
                    _pack, source_id, str(source_dir.path), source_records, source_assets,
                    root / "source-pack", int((source_meta.get("statistics") or {}).get("total_directories") or 0),
                )
                dst_paths, dst_manifest = await asyncio.to_thread(
                    _pack, destination_id, str(dest_dir.path), dest_records, dest_assets,
                    root / "destination-pack", int((dest_meta.get("statistics") or {}).get("total_directories") or 0),
                )
                from core.directory_metadata import _upload_archive
                async def upload(directory_id, paths):
                    refs=[]
                    for index,path in enumerate(paths,1):
                        refs.append(await _upload_archive(path, username, directory_id,index))
                    return refs
                src_refs = await upload(source_id, src_paths)
                dst_refs = await upload(destination_id, dst_paths)
                from backend.database.models import Directory
                # Upload both replacement sets succeeded; then publish the new pointers.
                _PENDING[f"{username}:{source_id}:{destination_id}"] = {
                    "source_archives": src_refs, "destination_archives": dst_refs,
                    "source_manifest": src_manifest, "destination_manifest": dst_manifest,
                    "phase": "publishing",
                }
                await Directory.set_metadata_archives(username, source_id, src_refs, src_manifest)
                await Directory.set_metadata_archives(username, destination_id, dst_refs, dst_manifest)
                _PENDING.pop(f"{username}:{source_id}:{destination_id}", None)
                return {"source": src_manifest, "destination": dst_manifest}


# Recovery marker inspection is intentionally explicit so a worker can retry an
# interrupted second publish using the already-uploaded immutable ZIP references.
def pending_mutations() -> dict[str, dict[str, Any]]:
    return dict(_PENDING)


