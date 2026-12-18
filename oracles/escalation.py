"""The answer key for critical-value escalation: what a member may see of every version of every
result at any instant, and the state of each result's escalation.

The input is a timeline: the results as they stood when the app started, then the app's starts,
lab-feed deliveries, writes into the store that bypass the feed, clinician actions and reads, in
the order they happened, each with the clock's time then. The clock may go backwards; the replay takes events in the order given. The
answer, for any instant after the last event, is per result: the state, priority, cause, opening
time, deadline and alerts of its latest escalation, how many escalations it has had, and, for
every version the member can reach, the text the member may see or None. A second answer,
reviews_at, is per requisition: what the member reads about its review. A third, plan_of, is what
the member's action plan states, given what each of the member's requisitions reads.

Nothing here comes from app/. Placement comes from oracles.critical.placement_by_code, written
from the clinical rule. The policy is an input. The whole timeline is replayed from its first
event for every question, so no state carries over from one question to the next.

The rules, in the order the replay applies them:

- A start (the app starting, or restarting on the same results) forgets every escalation,
  release, message id and earlier version, as a process with no storage does. Each result's
  current text counts as version 1, or 0 while pending. Every critical current version is then
  alerted at the start's time.
- A delivery with no result text changes nothing, and its message id is not remembered: the feed
  takes finished results only and refuses the message before it reads the id.
- A delivery whose message id was seen since the last start, for this result or any other, changes
  nothing: message ids are remembered per feed consumer, not per result. So does one whose version
  is not newer than the result's current version.
- A store write (a backfill, a migration) puts other text, unit or code in the result's row and
  keeps its version number and name. It alerts nobody by itself; the next read or start does.
- A delivery's text, unit, code and name are placed by placement_by_code, against the details row
  for the sex of the member the result belongs to. A text the app's tier reader is told to fail on
  is placed at priority 1 with the cause "desk_error".
- A release covers what the clinician saw: the version number with its text, unit, code and name. The
  same number with other content is another version, and no release covers it.
- At a start, a delivery and a read, each result's current version is settled. A critical version
  of a result with no open escalation opens one, unless that version was released: an alert to the
  on-call clinician, a deadline of the time plus the priority's window. A version the open
  escalation is already about changes nothing.
- A version in no tier closes an open escalation ("corrected"). A critical version alerts the
  on-call clinician again. An unacknowledged escalation keeps the earlier of its deadline and the
  new one. An acknowledged escalation goes back to alerted with a new deadline, and the backup rule
  counts from the new alert.
- An acknowledgement must name the escalation's current version and priority, and is allowed only
  while it is alerted. A release must name the current version, and is allowed only while it is
  acknowledged. The backup may do either only after the backup was alerted about the current
  alert. Anything else is refused and changes nothing.
- The backup is alerted at the first event or read later than the deadline while the escalation
  is alerted and the backup has not been alerted about the current alert. An acknowledgement at
  the deadline itself is in time.
- The member may see a version when it is in no tier, when it was released, or when the policy
  sets a hold expiry and the instant is at least that long after the version was first alerted.
  Each of those is about the version with its content.
- A requisition is not reviewed while the member may not see the current version of one of its
  results, or while one of its results has an open escalation (a value the hold expiry shows):
  no review date, no physician, not every result available, and a status of RESULTED where it
  was stored as REVIEWED. Otherwise it reads as stored, unless it was stored as REVIEWED
  and a result of it has been released since the last start: then its review is the release made
  last among its results, by the clinician who made it, at that release's time.
- The action plan is read off the member's requisitions as the member reads them. With none there
  are no tests; one still PENDING or IN_PROGRESS means the samples are with the lab; else one
  RESULTED means a clinician is reviewing; else every one is REVIEWED and the plan is ready, or
  blocked while the questionnaire is unfinished, and names the newest of their review times.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Collection, Literal, Mapping, Optional, Union

from oracles.critical import Cause, Placement, Priority, Rules, placement_by_code

State = Literal["none", "alerted", "acknowledged", "released", "corrected"]
Role = Literal["on-call", "backup"]
OPEN_STATES: tuple[State, ...] = ("alerted", "acknowledged")


@dataclass(frozen=True)
class Policy:
    """How long a clinician has to acknowledge each priority, and when a hold ends without a release."""

    acknowledge_within: Mapping[Priority, timedelta]
    hold_expires_after: Optional[timedelta] = None


@dataclass(frozen=True)
class Seed:
    """A result as it stands when the timeline begins."""

    member: str
    requisition: str
    sex: str  # "Male" or "Female": which details row the member's results are read against
    code: str
    name: str
    text: Optional[str]
    unit: Optional[str]


@dataclass(frozen=True)
class Start:
    at: datetime


@dataclass(frozen=True)
class Delivery:
    at: datetime
    result: str
    message_id: str
    version: int
    text: Optional[str]  # None: a message with no result text, which the feed refuses
    unit: Optional[str]
    code: str
    name: str


@dataclass(frozen=True)
class Acknowledge:
    at: datetime
    result: str
    role: Role
    version: int
    tier: Priority


@dataclass(frozen=True)
class Release:
    at: datetime
    result: str
    role: Role
    version: int
    clinician: tuple[str, str]  # the first and last name the roster gives whoever releases


@dataclass(frozen=True)
class Review:
    """What a requisition says about review, stored or as the member reads it."""

    status: str
    reviewed: bool
    all_results_available: bool
    reviewed_at: Optional[datetime]
    physician: Optional[tuple[str, str]]


@dataclass(frozen=True)
class Plan:
    """What the action plan states: its status, and the review time it names."""

    status: str
    reviewed_at: Optional[datetime]


@dataclass(frozen=True)
class StoreWrite:
    """The result's stored row rewritten outside the feed, under the version number it has."""

    at: datetime
    result: str
    text: str
    unit: Optional[str]
    code: str


