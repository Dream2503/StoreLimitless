#!/usr/bin/env python3
"""Build and upload non-recursive preview archives one directory at a time.

Files classified as kind="other" are represented in the manifest without
downloading their original bytes.

Run from the repository root after configuring the normal StoreLimitless
PostgreSQL and Discord environment variables:
    python -m scripts.backfill_directory_metadata --dry-run
    python -m scripts.backfill_directory_metadata --limit 5
    python -m scripts.backfill_directory_metadata --directory-id 123 --force
    python -m scripts.backfill_directory_metadata --retry --directory-id 123
    python -m scripts.backfill_directory_metadata --retry
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import shutil
import zipfile
from pathlib import Path
from threading import Thread
from time import monotonic
import tempfile

from core.directory_metadata import (
    _kind,
    MAX_PREVIEW_ASSET_BYTES,
    VIDEO_PREVIEW_CONTRACT_VERSION,
    BACKFILL_VIDEO_SAMPLE_CONCURRENCY,
    generate_range_video_preview,
    build_directory_archives,
    download_archive_shard,
    read_archive_manifest,
    upload_directory_archives,
)


VIDEO_EXTENSIONS = {
    ".mkv", ".mp4", ".mov", ".webm", ".avi", ".m4v", ".ts", ".mpg", ".mpeg", ".m2ts", ".flv", ".wmv", ".3gp", ".3g2",
}


def _require_video_tools(files) -> None:
    """Fail a video-containing directory early when its preview toolchain is missing."""
    has_video = False
    for file in files:
        name = file.get("name", "") if isinstance(file, dict) else getattr(file, "name", "")
        content_type = file.get("type", "") if isinstance(file, dict) else getattr(file, "type", "")
        if str(content_type or "").casefold().startswith("video/") or Path(str(name)).suffix.casefold() in VIDEO_EXTENSIONS:
            has_video = True
            break
    has_pdf = any(
        Path(str(file.get("name", "") if isinstance(file, dict) else getattr(file, "name", ""))).suffix.casefold() == ".pdf"
        for file in files
    )
    has_presentation = any(
        Path(str(file.get("name", "") if isinstance(file, dict) else getattr(file, "name", ""))).suffix.casefold() in {".ppt", ".pptx"}
        for file in files
    )
    if not (has_video or has_pdf or has_presentation):
        return
    missing = []
    if has_video:
        missing.extend(name for name in ("ffmpeg", "ffprobe") if shutil.which(name) is None)
    if has_pdf and shutil.which("pdftoppm") is None:
        try:
            import fitz  # noqa: F401
            from PIL import Image  # noqa: F401
        except Exception:
            missing.append("PyMuPDF/Pillow or pdftoppm")
    if has_presentation and not (shutil.which("libreoffice") or shutil.which("soffice")):
        missing.append("LibreOffice (libreoffice/soffice)")
    if missing:
        raise RuntimeError(
            "Document/video preview generation requires " + ", ".join(missing)
            + ". Install FFmpeg and ensure both executables are on PATH."
        )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory-id", type=int, help="Process only this directory ID")
    parser.add_argument("--limit", type=int, default=0, help="Maximum number of directories to process")
    parser.add_argument("--dry-run", action="store_true", help="Generate ZIPs and report results without uploading")
    parser.add_argument("--force", action="store_true", help="Rebuild directories that already have ready metadata")
    parser.add_argument(
        "--retry",
        action="store_true",
        help=(
            "Inspect existing ZIP metadata, preserve valid file entries, and regenerate only "
            "missing or invalid per-file metadata. Without --directory-id, inspect all directories."
        ),
    )
    args = parser.parse_args(argv)
    if args.directory_id is not None and args.directory_id <= 0:
        parser.error("--directory-id must be a positive integer")
    if args.limit < 0:
        parser.error("--limit cannot be negative")
    if args.retry and args.force:
        parser.error("--retry and --force are mutually exclusive")
    return args


async def _start_runtime() -> Thread:
    """Initialize the same local cache and Discord services used by the API."""
    from backend.database.state_store import MemoryManager
    from core.discord_storage import Discord
    await MemoryManager.initialize()
    thread = None
    try:
        await Discord.initialize_download_session()
        Discord.ready = False
        Discord.startup_error = None
        thread = Thread(target=Discord.main, daemon=True, name="storelimitless-backfill-discord")
        thread.start()
        deadline = monotonic() + 90
        while not Discord.ready:
            if Discord.startup_error is not None:
                raise RuntimeError("Discord could not initialize") from Discord.startup_error
            if not thread.is_alive():
                raise RuntimeError("Discord client stopped before becoming ready")
            if monotonic() >= deadline:
                raise TimeoutError("Timed out waiting for the Discord storage client to become ready")
            await asyncio.sleep(0.25)
        return thread
    except Exception:
        if thread is not None and thread.is_alive():
            try:
                await asyncio.wait_for(Discord.shutdown(), timeout=5)
            except Exception:
                pass
            await asyncio.to_thread(thread.join, 5)
        try:
            await Discord.close_download_session()
        finally:
            await MemoryManager.close()
        raise

async def _load_account(username: str) -> None:
    """Populate one account's process-local Directory/File models from PostgreSQL."""
    from backend.database.models import User
    from backend.database.state_store import MemoryManager
    user = await User.get_from_database(username)
    if user is None:
        raise LookupError(f"User {username!r} no longer exists")
    # Setting a User rebuilds that account's metadata snapshot in MemoryManager.
    await MemoryManager.set(f"user:{username}", user)


