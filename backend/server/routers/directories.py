"""Directory, file lifecycle, search, rename, and move endpoints."""

from __future__ import annotations

from contextlib import aclosing
from asyncio import to_thread
from datetime import datetime, timezone
from pathlib import Path
from typing import cast
from uuid import uuid4

import aiofiles
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
import pydantic
from pydantic import BaseModel, Field

from backend.database.models import Directory, File, User
from backend.database.connection import POOL
from backend.database.state_store import MemoryManager
from backend.server.jwt_handler import OAuth2_scheme, get_authenticated_cached_user, get_current_user, get_current_username
from backend.server.security import create_public_directory_share_id, create_public_share_id, create_public_stream_token, create_public_zip_token, create_session_bound_stream_token
from backend.server.utils import perform_validation
from core.config import TRANSFER_PATH
from core.storage import Database
from core.transfer import file_upload
from core.ingestion.queue import enqueue_ingestion_upload, ingestion_upload_slot, guard_disk_space, drain_task
from core.utils import write_log

router: APIRouter = APIRouter()

MAX_EDITABLE_TEXT_SIZE = 5_000_000
EDITABLE_TEXT_EXTENSIONS = {
    "txt", "text", "log", "csv", "tsv", "json", "jsonl", "xml", "yaml", "yml", "toml", "ini", "cfg", "conf", "env",
    "html", "htm", "css", "scss", "sass", "js", "jsx", "mjs", "cjs", "ts", "tsx", "py", "pyw", "ipynb",
    "c", "h", "cc", "cpp", "cxx", "hpp", "hh", "hxx", "rs", "go", "java", "kt", "kts", "swift", "rb", "php",
    "sh", "bash", "zsh", "fish", "sql", "r", "lua", "pl", "pm", "ex", "exs", "erl", "hrl", "hs", "lhs",
    "scala", "sc", "dart", "vue", "svelte", "graphql", "gql", "proto", "make", "cmake", "dockerfile",
    "gitignore", "editorconfig", "diff", "patch", "properties", "gradle", "markdown", "mdown", "mkd", "md",
}


async def _refresh_directory_archives(username: str, directory_ids: set[int]) -> list[int]:
    """Regenerate and publish every affected directory ZIP, including empty ones.

    Failure is deliberately propagated to callers: a stale archive must never
    be reported as refreshed merely because the underlying file move succeeded.
    """
    if not directory_ids:
        return []
    from core.directory_metadata import refresh_directory_archive_by_id
    refreshed: list[int] = []
    for directory_id in sorted(directory_ids):
        directory = await Directory.get(username, did=directory_id)
        if directory is None or directory.id is None:
            continue
        await refresh_directory_archive_by_id(username, directory_id)
        refreshed.append(directory_id)
    return refreshed


def _file_record(file: File) -> dict[str, object]:
    """Serialize file metadata without provider URLs, exposing only the link count."""

    record: dict[str, object] = file.model_dump(mode="json", exclude={"links"})
    record["total_parts"] = file.part_count
    return record


# Pydantic v1 uses max_items for sequence fields; Pydantic v2 uses max_length.
# Keep the same 500-item per-list limit on Android and desktop.
_ZIP_LIST_LIMIT = (
    {"max_length": 500}
    if int(pydantic.VERSION.split(".", 1)[0]) >= 2
    else {"max_items": 500}
)
_PREVIEW_ASSET_DIRECTORY_LIMIT = (
    {"max_length": 10000}
    if int(pydantic.VERSION.split(".", 1)[0]) >= 2
    else {"max_items": 10000}
)


class DirectoryActivityUpdate(BaseModel):
    favorite: bool


class ZipDownloadRequest(BaseModel):
    """Active file and folder IDs to combine in a streamed ZIP archive."""

    file_ids: list[int] = Field(default_factory=list, **_ZIP_LIST_LIMIT)
    folder_ids: list[int] = Field(default_factory=list, **_ZIP_LIST_LIMIT)


class DirectoryPreviewAssetBatchRequest(BaseModel):
    """All preview file IDs and asset types for one directory generation."""

    file_ids: list[int] = Field(default_factory=list, **_PREVIEW_ASSET_DIRECTORY_LIMIT)
    asset_names: list[str] = Field(default_factory=lambda: ["thumbnail", "video_preview"])
    generation: int = Field(ge=0)


@router.post("/files/zip-link")
async def create_zip_download_link(
        payload: ZipDownloadRequest,
        user: User = Depends(get_current_user),
        session_token: str = Depends(OAuth2_scheme),
) -> dict[str, object]:
    """Validate the selected files and create a short-lived streaming ZIP URL."""

    file_ids = payload.file_ids
    folder_ids = payload.folder_ids
    selected_count = len(file_ids) + len(folder_ids)

    if selected_count < 1 or selected_count > 500 or (not folder_ids and len(file_ids) < 2):
        raise HTTPException(
            status_code=422,
            detail="Select one folder or at least two files, with no more than 500 selected items",
        )
    if any(file_id <= 0 for file_id in file_ids):
        raise HTTPException(status_code=422, detail="File IDs must be positive integers")
    if any(folder_id <= 0 for folder_id in folder_ids):
        raise HTTPException(status_code=422, detail="Folder IDs must be positive integers")
    if len(set(file_ids)) != len(file_ids) or len(set(folder_ids)) != len(folder_ids):
        raise HTTPException(status_code=422, detail="Duplicate selected IDs are not allowed")

    # Resolve ownership and active/trash state before minting a public download token.
    for file_id in file_ids:
        file = await File.get(user.username, fid=file_id)
        if file is None or file.username != user.username:
            raise HTTPException(status_code=404, detail=f"Active file {file_id} was not found")

    for folder_id in folder_ids:
        folder = await Directory.get(user.username, did=folder_id)
        if folder is None or folder.username != user.username:
            raise HTTPException(status_code=404, detail=f"Active folder {folder_id} was not found")

    write_log("INFO", Database, "ZIP LINK", user.username, f"Created ZIP link file_count={len(file_ids)} folder_count={len(folder_ids)}")
    return {
        "public_token": create_public_zip_token(
            file_ids,
            user.username,
            folder_ids=folder_ids,
            expires_in=6 * 60 * 60,
            session_token=session_token,
        ),
        "expires_in": 6 * 60 * 60,
    }