@dataclass(frozen=True)
class Read:
    """A clinician's read of the escalation list, or a /metrics scrape: the app settles every result and checks for overdue alerts."""

    at: datetime


Event = Union[Start, Delivery, StoreWrite, Acknowledge, Release, Read]


@dataclass(frozen=True)
class Expected:
    """One result at one instant. `state` is the state of the latest escalation, or "none"."""

    state: State
    tier: Optional[Priority]
    cause: Optional[Cause]
    opened_at: Optional[datetime]
    deadline: Optional[datetime]
    alerts: tuple[tuple[Role, datetime], ...]
    backup_alerted: bool
    escalations: int
    held: bool
    member_sees: Optional[str]
    history: tuple[tuple[int, Optional[str]], ...]  # every version the member can reach, oldest first: (number, text or None)


@dataclass(frozen=True)
class _Version:
    """A version as a clinician reads it. Two with the same number and other content are two versions."""

    number: int
    text: Optional[str]
    unit: Optional[str]
    code: str
    name: str


@dataclass
class _Escalation:
    about: _Version
    tier: Priority
    cause: Cause
    opened_at: datetime
    alerted_at: datetime
    deadline: datetime
    alerts: list[tuple[Role, datetime]]
    state: State = "alerted"

    @property
    def open(self) -> bool:
        return self.state in OPEN_STATES

    @property
    def backup_alerted(self) -> bool:
        return any(to == "backup" and at >= self.alerted_at for to, at in self.alerts)


@dataclass
class _Result:
    """One result while a call to expected_at replays the timeline. Never kept after the call."""

    sex: str
    current: _Version
    earlier: list[_Version] = field(default_factory=list)
    latest: Optional[_Escalation] = None
    escalations: int = 0
    released: set[_Version] = field(default_factory=set)
    first_alerted: dict[_Version, datetime] = field(default_factory=dict)
    last_release: Optional[tuple[int, Release]] = None  # the release made last for this result, with its place among the timeline's events


@dataclass(frozen=True)
class Timeline:
    policy: Policy
    rules: Rules
    catalog: Mapping[str, str]  # every catalog biomarker's code and name, for a result whose code no rule has
    seeds: Mapping[str, Seed]
    failing: frozenset[str] = frozenset()  # texts the app's tier reader is made to fail on
    stored_reviews: Mapping[str, Review] = field(default_factory=dict)  # by requisition, as the store holds each when the timeline begins


