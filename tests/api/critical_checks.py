"""Checks for critical-value escalation. Each returns a list of violations; empty means it passed.

Every check builds its own app on a fresh seeded store with a clock it moves by hand, sends
results through the lab feed as a lab would, acts as a clinician or a member over HTTP, and
compares what the app shows with things written apart from the app:

- the timeline oracle (oracles/escalation.py), given the same starts, deliveries, clinician
  actions and reads with their times, for each escalation's state, priority, cause, deadline and
  alerts and for what the member may see of every version;
- the same oracle, for what each requisition says about review on the lab app's route and on the
  member-app mirror's, and for what the action plan states;
- the generator's answer key, for which seeded results are held from the start;
- values written out here: the texts, the tiers as the catalog states them, the acknowledgement
  windows, the times and the roster with its names.

These checks need the app in process, because the clock is a Python object the check moves. The
in-process catalog in tests/api/checks.py also runs against a server over HTTP; these do not.
scripts/fault_demo.py runs them with each fault in app.logic.CRITICAL_FAULTS planted, and
tests/api/test_critical_faults.py holds the table of which check catches which fault.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, fields, replace
from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from typing import Any, Callable, Collection, Mapping, Optional

from fastapi.testclient import TestClient

from app.critical_tiers import Placement, Priority, TierBook
from app.escalation import EscalationPolicy
from app.main import create_app
from app.store import MemberRecord, Store, requisition_state, seeded_store
from contracts.member_app import BiomarkerDetail, Critical, validate_details
from generator.catalog import CATALOG, Sex
from generator.member_app import details
from oracles.critical import EVERY_SEX, CriticalRule, Rules, placement_by_code
from oracles.escalation import (
    Acknowledge,
    Delivery,
    Event,
    Expected,
    Plan,
    Policy,
    Read,
    Release,
    Review,
    Role,
    Seed,
    Start,
    StoreWrite,
    Timeline,
    expected_at,
    plan_of,
    reviews_at,
)
from app import local_auth
from tests.critical_cases import CATALOG_CRITICAL, GLUCOSE_TIERS, LDL_TIERS, TRIGLYCERIDES_TIERS

START = datetime(2026, 11, 11, 14, 0, tzinfo=timezone.utc)
WINDOWS: Mapping[Priority, timedelta] = MappingProxyType({1: timedelta(minutes=30), 2: timedelta(minutes=120)})
FEED_TOKEN = "critical-checks-feed-token"
# The roster as app/clinician_api.py states it, typed here: each clinician's role, and the first and last name a requisition
# carries as reviewingPhysician once they have released the last result of it that was held.
ROLES: dict[str, Role] = {"clin-0001": "on-call", "clin-0002": "backup"}
NAMES: dict[str, tuple[str, str]] = {"clin-0001": ("Synthetic", "On-Call Clinician"), "clin-0002": ("Synthetic", "Backup Clinician")}
ON_CALL = "clin-0001"
BACKUP = "clin-0002"
# The two member routes that serve requisitions, by the name a problem is reported under.
LAB_APP, MIRROR = "/members/{id}/requisitions", "/api/v1/requisitions"
# What a requisition says while one of its results is held, whatever review the store has for it.
NOT_REVIEWED = Review(status="RESULTED", reviewed=False, all_results_available=False, reviewed_at=None, physician=None)
# The review the store has for every seeded requisition stored as reviewed (app.store.REVIEWED_AT), and that time as a route prints it.
# Not every result is available: each seeded member has results still pending at the lab.
SEEDED_AS_STORED = Review(status="REVIEWED", reviewed=True, all_results_available=False, reviewed_at=datetime(2026, 8, 30, 15, 0, tzinfo=timezone.utc),
                          physician=("Synthetic", "Clinician"))
STORED_REVIEW_TIME = "2026-08-30T15:00:00Z"
# The action plan of a member one of whose requisitions has a result held: (status, reason, reviewed_at) as the route's JSON states them.
PLAN_WAITS = ("awaiting_clinician_review", "A clinician is reviewing your results.", None)
# The review the store has for the requisition add_reviewed_requisition adds.
FOLLOW_UP_REVIEWED_AT = datetime(2026, 9, 20, 15, 0, tzinfo=timezone.utc)
FOLLOW_UP_AS_STORED = Review(status="REVIEWED", reviewed=True, all_results_available=True, reviewed_at=FOLLOW_UP_REVIEWED_AT, physician=("Synthetic", "Clinician"))
CLINICIAN = {"X-Clinician-Id": ON_CALL}
# Distinct texts, so finding one in a response can only mean the held value leaked.
GLUCOSE_P1 = "437.25"
GLUCOSE_P2 = "263.75"
TRIGLYCERIDES_P2 = "333.25"
TRIGLYCERIDES_P1 = "512.75"
GLUCOSE_NORMAL = "95.5"
# The text the failing tier reader of desk_error_holds_the_value raises on.
FAILING_TEXT = "777.25"
# What a backfill writes over a released glucose: critical, and found nowhere else.
REWRITTEN = "912.5"
# Results held from the start for each seeded member, as (priority 1, priority 2), counted by hand from the rows of
# tests/critical_cases.SEEDED_CASES with LDL and triglycerides added: each of those two has its priority 1 cutoff, a
# value censored above it and a result with no unit, all priority 1. Priority 2 includes the two answers in words that no
# word tier names and the catalog does not accept, hepatitis C RNA "POSITIVE" and the HIV screen's "EQUIVOCAL": both
# biomarkers list their words at priority 2 only. A male member has four more than a female one, because ferritin's
# critical object is on the Male row only.
SEEDED_HELD_MALE = (18, 19)
SEEDED_HELD_FEMALE = (17, 16)
# Three of the five seeded members have their critical results: two male and one female. The first member by id is one
# of the two male ones. The members labelled "reviewed" and "blocked" are seeded with nothing held.
SEEDED_HELD = 2 * sum(SEEDED_HELD_MALE) + sum(SEEDED_HELD_FEMALE)
SEEDED_HELD_AT_PRIORITY_1 = 2 * SEEDED_HELD_MALE[0] + SEEDED_HELD_FEMALE[0]
NO_CHANGES: Mapping[str, Optional[str]] = MappingProxyType({})


@dataclass(frozen=True)
class Kind:
    """A biomarker the checks send, with its critical tiers as the catalog states them, typed here."""

    key: str
    critical: Critical

    @property
    def code(self) -> str:
        return CATALOG[self.key].quest_code

    def rule_for(self, sex: Sex) -> CriticalRule:
        """The answer key's rule for a member of `sex`: these tiers, with the catalog range for that sex, as the app reads it."""
        biomarker = CATALOG[self.key]
        return CriticalRule.from_critical(biomarker.quest_code, biomarker.name, biomarker.unit, self.critical, biomarker.range_text_for(sex),
                                          biomarker.accepted_answers)

    def rules(self, row_sex: str) -> dict[str, CriticalRule]:
        """The rule for each member sex a details row serves, by sex label: both sexes for the row for every sex."""
        sexes = list(Sex) if row_sex == EVERY_SEX else [Sex(row_sex.lower())]
        return {sex.value.title(): self.rule_for(sex) for sex in sexes}


GLUCOSE = Kind("glucose", GLUCOSE_TIERS)
TRIGLYCERIDES = Kind("triglycerides", TRIGLYCERIDES_TIERS)
LDL = Kind("ldl_c", LDL_TIERS)


def _catalog_rules() -> dict[str, dict[str, CriticalRule]]:
    """The answer key's rules for every critical object typed in tests/critical_cases.CATALOG_CRITICAL, by lab code and the member sex
    each details row serves."""
    rules: dict[str, dict[str, CriticalRule]] = {}
    for (key, sex), critical in CATALOG_CRITICAL.items():
        rules.setdefault(CATALOG[key].quest_code, {}).update(Kind(key, critical).rules(sex))
    return rules


