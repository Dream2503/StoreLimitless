"""Independent file workers for grouped imports.

A parent is a UI/lifecycle grouping only, not a disk reservation. Each member
holds its own lease through download, storage commit and staging cleanup.
"""
from __future__ import annotations

from asyncio import CancelledError, Semaphore, Task, create_task, get_running_loop, to_thread
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import uuid4
from weakref import WeakKeyDictionary

from core.config import TRANSFER_PATH
from core.ingestion.queue import upload_manager, drain_task, ReservationSizeChanged
from core.ingestion.task_models import FileTask, FileTaskStatus, TASK_TRANSITIONS, TERMINAL_TASK_STATUSES
from core.utils import sanitize_sensitive_urls


def new_group_id() -> str:
    return uuid4().hex


def member_ticket_id(group_id: str, index: int) -> str:
    # Ticket IDs are also used as directory names, including on Windows.
    return f"{group_id}-member-{index}"


# Metadata probes are not payload transfers. Bound their request fan-out
# independently of the number of admitted downloads.
_probe_limits = WeakKeyDictionary()


async def probe_size(func, *args):
    loop = get_running_loop()
    limit = _probe_limits.setdefault(loop, Semaphore(8))
    async with limit:
        # Keep a metadata request's permit until the thread exits even when
        # the user cancels. It does not write any payload to disk.
        probe = create_task(to_thread(func, *args))
        from asyncio import shield
        try:
            return await shield(probe)
        except CancelledError:
            await drain_task(probe)
            raise


@dataclass
class Member:
    item: dict
    task: Task | None = None
    cancel_status: str | None = None
    cancel_message: str = ""


_members: dict[tuple[str, int], Member] = {}
_members_by_task: dict[Task, Member] = {}
_TERMINAL = {"completed", "error", "failed", "cancelled", "skipped"}


def _finish_cancel(member: Member):
    if member.item.get("status") in _TERMINAL:
        return
    member.item.update(status=member.cancel_status or "error",
                       message=member.cancel_message or "Disk reservation interrupted",
                       download_speed=0, upload_speed=0, download_eta=None, upload_eta=None)


def start_group_member(group_id: str, item: dict, run) -> Task:
    key = (group_id, int(item["file_index"]))
    if key in _members:
        raise RuntimeError("Duplicate group member")
    member = Member(item)
    _members[key] = member

    async def worker():
        try:
            await run()
        except CancelledError:
            _finish_cancel(member)
            raise
        except Exception as error:
            item.update(status="error", message=sanitize_sensitive_urls(str(error))[:250],
                        download_speed=0, upload_speed=0, download_eta=None, upload_eta=None)
        finally:
            if item.get("status") not in _TERMINAL:
                _finish_cancel(member)

    task = create_task(worker(), name=f"import-{group_id}-{key[1]}")
    member.task = task
    _members_by_task[task] = member

    def finished(done):
        if done.cancelled():
            _finish_cancel(member)
        _members.pop(key, None)
        _members_by_task.pop(done, None)
    task.add_done_callback(finished)
    return task


def _cancel(member: Member, status: str, message: str) -> str:
    task = member.task
    if member.item.get("status") in _TERMINAL:
        return str(member.item["status"])
    if task is None or task.done() or member.item.get("_finalizing"):
        return "unavailable"
    member.cancel_status = status
    member.cancel_message = message
    if not getattr(task, "cancelling", lambda: 0)():
        task.cancel()
    return status


def request_group_cancel(group_id: str, index: int) -> str:
    member = _members.get((group_id, index))
    return _cancel(member, "cancelled", "Cancelled by you") if member else "unavailable"


def skip_pending_members(group_id: str, message: str) -> None:
    for (parent, _), member in list(_members.items()):
        if parent == group_id and member.item.get("status") in {"queued", "waiting_slot", "connecting"}:
            _cancel(member, "skipped", message)


async def cancel_group_file_tasks(
        group_id: str, *, preserve_task_ids: set[str] | None = None,
        message: str = "Parent source job cancelled",
) -> None:
    """Cancel every nonterminal grouped worker and its canonical disk ticket."""
    parent = upload_manager.get_parent_job(group_id)
    if parent is None:
        return
    preserve = preserve_task_ids if preserve_task_ids is not None else set()
    for task_id in list(parent.task_ids):
        if task_id in preserve:
            continue
        task = upload_manager.get_file_task(task_id)
        if task is None:
            continue
        if task.status in TERMINAL_TASK_STATUSES:
            if task.status in {FileTaskStatus.COMPLETED, FileTaskStatus.SKIPPED}:
                preserve.add(task_id)
            continue
        file_index = int(task.metadata.get("file_index", 0))
        result = request_group_cancel(group_id, file_index)
        member = _members.get((group_id, file_index))
        if result == "unavailable" and member is not None and member.item.get("_finalizing"):
            # Database save/finalization is already underway. Let it finish rather
            # than turning a durable completed file into a cancelled task.
            if member.task is not None:
                await drain_task(member.task)
            if task.status == FileTaskStatus.COMPLETED:
                preserve.add(task_id)
            continue
        if result == "completed":
            if member is not None and member.task is not None:
                await drain_task(member.task)
            if task.status == FileTaskStatus.COMPLETED:
                preserve.add(task_id)
            continue
        if result not in _TERMINAL:
            await upload_manager.cancel_file_task(task_id, message=message)