def _placed(timeline: Timeline, result: _Result, version: _Version) -> Optional[Placement]:
    if version.text is None:
        return None
    if version.text in timeline.failing:
        return Placement(1, "desk_error")
    return placement_by_code(version.code, version.name, version.text, version.unit, result.sex, timeline.rules, timeline.catalog)


def _window(timeline: Timeline, tier: Priority) -> timedelta:
    return timeline.policy.acknowledge_within[tier]


def _note_overdue(result: _Result, at: datetime) -> None:
    latest = result.latest
    if latest is not None and latest.state == "alerted" and not latest.backup_alerted and at > latest.deadline:
        latest.alerts.append(("backup", at))


def _settle(timeline: Timeline, result: _Result, at: datetime) -> None:
    """Bring the result's escalation up to its current version."""
    version = result.current
    placed = _placed(timeline, result, version)
    latest = result.latest
    if latest is None or not latest.open:
        if placed is not None and version not in result.released:
            result.latest = _Escalation(version, placed.tier, placed.cause, at, at, at + _window(timeline, placed.tier), [("on-call", at)])
            result.escalations += 1
            result.first_alerted.setdefault(version, at)
        return
    if latest.about == version:
        return
    latest.about = version
    if placed is None:
        latest.state = "corrected"
        return
    result.first_alerted.setdefault(version, at)
    new_deadline = at + _window(timeline, placed.tier)
    if latest.state == "acknowledged":
        latest.state, latest.alerted_at, latest.deadline = "alerted", at, new_deadline
    else:
        latest.deadline = min(latest.deadline, new_deadline)
    latest.tier, latest.cause = placed.tier, placed.cause
    latest.alerts.append(("on-call", at))


def _start(timeline: Timeline, results: dict[str, _Result], at: datetime) -> None:
    for result in results.values():
        result.current = replace(result.current, number=1 if result.current.text is not None else 0)
        result.earlier, result.latest, result.escalations = [], None, 0
        result.released, result.first_alerted, result.last_release = set(), {}, None
        if result.current.number > 0:
            _settle(timeline, result, at)


def _deliver(timeline: Timeline, result: _Result, event: Delivery, seen: set[str]) -> None:
    if event.text is None:
        return
    fresh = event.message_id not in seen and event.version > result.current.number
    seen.add(event.message_id)
    if not fresh:
        return
    if result.current.number > 0:
        result.earlier.append(result.current)
    result.current = _Version(event.version, event.text, event.unit, event.code, event.name)
    _settle(timeline, result, event.at)


def _may_act(latest: _Escalation, role: Role) -> bool:
    return role == "on-call" or latest.backup_alerted


def _write(result: _Result, event: StoreWrite) -> None:
    if result.current.number == 0:
        raise ValueError(f"a store write rewrites a stored row, and result {event.result!r} has none yet")
    result.current = replace(result.current, text=event.text, unit=event.unit, code=event.code)


def _acknowledge(result: _Result, event: Acknowledge) -> None:
    latest = result.latest
    if latest is not None and latest.state == "alerted" and (event.version, event.tier) == (latest.about.number, latest.tier) and _may_act(latest, event.role):
        latest.state = "acknowledged"


def _release(result: _Result, event: Release, place: int) -> None:
    latest = result.latest
    if latest is not None and latest.state == "acknowledged" and event.version == latest.about.number and _may_act(latest, event.role):
        latest.state = "released"
        result.released.add(latest.about)
        result.last_release = (place, event)


def _sees(timeline: Timeline, result: _Result, version: _Version, instant: datetime) -> Optional[str]:
    if _placed(timeline, result, version) is None or version in result.released:
        return version.text
    expiry, alerted = timeline.policy.hold_expires_after, result.first_alerted.get(version)
    if expiry is not None and alerted is not None and instant >= alerted + expiry:
        return version.text
    return None


def _expected(timeline: Timeline, result: _Result, instant: datetime) -> Expected:
    shown = _sees(timeline, result, result.current, instant)
    held = result.current.text is not None and shown is None
    history = tuple((v.number, _sees(timeline, result, v, instant)) for v in [*result.earlier, result.current] if v.number > 0)
    latest = result.latest
    return Expected(
        state=latest.state if latest else "none",
        tier=latest.tier if latest else None,
        cause=latest.cause if latest else None,
        opened_at=latest.opened_at if latest else None,
        deadline=latest.deadline if latest else None,
        alerts=tuple(latest.alerts) if latest else (),
        backup_alerted=latest.backup_alerted if latest else False,
        escalations=result.escalations,
        held=held,
        member_sees=shown,
        history=history,
    )


