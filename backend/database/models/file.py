"""
File model and persistence operations. File metadata is stored in PostgreSQL and mirrored in MemoryManager for lookup, listing, trash, and restore operations.
"""

from asyncio import to_thread
from collections.abc import AsyncGenerator, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

from pydantic import Field, validator
from .base import StoreLimitlessModel

from backend.database.connection import POOL
from backend.database.postgres_types import Jsonb
from backend.database.state_store import MemoryManager
from core.storage import Database
from core.utils import write_log


SYSTEM_CLIPBOARD_FILE_NAME = ".clipboard.json"


class File(StoreLimitlessModel):
    """Represent a stored file, including its parent directory, content metadata, storage links, owner, and trash state."""

    id: int | None = None
    directory_id: int
    name: str
    type: str
    size: int
    favorite: bool = False
    tags: list[str] = Field(default_factory=list)
    description: dict[str, Any] | None = None
    resume_state: dict[str, Any] = Field(default_factory=dict)
    modified_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    deleted_at: datetime | None = None
    links: list[str]
    links_loaded: bool = Field(default=True, exclude=True)
    cached_part_count: int = Field(default=0, exclude=True)
    username: str
    public_slug: str = ""

    def __repr__(self) -> str:
        """Return a readable representation of the file metadata."""

        return (
            f"File(id={self.id}, "
            f"directory_id={self.directory_id}, "
            f"name={self.name!r}, "
            f"type={self.type}, "
            f"size={self.size}, "
            f"modified_at={self.modified_at}, "
            f"deleted_at={self.deleted_at}, "
            f"link_parts={self.part_count}, "
            f"username={self.username!r}, "
            f"public_slug={self.public_slug!r})"
        )

    @property
    def part_count(self) -> int:
        return len(self.links) if self.links_loaded else self.cached_part_count

    async def ensure_links(self) -> None:
        """Hydrate a lightweight cached file before reading its content."""
        if not self.links_loaded:
            self.links = await MemoryManager.load_file_links(self)
            self.links_loaded = True

    def _save_to_database(self) -> None:
        """Choose an available active filename and insert its metadata in one synchronous PostgreSQL transaction."""

        if not self.links_loaded:
            raise ValueError("Cannot save a file without its complete chunk references")
        with POOL.connection() as connection:
            try:
                # Serialize allocation within the destination directory across
                # concurrent uploads (including separate PostgreSQL clients).
                owner = connection.execute(
                    "SELECT id FROM directories WHERE id = %s AND username = %s AND deleted_at IS NULL FOR UPDATE",
                    (self.directory_id, self.username),
                ).fetchone()
                if owner is None:
                    raise ValueError("Upload destination no longer exists")

                existing = connection.execute(
                    """
                    SELECT 1
                    FROM files
                    WHERE username = %s
                      AND directory_id = %s
                      AND name = %s
                      AND deleted_at IS NULL
                    LIMIT 1;
                    """,
                    (self.username, self.directory_id, self.name),
                ).fetchone()

                if existing is not None:
                    path: Path = Path(self.name)
                    stem, extension = path.stem, path.suffix
                    suffix = 1
                    candidate = f"{stem}({suffix}){extension}"

                    while connection.execute(
                        """
                        SELECT 1
                        FROM files
                        WHERE username = %s
                          AND directory_id = %s
                          AND name = %s
                          AND deleted_at IS NULL
                        LIMIT 1;
                        """,
                        (self.username, self.directory_id, candidate),
                    ).fetchone() is not None:
                        suffix += 1
                        candidate = f"{stem}({suffix}){extension}"

                    self.name = candidate

                inserted = connection.execute(
                    """
                    INSERT INTO public.files (
                        directory_id, username, name, type, size, modified_at, deleted_at, description
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id, public_slug;
                    """,
                    (
                        self.directory_id,
                        self.username,
                        self.name,
                        self.type,
                        self.size,
                        self.modified_at,
                        self.deleted_at,
                        Jsonb(self.description) if self.description is not None else None,
                    ),
                ).fetchone()

                if inserted is None:
                    raise RuntimeError("PostgreSQL did not return the inserted file ID and public slug")

                self.id = int(inserted["id"])
                self.public_slug = str(inserted["public_slug"])
                connection.execute(
                    """
                    INSERT INTO public.file_links (file_id, links, metadata)
                    VALUES (%s, %s, ARRAY[]::text[])
                    ON CONFLICT (file_id) DO UPDATE SET links = EXCLUDED.links;
                    """,
                    (self.id, self.links),
                )
                connection.commit()

            except Exception as error:
                connection.rollback()
                write_log("ERROR", Database, "INSERT FILE", self.username, f"Failed to insert file: {error}")
                raise

    async def save(
        self,
        *,
        source_path: Path | None = None,
        mark_metadata_dirty: bool = True,
    ) -> None:
        """Extract description from the staged source before inserting the file row."""
        if self.id is not None:
            return
        if source_path is not None:
            try:
                from core.file_description import populate_file_description
                await populate_file_description(self, source_path)
            except Exception as error:
                write_log(
                    "WARNING", Database, "FILE DESCRIPTION", self.username,
                    f"Description extraction deferred for {self.name!r}: {type(error).__name__}",
                )
        await to_thread(self._save_to_database)

        try:
            await MemoryManager.set(f"user:{self.username}:files", self)
            if mark_metadata_dirty:
                MemoryManager.mark_metadata_dirty(self.username)
        except Exception as error:
            write_log(
                "ERROR",
                Database,
                "INSERT FILE CACHE",
                self.username,
                f"File metadata committed but MemoryManager cache update failed: {error}",
            )
            # PostgreSQL already committed. Retry cache hydration on the next
            # metadata read instead of telling the caller to upload twice.
            MemoryManager.mark_metadata_dirty(self.username)

        # File.save() is the shared durable insert path for browser uploads,
        # links, folders, playlists, torrents, and StoreLimitless copies. Queue
        # previews only after the original row and ordered chunk references exist.
        if (
            self.id is not None
            and self.deleted_at is None
            and self.name not in {SYSTEM_CLIPBOARD_FILE_NAME, ".__folder__"}
        ):
            try:
                from core.directory_metadata import schedule_directory_archive_refresh
                await schedule_directory_archive_refresh(
                    self.username, self.directory_id, int(self.id)
                )
            except Exception as error:
                write_log(
                    "WARNING", Database, "DIRECTORY PREVIEW", self.username,
                    f"Could not queue preview generation for file_id={self.id}: {type(error).__name__}",
                )

    @classmethod
    async def get(
            cls,
            username: str,
            *,
            fid: int | None = None,
            did: int | None = None,
            name: str | None = None,
            trash: bool = False,
            load_links: bool = True,
    ) -> "File | None":
        """Retrieve one file by ID or by directory ID and name, respecting the requested trash state. Return None when no matching file exists."""

        if fid is not None:
            try:
                file: File = cast("File", await MemoryManager.get(f"user:{username}:files {fid}", "File"))

            except KeyError:
                return None

            if trash != (file.deleted_at is not None):
                return None

            if load_links:
                await file.ensure_links()
            return file

        elif did is not None and name is not None:
            files: list[File] = cast("list[File]", await MemoryManager.get(f"user:{username}:files", "File"))

            for file in files:
                if file.directory_id != did or file.name != name or trash != (file.deleted_at is not None):
                    continue

                if load_links:
                    await file.ensure_links()
                return file

        return None

    @classmethod
    async def get_public_by_slug(cls, public_slug: str) -> "File | None":
        """Load an active public file and its chunk references directly from PostgreSQL.

        Public links must not depend on the API worker's process-local account cache:
        anonymous requests can land on any worker, including one that has never loaded
        the owner's account. Resolve the slug and the file's ordered chunk references
        in one database snapshot.
        """
        import re

        if re.fullmatch(r"[0-9a-f]{32}", str(public_slug or "")) is None:
            return None

        def query() -> dict[str, Any] | None:
            with POOL.connection() as connection:
                row = connection.execute(
                    """
                    SELECT files.*, file_links.links AS stored_links
                    FROM public.files AS files
                    INNER JOIN public.file_links AS file_links
                        ON file_links.file_id = files.id
                    WHERE files.public_slug = %s
                      AND files.deleted_at IS NULL
                    LIMIT 1;
                    """,
                    (public_slug,),
                ).fetchone()
                if row is None:
                    return None
                connection.commit()
                return dict(row)

        row = await to_thread(query)
        if row is None:
            return None
        row["tags"] = list(row.get("tags") or [])
        row["links"] = list(row.pop("stored_links") or [])
        row["links_loaded"] = True
        row["cached_part_count"] = len(row["links"])
        return cls.model_validate(row)

    @classmethod
    async def get_all(cls, username: str, *, directory_id: int | None = None, file_name: str | None = None, trash: bool = False) -> list["File"]:
        """Return the user’s files, optionally filtered by directory, case-insensitive name substring, and trash state."""

        files: list[File] = cast("list[File]", await MemoryManager.get(f"user:{username}:files", "File"))
        query: str | None = file_name.strip().casefold() if file_name else None
        result: list[File] = []

        for file in files:
            # The account clipboard is an internal file-backed system record, not a
            # user-visible file and should not inflate normal storage summaries.
            if file.name == SYSTEM_CLIPBOARD_FILE_NAME:
                continue

            if trash != (file.deleted_at is not None):
                continue

            if directory_id is not None and file.directory_id != directory_id:
                continue

            if query is not None and query not in file.name.casefold():
                continue

            result.append(file)

        result.sort(key=lambda file: file.name.casefold())
        return result

    @classmethod
    async def get_many_by_directory_names(
            cls, username: str, names_by_directory: dict[int, set[str] | list[str] | tuple[str, ...]],
    ) -> dict[tuple[int, str], "File"]:
        """Fetch matching active files and their chunk references with one indexed query.

        Folder imports can contain thousands of files. Calling File.get for each
        name repeatedly scans the process cache and hydrates links one file at a time.
        This method sends every destination/name pair to PostgreSQL together and
        returns only exact matches, with links already loaded for completion checks.
        """
        pairs = sorted({
            (int(directory_id), str(name))
            for directory_id, names in names_by_directory.items()
            for name in names
            if int(directory_id) > 0 and str(name)
        })
        if not pairs:
            return {}

        directory_ids = [directory_id for directory_id, _ in pairs]
        file_names = [name for _, name in pairs]

        def query() -> list[dict[str, Any]]:
            with POOL.connection() as connection:
                connection.execute("SET LOCAL statement_timeout = '30s';")
                connection.execute("SET LOCAL idle_in_transaction_session_timeout = '60s';")
                rows = connection.execute(
                    """
                    WITH requested AS (
                        SELECT *
                        FROM unnest(%s::bigint[], %s::text[]) AS pair(directory_id, name)
                    )
                    SELECT files.*, file_links.links AS stored_links
                    FROM requested
                    INNER JOIN public.files AS files
                        ON files.directory_id = requested.directory_id
                       AND files.name = requested.name
                       AND files.username = %s
                       AND files.deleted_at IS NULL
                    LEFT JOIN public.file_links AS file_links
                        ON file_links.file_id = files.id;
                    """,
                    (directory_ids, file_names, username),
                ).fetchall()
                connection.commit()
            return [dict(row) for row in rows]

        rows = await to_thread(query)
        matches: dict[tuple[int, str], File] = {}
        for row in rows:
            # PostgreSQL may contain NULL for legacy/nullable tags columns.
            # Pydantic's default_factory only handles a missing field, not None.
            row["tags"] = list(row.get("tags") or [])
            links = list(row.pop("stored_links") or [])
            row["links"] = links
            row["links_loaded"] = True
            row["cached_part_count"] = len(links)
            existing = cls.model_validate(row)
            matches[(int(existing.directory_id), existing.name)] = existing
        return matches

    async def update(
        self,
        *,
        include_links: bool = True,
        refresh_metadata: bool = True,
        allow_deleted_transition: bool = False,
        source_path: Path | None = None,
    ) -> None:
        """Persist file metadata and, when loaded, chunk references in their separate table."""
        if self.id is None:
            raise ValueError("File has no ID")
        if include_links and not self.links_loaded:
            raise ValueError("Cannot update content without loading chunk references")
        if source_path is not None:
            try:
                from core.file_description import populate_file_description
                await populate_file_description(self, source_path, overwrite=True)
            except Exception as error:
                write_log(
                    "WARNING", Database, "FILE DESCRIPTION", self.username,
                    f"Description refresh deferred for {self.name!r}: {type(error).__name__}",
                )

        params = (
            self.directory_id, self.name, self.type, self.size,
            self.modified_at, self.deleted_at,
            Jsonb(self.description) if self.description is not None else None,
            self.id, self.username,
        )

        with POOL.connection() as connection:
            try:
                for attempt in range(3):
                    # Acquire directory locks before the file-row lock. Tree
                    # deletion uses the same directory -> file lock order.
                    observed = connection.execute(
                        """
                        SELECT directory_id, deleted_at
                        FROM public.files
                        WHERE id = %s AND username = %s;
                        """,
                        (self.id, self.username),
                    ).fetchone()
                    if observed is None:
                        raise ValueError("File no longer exists for this user")

                    observed_directory_id = int(observed["directory_id"])
                    if not allow_deleted_transition and observed["deleted_at"] != self.deleted_at:
                        raise ValueError("File trash state changed; refresh the file before updating it")
                    directory_ids = sorted({observed_directory_id, int(self.directory_id)})
                    locked_directories = connection.execute(
                        """
                        SELECT id, deleted_at
                        FROM public.directories
                        WHERE username = %s AND id = ANY(%s)
                        ORDER BY id
                        FOR UPDATE;
                        """,
                        (self.username, directory_ids),
                    ).fetchall()
                    if len(locked_directories) != len(directory_ids):
                        raise ValueError("Source or destination directory no longer exists")

                    current = connection.execute(
                        """
                        SELECT directory_id, deleted_at
                        FROM public.files
                        WHERE id = %s AND username = %s
                        FOR UPDATE;
                        """,
                        (self.id, self.username),
                    ).fetchone()
                    if current is None:
                        raise ValueError("File no longer exists for this user")
                    if (
                        int(current["directory_id"]) != observed_directory_id
                        or current["deleted_at"] != observed["deleted_at"]
                    ):
                        connection.rollback()
                        if attempt < 2:
                            continue
                        raise ValueError("File moved concurrently; retry the operation")

                    destination_row = next(
                        (row for row in locked_directories if int(row["id"]) == self.directory_id),
                        None,
                    )
                    if destination_row is None or destination_row["deleted_at"] is not None:
                        raise ValueError("Destination directory is no longer active")

                    # PostgreSQL triggers update the old/new directory counters
                    # atomically with this file-row update.
                    if self.deleted_at is None:
                        conflict = connection.execute(
                            "SELECT 1 FROM files WHERE username = %s AND directory_id = %s AND name = %s AND deleted_at IS NULL AND id <> %s LIMIT 1",
                            (self.username, self.directory_id, self.name, self.id),
                        ).fetchone()
                        if conflict is not None:
                            original = Path(self.name)
                            suffix = 1
                            while True:
                                candidate = f"{original.stem}({suffix}){original.suffix}"
                                if connection.execute(
                                    "SELECT 1 FROM files WHERE username = %s AND directory_id = %s AND name = %s AND deleted_at IS NULL AND id <> %s LIMIT 1",
                                    (self.username, self.directory_id, candidate, self.id),
                                ).fetchone() is None:
                                    self.name = candidate
                                    break
                                suffix += 1
                            params = (
                                self.directory_id, self.name, self.type, self.size,
                                self.modified_at, self.deleted_at,
                                Jsonb(self.description) if self.description is not None else None,
                            )
                            params += (self.id, self.username)

                    updated = connection.execute(
                        f"""
                        UPDATE public.files
                        SET directory_id = %s,
                            name = %s,
                            type = %s,
                            size = %s,
                            modified_at = %s,
                            deleted_at = %s,
                            description = %s
                        WHERE id = %s AND username = %s
                        RETURNING public_slug;
                        """,
                        params,
                    ).fetchone()
                    if updated is None:
                        raise ValueError("File no longer exists for this user")

                    if include_links:
                        connection.execute(
                            """
                            INSERT INTO public.file_links (file_id, links, metadata)
                            VALUES (%s, %s, ARRAY[]::text[])
                            ON CONFLICT (file_id) DO UPDATE SET links = EXCLUDED.links;
                            """,
                            (self.id, self.links),
                        )
                        total_parts = len(self.links)
                    else:
                        part_row = connection.execute(
                            """
                            SELECT cardinality(links) AS total_parts
                            FROM public.file_links
                            WHERE file_id = %s;
                            """,
                            (self.id,),
                        ).fetchone()
                        if part_row is None:
                            raise RuntimeError("File chunk-reference record is missing")
                        total_parts = int(part_row["total_parts"])

                    self.public_slug = str(updated["public_slug"])
                    connection.commit()
                    break
                else:
                    raise RuntimeError("Could not acquire a stable file/directory lock set")
            except Exception as e:
                connection.rollback()
                write_log("ERROR", Database, "UPDATE FILE", self.username, f"Failed to update file: {e}")
                raise

        if not include_links:
            self.cached_part_count = total_parts
            self.links_loaded = False
            self.links = []
        try:
            await MemoryManager.set(f"user:{self.username}:files", self)
            if refresh_metadata:
                MemoryManager.mark_metadata_dirty(self.username)
        except Exception as error:
            MemoryManager.mark_metadata_dirty(self.username)
            write_log("WARNING", Database, "UPDATE FILE CACHE", self.username,
                      f"Metadata committed; cache repair deferred ({type(error).__name__})")

    async def replace_uploaded_content(self, staged: "File") -> None:
        """Atomically publish acknowledged replacement bytes, preserving file identity."""
        if self.id is None or not staged.links_loaded:
            raise ValueError("Replacement content is not ready")
        if (self.username, self.directory_id, self.name) != (
            staged.username, staged.directory_id, staged.name
        ):
            raise ValueError("Replacement destination mismatch")
        from core.discord_storage import Discord
        expected_parts = (staged.size + Discord.MAX_SIZE - 1) // Discord.MAX_SIZE
        if staged.size < 0 or len(staged.links) != expected_parts:
            raise OSError("Replacement upload has incomplete storage parts")
        previous_modified = self.modified_at
        modified = datetime.now(timezone.utc)

        def commit():
            with POOL.connection() as connection:
                try:
                    row = connection.execute(
                        """
                        UPDATE public.files
                        SET size = %s, type = %s, modified_at = %s
                        WHERE id = %s AND username = %s AND directory_id = %s
                          AND name = %s AND modified_at = %s AND deleted_at IS NULL
                        RETURNING public_slug;
                        """,
                        (staged.size, staged.type, modified,
                         self.id, self.username, self.directory_id, self.name, previous_modified),
                    ).fetchone()
                    if row is None:
                        raise OSError("File changed before save; reopen and retry")
                    connection.execute(
                        """
                        INSERT INTO public.file_links (file_id, links, metadata)
                        VALUES (%s, %s, ARRAY[]::text[])
                        ON CONFLICT (file_id) DO UPDATE SET links = EXCLUDED.links;
                        """,
                        (self.id, staged.links),
                    )
                    connection.commit()
                    return str(row["public_slug"])
                except Exception:
                    connection.rollback()
                    raise

        self.public_slug = await to_thread(commit)
        self.size = staged.size
        self.type = staged.type
        self.links = list(staged.links)
        self.links_loaded = True
        self.modified_at = modified
        await MemoryManager.set(f"user:{self.username}:files", self)

    async def download_part(
            self,
            part_index: int,
            expected_size: int | None = None,
            *,
            on_request_started: Callable[[], None] | None = None,
            on_bytes_received: Callable[[int, int], None] | None = None,
    ) -> bytes:
        """Download and validate one Discord-backed chunk using its durable message reference."""

        await self.ensure_links()
        if part_index < 0 or part_index >= len(self.links):
            raise IndexError(f"Chunk index {part_index} is outside file {self.id}'s link list")

        from core.discord_storage import Discord

        return await Discord.download(
            self.links[part_index],
            expected_size,
            on_request_started=on_request_started,
            on_bytes_received=on_bytes_received,
        )

    async def stream_part(
            self,
            part_index: int,
            expected_size: int,
            range_start: int = 0,
            range_end: int | None = None,
            *,
            on_request_started: Callable[[], None] | None = None,
            on_bytes_received: Callable[[int, int], None] | None = None,
            require_partial: bool = False,
    ) -> AsyncGenerator[bytes]:
        """Yield a selected storage-part byte range using its durable message reference."""

        await self.ensure_links()
        if part_index < 0 or part_index >= len(self.links):
            raise IndexError(f"Chunk index {part_index} is outside file {self.id}'s link list")
        if expected_size <= 0:
            raise ValueError("Expected storage-part size must be positive")

        from core.discord_storage import Discord

        iterator = Discord.stream_download(
            self.links[part_index],
            expected_size,
            range_start,
            range_end,
            on_request_started=on_request_started,
            on_bytes_received=on_bytes_received,
            require_partial=require_partial,
        )
        try:
            async for data in iterator:
                yield data
        finally:
            await iterator.aclose()

    async def stream_range(
            self,
            range_start: int,
            range_end: int,
            *,
            on_bytes_received: Callable[[int, int], None] | None = None,
    ) -> AsyncGenerator[bytes]:
        """Yield an inclusive file-level range across one or more Discord chunks."""
        from core.discord_storage import Discord

        size = max(0, int(self.size or 0))
        start = int(range_start)
        end = int(range_end)
        chunk_size = int(Discord.MAX_SIZE)
        if start < 0 or end < start or end >= size:
            raise ValueError("Requested file byte range is invalid")
        await self.ensure_links()
        expected_parts = (size + chunk_size - 1) // chunk_size
        if len(self.links) != expected_parts:
            raise OSError(f"File {self.id} has {len(self.links)} chunks; expected {expected_parts}")

        first_part = start // chunk_size
        last_part = end // chunk_size
        sent = 0
        for part_index in range(first_part, last_part + 1):
            part_file_start = part_index * chunk_size
            part_size = min(chunk_size, size - part_file_start)
            local_start = max(start, part_file_start) - part_file_start
            local_end = min(end, part_file_start + part_size - 1) - part_file_start
            iterator = self.stream_part(
                part_index,
                part_size,
                local_start,
                local_end,
                on_bytes_received=on_bytes_received,
                require_partial=True,
            )
            received = 0
            try:
                async for payload in iterator:
                    received += len(payload)
                    sent += len(payload)
                    yield payload
            finally:
                await iterator.aclose()
            expected = local_end - local_start + 1
            if received != expected:
                raise OSError(f"File {self.id} range chunk {part_index} returned {received} bytes; expected {expected}")
        if sent != end - start + 1:
            raise OSError(f"File {self.id} range returned {sent} bytes; expected {end - start + 1}")


    async def move_to_trash(self) -> None:
        """Mark the file as deleted by setting deleted_at and modified_at to the current UTC time, then persist the change."""

        if self.id is None:
            raise ValueError("File has no ID")

        self.modified_at = datetime.now(timezone.utc)
        self.deleted_at = self.modified_at
        await self.update(include_links=False, allow_deleted_transition=True)

    async def delete(self) -> None:
        """Permanently delete the file record from PostgreSQL and remove its individual MemoryManager cache entry."""

        if self.id is None:
            raise ValueError("File has no ID")

        with POOL.connection() as connection:
            try:
                for attempt in range(3):
                    observed = connection.execute(
                        "SELECT directory_id, deleted_at FROM public.files WHERE id = %s AND username = %s;",
                        (self.id, self.username),
                    ).fetchone()
                    if observed is None:
                        connection.commit()
                        break

                    directory_id = int(observed["directory_id"])
                    directory = connection.execute(
                        """
                        SELECT id FROM public.directories
                        WHERE id = %s AND username = %s
                        FOR UPDATE;
                        """,
                        (directory_id, self.username),
                    ).fetchone()
                    if directory is None:
                        raise ValueError("File parent directory no longer exists")

                    current = connection.execute(
                        """
                        SELECT directory_id, deleted_at FROM public.files
                        WHERE id = %s AND username = %s
                        FOR UPDATE;
                        """,
                        (self.id, self.username),
                    ).fetchone()
                    if current is None:
                        connection.commit()
                        break
                    if int(current["directory_id"]) != directory_id:
                        connection.rollback()
                        if attempt < 2:
                            continue
                        raise ValueError("File moved concurrently; retry deletion")

                    if current["deleted_at"] is None:
                        raise ValueError("File is no longer in trash")

                    connection.execute(
                        "DELETE FROM public.files WHERE id = %s AND username = %s AND deleted_at IS NOT NULL;",
                        (self.id, self.username),
                    )
                    connection.commit()
                    break
                else:
                    raise RuntimeError("Could not acquire a stable file/directory lock set")

                await MemoryManager.delete(f"user:{self.username}:files {self.id}", "File")
                MemoryManager.mark_metadata_dirty(self.username)

            except Exception as e:
                connection.rollback()
                write_log("ERROR", Database, "DELETE FILE", str(self.id), f"Failed to delete file: {e}")
                raise

    async def restore(self) -> None:
        """Restore a trashed file by clearing deleted_at, updating modified_at, and persisting the change."""

        if self.id is None:
            raise ValueError("File has no ID")

        self.deleted_at = None
        self.modified_at = datetime.now(timezone.utc)
        await self.update(include_links=False, allow_deleted_transition=True)

    @classmethod
    async def purge_expired(cls, username: str, older_than_days: int = 30) -> None:
        """Permanently delete files that have remained in the user’s trash longer than older_than_days, removing their MemoryManager entries too."""

        files: list[File] = cast("list[File]", await MemoryManager.get(f"user:{username}:files", "File"))
        cutoff: datetime = datetime.now(timezone.utc) - timedelta(days=older_than_days)
        expired: list[File] = [file for file in files if file.deleted_at is not None and file.deleted_at < cutoff]

        if not expired:
            return

        expired_ids = [int(file.id) for file in expired if file.id is not None]
        deleted_ids: list[int] = []

        with POOL.connection() as connection:
            try:
                for attempt in range(3):
                    observed = connection.execute(
                        """
                        SELECT id, directory_id
                        FROM public.files
                        WHERE username = %s
                          AND id = ANY(%s)
                          AND deleted_at IS NOT NULL
                          AND deleted_at < %s
                        ORDER BY id;
                        """,
                        (username, expired_ids, cutoff),
                    ).fetchall()
                    if not observed:
                        connection.commit()
                        break

                    directory_ids = sorted({int(row["directory_id"]) for row in observed})
                    locked = connection.execute(
                        """
                        SELECT id
                        FROM public.directories
                        WHERE username = %s AND id = ANY(%s)
                        ORDER BY id
                        FOR UPDATE;
                        """,
                        (username, directory_ids),
                    ).fetchall()
                    if len(locked) != len(directory_ids):
                        raise ValueError("A file parent directory no longer exists")

                    current = connection.execute(
                        """
                        SELECT id, directory_id
                        FROM public.files
                        WHERE username = %s
                          AND id = ANY(%s)
                          AND deleted_at IS NOT NULL
                          AND deleted_at < %s
                        ORDER BY id
                        FOR UPDATE;
                        """,
                        (username, expired_ids, cutoff),
                    ).fetchall()
                    current_directory_ids = {int(row["directory_id"]) for row in current}
                    if not current_directory_ids.issubset(set(directory_ids)):
                        connection.rollback()
                        if attempt < 2:
                            continue
                        raise ValueError("A file moved concurrently; retry trash cleanup")

                    deleted = connection.execute(
                        """
                        DELETE FROM public.files
                        WHERE username = %s
                          AND id = ANY(%s)
                          AND deleted_at IS NOT NULL
                          AND deleted_at < %s
                        RETURNING id;
                        """,
                        (username, expired_ids, cutoff),
                    ).fetchall()
                    deleted_ids = [int(row["id"]) for row in deleted]
                    connection.commit()
                    break
                else:
                    raise RuntimeError("Could not acquire a stable file/directory lock set")

                for file_id in deleted_ids:
                    await MemoryManager.delete(f"user:{username}:files {file_id}", "File")
                if deleted_ids:
                    MemoryManager.mark_metadata_dirty(username)

            except Exception as e:
                connection.rollback()
                write_log("ERROR", Database, "PURGE FILE TRASH", username, f"Failed to purge file trash: {e}")
                raise