RULES: Rules = MappingProxyType(_catalog_rules())
# Every catalog biomarker's code and name: the oracle holds a result whose code and name are in none of them.
CATALOG_NAMES: Mapping[str, str] = MappingProxyType({biomarker.quest_code: biomarker.name for biomarker in CATALOG.values()})


@dataclass
class ManualClock:
    """A clock a test moves by hand. The app reads it through create_app(clock=...)."""

    now: datetime

    def __call__(self) -> datetime:
        return self.now

    def advance(self, by: timedelta) -> None:
        self.now += by


def details_with(fixtures: tuple[Kind, ...]) -> list[BiomarkerDetail]:
    """The catalog's details, with each fixture's tiers on every sex row of its biomarker."""
    tiers = {CATALOG[kind.key].catalog_id: kind.critical for kind in fixtures}
    return [row.model_copy(update={"critical": tiers.get(row.biomarkerId, row.critical)}) for row in validate_details(details())]


class BenchTierBook(TierBook):
    """The catalog's tiers and the bench's fixture tiers, except that placing one of `failing` raises, as a bug in the tier reader would."""

    def __init__(self, failing: frozenset[str], fixtures: tuple[Kind, ...]) -> None:
        super().__init__(details_with(fixtures), CATALOG.values())
        self._failing = failing

    def place(self, values: Mapping[str, Any], sex: str, faults: frozenset[str] = frozenset()) -> Optional[Placement]:
        if values.get("testResult") in self._failing:
            raise RuntimeError("the tier reader failed")
        return super().place(values, sex, faults)


@dataclass(frozen=True)
class Bench:
    """One app process on a store, and what it was started with."""

    client: TestClient
    clock: ManualClock
    store: Store
    faults: frozenset[str]
    policy: EscalationPolicy
    failing: frozenset[str]
    # Tiers the catalog does not state, each standing on a biomarker the catalog leaves untiered, for the app and the oracle alike.
    fixtures: tuple[Kind, ...] = ()

    def restarted(self) -> Bench:
        """A new app process on the same store and clock: escalations and releases are not stored, results are."""
        return replace(self, client=_client(self.store, self.faults, self.clock, self.policy, self.failing, self.fixtures))

    @property
    def rules(self) -> Rules:
        """The answer key's rules for this bench: the catalog's, and each fixture's in place of its biomarker's on every row."""
        return {**RULES, **{kind.code: kind.rules(EVERY_SEX) for kind in self.fixtures}}


def _client(store: Store, faults: frozenset[str], clock: ManualClock, policy: EscalationPolicy, failing: frozenset[str], fixtures: tuple[Kind, ...]) -> TestClient:
    # With neither, the app reads the catalog's tiers itself, as it does when it is deployed.
    tiers = BenchTierBook(failing, fixtures) if failing or fixtures else None
    return TestClient(create_app(store, faults=faults, feed_token=FEED_TOKEN, clock=clock, policy=policy, tiers=tiers))


def bench(
    faults: frozenset[str],
    hold_expires_after: Optional[timedelta] = None,
    windows: Mapping[Priority, timedelta] = WINDOWS,
    failing: frozenset[str] = frozenset(),
    fixtures: tuple[Kind, ...] = (),
) -> Bench:
    """A fresh app on a fresh seeded store, with the clock at START and the given policy, failing texts and fixture tiers."""
    store, clock = seeded_store(), ManualClock(START)
    policy = EscalationPolicy(acknowledge_within=dict(windows), hold_expires_after=hold_expires_after)
    return Bench(_client(store, faults, clock, policy, failing, fixtures), clock, store, faults, policy, failing, fixtures)


def add_reviewed_requisition(record: MemberRecord) -> str:
    """Give the member a second requisition, stored as reviewed and with no result yet; its id.

    The first member's seeded requisition has results held from the start, so a release of one more result can never
    complete its review. A requisition with nothing else held shows what a release does to the review fields."""
    seeded = record.payload[0]
    visit = {**seeded["visits"][0], "id": f"visit-follow-up-{record.id[:8]}", "biomarkerResults": []}
    requisition = {**seeded, "id": f"req-follow-up-{record.id[:8]}", "type": "FOLLOW_UP", "status": "REVIEWED", "reviewed": True, "allResultsAvailable": True,
                   "dateTimeReviewed": "2026-09-20T15:00:00Z", "reviewingPhysician": {"fname": "Synthetic", "lname": "Clinician"}, "visits": [visit]}
    record.payload.append(requisition)
    record.requisitions.append(requisition_state(requisition))
    return str(requisition["id"])


def _when(text: Optional[str]) -> Optional[datetime]:
    return None if text is None else datetime.fromisoformat(text.replace("Z", "+00:00"))


def review_of(requisition: Mapping[str, Any]) -> Review:
    """What a requisition in the member app's shape says about review, in the oracle's terms."""
    physician = requisition["reviewingPhysician"]
    return Review(
        status=requisition["status"],
        reviewed=requisition["reviewed"],
        all_results_available=requisition["allResultsAvailable"],
        reviewed_at=_when(requisition["dateTimeReviewed"]),
        physician=None if physician is None else (physician["fname"], physician["lname"]),
    )


def review_text(review: Optional[Review]) -> str:
    """The five review fields on one line, in the member app's field names; for a requisition the route did not serve, that it is missing."""
    if review is None:
        return "no such requisition"
    when = "null" if review.reviewed_at is None else f"{review.reviewed_at:%Y-%m-%dT%H:%M:%SZ}"
    physician = "null" if review.physician is None else " ".join(review.physician)
    return (f"status {review.status}, reviewed {str(review.reviewed).lower()}, dateTimeReviewed {when}, reviewingPhysician {physician}, "
            f"allResultsAvailable {str(review.all_results_available).lower()}")


def _held_from_the_start(record: MemberRecord, rules: Rules, fed: Collection[str]) -> dict[str, Seed]:
    """The member's seeded results that the oracle places in a tier of `rules`, as seeds by result id. Until each is released
    its requisition is not reviewed. A row with an id in `fed` came through the run's feed and is no seeded result.

    Placed under the bench's rules and not read from the answer key, which knows the catalog's tiers only: a fixture tier
    on a biomarker the catalog leaves untiered holds that biomarker's seeded result with no unit."""
    sex = record.sex.value.title()
    seeds = {
        row["id"]: Seed(member=record.id, requisition=str(requisition["id"]), sex=sex, code=row["questBiomarkerId"], name=row["biomarkerName"],
                        text=row["testResult"], unit=row["measurementUnits"])
        for requisition in record.payload for visit in requisition["visits"] for row in visit["biomarkerResults"]
        if row["testResult"] is not None and row["id"] not in fed
    }
    return {key: seed for key, seed in seeds.items()
            if seed.text is not None and placement_by_code(seed.code, seed.name, seed.text, seed.unit, sex, rules, CATALOG_NAMES) is not None}