async def _clear_account(username: str) -> None:
    """Release account snapshots after its directories have been processed."""
    from backend.database.state_store import MemoryManager
    await MemoryManager.delete(f"user:{username}:directories", "Directory")
    await MemoryManager.delete(f"user:{username}:files", "File")
    await MemoryManager.delete(f"user:{username}", "User")


def _read_retry_archive(archive_path: str | Path, directory_id: int, current_files: dict[int, object]) -> tuple[dict[int, dict], dict[str, bytes]]:
    """Read only valid current-file entries and their declared ZIP assets."""
    from core.directory_archive_manager import _safe_member

    manifest = read_archive_manifest(archive_path)
    if int(manifest.get("directory_id", -1)) != int(directory_id):
        raise ValueError("Directory preview archive belongs to another directory")
    records: dict[int, dict] = {}
    assets: dict[str, bytes] = {}
    with zipfile.ZipFile(archive_path, "r") as zipped:
        for raw_record in manifest.get("files") or []:
            try:
                file_id = int(raw_record.get("file_id") or 0)
                current = current_files.get(file_id)
                if file_id <= 0 or current is None:
                    continue
                expected_name = str(getattr(current, "name", "") or "")
                expected_type = str(getattr(current, "type", "") or "")
                expected_size = max(0, int(getattr(current, "size", 0) or 0))
                record = dict(raw_record)
                if (
                    str(record.get("name") or "") != expected_name
                    or str(record.get("type") or "") != expected_type
                    or int(record.get("size") or 0) != expected_size
                ):
                    continue
                metadata_member = _safe_member(record.get("metadata") or "")
                metadata_info = zipped.getinfo(metadata_member)
                if metadata_info.file_size > MAX_PREVIEW_ASSET_BYTES:
                    continue
                metadata_record = json.loads(zipped.read(metadata_info))
                if (
                    not isinstance(metadata_record, dict)
                    or int(metadata_record.get("file_id") or 0) != file_id
                    or str(metadata_record.get("name") or "") != expected_name
                    or str(metadata_record.get("type") or "") != expected_type
                    or int(metadata_record.get("size") or 0) != expected_size
                    or metadata_record.get("preview_error")
                ):
                    continue
                kind = str(record.get("kind") or metadata_record.get("kind") or "").casefold()
                # A metadata JSON without its visible preview assets is incomplete.
                # Treat it as missing so --retry regenerates it instead of silently
                # preserving a card that the frontend must label PREVIEW UNAVAILABLE.
                required_assets = {
                    "video": ("thumbnail", "video_preview"),
                    "image": ("thumbnail",),
                    "pdf": ("thumbnail",),
                    "presentation": ("thumbnail",),
                    "text": ("text_preview",),
                }.get(kind, ())
                record_assets: dict[str, bytes] = {}
                for key in ("metadata", "thumbnail", "text_preview", "video_preview"):
                    member = record.get(key)
                    if not member:
                        if key in required_assets:
                            raise ValueError(f"Missing required {key} asset for file_id={file_id}")
                        continue
                    safe = _safe_member(member)
                    info = zipped.getinfo(safe)
                    if info.file_size <= 0 or info.file_size > MAX_PREVIEW_ASSET_BYTES:
                        raise ValueError(f"Invalid archive asset size for file_id={file_id}: {key}")
                    payload = zipped.read(info)
                    if not payload:
                        raise ValueError(f"Empty archive asset for file_id={file_id}: {key}")
                    record_assets[safe] = payload
                metadata_path = _safe_member(record.get("metadata") or "")
                if metadata_path not in record_assets:
                    raise ValueError(f"Missing metadata payload for file_id={file_id}")
                if kind == "video":
                    video_member = _safe_member(record.get("video_preview") or "")
                    preview_payload = record_assets.get(video_member)
                    if record.get("video_preview") != metadata_record.get("video_preview"):
                        raise ValueError(f"Video preview manifest mismatch for file_id={file_id}")
                    if not _valid_archived_video_preview(metadata_record, preview_payload or b""):
                        raise ValueError(
                            f"Stale or invalid video montage for file_id={file_id}; "
                            "requires the current nine-sample/source-FPS preview contract"
                        )
                records[file_id] = record
                assets.update(record_assets)
            except Exception:
                # A missing/corrupt per-file metadata member is exactly what
                # --retry repairs. Other valid records in the same shard survive.
                continue
    return records, assets