@router.post("/create-folder")
async def create_folder(
    directory: str,
    name: str,
    user: User = Depends(get_current_user),
) -> JSONResponse:
    """Create a directory within the authenticated user’s filesystem."""

    folder: Directory = Directory(
        path=Path(perform_validation(directory, "directory")) / perform_validation(name, "file_name"),
        modified_at=datetime.now(timezone.utc),
        username=user.username,
    )
    await folder.save()
    parent = await Directory.get(user.username, path=folder.path.parent)
    if parent is not None and parent.id is not None:
        try:
            await _refresh_directory_archives(user.username, {int(parent.id)})
        except Exception as error:
            write_log("WARNING", Database, "DIRECTORY PREVIEW", user.username,
                      f"Parent preview refresh deferred after folder creation: {type(error).__name__}")
    write_log("INFO", Database, "FILESYSTEM", user.username, f"Created directory id={folder.id} path={folder.path}")
    return JSONResponse({
        "message": "Folder created successfully",
        "directory": str(folder),
    })


@router.get("/search")
async def search(
        query: str = Query(..., min_length=1, description="File or directory name to search for"),
        user: User = Depends(get_current_user),
        trash: bool = Query(False, description="Search trashed files and directories"),
) -> dict[str, list[dict[str, object]]]:
    """Search this user's files and directories by name across all folders."""

    query = query.strip()

    if not query:
        raise HTTPException(status_code=422, detail="Search query cannot be empty")

    matching_files: list[File] = await File.get_all(user.username, trash=trash, file_name=query)
    matching_directories: list[Directory] = await Directory.get_all(user.username, trash=trash, directory_name=query, )
    files: list[dict[str, object]] = []

    for file in matching_files:
        directory: Directory | None = await Directory.get(user.username, did=file.directory_id, trash=trash)
        item = _file_record(file)
        item["directory"] = str(directory.path) if directory is not None else ""
        files.append(item)

    directories: list[dict[str, object]] = [directory.model_dump(mode="json") for directory in matching_directories]
    return {"files": files, "directories": directories}



