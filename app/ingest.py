"""Lab result ingestion: the consumer that applies result messages from the lab feed.

A lab sends one message per result version. Delivery is at least once and in no
promised order, so the consumer has four rules:

- A message id it has already applied is a duplicate and changes nothing.
- Each result carries a version. A message whose version is not newer than the
  result's current version is stale and changes nothing, so a late older
  correction cannot overwrite a newer one.
- A newer version replaces the current one. The replaced version is kept in the
  result's history with the fields its row held when it was replaced, so a corrected
  result never loses what the member saw before.
- A message that cannot be parsed, fails the schema, or names a member or
  requisition the store does not have goes to the dead-letter list with a reason.
  So does a message whose result id already belongs to another requisition, of this
  member or of any other: a result id names one result, and a second row under the
  same id would share its version with the first.
  The list keeps the raw bytes for replay but shows only the reason and a hash.

Seeded results count as version 1 when finished and version 0 while pending.

A version is a number and a status from the feed, and the row's own fields as the store holds
them now. A row rewritten outside the feed (a backfill, a migration) keeps its version number and
carries its new fields, so whatever decides on a version (app/escalation.py) decides on what the
row holds.

One planted fault (named in LRD_FAULTS) reproduces a class of feed bug:

- ingest_last_write_wins: the consumer ignores the version and applies every new
  message in arrival order, so an older correction delivered late wins.

Each delivery that reaches a stored result (applied, duplicate or stale) is passed with its
outcome to `on_delivery` when one is set, after the row is stored and after the consumer's lock is
released, so the listener can read versions back without waiting on this lock.
app/escalation.py listens there to alert a clinician at once. The listener does not decide what a
member sees: the hold is decided where results are read (app/member_view.py), so a row is held
from the moment it is listed. An exception from the listener is logged with its type and the
delivery keeps its real outcome: the message was stored, and an error answer would make the lab
resend a message that is a duplicate, which fails the same way for as long as the listener does.
The value stays held and the desk's next reconcile alerts it.

In production this consumer would read a queue. Here `POST /feed/lab-results`
hands each message body to `FeedConsumer.handle`, which is the same code path.
"""

from __future__ import annotations

import hashlib
import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.store import MemberRecord, Store
from generator.member_app import LAB_NAME, PROVIDER_ID

log = logging.getLogger(__name__)

MAX_MESSAGE_BYTES = 64 * 1024
FEED_KEYS = ("questBiomarkerId", "biomarkerName", "dateOfService", "testResult", "measurementUnits", "questReferenceRange", "testResultOutOfRange")
Outcome = Literal["applied", "duplicate", "stale", "dead_lettered"]


class FeedResult(BaseModel):
    """One finished result, in the feed's own field names. Unknown fields are ignored."""

    model_config = ConfigDict(extra="ignore")
    questBiomarkerId: str = Field(min_length=1, max_length=64)
    biomarkerName: str = Field(min_length=1, max_length=200)
    dateOfService: str = Field(min_length=1, max_length=40)
    # The result and range text are checked for length only. Text the app's reader cannot read
    # ("5.4 mg/dL", "Not Estab.") is still applied, and app.logic.shown_flag flags that one result
    # indeterminate. A dead letter here would hide a finished result from the member.
    testResult: str = Field(min_length=1, max_length=200, description="The result text; a finished result always has one")
    measurementUnits: Optional[str] = Field(default=None, max_length=40)
    questReferenceRange: Optional[str] = Field(default=None, max_length=200)
    testResultOutOfRange: bool = Field(description="The lab's own call; a finished result always has one")


class LabResultMessage(BaseModel):
    model_config = ConfigDict(extra="ignore")
    message_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$", description="Idempotency key for this delivery")
    member_id: str = Field(min_length=1, max_length=64)
    requisition_id: str = Field(min_length=1, max_length=64)
    result_id: str = Field(min_length=1, max_length=64)
    version: int = Field(ge=1, le=1_000_000, description="Increases with every new version of this result")
    status: Literal["final", "corrected"]
    result: FeedResult


@dataclass(frozen=True)
class Handled:
    outcome: Outcome
    message_id: Optional[str]
    reason: Optional[str] = None


@dataclass(frozen=True)
class DeadLetter:
    reason: str
    sha256: str
    raw: bytes = field(repr=False)


@dataclass(frozen=True)
class Version:
    version: int
    status: str
    values: dict[str, Any]


