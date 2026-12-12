"""Canonical in-memory file-task and parent-job models for upload orchestration.

These records describe work, not durable file metadata. PostgreSQL remains the
authority for completed file records; this module intentionally performs no I/O.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class FileTaskStatus(str, Enum):
    PENDING = "pending"
    WAITING_FOR_DISK_CAPACITY = "waiting_for_disk_capacity"
    ADMITTED = "admitted"
    DOWNLOADING = "downloading"
    PROCESSING = "processing"
    UPLOADING = "uploading"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"


TERMINAL_TASK_STATUSES = frozenset({
    FileTaskStatus.COMPLETED, FileTaskStatus.FAILED,
    FileTaskStatus.CANCELLED, FileTaskStatus.SKIPPED,
})

TASK_TRANSITIONS: dict[FileTaskStatus, frozenset[FileTaskStatus]] = {
    FileTaskStatus.PENDING: frozenset({
        FileTaskStatus.WAITING_FOR_DISK_CAPACITY, FileTaskStatus.ADMITTED,
        FileTaskStatus.FAILED, FileTaskStatus.CANCELLED, FileTaskStatus.SKIPPED,
    }),
    FileTaskStatus.WAITING_FOR_DISK_CAPACITY: frozenset({
        FileTaskStatus.ADMITTED, FileTaskStatus.FAILED,
        FileTaskStatus.CANCELLED, FileTaskStatus.SKIPPED,
    }),
    FileTaskStatus.ADMITTED: frozenset({
        FileTaskStatus.DOWNLOADING, FileTaskStatus.PROCESSING,
        FileTaskStatus.UPLOADING, FileTaskStatus.COMPLETED,
        FileTaskStatus.FAILED, FileTaskStatus.CANCELLED,
        FileTaskStatus.WAITING_FOR_DISK_CAPACITY,
    }),
    FileTaskStatus.DOWNLOADING: frozenset({
        FileTaskStatus.PROCESSING, FileTaskStatus.UPLOADING,
        FileTaskStatus.COMPLETED, FileTaskStatus.FAILED, FileTaskStatus.CANCELLED,
        FileTaskStatus.WAITING_FOR_DISK_CAPACITY,
    }),
    FileTaskStatus.PROCESSING: frozenset({
        FileTaskStatus.DOWNLOADING, FileTaskStatus.UPLOADING,
        FileTaskStatus.COMPLETED, FileTaskStatus.FAILED, FileTaskStatus.CANCELLED,
        FileTaskStatus.WAITING_FOR_DISK_CAPACITY,
    }),
    FileTaskStatus.UPLOADING: frozenset({
        FileTaskStatus.PROCESSING, FileTaskStatus.COMPLETED,
        FileTaskStatus.FAILED, FileTaskStatus.CANCELLED,
        FileTaskStatus.WAITING_FOR_DISK_CAPACITY,
    }),
    FileTaskStatus.COMPLETED: frozenset(),
    FileTaskStatus.FAILED: frozenset(),
    FileTaskStatus.CANCELLED: frozenset(),
    FileTaskStatus.SKIPPED: frozenset(),
}


@dataclass(slots=True)
class FileTask:
    task_id: str
    parent_source_job_id: str = ""
    user_id: str = ""
    username: str = ""
    source_type: str = "unknown"
    original_filename: str = ""
    destination_directory: str = ""
    estimated_size: int | None = None
    peak_staging_requirement: int | None = None
    current_reserved_bytes: int = 0
    status: FileTaskStatus = FileTaskStatus.PENDING
    queue_position: int = 0
    created_at: datetime = field(default_factory=utc_now)
    started_at: datetime | None = None
    completed_at: datetime | None = None
    cancellation_requested: bool = False
    error: str = ""
    error_type: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    progress_bytes: int = 0
    progress_total: int = 0
    progress_percent: float = 0.0
    message: str = "Pending"

    def transition(self, status: FileTaskStatus | str, *, error: str = "",
                   error_type: str = "", message: str = "") -> None:
        target = FileTaskStatus(status)
        if target == self.status:
            if error:
                self.error = error[:1000]
                self.error_type = error_type[:160]
            if message:
                self.message = message[:300]
            return
        if target not in TASK_TRANSITIONS[self.status]:
            raise ValueError(f"Invalid file-task transition: {self.status.value} -> {target.value}")
        now = utc_now()
        if target in {
            FileTaskStatus.ADMITTED, FileTaskStatus.DOWNLOADING,
            FileTaskStatus.PROCESSING, FileTaskStatus.UPLOADING,
        } and self.started_at is None:
            self.started_at = now
        if target in TERMINAL_TASK_STATUSES:
            self.completed_at = now
            self.queue_position = 0
        if target == FileTaskStatus.CANCELLED:
            self.cancellation_requested = True
        if target == FileTaskStatus.FAILED:
            self.error = (error or message or "Upload task failed")[:1000]
            self.error_type = error_type[:160]
        elif error:
            self.error = error[:1000]
            self.error_type = error_type[:160]
        self.status = target
        if message:
            self.message = message[:300]
        elif target != FileTaskStatus.FAILED:
            self.message = target.value.replace("_", " ").title()

    def reset_for_retry(self) -> None:
        """Reset only a drained failed/cancelled attempt; durable metadata is untouched."""
        if self.status not in {FileTaskStatus.FAILED, FileTaskStatus.CANCELLED}:
            raise ValueError("Only failed or cancelled file tasks can be reset for retry")
        self.status = FileTaskStatus.PENDING
        self.queue_position = 0
        self.started_at = None
        self.completed_at = None
        self.cancellation_requested = False
        self.error = ""
        self.error_type = ""
        self.current_reserved_bytes = 0
        self.progress_bytes = 0
        self.progress_total = 0
        self.progress_percent = 0.0
        self.message = "Retry queued"

    def update_progress(self, transferred: int, total: int | None = None,
                        message: str = "") -> None:
        self.progress_bytes = max(0, int(transferred))
        if total is not None:
            self.progress_total = max(0, int(total))
        if self.progress_total > 0:
            self.progress_percent = min(100.0, self.progress_bytes * 100.0 / self.progress_total)
        if message:
            self.message = message[:300]

    def to_dict(self, *, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
        """Build the public snapshot; callers may provide a separately cached metadata copy."""
        return {
            "task_id": self.task_id,
            "parent_source_job_id": self.parent_source_job_id,
            "user_id": self.user_id,
            "username": self.username,
            "source_type": self.source_type,
            "original_filename": self.original_filename,
            "destination_directory": self.destination_directory,
            "estimated_size": self.estimated_size,
            "peak_staging_requirement": self.peak_staging_requirement,
            "current_reserved_bytes": self.current_reserved_bytes,
            "status": self.status.value,
            "queue_position": self.queue_position,
            "created_at": self.created_at.isoformat(),
            "started_at": self.started_at.isoformat() if self.started_at is not None else None,
            "completed_at": self.completed_at.isoformat() if self.completed_at is not None else None,
            "cancellation_requested": self.cancellation_requested,
            "error": self.error,
            "error_type": self.error_type,
            # A caller caching snapshots can pass one detached metadata copy per task.
            "metadata": deepcopy(self.metadata) if metadata is None else metadata,
            "progress_bytes": self.progress_bytes,
            "progress_total": self.progress_total,
            "progress_percent": self.progress_percent,
            "message": self.message,
        }


@dataclass(slots=True)
class ParentSourceJob:
    job_id: str
    user_id: str = ""
    username: str = ""
    source_type: str = "unknown"
    name: str = ""
    destination_directory: str = ""
    task_ids: list[str] = field(default_factory=list)
    status: str = "pending"
    created_at: datetime = field(default_factory=utc_now)
    started_at: datetime | None = None
    completed_at: datetime | None = None
    total_tasks: int = 0
    completed_tasks: int = 0
    failed_tasks: int = 0
    cancelled_tasks: int = 0
    skipped_tasks: int = 0
    progress_bytes: int = 0
    progress_total: int = 0
    progress_percent: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)
    # Internal aggregate buckets; these are excluded from to_dict().
    _child_count: int = field(default=0, repr=False)
    _active_tasks: int = field(default=0, repr=False)
    _pending_tasks: int = field(default=0, repr=False)

    def to_dict(self, *, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
        """Serialize public fields without copying internal counters or task records."""
        return {
            "job_id": self.job_id,
            "user_id": self.user_id,
            "username": self.username,
            "source_type": self.source_type,
            "name": self.name,
            "destination_directory": self.destination_directory,
            "task_ids": list(self.task_ids),
            "status": self.status,
            "created_at": self.created_at.isoformat(),
            "started_at": self.started_at.isoformat() if self.started_at is not None else None,
            "completed_at": self.completed_at.isoformat() if self.completed_at is not None else None,
            "total_tasks": self.total_tasks,
            "completed_tasks": self.completed_tasks,
            "failed_tasks": self.failed_tasks,
            "cancelled_tasks": self.cancelled_tasks,
            "skipped_tasks": self.skipped_tasks,
            "progress_bytes": self.progress_bytes,
            "progress_total": self.progress_total,
            "progress_percent": self.progress_percent,
            "metadata": deepcopy(self.metadata) if metadata is None else metadata,
        }
