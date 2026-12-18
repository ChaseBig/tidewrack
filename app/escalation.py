"""Critical-value escalation: every critical result is held until a clinician releases it.

The hold is decided where results are read. `EscalationDesk.may_see` answers, for one version of
one result, whether the member may see it, and app/member_view.py asks it for every version every
member route serves. A version whose value places in a critical tier (app/critical_tiers.py) is
held until a clinician releases that version with the content the clinician saw, whether it
arrived through the lab feed, was stored before the app started, is still stored after a restart,
or was written into the store any other way. Nothing has to have happened for a result to be held:
holding is the default.

A release covers content, not a version number. A version's content is a keyed digest
(`content_of`) of what a clinician reads of it: code, name, value, unit and range, as the row holds
them now. A row rewritten outside the feed (a backfill, a migration) keeps its version number and
gets another digest, so it is a new unreleased version: held at once, and alerted at the next
reconcile. The digest is keyed with a random key per desk, so neither the desk nor its audit trail
holds anything a value could be read back from.

Alerts follow the hold. `reconcile` opens an escalation for every critical version that has none:
when the feed applies a version, when the app starts, on every /metrics scrape and whenever a
clinician reads the escalation list. A value written into the store some other way is held from
the moment it is listed and alerted at the next of those. An escalation is an alert to the on-call clinician with its time,
priority, member and result, and an outreach task.

When the desk cannot decide, the result is held. Placing a version never raises: an exception
becomes priority 1 with the cause desk_error, logged with the exception's type and the lab code.
The policy is checked when it is built, so a priority without an acknowledgement window cannot
reach a delivery.

A release is tied to what the clinician acknowledged. The clinician names the version and the
priority they acknowledge, and the version they release; the acknowledgement records the content
it covers. A correction to another critical value, or a rewrite of the row, moves an acknowledged
escalation back to alerted, alerts the on-call clinician again and needs a new acknowledgement.
The backup may act only once the alert has reached the backup.

A release is also the review a requisition names. The desk keeps, for each result, who made the
last release of it and when (`reviews`), and app/member_view.py writes that into the requisition a
member reads once none of its results is held (docs/critical-values.md, "The requisition's review
fields").

TRANSITIONS below is the state machine in one table: every state, every event and every move
allowed between them. Anything the table does not list is refused. Every change is written to an
append-only audit trail that holds no result value.

How long a clinician has to acknowledge, and whether a hold lifts by itself, are the medical
team's decisions. DEFAULT_POLICY below is the one place the app sets them.

There is no timer, and nothing is stored: escalations and releases live in memory. Every desk call
that reads or changes escalations first runs the overdue sweep, and GET /metrics calls it too, so a
Prometheus scrape drives it between requests; may_see reads only the clock. After a restart every critical value is held again and alerted again, released
ones included. docs/critical-values.md lists what a production system needs here.

The planted faults on this path are listed in app.logic.CRITICAL_FAULTS.
"""

from __future__ import annotations

import hashlib
import hmac
import itertools
import json
import logging
import secrets
import threading
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from typing import Any, Callable, Literal, Mapping, Optional

from app.critical_tiers import DESK_ERROR, PRIORITIES, Cause, Placement, Priority, TierBook
from app.ingest import LabResultMessage, Outcome, Version
from app.logic import printable_lab_code
from app.store import MemberRecord, Store

log = logging.getLogger(__name__)

State = Literal["alerted", "acknowledged", "released", "corrected"]
Event = Literal["acknowledge", "release", "correct_out", "correct_critical", "overdue", "hold_expired"]
Role = Literal["on-call", "backup"]
ON_CALL: Role = "on-call"
BACKUP: Role = "backup"
LAB_FEED = "lab-feed"
SYSTEM = "system"
VersionsOf = Callable[[str, dict[str, Any]], tuple[Version, list[Version]]]
# What a clinician reads of a version in the escalation list, and so what a release covers.
CONTENT_FIELDS = ("questBiomarkerId", "biomarkerName", "testResult", "measurementUnits", "questReferenceRange")