@dataclass
class Run:
    """One check's conversation with the app, with every start, delivery, clinician action and read written down for the oracle."""

    bench: Bench
    record: MemberRecord
    events: list[Event] = field(default_factory=list)
    seeds: dict[str, Seed] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.events.append(Start(self.bench.clock.now))

    @property
    def member(self) -> dict[str, str]:
        return {"X-Member-Id": self.record.id}

    def _record_of(self, name: str) -> MemberRecord:
        seed = self.seeds.get(name)
        record = self.record if seed is None else self.bench.store.get(seed.member)
        if record is None:
            raise LookupError(f"result {name!r} names a member the store does not have")
        return record

    def result_id(self, name: str) -> str:
        return f"crit-{name}-{self._record_of(name).id[:8]}"

    def note_read(self) -> None:
        """A clinician's read of the escalation list, or a /metrics scrape, settles every result and runs the overdue sweep, so the
        oracle is told about each one. A member read does neither, so it is not written down."""
        self.events.append(Read(self.bench.clock.now))

    def scrape(self) -> str:
        """GET /metrics, as Prometheus does."""
        self.note_read()
        return self.bench.client.get("/metrics").text

    def rewrite(self, name: str, text: str, fields: Mapping[str, Optional[str]] = NO_CHANGES) -> None:
        """Put a new row in place of the result's stored row, with `text` and `fields`, as a backfill or a migration would: no feed
        message, and the version number stays."""
        row = replace_row(self._record_of(name), self.result_id(name), {"testResult": text, **fields})
        self.events.append(StoreWrite(self.bench.clock.now, name, text, row.get("measurementUnits"), str(row["questBiomarkerId"])))

    def restart(self) -> None:
        self.bench = self.bench.restarted()
        self.events.append(Start(self.bench.clock.now))

    def arrive(self, name: str, kind: Kind, text: Optional[str], version: int = 1, message_id: str = "",
               fields: Mapping[str, Optional[str]] = NO_CHANGES, record: Optional[MemberRecord] = None, requisition: Optional[str] = None) -> str:
        """Send one feed message for the result `name` of `record` (the run's member when None), with `text` as its result (None
        sends a message with no result text) and `fields` in place of the catalog's code, name or unit, into `requisition` (the
        member's seeded one when None); the feed's outcome, or the HTTP status when it was refused."""
        owner = record or self.record
        biomarker = CATALOG[kind.key]
        into = requisition or str(owner.payload[0]["id"])
        self.seeds.setdefault(name, Seed(member=owner.id, requisition=into, sex=owner.sex.value.title(), code=biomarker.quest_code, name=biomarker.name,
                                         text=None, unit=None))
        result_id = self.result_id(name)
        mid = message_id or f"{result_id}-v{version}"
        unit = fields["measurementUnits"] if "measurementUnits" in fields else biomarker.unit
        code = fields.get("questBiomarkerId") or biomarker.quest_code
        biomarker_name = fields.get("biomarkerName") or biomarker.name
        result = {"questBiomarkerId": code, "biomarkerName": biomarker_name, "dateOfService": "2026-11-10", "testResult": text,
                  "measurementUnits": unit, "questReferenceRange": biomarker.range_text, "testResultOutOfRange": True, **fields}
        body = {"message_id": mid, "member_id": owner.id, "requisition_id": self.seeds[name].requisition, "result_id": result_id,
                "version": version, "status": "final" if version == 1 else "corrected", "result": result}
        self.events.append(Delivery(self.bench.clock.now, name, mid, version, text, unit, code, biomarker_name))
        response = self.bench.client.post("/feed/lab-results", json=body, headers={"X-Feed-Token": FEED_TOKEN})
        return str(response.json().get("outcome")) if response.status_code == 202 else f"HTTP {response.status_code}"

    def advance(self, minutes: float) -> None:
        self.bench.clock.advance(timedelta(minutes=minutes))

    def escalations(self, name: str) -> list[dict[str, Any]]:
        self.note_read()
        listed = self.bench.client.get("/clinician/escalations", headers=CLINICIAN).json()
        return [e for e in listed if e["result_id"] == self.result_id(name)]

    def latest(self, name: str) -> Optional[dict[str, Any]]:
        mine = self.escalations(name)
        return mine[-1] if mine else None

    def require_latest(self, name: str) -> dict[str, Any]:
        """The result's latest escalation; a check that needs one stops here when there is none, with the reason."""
        latest = self.latest(name)
        if latest is None:
            raise LookupError(f"result {name!r} has no escalation")
        return latest

    def clinician(self, name: str, action: str, who: str = ON_CALL, version: Optional[int] = None, tier: Optional[Priority] = None) -> int:
        """Acknowledge or release the result's latest escalation as `who`, naming the version and priority the
        list shows unless told otherwise; the HTTP status. LookupError when the result has no escalation."""
        latest = self.require_latest(name)
        version = latest["version"] if version is None else version
        tier = latest["tier"] if tier is None else tier
        at = self.bench.clock.now
        if action == "acknowledge":
            self.events.append(Acknowledge(at, name, ROLES[who], version, tier))
            body: dict[str, int] = {"version": version, "tier": tier}
        else:
            self.events.append(Release(at, name, ROLES[who], version, NAMES[who]))
            body = {"version": version}
        return self.bench.client.post(f"/clinician/escalations/{latest['id']}/{action}", json=body, headers={"X-Clinician-Id": who}).status_code

    def row(self, name: str) -> Optional[dict[str, Any]]:
        record = self._record_of(name)
        rows = self.bench.client.get(f"/members/{record.id}/results", headers={"X-Member-Id": record.id}).json()
        return next((r for r in rows if r["id"] == self.result_id(name)), None)

    def history(self, name: str) -> tuple[tuple[int, Optional[str]], ...]:
        """(version, what the member sees) for every version the history route lists, oldest first; () before the result exists."""
        record = self._record_of(name)
        response = self.bench.client.get(f"/members/{record.id}/results/{self.result_id(name)}/history", headers={"X-Member-Id": record.id})
        if response.status_code == 404:
            return ()
        response.raise_for_status()
        body = response.json()
        return tuple((v["version"], v["display"]) for v in [*body["earlier"], body["current"]])

    def observed(self) -> dict[str, Expected]:
        """What the app shows for every result the run sent, right now, in the oracle's own terms."""
        self.note_read()
        listed = self.bench.client.get("/clinician/escalations", headers=CLINICIAN).json()
        rows: dict[str, dict[str, Any]] = {}
        for member_id in {seed.member for seed in self.seeds.values()}:
            rows.update({r["id"]: r for r in self.bench.client.get(f"/members/{member_id}/results", headers={"X-Member-Id": member_id}).json()})
        return {name: self._observed(name, [e for e in listed if e["result_id"] == self.result_id(name)], rows.get(self.result_id(name))) for name in self.seeds}

    def _observed(self, name: str, mine: list[dict[str, Any]], row: Optional[dict[str, Any]]) -> Expected:
        latest = mine[-1] if mine else None
        held = bool(row and row["held"])
        alerts = tuple((a["to"], datetime.fromisoformat(a["at"])) for a in latest["alerts"]) if latest else ()
        return Expected(
            state=latest["state"] if latest else "none",
            tier=latest["tier"] if latest else None,
            cause=latest["cause"] if latest else None,
            opened_at=datetime.fromisoformat(latest["opened_at"]) if latest else None,
            deadline=datetime.fromisoformat(latest["deadline"]) if latest else None,
            alerts=alerts,
            backup_alerted=_backup_alerted(latest),
            escalations=len(mine),
            held=held,
            member_sees=None if (held or row is None) else row["display"],
            history=self.history(name),
        )

    def _members(self) -> list[MemberRecord]:
        """The run's member and every other member it sent a result for."""
        ids = {self.record.id} | {seed.member for seed in self.seeds.values()}
        return [record for record in map(self.bench.store.get, sorted(ids)) if record is not None]

    def _timeline(self) -> Timeline:
        """The oracle's input: the run's results, and every stored result of the same members that the oracle holds from the start."""
        policy = Policy(acknowledge_within=self.bench.policy.acknowledge_within, hold_expires_after=self.bench.policy.hold_expires_after)
        stored: dict[str, Review] = {}
        seeds: dict[str, Seed] = {}
        fed = {self.result_id(name) for name in self.seeds}
        for record in self._members():
            seeds.update(_held_from_the_start(record, self.bench.rules, fed))
            stored.update({str(requisition["id"]): review_of(requisition) for requisition in record.payload})
        return Timeline(policy, self.bench.rules, CATALOG_NAMES, {**seeds, **self.seeds}, self.bench.failing, stored)

    def expected(self) -> dict[str, Expected]:
        """The oracle's answer for every result the run sent."""
        answers = expected_at(self._timeline(), self.events, self.bench.clock.now)
        return {name: answers[name] for name in self.seeds}

    def expected_reviews(self) -> dict[str, Review]:
        """The oracle's answer for every requisition of the run's members, by requisition id."""
        return reviews_at(self._timeline(), self.events, self.bench.clock.now)

    def observed_reviews(self) -> dict[str, dict[str, Review]]:
        """What each member route that serves requisitions says about review right now: route, then requisition id."""
        client = self.bench.client
        seen: dict[str, dict[str, Review]] = {LAB_APP: {}, MIRROR: {}}
        for record in self._members():
            bearer = {"Authorization": f"Bearer {local_auth.mint(record.id)}"}
            served = {LAB_APP: client.get(f"/members/{record.id}/requisitions", headers={"X-Member-Id": record.id}), MIRROR: client.get(MIRROR, headers=bearer)}
            for route, response in served.items():
                response.raise_for_status()
                seen[route].update({str(requisition["id"]): review_of(requisition) for requisition in response.json()})
        return seen

    def action_plan(self, record: MemberRecord) -> dict[str, Any]:
        """The body of the member's GET /members/{id}/action-plan, read as the member."""
        response = self.bench.client.get(f"/members/{record.id}/action-plan", headers={"X-Member-Id": record.id})
        response.raise_for_status()
        return dict(response.json())

    def observed_plan(self, record: MemberRecord) -> Plan:
        """What the member's action plan states right now, in the oracle's terms."""
        body = self.action_plan(record)
        return Plan(body["status"], _when(body["reviewed_at"]))

    def _plan_disagreements(self, reviews: Mapping[str, Review], when: float) -> list[str]:
        problems = []
        for record in self._members():
            want = plan_of([reviews[str(requisition["id"])] for requisition in record.payload], not record.incomplete_questionnaire_sections)
            problems += [f"/members/{{id}}/action-plan of member {record.id[:8]} at +{when:g} min: {problem}" for problem in _differences(self.observed_plan(record), want)]
        return problems

    def disagreements(self) -> list[str]:
        """Every place the app and the timeline oracle disagree right now: field by field of the oracle's answer for each result
        the run sent, of what each requisition says about review on each route that serves one, and of what each member's
        action plan states."""
        when = (self.bench.clock.now - START).total_seconds() / 60
        problems = []
        observed = self.observed()
        for name, want in self.expected().items():
            problems += [f"{name} at +{when:g} min: {problem}" for problem in _differences(observed[name], want)]
        reviews = self.expected_reviews()
        for route, served in self.observed_reviews().items():
            if set(served) != set(reviews):
                problems.append(f"{route} at +{when:g} min: serves requisitions {sorted(served)}, the store has {sorted(reviews)}")
            for requisition in sorted(set(served) & set(reviews)):
                problems += [f"{route}, requisition {requisition[:12]} at +{when:g} min: {problem}" for problem in _differences(served[requisition], reviews[requisition])]
        return problems + self._plan_disagreements(reviews, when)


