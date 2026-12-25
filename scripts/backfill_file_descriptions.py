#!/usr/bin/env python3
"""Rebuild missing public.files.description JSONB from the original stored files.

Run from the repository root after applying the description-column migration:
    python -m scripts.backfill_file_descriptions                 # preview only
    python -m scripts.backfill_file_descriptions --apply         # write missing values
    python -m scripts.backfill_file_descriptions --directory-id 207 --apply
    python -m scripts.backfill_file_descriptions --file-id 123 --apply

Files are downloaded one at a time and one storage chunk at a time. Existing
non-NULL descriptions are never overwritten unless --overwrite is supplied.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Any


VIDEO_RANGE_PROBE_MAX_BYTES = 64 * 1024 * 1024
VIDEO_SUFFIXES = {
    ".mkv", ".mp4", ".mov", ".webm", ".avi", ".m4v", ".ts", ".mpg", ".mpeg",
    ".m2ts", ".flv", ".wmv", ".3gp", ".3g2",
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--directory-id", type=int)
    scope.add_argument("--file-id", type=int)
    parser.add_argument("--limit", type=int, default=0, help="Maximum files to inspect (0 = unlimited)")
    parser.add_argument("--apply", action="store_true", help="Write reconstructed descriptions to PostgreSQL")
    parser.add_argument("--overwrite", action="store_true", help="Replace existing descriptions as well")
    args = parser.parse_args()
    if args.directory_id is not None and args.directory_id <= 0:
        parser.error("--directory-id must be positive")
    if args.file_id is not None and args.file_id <= 0:
        parser.error("--file-id must be positive")
    if args.limit < 0:
        parser.error("--limit cannot be negative")
    if args.overwrite and not args.apply:
        parser.error("--overwrite requires --apply")
    return args


def _probe_media(path: Path) -> dict[str, Any] | None:
    executable = shutil.which("ffprobe")
    if not executable:
        return None
    try:
        result = subprocess.run(
            [executable, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
            check=True, capture_output=True, text=True, timeout=90,
        )
        payload = json.loads(result.stdout)
        streams = payload.get("streams") or []
        video = next((item for item in streams if item.get("codec_type") == "video"), None)
        fmt = payload.get("format") or {}
        description: dict[str, Any] = {}
        if video:
            if video.get("width") is not None:
                description["width"] = int(video["width"])
            if video.get("height") is not None:
                description["height"] = int(video["height"])
        duration = fmt.get("duration") or next(
            (item.get("duration") for item in streams if item.get("duration")), None
        )
        if duration is not None:
            try:
                seconds = float(duration)
                if seconds > 0:
                    description["duration_seconds"] = round(seconds, 3)
            except (TypeError, ValueError):
                pass
        return description or None
    except (OSError, subprocess.SubprocessError, ValueError, json.JSONDecodeError):
        return None


async def _probe_video_range(file) -> dict[str, Any] | None:
    """Read video metadata through bounded byte ranges backed by Discord chunks."""
    from aiohttp import web
    from asyncio import Lock

    executable = shutil.which("ffprobe")
    size = max(0, int(file.size or 0))
    if not executable or size <= 0:
        return None

    budget = {"used": 0}
    budget_lock = Lock()

    async def handle(request):
        if request.method == "HEAD":
            return web.Response(headers={"Accept-Ranges": "bytes", "Content-Length": str(size)})
        range_header = request.headers.get("Range", "")
        match = re.fullmatch(r"bytes=(\d+)-(\d*)", range_header)
        if request.method != "GET" or match is None:
            return web.Response(status=416, headers={"Content-Range": f"bytes */{size}"})
        start = int(match.group(1))
        end = int(match.group(2)) if match.group(2) else size - 1
        if start < 0 or end < start or start >= size:
            return web.Response(status=416, headers={"Content-Range": f"bytes */{size}"})
        end = min(end, size - 1)
        length = end - start + 1
        async with budget_lock:
            if budget["used"] + length > VIDEO_RANGE_PROBE_MAX_BYTES:
                return web.Response(status=509, text="Video metadata probe byte budget exceeded")
            budget["used"] += length
        iterator = file.stream_range(start, end)
        try:
            first = await anext(iterator)
        except StopAsyncIteration:
            await iterator.aclose()
            return web.Response(status=502, text="Empty Discord range response")
        except Exception as error:
            await iterator.aclose()
            return web.Response(status=502, text=f"Discord range failed: {type(error).__name__}")
        response = web.StreamResponse(status=206, headers={
            "Accept-Ranges": "bytes", "Content-Range": f"bytes {start}-{end}/{size}",
            "Content-Length": str(length), "Content-Type": "application/octet-stream",
        })
        await response.prepare(request)
        try:
            await response.write(first)
            async for block in iterator:
                await response.write(block)
            await response.write_eof()
        finally:
            await iterator.aclose()
        return response

    app = web.Application(client_max_size=1024)
    app.router.add_route("*", "/file", handle)
    runner = web.AppRunner(app, access_log=None)
    try:
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        sockets = site._server.sockets
        if not sockets:
            raise RuntimeError("Could not bind video metadata range server")
        url = f"http://127.0.0.1:{sockets[0].getsockname()[1]}/file"
        command = [executable, "-v", "error", "-show_format", "-show_streams", "-of", "json", "-seekable", "1", url]
        try:
            result = await asyncio.to_thread(
                subprocess.run, command, check=True, capture_output=True,
                text=True, timeout=75,
            )
            payload = json.loads(result.stdout)
            streams = payload.get("streams") or []
            video = next((item for item in streams if item.get("codec_type") == "video"), None)
            fmt = payload.get("format") or {}
            description: dict[str, Any] = {}
            if video:
                if video.get("width") is not None:
                    description["width"] = int(video["width"])
                if video.get("height") is not None:
                    description["height"] = int(video["height"])
            duration = fmt.get("duration") or next(
                (item.get("duration") for item in streams if item.get("duration")), None
            )
            if duration is not None:
                seconds = float(duration)
                if seconds > 0:
                    description["duration_seconds"] = round(seconds, 3)
            if description:
                description["range_bytes_read"] = budget["used"]
            return description or None
        except subprocess.CalledProcessError as error:
            stderr = (error.stderr or "").strip()
            stdout = (error.stdout or "").strip()
            print(json.dumps({
                "file_id": int(getattr(file, "id", 0) or 0),
                "probe": "ffprobe_failed",
                "exit_code": error.returncode,
                "stderr": stderr[-1200:],
                "stdout": stdout[-400:],
                "range_bytes_read": budget["used"],
            }), flush=True)
            return None
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, json.JSONDecodeError) as error:
            print(json.dumps({
                "file_id": int(getattr(file, "id", 0) or 0),
                "probe": "range_probe_failed",
                "error": type(error).__name__,
                "message": str(error)[:800],
                "range_bytes_read": budget["used"],
            }), flush=True)
            return None
    finally:
        await runner.cleanup()


def describe_file(path: Path, name: str, mime_type: str) -> dict[str, Any] | None:
    suffix = Path(name).suffix.casefold()
    mime = (mime_type or "").casefold()

    if mime.startswith("image/") or suffix in {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tiff", ".tif", ".avif"}:
        try:
            from PIL import Image
            with Image.open(path) as image:
                return {"width": int(image.width), "height": int(image.height), "format": str(image.format or "").casefold() or None}
        except Exception:
            return None

    # Media descriptions intentionally contain only duration and, for video, dimensions.
    # Codec and channel details are omitted to keep the description compact.
    if mime.startswith(("video/", "audio/")) or suffix in {
        ".mkv", ".mp4", ".mov", ".webm", ".avi", ".m4v", ".ts", ".mpg", ".mpeg",
        ".m2ts", ".flv", ".wmv", ".3gp", ".3g2", ".mp3", ".m4a", ".aac", ".flac",
        ".wav", ".ogg", ".opus", ".wma",
    }:
        return _probe_media(path)

    if mime == "application/pdf" or suffix == ".pdf":
        try:
            import fitz
            with fitz.open(path) as document:
                return {"pages": int(document.page_count)} if document.page_count >= 0 else None
        except Exception:
            return None

    if suffix == ".pptx":
        try:
            with zipfile.ZipFile(path) as archive:
                slides = sum(
                    1 for member in archive.namelist()
                    if re.fullmatch(r"ppt/slides/slide[0-9]+\.xml", member)
                )
            return {"slides": slides} if slides else None
        except (OSError, zipfile.BadZipFile):
            return None

    if mime.startswith("text/") or suffix in {
        ".txt", ".md", ".rst", ".csv", ".log", ".json", ".xml", ".yaml", ".yml", ".py",
        ".js", ".jsx", ".ts", ".tsx", ".html", ".css", ".sql", ".sh", ".toml", ".ini",
    }:
        try:
            lines = 0
            characters = 0
            with path.open("rb") as source:
                for raw_line in source:
                    line = raw_line.decode("utf-8", "replace").rstrip("\r\n")
                    lines += 1
                    characters += len(line)
            if lines:
                return {"lines": lines, "average_chars_per_line": round(characters / lines)}
            return {"lines": 0}
        except OSError:
            return None

    return None


async def _download_file(file, destination: Path, chunk_size: int) -> None:
    await file.ensure_links()
    expected_size = max(0, int(file.size or 0))
    expected_parts = (expected_size + chunk_size - 1) // chunk_size if expected_size else 0
    if len(file.links) != expected_parts:
        raise OSError(
            f"File {file.id}: found {len(file.links)} chunk references, expected {expected_parts}"
        )
    written = 0
    with destination.open("wb") as output:
        for index in range(expected_parts):
            expected = min(chunk_size, expected_size - written)
            chunk = await asyncio.wait_for(file.download_part(index, expected), timeout=240)
            if len(chunk) != expected:
                raise OSError(
                    f"File {file.id} chunk {index + 1}: received {len(chunk)} of {expected} bytes"
                )
            output.write(chunk)
            written += len(chunk)
    if written != expected_size:
        raise OSError(f"File {file.id}: downloaded {written} of {expected_size} bytes")


async def main() -> int:
    args = parse_args()
    from backend.database.connection import POOL
    from backend.database.models import File
    from backend.database.postgres_types import Jsonb
    from backend.database.state_store import MemoryManager
    from core.discord_storage import Discord
    from scripts.backfill_directory_metadata import _start_runtime, _load_account, _clear_account

    with POOL.connection() as connection:
        if args.file_id is not None:
            rows = connection.execute(
                """
                SELECT f.id, f.directory_id, f.username, f.name, f.type, f.size, f.description
                FROM public.files AS f
                WHERE f.id = %s AND (%s OR f.description IS NULL);
                """,
                (args.file_id, args.overwrite),
            ).fetchall()
        else:
            query = """
                SELECT f.id, f.directory_id, f.username, f.name, f.type, f.size, f.description
                FROM public.files AS f
                WHERE f.deleted_at IS NULL
            """
            parameters: list[Any] = []

            # Only add the predicate when a directory was requested. Passing
            # None to "%s IS NULL" leaves PostgreSQL unable to infer its type.
            if args.directory_id is not None:
                query += " AND f.directory_id = %s"
                parameters.append(args.directory_id)

            if not args.overwrite:
                query += " AND f.description IS NULL"

            # Process globally in ascending file ID order.
            query += " ORDER BY f.id ASC;"
            rows = connection.execute(query, parameters).fetchall()

    if args.limit:
        rows = rows[:args.limit]
    if not rows:
        print("No files matched the requested scope.")
        return 0

    thread = None
    restored = skipped = failed = 0
    active_username: str | None = None
    try:
        thread = await _start_runtime()
        # Do not group by username: grouping would reorder IDs across accounts.
        # Switch account snapshots only when the next ascending-ID row needs one.
        for row in rows:
            username = str(row["username"])
            if username != active_username:
                if active_username is not None:
                    await _clear_account(active_username)
                await _load_account(username)
                active_username = username

            file_id = int(row["id"])
            try:
                file = await File.get(username, fid=file_id, load_links=False)
                if file is None:
                    raise LookupError("File is missing from the account snapshot")
                if row["description"] is not None and not args.overwrite:
                    skipped += 1
                    continue

                suffix = Path(str(file.name)).suffix.casefold()
                is_video = (
                    str(file.type or "").casefold().startswith("video/")
                    or suffix in VIDEO_SUFFIXES
                )
                if is_video:
                    description = await _probe_video_range(file)
                else:
                    with tempfile.TemporaryDirectory(prefix=f"sl-description-{file_id}-") as temp:
                        source = Path(temp) / (Path(str(file.name)).name or f"{file_id}.bin")
                        await _download_file(file, source, int(Discord.MAX_SIZE))
                        description = await asyncio.to_thread(
                            describe_file, source, str(file.name), str(file.type or "")
                        )

                if not description:
                    skipped += 1
                    print(json.dumps({
                        "file_id": file_id, "status": "no_metadata",
                        "name": str(file.name),
                    }), flush=True)
                    continue

                if args.apply:
                    with POOL.connection() as connection:
                        updated = connection.execute(
                            """
                            UPDATE public.files
                            SET description = %s
                            WHERE id = %s AND username = %s
                              AND (%s OR description IS NULL)
                            RETURNING id;
                            """,
                            (Jsonb(description), file_id, username, args.overwrite),
                        ).fetchone()
                        connection.commit()
                    if updated is None:
                        skipped += 1
                        status = "already_populated"
                    else:
                        restored += 1
                        status = "restored"
                else:
                    restored += 1
                    status = "would_restore"

                print(json.dumps({
                    "file_id": file_id, "directory_id": int(row["directory_id"]),
                    "status": status, "description": description,
                }, ensure_ascii=False), flush=True)
            except Exception as error:
                failed += 1
                print(json.dumps({
                    "file_id": file_id, "status": "failed",
                    "error": type(error).__name__, "message": str(error)[:300],
                }), flush=True)

        print(json.dumps({
            "summary": True, "mode": "apply" if args.apply else "dry_run",
            "restored_or_reconstructed": restored, "skipped": skipped, "failed": failed,
        }), flush=True)
        return 1 if failed else 0
    finally:
        if active_username is not None:
            await _clear_account(active_username)
        if thread is not None:
            try:
                await asyncio.wait_for(Discord.shutdown(), timeout=10)
            except Exception:
                pass
            await asyncio.to_thread(thread.join, 10)
            try:
                await Discord.close_download_session()
            finally:
                await MemoryManager.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