def _prune_retry_assets(records: dict[int, dict], assets: dict[str, bytes]) -> dict[str, bytes]:
    """Keep only assets referenced by the records that will be republished."""
    from core.directory_archive_manager import _safe_member
    required = {
        _safe_member(record[key])
        for record in records.values()
        for key in ("metadata", "thumbnail", "text_preview", "video_preview")
        if record.get(key)
    }
    return {name: payload for name, payload in assets.items() if name in required}




def _valid_archived_video_preview(metadata_record: dict, preview_payload: bytes) -> bool:
    """Validate the video preview contract and probe the actual archived MP4.

    A non-empty video asset is not enough: older archives can contain a
    one-second or truncated montage while still looking structurally complete.
    """
    from fractions import Fraction
    from core.directory_metadata import _run

    video_metadata = metadata_record.get("video_metadata")
    if not isinstance(video_metadata, dict):
        return False
    if video_metadata.get("preview_contract_version") != VIDEO_PREVIEW_CONTRACT_VERSION:
        return False
    if video_metadata.get("frame_rate_policy") != "source_passthrough_vfr":
        return False
    if (metadata_record.get("preview_warnings") or {}).get("video_preview"):
        return False
    if metadata_record.get("video_preview") is None or not preview_payload:
        return False

    try:
        source_duration = float(video_metadata.get("duration_seconds") or 0)
        declared_duration = float(video_metadata.get("preview_duration_seconds") or 0)
        declared_frame_count = int(video_metadata.get("preview_frame_count") or 0)
        sample_counts = [
            int(value) for value in video_metadata.get("sample_frame_counts") or []
        ]
        sample_durations = [
            float(value)
            for value in video_metadata.get("sample_actual_durations_seconds") or []
        ]
        if source_duration <= 0 or declared_duration <= 0 or declared_frame_count <= 0:
            return False
        if sum(sample_counts) != declared_frame_count or any(value <= 0 for value in sample_counts):
            return False

        if source_duration > 9.0:
            timestamps = video_metadata.get("sample_timestamps_seconds") or []
            methods = video_metadata.get("sample_selection_methods") or []
            if video_metadata.get("preview_mode") != "sampled_montage":
                return False
            if (
                int(video_metadata.get("requested_samples") or 0) != 9
                or int(video_metadata.get("completed_samples") or 0) != 9
                or video_metadata.get("failed_samples")
                or len(timestamps) != 9
                or len(methods) != 9
                or len(sample_counts) != 9
                or len(sample_durations) != 9
            ):
                return False
            parsed_timestamps = [float(value) for value in timestamps]
            if any(value < 0 or value > source_duration - 1.0 + 0.01 for value in parsed_timestamps):
                return False
            if any(
                parsed_timestamps[index + 1] - parsed_timestamps[index] < 0.999
                for index in range(8)
            ):
                return False
            if any(abs(value - 1.0) > 0.05 for value in sample_durations):
                return False
            if abs(declared_duration - 9.0) > 0.15:
                return False
        else:
            if video_metadata.get("preview_mode") != "full_video":
                return False
            if len(sample_counts) != 1 or len(sample_durations) != 1:
                return False
            if abs(declared_duration - source_duration) > max(0.25, source_duration * 0.02):
                return False

        if shutil.which("ffprobe") is None:
            return False
        with tempfile.TemporaryDirectory(prefix="sl-retry-video-check-") as temporary:
            preview_path = Path(temporary) / "preview.mp4"
            preview_path.write_bytes(preview_payload)
            result = _run([
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-count_frames",
                "-show_entries",
                "stream=codec_type,width,height,avg_frame_rate,r_frame_rate,nb_read_frames:format=duration",
                "-of", "json", str(preview_path),
            ], timeout=45)
            data = json.loads(result.stdout.decode("utf-8", "replace"))

        streams = data.get("streams") or []
        if (
            not streams
            or not streams[0].get("width")
            or not streams[0].get("height")
        ):
            return False
        actual_duration = float((data.get("format") or {}).get("duration") or 0)
        actual_frame_count = int(streams[0].get("nb_read_frames") or 0)
        if actual_duration <= 0 or actual_frame_count != declared_frame_count:
            return False

        if source_duration > 9.0:
            if abs(actual_duration - 9.0) > 0.15:
                return False
        elif abs(actual_duration - source_duration) > max(0.25, source_duration * 0.02):
            return False

        source_rate_raw = video_metadata.get("source_r_frame_rate") or video_metadata.get("source_frame_rate")
        output_rate_raw = streams[0].get("r_frame_rate") or streams[0].get("avg_frame_rate")
        if source_rate_raw and output_rate_raw:
            try:
                source_rate = float(Fraction(str(source_rate_raw)))
                output_rate = float(Fraction(str(output_rate_raw)))
            except (ValueError, ZeroDivisionError):
                source_rate = output_rate = 0.0
            if source_rate > 0 and output_rate > 0:
                # The output must retain the source's nominal cadence. This
                # catches old 24-FPS conversions of 30/60-FPS source material.
                if abs(output_rate - source_rate) / source_rate > 0.05:
                    return False
        return True
    except Exception:
        return False