def _differences(got: Any, want: Any) -> list[str]:
    """Each field of the oracle's answer `want` that the app's `got` has another value for."""
    return [f"{f.name.replace('_', ' ')} is {getattr(got, f.name)!r}, the oracle says {getattr(want, f.name)!r}"
            for f in fields(want) if getattr(got, f.name) != getattr(want, f.name)]


def _backup_alerted(latest: Optional[dict[str, Any]]) -> bool:
    """A backup alert counts when it went out at or after the alert that now needs an acknowledgement."""
    if latest is None:
        return False
    standing = datetime.fromisoformat(latest["alerted_at"])
    return any(a["to"] == "backup" and datetime.fromisoformat(a["at"]) >= standing for a in latest["alerts"])


def replace_row(record: MemberRecord, result_id: str, changes: Mapping[str, Optional[str]]) -> dict[str, Any]:
    """Put a new dict with `changes` in place of the stored row `result_id`, the way a backfill rewrites a row; the new row."""
    for visit in (v for req in record.payload for v in req.get("visits") or []):
        rows = visit.get("biomarkerResults") or []
        for index, row in enumerate(rows):
            if row["id"] == result_id:
                rows[index] = {**row, **changes}
                return rows[index]
    raise LookupError(f"member {record.id} has no stored row {result_id} to rewrite")


def member_surfaces(run: Run, record: Optional[MemberRecord] = None) -> dict[str, str]:
    """The text of every member-facing response of `record` (the run's member when None), by route, with the history of each result the run sent."""
    owner = record or run.record
    client, member = run.bench.client, {"X-Member-Id": owner.id}
    bearer = {"Authorization": f"Bearer {local_auth.mint(owner.id)}"}
    texts = {path: client.get(f"/members/{owner.id}{path}", headers=member).text for path in ("/results", "/requisitions", "/ai-summary", "/action-plan")}
    for name, seed in run.seeds.items():
        if seed.member == owner.id:
            texts[f"/results/{run.result_id(name)}/history"] = client.get(f"/members/{owner.id}/results/{run.result_id(name)}/history", headers=member).text
    for path in ("/api/v1/requisitions", "/api/v1/results-report"):
        texts[path] = client.get(path, headers=bearer).text
    return texts


def _leaks(surfaces: dict[str, str], values: tuple[str, ...]) -> list[str]:
    return [f"{path} shows the held value {value}" for path, text in surfaces.items() for value in values if value in text]


def _absent_before(run: Run, values: tuple[str, ...]) -> list[str]:
    """The scan for a held value means something only if the value was nowhere before it arrived."""
    return [f"{path} already shows {value} before it arrived; pick another text" for path, text in member_surfaces(run).items() for value in values if value in text]


def _first_member(fresh: Bench) -> Run:
    record = fresh.store.get(fresh.store.ids()[0])
    if record is None:
        raise LookupError("the seeded store has no members")
    return Run(fresh, record)


def labelled(fresh: Bench, label: str) -> MemberRecord:
    """The seeded member with `label` (app.store.SEEDED_MEMBERS) in the bench's store."""
    record = next((record for record in map(fresh.store.get, fresh.store.ids()) if record is not None and record.label == label), None)
    if record is None:
        raise LookupError(f"the seeded store has no member labelled {label!r}")
    return record


def _row_problem(run: Run, name: str, held: bool, display: Optional[str]) -> list[str]:
    row = run.row(name)
    got = None if row is None else (row["held"], row["display"])
    return [] if got == (held, display) else [f"{name}: (held, display) is {got!r}; expected {(held, display)!r}"]


def critical_result_is_held_on_the_results_page(faults: frozenset[str]) -> list[str]:
    """A priority 1 and a priority 2 result each show as a placeholder row, and the member's other rows do not change."""
    run = _first_member(bench(faults))
    before = run.bench.client.get(f"/members/{run.record.id}/results", headers=run.member).json()
    run.arrive("glucose", GLUCOSE, GLUCOSE_P1)
    run.arrive("triglycerides", TRIGLYCERIDES, TRIGLYCERIDES_P2)
    after = run.bench.client.get(f"/members/{run.record.id}/results", headers=run.member).json()
    problems = run.disagreements()
    for name, biomarker, tier in (("glucose", "Glucose", 1), ("triglycerides", "Triglycerides", 2)):
        placeholder = {"id": run.result_id(name), "name": biomarker, "display": None, "unit": None, "reference_range": None, "flag": None,
                       "lab_out_of_range": None, "unjudged_reason": None, "held": True}
        row = next((r for r in after if r["id"] == run.result_id(name)), None)
        if row is None or {k: row.get(k) for k in placeholder} != placeholder:
            problems.append(f"{biomarker} at priority {tier}: row is {row!r}, expected the placeholder")
    new_ids = {run.result_id("glucose"), run.result_id("triglycerides")}
    if [r for r in after if r["id"] not in new_ids] != before:
        problems.append("the member's other result rows changed when a critical result arrived")
    return problems


