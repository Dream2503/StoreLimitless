"""Versioned, validated messages exchanged by the primary and transfer worker."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field, validator

from core.distributed import PROTOCOL_VERSION

TransferType = Literal["http", "http_directory", "google_drive", "youtube", "torrent", "browser_upload"]
TransferStage = Literal[
    "accepted", "queued", "downloading", "staging", "uploading",
    "cancelling", "completed", "failed", "cancelled"
]


class ProtocolModel(BaseModel):
    class Config:
        extra = "forbid"
        anystr_strip_whitespace = True


class TransferJob(ProtocolModel):
    protocol_version: Literal[1] = PROTOCOL_VERSION
    job_id: str = Field(min_length=1, max_length=128)
    attempt_id: str = Field(min_length=1, max_length=128)
    user_id: str = Field(min_length=1, max_length=128)
    transfer_type: TransferType
    source: dict[str, Any]
    execution_parameters: dict[str, Any] = Field(default_factory=dict)
    resource_constraints: dict[str, Any] = Field(default_factory=dict)
    cancellation_id: str = Field(min_length=1, max_length=128)

    @validator("source")
    def source_must_not_be_empty(cls, value: dict[str, Any]) -> dict[str, Any]:
        if not value:
            raise ValueError("source must contain source-specific transfer information")
        return value


class JobAcknowledgement(ProtocolModel):
    protocol_version: Literal[1] = PROTOCOL_VERSION
    job_id: str
    attempt_id: str
    accepted: bool
    worker_id: str
    reason: str | None = None


class ProgressEvent(ProtocolModel):
    protocol_version: Literal[1] = PROTOCOL_VERSION
    event_id: str = Field(min_length=1, max_length=128)
    job_id: str = Field(min_length=1, max_length=128)
    attempt_id: str = Field(min_length=1, max_length=128)
    sequence_number: int = Field(ge=1)
    transfer_stage: TransferStage
    downloaded_bytes: int = Field(default=0, ge=0)
    uploaded_bytes: int = Field(default=0, ge=0)
    total_bytes: int | None = Field(default=None, ge=0)
    download_speed: float = Field(default=0, ge=0)
    upload_speed: float = Field(default=0, ge=0)
    status: str = Field(default="running", max_length=64)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @validator("download_speed", "upload_speed")
    def speed_must_be_finite(cls, value: float) -> float:
        if value != value or value in {float("inf"), float("-inf")}:
            raise ValueError("speed must be finite")
        return value


class CancellationRequest(ProtocolModel):
    protocol_version: Literal[1] = PROTOCOL_VERSION
    job_id: str
    attempt_id: str
    cancellation_id: str
    reason: str = Field(default="cancelled by primary", max_length=256)


class TransferResult(ProtocolModel):
    protocol_version: Literal[1] = PROTOCOL_VERSION
    job_id: str
    attempt_id: str
    status: Literal["completed", "failed", "cancelled"]
    filename: str = ""
    file_size: int = Field(default=0, ge=0)
    attachment_references: list[str] = Field(default_factory=list)
    downloaded_bytes: int = Field(default=0, ge=0)
    uploaded_bytes: int = Field(default=0, ge=0)
    error_code: str | None = None
    error_message: str | None = None
    completed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class WorkerHeartbeat(ProtocolModel):
    protocol_version: Literal[1] = PROTOCOL_VERSION
    worker_id: str = Field(min_length=1, max_length=128)
    active_job_ids: list[str] = Field(default_factory=list, max_items=256)
    capacity: int = Field(ge=0, le=256)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @validator("active_job_ids")
    def active_jobs_are_bounded(cls, value: list[str]) -> list[str]:
        if len(value) > 256:
            raise ValueError("active_job_ids cannot contain more than 256 entries")
        return value
