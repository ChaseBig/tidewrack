"""Critical-value escalation in the app, one behaviour per test, with every expected value typed here.

The check catalog (tests/api/critical_checks.py) covers the paths the planted faults break. These
tests cover the rest: the policy and its checks, results held from the start, a restart, a listener
that raises, a read while a correction is being recorded, hold expiry and a clock that goes back,
every member route a held result must stay off, the roster, the metrics, the audit trail and the
feed's listener.
"""

from __future__ import annotations

import logging
import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import pytest
from fastapi.testclient import TestClient

from app.ai_review import SummaryInput, TemplateModel
from app.critical_tiers import TierBook
from app.escalation import DEFAULT_POLICY, Acknowledgement, Alert, Escalation, EscalationDesk, EscalationPolicy, Stamp
from app.ingest import FeedConsumer, LabResultMessage, Outcome
from app.main import create_app, member_gate
from app.member_view import ShownRow, review_fields
from app.store import seeded_store
from contracts.member_app import validate_details
from generator.catalog import CATALOG
from generator.member_app import details
from oracles.escalation import Review
from app import local_auth
from tests.api.critical_checks import (
    CLINICIAN,
    FEED_TOKEN,
    FOLLOW_UP_AS_STORED,
    GLUCOSE,
    GLUCOSE_NORMAL,
    GLUCOSE_P1,
    GLUCOSE_P2,
    LAB_APP,
    MIRROR,
    NOT_REVIEWED,
    PLAN_WAITS,
    REWRITTEN,
    SEEDED_AS_STORED,
    SEEDED_HELD,
    START,
    TRIGLYCERIDES,
    TRIGLYCERIDES_P2,
    Bench,
    Kind,
    Run,
    add_reviewed_requisition,
    bench,
    labelled,
    replace_row,
)
from tests.critical_cases import (
    FERRITIN_MALE_TIERS,
    HCV_RNA_TIERS,
    HIV_SCREEN_TIERS,
    MISSED_ALERT_CASES,
    SEEDED_CASES,
    TIER_BOUND_CASES,
    Case,
    TierCase,
)

# Escalation ids count up from esc-0001, and every seeded hold opens one at startup.
FIRST_NEW_ESCALATION = f"esc-{SEEDED_HELD + 1:04d}"


def first_member(fresh: Bench) -> Run:
    record = fresh.store.get(fresh.store.ids()[0])
    assert record is not None
    return Run(fresh, record)


def test_the_default_policy_is_one_hour_for_priority_1_four_for_priority_2_and_release_only() -> None:
    assert dict(DEFAULT_POLICY.acknowledge_within) == {1: timedelta(hours=1), 2: timedelta(hours=4)}
    assert DEFAULT_POLICY.hold_expires_after is None