def held_value_reaches_no_member_surface(faults: frozenset[str]) -> list[str]:
    """While held, neither value is on any member route; after release, the released one is on the results page."""
    run = _first_member(bench(faults))
    values = (GLUCOSE_P1, TRIGLYCERIDES_P2)
    problems = _absent_before(run, values)
    run.arrive("glucose", GLUCOSE, GLUCOSE_P1)
    run.arrive("triglycerides", TRIGLYCERIDES, TRIGLYCERIDES_P2)
    problems += _leaks(member_surfaces(run), values)
    latest = run.require_latest("glucose")
    for action in ("acknowledge", "release"):
        refused = run.bench.client.post(f"/clinician/escalations/{latest['id']}/{action}", json={"version": 1, "tier": 1}, headers=run.member)
        problems += [f"the member's refused {action} shows the held value {v}" for v in values if v in refused.text]
    run.advance(5)
    run.clinician("glucose", "acknowledge")
    run.clinician("glucose", "release")
    problems += run.disagreements()
    problems += _row_problem(run, "glucose", False, GLUCOSE_P1)
    problems += _leaks(member_surfaces(run), (TRIGLYCERIDES_P2,))
    return problems


def alert_deadline_runs_from_arrival(faults: frozenset[str]) -> list[str]:
    """Each alert carries its priority and a deadline of arrival plus that priority's window, whatever time passes after."""
    run = _first_member(bench(faults))
    run.arrive("glucose", GLUCOSE, GLUCOSE_P1)
    run.advance(10)
    run.arrive("triglycerides", TRIGLYCERIDES, TRIGLYCERIDES_P2)
    run.advance(15)
    problems = run.disagreements()
    want = {"glucose": (1, "2026-11-11T14:30:00Z", "2026-11-11T14:00:00Z"), "triglycerides": (2, "2026-11-11T16:10:00Z", "2026-11-11T14:10:00Z")}
    for name, (tier, deadline, opened) in want.items():
        latest = run.latest(name)
        got = None if latest is None else (latest["tier"], latest["deadline"], latest["opened_at"], latest["alerts"])
        if got != (tier, deadline, opened, [{"to": "on-call", "at": opened}]):
            problems.append(f"{name}: (tier, deadline, opened, alerts) is {got!r}; expected {(tier, deadline, opened, [{'to': 'on-call', 'at': opened}])!r}")
    run.clinician("triglycerides", "acknowledge")
    latest = run.latest("triglycerides")
    if latest is None or latest["deadline"] != "2026-11-11T16:10:00Z":
        problems.append(f"after acknowledgement the priority 2 deadline is {latest and latest['deadline']!r}; it stays 2026-11-11T16:10:00Z")
    return problems


def _overdue_metric(run: Run) -> list[str]:
    return [line for line in run.scrape().splitlines() if line.startswith("lab_results_critical_escalations_overdue ")]


def overdue_alert_goes_to_the_backup(faults: frozenset[str]) -> list[str]:
    """Each priority's alert goes to the backup one minute after its own deadline, not before; an acknowledged one leaves the overdue count."""
    run = _first_member(bench(faults))
    run.arrive("glucose", GLUCOSE, GLUCOSE_P1)
    run.arrive("triglycerides", TRIGLYCERIDES, TRIGLYCERIDES_P2)
    run.advance(30)
    problems = run.disagreements()
    run.advance(1)
    problems += run.disagreements()
    glucose = run.latest("glucose")
    want = [{"to": "on-call", "at": "2026-11-11T14:00:00Z"}, {"to": "backup", "at": "2026-11-11T14:31:00Z"}]
    if (glucose and glucose["alerts"]) != want:
        problems.append(f"priority 1 alerts one minute past its deadline are {glucose and glucose['alerts']!r}; expected {want!r}")
    # The seeded priority 1 results were alerted at the start too, so they are overdue with glucose; the seeded priority 2 ones are not yet.
    if _overdue_metric(run) != [f"lab_results_critical_escalations_overdue {SEEDED_HELD_AT_PRIORITY_1 + 1}.0"]:
        problems.append(f"the overdue metric reads {_overdue_metric(run)!r}; {SEEDED_HELD_AT_PRIORITY_1 + 1} escalations are overdue")
    run.clinician("glucose", "acknowledge")
    if _overdue_metric(run) != [f"lab_results_critical_escalations_overdue {SEEDED_HELD_AT_PRIORITY_1}.0"]:
        problems.append(f"after a late acknowledgement the overdue metric reads {_overdue_metric(run)!r}; an acknowledged escalation is not overdue")
    run.advance(90)
    problems += run.disagreements()
    triglycerides = run.latest("triglycerides")
    want = [{"to": "on-call", "at": "2026-11-11T14:00:00Z"}, {"to": "backup", "at": "2026-11-11T16:01:00Z"}]
    if (triglycerides and triglycerides["alerts"]) != want:
        problems.append(f"priority 2 alerts one minute past its deadline are {triglycerides and triglycerides['alerts']!r}; expected {want!r}")
    return problems


def redelivery_opens_no_second_alert(faults: frozenset[str]) -> list[str]:
    """The same feed message delivered twice opens one escalation with one alert."""
    run = _first_member(bench(faults))
    outcomes = [run.arrive("glucose", GLUCOSE, GLUCOSE_P1, message_id="dup-1"), run.arrive("glucose", GLUCOSE, GLUCOSE_P1, message_id="dup-1")]
    problems = [] if outcomes == ["applied", "duplicate"] else [f"feed outcomes {outcomes!r}; expected ['applied', 'duplicate']"]
    problems += run.disagreements()
    on_call = [a for e in run.escalations("glucose") for a in e["alerts"] if a["to"] == "on-call"]
    if len(on_call) != 1:
        problems.append(f"{len(on_call)} on-call alerts for one result delivered twice; expected 1")
    return problems


def correction_moves_the_escalation(faults: frozenset[str]) -> list[str]:
    """A critical correction alerts again and keeps the earlier deadline; a correction out of range closes the escalation and shows the value."""
    run = _first_member(bench(faults))
    run.arrive("triglycerides", TRIGLYCERIDES, TRIGLYCERIDES_P2)
    run.arrive("glucose", GLUCOSE, GLUCOSE_P1)
    run.advance(10)
    run.arrive("triglycerides", TRIGLYCERIDES, TRIGLYCERIDES_P1, version=2)
    run.arrive("glucose", GLUCOSE, GLUCOSE_P2, version=2)
    problems = run.disagreements()
    expected = {"triglycerides": ("alerted", 2, 1, "2026-11-11T14:40:00Z"), "glucose": ("alerted", 2, 2, "2026-11-11T14:30:00Z")}
    for name, want in expected.items():
        latest = run.latest(name)
        got = latest and (latest["state"], latest["version"], latest["tier"], latest["deadline"])
        if got != want:
            problems.append(f"{name} after a critical correction: (state, version, tier, deadline) is {got!r}; expected {want!r}")
    run.advance(5)
    run.arrive("triglycerides", TRIGLYCERIDES, "180.5", version=3)
    problems += run.disagreements()
    latest = run.latest("triglycerides")
    closed = None if latest is None else (latest["state"], latest["closed_at"], latest["outreach_closed_at"], latest["closed_reason"])
    want_closed = ("corrected", "2026-11-11T14:15:00Z", "2026-11-11T14:15:00Z", "corrected out of the critical range")
    if closed != want_closed:
        problems.append(f"after a correction out of range: {closed!r}; expected {want_closed!r}")
    if latest is not None:
        actions = [entry["action"] for entry in run.bench.client.get(f"/clinician/escalations/{latest['id']}/audit", headers=CLINICIAN).json()]
        if actions != ["opened", "corrected, still critical", "corrected out of the critical range"]:
            problems.append(f"audit actions {actions!r}")
    return problems


