"""Bounded event sequencing and deduplication for worker progress callbacks."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field


@dataclass
class EventSequencer:
    """Generate strictly increasing sequence numbers per job execution attempt."""

    _sequences: dict[tuple[str, str], int] = field(default_factory=dict)

    def next(self, job_id: str, attempt_id: str) -> int:
        key = (job_id, attempt_id)
        value = self._sequences.get(key, 0) + 1
        self._sequences[key] = value
        return value

    def forget(self, job_id: str, attempt_id: str) -> None:
        self._sequences.pop((job_id, attempt_id), None)


class EventDeduplicator:
    """Remember a bounded event window and reject events from stale attempts."""

    def __init__(self, *, max_events: int = 20_000) -> None:
        if max_events < 1:
            raise ValueError("max_events must be positive")
        self.max_events = max_events
        self._events: OrderedDict[tuple[str, str, str], int] = OrderedDict()
        self._latest: dict[tuple[str, str], int] = {}
        self._active_attempts: dict[str, str] = {}

    def begin_attempt(self, job_id: str, attempt_id: str) -> None:
        """Mark the only execution attempt whose events may update this job."""
        current = self._active_attempts.get(job_id)
        if current == attempt_id:
            return
        self._active_attempts[job_id] = attempt_id
        self._latest.pop((job_id, attempt_id), None)

    def accept(self, *, job_id: str, attempt_id: str, event_id: str, sequence_number: int) -> bool:
        active_attempt = self._active_attempts.setdefault(job_id, attempt_id)
        if active_attempt != attempt_id:
            return False
        attempt_key = (job_id, attempt_id)
        event_key = (job_id, attempt_id, event_id)
        if event_key in self._events:
            return False
        latest = self._latest.get(attempt_key, 0)
        if sequence_number <= latest:
            return False
        self._latest[attempt_key] = sequence_number
        self._events[event_key] = sequence_number
        while len(self._events) > self.max_events:
            self._events.popitem(last=False)
        return True
