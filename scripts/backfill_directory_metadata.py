#!/usr/bin/env python3
"""Build and upload non-recursive preview archives one directory at a time.

Run from the repository root after configuring the normal StoreLimitless
PostgreSQL and Discord environment variables:
    python -m scripts.backfill_directory_metadata --dry-run
    python -m scripts.backfill_directory_metadata --limit 5
    python -m scripts.backfill_directory_metadata --directory-id 123 --force
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import shutil
from pathlib import Path
from threading import Thread
from time import monotonic
import tempfile

from core.directory_metadata import (
    _kind,
    BACKFILL_VIDEO_SAMPLE_CONCURRENCY,
    generate_range_video_preview,
    build_directory_archives,
    upload_directory_archives,
    resolve_public_stream_url,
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


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory-id", type=int, help="Process only this directory ID")
    parser.add_argument("--limit", type=int, default=0, help="Maximum number of directories to process")
    parser.add_argument("--dry-run", action="store_true", help="Generate ZIPs and report results without uploading")
    parser.add_argument("--force", action="store_true", help="Rebuild directories that already have ready metadata")
    args = parser.parse_args()
    if args.directory_id is not None and args.directory_id <= 0:
        parser.error("--directory-id must be a positive integer")
    if args.limit < 0:
        parser.error("--limit cannot be negative")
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


async def _process_directory(row, args: argparse.Namespace) -> str:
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
            print(json.dumps({
                "directory_id": directory_id,
                "file_id": int(file.id),
                "file": file.name,
                "status": "downloading",
                "size": int(file.size or 0),
            }, separators=(",", ":")), flush=True)
            file_record = {
                "id": int(file.id),
                "name": file.name,
                "type": file.type,
                "size": max(0, int(file.size or 0)),
            }

            if _kind(file.name, file.type or "") == "video":
                share_id = str(getattr(file, "public_slug", "") or "").strip()
                if not re.fullmatch(r"[0-9a-f]{32}", share_id):
                    raise ValueError(
                        f"File {file.id} has no valid public share ID; cannot generate a range preview"
                    )
                # Bypass the browser-facing /s/{id} route and Vercel redirect.
                # Resolve the current tunnel so FFmpeg sends Range requests straight to FastAPI.
                print(json.dumps({
                    "directory_id": directory_id, "file_id": int(file.id),
                    "status": "resolving_stream_url",
                }, separators=(",", ":")), flush=True)
                try:
                    stream_url = resolve_public_stream_url(share_id)
                except Exception as backend_error:
                    raise ConnectionError(
                        f"Cannot generate range preview for file {file.id}: "
                        f"no reachable local or cloud backend: {backend_error}"
                    ) from backend_error
                print(json.dumps({
                    "directory_id": directory_id, "file_id": int(file.id),
                    "status": "using_api_range_source",
                    "source": stream_url.split("/public/")[0],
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
                    source_url=stream_url,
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
            sources.append(({
                "id": int(file.id),
                "name": file.name,
                "type": file.type,
                "size": expected_total,
            }, destination))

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
    completed = skipped = dry_runs = 0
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
            "processed": completed + dry_runs,
            "uploaded": completed,
            "dry_run": dry_runs,
            "skipped": skipped,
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