def only_a_clinician_acknowledges_and_releases(faults: frozenset[str]) -> list[str]:
    """Members, callers with no role and ids that only resemble a roster id get 403 on every clinician route; the backup
    may not act before the alert reaches the backup; the on-call clinician acknowledges, then releases, and the audit says who and when."""
    run = _first_member(bench(faults))
    run.arrive("glucose", GLUCOSE, GLUCOSE_P1)
    latest = run.latest("glucose")
    if latest is None:
        return ["no escalation opened for a priority 1 glucose"]
    client, path = run.bench.client, f"/clinician/escalations/{latest['id']}"
    other = next(i for i in run.bench.store.ids() if i != run.record.id)
    callers: tuple[tuple[str, dict[str, str]], ...] = (
        ("the member", run.member), ("another member", {"X-Member-Id": other}), ("a caller with no role", {}),
        ("a roster id in capitals", {"X-Clinician-Id": "CLIN-0001"}), ("a roster id with a space", {"X-Clinician-Id": " clin-0001"}),
    )
    routes = (("GET", "/clinician/escalations", None), ("GET", f"{path}/audit", None), ("POST", f"{path}/acknowledge", {"version": 1, "tier": 1}))
    problems = [
        f"{who}: {method} {route} answered {status}; expected 403"
        for who, headers in callers
        for method, route, body in routes
        if (status := client.request(method, route, headers=headers, json=body).status_code) != 403
    ]
    if (early := run.clinician("glucose", "release")) != 409:
        problems.append(f"release before acknowledgement answered {early}; expected 409")
    if (backup := run.clinician("glucose", "acknowledge", who="clin-0002")) != 403:
        problems.append(f"the backup acknowledged before the alert reached the backup: {backup}; expected 403")
    run.advance(3)
    if run.clinician("glucose", "acknowledge") != 200:
        problems.append("the on-call clinician could not acknowledge")
    for who, headers in callers:
        status = client.post(f"{path}/release", json={"version": 1}, headers=headers).status_code
        if status != 403:
            problems.append(f"{who}: release of an acknowledged escalation answered {status}; expected 403")
    problems += run.disagreements()
    run.advance(2)
    if run.clinician("glucose", "release") != 200:
        problems.append("the on-call clinician could not release")
    problems += run.disagreements()
    trail = [(e["action"], e["actor"], e["at"], e["version"]) for e in client.get(f"{path}/audit", headers=CLINICIAN).json()]
    want = [("opened", "lab-feed", "2026-11-11T14:00:00Z", 1), ("acknowledged", ON_CALL, "2026-11-11T14:03:00Z", 1), ("released", ON_CALL, "2026-11-11T14:05:00Z", 1)]
    if trail != want:
        problems.append(f"audit trail {trail!r}; expected {want!r}")
    return problems


class _ListHandler(logging.Handler):
    def __init__(self, sink: Callable[[str], None]) -> None:
        super().__init__(level=logging.DEBUG)
        self._sink = sink

    def emit(self, record: logging.LogRecord) -> None:
        self._sink(record.getMessage())


class _LogLines:
    """Every log line written while the block runs, at every level."""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def __enter__(self) -> list[str]:
        self._handler = _ListHandler(self.lines.append)
        root = logging.getLogger()
        self._level = root.level
        root.addHandler(self._handler)
        root.setLevel(logging.DEBUG)
        return self.lines

    def __exit__(self, *exc: object) -> None:
        root = logging.getLogger()
        root.removeHandler(self._handler)
        root.setLevel(self._level)


def held_value_stays_out_of_logs_and_metrics(faults: frozenset[str]) -> list[str]:
    """No log line, metric line or audit entry carries a held value, and the opening is logged."""
    with _LogLines() as lines:
        run = _first_member(bench(faults))
        run.arrive("glucose", GLUCOSE, GLUCOSE_P1)
        run.arrive("triglycerides", TRIGLYCERIDES, TRIGLYCERIDES_P2)
        run.advance(31)
        run.clinician("triglycerides", "acknowledge")
        latest = run.require_latest("glucose")
        metrics = run.scrape()
        audit = run.bench.client.get(f"/clinician/escalations/{latest['id']}/audit", headers=CLINICIAN).text
    values = (GLUCOSE_P1, TRIGLYCERIDES_P2)
    problems = [f"a log line shows the held value {v}: {line[:80]!r}" for line in lines for v in values if v in line]
    problems += [f"/metrics shows the held value {v}" for v in values if v in metrics]
    problems += [f"the audit trail shows the held value {v}" for v in values if v in audit]
    opened = f"critical escalation {latest['id']} opened at priority 1"
    if not any(opened in line for line in lines):
        problems.append(f"no log line says {opened!r}, so the scan above read nothing")
    return problems


def seeded_critical_results_are_held_and_alerted(faults: frozenset[str]) -> list[str]:
    """Every result the answer key holds from the start is a placeholder before anything arrives, and has an alert opened at the start
    at the priority counted by hand."""
    run = _first_member(bench(faults))
    held = {e.result_id for e in run.record.expectations if e.held}
    if len(held) != sum(SEEDED_HELD_MALE):
        return [f"the answer key holds {len(held)} of this member's results; {sum(SEEDED_HELD_MALE)} were counted for a male member"]
    rows = {r["id"]: r for r in run.bench.client.get(f"/members/{run.record.id}/results", headers=run.member).json()}
    problems = [f"seeded result {rid} shows {rows[rid]['display']!r}; it is critical and nobody released it" for rid in sorted(held) if rows[rid]["held"] is not True]
    run.note_read()
    listed = run.bench.client.get("/clinician/escalations", headers=CLINICIAN).json()
    alerted = {e["result_id"]: e for e in listed if e["member_id"] == run.record.id}
    if set(alerted) != held:
        problems.append(f"alerts open for {len(alerted)} of this member's results; the answer key holds {len(held)}: missing {sorted(held - set(alerted))[:3]}")
    late = [e["id"] for e in alerted.values() if e["opened_at"] != "2026-11-11T14:00:00Z"]
    if late:
        problems.append(f"{late[:3]} were not opened when the app started")
    by_tier = tuple(sum(e["tier"] == tier for e in alerted.values()) for tier in (1, 2))
    if by_tier != SEEDED_HELD_MALE:
        problems.append(f"this member's alerts at (priority 1, priority 2) number {by_tier}; {SEEDED_HELD_MALE} were counted by hand")
    requisitions = run.bench.client.get(f"/members/{run.record.id}/requisitions", headers=run.member).json()
    listed_ids = {r["id"] for q in requisitions for v in q["visits"] for r in v["biomarkerResults"]}
    return problems + [f"/requisitions lists held seeded result {rid}" for rid in sorted(held & listed_ids)]


def history_shows_no_unreleased_critical_version(faults: frozenset[str]) -> list[str]:
    """A critical value corrected twice and then out of range: the history lists every version and shows none of the critical ones."""
    run = _first_member(bench(faults))
    problems = _absent_before(run, (GLUCOSE_P1, "612.5"))
    run.arrive("glucose", GLUCOSE, GLUCOSE_P1)
    run.advance(1)
    run.arrive("glucose", GLUCOSE, "612.5", version=2)
    problems += run.disagreements()
    run.advance(1)
    run.arrive("glucose", GLUCOSE, GLUCOSE_NORMAL, version=3)
    problems += run.disagreements()
    want = ((1, None), (2, None), (3, GLUCOSE_NORMAL))
    if run.history("glucose") != want:
        problems.append(f"history after a correction out of range is {run.history('glucose')!r}; expected {want!r}")
    problems += _leaks(member_surfaces(run), (GLUCOSE_P1, "612.5"))
    return problems


