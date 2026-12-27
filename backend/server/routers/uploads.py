"""Upload initiation, chunk reception, and link-based upload endpoints."""

from __future__ import annotations

import json
import errno
from asyncio import CancelledError, Task, create_task, shield, wait_for
from contextlib import aclosing
from datetime import datetime, timezone
from pathlib import Path
from time import time
from typing import cast
from urllib.parse import SplitResult, parse_qs, unquote, urlsplit
from uuid import uuid4

import aiofiles
from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from starlette.requests import ClientDisconnect

from backend.database.models import Directory, File, User
from backend.database.state_store import MemoryManager
from backend.server.jwt_handler import get_current_user
from backend.server.security import resolve_public_share_id, verify_public_stream_token
from backend.server.utils import perform_validation
from core.config import TRANSFER_PATH
from core.storage import Database
from core.transfer import file_upload, link_upload
from core.utils import get_file_mime_type, sanitize_sensitive_urls, write_log
from core.ingestion.sources import preview_torrent_files, is_google_drive_folder_url
from core.ingestion.groups import request_group_cancel, global_transfer_slot
from core.ingestion.http_directory import inspect_http_directory
from core.ingestion.youtube_playlist import is_youtube_playlist, preview_youtube_playlist, parse_playlist_selection
from core.transfers.progress import Progress
from core.ingestion.queue import (is_active_ticket, guard_disk_space, drain_task,
                                  upload_manager)
from core.ingestion.task_models import FileTaskStatus
from core.ingestion.space_estimate import estimate_link_space
from backend.server.services.upload_state import (
    cancel_upload_task,
    cancel_upload_job_state,
    browser_ingress,
    drain_browser_ingress,
    upload_operation_lock,
    upload_worker_active,
    cleanup_upload_artifacts,
    get_upload_batch_metadata,
    get_upload_job_metadata,
    list_user_upload_batches,
    list_user_upload_jobs,
    pending_upload_key,
    record_written_range,
    register_upload_job,
    resolve_upload_job_status,
    run_chunk_upload_job,
    terminal_upload_job_key,
    track_upload_task,
    register_upload_batch,
    reconcile_completed_link_batch,
    update_upload_batch,
    update_upload_batch_item_progress,
    upload_batch_key,
    upload_batch_progress_key,
    touch_upload_activity,
    upload_chunk_progress_key,
    user_upload_batches_key,
    upload_job_key,
    upload_session_key,
    user_upload_jobs_key,
    wait_for_all_chunks,
)

router: APIRouter = APIRouter()
public_router: APIRouter = APIRouter()


from .upload_batches import (
    router as upload_batches_router,
    create_upload_batch,
    append_upload_batch,
    get_upload_batches,
    patch_upload_batch,
    pause_upload_batch,
    cancel_upload_batch,
    cancel_upload_batch_item,
    _cancel_upload_batch_item_locked,
    _ensure_browser_batch_file_tasks,
    _delete_upload_batch,
    _delete_upload_batch_locked,
    dismiss_upload_batch,
    clear_upload_batches,
)
from .upload_links import (
    router as upload_links_router,
    _storelimitless_share_token,
    torrent_preview,
    http_directory_preview,
    youtube_playlist_preview,
    upload_link,
)


@router.post("/file/{fid}/copy")
async def copy_file_to_directory(
    fid: int,
    payload: dict[str, object] = Body(...),
    user: User = Depends(get_current_user),
) -> JSONResponse:
    """Create another file record that references the same Discord-stored chunks."""

    source = await File.get(user.username, fid=fid)
    if source is None or source.username != user.username or source.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Source file not found")

    directory_path = perform_validation(str(payload.get("directory") or "/home"), "directory")
    destination = await Directory.get(user.username, path=Path(directory_path))
    if destination is None or destination.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Destination directory not found")

    copied = File(
        directory_id=cast("int", destination.id),
        name=source.name,
        type=source.type,
        size=source.size,
        modified_at=datetime.now(timezone.utc),
        deleted_at=None,
        description=source.description,
        links=list(source.links),
        username=user.username,
    )
    await copied.save()
    try:
        from core.directory_metadata import schedule_directory_archive_refresh
        await schedule_directory_archive_refresh(copied)
    except Exception as error:
        write_log(
            "WARNING", Database, "DIRECTORY PREVIEW", user.username,
            f"Copy preview refresh deferred for file_id={copied.id}: {type(error).__name__}",
        )
    return JSONResponse({"mode": "metadata", "file_id": copied.id, "name": copied.name})


