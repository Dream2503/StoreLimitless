"""Process-local state manager and serialization helpers for cached users, directories, files, progress records, and JSON-based application state."""

from __future__ import annotations

from asyncio import to_thread, Lock
from hashlib import sha256
from datetime import datetime
from time import monotonic, time
from json import dumps, loads
from pathlib import Path
from typing import Any, Literal, cast, TYPE_CHECKING

from backend.database.connection import POOL, DirectoryDict, FileDict
from core.utils import JsonObject, write_log
from core.transfers.progress import Progress, sample_transfer_rate
from core.transfers.single_flight import SingleFlight
from backend.database.retry import retry_transient_read

try:
    from psycopg import InterfaceError, OperationalError
except ImportError:  # Android uses its pg8000 adapter and does not install psycopg.
    POSTGRES_CONNECTION_ERRORS: tuple[type[BaseException], ...] = ()
else:
    POSTGRES_CONNECTION_ERRORS = (OperationalError, InterfaceError)

if TYPE_CHECKING:
    from backend.database.models import User, Directory, File


def _normalize_file_links(value: object) -> list[tuple[str, str | None]]:
    """Read both legacy message-ID strings and the new [message, CDN] pair format."""

    if not isinstance(value, list):
        raise ValueError("Cached file links must be a list")

    normalized: list[tuple[str, str | None]] = []
    for entry in value:
        if isinstance(entry, str):
            normalized.append((entry, None))
            continue

        if not isinstance(entry, (list, tuple)) or len(entry) != 2 or not isinstance(entry[0], str):
            raise ValueError("Cached file link must be a message reference or a two-element pair")

        cdn_url = entry[1] if isinstance(entry[1], str) and entry[1] else None
        normalized.append((entry[0], cdn_url))

    return normalized


def _metric_stage(progress: Progress) -> str:
    """Return a stable stage key so changing status text does not reset transfer speed."""

    if progress.ingestion_type:
        return progress.ingestion_type

    message = str(progress.message or "").casefold()
    if progress.download_active or "downloading and uploading" in message or "receiving and uploading" in message:
        return "concurrent"
    if message.startswith("downloading video"):
        return "downloading_video"
    if message.startswith("downloading audio"):
        return "downloading_audio"
    if message.startswith("merging"):
        return "merging"
    if message.startswith("downloading") or message.startswith("searching for peers"):
        return "downloading"
    if "upload" in message:
        return "uploading"
    return message.split("(", 1)[0].strip() or "starting"


def _file_progress_counts(items: list[JsonObject]) -> dict[str, int]:
    """Summarize ingestion file states for the persisted top-level job."""

    statuses = [str(item.get("status") or "queued").casefold() for item in items]
    download_complete = [
        bool(item.get("download_complete"))
        if "download_complete" in item
        else status in {"downloaded", "waiting_upload", "uploading", "completed"}
        for item, status in zip(items, statuses)
    ]
    return {
        "discovered": len(items),
        "pending": sum(
            status in {"queued", "pending", "available", "waiting_slot", "connecting"}
            for status in statuses
        ),
        "waiting_slot": statuses.count("waiting_slot"),
        "connecting": statuses.count("connecting"),
        "downloading": sum(
            status in {"downloading", "uploading"} and not complete
            for status, complete in zip(statuses, download_complete)
        ),
        "downloaded": sum(download_complete),
        "waiting_upload": statuses.count("waiting_upload"),
        "uploading": statuses.count("uploading"),
        "completed": statuses.count("completed"),
        "failed": sum(status in {"error", "failed"} for status in statuses),
        "cancelled": sum(status in {"cancelled", "skipped"} for status in statuses),
    }