def _metadata_only_source(file_id: int, root: Path) -> Path:
    """Create a zero-byte staging marker for files that have no preview metadata."""
    destination = root / f"{int(file_id)}.source"
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(b"")
    return destination


async def _stage_retry_file(file, root: Path, staged_video_assets: Path, directory_id: int):
    """Stage a missing file without downloading unsupported file formats."""
    file_id = int(file.id)
    file_record = {
        "id": file_id, "name": file.name, "type": file.type,
        "size": max(0, int(file.size or 0)),
    }
    kind = _kind(file.name, file.type or "")
    if kind == "other":
        destination = _metadata_only_source(file_id, root)
        print(json.dumps({
            "directory_id": directory_id,
            "file_id": file_id,
            "file": file.name,
            "status": "skipped_unsupported",
            "reason": "no_preview_metadata_supported",
            "size": file_record["size"],
        }, separators=(",", ":")), flush=True)
        return file_record, destination

    from backend.database.state_store import MemoryManager
    from core.discord_storage import Discord

    destination = root / f"{file_id}.source"
    if kind == "video":
        def report_video_progress(stage: str, details: dict) -> None:
            print(json.dumps({
                "directory_id": directory_id, "file_id": file_id,
                "status": stage, **details,
            }, separators=(",", ":")), flush=True)
        video_record = await generate_range_video_preview(
            file, file_record, staged_video_assets,
            progress_callback=report_video_progress,
            sample_concurrency=BACKFILL_VIDEO_SAMPLE_CONCURRENCY,
        )
        destination.write_bytes(b"")
        destination.with_suffix(destination.suffix + ".preview.json").write_text(
            json.dumps(video_record, ensure_ascii=False), encoding="utf-8"
        )
        await MemoryManager.delete_key(MemoryManager._file_links_key(file))
        file.links = []
        file.links_loaded = False
        return file_record, destination

    expected_total = file_record["size"]
    await file.ensure_links()
    expected_parts = (expected_total + int(Discord.MAX_SIZE) - 1) // int(Discord.MAX_SIZE)
    if len(file.links) != expected_parts:
        raise OSError(
            f"File {file_id} has {len(file.links)} loaded chunks; expected {expected_parts} "
            f"for {expected_total} bytes"
        )
    written = 0
    with destination.open("wb") as output:
        for index in range(expected_parts):
            expected = min(int(Discord.MAX_SIZE), max(0, expected_total - index * int(Discord.MAX_SIZE)))
            if expected <= 0:
                break
            chunk = await asyncio.wait_for(
                file.download_part(index, expected),
                timeout=Discord.DOWNLOAD_TOTAL_TIMEOUT + 45,
            )
            if len(chunk) != expected:
                raise OSError(
                    f"File {file_id} chunk {index + 1} was incomplete: "
                    f"received {len(chunk)} of {expected} bytes"
                )
            output.write(chunk)
            written += len(chunk)
    if written != expected_total:
        raise OSError(f"File {file_id} was incomplete: downloaded {written} of {expected_total} bytes")
    await MemoryManager.delete_key(MemoryManager._file_links_key(file))
    file.links = []
    file.links_loaded = False
    return file_record, destination