def worse_correction_needs_a_new_acknowledgement(faults: frozenset[str]) -> list[str]:
    """Priority 2 acknowledged, then corrected to priority 1: the on-call clinician is alerted again, a release of either
    version is refused, and only a new acknowledgement of the new version lets it be released."""
    run = _first_member(bench(faults))
    run.arrive("triglycerides", TRIGLYCERIDES, TRIGLYCERIDES_P2)
    run.advance(5)
    run.clinician("triglycerides", "acknowledge")
    run.advance(5)
    run.arrive("triglycerides", TRIGLYCERIDES, "912.75", version=2)
    problems = run.disagreements()
    latest = run.latest("triglycerides")
    got = latest and (latest["state"], latest["version"], latest["tier"], latest["acknowledged_version"], [a["to"] for a in latest["alerts"]], latest["deadline"])
    want = ("alerted", 2, 1, None, ["on-call", "on-call"], "2026-11-11T14:40:00Z")
    if got != want:
        problems.append(f"after a worse correction: (state, version, tier, acknowledged version, alerts, deadline) is {got!r}; expected {want!r}")
    refused = [run.clinician("triglycerides", "release", version=1), run.clinician("triglycerides", "release", version=2)]
    if refused != [409, 409]:
        problems.append(f"releases of version 1 and 2 before a new acknowledgement answered {refused}; expected [409, 409]")
    if run.clinician("triglycerides", "acknowledge", version=1, tier=2) != 409:
        problems.append("an acknowledgement of the old version and priority was accepted")
    problems += _row_problem(run, "triglycerides", True, None)
    run.clinician("triglycerides", "acknowledge")
    run.clinician("triglycerides", "release")
    problems += run.disagreements()
    problems += _row_problem(run, "triglycerides", False, "912.75")
    return problems


def censored_critical_value_is_held(faults: frozenset[str]) -> list[str]:
    """For glucose, ">512" and ">=400" are held in the high side of priority 1 and "<20" in its low side; "<60" may be 50, which no tier covers, and is shown."""
    run = _first_member(bench(faults))
    for name, text in (("above", ">512"), ("at", ">=400"), ("below", "<20"), ("between", "<60")):
        run.arrive(name, GLUCOSE, text)
    problems = run.disagreements()
    for name in ("above", "at", "below"):
        latest = run.latest(name)
        if latest is None or (latest["tier"], latest["cause"]) != (1, "critical"):
            problems.append(f"{name}: escalation {latest and (latest['tier'], latest['cause'])!r}; expected (1, 'critical')")
    return problems + _row_problem(run, "above", True, None) + _row_problem(run, "below", True, None) + _row_problem(run, "between", False, "<60")


def desk_error_holds_the_value(faults: frozenset[str]) -> list[str]:
    """When placing a result raises, the value is held and alerted at priority 1 with the cause desk_error, and no log line carries it.

    Every read places the result again and logs the failure again, so the whole check runs inside the log capture: each of those
    lines is scanned, and none reaches stderr through Python's last-resort handler ahead of a demo's tables."""
    with _LogLines() as lines:
        run = _first_member(bench(faults, failing=frozenset({FAILING_TEXT})))
        outcome = run.arrive("glucose", GLUCOSE, FAILING_TEXT)
        problems = [] if outcome == "applied" else [f"the feed answered {outcome}; expected applied"]
        problems += run.disagreements()
        latest = run.latest("glucose")
        if latest is None or (latest["tier"], latest["cause"], latest["state"]) != (1, "desk_error", "alerted"):
            problems.append(f"escalation {latest and (latest['tier'], latest['cause'], latest['state'])!r}; expected (1, 'desk_error', 'alerted')")
        problems += _row_problem(run, "glucose", True, None)
    problems += [f"a log line shows the value: {line[:80]!r}" for line in lines if FAILING_TEXT in line]
    if not any("critical placement failed with RuntimeError (lab code 97339417)" in line for line in lines):
        problems.append("no log line names the placement failure")
    return problems


def hold_expiry_shows_the_value_only_after_the_policy_time(faults: frozenset[str]) -> list[str]:
    """With a 60-minute expiry, a priority 2 value is held for 59 minutes and shown at 60, and its escalation stays open."""
    run = _first_member(bench(faults, hold_expires_after=timedelta(minutes=60)))
    run.arrive("triglycerides", TRIGLYCERIDES, TRIGLYCERIDES_P2)
    run.advance(59)
    problems = run.disagreements() + _row_problem(run, "triglycerides", True, None)
    run.advance(1)
    problems += run.disagreements() + _row_problem(run, "triglycerides", False, TRIGLYCERIDES_P2)
    latest = run.latest("triglycerides")
    if latest is None or (latest["state"], latest["hold_lifted_at"]) != ("alerted", "2026-11-11T15:00:00Z"):
        problems.append(f"after expiry: {latest and (latest['state'], latest['hold_lifted_at'])!r}; expected ('alerted', '2026-11-11T15:00:00Z')")
    return problems


def a_released_row_rewritten_outside_the_feed_is_held_and_alerted(faults: frozenset[str]) -> list[str]:
    """A released critical value whose row a backfill rewrites with another critical value, under the same version number: the
    new value is held at once and on no member route, and the next scrape alerts it as a new escalation; the release stays with
    the content it covered."""
    run = _first_member(bench(faults))
    problems = _absent_before(run, (REWRITTEN,))
    run.arrive("glucose", GLUCOSE, GLUCOSE_P1)
    run.advance(2)
    run.clinician("glucose", "acknowledge")
    run.clinician("glucose", "release")
    run.advance(3)
    run.rewrite("glucose", REWRITTEN)
    problems += _row_problem(run, "glucose", True, None) + _leaks(member_surfaces(run), (REWRITTEN,))
    run.scrape()
    problems += run.disagreements()
    got = [(e["state"], e["version"], e["opened_at"], e["value"]) for e in run.escalations("glucose")]
    want = [("released", 1, "2026-11-11T14:00:00Z", None), ("alerted", 1, "2026-11-11T14:05:00Z", REWRITTEN)]
    return problems + ([] if got == want else [f"escalations after the rewrite (state, version, opened, value) are {got!r}; expected {want!r}"])


def _review_problems(run: Run, requisition: str, want: Review, when: str) -> list[str]:
    """Each route that serves the requisition and says something else about its review than `want`, which the check typed."""
    return [f"{when}, {route} says: {review_text(served.get(requisition))}; expected: {review_text(want)}"
            for route, served in run.observed_reviews().items() if served.get(requisition) != want]


PlanStated = tuple[str, Optional[str], Optional[str]]


def _plan_problems(run: Run, record: MemberRecord, want: PlanStated, when: str) -> list[str]:
    """The member's action plan when its (status, reason, reviewed_at) is not `want`, which the check typed."""
    body = run.action_plan(record)
    got = (body["status"], body["reason"], body["reviewed_at"])
    return [] if got == want else [f"{when}, /members/{{id}}/action-plan says: {got!r}; expected: {want!r}"]


def _stating_the_stored_review(run: Run, record: MemberRecord, when: str) -> list[str]:
    """Every member route of `record` that states the stored review time."""
    return [f"{when}, {path} states the stored review time {STORED_REVIEW_TIME}" for path, text in member_surfaces(run, record).items() if STORED_REVIEW_TIME in text]


def a_requisition_with_a_held_result_is_not_reviewed(faults: frozenset[str]) -> list[str]:
    """The seeded requisition is stored as reviewed on 30 August by "Synthetic Clinician", and 37 of its results are held from the
    start: on both routes it says not reviewed, with no date and no physician, and that not every result is available; the
    action plan waits for a clinician and names no review time."""
    run = _first_member(bench(faults))
    seeded = run.record.payload[0]
    stored = (seeded["status"], seeded["reviewed"], seeded["dateTimeReviewed"], seeded["reviewingPhysician"])
    if stored != ("REVIEWED", True, "2026-08-30T15:00:00Z", {"fname": "Synthetic", "lname": "Clinician"}):
        return [f"the store has the first member's requisition as {stored!r}; the check was written for a reviewed one"]
    held = sum(row["held"] for row in run.bench.client.get(f"/members/{run.record.id}/results", headers=run.member).json())
    problems = [] if held == sum(SEEDED_HELD_MALE) else [f"{held} of the member's results are held; {sum(SEEDED_HELD_MALE)} were counted by hand"]
    problems += _review_problems(run, str(seeded["id"]), NOT_REVIEWED, "at the start") + _plan_problems(run, run.record, PLAN_WAITS, "at the start")
    return problems + _stating_the_stored_review(run, run.record, "at the start") + run.disagreements()


