"""Property tests: over random timelines the app and the timeline oracle agree after every step, on
every result and on what every requisition says about review, and no value that was ever held and
is not released is on any member route of either member.

Each example drives a fresh app over HTTP with tests/api/critical_checks.Run, which writes every
start, delivery, clinician action and read down for the oracle as it happens. A timeline draws:

- deliveries for results of two members, one male and one female: glucose and ferritin for both,
  triglycerides and TSH for the first, with texts at and around the tier boundaries on the low
  side and the high side, censored texts, a text in another unit, unreadable text, and a text the
  tier reader is made to fail on. Ferritin's critical object is on the Male row only, so the same
  text is held for one member and shown to the other. TSH carries a fixture tier that starts at
  zero, "[0,0.1)", so a text censored below the detection limit meets a zero bound;
- in the first test only, a hepatitis C RNA result for the first member, whose tier is the word
  "DETECTED": the tier's word in two letter cases, "NOT DETECTED" and "NEGATIVE" (a text the feed can send, though no seeded result has it);
- three of those results (triglycerides and ferritin for the first member, glucose for the second)
  arrive in a second requisition of their member, stored as reviewed and with nothing else in it.
  The seeded requisitions have results held from the start, so only there can a release complete a
  review, one release of two leave it open, and a correction or a restart take it away again;
- next, repeated, older and redelivered versions, each with a lab date of service that differs
  from its arrival by up to two days either way;
- rewrites of a stored row outside the feed, with any of the drawn texts, under the version number
  the row has, as a backfill or a migration would do it;
- acknowledgements and releases by the on-call clinician and by the backup, some naming a version
  the clinician was not shown;
- clock moves forward across the deadlines and backwards by up to 45 minutes;
- restarts of the app on the same store;
- the acknowledgement windows, a hold expiry or none, and whether the tier reader fails.

After every step every text the timeline sent is looked for on both members' routes, except where
the oracle shows that member a version with that text. The texts are chosen so that no text is part
of another, and test_no_drawn_text_is_on_either_members_routes_before_anything_arrives shows none is
there before anything arrives. The answers in words cannot be chosen that way ("DETECTED" is part of
"NOT DETECTED", which every seeded member's page shows), so the scan leaves that result out, and the
first test still compares what the member sees of each of its versions.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Optional

from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from app.store import MemberRecord, Store
from contracts.member_app import Critical
from oracles.escalation import Delivery, StoreWrite
from tests.api.critical_checks import FAILING_TEXT, GLUCOSE, TRIGLYCERIDES, Kind, Run, add_reviewed_requisition, bench, member_surfaces
from tests.critical_cases import FERRITIN_MALE_TIERS, HCV_RNA_TIERS

# A fixture tier: the catalog states no critical value for TSH.
TSH_FROM_ZERO = Kind("tsh", Critical(id="tsh", sexSpecificId="all", isPriority1=True, priority1Range=["[0,0.1)"], isPriority2=False, priority2Range=None))
FERRITIN = Kind("ferritin", FERRITIN_MALE_TIERS)
HCV_RNA = Kind("hcv_rna", HCV_RNA_TIERS)
RESULTS: dict[str, Kind] = {"glucose-a": GLUCOSE, "triglycerides-a": TRIGLYCERIDES, "glucose-b": GLUCOSE, "tsh-a": TSH_FROM_ZERO,
                            "ferritin-a": FERRITIN, "ferritin-b": FERRITIN, "hcv-a": HCV_RNA}
# The first member by id is male and the second female.
OWNER = {"glucose-a": 0, "triglycerides-a": 0, "glucose-b": 1, "tsh-a": 0, "ferritin-a": 0, "ferritin-b": 1, "hcv-a": 0}
# The results that arrive in their member's second requisition; every other one arrives in the seeded requisition.
IN_SECOND_REQUISITION = frozenset({"triglycerides-a", "ferritin-a", "glucose-b"})
# (text, unit) per biomarker. Glucose: priority 1, its cutoff, priority 2, its cutoff, just under it, censored above the
# cutoff, censored below and wholly in the low side of priority 1, in no tier, another unit, unreadable, the text the reader
# fails on, inside the low side, censored below a value above the low cutoff.
# TSH: censored below the detection limit and so wholly in the tier from zero, a plain value in it, censored below a
# value above it, in no tier.
# Ferritin, whose tier "(1000,]" is on the Male row only: in the tier, censored into it, just under it, in it with no unit.
TEXTS: dict[str, tuple[tuple[str, Optional[str]], ...]] = {
    "glucose": (("437.25", "mg/dL"), ("400.00", "mg/dL"), ("263.75", "mg/dL"), ("250.00", "mg/dL"), ("249.75", "mg/dL"), (">512", "mg/dL"),
                ("<19.5", "mg/dL"), ("95.5", "mg/dL"), ("25.5", "mmol/L"), ("12..5", "mg/dL"), (FAILING_TEXT, "mg/dL"), ("38.25", "mg/dL"),
                ("<41.5", "mg/dL")),
    "triglycerides": (("512.75", "mg/dL"), ("500.00", "mg/dL"), ("333.25", "mg/dL"), ("299.99", "mg/dL"), (">1250", "mg/dL"), ("180.5", "mg/dL"),
                      ("3,3", "mg/dL")),
    "tsh": (("<0.015", "mIU/L"), ("0.045", "mIU/L"), ("<0.75", "mIU/L"), ("2.35", "mIU/L")),
    "ferritin": (("1234.5", "ng/mL"), (">1077.25", "ng/mL"), ("999.75", "ng/mL"), ("1311.5", None)),
    "hcv_rna": (("DETECTED", None), ("Detected", None), ("NOT DETECTED", None), ("NEGATIVE", None)),
}
NAMES = sorted(RESULTS)
# The results whose texts can be looked for on a member's routes: every one but the answer in words.
SCANNED_NAMES = sorted(set(RESULTS) - {"hcv-a"})


def steps_for(names: list[str]) -> st.SearchStrategy[list[tuple[object, ...]]]:
    """Timelines over the named results. Arrivals are listed three times so that about half the steps are deliveries,
    and a result is often corrected while its escalation is open."""
    arrive = st.tuples(st.just("arrive"), st.sampled_from(names), st.integers(0, 12), st.sampled_from(("next", "next", "same", "older", "redeliver")),
                       st.sampled_from((-48, 0, 5)))
    act = st.tuples(st.sampled_from(("acknowledge", "release")), st.sampled_from(names), st.sampled_from(("clin-0001", "clin-0001", "clin-0002")), st.booleans())
    rewrite = st.tuples(st.just("rewrite"), st.sampled_from(names), st.integers(0, 12))
    step = st.one_of(
        arrive, arrive, arrive, act, act, rewrite,
        st.tuples(st.just("advance"), st.sampled_from((1, 29, 30, 31, 45, 90, 121, -1, -45))),
        st.tuples(st.just("restart")),
    )
    return st.lists(step, min_size=1, max_size=12)


WINDOWS = st.sampled_from(((30, 120), (15, 60), (60, 240)))
AGREEMENT_EXAMPLES = 45
LEAK_EXAMPLES = 12
EXPIRY = st.sampled_from((None, timedelta(minutes=45)))


class Feed:
    """The versions and message ids each result has been sent with, so a step can resend or go back."""

    def __init__(self, run: Run, members: tuple[MemberRecord, MemberRecord]) -> None:
        self.run = run
        self.members = members
        self.second_requisition = tuple(add_reviewed_requisition(record) for record in members)
        self.version = dict.fromkeys(RESULTS, 0)
        self.last_message: dict[str, tuple[str, int, str, Optional[str]]] = {}
        self.sent = 0

    def arrive(self, name: str, index: int, how: str, lab_hours: int) -> None:
        kind, record = RESULTS[name], self.members[OWNER[name]]
        text, unit = TEXTS[kind.key][index % len(TEXTS[kind.key])]
        newest = self.version[name]
        if how == "redeliver" and name in self.last_message:
            message_id, version, text, unit = self.last_message[name]
        else:
            # A redelivery before anything was sent for the result is a first delivery.
            version = {"next": newest + 1, "redeliver": newest + 1, "same": max(newest, 1), "older": max(newest - 1, 1)}[how]
            self.sent += 1
            message_id = f"{name}-m{self.sent}"
        served = (self.run.bench.clock.now + timedelta(hours=lab_hours)).isoformat()
        requisition = self.second_requisition[OWNER[name]] if name in IN_SECOND_REQUISITION else None
        self.run.arrive(name, kind, text, version=version, message_id=message_id, fields={"measurementUnits": unit, "dateOfService": served}, record=record,
                        requisition=requisition)
        self.version[name] = max(newest, version)
        self.last_message[name] = (message_id, version, text, unit)

    def rewrite(self, name: str, index: int) -> None:
        """Rewrite the result's stored row with a drawn text, when the feed has stored one."""
        if self.version[name] == 0:
            return
        text, unit = TEXTS[RESULTS[name].key][index % len(TEXTS[RESULTS[name].key])]
        self.run.rewrite(name, text, fields={"measurementUnits": unit})


