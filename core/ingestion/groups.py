"""Grouped imports with a global source-download turn.

A parent is a UI/lifecycle grouping only, not a disk reservation. Each file keeps an independent disk reservation and upload pipeline. Source work is serialized globally; ready chunks may upload while the active source continues.
"""
from __future__ import annotations

from asyncio import CancelledError, Semaphore, Task, create_task, get_running_loop, to_thread, Event
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import uuid4
from weakref import WeakKeyDictionary

from core.config import TRANSFER_PATH
from core.ingestion.queue import upload_manager, drain_task, ReservationSizeChanged
from core.ingestion.task_models import FileTask, FileTaskStatus, TASK_TRANSITIONS, TERMINAL_TASK_STATUSES
from core.utils import sanitize_sensitive_urls

class GlobalDownloadScheduler:
    """Single process-wide FIFO source-download slot, independent of disk and upload."""

    def __init__(self) -> None:
        self._waiters: dict[str, Event] = {}
        self._owners: dict[str, str] = {}
        self._active: str | None = None
        self._active_owner: str = ""
        self._lock = None
        self._loop = None

    def _get_lock(self):
        from asyncio import Lock, get_running_loop
        loop = get_running_loop()
        if self._lock is None:
            self._lock, self._loop = Lock(), loop
        elif self._loop is not loop:
            if self._active is not None or self._waiters:
                raise RuntimeError("Global download scheduler is active on another event loop")
            self._lock, self._loop = Lock(), loop
        return self._lock

    async def acquire(self, task_id: str, task) -> None:
        event = Event()
        async with self._get_lock():
            if task_id in self._waiters or self._active == task_id:
                raise RuntimeError("Download task is already registered")
            self._waiters[task_id] = event
            self._owners[task_id] = username
            self._refresh_positions()
            self._wake_next()
        try:
            await event.wait()
            async with self._get_lock():
                if self._waiters.get(task_id) is not event or self._active is not None:
                    raise RuntimeError("Global download queue admission invariant violated")
                self._waiters.pop(task_id, None)
                self._active = task_id
                task.metadata["download_queue_position"] = 0
                task.metadata["download_active"] = True
                self._refresh_positions()
        except BaseException:
            async with self._get_lock():
                self._waiters.pop(task_id, None)
                self._owners.pop(task_id, None)
                if self._active == task_id:
                    self._active = None
                    self._active_owner = ""
                self._refresh_positions()
                self._wake_next()
            raise

    async def release(self, task_id: str) -> None:
        async with self._get_lock():
            self._waiters.pop(task_id, None)
            if self._active == task_id:
                self._active = None
            self._refresh_positions()
            self._wake_next()

    async def cancel(self, task_id: str) -> None:
        await self.release(task_id)

    def _refresh_positions(self) -> None:
        for position, (task_id, _) in enumerate(self._waiters.items(), 1):
            task = upload_manager.get_file_task(task_id)
            if task is not None:
                task.metadata["download_queue_position"] = position
                task.metadata["download_active"] = False
                if task.status not in {FileTaskStatus.CANCELLED, FileTaskStatus.FAILED, FileTaskStatus.COMPLETED, FileTaskStatus.SKIPPED}:
                    task.message = f"Waiting for download slot · Queue #{position}"

    def _wake_next(self) -> None:
        if self._active is None and self._waiters:
            next(iter(self._waiters.values())).set()

    def snapshot(self) -> dict[str, object]:
        return {
            "active_task_id": self._active,
            "active_count": int(self._active is not None),
            "waiting": [
                {"task_id": task_id, "queue_position": position}
                for position, task_id in enumerate(self._waiters, 1)
            ],
            "waiting_count": len(self._waiters),
        }


global_download_scheduler = GlobalDownloadScheduler()


class GlobalTransferScheduler:
    """FIFO gate for complete top-level transfers across every source adapter."""

    def __init__(self) -> None:
        self._waiters: dict[str, Event] = {}
        self._active: str | None = None
        self._lock = None
        self._loop = None

    def _get_lock(self):
        from asyncio import Lock, get_running_loop
        loop = get_running_loop()
        if self._lock is None:
            self._lock, self._loop = Lock(), loop
        elif self._loop is not loop:
            if self._active is not None or self._waiters:
                raise RuntimeError("Global transfer scheduler is active on another event loop")
            self._lock, self._loop = Lock(), loop
        return self._lock

    def _task(self, task_id: str):
        return upload_manager.get_file_task(task_id)

    def _refresh_positions(self) -> None:
        for position, task_id in enumerate(self._waiters, 1):
            task = self._task(task_id)
            if task is not None:
                task.metadata["global_transfer_queue_position"] = position
                task.metadata["global_transfer_active"] = False
                task.message = f"Waiting for global transfer slot · Queue #{position}"

    def _wake_next(self) -> None:
        if self._active is None and self._waiters:
            next(iter(self._waiters.values())).set()

    async def acquire(self, task_id: str, username: str = "") -> None:
        event = Event()
        async with self._get_lock():
            if task_id == self._active or task_id in self._waiters:
                raise RuntimeError("Top-level transfer is already queued or active")
            self._waiters[task_id] = event
            self._refresh_positions()
            self._wake_next()
        try:
            await event.wait()
            async with self._get_lock():
                if self._waiters.get(task_id) is not event or self._active is not None:
                    raise RuntimeError("Global transfer queue admission invariant violated")
                self._waiters.pop(task_id, None)
                self._active = task_id
                self._active_owner = username
                task = self._task(task_id)
                if task is not None:
                    task.metadata["global_transfer_queue_position"] = 0
                    task.metadata["global_transfer_active"] = True
                self._refresh_positions()
        except BaseException:
            async with self._get_lock():
                self._waiters.pop(task_id, None)
                if self._active == task_id:
                    self._active = None
                self._refresh_positions()
                self._wake_next()
            raise

    async def release(self, task_id: str) -> None:
        async with self._get_lock():
            self._waiters.pop(task_id, None)
            self._owners.pop(task_id, None)
            if self._active == task_id:
                self._active = None
                self._active_owner = ""
            task = self._task(task_id)
            if task is not None:
                task.metadata["global_transfer_active"] = False
                task.metadata["global_transfer_queue_position"] = 0
            self._refresh_positions()
            self._wake_next()

    def snapshot(self, *, username: str | None = None) -> dict[str, object]:
        waiting = []
        for position, task_id in enumerate(self._waiters, 1):
            owner = self._owners.get(task_id, "")
            if username is None or owner == username:
                waiting.append({"task_id": task_id, "queue_position": position})
        active_id = self._active if username is None or self._active_owner == username else None
        return {
            "active_task_id": active_id,
            "active_count": int(active_id is not None),
            "waiting": waiting,
            "waiting_count": len(waiting),
        }