@pytest.mark.parametrize(
    ("windows", "expiry", "message"),
    [
        ({1: timedelta(hours=1)}, None, r"needs an acknowledgement window for priorities \(1, 2\) and no other; it has \[1\]"),
        ({1: timedelta(hours=1), 2: timedelta(hours=4), 3: timedelta(hours=8)}, None, r"and no other; it has \[1, 2, 3\]"),
        ({1: timedelta(0), 2: timedelta(hours=4)}, None, "the acknowledgement window for priority 1 must be longer than zero"),
        ({1: timedelta(hours=1), 2: timedelta(hours=4)}, timedelta(0), "hold_expires_after must be longer than zero, or None"),
    ],
)
def test_a_policy_is_checked_when_it_is_built(windows: Any, expiry: Any, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        EscalationPolicy(acknowledge_within=windows, hold_expires_after=expiry)


def test_unreadable_text_for_a_biomarker_with_tiers_is_held_at_priority_1() -> None:
    run = first_member(bench(frozenset()))
    run.arrive("glucose", GLUCOSE, "1,437.25")
    latest = run.latest("glucose")
    assert latest is not None and (latest["tier"], latest["cause"], latest["deadline"]) == (1, "unreadable", "2026-11-11T14:30:00Z")
    row = run.row("glucose")
    assert row is not None and (row["held"], row["display"]) == (True, None)


@pytest.mark.parametrize("case", MISSED_ALERT_CASES, ids=lambda case: case.why)
def test_every_row_of_the_missed_alert_table_is_held_and_alerted_through_the_feed_or_shown(case: Case) -> None:
    run = first_member(bench(frozenset()))
    fields = {"questBiomarkerId": case.code, "biomarkerName": case.name, "measurementUnits": case.unit}
    assert run.arrive("glucose", GLUCOSE, case.text, fields=fields) == "applied"
    assert_held_and_alerted_or_shown(run, "glucose", case.text, case.placed)


@pytest.mark.parametrize("case", TIER_BOUND_CASES, ids=lambda case: f"{case.text} in {case.priority1 + case.priority2}: {case.why}")
def test_every_row_of_the_tier_bound_table_is_held_and_alerted_through_the_feed_or_shown(case: TierCase) -> None:
    # The catalog states no tier for TSH, so the row's tiers stand on it as a fixture, in the app and in the oracle.
    tsh = Kind("tsh", case.critical)
    run = first_member(bench(frozenset(), fixtures=(tsh,)))
    assert run.arrive("tsh", tsh, case.text) == "applied"
    assert_held_and_alerted_or_shown(run, "tsh", case.text, case.placed)


@pytest.mark.parametrize(
    ("text", "placed"),
    [
        ("REPEATEDLY REACTIVE", (2, "critical")),
        ("Repeatedly  Reactive", (2, "critical")),
        (" reactive ", (2, "critical")),
        ("POSITIVE", (2, "critical")),
        ("NON-REACTIVE", None),
        ("NONREACTIVE", None),
        ("REACTIVE.", (2, "unexpected_answer")),
        ("WEAKLY REACTIVE", (2, "unexpected_answer")),
    ],
)
def test_an_answer_in_words_through_the_feed_is_held_for_a_tiers_whole_word_in_any_case_and_spacing_and_for_an_answer_nobody_can_place(text: str, placed: Optional[tuple[int, str]]) -> None:
    run = first_member(bench(frozenset()))
    assert run.arrive("hiv", Kind("hiv_screen", HIV_SCREEN_TIERS), text) == "applied"
    assert_held_and_alerted_or_shown(run, "hiv", text, placed)


def test_a_feed_row_that_prints_its_own_answer_as_its_range_does_not_make_that_answer_expected() -> None:
    # The expected answer is the catalog's range, "NOT DETECTED"; the row's own range text decides nothing.
    run = first_member(bench(frozenset()))
    sent = run.arrive("hcv", Kind("hcv_rna", HCV_RNA_TIERS), "POSITIVE", fields={"questReferenceRange": "POSITIVE"})
    assert sent == "applied"
    assert_held_and_alerted_or_shown(run, "hcv", "POSITIVE", (2, "unexpected_answer"))


def test_a_blank_answer_a_backfill_writes_over_the_ranges_answer_is_held_as_an_answer_nobody_can_place() -> None:
    # The feed refuses an empty testResult, so a blank reaches the store only through a write outside the feed.
    run = first_member(bench(frozenset()))
    assert run.arrive("hcv", Kind("hcv_rna", HCV_RNA_TIERS), "NOT DETECTED") == "applied"
    assert_held_and_alerted_or_shown(run, "hcv", "NOT DETECTED", None)
    run.rewrite("hcv", "")
    run.scrape()
    assert_held_and_alerted_or_shown(run, "hcv", "", (2, "unexpected_answer"))


def test_every_seeded_case_is_withheld_at_its_typed_priority_or_shown_on_the_results_page_of_a_member_of_each_sex() -> None:
    fresh = bench(frozenset())
    alerts = {e["result_id"]: (e["tier"], e["cause"]) for e in fresh.client.get("/clinician/escalations", headers=CLINICIAN).json()}
    # The two members drawn near midnight have every seeded critical result, and one is of each sex.
    records = [labelled(fresh, "drawn_before_midnight"), labelled(fresh, "drawn_after_midnight")]
    assert [record.sex.value for record in records] == ["male", "female"]
    for record in records:
        page = {r["id"]: r for r in fresh.client.get(f"/members/{record.id}/results", headers={"X-Member-Id": record.id}).json()}
        for case in (case for case in SEEDED_CASES if record.sex.value.title() in case.sexes):
            name = CATALOG[case.biomarker].name
            [seeded] = [r["id"] for r in record.results if (r["biomarkerName"], r["testResult"], r["measurementUnits"]) == (name, case.text, case.unit)]
            shown = (page[seeded]["held"], page[seeded]["display"], alerts.get(seeded))
            assert shown == ((True, None, case.placed) if case.placed else (False, case.text, None)), (record.sex.value, case.biomarker, case.text, case.unit)


def test_a_stored_requisition_that_says_nothing_about_review_gains_no_review_field_when_a_result_is_held() -> None:
    store = seeded_store()
    member = store.ids()[0]
    record = store.get(member)
    assert record is not None
    for name in ("status", "reviewed", "dateTimeReviewed", "reviewingPhysician"):
        del record.payload[0][name]
    view = member_gate(create_app(store, faults=frozenset())).view_for(member, member)
    assert view is not None and any(shown.held for shown in view.rows)
    # allResultsAvailable is the one review field this requisition still states, and a held result makes it false.
    assert {name: view.requisitions[0].get(name, "absent") for name in ("status", "reviewed", "dateTimeReviewed", "reviewingPhysician", "allResultsAvailable")} == {
        "status": "absent", "reviewed": "absent", "dateTimeReviewed": "absent", "reviewingPhysician": "absent", "allResultsAvailable": False,
    }


def assert_held_and_alerted_or_shown(run: Run, name: str, text: str, placed: Optional[tuple[int, str]]) -> None:
    """The result is withheld under an alert with the priority and cause typed in `placed`, or `placed` is None and the member sees `text`."""
    assert run.disagreements() == []
    latest, row = run.latest(name), run.row(name)
    assert row is not None
    if placed is None:
        assert (latest, row["held"], row["display"]) == (None, False, text)
    else:
        assert latest is not None and (latest["tier"], latest["cause"], row["held"], row["display"]) == (*placed, True, None)


def test_results_stored_before_the_app_started_are_held_and_alerted_at_the_start() -> None:
    fresh = bench(frozenset())
    run = first_member(fresh)
    glucose_400 = next(r["id"] for r in run.record.results if r["biomarkerName"] == "Glucose" and r["testResult"] == "400")
    rows = {r["id"]: r for r in fresh.client.get(f"/members/{run.record.id}/results", headers=run.member).json()}
    assert (rows[glucose_400]["held"], rows[glucose_400]["display"]) == (True, None)
    listed = fresh.client.get("/clinician/escalations", headers=CLINICIAN).json()
    assert len(listed) == SEEDED_HELD
    mine = next(e for e in listed if e["result_id"] == glucose_400)
    assert (mine["state"], mine["tier"], mine["cause"], mine["opened_at"], mine["version"]) == ("alerted", 1, "critical", "2026-11-11T14:00:00Z", 1)
    audit = fresh.client.get(f"/clinician/escalations/{mine['id']}/audit", headers=CLINICIAN).json()
    assert [(e["action"], e["actor"]) for e in audit] == [("opened", "system")]


def test_a_value_written_into_the_store_without_the_feed_is_held_at_once_and_alerted_by_the_next_scrape() -> None:
    fresh = bench(frozenset())
    run = first_member(fresh)
    rows = run.record.payload[0]["visits"][0]["biomarkerResults"]
    rows.append({**rows[0], "id": "backfilled-1", "questBiomarkerId": "97339417", "biomarkerName": "Glucose", "testResult": "455.5", "measurementUnits": "mg/dL"})
    row = next(r for r in fresh.client.get(f"/members/{run.record.id}/results", headers=run.member).json() if r["id"] == "backfilled-1")
    assert (row["held"], row["display"]) == (True, None)
    # Review 2, S1: read the result only through routes that do not reconcile, so the scrape alone must open the alert.
    assert fresh.client.get(f"/clinician/escalations/{FIRST_NEW_ESCALATION}/audit", headers=CLINICIAN).status_code == 404
    fresh.clock.advance(timedelta(minutes=3))
    scraped = fresh.client.get("/metrics").text
    assert _metric(scraped, "lab_results_critical_escalations_open") == [f"lab_results_critical_escalations_open {SEEDED_HELD + 1}.0"]
    audit = fresh.client.get(f"/clinician/escalations/{FIRST_NEW_ESCALATION}/audit", headers=CLINICIAN).json()
    assert [(e["action"], e["actor"], e["at"]) for e in audit] == [("opened", "system", "2026-11-11T14:03:00Z")]


def test_a_released_seeded_value_rewritten_outside_the_feed_is_held_on_every_route_and_alerted_by_the_next_scrape() -> None:
    # Review 2, NB2: the release was keyed by version number, and a backfill keeps the number.
    fresh = bench(frozenset())
    run = first_member(fresh)
    glucose_400 = next(r["id"] for r in run.record.results if r["biomarkerName"] == "Glucose" and r["testResult"] == "400")
    escalation = next(e for e in fresh.client.get("/clinician/escalations", headers=CLINICIAN).json() if e["result_id"] == glucose_400)
    for action, body in (("acknowledge", {"version": 1, "tier": 1}), ("release", {"version": 1})):
        assert fresh.client.post(f"/clinician/escalations/{escalation['id']}/{action}", json=body, headers=CLINICIAN).status_code == 200
    rows = {r["id"]: r for r in fresh.client.get(f"/members/{run.record.id}/results", headers=run.member).json()}
    assert (rows[glucose_400]["held"], rows[glucose_400]["display"]) == (False, "400")
    bearer = {"Authorization": f"Bearer {local_auth.mint(run.record.id)}"}

    def bodies() -> list[str]:
        member = [fresh.client.get(f"/members/{run.record.id}{path}", headers=run.member).text for path in ("/results", "/requisitions", "/ai-summary")]
        return member + [fresh.client.get(path, headers=bearer).text for path in ("/api/v1/requisitions", "/api/v1/results-report")]

    assert [(REWRITTEN in body) for body in bodies()] == [False] * 5
    fresh.clock.advance(timedelta(minutes=7))
    replace_row(run.record, glucose_400, {"testResult": REWRITTEN})
    assert [(REWRITTEN in body) for body in bodies()] == [False] * 5
    fresh.client.get("/metrics")
    audit = fresh.client.get(f"/clinician/escalations/{FIRST_NEW_ESCALATION}/audit", headers=CLINICIAN).json()
    assert [(e["action"], e["actor"], e["at"], e["version"]) for e in audit] == [("opened", "system", "2026-11-11T14:07:00Z", 1)]
    mine = [(e["id"], e["state"], e["version"], e["value"]) for e in fresh.client.get("/clinician/escalations", headers=CLINICIAN).json() if e["result_id"] == glucose_400]
    assert mine == [(escalation["id"], "released", 1, None), (FIRST_NEW_ESCALATION, "alerted", 1, REWRITTEN)]


@pytest.mark.parametrize(("changes", "why"), [
    ({"questReferenceRange": "65 - 99 mg/dL"}, "the range"),
    ({"measurementUnits": "mg/dl"}, "the unit"),
    ({"testResult": "437.250"}, "the text, though it reads as the same number"),
])
def test_a_release_covers_only_the_content_released(changes: dict[str, str], why: str) -> None:
    run = first_member(bench(frozenset()))
    run.arrive("glucose", GLUCOSE, GLUCOSE_P1)
    assert [run.clinician("glucose", "acknowledge"), run.clinician("glucose", "release")] == [200, 200]
    replace_row(run.record, run.result_id("glucose"), changes)
    row = run.row("glucose")
    assert row is not None and (row["held"], row["display"]) == (True, None), why


def test_a_rewrite_after_an_acknowledgement_needs_a_new_one_before_a_release() -> None:
    run = first_member(bench(frozenset()))
    run.arrive("glucose", GLUCOSE, GLUCOSE_P1)
    assert run.clinician("glucose", "acknowledge") == 200
    run.advance(4)
    run.rewrite("glucose", "612.5")
    latest = run.latest("glucose")
    assert latest is not None and (latest["state"], latest["version"], latest["acknowledged_by"], latest["alerts"][-1]) == (
        "alerted", 1, None, {"to": "on-call", "at": "2026-11-11T14:04:00Z"})
    assert run.clinician("glucose", "release") == 409
    assert [run.clinician("glucose", "acknowledge"), run.clinician("glucose", "release")] == [200, 200]
    row = run.row("glucose")
    assert row is not None and (row["held"], row["display"]) == (False, "612.5")
    assert run.disagreements() == []


def test_a_feed_row_rewritten_outside_the_feed_is_held_until_a_clinician_releases_it() -> None:
    # Review 2, over-holding: a rewrite of a row the feed applied was held for good, because no escalation was ever about it.
    run = first_member(bench(frozenset()))
    run.arrive("glucose", GLUCOSE, GLUCOSE_NORMAL)
    run.rewrite("glucose", GLUCOSE_P1)
    row = run.row("glucose")
    assert row is not None and (row["held"], row["display"]) == (True, None)
    assert [run.clinician("glucose", "acknowledge"), run.clinician("glucose", "release")] == [200, 200]
    row = run.row("glucose")
    assert row is not None and (row["held"], row["display"]) == (False, GLUCOSE_P1)
    assert run.disagreements() == []


def test_the_content_digest_is_keyed_per_desk_and_changes_with_every_field_a_clinician_reads() -> None:
    values = {"questBiomarkerId": "97339417", "biomarkerName": "Glucose", "testResult": "437.25", "measurementUnits": "mg/dL",
              "questReferenceRange": "65 - 99", "dateOfService": "2026-11-10", "testResultOutOfRange": True}
    desk = member_gate(create_app(seeded_store(), faults=frozenset())).desk
    other = member_gate(create_app(seeded_store(), faults=frozenset())).desk
    assert desk.content_of(values) == desk.content_of(dict(values)) != other.content_of(values)
    changed = [{**values, field: "x"} for field in ("questBiomarkerId", "biomarkerName", "testResult", "measurementUnits", "questReferenceRange")]
    assert len({desk.content_of(values), *(desk.content_of(c) for c in changed)}) == 6
    # The draw date and the lab's mark are not what the clinician acts on.
    assert desk.content_of({**values, "dateOfService": "2026-11-12", "testResultOutOfRange": False}) == desk.content_of(values)
    assert "437.25" not in desk.content_of(values)


def test_after_a_restart_every_critical_value_is_held_and_alerted_again_a_released_one_included() -> None:
    run = first_member(bench(frozenset()))
    run.arrive("glucose", GLUCOSE, GLUCOSE_P1)
    assert [run.clinician("glucose", "acknowledge"), run.clinician("glucose", "release")] == [200, 200]
    run.advance(10)
    run.restart()
    row, latest = run.row("glucose"), run.latest("glucose")
    assert row is not None and (row["held"], row["display"]) == (True, None)
    assert latest is not None and (latest["state"], latest["opened_at"], latest["version"]) == ("alerted", "2026-11-11T14:10:00Z", 1)
    assert run.disagreements() == []


def test_a_listener_that_raises_leaves_the_value_held_the_outcome_true_and_the_clinician_list_alerts_it(caplog: pytest.LogCaptureFixture) -> None:
    # Code review 2, ingest 1: the feed answered HTTP 500 for a stored message, and the lab's redelivery failed the same way.
    fresh = bench(frozenset())
    app = create_app(fresh.store, faults=frozenset(), feed_token=FEED_TOKEN, clock=fresh.clock, policy=fresh.policy)

    def broken(message: LabResultMessage, outcome: Outcome) -> None:
        raise RuntimeError(f"the desk is down while reading {GLUCOSE_P1}")

    app.state.feed.on_delivery = broken
    client = TestClient(app, raise_server_exceptions=False)
    run = first_member(Bench(client, fresh.clock, fresh.store, frozenset(), fresh.policy, frozenset()))
    with caplog.at_level(logging.ERROR, logger="app.ingest"):
        assert [run.arrive("glucose", GLUCOSE, GLUCOSE_P1), run.arrive("glucose", GLUCOSE, GLUCOSE_P1)] == ["applied", "duplicate"]
    assert [r.getMessage() for r in caplog.records if r.name == "app.ingest"] == [
        "the feed's listener failed with RuntimeError on a delivery that was applied; the row is stored and held where it is read",
        "the feed's listener failed with RuntimeError on a delivery that was duplicate; the row is stored and held where it is read",
    ]
    latest = run.latest("glucose")
    assert latest is not None and (latest["state"], latest["tier"], latest["opened_at"]) == ("alerted", 1, "2026-11-11T14:00:00Z")
    row = run.row("glucose")
    assert row is not None and (row["held"], row["display"]) == (True, None)


def test_a_row_read_while_its_correction_is_being_recorded_is_held() -> None:
    # The feed lists the corrected row before it records the new version. Here the row is replaced the
    # way the feed does it, and the version is never recorded, so every read lands in that gap: the
    # hold is decided on the row's own fields, not on the version the feed recorded before.
    run = first_member(bench(frozenset()))
    run.arrive("glucose", GLUCOSE, GLUCOSE_NORMAL)
    rows = run.record.payload[0]["visits"][0]["biomarkerResults"]
    index = next(i for i, r in enumerate(rows) if r["id"] == run.result_id("glucose"))
    rows[index] = {**rows[index], "testResult": GLUCOSE_P1}
    row = run.row("glucose")
    assert row is not None and (row["held"], row["display"]) == (True, None)


def test_history_lists_every_version_and_shows_only_the_ones_the_member_may_see() -> None:
    run = first_member(bench(frozenset()))
    run.arrive("glucose", GLUCOSE, GLUCOSE_NORMAL)
    run.arrive("glucose", GLUCOSE, GLUCOSE_P1, version=2)
    assert run.history("glucose") == ((1, GLUCOSE_NORMAL), (2, None))
    assert [run.clinician("glucose", "acknowledge"), run.clinician("glucose", "release")] == [200, 200]
    run.arrive("glucose", GLUCOSE, "612.5", version=3)
    assert run.history("glucose") == ((1, GLUCOSE_NORMAL), (2, GLUCOSE_P1), (3, None))
    run.arrive("glucose", GLUCOSE, "101.5", version=4)
    assert run.history("glucose") == ((1, GLUCOSE_NORMAL), (2, GLUCOSE_P1), (3, None), (4, "101.5"))


def test_history_marks_a_held_earlier_version_superseded_and_a_held_current_one_not() -> None:
    # Review 2, N3: "held" alone read as if a release were still coming for an earlier version that no clinician can release.
    run = first_member(bench(frozenset()))
    run.arrive("glucose", GLUCOSE, GLUCOSE_NORMAL)
    run.arrive("glucose", GLUCOSE, GLUCOSE_P1, version=2)
    run.arrive("glucose", GLUCOSE, "612.5", version=3)

    def marks() -> list[tuple[int, bool, bool, object]]:
        body = run.bench.client.get(f"/members/{run.record.id}/results/{run.result_id('glucose')}/history", headers=run.member).json()
        return [(v["version"], v["held"], v["superseded"], v["display"]) for v in [*body["earlier"], body["current"]]]

    assert marks() == [(1, False, False, GLUCOSE_NORMAL), (2, True, True, None), (3, True, False, None)]
    run.arrive("glucose", GLUCOSE, "101.5", version=4)
    assert marks() == [(1, False, False, GLUCOSE_NORMAL), (2, True, True, None), (3, True, True, None), (4, False, False, "101.5")]


def test_requisitions_and_the_mirror_leave_a_held_result_out_until_release() -> None:
    fresh = bench(frozenset())
    run = first_member(fresh)
    run.arrive("glucose", GLUCOSE, GLUCOSE_P1)
    rid = run.result_id("glucose")
    bearer = {"Authorization": f"Bearer {local_auth.mint(run.record.id)}"}

    def listed() -> tuple[bool, bool, bool]:
        requisitions = rid in fresh.client.get(f"/members/{run.record.id}/requisitions", headers=run.member).text
        mirror = rid in fresh.client.get("/api/v1/requisitions", headers=bearer).text
        report = rid in fresh.client.get("/api/v1/results-report", headers=bearer).text
        return requisitions, mirror, report

    assert listed() == (False, False, False)
    assert [run.clinician("glucose", "acknowledge"), run.clinician("glucose", "release")] == [200, 200]
    assert listed() == (True, True, True)


def test_a_hold_that_expires_comes_back_when_the_clock_goes_back() -> None:
    fresh = bench(frozenset(), hold_expires_after=timedelta(minutes=60))
    run = first_member(fresh)
    run.arrive("glucose", GLUCOSE, GLUCOSE_P1)
    run.advance(60)
    row, latest = run.row("glucose"), run.latest("glucose")
    assert row is not None and (row["held"], row["display"]) == (False, GLUCOSE_P1)
    assert latest is not None and (latest["state"], latest["hold_lifted_at"]) == ("alerted", "2026-11-11T15:00:00Z")
    actions = [e["action"] for e in fresh.client.get(f"/clinician/escalations/{latest['id']}/audit", headers=CLINICIAN).json()]
    assert actions == ["opened", "alerted the backup", "hold expired"]
    run.advance(-30)
    row = run.row("glucose")
    assert row is not None and (row["held"], row["display"]) == (True, None)
    assert run.disagreements() == []


def test_a_corrected_versions_hold_expires_from_its_own_first_alert() -> None:
    # Review 2, n20: counting a corrected version's expiry from the escalation's opening showed it 50 minutes early.
    run = first_member(bench(frozenset(), hold_expires_after=timedelta(minutes=60)))
    run.arrive("glucose", GLUCOSE, GLUCOSE_P1)
    run.advance(50)
    run.arrive("glucose", GLUCOSE, "612.5", version=2)
    shown = []
    for minutes in (10, 49, 1):
        run.advance(minutes)
        row = run.row("glucose")
        assert row is not None
        shown.append((row["held"], row["display"]))
    assert shown == [(True, None), (True, None), (False, "612.5")]
    assert run.disagreements() == []


def _plan(run: Run) -> tuple[str, Optional[str], Optional[str]]:
    body = run.action_plan(run.record)
    return body["status"], body["reason"], body["reviewed_at"]


def _requisition_reviews(run: Run, requisition: str) -> dict[str, Optional[Review]]:
    """What each route that serves requisitions says about the review of `requisition`, by route."""
    return {route: served.get(requisition) for route, served in run.observed_reviews().items()}


def test_a_value_shown_by_the_hold_expiry_leaves_its_requisition_and_the_plan_waiting_until_a_clinician_releases_it() -> None:
    fresh = bench(frozenset(), hold_expires_after=timedelta(minutes=60))
    run = Run(fresh, labelled(fresh, "reviewed"))
    requisition = str(run.record.payload[0]["id"])
    run.arrive("glucose", GLUCOSE, GLUCOSE_P1)
    run.advance(61)
    row = run.row("glucose")
    assert row is not None and (row["held"], row["display"]) == (False, GLUCOSE_P1)
    assert _requisition_reviews(run, requisition) == {LAB_APP: NOT_REVIEWED, MIRROR: NOT_REVIEWED}
    assert _plan(run) == PLAN_WAITS
    assert [run.clinician("glucose", "acknowledge"), run.clinician("glucose", "release")] == [200, 200]
    by_on_call = replace(SEEDED_AS_STORED, reviewed_at=datetime(2026, 11, 11, 15, 1, tzinfo=timezone.utc), physician=("Synthetic", "On-Call Clinician"))
    assert _requisition_reviews(run, requisition) == {LAB_APP: by_on_call, MIRROR: by_on_call}
    assert _plan(run) == ("ready", None, "2026-11-11T15:01:00Z")
    assert run.disagreements() == []


def test_the_review_is_the_release_made_last_even_when_the_clock_went_back_between_two_releases() -> None:
    # On-call releases the glucose at 14:10 and then, with the clock moved back 20 minutes, the triglycerides at 13:50.
    run = first_member(bench(frozenset()))
    requisition = add_reviewed_requisition(run.record)
    run.arrive("glucose", GLUCOSE, GLUCOSE_P1, requisition=requisition)
    run.arrive("triglycerides", TRIGLYCERIDES, TRIGLYCERIDES_P2, requisition=requisition)
    run.advance(10)
    assert [run.clinician("glucose", "acknowledge"), run.clinician("glucose", "release")] == [200, 200]
    run.advance(-20)
    assert [run.clinician("triglycerides", "acknowledge"), run.clinician("triglycerides", "release")] == [200, 200]
    last = replace(FOLLOW_UP_AS_STORED, reviewed_at=datetime(2026, 11, 11, 13, 50, tzinfo=timezone.utc), physician=("Synthetic", "On-Call Clinician"))
    assert _requisition_reviews(run, requisition) == {LAB_APP: last, MIRROR: last}
    assert run.disagreements() == []


def test_a_held_result_keeps_a_stored_status_other_than_reviewed_and_takes_the_rest_of_the_review_away() -> None:
    stored = {"status": "COLLECTED", "reviewed": False, "allResultsAvailable": True, "dateTimeReviewed": None, "reviewingPhysician": None}
    held = ShownRow({"id": "result-1"}, held=True, escalation_open=True)
    assert review_fields(stored, [held], {}) == {
        "status": "COLLECTED", "reviewed": False, "allResultsAvailable": False, "dateTimeReviewed": None, "reviewingPhysician": None,
    }


def test_the_answer_keys_rules_read_the_catalog_range_for_each_sex_a_details_row_serves() -> None:
    ferritin = Kind("ferritin", FERRITIN_MALE_TIERS)
    assert {sex: rule.reference_range for sex, rule in ferritin.rules("All").items()} == {"Male": "38 - 380", "Female": "16 - 232"}
    assert {sex: rule.reference_range for sex, rule in ferritin.rules("Male").items()} == {"Male": "38 - 380"}


def test_after_a_worse_correction_of_a_late_acknowledgement_the_backup_waits_for_the_new_deadline() -> None:
    # Review 2, n10, and code review 2, F2: the backup's alert about the earlier alert must not let it act on the new one.
    run = first_member(bench(frozenset()))
    run.arrive("triglycerides", TRIGLYCERIDES, TRIGLYCERIDES_P2)
    run.advance(121)
    assert run.clinician("triglycerides", "acknowledge") == 200
    run.advance(5)
    run.arrive("triglycerides", TRIGLYCERIDES, "912.75", version=2)
    assert run.clinician("triglycerides", "acknowledge", who="clin-0002") == 403
    run.advance(31)
    latest = run.latest("triglycerides")
    assert latest is not None and latest["alerts"] == [
        {"to": "on-call", "at": "2026-11-11T14:00:00Z"}, {"to": "backup", "at": "2026-11-11T16:01:00Z"},
        {"to": "on-call", "at": "2026-11-11T16:06:00Z"}, {"to": "backup", "at": "2026-11-11T16:37:00Z"},
    ]
    assert run.clinician("triglycerides", "acknowledge", who="clin-0002") == 200
    assert run.disagreements() == []


def test_time_to_acknowledge_counts_from_the_alert_that_was_acknowledged() -> None:
    # Review 2, n25: counted from the opening, the second acknowledgement below measured 1500 s instead of 900 s.
    fresh = bench(frozenset())
    run = first_member(fresh)
    run.arrive("triglycerides", TRIGLYCERIDES, TRIGLYCERIDES_P2)
    run.advance(5)
    run.clinician("triglycerides", "acknowledge")
    run.advance(5)
    run.arrive("triglycerides", TRIGLYCERIDES, "912.75", version=2)
    run.advance(15)
    run.clinician("triglycerides", "acknowledge")
    text = fresh.client.get("/metrics").text
    assert _metric(text, "lab_results_critical_time_to_acknowledge_seconds_sum") == ["lab_results_critical_time_to_acknowledge_seconds_sum 1200.0"]
    assert _metric(text, "lab_results_critical_time_to_acknowledge_seconds_count") == ["lab_results_critical_time_to_acknowledge_seconds_count 2.0"]


def test_a_critical_correction_after_release_opens_a_second_escalation() -> None:
    run = first_member(bench(frozenset()))
    run.arrive("glucose", GLUCOSE, GLUCOSE_P1)
    run.clinician("glucose", "acknowledge")
    run.clinician("glucose", "release")
    run.advance(20)
    run.arrive("glucose", GLUCOSE, GLUCOSE_P2, version=2)
    assert [(e["state"], e["version"], e["tier"], e["deadline"]) for e in run.escalations("glucose")] == [
        ("released", 1, 1, "2026-11-11T14:30:00Z"),
        ("alerted", 2, 2, "2026-11-11T16:20:00Z"),
    ]


def test_a_message_with_no_result_text_is_dead_lettered_and_its_message_id_can_be_used_again() -> None:
    run = first_member(bench(frozenset()))
    assert run.arrive("glucose", GLUCOSE, None) == "dead_lettered"
    assert (run.history("glucose"), run.disagreements()) == ((), [])
    assert run.arrive("glucose", GLUCOSE, GLUCOSE_NORMAL) == "applied"
    assert (run.history("glucose"), run.disagreements()) == (((1, GLUCOSE_NORMAL),), [])


def test_a_message_id_the_feed_applied_for_one_result_is_a_duplicate_for_another() -> None:
    run = first_member(bench(frozenset()))
    outcomes = [run.arrive("glucose", GLUCOSE, GLUCOSE_P1, message_id="shared"), run.arrive("triglycerides", TRIGLYCERIDES, TRIGLYCERIDES_P2, message_id="shared")]
    assert outcomes == ["applied", "duplicate"]
    assert (run.row("triglycerides"), run.escalations("triglycerides")) == (None, [])
    assert run.disagreements() == []


def test_a_correction_to_a_normal_value_before_any_alert_opens_nothing() -> None:
    run = first_member(bench(frozenset()))
    run.arrive("glucose", GLUCOSE, GLUCOSE_NORMAL)
    run.arrive("glucose", GLUCOSE, "101.5", version=2)
    assert run.escalations("glucose") == []


@pytest.mark.parametrize(
    ("steps", "status"),
    [
        (("acknowledge", "acknowledge"), 409),
        (("acknowledge", "release", "release"), 409),
        (("acknowledge", "release", "acknowledge"), 409),
    ],
)
def test_an_action_the_state_does_not_allow_is_refused_with_409(steps: tuple[str, ...], status: int) -> None:
    run = first_member(bench(frozenset()))
    run.arrive("glucose", GLUCOSE, GLUCOSE_P1)
    latest = run.latest("glucose")
    assert latest is not None
    answers = [run.bench.client.post(f"/clinician/escalations/{latest['id']}/{step}", json={"version": 1, "tier": 1}, headers=CLINICIAN) for step in steps]
    assert answers[-1].status_code == status
    assert GLUCOSE_P1 not in answers[-1].text


def test_an_acknowledgement_or_release_of_another_version_or_priority_is_refused_with_409() -> None:
    run = first_member(bench(frozenset()))
    run.arrive("glucose", GLUCOSE, GLUCOSE_P1)
    assert [run.clinician("glucose", "acknowledge", version=1, tier=2), run.clinician("glucose", "acknowledge", version=2, tier=1)] == [409, 409]
    assert run.clinician("glucose", "acknowledge") == 200
    assert run.clinician("glucose", "release", version=2) == 409
    latest = run.latest("glucose")
    assert latest is not None and (latest["state"], latest["acknowledged_version"], latest["acknowledged_tier"]) == ("acknowledged", 1, 1)


def test_an_unknown_escalation_is_404_for_a_clinician_and_403_for_anyone_else() -> None:
    fresh = bench(frozenset())
    body = {"version": 1, "tier": 1}
    assert fresh.client.post("/clinician/escalations/esc-9999/acknowledge", json=body, headers=CLINICIAN).status_code == 404
    assert fresh.client.get("/clinician/escalations/esc-9999/audit", headers=CLINICIAN).status_code == 404
    assert fresh.client.post("/clinician/escalations/esc-9999/acknowledge", json=body, headers={"X-Clinician-Id": "clin-9999"}).status_code == 403


@pytest.mark.parametrize(("who", "status"), [("clin-0001", 200), ("CLIN-0001", 403), ("Clin-0001", 403), (" clin-0001", 403), ("clin-0001 ", 403), ("clin-00011", 403)])
def test_the_clinician_id_is_compared_exactly(who: str, status: int) -> None:
    assert bench(frozenset()).client.get("/clinician/escalations", headers={"X-Clinician-Id": who}).status_code == status


def test_the_backup_may_act_once_the_alert_has_reached_the_backup() -> None:
    run = first_member(bench(frozenset()))
    run.arrive("glucose", GLUCOSE, GLUCOSE_P1)
    run.advance(30)
    assert run.clinician("glucose", "acknowledge", who="clin-0002") == 403
    run.advance(1)
    assert [run.clinician("glucose", "acknowledge", who="clin-0002"), run.clinician("glucose", "release", who="clin-0002")] == [200, 200]
    latest = run.latest("glucose")
    assert latest is not None and (latest["acknowledged_by"], latest["released_by"]) == ("clin-0002", "clin-0002")


def test_a_release_closes_the_escalation_and_its_outreach_task() -> None:
    run = first_member(bench(frozenset()))
    run.arrive("glucose", GLUCOSE, GLUCOSE_P1)
    run.advance(4)
    run.clinician("glucose", "acknowledge")
    run.advance(3)
    run.clinician("glucose", "release")
    latest = run.latest("glucose")
    assert latest is not None
    assert (latest["closed_at"], latest["outreach_opened_at"], latest["outreach_closed_at"], latest["closed_reason"]) == (
        "2026-11-11T14:07:00Z", "2026-11-11T14:00:00Z", "2026-11-11T14:07:00Z", "released to the member",
    )


def _metric(text: str, name: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith(name)]


def test_metrics_count_open_escalations_and_time_to_acknowledge_with_no_label() -> None:
    fresh = bench(frozenset())
    run = first_member(fresh)
    run.arrive("glucose", GLUCOSE, GLUCOSE_P1)
    run.arrive("triglycerides", TRIGLYCERIDES, TRIGLYCERIDES_P2)
    run.advance(10)
    run.clinician("triglycerides", "acknowledge")
    run.clinician("glucose", "acknowledge")
    run.clinician("glucose", "release")
    text = fresh.client.get("/metrics").text
    assert _metric(text, "lab_results_critical_escalations_open") == [f"lab_results_critical_escalations_open {SEEDED_HELD + 1}.0"]
    assert _metric(text, "lab_results_critical_escalations_overdue ") == ["lab_results_critical_escalations_overdue 0.0"]
    assert _metric(text, "lab_results_critical_time_to_acknowledge_seconds_sum") == ["lab_results_critical_time_to_acknowledge_seconds_sum 1200.0"]
    assert _metric(text, "lab_results_critical_time_to_acknowledge_seconds_count") == ["lab_results_critical_time_to_acknowledge_seconds_count 2.0"]


def test_an_acknowledgement_after_the_clock_went_back_records_no_negative_wait() -> None:
    # Review 2, N1: with the clock moved back a day, the histogram's sum read -86400.
    fresh = bench(frozenset())
    run = first_member(fresh)
    run.arrive("glucose", GLUCOSE, GLUCOSE_P1)
    run.advance(-24 * 60)
    assert run.clinician("glucose", "acknowledge") == 200
    text = fresh.client.get("/metrics").text
    assert _metric(text, "lab_results_critical_time_to_acknowledge_seconds_sum") == ["lab_results_critical_time_to_acknowledge_seconds_sum 0.0"]
    assert _metric(text, "lab_results_critical_time_to_acknowledge_seconds_count") == ["lab_results_critical_time_to_acknowledge_seconds_count 1.0"]


def test_metrics_change_the_same_way_for_a_priority_1_and_a_priority_2_arrival() -> None:
    # Review N1: a tier label told a member who saw a placeholder the priority of their own result.
    def after(kind: Kind, text: str) -> list[str]:
        run = first_member(bench(frozenset()))
        run.arrive("result", kind, text)
        run.advance(10)
        run.clinician("result", "acknowledge")
        lines = run.bench.client.get("/metrics").text.splitlines()
        return [line for line in lines if line.startswith("lab_results_critical") and "_created" not in line]  # _created is a wall-clock time

    assert after(GLUCOSE, GLUCOSE_P1) == after(TRIGLYCERIDES, TRIGLYCERIDES_P2)


def test_the_audit_trail_only_grows_and_names_no_value() -> None:
    fresh = bench(frozenset())
    run = first_member(fresh)
    trails: list[list[dict[str, Any]]] = []

    def snapshot() -> None:
        latest = run.latest("glucose")
        assert latest is not None
        trails.append(fresh.client.get(f"/clinician/escalations/{latest['id']}/audit", headers=CLINICIAN).json())

    run.arrive("glucose", GLUCOSE, GLUCOSE_P2)
    snapshot()
    run.arrive("glucose", GLUCOSE, GLUCOSE_P1, version=2)
    snapshot()
    run.advance(31)
    snapshot()
    run.clinician("glucose", "acknowledge")
    snapshot()
    run.clinician("glucose", "release")
    snapshot()
    assert all(later[: len(earlier)] == earlier for earlier, later in zip(trails, trails[1:], strict=False))
    assert [(e["action"], e["state"], e["version"], e["tier"]) for e in trails[-1]] == [
        ("opened", "alerted", 1, 2),
        ("corrected, still critical", "alerted", 2, 1),
        ("alerted the backup", "alerted", 2, 1),
        ("acknowledged", "acknowledged", 2, 1),
        ("released", "released", 2, 1),
    ]
    assert {key for entry in trails[-1] for key in entry} == {"at", "escalation_id", "action", "actor", "state", "version", "tier"}
    assert not any(value in str(trails[-1]) for value in (GLUCOSE_P2, GLUCOSE_P1))


@pytest.mark.parametrize(
    ("held", "sentence"),
    [(1, "A result is being reviewed by a clinician before it is shown."), (2, "2 results are being reviewed by a clinician before they are shown.")],
)
def test_the_summary_says_how_many_results_are_held_and_does_not_call_the_rest_all_in_range(held: int, sentence: str) -> None:
    data = SummaryInput(out_of_range=[], pending=0, hrv_average=None, hrv_last_reading=None, as_of=START.date(), finished=3, held=held)
    assert TemplateModel().summarize(data, frozenset()) == sentence


def test_the_summary_a_member_reads_counts_every_held_result() -> None:
    run = first_member(bench(frozenset()))
    first = run.bench.client.get(f"/members/{run.record.id}/ai-summary", headers=run.member).json()["summary"]
    # The first member is male: 18 results held at priority 1 and 19 at priority 2 (tests/api/critical_checks.SEEDED_HELD_MALE).
    assert first.startswith("37 results are being reviewed by a clinician before they are shown.")
    run.arrive("glucose", GLUCOSE, GLUCOSE_P1)
    after = run.bench.client.get(f"/members/{run.record.id}/ai-summary", headers=run.member).json()["summary"]
    assert after.startswith("38 results are being reviewed by a clinician before they are shown.")


def test_the_feed_tells_its_listener_every_routed_outcome_and_no_dead_letter() -> None:
    store = seeded_store()
    heard: list[tuple[str, Outcome]] = []
    consumer = FeedConsumer(store, on_delivery=lambda message, outcome: heard.append((message.message_id, outcome)))
    record = store.get(store.ids()[0])
    assert record is not None
    base = {"member_id": record.id, "requisition_id": str(record.payload[0]["id"]), "result_id": "listener-1", "status": "final",
            "result": {"questBiomarkerId": "1", "biomarkerName": "X", "dateOfService": "2026-11-10", "testResult": "5", "testResultOutOfRange": False}}
    for message_id, version in (("a", 2), ("a", 2), ("b", 1)):
        consumer.handle(LabResultMessage.model_validate({**base, "message_id": message_id, "version": version}).model_dump_json().encode())
    consumer.handle(b"{not json")
    assert heard == [("a", "applied"), ("a", "duplicate"), ("b", "stale")]


def test_the_desk_refuses_a_clock_without_a_utc_offset() -> None:
    store = seeded_store()
    desk = EscalationDesk(store, FeedConsumer(store).versions, TierBook(validate_details(details()), CATALOG.values()), DEFAULT_POLICY,
                          lambda: datetime(2026, 11, 11, 14, 0), frozenset(), lambda seconds: None)
    with pytest.raises(ValueError, match="clock must return a time with a UTC offset"):
        desk.escalations()


def _alerted_escalation(**changes: Any) -> Escalation:
    opened = START
    fields: dict[str, Any] = {"id": "esc-0001", "member_id": "m", "result_id": "r", "version": 1, "content": "c1", "tier": 1, "cause": "critical",
                              "opened_at": opened, "alerted_at": opened, "deadline": opened + timedelta(minutes=30), "state": "alerted",
                              "alerts": (Alert("on-call", opened),)}
    return Escalation(**{**fields, **changes})


@pytest.mark.parametrize(("changes", "message"), [
    ({"state": "released", "released": Stamp("clin-0001", START), "acknowledged": Acknowledgement("clin-0001", START, 1, 1, "c1")},
     "is released with closed_at None; only a closed escalation has a closing time"),
    ({"closed_at": START}, "is alerted with closed_at"),
    ({"state": "corrected", "closed_at": START, "released": Stamp("clin-0001", START)}, "is corrected; only a released escalation names who released it"),
    ({"state": "acknowledged"}, "is acknowledged; it needs an acknowledgement of the content it is about"),
    ({"state": "acknowledged", "acknowledged": Acknowledgement("clin-0001", START, 1, 1, "c0")}, "it needs an acknowledgement of the content it is about"),
])
def test_an_escalation_that_breaks_an_invariant_cannot_be_built(changes: dict[str, Any], message: str) -> None:
    # Code review 2, escalation 7: the invariants guard construction; no transition can reach these states.
    with pytest.raises(ValueError, match=re.escape(message)):
        _alerted_escalation(**changes)
    assert _alerted_escalation().is_open is True


def test_a_transition_may_not_name_the_state_or_the_closing_time() -> None:
    desk = member_gate(create_app(seeded_store(), faults=frozenset())).desk
    escalation = desk.escalations()[0]
    for field, value in (("state", "released"), ("closed_at", START)):
        with pytest.raises(ValueError, match=f"names \\['{field}'\\]; only TRANSITIONS sets the state and the closing time"):
            desk._transition(escalation, "acknowledge", "clin-0001", START, **{field: value})


def test_a_delivery_for_a_member_the_store_does_not_have_is_refused_by_the_desk() -> None:
    desk = member_gate(create_app(seeded_store(), faults=frozenset())).desk
    message = LabResultMessage.model_validate({
        "message_id": "m-1", "member_id": "nobody", "requisition_id": "q", "result_id": "r", "version": 1, "status": "final",
        "result": {"questBiomarkerId": "97339417", "biomarkerName": "Glucose", "dateOfService": "2026-11-10", "testResult": "95", "testResultOutOfRange": False},
    })
    with pytest.raises(LookupError, match="the feed routed message m-1 to a member the store does not have"):
        desk.on_delivery(message, "applied")