@router.post("/upload")
async def upload_file(
        directory: str = Header(..., alias="X-Directory"),
        file_name: str = Header(..., alias="X-File-Name"),
        file_size: int = Header(0, alias="X-File-Size", ge=0),
        batch_id: str = Header("", alias="X-Upload-Batch-Id"),
        user: User = Depends(get_current_user)
) -> JSONResponse:
    """Create an upload job and store its initial metadata in MemoryManager."""

    file_name = perform_validation(file_name, "file_name")

    batch: dict[str, object] | None = None
    active_item_index = 0
    if batch_id:
        batch = await get_upload_batch_metadata(batch_id)

        if batch is None or batch.get("username") != user.username:
            raise HTTPException(status_code=404, detail="Upload task not found")

        if batch.get("cancelled") or batch.get("status") in {"cancelled", "completed", "error"}:
            raise HTTPException(status_code=409, detail="Upload task is no longer active")
        try:
            active_item_index = int(batch.get("current_index") or 0)
        except (TypeError, ValueError):
            active_item_index = 0
        batch_items = batch.get("items")
        if isinstance(batch_items, list) and 0 <= active_item_index < len(batch_items):
            active_item = batch_items[active_item_index]
            if isinstance(active_item, dict) and active_item.get("status") in {"cancelled", "completed", "error", "skipped"}:
                raise HTTPException(status_code=409, detail="This upload queue item is already terminal")

    directory_obj: Directory | None = await Directory.get(user.username, path=Path(directory))

    if directory_obj is None:
        raise HTTPException(status_code=404, detail="Directory not found")

    parent_job_id = ""
    if batch_id:
        batch_items_raw = batch.get("items") if batch else []
        batch_items = [
            dict(item) if isinstance(item, dict) else {"name": str(item), "size": 0, "directory": str(directory_obj.path)}
            for item in batch_items_raw
        ] if isinstance(batch_items_raw, list) else []
        parent = await _ensure_browser_batch_file_tasks(
            batch_id, user.username, str((batch or {}).get("name") or "Browser upload batch"),
            str(directory_obj.path), batch_items,
        )
        if len(parent.task_ids) <= active_item_index:
            raise HTTPException(status_code=409, detail="The selected browser file has no registered upload task")
        job_id = parent.task_ids[active_item_index]
        parent_job_id = batch_id
    else:
        job_id = str(uuid4())
    file_path: Path = TRANSFER_PATH / user.username / job_id / file_name
    file: File = File(
        directory_id=cast("int", directory_obj.id),
        name=file_name,
        type=get_file_mime_type(file_name),
        size=0,
        modified_at=datetime.now(timezone.utc),
        links=[],
        username=user.username
    )
    await MemoryManager.set_json(
        pending_upload_key(job_id),
        {"file": file.model_dump(mode="json"), "file_path": str(file_path), "username": user.username},
    )
    await MemoryManager.set(job_id, Progress(file_name, "Queued · waiting for transfer slot", 0))
    await register_upload_job(
        job_id,
        username=user.username,
        name=file_name,
        kind="file",
        directory=str(directory_obj.path),
        total=file_size,
        batch_id=batch_id,
    )
    if batch_id:
        latest_batch = await get_upload_batch_metadata(batch_id)
        if latest_batch is None or latest_batch.get("username") != user.username:
            await cancel_upload_job_state(job_id, user.username)
            raise HTTPException(status_code=409, detail="Upload queue is no longer available")
        try:
            registered_item_index = int(latest_batch.get("current_index") or 0)
        except (TypeError, ValueError):
            registered_item_index = 0
        latest_items = latest_batch.get("items")
        if isinstance(latest_items, list) and 0 <= registered_item_index < len(latest_items):
            registered_item = latest_items[registered_item_index]
            if isinstance(registered_item, dict) and registered_item.get("status") in {"cancelled", "completed", "error", "skipped"}:
                await cancel_upload_job_state(job_id, user.username)
                raise HTTPException(status_code=409, detail="This upload queue item was cancelled before it started")

    write_log(
        "INFO",
        Database,
        "UPLOAD JOB",
        user.username,
        f"Registered browser upload job_id={job_id} name={file_name!r} "
        f"directory={directory_obj.path} expected_bytes={file_size} batch_id={batch_id or '-'}",
    )
    if batch_id:
        latest_batch = await get_upload_batch_metadata(batch_id)

        if latest_batch is None or latest_batch.get("username") != user.username or latest_batch.get("cancelled") or latest_batch.get("status") in {
            "cancelled", "completed", "error"}:
            await cleanup_upload_artifacts(job_id)
            await MemoryManager.remove_members(user_upload_jobs_key(user.username), job_id)
            await MemoryManager.delete_key(upload_job_key(job_id))
            await MemoryManager.delete(job_id, "Progress")
            raise HTTPException(status_code=409, detail="Upload task was cancelled or removed")

    try:
        managed_task = upload_manager.get_file_task(job_id)
        if managed_task is None:
            await upload_manager.register_file_task(
                task_id=job_id, parent_source_job_id=parent_job_id,
                username=user.username, source_type="browser",
                original_filename=file_name, destination_directory=str(directory_obj.path),
                estimated_size=file_size, peak_staging_requirement=file_size,
                root=file_path.parent,
                source_metadata={"batch_id": batch_id, "upload_kind": "browser",
                                 "batch_item_index": active_item_index},
            )
        elif (
            managed_task.status == FileTaskStatus.PENDING
            and not upload_manager.has_file_task_ticket(job_id)
        ):
            # Browser batches pre-register and enqueue every child before the
            # browser starts streaming chunks. PENDING is therefore not proof
            # that the task lacks a queue ticket. Reuse that ticket instead of
            # trying to enqueue the same task a second time.
            await upload_manager.enqueue_file_task(
                job_id, estimated_size=file_size,
                peak_staging_requirement=file_size, root=file_path.parent,
            )
        elif managed_task.status in {FileTaskStatus.FAILED, FileTaskStatus.CANCELLED, FileTaskStatus.SKIPPED, FileTaskStatus.COMPLETED}:
            raise HTTPException(status_code=409, detail="This browser file task is already terminal")
        elif managed_task.status == FileTaskStatus.WAITING_FOR_DISK_CAPACITY and managed_task.estimated_size != file_size:
            await upload_manager.resize_waiting_file_task(
                job_id, estimated_size=file_size,
                peak_staging_requirement=file_size, root=file_path.parent,
            )
        elif managed_task.status in {
            FileTaskStatus.ADMITTED, FileTaskStatus.DOWNLOADING,
            FileTaskStatus.PROCESSING, FileTaskStatus.UPLOADING,
        }:
            raise HTTPException(status_code=409, detail="This browser file task is already running")
    except Exception as error:
        managed_task = upload_manager.get_file_task(job_id)
        if managed_task and managed_task.status in {
            FileTaskStatus.PENDING, FileTaskStatus.WAITING_FOR_DISK_CAPACITY,
        }:
            await upload_manager.fail_file_task(
                job_id, error=str(error), error_type=type(error).__name__,
                message="Browser upload could not be admitted",
            )
        await MemoryManager.set(job_id, Progress(file_name, f"Upload failed: {sanitize_sensitive_urls(str(error))[:300]}", 0))
        await cleanup_upload_artifacts(job_id)
        return JSONResponse({"job_id": job_id})

    async def run_browser_job():
        producer = None
        try:
            async with global_transfer_slot(job_id, username=user.username), upload_manager.admit_file_task(job_id) as managed_task:
                latest = await get_upload_job_metadata(job_id)
                if not latest or latest.get("cancelled") or latest.get("failed"):
                    if latest and latest.get("cancelled"):
                        managed_task.transition(FileTaskStatus.CANCELLED, message="Upload cancelled")
                    return
                try:
                    managed_task.transition(FileTaskStatus.DOWNLOADING, message="Receiving browser upload")
                    file_path.parent.mkdir(parents=True, exist_ok=True)
                    file_path.touch(exist_ok=True)
                    new_state = {
                        "file": file.model_dump(mode="json"), "file_path": str(file_path),
                        "username": user.username, "total": file_size, "ranges": [],
                        "contiguous": 0, "received_chunk": False, "last_activity": time(), "started_at": time(),
                    }
                    await MemoryManager.set_json(upload_session_key(job_id), new_state)
                    await MemoryManager.delete_key(pending_upload_key(job_id))
                    initial = Progress(file_name, "Receiving and uploading", file_size)
                    initial.download_active = True
                    initial.download_total = file_size
                    await MemoryManager.set(job_id, initial)
                    producer = create_task(wait_for_all_chunks(job_id, file))
                    await run_chunk_upload_job(job_id, file, file_path, producer)
                    latest = await get_upload_job_metadata(job_id)
                    try:
                        final_progress = cast("Progress", await MemoryManager.get(job_id, "Progress"))
                        final_message = str(final_progress.message or "")
                    except KeyError:
                        final_message = "Upload failed: final status unavailable"
                    final_status = resolve_upload_job_status(final_message, latest or {})
                    if final_status == "completed":
                        managed_task.transition(FileTaskStatus.COMPLETED, message=final_message)
                    elif final_status == "cancelled" or (latest and latest.get("cancelled")):
                        managed_task.transition(FileTaskStatus.CANCELLED, message="Upload cancelled")
                    else:
                        managed_task.transition(
                            FileTaskStatus.FAILED, error=final_message,
                            error_type="BrowserUploadFailed", message=final_message,
                        )
                    managed_task.update_progress(
                        max(0, int(final_progress.transfer or 0)) if "final_progress" in locals() else 0,
                        file_size, final_message,
                    )
                finally:
                    if producer is not None and not producer.done():
                        producer.cancel()
                        from asyncio import gather
                        await gather(producer, return_exceptions=True)
                    await drain_browser_ingress(
                        job_id, cancel=managed_task.status != FileTaskStatus.COMPLETED,
                    )
                    await cleanup_upload_artifacts(job_id)
        except CancelledError:
            latest = await get_upload_job_metadata(job_id)
            if latest and not latest.get("cancelled") and not latest.get("failed"):
                await MemoryManager.set(job_id, Progress(file_name, "Upload failed: disk reservation interrupted", 0))
            raise
        except Exception as error:
            latest = await get_upload_job_metadata(job_id)
            if latest and not latest.get("cancelled"):
                await MemoryManager.set(job_id, Progress(file_name, f"Upload failed: {sanitize_sensitive_urls(str(error))[:300]}", 0))
            managed_task = upload_manager.get_file_task(job_id)
            if managed_task and managed_task.status not in {FileTaskStatus.CANCELLED, FileTaskStatus.COMPLETED, FileTaskStatus.FAILED}:
                managed_task.transition(FileTaskStatus.FAILED, error=str(error), error_type=type(error).__name__)
        finally:
            await cleanup_upload_artifacts(job_id)

    worker = create_task(run_browser_job())
    track_upload_task(worker, job_id)
    return JSONResponse({"job_id": job_id})


