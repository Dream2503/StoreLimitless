"""Bounded event sequencing and deduplication for worker progress callbacks."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field


@dataclass
class EventSequencer:
    """Generate increasing sequence numbers per attempt with bounded retained state."""

    max_attempts: int = 20_000
    _sequences: OrderedDict[tuple[str, str], int] = field(default_factory=OrderedDict)

    def next(self, job_id: str, attempt_id: str) -> int:
        key = (job_id, attempt_id)
        value = self._sequences.get(key, 0) + 1
        self._sequences[key] = value
        self._sequences.move_to_end(key)
        while len(self._sequences) > self.max_attempts:
            self._sequences.popitem(last=False)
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
        self._latest: OrderedDict[tuple[str, str], int] = OrderedDict()
        self._active_attempts: OrderedDict[str, str] = OrderedDict()

    def begin_attempt(self, job_id: str, attempt_id: str) -> None:
        """Mark the only execution attempt whose events may update this job."""
        previous = self._active_attempts.get(job_id)
        if previous == attempt_id:
            self._active_attempts.move_to_end(job_id)
            return
        if previous is not None:
            self._latest.pop((job_id, previous), None)
        self._active_attempts[job_id] = attempt_id
        self._active_attempts.move_to_end(job_id)
        self._latest[(job_id, attempt_id)] = 0
        self._latest.move_to_end((job_id, attempt_id))
        while len(self._active_attempts) > self.max_events:
            old_job, old_attempt = self._active_attempts.popitem(last=False)
            self._latest.pop((old_job, old_attempt), None)
        while len(self._latest) > self.max_events:
            self._latest.popitem(last=False)

    def accept(self, *, job_id: str, attempt_id: str, event_id: str, sequence_number: int) -> bool:
        if self._active_attempts.get(job_id) != attempt_id:
            return False
        attempt_key = (job_id, attempt_id)
        event_key = (job_id, attempt_id, event_id)
        if event_key in self._events:
            return False
        latest = self._latest.get(attempt_key, 0)
        if sequence_number <= latest:
            return False
        self._latest[attempt_key] = sequence_number
        self._latest.move_to_end(attempt_key)
        self._events[event_key] = sequence_number
        while len(self._events) > self.max_events:
            self._events.popitem(last=False)
        return True
