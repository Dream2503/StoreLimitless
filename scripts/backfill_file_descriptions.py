#!/usr/bin/env python3
"""Rebuild missing public.files.description JSONB from the original stored files.

Run from the repository root after applying the description-column migration:
    python -m scripts.backfill_file_descriptions                 # preview only
    python -m scripts.backfill_file_descriptions --apply         # write missing values
    python -m scripts.backfill_file_descriptions --directory-id 207 --apply
    python -m scripts.backfill_file_descriptions --file-id 123 --apply

Unsupported file types are skipped before storage access. Video metadata uses
the backend's byte-range stream; other supported files download in bounded
batches of Discord chunks. Existing non-NULL descriptions are never overwritten
unless --overwrite is supplied.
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
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tiff", ".tif", ".avif"}
AUDIO_SUFFIXES = {".mp3", ".m4a", ".aac", ".flac", ".wav", ".ogg", ".opus", ".wma"}
TEXT_SUFFIXES = {
    ".txt", ".md", ".rst", ".csv", ".log", ".json", ".xml", ".yaml", ".yml", ".py",
    ".js", ".jsx", ".ts", ".tsx", ".html", ".css", ".sql", ".sh", ".toml", ".ini",
    ".bat", ".cmd", ".inf", ".md5", ".cue",
}


def _metadata_kind(name: str, mime_type: str) -> str | None:
    """Classify formats that describe_file() can handle without reading file contents.

    A None result means this format has no description metadata today. Such files
    must be skipped before resolving their Discord links or downloading any bytes.
    """

    suffix = Path(str(name)).suffix.casefold()
    mime = str(mime_type or "").casefold()
    if mime.startswith("image/") or suffix in IMAGE_SUFFIXES:
        return "image"
    if mime.startswith("video/") or suffix in VIDEO_SUFFIXES:
        return "video"
    if mime.startswith("audio/") or suffix in AUDIO_SUFFIXES:
        return "media"
    if mime == "application/pdf" or suffix == ".pdf":
        return "pdf"
    if suffix == ".pptx":
        return "pptx"
    if mime.startswith("text/") or suffix in TEXT_SUFFIXES:
        return "text"
    return None


def _needs_discord_runtime(rows) -> bool:
    """Only non-video formats need this script's local Discord download client."""

    return any(
        _metadata_kind(row["name"], row["type"] or "") not in {None, "video"}
        for row in rows
    )