# The state machine. Each allowed (state, event) and the state it leads to; every other pair is refused.
TRANSITIONS: Mapping[tuple[State, Event], State] = MappingProxyType({
    ("alerted", "acknowledge"): "acknowledged",
    ("acknowledged", "release"): "released",
    ("alerted", "correct_out"): "corrected",
    ("acknowledged", "correct_out"): "corrected",
    ("alerted", "correct_critical"): "alerted",
    ("acknowledged", "correct_critical"): "alerted",
    ("alerted", "overdue"): "alerted",
    ("alerted", "hold_expired"): "alerted",
    ("acknowledged", "hold_expired"): "acknowledged",
})
# The states no event leaves. An escalation in one of them has its closing time set, and only then.
CLOSED_STATES: frozenset[State] = frozenset({"released", "corrected"})
# What the audit trail says for each event. Opening an escalation is not a transition; it writes OPENED.
AUDIT_ACTIONS: Mapping[Event, str] = MappingProxyType({
    "acknowledge": "acknowledged",
    "release": "released",
    "correct_out": "corrected out of the critical range",
    "correct_critical": "corrected, still critical",
    "overdue": "alerted the backup",
    "hold_expired": "hold expired",
})
OPENED = "opened"


@dataclass(frozen=True)
class EscalationPolicy:
    """acknowledge_within: by priority, how long a clinician has to acknowledge before the backup
    is alerted, measured from the alert. hold_expires_after: how long after a version is alerted
    its hold lifts by itself, or None when only a clinician's release lifts it.

    Checked when built: a window for every priority and no other, every duration above zero."""

    acknowledge_within: Mapping[Priority, timedelta]
    hold_expires_after: Optional[timedelta] = None

    def __post_init__(self) -> None:
        if set(self.acknowledge_within) != set(PRIORITIES):
            raise ValueError(f"the escalation policy needs an acknowledgement window for priorities {PRIORITIES} and no other; it has {sorted(self.acknowledge_within)}")
        short = sorted(tier for tier, window in self.acknowledge_within.items() if window <= timedelta(0))
        if short:
            raise ValueError(f"the acknowledgement window for priority {short[0]} must be longer than zero")
        if self.hold_expires_after is not None and self.hold_expires_after <= timedelta(0):
            raise ValueError("hold_expires_after must be longer than zero, or None")

    def window(self, tier: Priority) -> timedelta:
        return self.acknowledge_within[tier]


# Placeholders until the provider's medical team sets them: priority 1 within an hour, priority 2
# within four, and a held result is shown only after a clinician releases it.
DEFAULT_POLICY = EscalationPolicy(
    acknowledge_within=MappingProxyType({1: timedelta(hours=1), 2: timedelta(hours=4)}),
    hold_expires_after=None,
)


@dataclass(frozen=True)
class Clinician:
    """Who acts, with the role and the name the roster gives them (app/clinician_api.py)."""

    id: str
    role: Role
    fname: str
    lname: str


@dataclass(frozen=True)
class Alert:
    to: Role
    at: datetime


@dataclass(frozen=True)
class Stamp:
    by: str
    at: datetime


@dataclass(frozen=True)
class Review:
    """A release as a requisition states it: who reviewed, and when. `order` counts the desk's releases, so the one
    made last is known when the clock has gone back."""

    fname: str
    lname: str
    at: datetime
    order: int


@dataclass(frozen=True)
class Acknowledgement:
    """What a clinician acknowledged: the version and the priority they were shown, and the content they saw (EscalationDesk.content_of)."""

    by: str
    at: datetime
    version: int
    tier: Priority
    content: str


@dataclass(frozen=True)
class Escalation:
    """One escalation, following one result across its corrections. Replaced whole on every change."""

    id: str
    member_id: str
    result_id: str
    version: int
    content: str  # EscalationDesk.content_of the version's fields: a row rewritten under the same version number gets another
    tier: Priority
    cause: Cause
    opened_at: datetime
    alerted_at: datetime  # when the on-call clinician was last alerted; the backup rule counts from here
    deadline: datetime
    state: State
    alerts: tuple[Alert, ...]
    acknowledged: Optional[Acknowledgement] = None
    released: Optional[Stamp] = None
    closed_at: Optional[datetime] = None
    hold_lifted_at: Optional[datetime] = None

    def __post_init__(self) -> None:
        if (self.state in CLOSED_STATES) != (self.closed_at is not None):
            raise ValueError(f"escalation {self.id} is {self.state} with closed_at {self.closed_at}; only a closed escalation has a closing time")
        if (self.state == "released") != (self.released is not None):
            raise ValueError(f"escalation {self.id} is {self.state}; only a released escalation names who released it")
        if self.state in ("acknowledged", "released") and (self.acknowledged is None or self.acknowledged.content != self.content):
            raise ValueError(f"escalation {self.id} is {self.state}; it needs an acknowledgement of the content it is about")

    @property
    def is_open(self) -> bool:
        return self.state not in CLOSED_STATES

    @property
    def backup_alerted(self) -> bool:
        """True once the backup has been alerted about the alert that stands now."""
        return any(alert.to == BACKUP and alert.at >= self.alerted_at for alert in self.alerts)


