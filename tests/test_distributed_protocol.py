from pydantic import ValidationError
import pytest

from core.distributed.protocol import ProgressEvent, TransferJob


def test_transfer_job_requires_nonempty_source():
    with pytest.raises(ValidationError):
        TransferJob(job_id="job", attempt_id="attempt", user_id="user", transfer_type="http",
                    source={}, cancellation_id="cancel")


def test_transfer_job_rejects_unknown_fields():
    with pytest.raises(ValidationError):
        TransferJob(job_id="job", attempt_id="attempt", user_id="user", transfer_type="http",
                    source={"url": "https://example.invalid/file"}, cancellation_id="cancel", shell=True)


def test_progress_event_rejects_negative_counters_and_non_finite_speeds():
    common = dict(event_id="event", job_id="job", attempt_id="attempt", sequence_number=1,
                  transfer_stage="downloading")
    with pytest.raises(ValidationError):
        ProgressEvent(**common, downloaded_bytes=-1)
    with pytest.raises(ValidationError):
        ProgressEvent(**common, download_speed=float("inf"))


def test_progress_event_defaults_to_zero_counters():
    event = ProgressEvent(event_id="event", job_id="job", attempt_id="attempt", sequence_number=1,
                          transfer_stage="accepted")
    assert event.downloaded_bytes == 0
    assert event.uploaded_bytes == 0