router.include_router(upload_batches_router)


@router.get("/upload-jobs")
async def get_upload_jobs(user: User = Depends(get_current_user)) -> JSONResponse:
    """List upload jobs belonging to the authenticated username across all devices."""

    return JSONResponse({"jobs": await list_user_upload_jobs(user.username)})


@router.get("/upload-jobs/{job_id}/status")
async def get_upload_job_status(job_id: str, user: User = Depends(get_current_user),
                                include_received_ranges: bool = Query(False)) -> JSONResponse:
    """Return one job's status, including a short-lived result after tray cleanup."""

    metadata: dict[str, object] | None = await get_upload_job_metadata(job_id)

    if metadata is not None:
        if metadata.get("username") != user.username:
            raise HTTPException(status_code=404, detail="Upload job not found")

        try:
            progress: Progress = cast("Progress", await MemoryManager.get(job_id, "Progress"))

        except KeyError:
            progress = Progress(str(metadata.get("name") or "Upload"), "Upload status unavailable", 0)

        message: str = str(progress.message or "")
        session = await MemoryManager.get_json(upload_session_key(job_id)) if include_received_ranges else None
        received = {}
        if include_received_ranges and isinstance(session, dict):
            received = {
                "received_ranges": session.get("ranges", []),
                "received_all": bool(session.get("received_chunk")) and int(session.get("contiguous", 0)) >= int(session.get("total", 0)),
            }
        return JSONResponse({
            **received,
            "job_id": job_id,
            "name": str(metadata.get("name") or progress.name or "Upload"),
            "status": resolve_upload_job_status(message, metadata),
            "queue_position": (await upload_manager.queue_positions()).get(job_id),
            "browser_ready": bool(await MemoryManager.contains_key(upload_session_key(job_id))),
            "paused": bool(metadata.get("paused")),
            "message": message,
            "transfer": max(0, int(progress.transfer or 0)),
            "total": max(0, int(progress.total or metadata.get("total") or 0)),
            "download_transfer": max(0, int(getattr(progress, "download_transfer", 0) or 0)),
            "download_total": max(0, int(getattr(progress, "download_total", 0) or 0)),
            "download_active": bool(getattr(progress, "download_active", False)),
            "download_speed": max(0.0, float(getattr(progress, "download_speed", 0) or 0)),
            "upload_speed": max(0.0, float(getattr(progress, "upload_speed", 0) or 0)),
            "download_eta": getattr(progress, "download_eta", None),
            "upload_eta": getattr(progress, "upload_eta", None),
            "ingestion_type": str(getattr(progress, "ingestion_type", "") or ""),
            "file_counts": getattr(progress, "file_counts", {}) or {},
            "last_updated_at": max(0.0, float(getattr(progress, "last_updated_at", 0) or 0)),
        })

    terminal: object = await MemoryManager.get_json(terminal_upload_job_key(job_id))

    if not isinstance(terminal, dict) or terminal.get("username") != user.username:
        raise HTTPException(status_code=404, detail="Upload job not found")

    return JSONResponse({
        "job_id": job_id,
        "name": str(terminal.get("name") or "Upload"),
        "status": str(terminal.get("status") or "error"),
        "message": str(terminal.get("message") or "Upload finished"),
    })