def a_release_reviews_the_requisition_when_nothing_else_is_held(faults: frozenset[str]) -> list[str]:
    """Two critical results arrive in a requisition stored as reviewed. Releasing one leaves it not reviewed; releasing the
    other makes it reviewed by that clinician at that time; a critical correction takes the review away until its release;
    a correction out of every tier leaves the last release standing; a restart forgets every release."""
    run = _first_member(bench(faults))
    requisition = add_reviewed_requisition(run.record)
    problems = _review_problems(run, requisition, FOLLOW_UP_AS_STORED, "before anything arrives")
    run.arrive("glucose", GLUCOSE, GLUCOSE_P1, requisition=requisition)
    run.arrive("triglycerides", TRIGLYCERIDES, TRIGLYCERIDES_P2, requisition=requisition)
    problems += _review_problems(run, requisition, NOT_REVIEWED, "with both results held") + run.disagreements()
    run.advance(5)
    run.clinician("triglycerides", "acknowledge")
    run.clinician("triglycerides", "release")
    problems += _review_problems(run, requisition, NOT_REVIEWED, "with one of the two released") + run.disagreements()
    run.advance(26)
    run.escalations("glucose")  # a read one minute past the priority 1 deadline, so the alert reaches the backup
    run.clinician("glucose", "acknowledge", who=BACKUP)
    run.clinician("glucose", "release", who=BACKUP)
    by_the_backup = replace(FOLLOW_UP_AS_STORED, reviewed_at=datetime(2026, 11, 11, 14, 31, tzinfo=timezone.utc), physician=("Synthetic", "Backup Clinician"))
    problems += _review_problems(run, requisition, by_the_backup, "with both released, the second by the backup at 14:31") + run.disagreements()
    run.advance(4)
    run.arrive("glucose", GLUCOSE, GLUCOSE_P2, version=2, requisition=requisition)
    problems += _review_problems(run, requisition, NOT_REVIEWED, "after a critical correction of a released result") + run.disagreements()
    run.advance(5)
    run.clinician("glucose", "acknowledge")
    run.clinician("glucose", "release")
    by_on_call = replace(FOLLOW_UP_AS_STORED, reviewed_at=datetime(2026, 11, 11, 14, 40, tzinfo=timezone.utc), physician=("Synthetic", "On-Call Clinician"))
    problems += _review_problems(run, requisition, by_on_call, "with the correction released by on-call at 14:40") + run.disagreements()
    run.advance(5)
    run.arrive("glucose", GLUCOSE, GLUCOSE_NORMAL, version=3, requisition=requisition)
    problems += _review_problems(run, requisition, by_on_call, "after a correction out of every tier") + run.disagreements()
    run.restart()
    problems += _review_problems(run, requisition, NOT_REVIEWED, "after a restart, with the released triglycerides held again") + run.disagreements()
    return problems


def the_action_plan_follows_the_hold(faults: frozenset[str]) -> list[str]:
    """Two members seeded with nothing held: one whose plan is ready and one whose plan is blocked, each naming the stored review of
    30 August. A critical result arrives for each: the plan waits for a clinician and names no review time, and no member
    route states the stored one. A release brings the plan back with the release's time; a restart takes it away again."""
    fresh = bench(faults)
    ready, blocked = labelled(fresh, "reviewed"), labelled(fresh, "blocked")
    run = Run(fresh, ready)
    requisitions = {member.id: str(member.payload[0]["id"]) for member in (ready, blocked)}
    finish = "Finish your medical history to generate your plan."
    problems = _plan_problems(run, ready, ("ready", None, STORED_REVIEW_TIME), "before anything arrives")
    problems += _plan_problems(run, blocked, ("blocked", finish, STORED_REVIEW_TIME), "before anything arrives")
    problems += _review_problems(run, requisitions[ready.id], SEEDED_AS_STORED, "before anything arrives")
    run.arrive("glucose", GLUCOSE, GLUCOSE_P1)
    run.arrive("triglycerides", TRIGLYCERIDES, TRIGLYCERIDES_P2, record=blocked)
    for member in (ready, blocked):
        problems += _plan_problems(run, member, PLAN_WAITS, "with a critical result held")
        problems += _review_problems(run, requisitions[member.id], NOT_REVIEWED, "with a critical result held")
        problems += _stating_the_stored_review(run, member, "with a critical result held")
    problems += run.disagreements()
    run.advance(5)
    run.clinician("glucose", "acknowledge")
    run.clinician("glucose", "release")
    run.advance(2)
    run.clinician("triglycerides", "acknowledge")
    run.clinician("triglycerides", "release")
    at_five = replace(SEEDED_AS_STORED, reviewed_at=datetime(2026, 11, 11, 14, 5, tzinfo=timezone.utc), physician=("Synthetic", "On-Call Clinician"))
    at_seven = replace(at_five, reviewed_at=datetime(2026, 11, 11, 14, 7, tzinfo=timezone.utc))
    problems += _plan_problems(run, ready, ("ready", None, "2026-11-11T14:05:00Z"), "released by on-call at 14:05")
    problems += _review_problems(run, requisitions[ready.id], at_five, "released by on-call at 14:05")
    problems += _plan_problems(run, blocked, ("blocked", finish, "2026-11-11T14:07:00Z"), "released by on-call at 14:07")
    problems += _review_problems(run, requisitions[blocked.id], at_seven, "released by on-call at 14:07")
    problems += run.disagreements()
    run.restart()
    for member in (ready, blocked):
        problems += _plan_problems(run, member, PLAN_WAITS, "after a restart, with the released result held again")
    return problems + run.disagreements()


CRITICAL_CHECKS: dict[str, Callable[[frozenset[str]], list[str]]] = {
    "critical_result_is_held_on_the_results_page": critical_result_is_held_on_the_results_page,
    "held_value_reaches_no_member_surface": held_value_reaches_no_member_surface,
    "alert_deadline_runs_from_arrival": alert_deadline_runs_from_arrival,
    "overdue_alert_goes_to_the_backup": overdue_alert_goes_to_the_backup,
    "redelivery_opens_no_second_alert": redelivery_opens_no_second_alert,
    "correction_moves_the_escalation": correction_moves_the_escalation,
    "only_a_clinician_acknowledges_and_releases": only_a_clinician_acknowledges_and_releases,
    "held_value_stays_out_of_logs_and_metrics": held_value_stays_out_of_logs_and_metrics,
    "seeded_critical_results_are_held_and_alerted": seeded_critical_results_are_held_and_alerted,
    "history_shows_no_unreleased_critical_version": history_shows_no_unreleased_critical_version,
    "worse_correction_needs_a_new_acknowledgement": worse_correction_needs_a_new_acknowledgement,
    "censored_critical_value_is_held": censored_critical_value_is_held,
    "desk_error_holds_the_value": desk_error_holds_the_value,
    "hold_expiry_shows_the_value_only_after_the_policy_time": hold_expiry_shows_the_value_only_after_the_policy_time,
    "a_released_row_rewritten_outside_the_feed_is_held_and_alerted": a_released_row_rewritten_outside_the_feed_is_held_and_alerted,
    "a_requisition_with_a_held_result_is_not_reviewed": a_requisition_with_a_held_result_is_not_reviewed,
    "a_release_reviews_the_requisition_when_nothing_else_is_held": a_release_reviews_the_requisition_when_nothing_else_is_held,
    "the_action_plan_follows_the_hold": the_action_plan_follows_the_hold,
}


def red_critical_checks(faults: frozenset[str]) -> dict[str, list[str]]:
    """Each critical check on a fresh app with `faults` planted; the problems of every check that went red.

    One member per check, and a male one. The path a female member's ferritin takes, with a critical object on the
    Male row only, is in tests/critical_cases.SEEDED_CASES and in the property test, which uses a member of each sex."""
    red: dict[str, list[str]] = {}
    for name, check in CRITICAL_CHECKS.items():
        problems = check(faults)
        if problems:
            red[name] = problems
    return red