def apply(feed: Feed, step: tuple[object, ...]) -> None:
    run = feed.run
    kind = step[0]
    if kind == "arrive":
        feed.arrive(str(step[1]), int(str(step[2])), str(step[3]), int(str(step[4])))
    elif kind == "rewrite":
        feed.rewrite(str(step[1]), int(str(step[2])))
    elif kind in ("acknowledge", "release"):
        latest = run.latest(str(step[1]))
        if latest is None:
            return  # nothing to act on: the result was never alerted
        stale = bool(step[3]) and latest["version"] > 1
        run.clinician(str(step[1]), str(kind), who=str(step[2]), version=latest["version"] - 1 if stale else None)
    elif kind == "advance":
        run.advance(float(str(step[1])))
    else:
        run.restart()


def leaks(run: Run, members: tuple[MemberRecord, MemberRecord]) -> list[str]:
    """Every text the run ever sent, found on a member's routes where the oracle shows that member no version with it.

    That covers every value held now or ever held and not released, a stale or duplicate text that was never
    applied, and one member's values on the other member's routes."""
    expected = run.expected()
    sent = {event.text for event in run.events if isinstance(event, (Delivery, StoreWrite))}
    found = []
    for record in members:
        visible = {text for name, want in expected.items() if run.seeds[name].member == record.id for _, text in want.history if text is not None}
        forbidden = sent - visible
        found += [f"{path} of {record.id[:8]} shows {text}" for path, body in member_surfaces(run, record).items() for text in forbidden if text in body]
    return found