@router.delete("/upload-jobs/{job_id}")
async def dismiss_upload_job(job_id: str, user: User = Depends(get_current_user)) -> JSONResponse:
    """Dismiss a terminal upload job from the shared account tray."""

    metadata: dict[str, object] | None = await get_upload_job_metadata(job_id)

    if metadata is None:
        await MemoryManager.remove_members(user_upload_jobs_key(user.username), job_id)
        return JSONResponse({"message": "Upload job dismissed"})

    if metadata.get("username") != user.username:
        raise HTTPException(status_code=404, detail="Upload job not found")

    try:
        current: Progress = cast("Progress", await MemoryManager.get(job_id, "Progress"))

    except KeyError:
        current = Progress(str(metadata.get("name") or "Upload"), "Upload failed", 0)

    current_message: str = str(current.message or "")
    terminal_status: str = resolve_upload_job_status(current_message, metadata)

    if terminal_status == "uploading":
        raise HTTPException(status_code=409, detail="Cancel the upload before dismissing it")
    if upload_worker_active(job_id):
        raise HTTPException(status_code=409, detail="Upload cleanup is still running; try removing it again shortly")

    await MemoryManager.set_json(
        terminal_upload_job_key(job_id),
        {
            "job_id": job_id,
            "username": user.username,
            "name": str(metadata.get("name") or current.name or "Upload"),
            "status": terminal_status,
            "message": current_message,
        }, ttl_seconds=24 * 60 * 60,
    )
    await MemoryManager.remove_members(user_upload_jobs_key(user.username), job_id)
    await MemoryManager.delete_key(upload_job_key(job_id))
    await MemoryManager.delete(job_id, "Progress")
    return JSONResponse({"message": "Upload job dismissed"})