async def drain_group_members(tasks: list[Task]) -> None:
    for task in tasks:
        if task.done() or getattr(task, "cancelling", lambda: 0)():
            continue
        member = _members_by_task.get(task)
        if member is not None and member.item.get("_finalizing"):
            # A database save already in progress is not cancellable. Keep the
            # manager lease until it commits and the worker performs staging cleanup.
            continue
        task.cancel()
    for task in tasks:
        await drain_task(task)
        # The done callback normally performs this removal on the next loop
        # turn. Make drain's ownership boundary explicit and idempotent.
        member = _members_by_task.pop(task, None)
        if member is not None:
            _members.pop((member.task.get_name().removeprefix("import-").rsplit("-", 1)[0],
                          int(member.item["file_index"])), None)


def ensure_group_parent(group_id: str, *, username: str, source_type: str,
                        name: str, destination_directory: str,
                        metadata: dict | None = None):
    """Create one process-local parent record; it never receives a disk ticket."""
    parent = upload_manager.get_parent_job(group_id)
    if parent is None:
        parent = upload_manager.register_parent_job(
            group_id, username=username, source_type=source_type,
            name=name, destination_directory=destination_directory,
            metadata=metadata or {},
        )
    return parent


async def register_group_file_task(
        group_id: str, item: dict, *, username: str, source_type: str,
        destination_directory: str, estimated_size: int | None = None,
        peak_staging_requirement: int | None = None, root=None,
        source_metadata: dict | None = None,
) -> FileTask:
    """Register a deferred per-file child before it competes for disk capacity."""
    task_id = member_ticket_id(group_id, int(item["file_index"]))
    task = upload_manager.get_file_task(task_id)
    if task is None:
        task = await upload_manager.register_file_task(
            task_id=task_id, parent_source_job_id=group_id,
            username=username, source_type=source_type,
            original_filename=str(item.get("name") or "File").split("/")[-1],
            destination_directory=destination_directory,
            estimated_size=estimated_size,
            peak_staging_requirement=peak_staging_requirement,
            root=root,
            source_metadata={"file_index": int(item["file_index"]), **(source_metadata or {})},
            defer_admission=True,
        )
    item["_task_id"] = task_id
    return task