@dataclass(frozen=True)
class AuditEntry:
    """One state change. Names the escalation and the version, never the result value."""

    at: datetime
    escalation_id: str
    action: str
    actor: str
    state: State
    version: int
    tier: Priority


@dataclass(frozen=True)
class Counts:
    open: int  # alerted or acknowledged
    overdue: int  # alerted, and the backup alerted about the alert that stands


class EscalationNotFound(LookupError):
    """No escalation has this id."""


class WrongState(ValueError):
    """The escalation is not in a state that allows the action, or not at the version and priority the clinician named."""


class NotYetTheBackups(PermissionError):
    """The backup acted before the alert reached the backup."""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


ResultKey = tuple[str, str]
ContentKey = tuple[str, str, int, str]  # member, result, version number, content digest


class EscalationDesk:
    """Escalations and releases for every member, kept in memory, behind the desk's one lock.

    The desk never holds its lock while it asks the feed consumer for versions, and the consumer
    calls the desk after releasing its own, so the two locks are never held together."""

    def __init__(
        self,
        store: Store,
        versions: VersionsOf,
        tiers: TierBook,
        policy: EscalationPolicy,
        clock: Callable[[], datetime],
        faults: frozenset[str],
        on_acknowledged: Callable[[float], None],
    ) -> None:
        self._store = store
        self._versions = versions
        self._tiers = tiers
        self._policy = policy
        self._clock = clock
        self._faults = faults
        self._on_acknowledged = on_acknowledged
        self._escalations: dict[str, Escalation] = {}
        self._open: dict[ResultKey, str] = {}
        self._released: set[ContentKey] = set()
        self._reviews: dict[ResultKey, Review] = {}  # the release made last for each result
        self._release_order = itertools.count(1)
        self._alerted: dict[ContentKey, datetime] = {}  # when each critical version was first alerted; hold expiry counts from here
        self._content_key = secrets.token_bytes(32)
        self._audit: list[AuditEntry] = []
        self._lock = threading.Lock()

    # --- the hold -----------------------------------------------------------------------------

    def placement(self, record: MemberRecord, values: Mapping[str, Any]) -> Optional[Placement]:
        """Where a version goes. Never raises: when placing it fails, the version is held at priority 1."""
        try:
            return self._tiers.place(values, record.sex.value.title(), self._faults)
        except Exception as exc:
            # Any failure here must hold the value, never show it. The type and the code are logged; the message can carry the text.
            log.error("critical placement failed with %s (%s); held at priority 1", type(exc).__name__, printable_lab_code(values.get("questBiomarkerId")))
            if "critical_desk_error_shows_value" in self._faults:
                return None  # variant selected by LRD_FAULTS: an exception is taken for "not critical"
            return Placement(1, DESK_ERROR)

    def content_of(self, values: Mapping[str, Any]) -> str:
        """A keyed digest of what a clinician reads of a version (CONTENT_FIELDS). Equal for equal content within this desk;
        without the desk's key it says nothing about the value, so it can sit beside the version in the desk and on the clinician routes."""
        if "critical_release_covers_rewritten_row" in self._faults:
            return ""  # variant selected by LRD_FAULTS: every content of a version gets one key, so a release covers a later rewrite
        # default=str: a field a backfill wrote as a number still gets a digest instead of raising in a member read.
        read = json.dumps([values.get(field) for field in CONTENT_FIELDS], default=str)
        return hmac.new(self._content_key, read.encode("utf-8"), hashlib.sha256).hexdigest()

    def describes(self, escalation: Escalation, values: Mapping[str, Any]) -> bool:
        """True when `values` are the content the escalation is about, so a clinician reading them reads what they act on."""
        return self.content_of(values) == escalation.content

    def may_see(self, record: MemberRecord, result_id: str, version: Version) -> bool:
        """Whether the member may see this version of this result, with the content it holds now. Every member surface asks this."""
        placed = self.placement(record, version.values)
        if placed is None or (placed.tier == 2 and "critical_p2_not_held" in self._faults):  # variant selected by LRD_FAULTS: only priority 1 is held
            return True
        key = (record.id, result_id, version.version, self.content_of(version.values))
        with self._lock:
            # No sweep: this answer needs only the time, and a member read asks it once for every row.
            now = self._now()
            if key in self._released:
                return True
            if "critical_seeded_shown" in self._faults:
                # Variant selected by LRD_FAULTS: the hold comes from an escalation the feed opened, not from the value.
                open_id = self._open.get((record.id, result_id))
                return open_id is None or self._escalations[open_id].version != version.version
            return self._expired(key, now)

    def escalation_open(self, member_id: str, result_id: str) -> bool:
        """Whether an escalation of this result is alerted or acknowledged: a clinician has yet to release or a correction to close it.
        A value a policy's hold expiry shows keeps its escalation open."""
        with self._lock:
            return (member_id, result_id) in self._open

    def _expired(self, key: ContentKey, now: datetime) -> bool:
        expiry, alerted = self._policy.hold_expires_after, self._alerted.get(key)
        return expiry is not None and alerted is not None and now >= alerted + expiry

    # --- alerts -------------------------------------------------------------------------------

    def on_delivery(self, message: LabResultMessage, outcome: Outcome) -> None:
        """What the feed consumer calls for each routed delivery, after the row is stored and its lock released."""
        record = self._store.get(message.member_id)
        if record is None:
            raise LookupError(f"the feed routed message {message.message_id} to a member the store does not have")
        if outcome == "applied":
            self._reconcile(record, LAB_FEED, only=message.result_id)
        elif outcome == "duplicate" and "critical_duplicate_opens_alert" in self._faults:
            # Variant selected by LRD_FAULTS: a redelivery is taken for a new arrival.
            row = next(r for r in record.results if r["id"] == message.result_id)
            current, _ = self._versions(record.id, row)
            placed = self.placement(record, current.values)
            if placed is not None:
                with self._lock:
                    self._open_escalation(record.id, message.result_id, current, self.content_of(current.values), placed, LAB_FEED, self._sweep())

    def reconcile(self, record: MemberRecord) -> None:
        """Open, correct or close escalations so every critical version of this member's results has one."""
        if "critical_seeded_shown" not in self._faults:  # variant selected by LRD_FAULTS: only the feed opens alerts
            self._reconcile(record, SYSTEM)

    def reconcile_all(self) -> None:
        for member_id in self._store.ids():
            record = self._store.get(member_id)
            if record is not None:
                self.reconcile(record)

    def _reconcile(self, record: MemberRecord, actor: str, only: Optional[str] = None) -> None:
        current = [(row["id"], self._versions(record.id, row)[0]) for row in record.results if only is None or row["id"] == only]
        placed = [(result_id, version, self.placement(record, version.values)) for result_id, version in current if version.version > 0]
        with self._lock:
            now = self._sweep()
            for result_id, version, placed_as in placed:
                self._settle(record.id, result_id, version, placed_as, actor, now)

    def _settle(self, member_id: str, result_id: str, current: Version, placed: Optional[Placement], actor: str, now: datetime) -> None:
        """Bring one result's escalation up to what its row holds now. The caller has the lock."""
        content = self.content_of(current.values)
        open_id = self._open.get((member_id, result_id))
        if open_id is None:
            if placed is not None and (member_id, result_id, current.version, content) not in self._released:
                self._open_escalation(member_id, result_id, current, content, placed, actor, now)
            return
        escalation = self._escalations[open_id]
        if current.version < escalation.version or (current.version, content) == (escalation.version, escalation.content):
            return  # a read taken before a newer version was settled, or nothing changed
        # A newer version, or the same version number holding other content: a row rewritten outside the feed.
        if placed is None:
            self._correct_out(escalation, current.version, content, actor, now)
        else:
            self._correct_critical(escalation, current.version, content, placed, actor, now)

    def _correct_out(self, escalation: Escalation, version: int, content: str, actor: str, now: datetime) -> None:
        """A version in no tier closes the escalation and shows the value."""
        if "critical_correction_leaves_open" in self._faults:
            return  # variant selected by LRD_FAULTS: the correction is ignored
        self._transition(escalation, "correct_out", actor, now, version=version, content=content)

    def _correct_critical(self, escalation: Escalation, version: int, content: str, placed: Placement, actor: str, now: datetime) -> None:
        """A new critical version alerts the on-call clinician again. Acknowledged: the acknowledgement no longer counts, a new
        deadline runs from now and the backup rule counts from this alert. Not yet acknowledged: the earlier deadline stands."""
        self._alerted.setdefault((escalation.member_id, escalation.result_id, version, content), now)
        if escalation.acknowledged is not None and escalation.state == "acknowledged" and "critical_release_after_worsening" in self._faults:
            # Variant selected by LRD_FAULTS: the acknowledgement stands for the new value.
            stands = replace(escalation.acknowledged, version=version, tier=placed.tier, content=content)
            self._put(replace(escalation, version=version, content=content, tier=placed.tier, cause=placed.cause, acknowledged=stands),
                      AUDIT_ACTIONS["correct_critical"], actor, now)
            return
        due = now + self._policy.window(placed.tier)
        restart = escalation.state == "acknowledged"
        self._transition(
            escalation, "correct_critical", actor, now,
            version=version, content=content, tier=placed.tier, cause=placed.cause, acknowledged=None, hold_lifted_at=None,
            alerts=escalation.alerts + (Alert(ON_CALL, now),),
            alerted_at=now if restart else escalation.alerted_at,
            deadline=due if restart else min(escalation.deadline, due),
        )

    def _open_escalation(self, member_id: str, result_id: str, current: Version, content: str, placed: Placement, actor: str, now: datetime) -> None:
        escalation = Escalation(
            id=f"esc-{len(self._escalations) + 1:04d}",
            member_id=member_id,
            result_id=result_id,
            version=current.version,
            content=content,
            tier=placed.tier,
            cause=placed.cause,
            opened_at=now,
            alerted_at=now,
            deadline=now + self._policy.window(placed.tier),
            state="alerted",
            alerts=(Alert(ON_CALL, now),),
        )
        self._open[(member_id, result_id)] = escalation.id
        self._alerted.setdefault((member_id, result_id, current.version, content), now)
        self._put(escalation, OPENED, actor, now)
        if "critical_value_in_log" in self._faults:
            # Variant selected by LRD_FAULTS: the log line carries the result text.
            log.info("critical escalation %s opened at priority %s (%s): %s", escalation.id, placed.tier, placed.cause, current.values.get("testResult"))
        else:
            log.info("critical escalation %s opened at priority %s (%s)", escalation.id, placed.tier, placed.cause)

    # --- clinician actions ---------------------------------------------------------------------

    def acknowledge(self, escalation_id: str, clinician: Clinician, version: int, tier: Priority) -> Escalation:
        """Acknowledge the version and priority the clinician was shown. Refused when either has moved on."""
        with self._lock:
            now = self._sweep()
            escalation = self._acting(escalation_id, clinician)
            if (version, tier) != (escalation.version, escalation.tier):
                raise WrongState(f"escalation {escalation_id} is at version {escalation.version}, priority {escalation.tier}; "
                                 f"the acknowledgement named version {version}, priority {tier}")
            updated = self._transition(escalation, "acknowledge", clinician.id, now, acknowledged=Acknowledgement(clinician.id, now, version, tier, escalation.content))
            # A clock moved back between the alert and the acknowledgement gives a negative span. Nobody waited less than
            # nothing, and a negative observation would pull the histogram's sum below the time clinicians really waited.
            self._on_acknowledged(max((now - updated.alerted_at).total_seconds(), 0.0))
            return updated

    def release(self, escalation_id: str, clinician: Clinician, version: int) -> Escalation:
        """Show the version the clinician acknowledged, with the content they acknowledged. Refused for any other version."""
        with self._lock:
            now = self._sweep()
            escalation = self._acting(escalation_id, clinician)
            if version != escalation.version:
                raise WrongState(f"escalation {escalation_id} is at version {escalation.version}; the release named version {version}")
            updated = self._transition(escalation, "release", clinician.id, now, released=Stamp(clinician.id, now))
            self._released.add((updated.member_id, updated.result_id, updated.version, updated.content))
            self._reviews[(updated.member_id, updated.result_id)] = Review(clinician.fname, clinician.lname, now, next(self._release_order))
            return updated

    def _acting(self, escalation_id: str, clinician: Clinician) -> Escalation:
        escalation = self._get(escalation_id)
        if clinician.role == BACKUP and not escalation.backup_alerted:
            raise NotYetTheBackups(f"the backup may act on escalation {escalation_id} only after the alert reached the backup")
        return escalation

    # --- reads ---------------------------------------------------------------------------------

    def escalations(self) -> list[Escalation]:
        """Every escalation, oldest first."""
        with self._lock:
            self._sweep()
            return list(self._escalations.values())

    def reviews(self, member_id: str) -> dict[str, Review]:
        """The release made last for each of the member's results, by result id. A restart forgets them with everything else the desk keeps."""
        with self._lock:
            return {result_id: review for (member, result_id), review in self._reviews.items() if member == member_id}

    def member_of(self, escalation_id: str) -> str:
        with self._lock:
            self._sweep()
            return self._get(escalation_id).member_id

    def audit(self, escalation_id: str) -> list[AuditEntry]:
        with self._lock:
            self._sweep()
            self._get(escalation_id)
            return [entry for entry in self._audit if entry.escalation_id == escalation_id]

    def counts(self) -> Counts:
        """The open and the overdue escalations at one instant, under one lock. Overdue is read after the sweep, so an escalation
        past its deadline has had its backup alert, and "alerted with the backup alerted" is exactly "nobody acknowledged in time"."""
        with self._lock:
            self._sweep()
            escalations = list(self._escalations.values())
        return Counts(open=sum(e.is_open for e in escalations), overdue=sum(e.state == "alerted" and e.backup_alerted for e in escalations))

    # --- internals ------------------------------------------------------------------------------

    def _get(self, escalation_id: str) -> Escalation:
        escalation = self._escalations.get(escalation_id)
        if escalation is None:
            raise EscalationNotFound(f"no escalation {escalation_id}")
        return escalation

    def _transition(self, escalation: Escalation, event: Event, actor: str, now: datetime, **changes: Any) -> Escalation:
        """Apply one event through TRANSITIONS: the only place an escalation changes state. `changes` are what the event
        records; the state and the closing time come from the table, so an event that names either is a bug in this module."""
        decided = sorted(set(changes) & {"state", "closed_at"})
        if decided:
            raise ValueError(f"the {event} event names {decided}; only TRANSITIONS sets the state and the closing time")
        state = TRANSITIONS.get((escalation.state, event))
        if state is None:
            raise WrongState(f"escalation {escalation.id} is {escalation.state}; {event.replace('_', ' ')} is not allowed")
        updated = replace(escalation, state=state, closed_at=now if state in CLOSED_STATES else None, **changes)
        if state in CLOSED_STATES:
            del self._open[(updated.member_id, updated.result_id)]
        return self._put(updated, AUDIT_ACTIONS[event], actor, now)

    def _put(self, escalation: Escalation, action: str, actor: str, now: datetime) -> Escalation:
        self._escalations[escalation.id] = escalation
        self._audit.append(AuditEntry(now, escalation.id, action, actor, escalation.state, escalation.version, escalation.tier))
        return escalation

    def _overdue_now(self, escalation: Escalation, now: datetime) -> bool:
        if escalation.state != "alerted" or escalation.backup_alerted:
            return False
        if escalation.tier == 2 and "critical_sweep_skips_priority_2" in self._faults:
            return False  # variant selected by LRD_FAULTS: the sweep looks at priority 1 only
        deadline = escalation.deadline
        if "critical_backup_one_window_late" in self._faults:
            deadline += self._policy.window(escalation.tier)  # variant selected by LRD_FAULTS: the window is added twice
        return now > deadline

    def _now(self) -> datetime:
        now = self._clock()
        if now.utcoffset() is None:
            raise ValueError("the escalation desk's clock must return a time with a UTC offset")
        return now

    def _sweep(self) -> datetime:
        """Alert the backup for every escalation past its deadline, and record every hold that has expired. The caller has the lock."""
        now = self._now()
        for escalation in list(self._escalations.values()):
            if self._overdue_now(escalation, now):
                escalation = self._transition(escalation, "overdue", SYSTEM, now, alerts=escalation.alerts + (Alert(BACKUP, now),))
            key = (escalation.member_id, escalation.result_id, escalation.version, escalation.content)
            if escalation.is_open and escalation.hold_lifted_at is None and self._expired(key, now):
                self._transition(escalation, "hold_expired", SYSTEM, now, hold_lifted_at=now)
        return now

