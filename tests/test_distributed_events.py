from core.distributed.events import EventDeduplicator, EventSequencer


def test_sequence_numbers_are_monotonic_per_attempt():
    sequencer = EventSequencer()
    assert sequencer.next("job", "attempt-1") == 1
    assert sequencer.next("job", "attempt-1") == 2
    assert sequencer.next("job", "attempt-2") == 1


def test_deduplicator_rejects_duplicates_and_stale_sequence_numbers():
    dedupe = EventDeduplicator()
    dedupe.begin_attempt("job", "attempt")
    assert dedupe.accept(job_id="job", attempt_id="attempt", event_id="e1", sequence_number=1)
    assert not dedupe.accept(job_id="job", attempt_id="attempt", event_id="e1", sequence_number=1)
    assert not dedupe.accept(job_id="job", attempt_id="attempt", event_id="e0", sequence_number=1)
    assert dedupe.accept(job_id="job", attempt_id="attempt", event_id="e2", sequence_number=2)


def test_deduplicator_rejects_events_from_previous_attempt():
    dedupe = EventDeduplicator()
    dedupe.begin_attempt("job", "attempt-1")
    assert dedupe.accept(job_id="job", attempt_id="attempt-1", event_id="e1", sequence_number=1)
    dedupe.begin_attempt("job", "attempt-2")
    assert not dedupe.accept(job_id="job", attempt_id="attempt-1", event_id="late", sequence_number=2)
    assert dedupe.accept(job_id="job", attempt_id="attempt-2", event_id="e1", sequence_number=1)
