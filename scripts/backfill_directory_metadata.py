#!/usr/bin/env python3
"""Directory-by-directory backfill for non-recursive preview archives."""
from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
from pathlib import Path

from backend.database.connection import POOL
from backend.database.models import Directory, File
from backend.database.state_store import MemoryManager
from core.directory_metadata import build_directory_archives
from core.discord_storage import Discord


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory-id", type=int)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    return parser.parse_args()


async def main():
    args = parse_args()
    with POOL.connection() as connection:
        if args.directory_id:
            rows = connection.execute(
                "SELECT id, path, username FROM public.directories WHERE id=%s AND deleted_at IS NULL",
                (args.directory_id,),
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT id, path, username FROM public.directories WHERE deleted_at IS NULL ORDER BY id"
            ).fetchall()
    if args.limit:
        rows = rows[:args.limit]
    for row in rows:
        directory_id = int(row["id"])
        username = str(row["username"])
        directory = await Directory.get(username, did=directory_id)
        if directory is None:
            continue
        files = await File.get_all(username, directory_id=directory_id)
        sources = []
        with tempfile.TemporaryDirectory(prefix=f"sl-dir-{directory_id}-") as temporary:
            root = Path(temporary)
            for file in files:
                if file.id is None:
                    continue
                destination = root / f"{file.id}.source"
                await file.ensure_links()
                with destination.open("wb") as output:
                    for index in range(len(file.links)):
                        expected = min(
                            Discord.MAX_SIZE,
                            max(0, file.size - index * Discord.MAX_SIZE),
                        )
                        chunk = await file.download_part(index, expected)
                        output.write(chunk)
                sources.append(({
                    "id": file.id, "name": file.name, "type": file.type,
                    "size": file.size,
                }, destination))
            archives, manifest = build_directory_archives(
                directory_id, str(directory.path), sources, root / "package"
            )
            print(json.dumps({
                "directory_id": directory_id,
                "files": len(manifest["files"]),
                "shards": len(archives),
                "dry_run": args.dry_run,
            }))
            if args.dry_run:
                continue
            refs = []
            for archive in archives:
                archive_file = File(
                    directory_id=directory_id,
                    name=archive.name,
                    type="application/zip",
                    size=archive.stat().st_size,
                    description=None,
                    links=[],
                    username=username,
                )
                from core.transfer import upload_archive_file
                archive_ref = await upload_archive_file(archive_file, archive)
                refs.append(archive_ref)
            await Directory.set_metadata_archives(username, directory_id, refs, manifest)


if __name__ == "__main__":
    asyncio.run(main())