global_transfer_scheduler = GlobalTransferScheduler()


@asynccontextmanager
async def global_transfer_slot(task_id: str, *, username: str = ""):
    """Hold the one application-wide transfer turn for a complete source job."""
    await global_transfer_scheduler.acquire(task_id, username=username)
    try:
        yield
    finally:
        await global_transfer_scheduler.release(task_id)


@asynccontextmanager
async def global_download_slot(task):
    """Acquire the global download turn; release on completion or cancellation."""
    task_id = task.task_id
    await global_download_scheduler.acquire(task_id, task)
    try:
        yield
    finally:
        await global_download_scheduler.release(task_id)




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

    def finished(done):
        if done.cancelled():
            _finish_cancel(member)
        _members.pop(key, None)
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
        member = next((entry for entry in _members.values() if entry.task is task), None)
        if member is not None and member.item.get("_finalizing"):
            # A database save already in progress is not cancellable. Keep the
            # manager lease until it commits and the worker performs staging cleanup.
            continue
        task.cancel()
    for task in tasks:
        await drain_task(task)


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


def sync_group_file_task(item: dict) -> None:
    """Project the existing per-file progress row into canonical task/parent state."""
    task_id = str(item.get("_task_id") or "")
    task = upload_manager.get_file_task(task_id) if task_id else None
    if task is None:
        return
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
    if target is not None and target != task.status and target in TASK_TRANSITIONS[task.status]:
        task.transition(
            target,
            error=str(item.get("message") or "") if target == FileTaskStatus.FAILED else "",
            error_type="GroupedImportFailed" if target == FileTaskStatus.FAILED else "",
            message=str(item.get("message") or ""),
        )
    download_total = max(0, int(item.get("download_total") or 0))
    upload_total = max(
        0, int(item.get("upload_total") or item.get("total") or item.get("size") or 0),
    )
    download_bytes = max(0, int(item.get("download_transfer") or 0))
    upload_bytes = max(0, int(item.get("upload_transfer") or item.get("transfer") or 0))
    if item.get("progress_transfer") is not None:
        # Sources with a custom composite metric (for example torrent's
        # download/upload midpoint) remain authoritative.
        transferred = max(0, int(item["progress_transfer"]))
    elif download_total > 0 and upload_total > 0:
        # A download-backed import has two distinct phases. Averaging their
        # completion avoids reporting 100% when only downloading or uploading
        # has finished, while the tray still displays each phase separately.
        download_percent_bytes = min(download_bytes, download_total)
        upload_percent_bytes = min(upload_bytes, upload_total)
        transferred = (download_percent_bytes + upload_percent_bytes) // 2
    else:
        transferred = max(download_bytes, upload_bytes)
    total = max(download_total, upload_total)
    upload_manager.update_task_progress(
        task_id, transferred, total, str(item.get("message") or ""),
    )


@asynccontextmanager
async def group_file_slot(
        group_id: str, item: dict, username: str, size: int | None,
        *, shared_unknown: bool = True, source_type: str = "unknown",
        destination_directory: str = "", root=None,
        peak_staging_requirement: int | None = None,
        source_metadata: dict | None = None,
):
    """Admit one child; serialize source work but not Discord chunk uploads."""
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
            item.update(status="waiting_slot", message="Waiting for global download slot")
            managed_task.transition(FileTaskStatus.WAITING_FOR_DOWNLOAD_SLOT, message="Waiting for global download slot")
            async with global_download_slot(managed_task):
                item.update(status="connecting", message="Preparing to download")
                managed_task.transition(FileTaskStatus.DOWNLOADING, message="Preparing source download")
                yield managed_task
                sync_group_file_task(item)
            if managed_task.status not in TERMINAL_TASK_STATUSES:
                current = str(item.get("status") or "")
                if current in {"completed"}:
                    managed_task.transition(FileTaskStatus.COMPLETED, message="Completed")
                elif current in {"skipped"}:
                    managed_task.transition(FileTaskStatus.SKIPPED, message=str(item.get("message") or "Skipped"))
                elif current in {"cancelled"}:
                    managed_task.transition(FileTaskStatus.CANCELLED, message=str(item.get("message") or "Cancelled"))
                elif current in {"error", "failed"}:
                    managed_task.transition(
                        FileTaskStatus.FAILED, error=str(item.get("message") or "Import failed"),
                        error_type="GroupedImportFailed", message=str(item.get("message") or "Import failed"),
                    )
                else:
                    managed_task.transition(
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
