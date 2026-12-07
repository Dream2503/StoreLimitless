"""
Directory model and persistence operations. A directory is represented by a path owned by a user; directory metadata is stored in PostgreSQL and
cached in MemoryManager.
"""

from datetime import datetime, timezone
from pathlib import Path
from typing import cast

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
    directory_count: int = 0
    file_count: int = 0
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

    async def save(self, *, idempotency_key: str | None = None) -> None:
        """Create a directory once per optional request key and update its cache entry."""

        if self.id is not None:
            return

        requested_path = self.path
        with POOL.connection() as connection:
            try:
                if idempotency_key:
                    existing_request = connection.execute(
                        """
                        SELECT id, path, public_slug, create_request_path, modified_at, deleted_at
                        FROM public.directories
                        WHERE username = %s AND create_request_id = %s;
                        """,
                        (self.username, idempotency_key),
                    ).fetchone()
                    if existing_request is not None:
                        if str(existing_request["create_request_path"]) != str(requested_path):
                            raise ValueError("Folder-create idempotency key was reused for a different path")
                        self.id = int(existing_request["id"])
                        self.path = Path(str(existing_request["path"]))
                        self.public_slug = str(existing_request["public_slug"])
                        self.modified_at = existing_request["modified_at"]
                        self.deleted_at = existing_request["deleted_at"]
                        connection.commit()
                        await MemoryManager.set(f"user:{self.username}:directories", self)
                        MemoryManager.mark_metadata_dirty(self.username)
                        return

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

                if idempotency_key:
                    existing_request = connection.execute(
                        """
                        SELECT id, path, public_slug, create_request_path, modified_at, deleted_at
                        FROM public.directories
                        WHERE username = %s AND create_request_id = %s
                        FOR UPDATE;
                        """,
                        (self.username, idempotency_key),
                    ).fetchone()
                    if existing_request is not None:
                        if str(existing_request["create_request_path"]) != str(requested_path):
                            raise ValueError("Folder-create idempotency key was reused for a different path")
                        self.id = int(existing_request["id"])
                        self.path = Path(str(existing_request["path"]))
                        self.public_slug = str(existing_request["public_slug"])
                        self.modified_at = existing_request["modified_at"]
                        self.deleted_at = existing_request["deleted_at"]
                        connection.commit()
                        await MemoryManager.set(f"user:{self.username}:directories", self)
                        MemoryManager.mark_metadata_dirty(self.username)
                        return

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
                    INSERT INTO public.directories (
                        path, modified_at, deleted_at, username,
                        create_request_id, create_request_path
                    )
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (username, create_request_id)
                    WHERE create_request_id IS NOT NULL
                    DO NOTHING
                    RETURNING id, public_slug;
                    """,
                    (
                        str(self.path), self.modified_at, self.deleted_at, self.username,
                        idempotency_key, str(requested_path) if idempotency_key else None,
                    ),
                ).fetchone()

                if inserted is None and idempotency_key:
                    existing_request = connection.execute(
                        """
                        SELECT id, path, public_slug, create_request_path, modified_at, deleted_at
                        FROM public.directories
                        WHERE username = %s AND create_request_id = %s
                        FOR UPDATE;
                        """,
                        (self.username, idempotency_key),
                    ).fetchone()
                    if existing_request is None:
                        raise RuntimeError("Folder-create idempotency conflict could not be resolved")
                    if str(existing_request["create_request_path"]) != str(requested_path):
                        raise ValueError("Folder-create idempotency key was reused for a different path")
                    self.id = int(existing_request["id"])
                    self.path = Path(str(existing_request["path"]))
                    self.public_slug = str(existing_request["public_slug"])
                    connection.commit()
                    await MemoryManager.set(f"user:{self.username}:directories", self)
                    MemoryManager.mark_metadata_dirty(self.username)
                    return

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