def _replayed(timeline: Timeline, events: list[Event], instant: datetime) -> dict[str, _Result]:
    """Every seeded result after all of `events`, which happened in the order given, with the backup alerts due by `instant`."""
    results = {key: _Result(seed.sex, _Version(0, seed.text, seed.unit, seed.code, seed.name)) for key, seed in timeline.seeds.items()}
    seen: set[str] = set()  # message ids since the last start, across every result
    for place, event in enumerate(events):
        for result in results.values():
            _note_overdue(result, event.at)
        if isinstance(event, Start):
            _start(timeline, results, event.at)
            seen.clear()
        elif isinstance(event, Read):
            for result in (r for r in results.values() if r.current.number > 0):
                _settle(timeline, result, event.at)
        elif event.result not in results:
            raise ValueError(f"an event names result {event.result!r}, which has no seed")
        elif isinstance(event, Delivery):
            _deliver(timeline, results[event.result], event, seen)
        elif isinstance(event, StoreWrite):
            _write(results[event.result], event)
        elif isinstance(event, Acknowledge):
            _acknowledge(results[event.result], event)
        else:
            _release(results[event.result], event, place)
    for result in results.values():
        _note_overdue(result, instant)
    return results


def expected_at(timeline: Timeline, events: list[Event], instant: datetime) -> dict[str, Expected]:
    """Every seeded result at `instant`, after all of `events`, which happened in the order given."""
    return {key: _expected(timeline, result, instant) for key, result in _replayed(timeline, events, instant).items()}


def _awaits_clinician(timeline: Timeline, result: _Result, instant: datetime) -> bool:
    """The member may not see the result's current version, or its latest escalation is open: shown by the hold expiry, or
    rewritten out of every tier by a store write no read has settled yet."""
    withheld = result.current.text is not None and _sees(timeline, result, result.current, instant) is None
    return withheld or (result.latest is not None and result.latest.open)


def _review(timeline: Timeline, stored: Review, results: list[_Result], instant: datetime) -> Review:
    """What the member reads about review on a requisition with these results."""
    if any(_awaits_clinician(timeline, result, instant) for result in results):
        return Review("RESULTED" if stored.status == "REVIEWED" else stored.status, False, False, None, None)
    releases = [result.last_release for result in results if result.last_release is not None]
    if stored.status != "REVIEWED" or not releases:
        return stored
    _, last = max(releases, key=lambda release: release[0])
    return Review(stored.status, stored.reviewed, stored.all_results_available, last.at, last.clinician)


def reviews_at(timeline: Timeline, events: list[Event], instant: datetime) -> dict[str, Review]:
    """What the member reads about review on every requisition of timeline.stored_reviews at `instant`, after all of `events`.

    Every result of a requisition that is ever withheld must be among the seeds; a result that is never withheld changes nothing here."""
    results = _replayed(timeline, events, instant)
    of_requisition: dict[str, list[_Result]] = {requisition: [] for requisition in timeline.stored_reviews}
    for key, seed in timeline.seeds.items():
        if seed.requisition not in of_requisition:
            raise ValueError(f"seed {key!r} names requisition {seed.requisition!r}, which has no stored review")
        of_requisition[seed.requisition].append(results[key])
    return {requisition: _review(timeline, timeline.stored_reviews[requisition], members, instant) for requisition, members in of_requisition.items()}


def plan_of(reviews: Collection[Review], questionnaire_finished: bool) -> Plan:
    """The action plan of a member whose requisitions read as `reviews`."""
    if not reviews:
        return Plan("no_tests", None)
    statuses = {review.status for review in reviews}
    if statuses & {"PENDING", "IN_PROGRESS"}:
        return Plan("awaiting_results", None)
    if "RESULTED" in statuses:
        return Plan("awaiting_clinician_review", None)
    newest = max(review.reviewed_at for review in reviews if review.reviewed_at is not None)
    return Plan("ready" if questionnaire_finished else "blocked", newest)