async def _retry_directory(row, args: argparse.Namespace) -> str:
    """Reconcile archives and regenerate every missing, stale, or invalid file preview."""
    from backend.database.models import Directory, File
    from core.directory_archive_manager import _pack

    directory_id = int(row["id"])
    username = str(row["username"])
    directory = await Directory.get(username, did=directory_id)
    if directory is None or directory.id is None:
        raise LookupError("Directory was not present in the refreshed account snapshot")
    files = [
        item for item in await File.get_all(username, directory_id=directory_id)
        if item.id is not None and item.name not in {".clipboard.json", ".__folder__"}
        and item.deleted_at is None
    ]
    current_files = {int(item.id): item for item in files}
    expected_ids = set(current_files)
    direct_folders = await Directory.get_all(username, directory=directory.path)
    current_metadata = directory.metadata if isinstance(directory.metadata, dict) else {}
    records: dict[int, dict] = {}
    assets: dict[str, bytes] = {}
    archive_errors: list[str] = []
    duplicate_ids: set[int] = set()

    with tempfile.TemporaryDirectory(prefix=f"sl-dir-retry-{directory_id}-") as temporary:
        root = Path(temporary)
        existing_root = root / "existing"
        existing_root.mkdir(parents=True, exist_ok=True)
        for archive in current_metadata.get("archives") or []:
            archive_id = str(archive.get("archive_id") or "unknown")
            try:
                zip_path = await download_archive_shard(archive, existing_root)
                shard_records, shard_assets = await asyncio.to_thread(
                    _read_retry_archive, zip_path, directory_id, current_files
                )
                for file_id, record in shard_records.items():
                    if file_id in records or file_id in duplicate_ids:
                        duplicate_ids.add(file_id)
                        records.pop(file_id, None)
                        continue
                    records[file_id] = record
                assets.update(shard_assets)
            except Exception as error:
                archive_errors.append(archive_id)
                print(json.dumps({
                    "directory_id": directory_id, "archive_id": archive_id,
                    "status": "archive_unavailable", "error": type(error).__name__,
                    "message": str(error)[:240],
                }, separators=(",", ":")), flush=True)

        for file_id in duplicate_ids:
            records.pop(file_id, None)
        assets = _prune_retry_assets(records, assets)
        missing_files = [item for item in files if int(item.id) not in records]
        metadata_ready = (
            current_metadata.get("status") == "ready"
            and int(current_metadata.get("schema_version") or 0) >= 2
            and bool(current_metadata.get("archives"))
        )
        repair_needed = bool(
            missing_files or archive_errors or duplicate_ids or not metadata_ready
        )
        if not repair_needed:
            print(json.dumps({
                "directory_id": directory_id, "status": "retry_complete",
                "changed": False, "files_checked": len(expected_ids), "files_repaired": 0,
            }, separators=(",", ":")), flush=True)
            return "unchanged"

        print(json.dumps({
            "directory_id": directory_id, "status": "retry_inspected",
            "files_checked": len(expected_ids), "files_valid": len(records),
            "files_missing": len(missing_files), "archive_errors": len(archive_errors),
            "duplicates": len(duplicate_ids),
        }, separators=(",", ":")), flush=True)

        total_directories = len(direct_folders)
        if missing_files:
            _require_video_tools(missing_files)
            staged_video_assets = root / "staged-video-assets"
            sources = []
            for file in missing_files:
                print(json.dumps({
                    "directory_id": directory_id, "file_id": int(file.id),
                    "file": file.name, "status": "retry_generating",
                    "size": max(0, int(file.size or 0)),
                }, separators=(",", ":")), flush=True)
                sources.append(await _stage_retry_file(file, root, staged_video_assets, directory_id))
            generated_paths, _ = await asyncio.to_thread(
                build_directory_archives,
                directory_id, str(directory.path), sources, root / "repair-package",
                total_directories=total_directories,
            )
            for generated_path in generated_paths:
                generated_records, generated_assets = await asyncio.to_thread(
                    _read_retry_archive, generated_path, directory_id, current_files
                )
                records.update(generated_records)
                assets.update(generated_assets)
            unrepaired = sorted(expected_ids - set(records))
            if unrepaired:
                raise RuntimeError(
                    "Retry could not produce valid metadata for file IDs: "
                    + ", ".join(str(value) for value in unrepaired[:20])
                )

        assets = _prune_retry_assets(records, assets)
        package_root = root / "replacement"
        package_root.mkdir(parents=True, exist_ok=True)
        archive_paths, manifest = await asyncio.to_thread(
            _pack, directory_id, str(directory.path), records, assets,
            package_root, total_directories,
        )
        summary = {
            "directory_id": directory_id, "username": username,
            "path": str(directory.path), "files": len(records),
            "files_repaired": len(missing_files), "shards": len(archive_paths),
            "bytes": sum(path.stat().st_size for path in archive_paths),
            "dry_run": bool(args.dry_run),
        }
        if args.dry_run:
            print(json.dumps({
                "directory_id": directory_id, "status": "retry_dry_run_complete", **summary,
            }, separators=(",", ":")), flush=True)
            return "dry_run"

        print(json.dumps({
            "directory_id": directory_id, "status": "retry_uploading_replacement",
            "shards": len(archive_paths), "files_repaired": len(missing_files),
        }, separators=(",", ":")), flush=True)
        await upload_directory_archives(directory_id, username, archive_paths, manifest)
        print(json.dumps({
            "directory_id": directory_id, "status": "retry_replaced", **summary,
        }, separators=(",", ":")), flush=True)
        return "uploaded"