@router.post("/upload-jobs/{job_id}/fail")
async def fail_upload_job(job_id: str, message: str = Body(..., embed=True, max_length=1000), user: User = Depends(get_current_user)) -> JSONResponse:
    """Publish a browser-side file-transfer failure to every device on the account."""

    metadata: dict[str, object] | None = await get_upload_job_metadata(job_id)

    if metadata is None or metadata.get("username") != user.username:
        raise HTTPException(status_code=404, detail="Upload job not found")

    if metadata.get("kind") != "file":
        raise HTTPException(status_code=400, detail="Only browser file uploads can report transfer failures")

    try:
        current: Progress = cast("Progress", await MemoryManager.get(job_id, "Progress"))

    except KeyError:
        raise HTTPException(status_code=404, detail="Upload job not found")

    lowered: str = current.message.lower()

    if metadata.get("cancelled") or lowered.startswith("upload cancelled"):
        return JSONResponse({"job_id": job_id, "status": "cancelled"})

    if "complete" in lowered:
        return JSONResponse({"job_id": job_id, "status": "completed"})

    detail = " ".join(sanitize_sensitive_urls(message).split())[:300] or "Browser file transfer failed"
    metadata["failed"] = True
    metadata["failed_at"] = time()
    await MemoryManager.set_json(upload_job_key(job_id), metadata)
    failure = Progress(str(metadata.get("name") or current.name), f"Upload failed: {detail}", current.total)
    failure.transfer = current.transfer
    await MemoryManager.set(job_id, failure)
    cancel_upload_task(job_id)
    await MemoryManager.delete_key(pending_upload_key(job_id))
    return JSONResponse({"job_id": job_id, "status": "error"})