def members(store: Store) -> tuple[MemberRecord, MemberRecord]:
    first, second = (store.get(member_id) for member_id in store.ids()[:2])
    assert first is not None and second is not None
    return first, second


def timeline(windows: tuple[int, int], expiry: Optional[timedelta], failing: bool) -> Feed:
    fresh = bench(frozenset(), hold_expires_after=expiry, windows={1: timedelta(minutes=windows[0]), 2: timedelta(minutes=windows[1])},
                  failing=frozenset({FAILING_TEXT}) if failing else frozenset(), fixtures=(TSH_FROM_ZERO,))
    return Feed(Run(fresh, members(fresh.store)[0]), members(fresh.store))


# The oracle comparison reads every escalation, both members' results pages and the history of every result the
# timeline sent, so it already checks what the member sees of every version. The leak scan adds every other member
# route of both members and costs about three times as much per step, so it runs on fewer timelines.
@settings(max_examples=AGREEMENT_EXAMPLES, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(steps=steps_for(NAMES), windows=WINDOWS, expiry=EXPIRY, failing=st.booleans())
# The correction rules, every run: priority 2 corrected to 1 takes the earlier deadline, priority 1 corrected to 2 keeps
# the priority 1 deadline, a correction out of range closes the escalation, and an acknowledged priority 2 corrected to
# priority 1 needs a new acknowledgement before a release.
@example(steps=[("arrive", "glucose-a", 2, "next", 0), ("advance", 1), ("arrive", "glucose-a", 0, "next", 0), ("advance", 30)], windows=(30, 120), expiry=None, failing=False)
@example(steps=[("arrive", "glucose-a", 0, "next", 0), ("advance", 1), ("arrive", "glucose-a", 2, "next", 0), ("advance", 31)], windows=(30, 120), expiry=None, failing=False)
@example(steps=[("arrive", "triglycerides-a", 0, "next", 0), ("advance", 29), ("arrive", "triglycerides-a", 5, "next", 0)], windows=(30, 120), expiry=None, failing=False)
@example(steps=[("arrive", "triglycerides-a", 2, "next", 0), ("acknowledge", "triglycerides-a", "clin-0001", False), ("arrive", "triglycerides-a", 0, "next", 0),
                ("release", "triglycerides-a", "clin-0001", True), ("release", "triglycerides-a", "clin-0001", False)], windows=(30, 120), expiry=None, failing=False)
# Priority 2 corrected to priority 1 and acknowledged, then a release naming version 1: refused (review 2, n22).
@example(steps=[("arrive", "triglycerides-a", 2, "next", 0), ("arrive", "triglycerides-a", 0, "next", 0), ("acknowledge", "triglycerides-a", "clin-0001", False),
                ("release", "triglycerides-a", "clin-0001", True)], windows=(30, 120), expiry=None, failing=False)
# A late acknowledgement, then a worse correction: the backup's earlier alert does not let it act (code review 2, F2; review 2, n10, n23).
@example(steps=[("arrive", "triglycerides-a", 2, "next", 0), ("advance", 121), ("acknowledge", "triglycerides-a", "clin-0001", False), ("advance", 5),
                ("arrive", "triglycerides-a", 0, "next", 0), ("acknowledge", "triglycerides-a", "clin-0002", False), ("advance", 31)],
         windows=(30, 120), expiry=None, failing=False)
# A corrected version's hold expiry counts from its own first alert (review 2, n20).
@example(steps=[("arrive", "glucose-a", 0, "next", 0), ("advance", 31), ("arrive", "glucose-a", 2, "next", 0), ("advance", 29)],
         windows=(30, 120), expiry=timedelta(minutes=45), failing=False)
# A released priority 1 glucose that a backfill rewrites to a priority 2 value under the same version number.
@example(steps=[("arrive", "glucose-a", 0, "next", 0), ("acknowledge", "glucose-a", "clin-0001", False), ("release", "glucose-a", "clin-0001", False),
                ("rewrite", "glucose-a", 2), ("advance", 1)], windows=(30, 120), expiry=None, failing=False)
# A TSH below the detection limit against the tier from zero, corrected to one censored below a value above the tier.
@example(steps=[("arrive", "tsh-a", 0, "next", 0), ("advance", 31), ("arrive", "tsh-a", 2, "next", 0)], windows=(30, 120), expiry=None, failing=False)
# A requisition with one held result: released by on-call, so it reads reviewed by on-call; then a critical correction takes that away.
@example(steps=[("arrive", "glucose-b", 0, "next", 0), ("acknowledge", "glucose-b", "clin-0001", False), ("release", "glucose-b", "clin-0001", False), ("advance", 1),
                ("arrive", "glucose-b", 2, "next", 0)], windows=(30, 120), expiry=None, failing=False)
# A requisition with two held results: on-call releases one, which leaves it not reviewed; the backup releases the other past its
# deadline, and the clock then goes back.
@example(steps=[("arrive", "triglycerides-a", 2, "next", 0), ("arrive", "ferritin-a", 0, "next", 0), ("acknowledge", "triglycerides-a", "clin-0001", False),
                ("release", "triglycerides-a", "clin-0001", False), ("advance", 121), ("acknowledge", "ferritin-a", "clin-0002", False),
                ("release", "ferritin-a", "clin-0002", False), ("advance", -45)], windows=(30, 120), expiry=None, failing=False)
# A released result and a restart: the release is forgotten, and the requisition is not reviewed again.
@example(steps=[("arrive", "glucose-b", 0, "next", 0), ("acknowledge", "glucose-b", "clin-0001", False), ("release", "glucose-b", "clin-0001", False), ("restart",)],
         windows=(30, 120), expiry=None, failing=False)
# The same ferritin text for a male and a female member: held for one, shown to the other.
@example(steps=[("arrive", "ferritin-a", 0, "next", 0), ("arrive", "ferritin-b", 0, "next", 0), ("arrive", "ferritin-a", 2, "next", 0)],
         windows=(30, 120), expiry=None, failing=False)
# The tier's word, corrected to the answer that ends with it, then to the word in another letter case.
@example(steps=[("arrive", "hcv-a", 0, "next", 0), ("arrive", "hcv-a", 2, "next", 0), ("arrive", "hcv-a", 1, "next", 0)], windows=(30, 120), expiry=None, failing=False)
# Glucose in the low side of priority 1, corrected to a value censored below one above the low cutoff.
@example(steps=[("arrive", "glucose-a", 11, "next", 0), ("advance", 1), ("arrive", "glucose-a", 12, "next", 0)], windows=(30, 120), expiry=None, failing=False)
def test_the_app_agrees_with_the_oracle_after_every_step(steps: list[tuple[object, ...]], windows: tuple[int, int], expiry: Optional[timedelta], failing: bool) -> None:
    feed = timeline(windows, expiry, failing)
    with feed.run.bench.client:  # one event loop for the example's requests, not one per request
        for number, step in enumerate(steps, start=1):
            apply(feed, step)
            assert feed.run.disagreements() == [], f"after step {number} of {steps}"


@settings(max_examples=LEAK_EXAMPLES, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(steps=steps_for(SCANNED_NAMES), windows=WINDOWS, expiry=EXPIRY, failing=st.booleans())
# A critical value corrected twice and then out of range: its history must show neither critical version.
@example(steps=[("arrive", "glucose-a", 0, "next", 0), ("arrive", "glucose-a", 5, "next", 0), ("arrive", "glucose-a", 7, "next", 0)], windows=(30, 120), expiry=None, failing=False)
# A released value rewritten by a backfill: the new value must be on no route of either member.
@example(steps=[("arrive", "glucose-a", 0, "next", 0), ("acknowledge", "glucose-a", "clin-0001", False), ("release", "glucose-a", "clin-0001", False),
                ("rewrite", "glucose-a", 5)], windows=(30, 120), expiry=None, failing=False)
# A TSH below the detection limit against the tier from zero: the text must be on no route of either member.
@example(steps=[("arrive", "tsh-a", 0, "next", 0)], windows=(30, 120), expiry=None, failing=False)
# A ferritin held for the male member and the same text shown to the female one: on her routes and on none of his.
@example(steps=[("arrive", "ferritin-a", 0, "next", 0), ("arrive", "ferritin-b", 0, "next", 0)], windows=(30, 120), expiry=None, failing=False)
def test_no_member_route_shows_a_value_the_oracle_holds(steps: list[tuple[object, ...]], windows: tuple[int, int], expiry: Optional[timedelta], failing: bool) -> None:
    feed = timeline(windows, expiry, failing)
    with feed.run.bench.client:
        for number, step in enumerate(steps, start=1):
            apply(feed, step)
            assert feed.run.disagreements() == [], f"after step {number} of {steps}"
            assert leaks(feed.run, feed.members) == [], f"after step {number} of {steps}"


def test_no_drawn_text_is_on_either_members_routes_before_anything_arrives() -> None:
    """Without this, finding a text above could mean it was there all along."""
    fresh = bench(frozenset(), fixtures=(TSH_FROM_ZERO,))
    run = Run(fresh, members(fresh.store)[0])
    texts = {text for name in SCANNED_NAMES for text, _ in TEXTS[RESULTS[name].key]}
    for record in members(fresh.store):
        assert [(path, text) for path, body in member_surfaces(run, record).items() for text in texts if text in body] == []