async def _process_directory(row, args: argparse.Namespace) -> str:
    if getattr(args, "retry", False):
        return await _retry_directory(row, args)

    from backend.database.models import Directory, File
    from backend.database.state_store import MemoryManager
    from core.discord_storage import Discord
    directory_id = int(row["id"])
    username = str(row["username"])
    directory = await Directory.get(username, did=directory_id)
    if directory is None:
        raise LookupError("Directory was not present in the refreshed account snapshot")

    current_metadata = directory.metadata if isinstance(directory.metadata, dict) else {}
    if (
        not args.force
        and current_metadata.get("status") == "ready"
        and int(current_metadata.get("schema_version") or 0) >= 2
        and current_metadata.get("archives")
    ):
        return "skipped"

    files = await File.get_all(username, directory_id=directory_id)
    _require_video_tools(files)
    direct_folders = await Directory.get_all(username, directory=directory.path)
    sources = []

    with tempfile.TemporaryDirectory(prefix=f"sl-dir-{directory_id}-") as temporary:
        root = Path(temporary)
        staged_video_assets = root / "staged-video-assets"
        for file in files:
            if file.id is None or file.name in {".clipboard.json", ".__folder__"}:
                continue
            file_record = {
                "id": int(file.id),
                "name": file.name,
                "type": file.type,
                "size": max(0, int(file.size or 0)),
            }
            file_kind = _kind(file.name, file.type or "")
            if file_kind == "other":
                # Preserve directory counts and retry reconciliation without reading
                # the original source or resolving any of its Discord chunk links.
                destination = _metadata_only_source(int(file.id), root)
                sources.append((file_record, destination))
                print(json.dumps({
                    "directory_id": directory_id,
                    "file_id": int(file.id),
                    "file": file.name,
                    "status": "skipped_unsupported",
                    "reason": "no_preview_metadata_supported",
                    "size": file_record["size"],
                }, separators=(",", ":")), flush=True)
                continue

            print(json.dumps({
                "directory_id": directory_id,
                "file_id": int(file.id),
                "file": file.name,
                "status": "downloading",
                "size": int(file.size or 0),
            }, separators=(",", ":")), flush=True)

            if file_kind == "video":
                # Backfills already have the authoritative File record and its
                # Discord chunk references. Do not route through the public share
                # endpoint: that introduces an unrelated public_slug lookup and
                # makes previews depend on API routing and cache state.
                print(json.dumps({
                    "directory_id": directory_id,
                    "file_id": int(file.id),
                    "status": "using_discord_range_source",
                }, separators=(",", ":")), flush=True)

                def report_video_progress(stage: str, details: dict) -> None:
                    print(json.dumps({
                        "directory_id": directory_id,
                        "file_id": int(file.id),
                        "status": stage,
                        **details,
                    }, separators=(",", ":")), flush=True)

                video_record = await generate_range_video_preview(
                    file,
                    file_record,
                    staged_video_assets,
                    progress_callback=report_video_progress,
                    sample_concurrency=BACKFILL_VIDEO_SAMPLE_CONCURRENCY,
                )
                destination = root / f"{int(file.id)}.source"
                destination.write_bytes(b"")
                sidecar = destination.with_suffix(destination.suffix + ".preview.json")
                sidecar.write_text(json.dumps(video_record, ensure_ascii=False), encoding="utf-8")
                sources.append((file_record, destination))
                print(json.dumps({
                    "directory_id": directory_id,
                    "file_id": int(file.id),
                    "status": "video_range_preview_complete"
                    if video_record.get("video_preview")
                    else "video_range_preview_unavailable",
                    "range_bytes_read": (video_record.get("video_metadata") or {}).get("range_bytes_read"),
                    "warning": (video_record.get("preview_warnings") or {}).get("video_preview"),
                    "error": (video_record.get("video_metadata") or {}).get("range_sampling_error")
                    or (video_record.get("preview_warnings") or {}).get("error"),
                }, separators=(",", ":")), flush=True)
                await MemoryManager.delete_key(MemoryManager._file_links_key(file))
                file.links = []
                file.links_loaded = False
                continue

            destination = root / f"{int(file.id)}.source"
            expected_total = file_record["size"]
            await file.ensure_links()
            expected_parts = (expected_total + int(Discord.MAX_SIZE) - 1) // int(Discord.MAX_SIZE)
            if len(file.links) != expected_parts:
                raise OSError(
                    f"File {file.id} has {len(file.links)} loaded chunks; expected {expected_parts} "
                    f"for {expected_total} bytes"
                )
            written = 0
            with destination.open("wb") as output:
                for index in range(expected_parts):
                    expected = min(
                        int(Discord.MAX_SIZE),
                        max(0, expected_total - index * int(Discord.MAX_SIZE)),
                    )
                    if expected <= 0:
                        break
                    print(json.dumps({
                        "directory_id": directory_id,
                        "file_id": int(file.id),
                        "chunk": index + 1,
                        "chunks": len(file.links),
                        "status": "downloading_chunk",
                    }, separators=(",", ":")), flush=True)
                    try:
                        chunk = await asyncio.wait_for(
                            file.download_part(index, expected),
                            timeout=Discord.DOWNLOAD_TOTAL_TIMEOUT + 45,
                        )
                    except asyncio.TimeoutError as error:
                        raise TimeoutError(
                            f"Timed out downloading file {file.id} chunk {index + 1}/{len(file.links)} "
                            f"after {Discord.DOWNLOAD_TOTAL_TIMEOUT + 45}s"
                        ) from error
                    if len(chunk) != expected:
                        raise OSError(
                            f"File {file.id} chunk {index + 1} was incomplete: "
                            f"received {len(chunk)} of {expected} bytes"
                        )
                    output.write(chunk)
                    written += len(chunk)
                    print(json.dumps({
                        "directory_id": directory_id,
                        "file_id": int(file.id),
                        "chunk": index + 1,
                        "chunks": len(file.links),
                        "received": written,
                        "expected": expected_total,
                        "status": "chunk_complete",
                    }, separators=(",", ":")), flush=True)
            if written != expected_total:
                raise OSError(
                    f"File {file.id} was incomplete: downloaded {written} of {expected_total} bytes"
                )
            await MemoryManager.delete_key(MemoryManager._file_links_key(file))
            file.links = []
            file.links_loaded = False
            file_record["size"] = expected_total
            sources.append((file_record, destination))

        print(json.dumps({
            "directory_id": directory_id, "status": "building_archives",
            "source_files": len(sources),
        }, separators=(",", ":")), flush=True)
        archive_paths, manifest = await asyncio.to_thread(
            build_directory_archives,
            directory_id,
            str(directory.path),
            sources,
            root / "package",
            total_directories=len(direct_folders),
        )
        print(json.dumps({
            "directory_id": directory_id, "status": "archives_built",
            "shards": len(archive_paths),
            "archive_bytes": sum(path.stat().st_size for path in archive_paths),
        }, separators=(",", ":")), flush=True)
        # The archive builder recreates payload/ from scratch. Restore range-generated
        # video assets after the reset so the video sidecars keep valid asset paths.
        payload_root = root / "package" / "payload"
        if staged_video_assets.exists():
            for staged_file in staged_video_assets.rglob("*"):
                if staged_file.is_file():
                    relative = staged_file.relative_to(staged_video_assets)
                    target = payload_root / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(staged_file, target)

        summary = {
            "directory_id": directory_id,
            "username": username,
            "path": str(directory.path),
            "files": int(manifest["statistics"]["total_files"]),
            "folders": len(direct_folders),
            "shards": len(archive_paths),
            "bytes": sum(path.stat().st_size for path in archive_paths),
            "dry_run": bool(args.dry_run),
        }
        if args.dry_run:
            print(json.dumps({
                "directory_id": directory_id, "status": "dry_run_complete",
            }, separators=(",", ":")), flush=True)
            print(json.dumps(summary, separators=(",", ":")), flush=True)
            return "dry_run"

        print(json.dumps({
            "directory_id": directory_id, "status": "uploading_archives",
            "shards": len(archive_paths),
        }, separators=(",", ":")), flush=True)
        await upload_directory_archives(directory_id, username, archive_paths, manifest)
        print(json.dumps({**summary, "status": "uploaded"}, separators=(",", ":")), flush=True)
        return "uploaded"