def _file_model_kwargs(row) -> dict[str, Any]:
    """Build a lightweight File model directly from one database row.

    This avoids hydrating every file and directory for an account just to backfill
    one description. The durable chunk references are loaded lazily by ensure_links().
    """

    return {
        "id": int(row["id"]),
        "directory_id": int(row["directory_id"]),
        "name": str(row["name"]),
        "type": str(row["type"] or ""),
        "size": max(0, int(row["size"] or 0)),
        "description": row["description"],
        "modified_at": row["modified_at"],
        "links": [],
        "links_loaded": False,
        "cached_part_count": max(0, int(row["total_parts"] or 0)),
        "username": str(row["username"]),
        "public_slug": str(row["public_slug"] or ""),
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
    """Read video metadata with the same Discord range source used by directory backfill.

    Keep this on the shared implementation so byte-range parsing, Discord streaming,
    content type, and FFprobe invocation do not drift between backfill scripts.
    """
    from core.directory_metadata import _run

    if shutil.which("ffprobe") is None or int(file.size or 0) <= 0:
        return None

    share_id = str(getattr(file, "public_slug", "") or "").strip()
    if not re.fullmatch(r"[0-9a-f]{32}", share_id):
        raise ValueError(f"File {file.id} has no valid public share ID for range probing")

    try:
        # Use the direct FastAPI public stream endpoint; it supports HTTP Range.
        source_url = f"http://10.0.1.91:8000/public/stream/{share_id}?external=1"
        result = await asyncio.to_thread(
            _run,
            [
                "ffprobe", "-v", "error", "-show_format", "-show_streams",
                "-show_chapters", "-of", "json", "-seekable", "1", source_url,
            ],
            timeout=90,
        )
        payload = json.loads(result.stdout.decode("utf-8", "replace"))

        streams = payload.get("streams") or []
        video = next(
            (item for item in streams if item.get("codec_type") == "video"),
            None,
        )
        fmt = payload.get("format") or {}
        description: dict[str, Any] = {}

        if video:
            if video.get("width") is not None:
                description["width"] = int(video["width"])
            if video.get("height") is not None:
                description["height"] = int(video["height"])

        duration = fmt.get("duration") or next(
            (item.get("duration") for item in streams if item.get("duration")),
            None,
        )
        if duration is not None:
            seconds = float(duration)
            if seconds > 0:
                description["duration_seconds"] = round(seconds, 3)

        return description or None
    except Exception as error:
        print(json.dumps({
            "file_id": int(getattr(file, "id", 0) or 0),
            "probe": "video_metadata_probe_failed",
            "error": type(error).__name__,
            "message": str(error)[:1200],
        }), flush=True)
        return None


def describe_file(path: Path, name: str, mime_type: str) -> dict[str, Any] | None:
    suffix = Path(name).suffix.casefold()
    mime = (mime_type or "").casefold()

    if mime.startswith("image/") or suffix in IMAGE_SUFFIXES:
        try:
            from PIL import Image
            with Image.open(path) as image:
                return {"width": int(image.width), "height": int(image.height), "format": str(image.format or "").casefold() or None}
        except Exception:
            return None

    # Media descriptions intentionally contain only duration and, for video, dimensions.
    # Codec and channel details are omitted to keep the description compact.
    if mime.startswith(("video/", "audio/")) or suffix in {
        *VIDEO_SUFFIXES, *AUDIO_SUFFIXES,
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
        *TEXT_SUFFIXES,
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


async def _download_file(
    file,
    destination: Path,
    chunk_size: int,
    *,
    max_concurrency: int = 1,
) -> None:
    """Download Discord parts in bounded batches, preserving exact file byte order."""

    if chunk_size <= 0:
        raise ValueError("Discord storage chunk size must be positive")
    await file.ensure_links()
    expected_size = max(0, int(file.size or 0))
    expected_parts = (expected_size + chunk_size - 1) // chunk_size if expected_size else 0
    if len(file.links) != expected_parts:
        raise OSError(
            f"File {file.id}: found {len(file.links)} chunk references, expected {expected_parts}"
        )

    concurrency = max(1, min(int(max_concurrency), expected_parts or 1))
    written = 0
    with destination.open("wb") as output:
        for batch_start in range(0, expected_parts, concurrency):
            indexes = range(batch_start, min(batch_start + concurrency, expected_parts))
            expected_sizes = [
                min(chunk_size, expected_size - index * chunk_size)
                for index in indexes
            ]
            batch_indexes = list(indexes)
            results = await asyncio.gather(
                *(
                    asyncio.wait_for(file.download_part(index, expected), timeout=240)
                    for index, expected in zip(batch_indexes, expected_sizes)
                ),
                return_exceptions=True,
            )
            for index, expected, result in zip(batch_indexes, expected_sizes, results):
                if isinstance(result, BaseException):
                    raise result
                chunk = result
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
    from scripts.backfill_directory_metadata import _start_runtime

    with POOL.connection() as connection:
        if args.file_id is not None:
            rows = connection.execute(
                """
                SELECT
                    f.id, f.directory_id, f.username, f.name, f.type, f.size,
                    f.description, f.public_slug, f.modified_at,
                    COALESCE(cardinality(fl.links), 0) AS total_parts
                FROM public.files AS f
                LEFT JOIN public.file_links AS fl ON fl.file_id = f.id
                WHERE f.id = %s
                  AND f.deleted_at IS NULL
                  AND (%s OR f.description IS NULL);
                """,
                (args.file_id, args.overwrite),
            ).fetchall()
        else:
            query = """
                SELECT
                    f.id, f.directory_id, f.username, f.name, f.type, f.size,
                    f.description, f.public_slug, f.modified_at,
                    COALESCE(cardinality(fl.links), 0) AS total_parts
                FROM public.files AS f
                LEFT JOIN public.file_links AS fl ON fl.file_id = f.id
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
    try:
        # A video-only/unsupported backfill does not need to start the local Discord
        # bot or hydrate the complete account cache. The video probe reads the
        # configured backend's range endpoint directly; other supported formats
        # need the Discord client to retrieve their stored chunks.
        if _needs_discord_runtime(rows):
            thread = await _start_runtime()

        for row in rows:
            file_id = int(row["id"])
            username = str(row["username"])
            try:
                kind = _metadata_kind(str(row["name"]), str(row["type"] or ""))
                if kind is None:
                    skipped += 1
                    print(json.dumps({
                        "file_id": file_id, "status": "no_metadata",
                        "name": str(row["name"]),
                    }), flush=True)
                    continue

                if row["description"] is not None and not args.overwrite:
                    skipped += 1
                    continue

                file = File(**_file_model_kwargs(row))
                if kind == "video":
                    description = await _probe_video_range(file)
                else:
                    with tempfile.TemporaryDirectory(prefix=f"sl-description-{file_id}-") as temp:
                        source = Path(temp) / (Path(str(file.name)).name or f"{file_id}.bin")
                        await _download_file(
                            file,
                            source,
                            int(Discord.MAX_SIZE),
                            max_concurrency=int(Discord.MAX_PARALLEL_DOWNLOADS),
                        )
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