@router.get("/directory/{did}/metadata/stream")
async def stream_directory_metadata(did: int, user: User = Depends(get_current_user)):
    """Stream one directory's direct-file metadata and populate its preview asset cache."""
    import json
    import tempfile
    from fastapi.responses import StreamingResponse
    from core.config import TRANSFER_PATH
    from core.directory_metadata import download_archive_shard, read_archive_manifest, read_archive_asset, cache_archive_assets

    directory = await Directory.get(user.username, did=did)
    if directory is None or directory.id is None or directory.username != user.username:
        raise HTTPException(status_code=404, detail="Directory not found")
    metadata = await _refresh_directory_preview_pointer(directory)
    if int(metadata.get("schema_version") or 0) < 2:
        raise HTTPException(status_code=409, detail="Directory preview metadata is stale")
    archives = metadata.get("archives") or []
    generation = max(0, int(metadata.get("generation") or 0))
    cache_root = TRANSFER_PATH / "directory-metadata"
    current_files = await File.get_all(user.username, directory_id=did)
    current_file_ids = {
        str(item.id) for item in current_files
        if item.id is not None and item.deleted_at is None
    }
    current_directories = await Directory.get_all(user.username, directory=directory.path)
    live_statistics = {
        "total_files": len(current_files),
        "total_directories": len(current_directories),
    }

    async def events():
        emitted: set[str] = set()
        try:
            yield json.dumps({
                "type": "directory_metadata",
                "directory_id": did,
                "generation": generation,
                "statistics": live_statistics,
            }, separators=(",", ":")) + "\n"
            for file_id, job in (metadata.get("preview_jobs") or {}).items():
                if str(file_id) in current_file_ids:
                    yield json.dumps({
                        "type": "preview_job",
                        "file_id": str(file_id),
                        "generation": generation,
                        "status": str((job or {}).get("status") or "processing"),
                        "message": str((job or {}).get("message") or ""),
                    }, separators=(",", ":")) + "\n"
            # Each shard gets its own temporary directory. A large directory may
            # contain many ZIPs; retaining every downloaded shard until stream
            # completion needlessly multiplies temporary-disk usage.
            for archive in archives:
                with tempfile.TemporaryDirectory(prefix=f"sl-meta-{did}-") as temporary:
                    root = Path(temporary)
                    zip_path = await download_archive_shard(archive, root)
                    manifest = await to_thread(
                        cache_archive_assets, zip_path, cache_root, did, generation
                    )
                    if int(manifest.get("directory_id", -1)) != did:
                        raise ValueError("Directory preview archive belongs to a different directory")
                    for record in manifest.get("files") or []:
                        file_id = str(record.get("file_id") or "")
                        if not file_id or file_id in emitted or file_id not in current_file_ids:
                            continue
                        emitted.add(file_id)
                        text_preview = None
                        if record.get("text_preview"):
                            try:
                                raw, _ = await to_thread(
                                    read_archive_asset, zip_path, record["text_preview"]
                                )
                                text_preview = raw.decode("utf-8", "replace")[:4000]
                            except Exception:
                                text_preview = None
                        yield json.dumps({
                            "type": "file_metadata",
                            "file_id": file_id,
                            "generation": generation,
                            "kind": record.get("kind"),
                            "metadata": record,
                            "text_preview_content": text_preview,
                            "assets": {
                                "thumbnail": f"/auth/directory/{did}/metadata/assets/{file_id}/thumbnail?generation={generation}" if record.get("thumbnail") else None,
                                "video_preview": f"/auth/directory/{did}/metadata/assets/{file_id}/video_preview?generation={generation}" if record.get("video_preview") else None,
                            },
                        }, separators=(",", ":")) + "\n"
            yield json.dumps({"type": "complete"}) + "\n"
        except Exception as error:
            write_log(
                "WARNING", Database, "DIRECTORY METADATA", user.username,
                f"Metadata stream failed directory_id={did}: {type(error).__name__}: {str(error)[:200]}",
            )
            yield json.dumps({
                "type": "error",
                "message": "Directory previews could not be loaded.",
            }) + "\n"


    return StreamingResponse(
        events(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.post("/directory/{did}/metadata/recompute", status_code=202)
async def request_directory_metadata_recompute(
    did: int,
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    """Queue an authenticated rebuild of one directory's metadata archive."""
    directory = await Directory.get(user.username, did=did)
    if directory is None or directory.id is None or directory.username != user.username:
        raise HTTPException(status_code=404, detail="Directory not found")

    from core.directory_metadata import schedule_directory_archive_rebuild

    scheduled = await schedule_directory_archive_rebuild(user.username, did)
    metadata = await _refresh_directory_preview_pointer(directory)
    recompute = metadata.get("recompute") or {}
    return {
        "directory_id": did,
        "status": str(recompute.get("status") or metadata.get("status") or "processing"),
        "scheduled": scheduled,
        "generation": max(0, int(metadata.get("generation") or 0)),
        "message": (
            "Directory metadata recompute queued."
            if scheduled else "A directory metadata recompute is already running."
        ),
    }


@router.get("/directory/{did}/metadata/recompute")
async def get_directory_metadata_recompute_status(
    did: int,
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    """Return the durable status of an explicit directory metadata rebuild."""
    directory = await Directory.get(user.username, did=did)
    if directory is None or directory.id is None or directory.username != user.username:
        raise HTTPException(status_code=404, detail="Directory not found")

    metadata = await _refresh_directory_preview_pointer(directory)
    recompute = metadata.get("recompute") or {}
    return {
        "directory_id": did,
        "status": str(recompute.get("status") or "idle"),
        "message": str(recompute.get("message") or ""),
        "progress": recompute.get("progress") or {"total": 0, "processed": 0, "skipped": 0, "stage": ""},
        "generation": max(0, int(metadata.get("generation") or 0)),
        "metadata": metadata,
    }


@router.post("/directory/{did}/metadata/assets/batch")
@router.post("/directory/{did}/metadata/assets")
async def get_directory_metadata_assets(
    did: int,
    payload: DirectoryPreviewAssetBatchRequest,
    request: Request,
    user: User = Depends(get_current_user),
):
    """Stream all preview assets for one directory in a single authenticated response."""
    import json
    import mimetypes
    import tempfile
    from fastapi.responses import StreamingResponse
    from core.config import TRANSFER_PATH
    from core.directory_metadata import (
        download_archive_shard, cache_archive_assets, cached_asset_path,
    )

    file_ids = [int(value) for value in payload.file_ids]
    if not file_ids or len(file_ids) > 10000:
        raise HTTPException(status_code=422, detail="Request between 1 and 10000 file IDs")
    if any(value <= 0 for value in file_ids) or len(set(file_ids)) != len(file_ids):
        raise HTTPException(status_code=422, detail="File IDs must be positive and unique")

    allowed_asset_names = {"thumbnail", "video_preview"}
    asset_names = [str(value) for value in payload.asset_names]
    if (
        not asset_names
        or len(set(asset_names)) != len(asset_names)
        or any(name not in allowed_asset_names for name in asset_names)
    ):
        raise HTTPException(status_code=422, detail="Unsupported or duplicate preview asset name")

    directory = await Directory.get(user.username, did=did)
    if directory is None or directory.id is None or directory.username != user.username:
        raise HTTPException(status_code=404, detail="Directory not found")
    current_files = await File.get_all(user.username, directory_id=did)
    active_ids = {
        int(item.id) for item in current_files
        if item.id is not None and item.deleted_at is None
    }
    requested_ids = [file_id for file_id in file_ids if file_id in active_ids]
    if not requested_ids:
        raise HTTPException(status_code=404, detail="No active files from this directory were requested")

    metadata = await _refresh_directory_preview_pointer(directory)
    if (
        metadata.get("status") not in {"ready", "processing", "failed"}
        or int(metadata.get("schema_version") or 0) < 2
    ):
        raise HTTPException(status_code=404, detail="Directory preview metadata is unavailable")
    generation = max(0, int(metadata.get("generation") or 0))
    if payload.generation != generation:
        raise HTTPException(status_code=409, detail="Directory preview generation changed; reload metadata")

    cache_root = TRANSFER_PATH / "directory-metadata"
    missing = {
        (file_id, asset_name)
        for file_id in requested_ids
        for asset_name in asset_names
        if cached_asset_path(cache_root, did, generation, file_id, asset_name) is None
    }
    if missing:
        for archive in metadata.get("archives") or []:
            if await request.is_disconnected():
                raise HTTPException(status_code=499, detail="Preview request was cancelled")
            if not missing:
                break
            with tempfile.TemporaryDirectory(prefix=f"sl-directory-assets-{did}-") as temporary:
                zip_path = await download_archive_shard(archive, temporary)
                await to_thread(cache_archive_assets, zip_path, cache_root, did, generation)
            missing = {
                (file_id, asset_name)
                for file_id in requested_ids
                for asset_name in asset_names
                if cached_asset_path(cache_root, did, generation, file_id, asset_name) is None
            }

    descriptors = []
    asset_paths = []
    for file_id in requested_ids:
        for asset_name in asset_names:
            cached = cached_asset_path(cache_root, did, generation, file_id, asset_name)
            if cached is None:
                continue
            size = (await to_thread(cached.stat)).st_size
            if size <= 0:
                continue
            content_type = mimetypes.guess_type(cached.name)[0] or "application/octet-stream"
            descriptors.append({
                "file_id": file_id,
                "asset_name": asset_name,
                "content_type": content_type,
                "size": size,
            })
            asset_paths.append(cached)

    header = json.dumps(
        {"generation": generation, "items": descriptors},
        separators=(",", ":"),
    ).encode("utf-8")

    async def stream_directory_assets():
        yield len(header).to_bytes(4, "big") + header
        for asset_path in asset_paths:
            # StreamingResponse cancels this generator when the browser aborts
            # the low-priority preview request, including on route navigation.
            async with aiofiles.open(asset_path, "rb") as asset_file:
                while True:
                    chunk = await asset_file.read(256 * 1024)
                    if not chunk:
                        break
                    yield chunk

    return StreamingResponse(
        stream_directory_assets(),
        media_type="application/vnd.storelimitless.preview-assets-batch",
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/directory/{did}/metadata/assets/{fid}/{asset_name}")
async def get_directory_metadata_asset(
    did: int, fid: int, asset_name: str,
    requested_generation: int | None = Query(default=None, ge=0, alias="generation"),
    user: User = Depends(get_current_user),
):
    """Serve a preview asset only for a direct file in the authenticated directory."""
    import tempfile
    from fastapi.responses import Response
    from core.config import TRANSFER_PATH
    from core.directory_metadata import (
        download_archive_shard, cache_archive_assets, cached_asset_path,
    )

    if asset_name not in {"thumbnail", "video_preview"}:
        raise HTTPException(status_code=404, detail="Preview asset not found")
    directory = await Directory.get(user.username, did=did)
    if directory is None or directory.id is None or directory.username != user.username:
        raise HTTPException(status_code=404, detail="Directory not found")
    current_files = await File.get_all(user.username, directory_id=did)
    if not any(int(item.id or 0) == fid and item.deleted_at is None for item in current_files):
        raise HTTPException(status_code=404, detail="File not found")

    metadata = await _refresh_directory_preview_pointer(directory)
    if metadata.get("status") not in {"ready", "processing", "failed"} or int(metadata.get("schema_version") or 0) < 2:
        raise HTTPException(status_code=404, detail="Preview asset not found")
    generation = max(0, int(metadata.get("generation") or 0))
    if requested_generation is not None and requested_generation != generation:
        raise HTTPException(status_code=404, detail="Preview asset generation is no longer current")
    cache_root = TRANSFER_PATH / "directory-metadata"
    cached = cached_asset_path(cache_root, did, generation, fid, asset_name)
    if cached is None:
        for archive in metadata.get("archives") or []:
            # A file belongs to one shard. Discard each unsuccessful shard
            # immediately rather than keeping all earlier ZIPs on disk.
            with tempfile.TemporaryDirectory(prefix=f"sl-asset-{did}-") as temporary:
                root = Path(temporary)
                try:
                    zip_path = await download_archive_shard(archive, root)
                    await to_thread(cache_archive_assets, zip_path, cache_root, did, generation)
                    cached = cached_asset_path(cache_root, did, generation, fid, asset_name)
                    if cached is not None:
                        break
                except Exception as error:
                    write_log(
                        "WARNING", Database, "DIRECTORY ASSET", user.username,
                        f"Could not load preview asset directory_id={did} file_id={fid}: {type(error).__name__}",
                    )
    if cached is None:
        raise HTTPException(status_code=404, detail="Preview asset not found")

    import mimetypes
    media_type = mimetypes.guess_type(cached.name)[0] or (
        "video/mp4" if asset_name == "video_preview" else "image/webp"
    )
    return Response(
        await to_thread(cached.read_bytes),
        media_type=media_type,
        headers={"Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff"},
    )


@router.get("/directory")
async def get_directory(
    directory: str,
    refresh: bool = Query(False, description="Rebuild this user's directory/file metadata cache from PostgreSQL"),
    user: User = Depends(get_current_user),
) -> JSONResponse:
    """Return the child directories and files at a requested path."""

    if refresh:
        refreshed_user = await User.get_from_database(user.username)
        if refreshed_user is None:
            raise HTTPException(status_code=404, detail="User not found while refreshing directory metadata")
        user = refreshed_user
        await MemoryManager.set(f"user:{user.username}", user)

    directory_obj: Directory | None = await Directory.get(user.username, path=Path(directory))

    if directory_obj is None:
        raise HTTPException(status_code=404, detail="Directory not found")

    preview_metadata = await _refresh_directory_preview_pointer(directory_obj)
    directories = await Directory.get_all(user.username, directory=Path(directory))
    files = await File.get_all(user.username, directory_id=directory_obj.id)
    preview_metadata["statistics"] = {
        "total_files": len(files),
        "total_directories": len(directories),
    }
    return JSONResponse({
        "directories": [item.model_dump(mode="json") for item in directories],
        "files": [_file_record(file) for file in files],
        "metadata": preview_metadata,
    })


async def _refresh_directory_preview_pointer(directory: Directory) -> dict:
    """Read the tiny archive pointer from PostgreSQL so backfill/worker processes are visible."""
    if directory.id is None:
        return dict(directory.metadata or {})

    def read_pointer():
        with POOL.connection() as connection:
            row = connection.execute(
                """
                SELECT metadata
                FROM public.directories
                WHERE id = %s AND username = %s AND deleted_at IS NULL;
                """,
                (directory.id, directory.username),
            ).fetchone()
            connection.commit()
            return dict(row["metadata"] or {}) if row is not None else None

    metadata = await to_thread(read_pointer)
    if metadata is not None:
        directory.metadata = metadata
        await MemoryManager.set(f"user:{directory.username}:directories", directory)
    return metadata or {}


def _set_directory_favorite(username: str, did: int, favorite: bool):
    with POOL.connection() as connection:
        row = connection.execute(
            """
            UPDATE public.directories
            SET tags = CASE WHEN %s
                THEN CASE
                    WHEN COALESCE(tags, '[]'::jsonb) @> '["favorite"]'::jsonb THEN tags
                    ELSE COALESCE(tags, '[]'::jsonb) || '["favorite"]'::jsonb
                END
                ELSE NULLIF((
                    SELECT jsonb_agg(to_jsonb(item.tag) ORDER BY item.ordinal)
                    FROM jsonb_array_elements_text(COALESCE(tags, '[]'::jsonb))
                        WITH ORDINALITY AS item(tag, ordinal)
                    WHERE lower(item.tag) <> 'favorite'
                ), '[]'::jsonb)
            END
            WHERE id = %s AND username = %s
            RETURNING COALESCE(tags @> '["favorite"]'::jsonb, FALSE) AS favorite,
                      COALESCE(tags, '[]'::jsonb) AS tags
            """,
            (favorite, did, username),
        ).fetchone()
        connection.commit()
        return row


@router.patch("/directory/{did}/activity")
async def update_directory_activity(
    did: int,
    payload: DirectoryActivityUpdate,
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    directory = await Directory.get(user.username, did=did)
    if directory is None or directory.username != user.username:
        raise HTTPException(status_code=404, detail="Folder not found")
    row = await to_thread(_set_directory_favorite, user.username, did, payload.favorite)
    if row is None:
        raise HTTPException(status_code=404, detail="Folder not found")
    directory.favorite = bool(row["favorite"])
    directory.tags = list(row["tags"] or [])
    await MemoryManager.set(f"user:{user.username}:directories", directory)
    return {"id": did, "favorite": directory.favorite, "tags": directory.tags}


@router.get("/trash")
async def get_trash(user: User = Depends(get_current_user)) -> JSONResponse:
    """Return cached trashed directories and files without performing a database purge."""

    directories = await Directory.get_all(user.username, trash=True)
    files = await File.get_all(user.username, trash=True)
    return JSONResponse([
        [item.model_dump(mode="json") for item in directories],
        [_file_record(file) for file in files],
    ])


@router.get("/tree")
async def get_file_tree(
        refresh: bool = Query(False, description="Explicitly rebuild this user's metadata cache from PostgreSQL"),
        username: str = Depends(get_current_username),
) -> JSONResponse:
    """Return a shallow Home listing by default, or the complete tree on explicit refresh.

    Ordinary reads return Home, its immediate active child directories, and trash
    records from process-local metadata. Nested active listings are fetched only
    when opened. A valid durable session can recover a missing cache after restart;
    explicit refresh rebuilds and returns the complete account tree from PostgreSQL.
    """

    if refresh:
        refreshed_user = await User.get_from_database(username)
        if refreshed_user is None:
            raise HTTPException(status_code=404, detail="User not found while refreshing account metadata")
        user = refreshed_user
        await MemoryManager.set(f"user:{username}", user)
        # Expired trash is removed only during an explicit metadata refresh or login.
        await File.purge_expired(username)
    else:
        user = await get_authenticated_cached_user(username)

    directory_records, file_records = await MemoryManager.get_tree_records(user.username)
    directory_path_by_id = {
        int(directory["id"]): str(directory["path"])
        for directory in directory_records
        if directory.get("id") is not None
    }
    for file in file_records:
        file["directory"] = directory_path_by_id.get(int(file.get("directory_id") or 0), "")

    # Ordinary dashboard bootstrap is intentionally shallow: Home plus its
    favorite_directories = [
        directory for directory in directory_records
        if not directory.get("is_deleted")
        and str(directory.get("path") or "") != "/home"
        and bool(directory.get("favorite"))
    ]
    favorite_files = [
        file for file in file_records
        if not file.get("is_deleted")
        and file.get("name") not in {".clipboard.json", ".__folder__"}
        and bool(file.get("favorite"))
    ]

    # immediate active children provide the metadata needed for lazy navigation.
    # Keep the complete metadata in MemoryManager, but do not serialize every
    # active descendant to the browser after login/reload. Explicit refreshes
    # still return the complete PostgreSQL-rebuilt tree.
    storage_used_bytes = sum(max(0, int(file.get("size") or 0)) for file in file_records)
    if not refresh:
        home_directory = next(
            (directory for directory in directory_records if str(directory.get("path")) == "/home" and not directory.get("is_deleted")),
            None,
        )
        if home_directory is not None:
            home_id = int(home_directory["id"])
            deleted_directory_ids = {
                int(directory["id"])
                for directory in directory_records
                if directory.get("is_deleted") and directory.get("id") is not None
            }
            directory_records = [
                directory
                for directory in directory_records
                if directory.get("is_deleted")
                or str(directory.get("path")) == "/home"
                or (
                    not directory.get("is_deleted")
                    and Path(str(directory.get("path") or "")).parent == Path("/home")
                )
            ]
            file_records = [
                file
                for file in file_records
                if int(file.get("directory_id") or 0) == home_id
                or bool(file.get("is_deleted"))
                or int(file.get("directory_id") or 0) in deleted_directory_ids
            ]

    return JSONResponse(
        {
            "directories": directory_records,
            "files": file_records,
            "favorite_directories": favorite_directories,
            "favorite_files": favorite_files,
            "statistics": user.statistics,
            "storage_used_bytes": storage_used_bytes,
        },
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


def _clean_name(name: str, entity: str) -> str:
    """Validate a single file/folder name shared by rename operations."""

    clean_name: str = perform_validation(name.strip(), "file_name")

    if not clean_name or clean_name in {".", ".."} or "/" in clean_name or "\\" in clean_name:
        raise HTTPException(status_code=422, detail=f"Invalid {entity} name")

    return clean_name


async def _update_file_fields(file: File, *, name: str | None = None, directory_id: int | None = None, refresh_metadata: bool = True) -> None:
    """Persist supported file changes for both rename and move operations."""

    if name is not None:
        file.name = name

    if directory_id is not None:
        file.directory_id = directory_id

    await file.update(include_links=False, refresh_metadata=refresh_metadata)


def _rewrite_directory_tree_path_sync(username: str, directory_id: int, new_path: Path) -> None:
    """Move or rename a directory subtree and adjust only its external parents atomically."""

    with POOL.connection() as connection:
        try:
            connection.execute(
                "SELECT public.storelimitless_move_directory_tree(%s, %s, %s);",
                (username, directory_id, str(new_path)),
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise


async def _rewrite_directory_tree_path(user: User, directory: Directory, new_path: Path) -> None:
    """Delegate the whole path rewrite and parent counter changes to one PostgreSQL transaction."""

    if directory.id is None:
        raise ValueError("Directory has no ID")
    # The database RPC is idempotent: calling it again after a committed
    # request returns without changing counters, even if the client retried.
    await to_thread(_rewrite_directory_tree_path_sync, user.username, directory.id, new_path)
    directory.path = new_path
    MemoryManager.mark_metadata_dirty(user.username)


@router.patch("/file/{fid}/rename")
async def rename_file(fid: int, name: str = Query(..., min_length=1, max_length=255), user: User = Depends(get_current_user)) -> JSONResponse:
    """Rename a file owned by the authenticated user."""

    file: File | None = await File.get(user.username, fid=fid, load_links=False)

    if file is None or file.username != user.username:
        raise HTTPException(status_code=404, detail="File not found")

    clean_name: str = _clean_name(name, "file")

    if clean_name != file.name:
        same_directory_files: list[File] = await File.get_all(user.username, directory_id=file.directory_id)

        if any(candidate.id != file.id and candidate.name == clean_name for candidate in same_directory_files):
            raise HTTPException(status_code=409, detail="A file with that name already exists in this directory")

        old_name: str = file.name
        parent_directory_id = int(file.directory_id)
        await _update_file_fields(file, name=clean_name)
        try:
            await _refresh_directory_archives(user.username, {parent_directory_id})
        except Exception as error:
            write_log("WARNING", Database, "DIRECTORY PREVIEW", user.username,
                      f"Rename preview refresh deferred for file_id={fid}: {type(error).__name__}")
        write_log("INFO", Database, "FILESYSTEM", user.username, f"Renamed file id={fid} old_name={old_name!r} new_name={clean_name!r}")

    return JSONResponse({"message": "File renamed successfully", "id": fid, "name": file.name})


@router.patch("/directory/{did}/rename")
async def rename_directory(did: int, name: str = Query(..., min_length=1, max_length=255), user: User = Depends(get_current_user), ) -> JSONResponse:
    """Rename a directory using the shared path-rewrite helper."""

    directory: Directory | None = await Directory.get(user.username, did=did)

    if directory is None or directory.username != user.username:
        raise HTTPException(status_code=404, detail="Directory not found")

    old_path: Path = Path(directory.path)

    if old_path == Path("/home"):
        raise HTTPException(status_code=400, detail="The home directory cannot be renamed")

    clean_name: str = _clean_name(name, "directory")
    new_path: Path = old_path.with_name(clean_name)

    if new_path == old_path:
        return JSONResponse({
            "message": "Directory name unchanged",
            "id": did,
            "name": clean_name,
            "path": str(old_path),
        })

    existing: Directory | None = await Directory.get(user.username, path=new_path)

    if existing is not None and existing.id != did:
        raise HTTPException(status_code=409, detail="A folder with that name already exists")

    await _rewrite_directory_tree_path(user, directory, new_path)
    write_log("INFO", Database, "FILESYSTEM", user.username, f"Renamed directory id={did} old_path={old_path} new_path={new_path}")
    return JSONResponse({
        "message": "Directory renamed successfully",
        "id": did,
        "name": clean_name,
        "path": str(new_path),
    })


async def _resolve_move_destination(user: User, directory_path: str) -> Directory:
    """Find an existing destination directory owned by the authenticated user."""

    destination: Directory | None = await Directory.get(user.username, path=Path(directory_path))

    if destination is None or destination.username != user.username:
        raise HTTPException(status_code=404, detail="Destination directory not found")

    return destination


async def _move_file_to_directory(user: User, fid: int, destination: Directory, *, refresh_metadata: bool = True) -> dict[str, object]:
    """Move one owned file to a destination, shared by single and bulk routes."""

    file: File | None = await File.get(user.username, fid=fid, load_links=False)

    if file is None or file.username != user.username:
        raise HTTPException(status_code=404, detail="File not found")

    if file.directory_id == destination.id:
        return {
            "status": "unchanged", "type": "file", "id": fid, "name": file.name,
            "message": "File is already in that directory", "directory": str(destination.path),
        }

    destination_files: list[File] = await File.get_all(user.username, directory_id=destination.id)
    reserved_names = {
        candidate.name
        for candidate in destination_files
        if candidate.id != file.id
    }

    # File records have stable IDs, so equal filenames from different source
    # folders can coexist in search and in a multi-select drag. When they land
    # in the same destination, preserve every file by applying the same
    # numbered-suffix convention used by File.save().
    final_name = file.name
    if final_name in reserved_names:
        original_path = Path(file.name)
        stem, extension = original_path.stem, original_path.suffix
        suffix = 1
        final_name = f"{stem}({suffix}){extension}"
        while final_name in reserved_names:
            suffix += 1
            final_name = f"{stem}({suffix}){extension}"

    source_directory_id = int(file.directory_id)
    await _update_file_fields(file, name=final_name, directory_id=destination.id, refresh_metadata=refresh_metadata)
    if refresh_metadata:
        try:
            refreshed = await _refresh_directory_archives(
                user.username, {source_directory_id, int(destination.id)}
            )
            if len(refreshed) != len({source_directory_id, int(destination.id)}):
                raise RuntimeError("One or more affected directories could not be refreshed")
        except Exception as error:
            write_log(
                "ERROR", Database, "DIRECTORY PREVIEW", user.username,
                f"Move committed but both directory archive refreshes are pending for file_id={fid}: "
                f"{type(error).__name__}: {str(error)[:180]}",
            )
            # The database trigger already marked both parents stale. Keep this
            # visible to clients instead of pretending both ZIPs were updated.
    return {
        "status": "moved", "type": "file", "id": fid, "name": file.name,
        "message": "File moved successfully", "directory_id": destination.id,
        "directory": str(destination.path),
    }


async def _move_directory_to_destination(user: User, did: int, destination: Directory) -> dict[str, object]:
    """Move one owned directory, preserving descendant paths."""
    source: Directory | None = await Directory.get(user.username, did=did)

    if source is None or source.username != user.username:
        raise HTTPException(status_code=404, detail="Directory not found")

    old_path: Path = Path(source.path)

    if old_path == Path("/home"):
        raise HTTPException(status_code=400, detail="The home directory cannot be moved")

    destination_path: Path = Path(destination.path)

    try:
        destination_path.relative_to(old_path)

    except ValueError:
        pass

    else:
        raise HTTPException(status_code=400, detail="A folder cannot be moved into itself or one of its descendants")

    new_path: Path = destination_path / old_path.name

    if new_path == old_path:
        return {
            "status": "unchanged", "type": "folder", "id": did, "name": old_path.name,
            "message": "Directory is already in that location", "path": str(old_path),
        }

    existing: Directory | None = await Directory.get(user.username, path=new_path)

    if existing is not None and existing.id != did:
        raise HTTPException(status_code=409, detail=f'A folder named "{new_path.name}" already exists in the destination')

    await _rewrite_directory_tree_path(user, source, new_path)
    return {
        "status": "moved", "type": "folder", "id": did, "name": new_path.name,
        "message": "Directory moved successfully", "path": str(new_path),
    }


@router.patch("/file/{fid}/move")
async def move_file(fid: int, directory: str = Query(..., min_length=1), user: User = Depends(get_current_user)) -> JSONResponse:
    """Move a file to an existing destination directory."""

    destination: Directory = await _resolve_move_destination(user, directory)
    result: dict[str, object] = await _move_file_to_directory(user, fid, destination)
    write_log("INFO", Database, "FILESYSTEM", user.username, f"Moved file id={fid} destination={destination.path} status={result.get('status', 'moved')}")
    return JSONResponse(result)


@router.patch("/directory/{did}/move")
async def move_directory(did: int, directory: str = Query(..., min_length=1), user: User = Depends(get_current_user)) -> JSONResponse:
    """Move a directory and preserve the paths of its descendants."""

    destination: Directory = await _resolve_move_destination(user, directory)
    result: dict[str, object] = await _move_directory_to_destination(user, did, destination)
    write_log("INFO", Database, "FILESYSTEM", user.username, f"Moved directory id={did} destination={destination.path} status={result.get('status', 'moved')}")
    return JSONResponse(result)


@router.patch("/move")
async def move_items(directory: str = Body(...), items: list[dict[str, object]] = Body(...), user: User = Depends(get_current_user)) -> JSONResponse:
    """Move files and folders using decomposed request-body arguments."""

    if not items:
        raise HTTPException(status_code=422, detail="Select at least one file or folder to move")

    validated_items: list[tuple[str, int]] = []

    for item in items:
        item_type: object = item.get("type")
        item_id: object = item.get("id")

        if not isinstance(item_type, str) or item_type not in {"file", "folder"}:
            raise HTTPException(status_code=422, detail="Each item must have type 'file' or 'folder'")

        if isinstance(item_id, bool) or not isinstance(item_id, (int, str)):
            raise HTTPException(status_code=422, detail="Each item must have an integer id")

        try:
            parsed_id: int = int(item_id)

        except ValueError as error:
            raise HTTPException(status_code=422, detail="Each item must have an integer id") from error

        validated_items.append((item_type, parsed_id))

    destination: Directory = await _resolve_move_destination(user, directory)
    moved: list[dict[str, object]] = []
    unchanged: list[dict[str, object]] = []
    failed: list[dict[str, object]] = []
    affected_directory_ids: set[int] = set()
    seen: set[tuple[str, int]] = set()

    for item_type, item_id in validated_items:
        identity: tuple[str, int] = (cast("str", item_type), cast("int", item_id))

        if identity in seen:
            continue

        seen.add(identity)

        try:
            if item_type == "file":
                existing_file = await File.get(user.username, fid=cast("int", item_id), load_links=False)
                if existing_file is None or existing_file.username != user.username:
                    raise HTTPException(status_code=404, detail="File not found")
                source_directory_id = int(existing_file.directory_id)
                result = await _move_file_to_directory(
                    user, cast("int", item_id), destination, refresh_metadata=False
                )
                if result.get("status") != "unchanged":
                    affected_directory_ids.add(source_directory_id)
                    affected_directory_ids.add(int(destination.id))
            else:
                result = await _move_directory_to_destination(user, cast("int", item_id), destination)

            if result.get("status") == "unchanged":
                unchanged.append(result)

            else:
                moved.append(result)

        except HTTPException as error:
            failed.append({
                "type": item_type,
                "id": item_id,
                "error": error.detail,
                "status_code": error.status_code,
            })

    if affected_directory_ids:
        MemoryManager.mark_metadata_dirty(user.username)
        try:
            refreshed = await _refresh_directory_archives(user.username, affected_directory_ids)
            missing = affected_directory_ids.difference(refreshed)
            if missing:
                raise RuntimeError(f"Directory archive refresh incomplete: {sorted(missing)}")
        except Exception as error:
            write_log(
                "ERROR", Database, "DIRECTORY PREVIEW", user.username,
                f"Bulk move committed but archive refresh remains pending for directories="
                f"{sorted(affected_directory_ids)}: {type(error).__name__}: {str(error)[:180]}",
            )

    write_log(
        "INFO" if not failed else "WARNING",
        Database,
        "FILESYSTEM",
        user.username,
        f"Bulk move destination={destination.path} requested={len(validated_items)} moved={len(moved)} "
        f"unchanged={len(unchanged)} failed={len(failed)}",
    )
    return JSONResponse({
        "message": "Bulk move completed",
        "destination": str(destination.path),
        "moved": moved,
        "unchanged": unchanged,
        "failed": failed,
    })


@router.delete("/file/{fid}")
async def file_delete(fid: int, user: User = Depends(get_current_user)) -> JSONResponse:
    """Move an owned file to the user’s trash."""

    file: File | None = await File.get(user.username, fid=fid, load_links=False)

    if file is None:
        raise HTTPException(status_code=404, detail="File not found")

    if file.username != user.username:
        raise HTTPException(status_code=403, detail="Access denied")

    parent_directory_id = int(file.directory_id)
    await file.move_to_trash()
    try:
        await _refresh_directory_archives(user.username, {parent_directory_id})
    except Exception as error:
        write_log("WARNING", Database, "DIRECTORY PREVIEW", user.username,
                  f"Trash preview refresh deferred for file_id={fid}: {type(error).__name__}")
    write_log("INFO", Database, "FILESYSTEM", user.username, f"Moved file to trash id={fid} name={file.name!r}")
    return JSONResponse({"message": "File moved to trash"})


@router.delete("/directory/{did}")
async def directory_delete(did: int, user: User = Depends(get_current_user)) -> JSONResponse:
    """Move an owned directory to the user’s trash."""

    directory: Directory | None = await Directory.get(user.username, did=did)

    if directory is None:
        raise HTTPException(status_code=404, detail="Directory not found")

    if directory.username != user.username:
        raise HTTPException(status_code=403, detail="Access denied")
    if Path(directory.path) == Path("/home"):
        raise HTTPException(status_code=400, detail="The Home directory cannot be deleted")

    await directory.move_to_trash()
    write_log("INFO", Database, "FILESYSTEM", user.username, f"Moved directory to trash id={did} path={directory.path}")
    return JSONResponse({"message": "Directory moved to trash"})


@router.delete("/trash/file/{fid}")
async def permanently_delete(fid: int, user: User = Depends(get_current_user)) -> JSONResponse:
    """Permanently delete a file already in the user’s trash."""

    file: File | None = await File.get(user.username, fid=fid, trash=True, load_links=False)

    if file is None or file.username != user.username:
        raise HTTPException(status_code=404, detail="File not found")

    await file.delete()
    write_log("INFO", Database, "FILESYSTEM", user.username, f"Permanently deleted file id={fid} name={file.name!r} bytes={file.size}")
    return JSONResponse({"message": "Permanently deleted"})


async def _permanently_delete_directory_tree(user: User, directory: Directory) -> None:
    """Permanently delete the selected trashed directory and its full subtree atomically."""

    if directory.id is None:
        raise ValueError("Directory has no ID")
    await directory.delete()


@router.delete("/trash/directory/{did}")
async def permanently_delete_directory(did: int, user: User = Depends(get_current_user)) -> JSONResponse:
    """Delete a trashed directory and recursively delete its contents."""

    directory: Directory | None = await Directory.get(user.username, did=did, trash=True)

    if directory is None or directory.username != user.username:
        raise HTTPException(status_code=404, detail="Directory not found")

    await _permanently_delete_directory_tree(user, directory)
    write_log("INFO", Database, "FILESYSTEM", user.username, f"Permanently deleted directory tree id={did} path={directory.path}")
    return JSONResponse({"message": "Permanently deleted"})


@router.post("/trash/file/{fid}/restore")
async def restore_file(fid: int, user: User = Depends(get_current_user)) -> JSONResponse:
    """Restore a file from the user’s trash."""

    file: File | None = await File.get(user.username, fid=fid, trash=True, load_links=False)

    if file is None or file.username != user.username:
        raise HTTPException(status_code=404, detail="File not found")

    parent_directory_id = int(file.directory_id)
    await file.restore()
    try:
        await _refresh_directory_archives(user.username, {parent_directory_id})
    except Exception as error:
        write_log("WARNING", Database, "DIRECTORY PREVIEW", user.username,
                  f"Restore preview refresh deferred for file_id={fid}: {type(error).__name__}")
    write_log("INFO", Database, "FILESYSTEM", user.username, f"Restored file id={fid} name={file.name!r}")
    return JSONResponse({"message": "Restored"})


@router.post("/trash/directory/{did}/restore")
async def restore_directory(did: int, user: User = Depends(get_current_user)) -> JSONResponse:
    """Restore a directory from the user’s trash."""

    directory: Directory | None = await Directory.get(user.username, did=did, trash=True)

    if directory is None or directory.username != user.username:
        raise HTTPException(status_code=404, detail="Directory not found")

    await directory.restore()
    write_log("INFO", Database, "FILESYSTEM", user.username, f"Restored directory id={did} path={directory.path}")
    return JSONResponse({"message": "Restored"})


@router.get("/file/{fid}/metadata")
async def get_file_metadata(fid: int, user: User = Depends(get_current_user)) -> dict[str, object]:
    """Return minimal metadata for an owned file opened directly by its ID."""

    file: File | None = await File.get(user.username, fid=fid, load_links=False)

    if file is None:
        raise HTTPException(status_code=404, detail="File not found")

    if file.username != user.username:
        raise HTTPException(status_code=403, detail="Access denied")

    directory = await Directory.get(user.username, did=file.directory_id)
    if directory is not None:
        await _refresh_directory_preview_pointer(directory)
    from core.directory_metadata import get_directory_file_metadata
    preview_record = await get_directory_file_metadata(directory, fid)

    return {
        "id": fid,
        "name": file.name,
        "type": file.type,
        "size": max(0, int(file.size or 0)),
        "description": file.description,
        "video_metadata": preview_record.get("video_metadata") if preview_record else None,
        "preview": preview_record,
    }



@router.put("/file/{fid}/content")
async def replace_text_file_content(
        fid: int,
        request: Request,
        user: User = Depends(get_current_user),
) -> JSONResponse:
    """Upload edited text as fresh provider chunks and replace the existing file record's links."""

    file: File | None = await File.get(user.username, fid=fid)
    if file is None or file.username != user.username:
        raise HTTPException(status_code=404, detail="File not found")

    filename = Path(file.name).name
    extension = filename.rsplit(".", 1)[-1].casefold()
    if extension not in EDITABLE_TEXT_EXTENSIONS:
        raise HTTPException(status_code=415, detail="Editing is supported only for text and source-code files")

    content_length = request.headers.get("content-length")
    if content_length:
        try:
            declared_size = int(content_length)
        except ValueError as error:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header") from error
        if declared_size < 0:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header")
        if declared_size > MAX_EDITABLE_TEXT_SIZE:
            raise HTTPException(status_code=413, detail="Edited text files are limited to 5 MB")

    file_path = TRANSFER_PATH / user.username / "text-edits" / uuid4().hex / filename
    ticket = await enqueue_ingestion_upload(filename, user.username,
                                            size=MAX_EDITABLE_TEXT_SIZE, root=file_path.parent)
    async with ingestion_upload_slot(ticket):
        file_path.parent.mkdir(parents=True, exist_ok=True)
        total_size = 0
        previous_links = list(file.links)
        previous_size = file.size
        previous_modified_at = file.modified_at

        try:
            async with aiofiles.open(file_path, "wb") as output:
                async for chunk in request.stream():
                    total_size += len(chunk)
                    if total_size > MAX_EDITABLE_TEXT_SIZE:
                        raise HTTPException(status_code=413, detail="Edited text files are limited to 5 MB")
                    guard_disk_space(len(chunk))
                    await output.write(chunk)

            # Upload brand-new storage chunks but keep this file's database identity.
            # The old links remain in PostgreSQL until every new chunk is uploaded.
            file.links = []
            async with aclosing(file_upload(
                    file,
                    file_path,
                    intermediate=True,
                    queue_slot_held=True,
            )) as upload_stream:
                async for _ in upload_stream:
                    pass

            file.modified_at = datetime.now(timezone.utc)
            await file.update(source_path=file_path)
            try:
                from core.directory_metadata import refresh_directory_archive
                await refresh_directory_archive(file, file_path)
            except Exception as metadata_error:
                write_log(
                    "WARNING", Database, "DIRECTORY PREVIEW", user.username,
                    f"Edited-file preview generation deferred for file_id={file.id}: {type(metadata_error).__name__}",
                )
            write_log(
                "INFO",
                Database,
                "EDIT FILE",
                user.username,
                f"Saved edited file id={fid} name={file.name!r} size={file.size} chunks={len(file.links)}",
            )
            return JSONResponse({
                "id": fid,
                "name": file.name,
                "size": file.size,
                "chunks": len(file.links),
                "modified_at": file.modified_at.isoformat(),
            })

        except HTTPException:
            file.links = previous_links
            file.size = previous_size
            file.modified_at = previous_modified_at
            raise
        except Exception as error:
            file.links = previous_links
            file.size = previous_size
            file.modified_at = previous_modified_at
            write_log("ERROR", Database, "EDIT FILE", user.username, f"Failed to save edited file id={fid}: {error}")
            raise HTTPException(status_code=502, detail="The edited file could not be uploaded to storage") from error
        finally:
            file_path.unlink(missing_ok=True)
            try:
                file_path.parent.rmdir()
            except OSError:
                pass


@router.post("/file/{fid}/public-link")
async def create_public_link(fid: int, user: User = Depends(get_current_user)) -> dict[str, str]:
    """Create or reuse a short public share ID for an owned file."""

    file: File | None = await File.get(user.username, fid=fid, load_links=False)

    if file is None:
        raise HTTPException(status_code=404, detail="File not found")

    if file.username != user.username:
        raise HTTPException(status_code=403, detail="Access denied")

    share_id = create_public_share_id(file, user.username)
    legacy_public_token = create_public_stream_token(file=file, username=file.username)

    write_log(
        "INFO",
        Database,
        "PUBLIC LINK",
        user.username,
        f"Created public share link file_id={fid} share_id={share_id} name={file.name!r}",
    )
    # Keep public_token during the transition so older deployed frontends continue
    # to work. New clients should use the opaque share_id and /s/{share_id} route.
    return {"share_id": share_id, "public_token": legacy_public_token}

@router.post("/directory/{did}/public-link")
async def create_public_directory_link(did: int, user: User = Depends(get_current_user)) -> dict[str, str]:
    """Create or reuse a permanent public share ID for an owned active directory."""

    directory: Directory | None = await Directory.get(user.username, did=did)

    if directory is None or directory.username != user.username:
        raise HTTPException(status_code=404, detail="Folder not found")

    share_id = create_public_directory_share_id(directory, user.username)
    write_log(
        "INFO",
        Database,
        "PUBLIC LINK",
        user.username,
        f"Created public folder share link directory_id={did} share_id={share_id} path={directory.path}",
    )
    return {"share_id": share_id}


@router.post("/file/{fid}/private-stream-link")
async def create_private_stream_link(
        fid: int,
        user: User = Depends(get_current_user),
        session_token: str = Depends(OAuth2_scheme),
) -> dict[str, object]:
    """Create a stream URL bound to the current login session, not a public share."""

    file: File | None = await File.get(user.username, fid=fid, load_links=False)
    if file is None or file.username != user.username:
        raise HTTPException(status_code=404, detail="File not found")

    return {
        "public_token": create_session_bound_stream_token(
            file, user.username, session_token, token_type="private-stream",
        ),
        "expires_in": 86400,
    }


@router.post("/file/{fid}/download-link")
async def create_private_download_link(
        fid: int,
        user: User = Depends(get_current_user),
        session_token: str = Depends(OAuth2_scheme),
) -> dict[str, object]:
    """Create a download URL that is revoked when the issuing login session ends."""

    file: File | None = await File.get(user.username, fid=fid, load_links=False)
    if file is None or file.username != user.username:
        raise HTTPException(status_code=404, detail="File not found")

    return {
        "public_token": create_session_bound_stream_token(
            file, user.username, session_token, token_type="private-download",
        ),
        "expires_in": 86400,
    }
