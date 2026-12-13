"""Canonical in-memory file-task and parent-job models for upload orchestration.

These records describe work, not durable file metadata. PostgreSQL remains the
authority for completed file records; this module intentionally performs no I/O.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class FileTaskStatus(str, Enum):
    PENDING = "pending"
    WAITING_FOR_DISK_CAPACITY = "waiting_for_disk_capacity"
    WAITING_FOR_DOWNLOAD_SLOT = "waiting_for_download_slot"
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
        FileTaskStatus.WAITING_FOR_DISK_CAPACITY, FileTaskStatus.WAITING_FOR_DOWNLOAD_SLOT, FileTaskStatus.ADMITTED,
        FileTaskStatus.FAILED, FileTaskStatus.CANCELLED, FileTaskStatus.SKIPPED,
    }),
    FileTaskStatus.WAITING_FOR_DISK_CAPACITY: frozenset({
        FileTaskStatus.ADMITTED, FileTaskStatus.WAITING_FOR_DOWNLOAD_SLOT, FileTaskStatus.FAILED,
        FileTaskStatus.CANCELLED, FileTaskStatus.SKIPPED,
    }),
    FileTaskStatus.WAITING_FOR_DOWNLOAD_SLOT: frozenset({
        FileTaskStatus.ADMITTED, FileTaskStatus.DOWNLOADING, FileTaskStatus.FAILED,
        FileTaskStatus.CANCELLED, FileTaskStatus.SKIPPED,
        FileTaskStatus.WAITING_FOR_DISK_CAPACITY,
    }),
    FileTaskStatus.ADMITTED: frozenset({
        FileTaskStatus.DOWNLOADING, FileTaskStatus.PROCESSING,
        FileTaskStatus.UPLOADING, FileTaskStatus.COMPLETED,
        FileTaskStatus.FAILED, FileTaskStatus.CANCELLED,
        FileTaskStatus.WAITING_FOR_DISK_CAPACITY, FileTaskStatus.WAITING_FOR_DOWNLOAD_SLOT,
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

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["status"] = self.status.value
        for key in ("created_at", "started_at", "completed_at"):
            if value[key] is not None:
                value[key] = value[key].isoformat()
        return value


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

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        for key in ("created_at", "started_at", "completed_at"):
            if value[key] is not None:
                value[key] = value[key].isoformat()
        return value
