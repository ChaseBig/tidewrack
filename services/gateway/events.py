"""The consumer of imaging.study.finalized: one notification per finalized study version.

Delivery is at least once and in no promised order, from Redis Streams in the compose stack
or from InMemoryStream in tests. The consumer therefore:

- validates each message against services/events/imaging.study.finalized.v1.schema.json, and
  sends one that fails (bad JSON, unknown schema version, missing field) to the dead-letter
  stream with the reason, then acknowledges it so it is not redelivered,
- treats a second delivery of an event, or of the same study version, as already done,
- ignores an event older than the newest version it has applied for that study,
- dead-letters a message whose handling raised on `max_deliveries` deliveries.

The idempotency state is in memory, as a stand-in. A deployed consumer would keep it in the
same store as the notifications, written in one transaction.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Protocol

import jsonschema_rs
from opentelemetry.trace import SpanKind, Tracer

from services.gateway.tracing import extract

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "events" / "imaging.study.finalized.v1.schema.json"
STREAM = "imaging.events"
DEAD_LETTER = "imaging.events.dlq"


@dataclass(frozen=True)
class Message:
    id: str
    fields: dict[str, str]
    deliveries: int


class Stream(Protocol):
    def read(self, count: int, block_ms: int) -> list[Message]: ...
    def ack(self, message_id: str) -> None: ...
    def dead_letter(self, message: Message, reason: str) -> None: ...


@dataclass
class InMemoryStream:
    """At-least-once delivery: a message read and not acknowledged is delivered again on the next read."""

    entries: list[tuple[str, dict[str, str]]] = field(default_factory=list)
    pending: dict[str, int] = field(default_factory=dict)
    acked: set[str] = field(default_factory=set)
    dead: list[dict[str, str]] = field(default_factory=list)
    _cursor: int = 0

    def add(self, fields: dict[str, str]) -> str:
        message_id = f"{len(self.entries) + 1}-0"
        self.entries.append((message_id, dict(fields)))
        return message_id

    def read(self, count: int = 10, block_ms: int = 0) -> list[Message]:
        out = [Message(mid, f, self._deliver(mid)) for mid, f in self.entries if mid in self.pending]
        while self._cursor < len(self.entries) and len(out) < count:
            mid, fields = self.entries[self._cursor]
            self._cursor += 1
            out.append(Message(mid, fields, self._deliver(mid)))
        return out[:count]

    def _deliver(self, message_id: str) -> int:
        self.pending[message_id] = self.pending.get(message_id, 0) + 1
        return self.pending[message_id]

    def ack(self, message_id: str) -> None:
        self.pending.pop(message_id, None)
        self.acked.add(message_id)

    def dead_letter(self, message: Message, reason: str) -> None:
        self.dead.append({**message.fields, "reason": reason, "source_id": message.id})


@dataclass(frozen=True)
class Notification:
    member_id: str
    study_id: str
    study_version: int
    event_id: str
    trace_id: Optional[str]


@dataclass
class Consumer:
    stream: Stream
    tracer: Tracer
    faults: frozenset[str] = frozenset()
    max_deliveries: int = 3
    notifications: list[Notification] = field(default_factory=list)
    _seen_events: set[str] = field(default_factory=set)
    _seen_versions: set[tuple[str, int]] = field(default_factory=set)
    _latest: dict[str, int] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    on_notify: Optional[Callable[[Notification], None]] = None

    def __post_init__(self) -> None:
        self._validator = jsonschema_rs.validator_for(json.loads(SCHEMA_PATH.read_text(encoding="utf-8")))

    def problems(self, payload: Any) -> list[str]:
        return [f"{'/'.join(str(p) for p in e.instance_path) or 'event'}: {e.message}" for e in self._validator.iter_errors(payload)]

    def poll(self, count: int = 10, block_ms: int = 0) -> int:
        """Handle one batch. Returns how many messages were read."""
        batch = self.stream.read(count, block_ms)
        for message in batch:
            try:
                self.handle(message)
            except Exception as exc:  # noqa: BLE001  any failure counts toward the delivery limit
                if message.deliveries >= self.max_deliveries and "poison_blocks_stream" not in self.faults:
                    self.stream.dead_letter(message, f"handling failed {message.deliveries} times: {type(exc).__name__}")
                    self.stream.ack(message.id)
        return len(batch)

    def handle(self, message: Message) -> None:
        raw = message.fields.get("event", "")
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = None
            found = ["event: not JSON"]
        else:
            found = self.problems(payload)
        if found:
            if "poison_blocks_stream" in self.faults:
                raise ValueError(found[0])  # variant selected by SVC_FAULTS: never acknowledged, never dead-lettered
            self.stream.dead_letter(message, "; ".join(found)[:300])
            self.stream.ack(message.id)
            return
        ctx = extract({"traceparent": message.fields["traceparent"]}) if "traceparent" in message.fields else None
        with self.tracer.start_as_current_span("process imaging.study.finalized", context=ctx, kind=SpanKind.CONSUMER) as span:
            self._apply(payload, format(span.get_span_context().trace_id, "032x"))
        self.stream.ack(message.id)

    def _apply(self, event: dict[str, Any], trace_id: str) -> None:
        study, version = event["studyId"], event["studyVersion"]
        with self._lock:
            if "consumer_not_idempotent" not in self.faults:
                if event["eventId"] in self._seen_events or (study, version) in self._seen_versions:
                    return
            if "consumer_ignores_order" not in self.faults and version < self._latest.get(study, 0):
                return
            self._seen_events.add(event["eventId"])
            self._seen_versions.add((study, version))
            self._latest[study] = max(version, self._latest.get(study, 0))
            note = Notification(event["memberId"], study, version, event["eventId"], trace_id)
            self.notifications.append(note)
        if self.on_notify:
            self.on_notify(note)

    def reset(self) -> None:
        """Forget notifications and idempotency state. Preview only, so each test run starts clean."""
        with self._lock:
            self.notifications.clear()
            self._seen_events.clear()
            self._seen_versions.clear()
            self._latest.clear()

    def for_member(self, member_id: str) -> list[Notification]:
        with self._lock:
            return [n for n in self.notifications if n.member_id == member_id]


class RedisStream:
    """Redis Streams with a consumer group. Unacknowledged messages idle for `reclaim_ms` are claimed again."""

    def __init__(self, url: str, group: str = "member-gateway", consumer: str = "gateway-1", stream: str = STREAM, reclaim_ms: int = 1000) -> None:
        import redis  # only the compose stack needs the client

        # The sync client's stubs type every command as "Awaitable | value"; this class only uses sync calls.
        self._r: Any = redis.Redis.from_url(url, decode_responses=True)
        self.stream, self.group, self.consumer, self.reclaim_ms = stream, group, consumer, reclaim_ms
        try:
            self._r.xgroup_create(stream, group, id="0", mkstream=True)
        except redis.ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    def read(self, count: int = 10, block_ms: int = 1000) -> list[Message]:
        claimed = self._r.xautoclaim(self.stream, self.group, self.consumer, min_idle_time=self.reclaim_ms, start_id="0-0", count=count)
        entries = list(claimed[1])
        if not entries:
            got = self._r.xreadgroup(self.group, self.consumer, {self.stream: ">"}, count=count, block=block_ms)
            entries = [e for _, items in (got or []) for e in items]
        out = []
        for message_id, fields in entries:
            info = self._r.xpending_range(self.stream, self.group, min=message_id, max=message_id, count=1)
            out.append(Message(message_id, dict(fields), int(info[0]["times_delivered"]) if info else 1))
        return out

    def ack(self, message_id: str) -> None:
        self._r.xack(self.stream, self.group, message_id)

    def dead_letter(self, message: Message, reason: str) -> None:
        self._r.xadd(DEAD_LETTER, {**message.fields, "reason": reason, "source_id": message.id})

    def dead_letters(self) -> list[dict[str, str]]:
        return [dict(f) for _, f in self._r.xrange(DEAD_LETTER)]