@router.post("/upload-jobs/{job_id}/cancel")
async def cancel_upload_job(job_id: str, user: User = Depends(get_current_user)) -> JSONResponse:
    """Cancel an upload from any signed-in device and publish the shared terminal status."""

    status = await cancel_upload_job_state(job_id, user.username)
    return JSONResponse({"job_id": job_id, "status": status})


@public_router.put("/upload/{job_id}/chunk")
async def upload_chunk(
        job_id: str,
        request: Request,
        offset: int = Query(..., ge=0),
        total: int = Query(..., ge=0),
        user: User = Depends(get_current_user),
) -> JSONResponse:
    """Write an uploaded byte range and update the MemoryManager range metadata."""

    metadata: dict[str, object] | None = await get_upload_job_metadata(job_id)

    if metadata is None or metadata.get("username") != user.username:
        raise HTTPException(status_code=404, detail="Upload job not found")

    if metadata.get("cancelled"):
        raise HTTPException(status_code=409, detail="Upload was cancelled")

    if metadata.get("failed"):
        raise HTTPException(status_code=409, detail="Upload has already failed")

    if metadata.get("paused"):
        raise HTTPException(status_code=409, detail="Upload is paused")

    # The worker reserves capacity before creating a session. Never accept
    # staging bytes for queued jobs or trust a client-supplied larger total.
    if int(metadata.get("total") or 0) != total:
        raise HTTPException(status_code=409, detail="File size changed during upload")
    async with browser_ingress(job_id):
        return await _receive_upload_chunk(job_id, request, offset, total, user)