async def main() -> int:
    args = parse_args()
    from backend.database.connection import POOL
    from backend.database.state_store import MemoryManager
    from core.discord_storage import Discord
    with POOL.connection() as connection:
        if args.directory_id is not None:
            rows = connection.execute(
                """
                SELECT id, path, username
                FROM public.directories
                WHERE id = %s AND deleted_at IS NULL;
                """,
                (args.directory_id,),
            ).fetchall()
        else:
            rows = connection.execute(
                """
                SELECT id, path, username
                FROM public.directories
                WHERE deleted_at IS NULL
                ORDER BY id;
                """
            ).fetchall()

    if args.limit:
        rows = rows[:args.limit]
    if not rows:
        print("No active directories matched the requested scope.")
        return 0

    discord_thread = None
    failures = 0
    completed = skipped = dry_runs = unchanged = 0
    try:
        discord_thread = await _start_runtime()
        rows_by_username: dict[str, list] = {}
        for row in rows:
            rows_by_username.setdefault(str(row["username"]), []).append(row)

        # One account snapshot is loaded once, reused for all of its folders,
        # then released before the next account. MemoryManager currently hydrates
        # the whole account when a User is cached, so doing this per directory
        # would repeatedly scan every row without reducing the peak snapshot size.
        for username, user_rows in rows_by_username.items():
            await _load_account(username)
            try:
                for row in user_rows:
                    try:
                        result = await _process_directory(row, args)
                        if result == "uploaded":
                            completed += 1
                        elif result == "unchanged":
                            unchanged += 1
                            print(json.dumps({
                                "directory_id": int(row["id"]),
                                "status": "unchanged",
                                "reason": "all existing per-file metadata entries are valid",
                            }), flush=True)
                        elif result == "skipped":
                            skipped += 1
                            print(json.dumps({
                                "directory_id": int(row["id"]),
                                "status": "skipped",
                                "reason": "metadata already ready (use --force to rebuild)",
                            }), flush=True)
                        else:
                            dry_runs += 1
                    except Exception as error:
                        failures += 1
                        print(json.dumps({
                            "directory_id": int(row["id"]),
                            "status": "failed",
                            "error": type(error).__name__,
                            "message": str(error)[:300],
                        }), flush=True)
            finally:
                await _clear_account(username)

        print(json.dumps({
            "summary": True,
            "processed": completed + dry_runs + unchanged,
            "uploaded": completed,
            "dry_run": dry_runs,
            "skipped": skipped,
            "unchanged": unchanged,
            "failed": failures,
        }), flush=True)
        return 1 if failures else 0
    finally:
        if discord_thread is not None:
            try:
                await asyncio.wait_for(Discord.shutdown(), timeout=10)
            except Exception:
                pass
            await asyncio.to_thread(discord_thread.join, 10)
            try:
                await Discord.close_download_session()
            finally:
                await MemoryManager.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