def sync_group_file_task(item: dict, *, refresh_parent: bool = True,
                         force: bool = False) -> bool:
    """Project a per-file progress row into canonical task/parent state.

    Callers batching siblings can suppress immediate parent aggregation and
    refresh once after the complete child set has been synchronized.
    """
    if not refresh_parent and not upload_manager.parent_refresh_batch_active():
        raise RuntimeError(
            "refresh_parent=False requires an active batch_parent_refreshes() scope"
        )
    task_id = str(item.get("_task_id") or "")
    task = upload_manager.get_file_task(task_id) if task_id else None
    if task is None:
        return False
    resolved_name = str(item.get("name") or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    if resolved_name:
        task.original_filename = resolved_name[:500]
    item_status = str(item.get("status") or "")
    target = {
        "connecting": FileTaskStatus.DOWNLOADING,
        "downloading": FileTaskStatus.DOWNLOADING,
        "downloaded": FileTaskStatus.PROCESSING,
        "processing": FileTaskStatus.PROCESSING,
        "waiting_upload": FileTaskStatus.PROCESSING,
        "uploading": FileTaskStatus.UPLOADING,
        "completed": (
            FileTaskStatus.SKIPPED
            if "already uploaded" in str(item.get("message") or "").casefold()
            else FileTaskStatus.COMPLETED
        ),
        "error": FileTaskStatus.FAILED,
        "failed": FileTaskStatus.FAILED,
        "cancelled": FileTaskStatus.CANCELLED,
        "skipped": FileTaskStatus.SKIPPED,
    }.get(item_status)
    transferred = max(
        0,
        int(item.get("progress_transfer") if item.get("progress_transfer") is not None else max(
            int(item.get("download_transfer") or 0),
            int(item.get("upload_transfer") or item.get("transfer") or 0),
        )),
    )
    total = max(
        0, int(item.get("download_total") or 0),
        int(item.get("upload_total") or item.get("total") or item.get("size") or 0),
    )
    signature = (resolved_name[:500], target, transferred, total, str(item.get("message") or "")[:300])
    if not force and item.get("_manager_sync_signature") == signature and (
        task.original_filename == signature[0]
        and task.status == (target or task.status)
        and task.progress_bytes == transferred
        and task.progress_total == total
        and task.message == signature[4]
    ):
        return False
    # Lifecycle changes are structural. Apply a legal transition only when the
    # effective state changes; repeated snapshots are progress-only.
    if target is not None and target != task.status and target in TASK_TRANSITIONS[task.status]:
        upload_manager.transition_task(
            task_id,
            target,
            error=str(item.get("message") or "") if target == FileTaskStatus.FAILED else "",
            error_type="GroupedImportFailed" if target == FileTaskStatus.FAILED else "",
            message=str(item.get("message") or ""),
        )
    # Transfer counters/message are progress-only. The manager applies their
    # deltas without enumerating siblings; lifecycle transitions above remain
    # immediate even inside a deferred parent-refresh batch.
    upload_manager.update_task_progress(
        task_id, transferred, total, str(item.get("message") or ""),
        refresh_parent=refresh_parent,
    )
    item["_manager_sync_signature"] = signature
    return True


@asynccontextmanager
async def group_file_slot(
        group_id: str, item: dict, username: str, size: int | None,
        *, shared_unknown: bool = True, source_type: str = "unknown",
        destination_directory: str = "", root=None,
        peak_staging_requirement: int | None = None,
        source_metadata: dict | None = None,
):
    """Admit one grouped child through the canonical process-wide UploadManager."""
    parent = upload_manager.get_parent_job(group_id)
    if parent is None:
        parent = ensure_group_parent(
            group_id, username=username, source_type=source_type,
            name=str(item.get("name") or source_type),
            destination_directory=destination_directory,
        )
    task = await register_group_file_task(
        group_id, item, username=username, source_type=source_type,
        destination_directory=destination_directory,
        estimated_size=size, peak_staging_requirement=peak_staging_requirement,
        root=root, source_metadata=source_metadata,
    )
    task_id = task.task_id
    item.update(status="waiting_slot", message="Waiting for disk space",
                download_speed=0, upload_speed=0, download_eta=None, upload_eta=None)
    if task.status == FileTaskStatus.PENDING:
        await upload_manager.enqueue_file_task(
            task_id, estimated_size=size,
            peak_staging_requirement=peak_staging_requirement if peak_staging_requirement is not None else size,
            root=root, shared_unknown=shared_unknown, unknown_size=size is None,
        )
    elif task.status == FileTaskStatus.WAITING_FOR_DISK_CAPACITY and not upload_manager.has_file_task_ticket(task_id):
        await upload_manager.enqueue_file_task(
            task_id, estimated_size=size,
            peak_staging_requirement=peak_staging_requirement if peak_staging_requirement is not None else size,
            root=root, shared_unknown=shared_unknown, unknown_size=size is None,
        )
    try:
        async with upload_manager.admit_file_task(task_id) as managed_task:
            item.update(status="connecting", message="Preparing to download")
            upload_manager.transition_task(task_id, FileTaskStatus.DOWNLOADING, message="Preparing source download")
            yield managed_task
            sync_group_file_task(item)
            if managed_task.status not in TERMINAL_TASK_STATUSES:
                current = str(item.get("status") or "")
                if current in {"completed"}:
                    upload_manager.transition_task(task_id, FileTaskStatus.COMPLETED, message="Completed")
                elif current in {"skipped"}:
                    upload_manager.transition_task(task_id, FileTaskStatus.SKIPPED, message=str(item.get("message") or "Skipped"))
                elif current in {"cancelled"}:
                    upload_manager.transition_task(task_id, FileTaskStatus.CANCELLED, message=str(item.get("message") or "Cancelled"))
                elif current in {"error", "failed"}:
                    upload_manager.transition_task(task_id, 
                        FileTaskStatus.FAILED, error=str(item.get("message") or "Import failed"),
                        error_type="GroupedImportFailed", message=str(item.get("message") or "Import failed"),
                    )
                else:
                    upload_manager.transition_task(task_id, 
                        FileTaskStatus.FAILED, error="Grouped worker exited without a terminal state",
                        error_type="IncompleteTask", message="Import failed",
                    )
    except ReservationSizeChanged:
        # The manager has returned the task to waiting state and released the old
        # ticket. The source worker owns the bounded retry/requeue decision.
        raise
    except CancelledError:
        if task.status not in TERMINAL_TASK_STATUSES:
            upload_manager.transition_task(task_id, FileTaskStatus.CANCELLED, message="Cancelled")
        item.update(status="cancelled", message="Cancelled")
        raise
    except Exception as error:
        if task.status not in TERMINAL_TASK_STATUSES:
            await upload_manager.fail_file_task(
                task_id, error=str(error), error_type=type(error).__name__,
                message="Grouped file import failed",
            )
        raise