async def _receive_upload_chunk(job_id: str, request: Request, offset: int, total: int, user: User) -> JSONResponse:
    session_key: str = upload_session_key(job_id)
    state: object = await MemoryManager.get_json(session_key)
    if not isinstance(state, dict):
        raise HTTPException(status_code=409, detail="Waiting for available server disk space")
    if not await is_active_ticket(job_id):
        raise HTTPException(status_code=409, detail="Upload has no active disk reservation")

    if str(state.get("username", "")) != user.username:
        raise HTTPException(status_code=403, detail="Access denied")

    if int(state.get("total", -1)) != total:
        raise HTTPException(status_code=409, detail="File size changed during upload")

    file_path: Path = Path(str(state.get("file_path", "")))

    if not file_path.is_file():
        file_state: object = state.get("file")
        fallback_name: str = (str(file_state.get("name", "upload")) if isinstance(file_state, dict) else "upload")
        await MemoryManager.delete_key(session_key)
        await MemoryManager.set(job_id, Progress(fallback_name, "Upload failed: temporary file is missing; please restart the upload", 0))
        raise HTTPException(status_code=409, detail="Upload was interrupted and its temporary file is missing. Please restart the upload.")

    if offset > total:
        raise HTTPException(status_code=416, detail="Chunk offset exceeds declared file size")

    position: int = offset
    last_activity_heartbeat: float = 0.0
    last_progress_persist: float = 0.0
    progress_key = upload_chunk_progress_key(job_id)

    async def discard_display_progress() -> None:
        # Display telemetry must never mask the original chunk error.
        try:
            await MemoryManager.remove_fields(progress_key, str(offset))
        except Exception as error:
            if not MemoryManager.is_transient_error(error):
                raise

    async def update_display_progress(position: int) -> None:
        try:
            await MemoryManager.set_field(progress_key, str(offset), str(min(total, position)))
            await MemoryManager.set_expiry(progress_key, 60 * 60)
        except Exception as error:
            if not MemoryManager.is_transient_error(error):
                raise

    async def note_activity(timestamp: float | None = None) -> None:
        try:
            await touch_upload_activity(job_id, timestamp)
        except Exception as error:
            if not MemoryManager.is_transient_error(error):
                raise

    try:
        # Track authenticated body activity for diagnostics, not session expiry.
        await note_activity()
        last_activity_heartbeat = time()

        async with aiofiles.open(file_path, "r+b") as buffer:
            await buffer.seek(offset)

            iterator = request.stream().__aiter__()
            while True:
                # Bound a stalled request body while allowing slow continuous uploads.
                try:
                    chunk = await wait_for(anext(iterator, None), timeout=60)
                except TimeoutError as error:
                    raise HTTPException(status_code=408, detail="Chunk body stalled") from error
                if chunk is None:
                    break
                if not chunk:
                    continue

                if position + len(chunk) > total:
                    raise HTTPException(status_code=413, detail="Chunk exceeds declared file size")

                guard_disk_space(len(chunk))
                # Cancellation must stop in-flight ingress, not just its Discord worker.
                latest = await get_upload_job_metadata(job_id)
                if latest and latest.get("paused"):
                    raise HTTPException(status_code=409, detail="Upload is paused")
                if not latest or latest.get("cancelled") or latest.get("failed") or not await is_active_ticket(job_id):
                    raise HTTPException(status_code=409, detail="Upload is no longer accepting bytes")
                writing = create_task(buffer.write(chunk))
                try:
                    await shield(writing)
                except CancelledError:
                    await drain_task(writing)
                    raise
                position += len(chunk)

                current_time = time()
                # Progress is display-only until record_written_range() commits this
                # entire request. Persist partial receive progress at 10 Hz per chunk,
                # matching the active dashboard's 100 ms batch polling interval.
                if current_time - last_progress_persist >= 0.1:
                    await update_display_progress(position)
                    last_progress_persist = current_time

                # Keep an activity timestamp for diagnostics during long requests.
                if current_time - last_activity_heartbeat >= 5:
                    await note_activity(current_time)
                    last_activity_heartbeat = current_time

            # Flush once after the complete HTTP range has arrived. In-flight progress
            # is not consumed by the storage worker; only the committed ranges are.
            flushing = create_task(buffer.flush())
            try:
                await shield(flushing)
            except CancelledError:
                await drain_task(flushing)
                raise
    except CancelledError:
        await discard_display_progress()
        raise
    except ClientDisconnect:
        # Pause aborts in-flight XHRs. Drop their temporary display progress so a
        # partial request is not mistaken for bytes that will remain after resume.
        await discard_display_progress()
        latest_metadata = await get_upload_job_metadata(job_id)
        detail = "Upload is paused." if latest_metadata and latest_metadata.get("paused") else "Chunk transfer was interrupted."
        return JSONResponse({"job_id": job_id, "detail": detail, "interrupted": True}, status_code=409)
    except OSError as error:
        await discard_display_progress()
        if error.errno in {errno.ENOSPC, getattr(errno, "EDQUOT", -1)} or "disk safety reserve" in str(error).lower():
            raise HTTPException(status_code=507, detail="Server disk safety limit reached; retry when space is available", headers={"Retry-After": "5"}) from error
        if not await is_active_ticket(job_id):
            raise HTTPException(status_code=409, detail="Upload was cancelled") from error
        raise HTTPException(status_code=409, detail="Server could not write the upload staging file") from error
    except Exception:
        await discard_display_progress()
        raise

    latest_metadata = await get_upload_job_metadata(job_id)

    if latest_metadata is None or latest_metadata.get("username") != user.username:
        await discard_display_progress()
        raise HTTPException(status_code=404, detail="Upload job not found")

    if latest_metadata.get("cancelled"):
        await discard_display_progress()
        raise HTTPException(status_code=409, detail="Upload was cancelled")

    if latest_metadata.get("failed"):
        await discard_display_progress()
        raise HTTPException(status_code=409, detail="Upload has already failed")

    if latest_metadata.get("paused"):
        await discard_display_progress()
        raise HTTPException(status_code=409, detail="Upload is paused")

    contiguous: int = await record_written_range(job_id, offset, position)
    managed_task = upload_manager.get_file_task(job_id)
    if managed_task is not None:
        upload_manager.update_task_progress(job_id, contiguous, total, "Receiving browser upload")
    return JSONResponse({"job_id": job_id, "contiguous": contiguous})


router.include_router(upload_links_router)
