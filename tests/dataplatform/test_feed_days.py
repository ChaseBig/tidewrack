"""The feed grows: day two is day one with a day's deliveries beside it, and the answer key moves with what the lab reported."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from typing import Any

import pytest

from dataplatform.checks import DATA_CHECKS, Built
from dataplatform.feed import Feed, build_feed
from dataplatform.pipeline import build
from dataplatform.tracking import load_registry
from tests.dataplatform.support import failed_without_answer_key, with_bronze


@pytest.fixture(scope="module")
def grown() -> Feed:
    return build_feed(day=2)


def _arrived_on_day_two(feed: Feed, grown: Feed, table: str) -> list[dict[str, Any]]:
    return [row for row in grown.bronze[table] if row not in feed.bronze[table]]


@pytest.mark.parametrize("table", ["bronze_members", "bronze_requisitions", "bronze_results", "bronze_biomarkers", "bronze_biomarker_details", "bronze_events"])
def test_day_two_holds_every_record_of_day_one_unchanged(table: str, feed: Feed, grown: Feed) -> None:
    assert [row for row in feed.bronze[table] if row not in grown.bronze[table]] == []


def test_the_size_of_each_day(feed: Feed, grown: Feed) -> None:
    # Day one's 1833 results arrive as 2286 messages: one each, 67 first values the lab later corrected (n % 11 on a plain number),
    # 125 partials before a final (n % 13 on a finished result) and 261 resends (n % 7). Twenty-two biomarkers of the generator
    # and seven of the word panel; one details row for each, and a second for the five whose range differs by sex. Events are
    # a seeded draw over the results a member can view, so their count moves with the results.
    assert {table: len(found) for table, found in feed.bronze.items()} == {
        "bronze_members": 11, "bronze_requisitions": 17, "bronze_results": 2286, "bronze_biomarkers": 29, "bronze_biomarker_details": 34, "bronze_events": 796,
    }
    # Day two: the joining member's 229 results as 292 messages by the same rules, 44 late finals and 2 corrections.
    assert {table: len(found) - len(feed.bronze[table]) for table, found in grown.bronze.items()} == {
        "bronze_members": 1, "bronze_requisitions": 2, "bronze_results": 338, "bronze_biomarkers": 0, "bronze_biomarker_details": 0, "bronze_events": 83,
    }


def test_day_two_brings_a_member_two_orders_and_their_results(feed: Feed, grown: Feed) -> None:
    assert len(_arrived_on_day_two(feed, grown, "bronze_members")) == 1
    assert Counter(r["type"] for r in _arrived_on_day_two(feed, grown, "bronze_requisitions")) == {"ANNUAL": 1, "FOLLOW_UP": 1}
    known = {r["result_id"] for r in feed.bronze["bronze_results"]}
    arrived = _arrived_on_day_two(feed, grown, "bronze_results")
    # The member who joined has 221 results of the generator's biomarkers and 7 of the word panel; the glucose trend member has one more draw.
    assert len({r["result_id"] for r in arrived} - known) == 229
    assert min(r["ingested_at"] for r in arrived) > max(r["ingested_at"] for r in feed.bronze["bronze_results"])


def test_day_two_brings_late_finals_and_corrections_for_results_of_day_one(feed: Feed, grown: Feed) -> None:
    known = {r["result_id"] for r in feed.bronze["bronze_results"]}
    later = [r for r in _arrived_on_day_two(feed, grown, "bronze_results") if r["result_id"] in known]
    # Two members had 22 results pending each, one per biomarker of the generator. A woman and a man each had an in-range ALT
    # corrected to just above their range, 6 - 29 and 9 - 46.
    assert Counter((r["result_status"], r["result_version"]) for r in later) == {("final", 1): 44, ("corrected", 2): 2}
    assert sorted(r["result_text"] for r in later if r["result_status"] == "corrected") == ["29.58", "46.92"]
    assert all(r["lab_reported_at"] < r["ingested_at"] for r in later)


def test_the_answer_key_holds_what_the_lab_reported_last(feed: Feed, grown: Feed) -> None:
    assert [sum(e.pending for e in m.expectations) for m in feed.truth.members[:3]] == [22, 22, 22]
    assert [sum(e.pending for e in m.expectations) for m in grown.truth.members[:3]] == [0, 0, 22]
    (was,) = [e for e in feed.truth.members[2].expectations if e.biomarker == "alt" and e.scenario == "normal"]
    (now,) = [e for e in grown.truth.members[2].expectations if e.result_id == was.result_id]
    assert (was.display, was.expected) == ("17.5", "in_range")
    assert (now.display, now.expected, now.reference_range) == ("29.58", "above", "6 - 29")
    assert grown.truth.sent[was.result_id] == ("29.58", "U/L")
    assert feed.truth.members[0].results[0]["testResult"] == "17.5"  # day one's own members are not edited in place


def test_each_day_is_built_a_day_apart_and_passes_every_data_check_at_its_own_time(feed: Feed, grown: Feed) -> None:
    assert (feed.as_of, grown.as_of) == (datetime(2026, 8, 21, 6, tzinfo=timezone.utc), datetime(2026, 8, 22, 6, tzinfo=timezone.utc))
    con = build(feed=grown)
    try:
        b = Built(frozenset(), grown, con, load_registry())
        assert {name: problems[:2] for name, check in DATA_CHECKS.items() if (problems := check(b))} == {}
    finally:
        con.close()


def test_a_lab_that_delivers_nothing_on_day_two_is_stale_on_day_two(feed: Feed, grown: Feed) -> None:
    """Bronze keeps day one, so a share of fresh rows would fall on every load. The count of rows that arrived in the window does not."""
    silent = with_bronze(grown, "bronze_results", lambda results: results.__setitem__(slice(None), feed.bronze["bronze_results"]))
    unfilled = min(r["requisition_id"] for r in _arrived_on_day_two(feed, grown, "bronze_requisitions"))
    assert failed_without_answer_key(silent) == {
        # The two orders placed on day two are reviewed and hold none of the results they asked for.
        "silver_requisitions::reconciles_with_status_agrees_with_its_results": [
            "silver_requisitions: 2 row(s) break status_agrees_with_its_results against their rows in silver_results "
            "(CASE this.status WHEN 'PENDING' THEN count(other.result_id) FILTER (WHERE NOT other.pending) = 0 WHEN 'IN_PROGRESS' THEN true "
            f"ELSE count(other.result_id) FILTER (WHERE NOT other.pending) > 0 END); first: requisition_id={unfilled}"
        ],
        "silver_requisitions::reconciles_with_every_ordered_result_arrived": [
            "silver_requisitions: 2 row(s) break every_ordered_result_arrived against their rows in silver_results (this.ordered_results = count(other.result_id) FILTER (WHERE NOT other.added_by_lab)); "
            f"first: requisition_id={unfilled}"
        ],
        # A resend arrives an hour after n % 20 + 1 hours before the build, so the resends of n % 140 land in the minute day one was
        # built, which is the first minute of day two's window: 1833 // 140 = 13.
        "bronze_results::freshness": ["bronze_results: 13 of 2286 rows have ingested_at within 24 hours of 2026-08-22 06:00; the contract needs 150"],
        "silver_results::freshness": ["silver_results: 0 of 1833 rows have ingested_at within 24 hours of 2026-08-22 06:00; the contract needs 150"],
        # The two members whose held-back results the lab finals on day two were drawn 136 hours before day two's build.
        "silver_results::overdue": [
            "silver_results: 44 row(s) where pending have drawn_at more than 120 hours before 2026-08-22 06:00; "
            f"first: result_id={_first_pending_of_the_first_two_members(feed)}, drawn_at=2026-08-16 14:05:00"
        ],
        # The member whose order the lab fills on day two viewed those results in the app; the warehouse never received them.
        "silver_events::result_id_references": [
            "silver_events.result_id: 76 row(s) hold a value silver_results.result_id does not; first: event_id=ev-00723, result_id=b4174a67-2b5e-4aa0-a107-6dc3ba6ace6c"
        ],
    }
    assert failed_without_answer_key(grown) == {}


def _first_pending_of_the_first_two_members(feed: Feed) -> str:
    return min(e.result_id for m in feed.truth.members[:2] for e in m.expectations if e.pending)


def test_finals_the_lab_sent_on_day_two_that_never_arrived_leave_their_results_overdue(feed: Feed, grown: Feed) -> None:
    """Every other record of day two arrives. Only a monitor that knows how long a result may stay pending can tell."""
    held_back = {e.result_id for m in feed.truth.members for e in m.expectations if e.pending}
    late_finals = [r for r in _arrived_on_day_two(feed, grown, "bronze_results") if r["result_id"] in held_back]
    assert (len(late_finals), {r["result_status"] for r in late_finals}) == (44, {"final"})

    def lose(results: list[dict[str, Any]]) -> None:
        results[:] = [r for r in results if r not in late_finals]
    assert failed_without_answer_key(with_bronze(grown, "bronze_results", lose)) == {
        "silver_results::overdue": [
            "silver_results: 44 row(s) where pending have drawn_at more than 120 hours before 2026-08-22 06:00; "
            f"first: result_id={_first_pending_of_the_first_two_members(feed)}, drawn_at=2026-08-16 14:05:00"
        ],
    }


def test_the_feed_has_two_days_and_refuses_any_other() -> None:
    with pytest.raises(ValueError, match=r"the synthetic feed has deliveries for days \(1, 2\), not day 3"):
        build_feed(day=3)