class MemoryManager:
    """Manage process-local application state and serialize model objects into Python-backed records."""

    def __new__(cls, *args: object, **kwargs: object) -> MemoryManager:
        """Prevent instantiation because the state manager exposes class-level operations only."""

        raise TypeError("MemoryManager cannot be instantiated")

    ValueTypes = Literal["Progress", "Directory", "File", "User"]
    _state: Any
    _metadata_flights = SingleFlight[None]()
    _link_flights = SingleFlight[list[tuple[str, str | None]]]()
    FILE_LINK_TTL_SECONDS = 3600
    _dirty_accounts: set[str] = set()
    _account_cache_locks: dict[str, Lock] = {}

    @classmethod
    def mark_metadata_dirty(cls, username: str) -> None:
        cls._dirty_accounts.add(username)

    @classmethod
    async def ensure_metadata(cls, username: str) -> None:
        if username not in cls._dirty_accounts:
            return
        from backend.database.models import User
        async with cls._account_cache_locks.setdefault(username, Lock()):
            if username not in cls._dirty_accounts:
                return
            user = await User.get_from_database(username)
            if user is None:
                raise KeyError(username)
            await cls._set(f'user:{username}', user)
            cls._dirty_accounts.discard(username)

    @classmethod
    async def initialize(cls, *, android: bool = False) -> None:
        """Initialize a fresh process-local state store for this backend runtime."""

        del android
        from backend.database.memory_state import ProcessMemory
        from core.storage import Database

        cls._dirty_accounts.clear()
        cls._account_cache_locks.clear()
        cls._metadata_flights = SingleFlight[None]()
        cls._link_flights = SingleFlight[list[tuple[str, str | None]]]()
        cls._state = ProcessMemory()
        try:
            await cls._state.initialize()
        except Exception as error:
            write_log(
                "ERROR", Database, "MEMORY STATE", "server",
                f"State-store initialization failed error={type(error).__name__}: {str(error)[:250]}",
            )
            raise

        write_log("INFO", Database, "MEMORY STATE", "server",
                  "Process-local state store initialized; transient state starts empty")

    @classmethod
    async def close(cls) -> None:
        """Close the process-local state store and discard transient records."""

        state = getattr(cls, "_state", None)
        if state is not None:
            await state.aclose()
        from core.storage import Database
        write_log("INFO", Database, "MEMORY STATE", "server", "Process-local state store closed")

    @staticmethod
    def is_transient_error(error: BaseException) -> bool:
        """Process-local state operations have no remote connection failures."""
        del error
        return False

    @classmethod
    async def retry_transient(cls, operation, *args, **kwargs):
        """Preserve call-site compatibility while executing local operations once."""
        return await operation(*args, **kwargs)

    @classmethod
    async def ping(cls) -> bool:
        """Report whether the process-local state manager is initialized."""
        return await cls._state.ping()

    @classmethod
    def lock(cls, key: str, *, timeout: float | None = None, blocking_timeout: float | None = None):
        """Return a process-local lock for coordinating one logical operation."""
        return cls._state.lock(key, timeout=timeout, blocking_timeout=blocking_timeout)

    @classmethod
    async def contains_key(cls, *keys: str) -> int:
        return await cls._state.contains_key(*keys)

    @classmethod
    async def set_value(cls, key: str, value: object, *, ttl_seconds: int | float | None = None) -> bool:
        return await cls._state.set_value(key, value, ttl_seconds=ttl_seconds)

    @classmethod
    async def contains_field(cls, key: str, field: str) -> bool:
        return await cls._state.contains_field(key, field)

    @classmethod
    async def set_expiry(cls, key: str, ttl_seconds: int | float) -> bool:
        return await cls._state.set_expiry(key, ttl_seconds)

    @classmethod
    async def get_mapping(cls, key: str) -> dict[str, str]:
        return await cls._state.get_mapping(key)

    @classmethod
    async def get_field(cls, key: str, field: str) -> str | None:
        return await cls._state.get_field(key, field)

    @classmethod
    async def set_field(cls, key: str, field: str, value: object) -> int:
        return await cls._state.set_mapping(key, field, value)

    @classmethod
    async def remove_fields(cls, key: str, *fields: str) -> int:
        return await cls._state.remove_fields(key, *fields)

    @classmethod
    async def get_members(cls, key: str) -> set[str]:
        return await cls._state.get_members(key)

    @classmethod
    async def add_members(cls, key: str, *values: str) -> int:
        return await cls._state.add_members(key, *values)

    @classmethod
    async def remove_members(cls, key: str, *values: str) -> int:
        return await cls._state.remove_members(key, *values)

    @classmethod
    async def get_json(cls, key: str) -> object | None:
        """Read an arbitrary JSON-serializable value stored in process memory."""

        value: str | None = await cls._state.get_value(key)
        return loads(value) if value is not None else None

    @classmethod
    async def set_json(cls, key: str, value: object, *, ttl_seconds: int | None = None) -> bool:
        """Store JSON data, with an optional time-to-live."""

        result = await cls._state.set_value(key, dumps(value, default=str), ttl_seconds=ttl_seconds)
        return bool(result)

    @classmethod
    async def delete_key(cls, key: str) -> None:
        """Delete a process-local record regardless of its stored value type."""

        await cls._state.delete(key)

    @staticmethod
    def _file_links_key(file: File) -> str:
        identity = dumps([file.username, file.id, file.public_slug, file.modified_at.isoformat()])
        return "file-links:v2:" + sha256(identity.encode("utf-8")).hexdigest()

    @classmethod
    async def load_file_links(cls, file: File) -> list[tuple[str, str | None]]:
        """Hydrate only a previously resolved, owned file; cache by content version."""
        if file.id is None:
            raise ValueError("File has no ID")
        key = cls._file_links_key(file)

        async def load() -> list[tuple[str, str | None]]:
            cached = await cls.get_json(key)
            if isinstance(cached, list) and len(cached) == file.part_count:
                return _normalize_file_links(cached)

            def query() -> list[tuple[str, str | None]]:
                with POOL.connection() as connection:
                    connection.execute("SET LOCAL statement_timeout = '30s';")
                    connection.execute("SET LOCAL idle_in_transaction_session_timeout = '60s';")
                    row = connection.execute(
                        """
                        SELECT fl.links
                        FROM public.file_links AS fl
                        INNER JOIN public.files AS f ON f.id = fl.file_id
                        WHERE f.id = %s
                          AND f.username = %s
                          AND f.public_slug = %s
                          AND f.modified_at = %s;
                        """,
                        (file.id, file.username, file.public_slug, file.modified_at),
                    ).fetchone()
                    if row is None:
                        raise ValueError("File metadata changed or file no longer exists; refresh and retry")
                    links = _normalize_file_links(row["links"])
                    connection.commit()
                return links

            links = await to_thread(query)
            if len(links) != file.part_count:
                raise ValueError("File part count changed; refresh and retry")
            await cls.set_json(key, links, ttl_seconds=cls.FILE_LINK_TTL_SECONDS)
            return links

        return list(await cls._link_flights.run(key, load))

    @classmethod
    async def exists(cls, key: str, type: ValueTypes) -> bool:
        """Check whether a supported in-memory record or a specific collection entry exists."""

        match type:
            case "Progress" | "User":
                return bool(await cls._state.contains_key(key))

            case "Directory" | "File":
                if " " in key:
                    key, id = key.rsplit(" ", 1)
                    return bool(await cls._state.contains_field(key, id))

                return bool(await cls._state.contains_key(key))

    @classmethod
    async def get(cls, key: str, type: ValueTypes) -> Progress | Directory | list[Directory] | File | list[File] | User:
        """Load a supported value from process memory, returning one record or a collection for indexed model records."""

        from backend.database.models import User, Directory, File

        match type:
            case "Progress":
                data: dict[str, str] = await cls._state.get_mapping(key)

                if not data:
                    raise KeyError(key)

                progress: Progress = Progress(data["name"], data["message"], int(data["total"]))
                progress.transfer = int(data["transfer"])
                progress.download_transfer = int(data.get("download_transfer", 0) or 0)
                progress.download_total = int(data.get("download_total", 0) or 0)
                progress.download_active = str(data.get("download_active", "0")).lower() in {"1", "true", "yes"}
                progress.download_speed = max(0.0, float(data.get("download_speed", 0) or 0))
                progress.upload_speed = max(0.0, float(data.get("upload_speed", 0) or 0))
                progress.download_eta = None if float(data.get("download_eta", -1) or -1) < 0 else float(data["download_eta"])
                progress.upload_eta = None if float(data.get("upload_eta", -1) or -1) < 0 else float(data["upload_eta"])
                progress.ingestion_type = str(data.get("ingestion_type", "") or "")
                progress.last_updated_at = max(0.0, float(data.get("last_updated_at", 0) or 0))
                message = str(progress.message or "").casefold()
                if not message.startswith(("paused", "upload failed", "upload cancelled", "upload complete", "download and upload complete")):
                    for direction in ("download", "upload"):
                        raw_rate = data.get(f"metric_{direction}_rate")
                        if not raw_rate or getattr(progress, f"{direction}_speed") <= 0:
                            continue
                        try:
                            state = loads(raw_rate)
                            counter = int(data.get(f"metric_{direction}_counter", 0) or 0)
                            total = int(data.get(f"metric_{direction}_total", 0) or 0)
                            _, speed, eta = sample_transfer_rate(state, counter, total, monotonic())
                            setattr(progress, f"{direction}_speed", speed)
                            setattr(progress, f"{direction}_eta", eta)
                        except (TypeError, ValueError, KeyError):
                            pass
                try:
                    raw_counts: object = loads(data.get("file_counts", "{}"))
                    progress.file_counts = cast("dict[str, int]", raw_counts) if isinstance(raw_counts, dict) else {}
                except (TypeError, ValueError):
                    progress.file_counts = {}
                raw_torrent_items: str = data.get("torrent_items", "[]")

                try:
                    torrent_items: object = loads(raw_torrent_items)
                    progress.torrent_items = cast("list[JsonObject]", torrent_items) if isinstance(torrent_items, list) else []

                except (TypeError, ValueError):
                    progress.torrent_items = []
                return progress

            case "Directory" | "File":
                if key.startswith("user:"):
                    username = key.removeprefix("user:").split(":")[0]
                    await cls.ensure_metadata(username)
                single: bool = " " in key
                values: list[str]

                if single:
                    key, item_id = key.rsplit(" ", 1)
                    value: str | None = await cls._state.get_field(key, item_id)

                    if value is None:
                        raise KeyError(item_id)

                    values = [value]

                else:
                    values = list((await cls._state.get_mapping(key)).values())

                    if not values:
                        return []

                records: list[JsonObject] = [cast("JsonObject", loads(value)) for value in values]

                if type == "Directory":
                    items: list[Directory] | list[File] = [
                        Directory(
                            id=cast("int", record["id"]),
                            path=Path(cast("str", record["path"])),
                            modified_at=datetime.fromisoformat(cast("str", record["modified_at"])),
                            deleted_at=datetime.fromisoformat(cast("str", record["deleted_at"])) if record["deleted_at"] else None,
                            favorite=bool(record.get("favorite", False)),
                            tags=list(record.get("tags") or []),
                            public_slug=str(record.get("public_slug") or ""),
                            directory_count=int(record.get("directory_count", 0) or 0),
                            file_count=int(record.get("file_count", 0) or 0),
                            username=cast("str", record["username"]),
                        )
                        for record in records
                    ]

                else:
                    items = []
                    for record in records:
                        legacy_links = record.get("links")
                        count = int(record.get("total_parts", len(legacy_links) if isinstance(legacy_links, list) else 0))
                        file = File(
                            id=cast("int", record["id"]),
                            directory_id=cast("int", record["directory_id"]),
                            name=cast("str", record["name"]),
                            type=cast("str", record["type"]),
                            size=cast("int", record["size"]),
                            description=record.get("description"),
                            favorite=bool(record.get("favorite", False)),
                            tags=list(record.get("tags") or []),
                            resume_state=dict(record.get("resume_state") or {}),
                            modified_at=datetime.fromisoformat(cast("str", record["modified_at"])),
                            deleted_at=datetime.fromisoformat(cast("str", record["deleted_at"])) if record["deleted_at"] else None,
                            links=[],
                            links_loaded=False,
                            cached_part_count=count,
                            username=cast("str", record["username"]),
                            public_slug=str(record.get("public_slug") or ""),
                        )
                        items.append(file)


                return items[0] if single else items

            case "User":
                await cls.ensure_metadata(key.removeprefix("user:"))
                data: dict[str, str] = await cls._state.get_mapping(key)

                if not data:
                    raise KeyError(key)

                return User(
                    username=data["username"],
                    password=data["password"],
                    first_name=data["first_name"],
                    last_name=data["last_name"],
                    created_at=datetime.fromisoformat(data["created_at"]),
                    home_directory_count=int(data.get("home_directory_count", 0) or 0),
                    home_file_count=int(data.get("home_file_count", 0) or 0),
                )

    @classmethod
    async def get_tree_records(
        cls,
        username: str,
    ) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
        """Return API-ready tree records without constructing every Pydantic model or decoding file links."""

        await cls.ensure_metadata(username)
        directory_key = f"user:{username}:directories"
        file_key = f"user:{username}:files"
        names = (directory_key, file_key)

        mappings = await cls._state.get_mappings(names)
        directory_values = mappings.get(directory_key, {}).values()
        file_values = mappings.get(file_key, {}).values()

        directories: list[dict[str, object]] = []
        for encoded in directory_values:
            record = loads(encoded)
            if not isinstance(record, dict):
                continue
            directories.append({
                "id": record.get("id"),
                "path": str(record.get("path") or ""),
                "modified_at": record.get("modified_at"),
                "deleted_at": record.get("deleted_at"),
                "favorite": bool(record.get("favorite", False)),
                "tags": list(record.get("tags") or []),
                "public_slug": str(record.get("public_slug") or ""),
                "directory_count": int(record.get("directory_count", 0) or 0),
                "file_count": int(record.get("file_count", 0) or 0),
                "username": str(record.get("username") or username),
                "is_deleted": bool(record.get("deleted_at")),
            })

        files: list[dict[str, object]] = []
        stale_activity_cache = False
        for encoded in file_values:
            record = loads(encoded)
            if not isinstance(record, dict) or record.get("name") == ".clipboard.json":
                continue
            if not all(field in record for field in ("favorite", "tags", "resume_state")):
                stale_activity_cache = True

            links = record.get("links")
            files.append({
                "id": record.get("id"),
                "directory_id": record.get("directory_id"),
                "name": str(record.get("name") or ""),
                "type": str(record.get("type") or ""),
                "size": int(record.get("size") or 0),
                "description": record.get("description"),
                "favorite": bool(record.get("favorite", False)),
                "tags": list(record.get("tags") or []),
                "resume_state": dict(record.get("resume_state") or {}),
                "modified_at": record.get("modified_at"),
                "deleted_at": record.get("deleted_at"),
                "username": str(record.get("username") or username),
                "public_slug": str(record.get("public_slug") or ""),
                "total_parts": int(record.get("total_parts", len(links) if isinstance(links, list) else 0)),
                "is_deleted": bool(record.get("deleted_at")),
            })

        if stale_activity_cache:
            cls.mark_metadata_dirty(username)
            await cls.ensure_metadata(username)
            return await cls.get_tree_records(username)

        # Preserve the existing active-first, case-insensitive API ordering.
        directories.sort(key=lambda item: (bool(item["is_deleted"]), str(item["path"]).casefold()))
        files.sort(key=lambda item: (bool(item["is_deleted"]), str(item["name"]).casefold()))
        return directories, files

    @classmethod
    async def delete(cls, key: str, type: ValueTypes) -> None:
        """Delete a process-local record or a single Directory/File entry according to the supplied value type."""

        match type:
            case "Progress" | "User":
                await cls._state.delete(key)

            case "Directory" | "File":
                if " " in key:
                    key: str
                    id: str
                    key, id = key.rsplit(" ", 1)
                    await cls._state.remove_fields(key, id)

                else:
                    await cls._state.delete(key)

    @classmethod
    async def set(cls, key: str, value: Progress | User | Directory | File) -> None:
        from backend.database.models import User, Directory, File
        if isinstance(value, (User, Directory, File)):
            async with cls._account_cache_locks.setdefault(value.username, Lock()):
                await cls._set(key, value)
                if isinstance(value, User):
                    cls._dirty_accounts.discard(value.username)
        else:
            await cls._set(key, value)

    @classmethod
    async def _set(cls, key: str, value: Progress | User | Directory | File) -> None:
        """
        Serialize a Progress, User, Directory, or File object into process-local state. Saving a User also refreshes the user’s directory and file mapping records from
        PostgreSQL.
        """

        from backend.database.models import User, Directory, File

        if isinstance(value, Progress):
            # Derive rates from backend-observed byte deltas. The state manager keeps the last
            # sample so a browser refresh never has to estimate the authoritative rate.
            previous: dict[str, str] = await cls._state.get_mapping(key)
            now_monotonic = monotonic()
            now_wall = time()
            stage = _metric_stage(value)
            old_stage = str(previous.get("metric_stage") or "")
            old_sample_at = float(previous.get("metric_sample_at", 0) or 0)
            same_stage = old_stage == stage and old_sample_at > 0 and now_monotonic >= old_sample_at

            if value.ingestion_type or value.download_active:
                download_counter = max(0, int(value.download_transfer or 0))
                download_total = max(0, int(value.download_total or 0))
                upload_counter = max(0, int(value.transfer or 0))
                upload_total = max(0, int(value.total or 0))
                # A growing staged file's size is not the final upload total.
                if value.download_active and not value.ingestion_type:
                    upload_total = download_total
            elif stage.startswith("downloading"):
                download_counter = max(0, int(value.transfer or 0))
                download_total = max(0, int(value.total or 0))
                upload_counter = 0
                upload_total = 0
            elif stage == "uploading":
                download_counter = 0
                download_total = 0
                upload_counter = max(0, int(value.transfer or 0))
                upload_total = max(0, int(value.total or 0))
            else:
                download_counter = download_total = upload_counter = upload_total = 0

            def previous_rate(direction: str) -> dict | None:
                continuing_upload = (
                    direction == "upload" and old_stage in {"concurrent", "uploading"}
                    and stage in {"concurrent", "uploading"} and old_sample_at > 0
                    and now_monotonic >= old_sample_at
                )
                if not same_stage and not continuing_upload:
                    return None
                raw = previous.get(f"metric_{direction}_rate")
                if raw:
                    try:
                        state = loads(raw)
                        if isinstance(state, dict):
                            return state
                    except (TypeError, ValueError):
                        pass
                return {
                    "sample_at": old_sample_at,
                    "sample_bytes": int(previous.get(f"metric_{direction}_counter", 0) or 0),
                    "anchor_speed": max(0.0, float(previous.get(f"{direction}_speed", 0) or 0)),
                }

            message = str(value.message or "").casefold()
            running = not message.startswith(("paused", "upload failed", "upload cancelled", "upload complete", "download and upload complete"))
            download_state, value.download_speed, value.download_eta = sample_transfer_rate(
                previous_rate("download"), download_counter, download_total, now_monotonic,
                active=running and (bool(value.download_active) or stage.startswith("downloading") or bool(value.ingestion_type)),
                initial_speed=value.download_speed,
            )
            upload_state, value.upload_speed, value.upload_eta = sample_transfer_rate(
                previous_rate("upload"), upload_counter, upload_total, now_monotonic,
                active=running and (stage in {"uploading", "concurrent"} or bool(value.ingestion_type)),
                initial_speed=value.upload_speed,
            )
            value.last_updated_at = now_wall
            items = [item for item in getattr(value, "torrent_items", []) if isinstance(item, dict)]
            value.file_counts = _file_progress_counts(items) if value.ingestion_type else {}
            await cls._state.set_mapping(key, mapping={
                "name": value.name,
                "message": value.message,
                "transfer": value.transfer,
                "total": value.total,
                "download_transfer": int(getattr(value, "download_transfer", 0) or 0),
                "download_total": int(getattr(value, "download_total", 0) or 0),
                "download_active": int(bool(getattr(value, "download_active", False))),
                "download_speed": value.download_speed,
                "upload_speed": value.upload_speed,
                "download_eta": -1 if value.download_eta is None else value.download_eta,
                "upload_eta": -1 if value.upload_eta is None else value.upload_eta,
                "ingestion_type": value.ingestion_type,
                "file_counts": dumps(value.file_counts),
                "last_updated_at": value.last_updated_at,
                "metric_stage": stage,
                "metric_sample_at": now_monotonic,
                "metric_download_counter": download_counter,
                "metric_upload_counter": upload_counter,
                "metric_download_total": download_total,
                "metric_upload_total": upload_total,
                "metric_download_rate": dumps(download_state),
                "metric_upload_rate": dumps(upload_state),
                "torrent_items": dumps(getattr(value, "torrent_items", [])),
            })

        elif isinstance(value, User):
            from core.storage import Database

            async def rebuild() -> None:
                started = monotonic()
                def load_metadata() -> tuple[list[DirectoryDict], list[FileDict]]:
                    with POOL.connection() as connection:
                        connection.execute("SET LOCAL statement_timeout = '30s';")
                        connection.execute("SET LOCAL idle_in_transaction_session_timeout = '60s';")
                        directories: list[DirectoryDict] = connection.execute(
                            """
                            SELECT id, path, modified_at, deleted_at,
                                   COALESCE(tags @> '["favorite"]'::jsonb, FALSE) AS favorite,
                                   COALESCE(tags, '[]'::jsonb) AS tags,
                                   public_slug, directory_count, file_count, username
                            FROM directories
                            WHERE username = %s;
                            """,
                            (value.username,),
                        ).fetchall()

                        files: list[FileDict] = connection.execute(
                            """
                            SELECT f.id,
                                   f.directory_id,
                                   f.name,
                                   f.type,
                                   f.size,
                                   f.description,
                                   COALESCE(f.tags @> '["favorite"]'::jsonb, FALSE) AS favorite,
                                   COALESCE(f.tags, '[]'::jsonb) AS tags,
                                   f.resume_state,
                                   f.modified_at,
                                   COALESCE(jsonb_array_length(fl.links), 0) AS total_parts,
                                   f.deleted_at,
                                   f.username,
                                   f.public_slug
                            FROM public.files AS f
                            LEFT JOIN public.file_links AS fl ON fl.file_id = f.id
                            WHERE f.username = %s;
                            """,
                            (value.username,),
                        ).fetchall()
                        connection.commit()

                    return directories, files

                # Synchronous PostgreSQL work must never block Android's embedded
                # FastAPI event loop while the local metadata snapshot is rebuilt.
                # A pooled connection can be severed by a transient SSL/network EOF.
                # Retry the *whole* read so each attempt checks out a fresh connection;
                # never retry a failed cursor on the same connection.
                async def read_metadata() -> tuple[list[DirectoryDict], list[FileDict]]:
                    try:
                        return await to_thread(load_metadata)
                    except POSTGRES_CONNECTION_ERRORS as error:
                        write_log(
                            "WARNING", Database, "METADATA CACHE", value.username,
                            f"PostgreSQL connection interrupted during metadata rebuild; "
                            f"retrying with a fresh connection ({type(error).__name__})",
                        )
                        raise

                directories, files = await retry_transient_read(
                    read_metadata,
                    retryable_errors=POSTGRES_CONNECTION_ERRORS,
                    attempts=3,
                    base_delay=0.25,
                )
                user_mapping = {
                    "username": value.username,
                    "password": value.password,
                    "first_name": value.first_name,
                    "last_name": value.last_name,
                    "created_at": value.created_at.isoformat(),
                    "home_directory_count": str(value.home_directory_count),
                    "home_file_count": str(value.home_file_count),
                    "favorite_file_count": str(value.favorite_file_count),
                    "favorite_folder_count": str(value.favorite_folder_count),
                }
                directory_mapping = {
                    str(directory["id"]): dumps(directory, default=str)
                    for directory in directories
                }
                file_mapping = {
                    str(file["id"]): dumps(file, default=str)
                    for file in files
                }

                # Replace the three account-scoped mappings atomically. No
                # external state service or compatibility pipeline is involved.
                await cls._state.replace_mappings({
                    key: user_mapping,
                    f"{key}:directories": directory_mapping,
                    f"{key}:files": file_mapping,
                })
                write_log("INFO", Database, "METADATA CACHE", value.username,
                          f"Rebuilt {len(directories)} directories and {len(files)} files in {monotonic() - started:.3f}s")

            await cls._metadata_flights.run(value.username, rebuild)

        elif isinstance(value, Directory):
            if value.id is None:
                raise ValueError("Directory has no ID")

            await cls._state.set_mapping(
                key,
                str(value.id),
                dumps(
                    {
                        "id": value.id,
                        "path": str(value.path),
                        "modified_at": value.modified_at,
                        "deleted_at": value.deleted_at,
                        "favorite": value.favorite,
                        "tags": value.tags,
                        "public_slug": value.public_slug,
                        "directory_count": value.directory_count,
                        "file_count": value.file_count,
                        "username": value.username,
                    },
                    default=str,
                ),
            )

        elif isinstance(value, File):
            if value.id is None:
                raise ValueError("File has no ID")

            if value.links_loaded:
                await cls.set_json(cls._file_links_key(value), value.links, ttl_seconds=cls.FILE_LINK_TTL_SECONDS)

            await cls._state.set_mapping(
                key,
                str(value.id),
                dumps(
                    {
                        "id": value.id,
                        "directory_id": value.directory_id,
                        "name": value.name,
                        "type": value.type,
                        "size": value.size,
                        "description": value.description,
                        "favorite": value.favorite,
                        "tags": value.tags,
                        "resume_state": value.resume_state,
                        "modified_at": value.modified_at,
                        "deleted_at": value.deleted_at,
                        "total_parts": value.part_count,
                        "username": value.username,
                        "public_slug": value.public_slug,
                    },
                    default=str,
                ),
            )
