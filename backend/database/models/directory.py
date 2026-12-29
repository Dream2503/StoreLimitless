"""
Directory model and persistence operations. A directory is represented by a path owned by a user; directory metadata is stored in PostgreSQL and
cached in MemoryManager.
"""

from asyncio import to_thread
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

from pydantic import Field
from .base import StoreLimitlessModel

from backend.database.connection import POOL
from backend.database.state_store import MemoryManager
from core.storage import Database
from core.utils import write_log


class Directory(StoreLimitlessModel):
    """Represent a user-owned directory, including its path, modification time, and optional trash timestamp."""

    id: int | None = None
    path: Path
    metadata: dict = Field(default_factory=lambda: {"schema_version": 2, "status": "empty", "generation": 0, "archives": []})
    modified_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    deleted_at: datetime | None = None
    favorite: bool = False
    tags: list[str] = Field(default_factory=list)
    public_slug: str = ""
    username: str

    def __repr__(self) -> str:
        """Return a readable representation of the directory metadata."""

        return (
            f"Directory(id={self.id}, "
            f"path={self.path!r}, "
            f"modified_at={self.modified_at}, "
            f"deleted_at={self.deleted_at}, "
            f"public_slug={self.public_slug!r}, "
            f"username={self.username!r})"
        )

    async def save(self) -> None:
        """Create a directory and update its cache entry."""

        if self.id is not None:
            return

        with POOL.connection() as connection:
            try:
                if self.path != Path("/home"):
                    parent = connection.execute(
                        """
                        SELECT id
                        FROM public.directories
                        WHERE username = %s AND path = %s AND deleted_at IS NULL
                        FOR UPDATE;
                        """,
                        (self.username, str(self.path.parent)),
                    ).fetchone()
                    if parent is None:
                        raise ValueError("Parent directory no longer exists")

                # The parent-row lock serializes concurrent name allocation in
                # this folder, including creates from separate backend clients.
                original_path = self.path
                suffix = 0
                while connection.execute(
                    "SELECT 1 FROM public.directories WHERE username = %s AND path = %s LIMIT 1",
                    (self.username, str(self.path)),
                ).fetchone() is not None:
                    suffix += 1
                    self.path = original_path.with_name(f"{original_path.name}({suffix})")

                inserted = connection.execute(
                    """
                    INSERT INTO public.directories (path, modified_at, deleted_at, username)
                    VALUES (%s, %s, %s, %s)
                    RETURNING id, public_slug;
                    """,
                    (str(self.path), self.modified_at, self.deleted_at, self.username),
                ).fetchone()

                if inserted is None:
                    raise RuntimeError("PostgreSQL did not return the inserted directory ID and public slug")
                self.id = int(inserted["id"])
                self.public_slug = str(inserted["public_slug"])
                connection.commit()
                await MemoryManager.set(f"user:{self.username}:directories", self)
                MemoryManager.mark_metadata_dirty(self.username)

            except Exception as e:
                connection.rollback()
                write_log("ERROR", Database, "SAVE DIRECTORY", self.username, f"Failed to save directory: {e}")
                raise

    @classmethod
    async def ensure_many(
        cls,
        username: str,
        base_directory: "Directory",
        relative_paths: Sequence[Sequence[str]],
    ) -> dict[str, "Directory"]:
        """Ensure a set of descendant paths using one PostgreSQL statement.

        All missing path prefixes are inserted together, trashed matches are
        restored together, and the resulting rows are added to the process cache.
        """
        if base_directory.id is None or base_directory.username != username:
            raise ValueError("A valid owned base directory is required")

        requested_paths: set[str] = set()
        for relative_parts in relative_paths:
            current = base_directory.path
            for component in relative_parts:
                if component in {"", ".", ".."} or "/" in component or "\\" in component:
                    raise ValueError(f"Invalid directory path component: {component!r}")
                current = current / component
                requested_paths.add(str(current))

        resolved: dict[str, Directory] = {str(base_directory.path): base_directory}
        if not requested_paths:
            return resolved

        ordered_paths = sorted(
            requested_paths,
            key=lambda value: (value.count("/"), value.casefold()),
        )
        now = datetime.now(timezone.utc)

        def ensure_rows() -> list[dict]:
            with POOL.connection() as connection:
                try:
                    rows = connection.execute(
                        """
                        WITH requested(path) AS MATERIALIZED (
                            SELECT DISTINCT unnest(%s::text[])
                        ),
                        restored AS (
                            UPDATE public.directories AS directory
                            SET deleted_at = NULL,
                                modified_at = %s
                            FROM requested
                            WHERE directory.username = %s
                              AND directory.path = requested.path
                              AND directory.deleted_at IS NOT NULL
                            RETURNING directory.id, directory.path, directory.modified_at,
                                      directory.deleted_at, directory.metadata, directory.public_slug,
                                      directory.username, directory.tags
                        ),
                        inserted AS (
                            INSERT INTO public.directories
                                (path, modified_at, deleted_at, username)
                            SELECT requested.path, %s, NULL, %s
                            FROM requested
                            WHERE NOT EXISTS (
                                SELECT 1
                                FROM public.directories AS existing
                                WHERE existing.username = %s
                                  AND existing.path = requested.path
                            )
                            ORDER BY length(requested.path) - length(replace(requested.path, '/', '')),
                                     requested.path
                            ON CONFLICT ON CONSTRAINT unique_directory_path
                            DO UPDATE SET
                                deleted_at = NULL,
                                modified_at = EXCLUDED.modified_at
                            RETURNING id, path, modified_at, deleted_at, metadata, public_slug, username, tags
                        ),
                        existing AS (
                            SELECT directory.id, directory.path, directory.modified_at,
                                   directory.deleted_at, directory.metadata, directory.public_slug,
                                   directory.username, directory.tags
                            FROM public.directories AS directory
                            JOIN requested ON requested.path = directory.path
                            WHERE directory.username = %s
                              AND NOT EXISTS (SELECT 1 FROM restored WHERE restored.id = directory.id)
                              AND NOT EXISTS (SELECT 1 FROM inserted WHERE inserted.id = directory.id)
                        )
                        SELECT * FROM restored
                        UNION ALL
                        SELECT * FROM inserted
                        UNION ALL
                        SELECT * FROM existing;
                        """,
                        (ordered_paths, now, username, now, username, username, username),
                    ).fetchall()
                    connection.commit()
                    return [dict(row) for row in rows]
                except Exception:
                    connection.rollback()
                    raise

        rows = await to_thread(ensure_rows)
        for row in rows:
            tags = list(row.get("tags") or [])
            directory = cls(
                id=int(row["id"]),
                path=Path(str(row["path"])),
                modified_at=row["modified_at"],
                deleted_at=row["deleted_at"],
                metadata=dict(row.get("metadata") or {}),
                public_slug=str(row.get("public_slug") or ""),
                username=str(row["username"]),
                tags=tags,
                favorite="favorite" in tags,
            )
            resolved[str(directory.path)] = directory
            await MemoryManager.set(f"user:{username}:directories", directory)

        missing = requested_paths.difference(resolved)
        if missing:
            raise RuntimeError(
                "PostgreSQL did not resolve all requested directories: "
                + ", ".join(sorted(missing)[:5])
            )
        return resolved

    @classmethod
    async def get(
            cls,
            username: str,
            *,
            did: int | None = None,
            path: Path | None = None,
            trash: bool = False
    ) -> "Directory | None":
        """Retrieve a directory by ID or path and filter by the requested trash state. Return None when no matching directory exists."""

        if did is not None:
            try:
                directory: Directory = cast("Directory", await MemoryManager.get(f"user:{username}:directories {did}", "Directory"))

            except KeyError:
                return None

            if trash != (directory.deleted_at is not None):
                return None

            return directory

        elif path is not None:
            directories: list[Directory] = cast("list[Directory]", await MemoryManager.get(f"user:{username}:directories", "Directory"))

            for directory in directories:
                if directory.path != path or trash != (directory.deleted_at is not None):
                    continue

                return directory

        return None

    @classmethod
    async def get_all(
            cls,
            username: str,
            *,
            directory: Path | None = None,
            directory_name: str | None = None,
            trash: bool = False
    ) -> list["Directory"]:
        """Return a user’s directories, optionally filtered to direct children of a path, by case-insensitive name substring, and by trash state."""

        directories: list[Directory] = cast("list[Directory]", await MemoryManager.get(f"user:{username}:directories", "Directory"))
        query: str | None = directory_name.strip().casefold() if directory_name else None
        result: list[Directory] = []

        for data in directories:
            if trash != (data.deleted_at is not None):
                continue

            if directory is not None and data.path.parent != directory:
                continue

            if query is not None and query not in data.path.name.casefold():
                continue

            result.append(data)

        result.sort(key=lambda item: str(item.path).casefold())
        return result

    async def update(self) -> None:
        """Persist trash/restore state to PostgreSQL and refresh the account's directory metadata cache. Path changes use the atomic tree-move RPC."""

        if self.id is None:
            raise ValueError("Directory has no ID")

        with POOL.connection() as connection:
            try:
                for attempt in range(3):
                    observed = connection.execute(
                        """
                        SELECT path, deleted_at
                        FROM public.directories
                        WHERE id = %s AND username = %s;
                        """,
                        (self.id, self.username),
                    ).fetchone()
                    if observed is None:
                        raise ValueError("Directory no longer exists for this user")

                    observed_path = Path(str(observed["path"]))
                    parent_path = str(observed_path.parent)
                    connection.execute(
                        """
                        SELECT id
                        FROM public.directories
                        WHERE username = %s
                          AND (id = %s OR path = %s)
                        ORDER BY id
                        FOR UPDATE;
                        """,
                        (self.username, self.id, parent_path),
                    ).fetchall()

                    current = connection.execute(
                        """
                        SELECT path, deleted_at
                        FROM public.directories
                        WHERE id = %s AND username = %s
                        FOR UPDATE;
                        """,
                        (self.id, self.username),
                    ).fetchone()
                    if current is None:
                        raise ValueError("Directory no longer exists for this user")
                    if (
                        str(current["path"]) != str(observed["path"])
                        or current["deleted_at"] != observed["deleted_at"]
                    ):
                        connection.rollback()
                        if attempt < 2:
                            continue
                        raise ValueError("Directory moved concurrently; retry the operation")

                    # Directory.update is used for trash/restore state changes;
                    # path changes are handled by the atomic tree-move RPC.
                    connection.execute(
                        """
                        UPDATE public.directories
                        SET modified_at = %s,
                            deleted_at = %s
                        WHERE id = %s AND username = %s;
                        """,
                        (self.modified_at, self.deleted_at, self.id, self.username),
                    )
                    connection.commit()
                    break
                else:
                    raise RuntimeError("Could not acquire a stable directory lock set")

                await MemoryManager.set(f"user:{self.username}:directories", self)
                MemoryManager.mark_metadata_dirty(self.username)

            except Exception as e:
                connection.rollback()
                write_log("ERROR", Database, "UPDATE DIRECTORY", self.username, f"Failed to update directory: {e}")
                raise


    @classmethod
    async def set_metadata_recompute_state(
        cls, username: str, directory_id: int, status: str,
        *, message: str | None = None, progress: dict[str, Any] | None = None,
    ) -> None:
        """Persist the state of an explicit directory metadata rebuild."""
        import json

        allowed = {"processing", "complete", "failed", "cancelled"}
        if status not in allowed:
            raise ValueError(f"Unsupported directory metadata recompute status: {status}")

        now = datetime.now(timezone.utc)

        def persist() -> dict:
            with POOL.connection() as connection:
                try:
                    row = connection.execute(
                        """
                        SELECT metadata FROM public.directories
                        WHERE id = %s AND username = %s AND deleted_at IS NULL
                        FOR UPDATE;
                        """,
                        (directory_id, username),
                    ).fetchone()
                    if row is None:
                        raise ValueError("Directory no longer exists for this user")

                    metadata = dict(row.get("metadata") or {})
                    previous = dict(metadata.get("recompute") or {})
                    recompute = {
                        "status": status,
                        "requested_at": previous.get("requested_at") or now.isoformat(),
                        "updated_at": now.isoformat(),
                    }
                    if status in {"complete", "failed", "cancelled"}:
                        recompute["finished_at"] = now.isoformat()
                    if message:
                        recompute["message"] = str(message)[:500]
                    if progress is not None:
                        safe_progress = {
                            "total": max(0, int(progress.get("total") or 0)),
                            "processed": max(0, int(progress.get("processed") or 0)),
                            "skipped": max(0, int(progress.get("skipped") or 0)),
                            "stage": str(progress.get("stage") or "")[:80],
                        }
                        if safe_progress["total"]:
                            safe_progress["processed"] = min(safe_progress["processed"], safe_progress["total"])
                            safe_progress["skipped"] = min(safe_progress["skipped"], safe_progress["processed"])
                        if progress.get("current_file"):
                            safe_progress["current_file"] = str(progress["current_file"])[:200]
                        recompute["progress"] = safe_progress
                    metadata["recompute"] = recompute
                    if status == "processing":
                        metadata["status"] = "processing"
                    elif status == "failed":
                        metadata["status"] = "failed"
                    elif status == "complete":
                        metadata["status"] = "ready" if metadata.get("archives") else "empty"
                    elif status == "cancelled":
                        metadata["status"] = "stale" if metadata.get("archives") else "empty"

                    connection.execute(
                        "UPDATE public.directories SET metadata = %s::jsonb WHERE id = %s AND username = %s",
                        (json.dumps(metadata), directory_id, username),
                    )
                    connection.commit()
                    return metadata
                except Exception:
                    connection.rollback()
                    raise

        metadata = await to_thread(persist)
        directory = await cls.get(username, did=directory_id)
        if directory is not None:
            directory.metadata = metadata
            await MemoryManager.set(f"user:{username}:directories", directory)

    @classmethod
    async def set_metadata_preview_job(
        cls, username: str, directory_id: int, file_id: int,
        *, status: str = "processing", message: str = "Preview generation queued.",
    ) -> None:
        """Publish one file's background preview state for the dashboard polling loop."""
        import json

        allowed = {"processing", "failed"}
        if status not in allowed:
            raise ValueError(f"Unsupported directory preview job status: {status}")

        now = datetime.now(timezone.utc)

        def persist() -> dict:
            with POOL.connection() as connection:
                try:
                    row = connection.execute(
                        """
                        SELECT metadata FROM public.directories
                        WHERE id = %s AND username = %s AND deleted_at IS NULL
                        FOR UPDATE;
                        """,
                        (directory_id, username),
                    ).fetchone()
                    if row is None:
                        raise ValueError("Directory no longer exists for this user")

                    metadata = dict(row.get("metadata") or {})
                    jobs = dict(metadata.get("preview_jobs") or {})
                    jobs[str(int(file_id))] = {
                        "status": status,
                        "message": str(message or "")[:240],
                        "updated_at": now.isoformat(),
                    }
                    metadata["preview_jobs"] = jobs
                    if status == "processing":
                        # Keep the active directory on the frontend's preview
                        # stream path, including first-generation empty folders.
                        metadata["status"] = "processing"
                    elif status == "failed":
                        metadata["status"] = "failed"
                    connection.execute(
                        "UPDATE public.directories SET metadata = %s::jsonb WHERE id = %s AND username = %s",
                        (json.dumps(metadata), directory_id, username),
                    )
                    connection.commit()
                    return metadata
                except Exception:
                    connection.rollback()
                    raise

        metadata = await to_thread(persist)
        directory = await cls.get(username, did=directory_id)
        if directory is not None:
            directory.metadata = metadata
            await MemoryManager.set(f"user:{username}:directories", directory)

    @classmethod
    async def set_metadata_archives(
        cls, username: str, directory_id: int, archives: list[dict], manifest: dict,
    ) -> None:
        """Atomically publish uploaded archive references for an owned directory."""
        now = datetime.now(timezone.utc)
        import json
        with POOL.connection() as connection:
            try:
                row = connection.execute(
                    """
                    SELECT metadata FROM public.directories
                    WHERE id = %s AND username = %s AND deleted_at IS NULL
                    FOR UPDATE;
                    """,
                    (directory_id, username),
                ).fetchone()
                if row is None:
                    raise ValueError("Directory no longer exists for this user")
                previous = dict(row.get("metadata") or {})
                manifest_statistics = manifest.get("statistics") if isinstance(manifest, dict) else {}
                metadata = {
                    "schema_version": 2,
                    "status": "ready",
                    "generation": int(previous.get("generation") or 0) + 1,
                    "generated_at": now.isoformat(),
                    "statistics": {
                        "total_files": max(0, int((manifest_statistics or {}).get("total_files") or 0)),
                        "total_directories": max(0, int((manifest_statistics or {}).get("total_directories") or 0)),
                    },
                    "archives": archives,
                }
                previous_recompute = previous.get("recompute")
                if isinstance(previous_recompute, dict):
                    # Keep the explicit request visible until its worker marks
                    # the durable job complete or failed.
                    metadata["recompute"] = previous_recompute
                published_file_ids = {
                    str(int(item.get("file_id") or 0))
                    for item in (manifest.get("files") or [])
                    if isinstance(item, dict) and int(item.get("file_id") or 0) > 0
                }
                pending_preview_jobs = {
                    str(file_id): job
                    for file_id, job in (previous.get("preview_jobs") or {}).items()
                    if str(file_id) not in published_file_ids
                    and isinstance(job, dict)
                    and str(job.get("status") or "") == "processing"
                }
                if pending_preview_jobs:
                    # A file may finish uploading while this generation is
                    # being assembled. Keep its job visible so the next queued
                    # pass can publish it instead of stranding the dashboard.
                    metadata["preview_jobs"] = pending_preview_jobs
                connection.execute(
                    "UPDATE public.directories SET metadata = %s::jsonb "
                    "WHERE id = %s AND username = %s",
                    (json.dumps(metadata), directory_id, username),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        directory = await cls.get(username, did=directory_id)
        if directory is not None:
            directory.metadata = metadata
            await MemoryManager.set(f"user:{username}:directories", directory)

    async def move_to_trash(self) -> None:
        """Mark the directory as deleted by setting deleted_at and modified_at to the current UTC time, then persist the change."""

        if self.id is None:
            raise ValueError("Directory has no ID")

        self.modified_at = datetime.now(timezone.utc)
        self.deleted_at = self.modified_at
        await self.update()

    async def delete(self) -> None:
        """Delete the directory and any remaining file rows that reference it, then clear associated MemoryManager entries."""

        if self.id is None:
            raise ValueError("Directory has no ID")

        with POOL.connection() as connection:
            try:
                connection.execute(
                    "SELECT public.storelimitless_delete_directory_tree(%s, %s);",
                    (self.username, self.id),
                )
                connection.commit()
                # The SQL function removes the complete subtree and all files in
                # one transaction. Rebuild the account snapshot lazily afterward.
                MemoryManager.mark_metadata_dirty(self.username)

            except Exception as e:
                connection.rollback()
                write_log("ERROR", Database, "DELETE DIRECTORY", str(self.id), f"Failed to delete directory tree: {e}")
                raise

    async def restore(self) -> None:
        """Restore a trashed directory by clearing deleted_at, updating modified_at, and persisting the change."""

        if self.id is None:
            raise ValueError("Directory has no ID")

        self.deleted_at = None
        self.modified_at = datetime.now(timezone.utc)
        await self.update()