def _schema_reason(exc: ValidationError) -> str:
    """Where the message failed, never the values in it: a dead letter can contain a lab value."""
    first = exc.errors()[0]
    where = ".".join(str(p) for p in first.get("loc", ())) or "message"
    return f"schema: {where} {first.get('type', 'invalid')}"


@dataclass
class FeedConsumer:
    store: Store
    faults: frozenset[str] = frozenset()
    dead_letters: list[DeadLetter] = field(default_factory=list)
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
    on_delivery: Optional[Callable[[LabResultMessage, Outcome], None]] = None
    _seen: set[str] = field(default_factory=set)
    _current: dict[tuple[str, str], tuple[int, str]] = field(default_factory=dict)  # (version, status) the feed last applied
    _history: dict[tuple[str, str], list[Version]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def handle(self, raw: bytes) -> Handled:
        if len(raw) > MAX_MESSAGE_BYTES:
            return self._dead(raw, f"too large: over {MAX_MESSAGE_BYTES} bytes", None)
        try:
            msg = LabResultMessage.model_validate_json(raw)
        except ValidationError as exc:
            kinds = {e.get("type") for e in exc.errors()}
            reason = "not JSON" if "json_invalid" in kinds else _schema_reason(exc)
            return self._dead(raw, reason, None)
        with self._lock:
            handled = self._apply(msg, raw)
        if self.on_delivery is not None and handled.outcome != "dead_lettered":
            self._tell(self.on_delivery, msg, handled.outcome)
        return handled

    @staticmethod
    def _tell(listener: Callable[[LabResultMessage, Outcome], None], msg: LabResultMessage, outcome: Outcome) -> None:
        try:
            listener(msg, outcome)
        except Exception as exc:  # any failure: the delivery is stored either way, and its outcome must say so
            # The type only: an exception message can carry the result text.
            log.error("the feed's listener failed with %s on a delivery that was %s; the row is stored and held where it is read", type(exc).__name__, outcome)

    def _dead(self, raw: bytes, reason: str, message_id: Optional[str]) -> Handled:
        with self._lock:
            self.dead_letters.append(DeadLetter(reason, hashlib.sha256(raw).hexdigest(), raw))
        return Handled("dead_lettered", message_id, reason)

    def _find(self, record: MemberRecord, requisition_id: str, result_id: str) -> tuple[Optional[list[dict[str, Any]]], Optional[int]]:
        """(the visit's result list, the existing result's place in it or None). (None, None) when the requisition is unknown.

        With no existing result the list is the one a new row is appended to."""
        for req in record.payload:
            if req.get("id") != requisition_id:
                continue
            visits = req.get("visits") or []
            for visit in visits:
                rows = visit.get("biomarkerResults") or []
                for index, result in enumerate(rows):
                    if result["id"] == result_id:
                        return rows, index
            return (visits[0].setdefault("biomarkerResults", []), None) if visits else (None, None)
        return None, None

    def _apply(self, msg: LabResultMessage, raw: bytes) -> Handled:
        if msg.message_id in self._seen:
            return Handled("duplicate", msg.message_id)
        record = self.store.get(msg.member_id)
        target, index = self._find(record, msg.requisition_id, msg.result_id) if record else (None, None)
        if record is None or target is None:
            self.dead_letters.append(DeadLetter("unroutable: no such member or requisition", hashlib.sha256(raw).hexdigest(), raw))
            return Handled("dead_lettered", msg.message_id, "unroutable: no such member or requisition")
        existing = None if index is None else target[index]
        # The ids in use are the store's (Store.result_id_in_use) and are shared by every consumer
        # on the store. The versions and the message ids already seen are kept per consumer. A
        # correction keeps its row's id and is not checked.
        if existing is None and self.store.result_id_in_use(msg.result_id):
            return self._id_in_use(msg, raw)
        key = (msg.member_id, msg.result_id)
        current = self._version(key, existing)
        if "ingest_last_write_wins" not in self.faults and msg.version <= current.version:
            self._seen.add(msg.message_id)
            return Handled("stale", msg.message_id, f"version {msg.version} is not newer than {current.version}")
        # Variant selected by LRD_FAULTS (ingest_last_write_wins): the version comparison above is skipped.
        values = msg.result.model_dump()
        codes = [{"externalCode": msg.result.questBiomarkerId, "labName": LAB_NAME, "providerId": PROVIDER_ID}]
        # The member routes read the payload from other threads without this consumer's lock. A
        # row's own fields are therefore never changed once the row is listed: a new row is
        # complete before it is listed, and a correction puts a new row in the old one's place in
        # one assignment. A reader that took the old row keeps reading that version. A correction
        # under a code the row lists gives the new row the old row's list of lab codes, the same
        # list object, and no code in app/ changes that list in place. The row is built and put in
        # the list before the history, the version and the message id are recorded, so an
        # exception up to that point leaves the payload and this consumer as they were, and the
        # message can be delivered again.
        if index is None:
            # A result the requisition did not list (a reflex or add-on test). The row gets every
            # field the requisition routes serve. createdAt is the arrival time in UTC to the
            # second, the form the seeded rows have.
            arrived = self.clock()
            if arrived.utcoffset() is None:  # no tzinfo, or a tzinfo that names no offset: Python reads both as local time
                raise ValueError("the feed consumer's clock must return a time with a UTC offset")
            created = utc_to_the_second(arrived)
            # The store adds the row only if the id is still free. Another consumer on this
            # store can have stored the id since the check above.
            if not self.store.add_result(target, {"id": msg.result_id, **values, "biomarkerLabCodes": codes, "createdAt": created}):
                return self._id_in_use(msg, raw)
        else:
            # The row's lab codes follow the code the feed sent: a correction that names another
            # code replaces the codes the row had, and one under a code the row lists keeps them.
            old = target[index]
            listed = [c.get("externalCode") for c in old.get("biomarkerLabCodes") or []]
            row = {**old, **values} if msg.result.questBiomarkerId in listed else {**old, **values, "biomarkerLabCodes": codes}
            target[index] = row
            if current.version > 0:
                self._history.setdefault(key, []).append(current)
        self._current[key] = (msg.version, msg.status)
        self._seen.add(msg.message_id)
        return Handled("applied", msg.message_id)

    def _id_in_use(self, msg: LabResultMessage, raw: bytes) -> Handled:
        """Dead-letter a new result whose id a stored row already has. The caller has the lock.

        The message id is not remembered and no version is recorded, so the message can be replayed."""
        reason = "unroutable: result id belongs to another requisition"
        self.dead_letters.append(DeadLetter(reason, hashlib.sha256(raw).hexdigest(), raw))
        return Handled("dead_lettered", msg.message_id, reason)

    def _version(self, key: tuple[str, str], row: Optional[dict[str, Any]]) -> Version:
        """The row's version: the number and status the feed last applied to it, or the seeded ones, with the row's fields. The caller has the lock."""
        applied = self._current.get(key)
        if applied is not None and row is not None:
            return Version(applied[0], applied[1], stored_fields(row))
        if row is None or row.get("testResult") is None:
            return Version(0, "pending", {})
        return Version(1, "final", stored_fields(row))

    def current(self, member_id: str, result: dict[str, Any]) -> Version:
        with self._lock:
            return self._version((member_id, result["id"]), result)

    def history(self, member_id: str, result_id: str) -> list[Version]:
        """Versions this result had before its current one, oldest first."""
        with self._lock:
            return list(self._history.get((member_id, result_id), []))

    def versions(self, member_id: str, result: dict[str, Any]) -> tuple[Version, list[Version]]:
        """(the result's current version, the versions before it, oldest first), read under one lock.

        A correction is applied either before both are read or after both, so the current
        version is never also among the earlier ones."""
        key = (member_id, result["id"])
        with self._lock:
            return self._version(key, result), list(self._history.get(key, []))


def utc_to_the_second(when: datetime) -> str:
    """A time as the stored payload writes one: UTC, to the second, ending in Z."""
    return when.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def stored_fields(row: dict[str, Any]) -> dict[str, Any]:
    """The feed's fields of a stored row, as the row holds them now."""
    return {key: row.get(key) for key in FEED_KEYS}


def message_schema() -> dict[str, Any]:
    """LabResultMessage's JSON schema with its nested models written in place, for the OpenAPI request body.

    The route reads the raw body so a bad message can be dead-lettered instead of refused, so
    FastAPI cannot add the model to the spec itself.
    """
    schema = LabResultMessage.model_json_schema()
    defs = schema.pop("$defs", {})

    def inline(node: Any) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                return inline(defs[ref.removeprefix("#/$defs/")])
            return {k: inline(v) for k, v in node.items()}
        if isinstance(node, list):
            return [inline(v) for v in node]
        return node

    out: dict[str, Any] = inline(schema)
    return out
