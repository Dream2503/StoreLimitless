"""Backfill encoded video dimensions into public.files.description.

Run from the repository root:
    python -m scripts.tools.backfill_video_dimensions ~/env.py

The supplied env.py is loaded into the existing core.utils.env module slot before
backend imports. Secrets are never printed. Discord bytes are inspected through
the existing bounded range reader; complete video files are not downloaded.
"""
from __future__ import annotations

import argparse
import asyncio
import importlib.util
import re
import sys
from pathlib import Path
from threading import Thread
from time import monotonic
from types import SimpleNamespace
from typing import Any


VIDEO_SUFFIXES = (
    ".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".mpeg", ".mpg",
    ".ts", ".m2ts", ".flv", ".wmv", ".3gp", ".3g2",
)
DIMENSION_PATTERN = re.compile(r"\b\d{2,5}\s*[×x]\s*\d{2,5}\s*px\b", re.IGNORECASE)


def load_env_module(path: Path) -> None:
    """Load the caller-selected local env.py as core.utils.env before app imports."""
    spec = importlib.util.spec_from_file_location("core.utils.env", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load configuration file: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["core.utils.env"] = module
    spec.loader.exec_module(module)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Backfill video dimensions in StoreLimitless file descriptions.")
    parser.add_argument("env_file", type=Path, help="Path to the local env.py containing StoreLimitless credentials")
    parser.add_argument("--limit", type=int, default=0, help="Process at most this many files (0 means no limit)")
    parser.add_argument("--dry-run", action="store_true", help="Inspect files and print proposed updates without writing")
    parser.add_argument("--force", action="store_true", help="Re-probe files that already have dimensions")
    return parser.parse_args()


def fetch_video_rows(pool: Any, limit: int) -> list[dict[str, Any]]:
    """Fetch video candidates and their ordered Discord references without hydrating all account state."""
    suffixes = list(VIDEO_SUFFIXES)
    query = """
        SELECT f.id, f.username, f.name, f.type, f.size, f.description,
               fl.links
        FROM public.files AS f
        JOIN public.file_links AS fl ON fl.file_id = f.id
        WHERE (
            left(lower(COALESCE(f.type, '')), 6) = 'video/'
            OR right(lower(f.name), 3) = ANY(%s)
            OR right(lower(f.name), 4) = ANY(%s)
            OR right(lower(f.name), 5) = ANY(%s)
        )
        AND jsonb_array_length(fl.links) > 0
        ORDER BY f.id;
    """
    three = [suffix for suffix in suffixes if len(suffix) == 3]
    four = [suffix for suffix in suffixes if len(suffix) == 4]
    five = [suffix for suffix in suffixes if len(suffix) == 5]
    with pool.connection() as connection:
        rows = connection.execute(query, (three, four, five)).fetchall()
    return list(rows[:limit] if limit > 0 else rows)


def normalize_links(value: object) -> list[tuple[str, str | None]]:
    if not isinstance(value, list):
        return []
    links: list[tuple[str, str | None]] = []
    for item in value:
        if not isinstance(item, (list, tuple)) or not item:
            continue
        reference = str(item[0] or "")
        cdn_url = str(item[1]) if len(item) > 1 and item[1] else None
        if reference:
            links.append((reference, cdn_url))
    return links


async def backfill(args: argparse.Namespace) -> int:
    from backend.database.connection import POOL
    from core.discord_storage import Discord
    from core.file_metadata import DEFAULT_REMOTE_BUDGET, RemoteMetadataReader, duration_label, video_description
    from core.metadata_probe import ffprobe_executable, probe_remote_metadata

    if ffprobe_executable() is None:
        raise RuntimeError("FFprobe is required for the video-dimension backfill but was not found.")

    bot_thread = Thread(target=Discord.main, name="storelimitless-discord-maintenance", daemon=True)
    bot_thread.start()
    try:
        deadline = monotonic() + 90
        while not Discord.ready and Discord.startup_error is None and bot_thread.is_alive() and monotonic() < deadline:
            await asyncio.sleep(0.2)
        if not Discord.ready:
            if Discord.startup_error is not None:
                raise RuntimeError(f"Discord client failed to initialize: {type(Discord.startup_error).__name__}")
            raise TimeoutError("Discord client did not become ready within 90 seconds")

        await Discord.initialize_download_session()
        rows = await asyncio.to_thread(fetch_video_rows, POOL, args.limit)
        print(f"Found {len(rows):,} candidate video records.")
        inspected = updated = skipped = failed = 0

        for row in rows:
            file_id = int(row["id"])
            username = str(row["username"])
            name = str(row["name"])
            old_description = str(row["description"]) if row["description"] is not None else None
            if not args.force and old_description and DIMENSION_PATTERN.search(old_description):
                skipped += 1
                continue

            links = normalize_links(row["links"])
            if not links:
                skipped += 1
                continue

            file = SimpleNamespace(
                id=file_id,
                username=username,
                name=name,
                type=str(row["type"] or ""),
                size=int(row["size"] or 0),
                links=links,
                links_loaded=True,
            )
            reader = RemoteMetadataReader(file, asyncio.get_running_loop(), DEFAULT_REMOTE_BUDGET)
            try:
                seconds, width, height, reason = await probe_remote_metadata(reader, name, file.type)
                inspected += 1
                if not width or not height:
                    failed += 1
                    print(f"[{file_id}] SKIP {name}: {reason}; no video dimensions found")
                    continue

                duration = duration_label(seconds)
                if duration is None and old_description:
                    duration = old_description
                new_description = video_description(width, height, duration)
                if args.dry_run:
                    print(f"[{file_id}] WOULD UPDATE {name}: {new_description}")
                    updated += 1
                    continue

                def persist() -> bool:
                    with POOL.connection() as connection:
                        cursor = connection.execute(
                            """
                            UPDATE public.files
                            SET description = %s
                            WHERE id = %s AND username = %s
                              AND description IS NOT DISTINCT FROM %s;
                            """,
                            (new_description, file_id, username, old_description),
                        )
                        connection.commit()
                        return cursor.rowcount == 1

                if await asyncio.to_thread(persist):
                    updated += 1
                    print(f"[{file_id}] UPDATED {name}: {new_description}")
                else:
                    skipped += 1
                    print(f"[{file_id}] SKIP {name}: description changed during inspection")
            except Exception as error:
                failed += 1
                print(f"[{file_id}] FAILED {name}: {type(error).__name__}")
            finally:
                reader.stopped = True

        print(
            f"Finished. inspected={inspected:,} updated={updated:,} "
            f"skipped={skipped:,} failed={failed:,}"
        )
        return 1 if failed else 0
    finally:
        try:
            await Discord.close_download_session()
        finally:
            await Discord.shutdown()
            await asyncio.to_thread(bot_thread.join, 15)


def main() -> int:
    args = parse_args()
    env_file = args.env_file.expanduser().resolve()
    if not env_file.is_file():
        raise SystemExit(f"Configuration file not found: {env_file}")
    if args.limit < 0:
        raise SystemExit("--limit must be zero or a positive integer")

    repository_root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(repository_root))
    load_env_module(env_file)
    return asyncio.run(backfill(args))


if __name__ == "__main__":
    raise SystemExit(main())
