"""The imaging.study.finalized consumer: schema, redelivery, ordering and the dead-letter stream."""

from __future__ import annotations

import json

import pytest

from services.gateway import events
from services.gateway.events import Consumer, InMemoryStream
from services.gateway.tracing import Tracing
from tests.services.checks import CALLER_SPAN, TRACE_ID, event


def _consumer(**kw) -> tuple[Consumer, InMemoryStream, Tracing]:
    stream, tracing = InMemoryStream(), Tracing()
    return Consumer(stream, tracing.tracer, **kw), stream, tracing


def test_a_valid_event_notifies_and_continues_the_producers_trace() -> None:
    consumer, stream, tracing = _consumer()
    stream.add(event("s1", 2, member="m-9"))
    assert consumer.poll() == 1
    (note,) = consumer.for_member("m-9")
    assert (note.study_id, note.study_version, note.trace_id) == ("s1", 2, TRACE_ID)
    (span,) = tracing.spans()
    assert span["kind"] == "consumer" and span["parentSpanId"] == CALLER_SPAN
    assert not stream.pending and consumer.for_member("someone-else") == []


def test_an_event_without_traceparent_starts_its_own_trace() -> None:
    consumer, stream, _ = _consumer()
    fields = event("s1", 1)
    del fields["traceparent"]
    stream.add(fields)
    consumer.poll()
    assert consumer.notifications[0].trace_id not in (None, TRACE_ID)


def test_the_schema_file_is_version_1_and_closed() -> None:
    schema = json.loads(events.SCHEMA_PATH.read_text())
    assert schema["$id"].endswith(":v1") and schema["properties"]["schemaVersion"] == {"const": 1}
    assert schema["additionalProperties"] is False


@pytest.mark.parametrize(
    "change,where",
    [
        ({"schemaVersion": 2}, "schemaVersion"),
        ({"studyVersion": 0}, "studyVersion"),
        ({"modality": "PET"}, "modality"),
        ({"extra": True}, "event"),
        ({"occurredAt": "26 Nov 2026"}, "occurredAt"),
    ],
)
def test_consumer_rejects_what_the_schema_rejects(change: dict, where: str) -> None:
    consumer, stream, _ = _consumer()
    payload = json.loads(event("s1", 1)["event"]) | change
    stream.add({"event": json.dumps(payload)})
    consumer.poll()
    (dead,) = stream.dead
    assert dead["reason"].startswith(where) and consumer.notifications == []
    assert not stream.pending


def test_a_missing_field_names_the_field() -> None:
    consumer, _, _ = _consumer()
    payload = json.loads(event("s1", 1)["event"])
    del payload["memberId"]
    assert any("memberId" in p for p in consumer.problems(payload))


def test_a_handler_that_keeps_failing_is_dead_lettered_after_max_deliveries(monkeypatch: pytest.MonkeyPatch) -> None:
    consumer, stream, _ = _consumer(max_deliveries=3)

    def boom(*_args: object) -> None:
        raise RuntimeError("database down")

    monkeypatch.setattr(consumer, "_apply", boom)
    stream.add(event("s1", 1))
    for expected_pending in (True, True, False):
        consumer.poll()
        assert bool(stream.pending) is expected_pending
    (dead,) = stream.dead
    assert "handling failed 3 times: RuntimeError" in dead["reason"]


def test_a_handler_that_fails_once_succeeds_on_redelivery(monkeypatch: pytest.MonkeyPatch) -> None:
    consumer, stream, _ = _consumer()
    original = consumer._apply
    calls = []

    def flaky(evt: dict, trace_id: str) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("timeout")
        original(evt, trace_id)

    monkeypatch.setattr(consumer, "_apply", flaky)
    stream.add(event("s1", 1))
    consumer.poll()
    consumer.poll()
    assert [n.study_version for n in consumer.notifications] == [1] and not stream.dead


def test_on_notify_hook_and_in_memory_redelivery_order() -> None:
    seen = []
    consumer, stream, _ = _consumer(on_notify=seen.append)
    stream.add(event("s1", 1))
    stream.add(event("s2", 1))
    first = stream.read(count=1)
    assert [m.deliveries for m in first] == [1]
    again = stream.read(count=5)  # the unacknowledged first message comes back first
    assert [(m.id, m.deliveries) for m in again] == [("1-0", 2), ("2-0", 1)]
    consumer.poll()
    assert len(seen) == 2


def test_reset_forgets_what_was_applied() -> None:
    consumer, stream, _ = _consumer()
    fields = event("s1", 1)
    stream.add(fields)
    consumer.poll()
    consumer.reset()
    stream.add(fields)
    consumer.poll()
    assert len(consumer.notifications) == 1


def test_a_new_study_notifies_whatever_version_the_members_other_study_reached() -> None:
    """Order is kept per study. A member's second study starts at version 1 and is not older than anything."""
    consumer, stream, _ = _consumer()
    stream.add(event("study-a", 2, member="m-9"))
    stream.add(event("study-b", 1, member="m-9"))
    assert consumer.poll() == 2
    assert [(n.study_id, n.study_version) for n in consumer.for_member("m-9")] == [("study-a", 2), ("study-b", 1)]
    stream.add(event("study-a", 1, member="m-9"))
    consumer.poll()
    assert len(consumer.for_member("m-9")) == 2, "an older version of the same study is still dropped"
