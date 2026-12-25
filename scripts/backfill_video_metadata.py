#!/usr/bin/env python3
"""Backfill structured video metadata from the first and last Discord parts.

Run from the repository root:
    python -m scripts.backfill_video_metadata
    python -m scripts.backfill_video_metadata --username dream --limit 100
    python -m scripts.backfill_video_metadata --file-id 123 --force
    python -m scripts.backfill_video_metadata --dry-run

For each video, FFprobe reads from a bounded in-memory reader whose only remote
reads are the complete first and last Discord parts. Parsed values are stored at
files.description.metadata, which is already returned with directory listings.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from threading import Thread
from time import monotonic
from typing import Any

from backend.database.connection import POOL
from core.discord_storage import Discord
from core.file_metadata import describe_remote, is_video_media


VIDEO_NAME_SQL = r"\.(mp4|m4v|mov|mkv|webm|avi|mpeg|mpg|ts|m2ts|flv|wmv|3gp|3g2)$"



def format_file_summary(status: str, file_id: int, name: str, metadata: dict[str, Any]) -> str:
    """Format a compact, human-readable summary for one processed video."""
    video = metadata.get("video") if isinstance(metadata.get("video"), dict) else {}
    audio_tracks = metadata.get("audio_tracks") or []
    subtitle_tracks = metadata.get("subtitle_tracks") or []
    chapters = metadata.get("chapters") or []
    warnings = metadata.get("metadata_warnings") or []

    width = video.get("width") or metadata.get("width")
    height = video.get("height") or metadata.get("height")
    resolution = f"{width}x{height}" if width and height else "unknown resolution"
    codec = video.get("codec") or metadata.get("video_codec") or "unknown codec"
    frame_rate = video.get("frame_rate") or metadata.get("frame_rate")
    fps = f", {frame_rate:g} FPS" if isinstance(frame_rate, (int, float)) else ""
    duration = metadata.get("duration_seconds")
    duration_text = f"{duration / 60:.1f} min" if isinstance(duration, (int, float)) else "unknown duration"
    container = metadata.get("container") or "unknown container"
    metadata_status = metadata.get("metadata_status") or "unknown"

    summary = (
        f"[{status}] id={file_id} {name}: "
        f"{metadata_status}; {resolution}, {codec}{fps}; {duration_text}; "
        f"{container}; audio={len(audio_tracks)}, subtitles={len(subtitle_tracks)}, "
        f"chapters={len(chapters)}"
    )
    if warnings:
        summary += f"; warnings={len(warnings)} ({'; '.join(str(item) for item in warnings)})"
    return summary

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--username", help="Only backfill files owned by this account.")
    parser.add_argument("--file-id", type=int, help="Backfill one file ID only.")
    parser.add_argument("--limit", type=int, help="Maximum number of files to inspect.")
    parser.add_argument("--batch-size", type=int, default=100, help="Database read batch size (default: 100).")
    parser.add_argument("--startup-timeout", type=float, default=90, help="Discord startup timeout in seconds.")
    parser.add_argument("--force", action="store_true", help="Recompute metadata even when description.metadata already exists.")
    parser.add_argument("--dry-run", action="store_true", help="Download and inspect metadata without updating PostgreSQL.")
    args = parser.parse_args()

    if args.file_id is not None and args.file_id <= 0:
        parser.error("--file-id must be positive.")
    if args.limit is not None and args.limit <= 0:
        parser.error("--limit must be positive.")
    if args.batch_size <= 0:
        parser.error("--batch-size must be positive.")
    if args.startup_timeout <= 0:
        parser.error("--startup-timeout must be positive.")
    return args


def fetch_video_batch(
    *,
    last_id: int,
    batch_size: int,
    username: str | None,
    file_id: int | None,
    force: bool,
) -> list[dict[str, Any]]:
    """Read video candidates and their ordered Discord references."""
    conditions = [
        # Psycopg uses percent signs for placeholders; double SQL LIKE/regex
        # pattern percent signs so they are treated as literal query characters.
        "(lower(COALESCE(f.type, '') ) LIKE 'video/%%' OR lower(f.name) ~ %s)",
        "f.id > %s",
        "COALESCE(cardinality(fl.links), 0) > 0",
    ]
    params: list[object] = [VIDEO_NAME_SQL, last_id]

    if username:
        conditions.append("f.username = %s")
        params.append(username)
    if file_id is not None:
        conditions.append("f.id = %s")
        params.append(file_id)
    if not force:
        # Older duration-only metadata used no schema_version or version 1.
        conditions.append("COALESCE((f.description->'metadata'->>'schema_version')::int, 0) < 2")

    query = f"""
        SELECT
            f.id,
            f.username,
            f.name,
            f.type,
            f.size,
            f.description,
            f.modified_at,
            fl.links
        FROM public.files AS f
        INNER JOIN public.file_links AS fl ON fl.file_id = f.id
        WHERE {" AND ".join(conditions)}
        ORDER BY f.id
        LIMIT %s;
    """
    params.append(batch_size)

    with POOL.connection() as connection:
        connection.execute("SET LOCAL statement_timeout = '30s';")
        rows = connection.execute(query, tuple(params)).fetchall()
        connection.commit()
    return [dict(row) for row in rows]


def persist_metadata(row: dict[str, Any], metadata: dict[str, Any], *, force: bool) -> bool:
    """Store a metadata object without overwriting a concurrently edited file."""
    if not metadata:
        return False

    metadata_json = json.dumps(metadata, separators=(",", ":"), ensure_ascii=False)
    query = """
        UPDATE public.files
        SET description = (
            COALESCE(description, '{}'::jsonb)
                - 'width'
                - 'height'
                - 'duration_seconds'
                - 'duration_estimated'
        ) || jsonb_build_object('metadata', %s::jsonb)
        WHERE id = %s
          AND username = %s
          AND size = %s
          AND modified_at = %s
          AND (%s OR COALESCE((description->'metadata'->>'schema_version')::int, 0) < 2);
    """
    with POOL.connection() as connection:
        connection.execute("SET LOCAL statement_timeout = '30s';")
        cursor = connection.execute(
            query,
            (
                metadata_json,
                int(row["id"]),
                str(row["username"]),
                int(row["size"]),
                row["modified_at"],
                bool(force),
            ),
        )
        updated = cursor.rowcount == 1
        connection.commit()
    return updated


async def start_discord(startup_timeout: float) -> Thread:
    """Start the Discord client and wait until its storage channels are ready."""
    await Discord.initialize_download_session()
    Discord.ready = False
    Discord.startup_error = None

    thread = Thread(target=Discord.main, daemon=True, name="storelimitless-video-metadata-backfill")
    thread.start()

    deadline = monotonic() + startup_timeout
    while not Discord.ready:
        if Discord.startup_error is not None:
            raise RuntimeError("Discord failed to initialize") from Discord.startup_error
        if not thread.is_alive():
            raise RuntimeError("Discord client exited before becoming ready")
        if monotonic() >= deadline:
            raise TimeoutError(f"Discord did not become ready within {startup_timeout:g} seconds")
        await asyncio.sleep(0.1)

    return thread


async def run_backfill(args: argparse.Namespace) -> int:
    thread: Thread | None = None
    scanned = saved = skipped = failed = 0
    last_id = 0

    try:
        thread = await start_discord(args.startup_timeout)
        print("Discord storage connection ready. Starting video metadata backfill.")

        while args.limit is None or scanned < args.limit:
            batch_size = args.batch_size
            if args.limit is not None:
                batch_size = min(batch_size, args.limit - scanned)

            rows = await asyncio.to_thread(
                fetch_video_batch,
                last_id=last_id,
                batch_size=batch_size,
                username=args.username,
                file_id=args.file_id,
                force=args.force,
            )
            if not rows:
                break

            for row in rows:
                last_id = int(row["id"])
                scanned += 1
                links = list(row.get("links") or [])
                if not links or not is_video_media(str(row["name"]), str(row["type"] or "")):
                    skipped += 1
                    print(f"[skip] id={last_id} {row['name']}: no valid video parts")
                    continue

                file = type("MetadataFile", (), {
                    "id": last_id,
                    "username": str(row["username"]),
                    "name": str(row["name"]),
                    "type": str(row["type"] or "application/octet-stream"),
                    "size": int(row["size"] or 0),
                    "links": links,
                    "links_loaded": True,
                })()

                try:
                    description = await describe_remote(file)
                    metadata = description.get("metadata") if isinstance(description, dict) else None
                    if not isinstance(metadata, dict) or not metadata:
                        failed += 1
                        print(f"[fail] id={last_id} {row['name']}: could not extract video metadata")
                        continue

                    if args.dry_run:
                        saved += 1
                        print(format_file_summary("dry-run", last_id, str(row["name"]), metadata))
                        continue

                    updated = await asyncio.to_thread(
                        persist_metadata, row, metadata, force=args.force
                    )
                    if updated:
                        saved += 1
                        print(format_file_summary("saved", last_id, str(row["name"]), metadata))
                    else:
                        skipped += 1
                        print(f"[skip] id={last_id} {row['name']}: row changed or metadata already exists")
                except Exception as error:
                    failed += 1
                    print(f"[fail] id={last_id} {row['name']}: {type(error).__name__}: {error}", file=sys.stderr)

            if args.file_id is not None:
                break

        print(
            "Backfill complete: "
            f"scanned={scanned} saved={saved} skipped={skipped} failed={failed}"
            + (" dry_run=true" if args.dry_run else "")
        )
        return 1 if failed else 0

    finally:
        try:
            if thread is not None:
                await Discord.shutdown()
                await asyncio.to_thread(thread.join, 10)
        finally:
            await Discord.close_download_session()


def main() -> int:
    args = parse_args()
    return asyncio.run(run_backfill(args))


if __name__ == "__main__":
    raise SystemExit(main())
