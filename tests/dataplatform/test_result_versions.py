"""A result is a state machine. Silver keeps its newest version whatever order the messages arrive in.

The lab sends no version number. Silver derives one from each message's status, report time and
message id; the number the integration assigned is a cross-check that must agree.

The delivery cases are generator.feed.cases, the fixture tests/api/test_ingest.py runs against the
app's consumer. The app drops a stale message on arrival, so its history depends on arrival order.
Silver keeps every lower version it was sent, so its history does not.
"""

from __future__ import annotations

import itertools
import json
import random
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, Optional

import duckdb
import pytest

from dataplatform.contract import load_contracts
from dataplatform.contract_checks import generate, run_all
from dataplatform.feed import Feed, delivery_record
from dataplatform.pipeline import GOLD, SILVER, STAGED_SQL, build, rows, standing_sql
from generator.feed import FeedCase, cases
from tests.dataplatform.support import failed_without_answer_key, only_delivery, with_bronze, with_results

CHECKS = generate(load_contracts())

FINISHED_TEXT = "17.5"
# (version, text) of every lower version silver must keep, oldest first. Version 1 is the seeded final.
HISTORY: dict[str, list[tuple[int, Optional[str]]]] = {
    "duplicate delivery applies once": [(1, "17.5")],
    "an older version delivered late is ignored": [(1, "17.5"), (2, "102.5")],
    "the same version under a new message id is ignored": [(1, "17.5")],
    "a correction replaces the final and keeps it in history": [(1, "17.5"), (2, "106.5")],
    "a final for a pending result fills it with no history": [(0, None)],
}


def _seeded(feed: Feed) -> tuple[str, str, dict[str, Any], dict[str, Any]]:
    """A member's first finished and first pending result, each delivered once by the feed."""
    member = feed.truth.members[0]
    finished = member.results[0]
    pending = next(r for r in member.results if r["testResult"] is None)
    assert finished["testResult"] == FINISHED_TEXT
    return member.patient_id, member.requisitions[0]["id"], finished, pending


def _cases(feed: Feed) -> list[FeedCase]:
    return cases(*_seeded(feed))


def _delivered(feed: Feed, arrivals: tuple[bytes, ...]) -> Feed:
    """The feed with the case's messages landed after everything else, in the order given."""
    def land(results: list[dict[str, Any]]) -> None:
        for hour, body in enumerate(arrivals, start=1):
            seed = only_delivery(feed, json.loads(body)["result_id"])
            results.append(delivery_record(body, observation_sub_id=seed["observation_sub_id"], ingested_at=f"2026-08-21T{hour:02d}:00:00Z"))
    return with_results(feed, land)


CASE_NAMES = list(HISTORY)


@pytest.mark.parametrize("name", CASE_NAMES)
def test_each_delivery_case_ends_where_its_answer_key_says_in_every_arrival_order(name: str, feed: Feed) -> None:
    case = next(c for c in _cases(feed) if c.name == name)
    result_id = json.loads(case.deliveries[0])["result_id"]
    for arrivals in set(itertools.permutations(case.deliveries)):
        con = build(feed=_delivered(feed, arrivals))
        try:
            current = con.execute("SELECT result_text, result_version FROM silver_results WHERE result_id = ?", [result_id]).fetchall()
            history = con.execute("SELECT result_version, result_text FROM silver_results_history WHERE result_id = ? ORDER BY result_version", [result_id]).fetchall()
        finally:
            con.close()
        assert current == [(case.shown, case.current_version)], arrivals
        assert history == HISTORY[name], arrivals


def test_the_case_names_are_the_ones_the_app_runs(feed: Feed) -> None:
    assert [c.name for c in _cases(feed)] == CASE_NAMES


def _silver_text(feed: Feed, result_id: str) -> list[tuple[Any, ...]]:
    con = build(feed=feed)
    try:
        return con.execute("SELECT result_text, result_version, result_status FROM silver_results WHERE result_id = ?", [result_id]).fetchall()
    finally:
        con.close()


def test_an_older_version_delivered_late_does_not_replace_the_newer(feed: Feed) -> None:
    _, _, finished, _ = _seeded(feed)
    seed = only_delivery(feed, finished["id"])
    correction = {**seed, "message_id": "m-correction", "result_version": 2, "result_status": "corrected", "result_text": "19.25",
                  "lab_reported_at": "2026-08-19T09:00:00Z", "ingested_at": "2026-08-20T08:00:00Z"}
    late_final = {**seed, "message_id": "m-late-final", "ingested_at": "2026-08-21T05:59:59Z"}
    late_partial = {**seed, "message_id": "m-late-partial", "result_version": 0, "result_status": "partial", "result_text": None,
                    "ingested_at": "2026-08-21T06:00:00Z"}
    planted = with_results(feed, lambda results: results.extend([correction, late_final, late_partial]))
    assert _silver_text(planted, finished["id"]) == [("19.25", 2, "corrected")]


@pytest.mark.parametrize("numbered,red", [
    (2, ["silver_results::rule_version_agrees_with_the_integration"]),
    (4, []),
], ids=["the integration keeps its first number", "the integration numbers it afresh"])
def test_an_older_correction_reissued_with_a_new_report_time_is_taken_as_the_newest(numbered: int, red: list[str], feed: Feed) -> None:
    """OBR-22 is all that orders two corrections, so a lab correcting back to its first correction looks exactly like this.

    The first correction reads 88.8 and the second 19.25; the first is sent again under a new message id, reported last.
    Only the integration's own number can say it was a resend, and only when it kept the number it gave the first time.
    """
    _, _, finished, _ = _seeded(feed)
    final = only_delivery(feed, finished["id"])
    first = {**final, "message_id": "m-c1", "result_version": 2, "result_status": "corrected", "result_text": "88.8", "lab_out_of_range": True,
             "lab_reported_at": "2026-08-18T16:05:00Z"}
    second = {**first, "message_id": "m-c2", "result_version": 3, "result_text": "19.25", "lab_out_of_range": False, "lab_reported_at": "2026-08-19T02:05:00Z"}
    reissued = {**first, "message_id": "m-c1-again", "result_version": numbered, "lab_reported_at": "2026-08-19T12:05:00Z"}
    planted = with_results(feed, lambda results: results.extend([first, second, reissued]))
    assert _silver_text(planted, finished["id"]) == [("88.8", 4, "corrected")]
    assert list(failed_without_answer_key(planted)) == red


def test_a_correction_outranks_a_final_that_claims_the_same_version(feed: Feed) -> None:
    """The integration left the correction at the final's number. Silver reads version 2 from its status, and says the numbers differ."""
    _, _, finished, _ = _seeded(feed)
    seed = only_delivery(feed, finished["id"])
    correction = {**seed, "message_id": "m-correction", "result_status": "corrected", "result_text": "19.25", "lab_reported_at": "2026-08-19T09:00:00Z"}
    planted = with_results(feed, lambda results: results.append(correction))
    assert _silver_text(planted, finished["id"]) == [("19.25", 2, "corrected")]
    assert failed_without_answer_key(planted) == {
        "silver_results::rule_version_agrees_with_the_integration": [
            f"silver_results: 1 row(s) break version_agrees_with_the_integration (result_version = integration_version); first: result_id={finished['id']}"
        ],
    }


@pytest.mark.parametrize("twin_first", [True, False], ids=["twin first in bronze", "twin last in bronze"])
def test_equal_timestamps_cannot_change_the_result(twin_first: bool, feed: Feed) -> None:
    """Two messages claim one version at the same lab time and arrive together. The lower message id stands."""
    _, _, finished, _ = _seeded(feed)
    seed = only_delivery(feed, finished["id"])
    assert seed["message_id"] == "lab-00001-v1"
    twin = {**seed, "message_id": "lab-00001-v1-again", "result_text": "7.77"}
    planted = with_results(feed, lambda results: results.insert(0, twin) if twin_first else results.append(twin))
    assert _silver_text(planted, finished["id"]) == [("17.5", 1, "final")]


def test_a_superseded_message_that_arrives_twice_is_one_history_row(feed: Feed) -> None:
    _, _, finished, _ = _seeded(feed)
    seed = only_delivery(feed, finished["id"])
    correction = {**seed, "message_id": "m-correction", "result_version": 2, "result_status": "corrected", "result_text": "19.25"}
    resent_final = {**seed, "ingested_at": "2026-08-21T05:00:00Z"}
    planted = with_results(feed, lambda results: results.extend([correction, resent_final]))
    con = build(feed=planted)
    try:
        history = con.execute("SELECT message_id, result_version, ingested_at = ? FROM silver_results_history WHERE result_id = ?",
                              [seed["ingested_at"].replace("Z", ""), finished["id"]]).fetchall()
    finally:
        con.close()
    assert history == [("lab-00001-v1", 1, True)]


def _shuffled(feed: Feed, seed: int) -> Feed:
    out = feed
    for table in feed.bronze:
        out = with_bronze(out, table, random.Random(f"{seed}-{table}").shuffle)
    return out


def _with_ties(feed: Feed) -> Feed:
    """Two ties arrival order could break: one version under two message ids, and one message id with two bodies."""
    _, _, finished, pending = _seeded(feed)
    seed, partial = only_delivery(feed, finished["id"]), only_delivery(feed, pending["id"])
    same_version = {**seed, "message_id": "lab-00001-v1-again", "result_text": "7.77"}
    same_message = {**partial, "result_status": "final", "result_text": "5.25", "lab_out_of_range": False, "ingested_at": "2026-08-01T00:00:00Z"}
    return with_results(feed, lambda results: results.extend([same_version, same_message]))


def _silver_and_gold(feed: Feed) -> dict[str, list[dict[str, Any]]]:
    con = build(feed=feed)
    try:
        return {table: rows(con, table) for table in (*SILVER, *GOLD)}
    finally:
        con.close()


@pytest.mark.parametrize("seed", range(5))
def test_silver_and_gold_are_the_same_for_every_bronze_row_order(seed: int, feed: Feed) -> None:
    tied = _with_ties(feed)
    assert _silver_and_gold(_shuffled(tied, seed)) == _silver_and_gold(tied)


def test_a_correction_under_a_new_result_id_is_caught_without_the_answer_key(feed: Feed) -> None:
    _, _, finished, _ = _seeded(feed)
    seed = only_delivery(feed, finished["id"])
    reissued = {**seed, "message_id": "m-reissued", "result_id": "00000000-new-result-id", "result_version": 2, "result_status": "corrected", "result_text": "19.25"}
    planted = with_results(feed, lambda results: results.append(reissued))
    assert failed_without_answer_key(planted) == {
        "silver_results::unique_lab_observation": [
            "silver_results: 2 row(s) share a lab_observation (requisition_id, biomarker, observation_sub_id) with another row; "
            "first: result_id=00000000-new-result-id"
        ],
        # The order now holds one result more than it asked for.
        "silver_requisitions::reconciles_with_every_ordered_result_arrived": [
            "silver_requisitions: 1 row(s) break every_ordered_result_arrived against their rows in silver_results (this.ordered_results = count(other.result_id) FILTER (WHERE NOT other.added_by_lab)); "
            f"first: requisition_id={seed['requisition_id']}"
        ],
    }


def test_last_arrival_wins_keeps_the_late_final_and_files_the_correction_as_history(feed: Feed) -> None:
    """The planted fault is visible without an answer key: history then holds a version above the current one."""
    _, _, finished, _ = _seeded(feed)
    seed = only_delivery(feed, finished["id"])
    early_correction = {**seed, "message_id": "m-correction", "result_version": 2, "result_status": "corrected", "result_text": "19.25",
                        "ingested_at": "2026-08-20T00:00:00Z"}
    planted = with_results(feed, lambda results: results.append(early_correction))
    query = "SELECT result_version, result_text, current_version FROM silver_results_history WHERE result_id = ?"
    history = {}
    for name, faults in (("clean", frozenset()), ("fault", frozenset({"silver_last_arrival_wins"}))):
        con = build(faults, feed=planted)
        try:
            history[name] = con.execute(query, [finished["id"]]).fetchall()
        finally:
            con.close()
    assert history == {"clean": [(1, "17.5", 2)], "fault": [(2, "19.25", 1)]}


def _standings(messages: list[tuple[str, str, str]]) -> list[tuple[Any, ...]]:
    """(message id, derived version, standing) of each (message id, status, report time) of one result."""
    db = duckdb.connect()
    db.execute("CREATE TABLE messages (result_id VARCHAR, message_id VARCHAR, result_status VARCHAR, lab_reported_at VARCHAR)")
    db.executemany("INSERT INTO messages VALUES ('r', ?, ?, ?)", messages)
    return db.execute(f"SELECT message_id, lab_version, standing FROM ({standing_sql('messages')}) ORDER BY standing").fetchall()


DAY_1, DAY_2, DAY_3, DAY_4 = (f"2026-07-{day}T09:00:00Z" for day in (15, 16, 17, 18))
STANDINGS = {
    "a partial, a final and two corrections": (
        [("p", "partial", DAY_1), ("f", "final", DAY_2), ("c1", "corrected", DAY_3), ("c2", "corrected", DAY_4)],
        [("c2", 3, 1), ("c1", 2, 2), ("f", 1, 3), ("p", 0, 4)],
    ),
    "a correction whose final never arrived is version 2": ([("c", "corrected", DAY_3), ("p", "partial", DAY_1)], [("c", 2, 1), ("p", 0, 2)]),
    "of two finals the one reported first stands": ([("f-late", "final", DAY_3), ("f-early", "final", DAY_2)], [("f-early", 1, 1), ("f-late", 1, 2)]),
    "at one report time the lower message id stands": ([("b", "final", DAY_2), ("a", "final", DAY_2)], [("a", 1, 1), ("b", 1, 2)]),
    "two corrections with one report time are one version": (
        [("c-b", "corrected", DAY_3), ("c-a", "corrected", DAY_3), ("c-later", "corrected", DAY_4)],
        [("c-later", 3, 1), ("c-a", 2, 2), ("c-b", 2, 3)],
    ),
    "a partial reported after the final stays below it": ([("p", "partial", DAY_4), ("f", "final", DAY_2)], [("f", 1, 1), ("p", 0, 2)]),
    "a status the lab does not send has no version and stands last": ([("x", "amended", DAY_4), ("p", "partial", DAY_1)], [("p", 0, 1), ("x", None, 2)]),
}


@pytest.mark.parametrize("name", STANDINGS)
def test_a_messages_version_and_standing_come_from_its_status_report_time_and_message_id(name: str) -> None:
    messages, expected = STANDINGS[name]
    assert _standings(messages) == expected
    assert _standings(messages[::-1]) == expected


@dataclass(frozen=True)
class Outcome:
    """What silver holds for one result, and every generated check that is red."""

    shown: list[tuple[Any, ...]]  # (text, version, status) of the row a member is shown
    history: list[int]            # the lower versions kept
    set_aside: list[str]          # the reason of each quarantined delivery
    red: list[str]


def _outcome(feed: Feed, result_id: str) -> Outcome:
    con = build(feed=feed)
    try:
        shown = con.execute("SELECT result_text, result_version, result_status FROM silver_results WHERE result_id = ?", [result_id]).fetchall()
        history = con.execute("SELECT result_version FROM silver_results_history WHERE result_id = ? ORDER BY 1", [result_id]).fetchall()
        set_aside = con.execute("SELECT reason FROM quarantine_results WHERE result_id = ? ORDER BY 1", [result_id]).fetchall()
        return Outcome(shown, [v for (v,) in history], [r for (r,) in set_aside], sorted(run_all(con, CHECKS)))
    finally:
        con.close()


def _every_arrival(feed: Feed, messages: list[dict[str, Any]]) -> Iterator[Feed]:
    """The feed with `messages` as the only deliveries of their result, in every order of arrival and at both ends of bronze."""
    result_id = messages[0]["result_id"]
    for order in itertools.permutations(range(len(messages))):
        arrived = [{**messages[i], "ingested_at": f"2026-08-20T{10 + slot:02d}:00:00Z"} for slot, i in enumerate(order)]
        for landed in (arrived, arrived[::-1]):
            def replace(results: list[dict[str, Any]], landed: list[dict[str, Any]] = landed) -> None:
                results[:] = [r for r in results if r["result_id"] != result_id] + landed
            yield with_results(feed, replace)


def _version_cases(final: dict[str, Any]) -> dict[str, tuple[list[dict[str, Any]], Outcome]]:
    """Cases A to I for one result whose final reads 17.5 and was reported at 2026-08-17T20:05:00Z."""
    partial = {**final, "message_id": "lab-00001-p", "result_version": 0, "result_status": "partial", "result_text": None, "lab_out_of_range": None,
               "lab_reported_at": "2026-08-17T00:05:00Z"}
    corrected = {**final, "message_id": "lab-00001-c", "result_version": 2, "result_status": "corrected", "result_text": "88.8", "lab_out_of_range": True,
                 "lab_reported_at": "2026-08-18T16:05:00Z"}
    stands, corrects = [("17.5", 1, "final")], [("88.8", 2, "corrected")]
    disagrees = "silver_results::rule_version_agrees_with_the_integration"
    return {
        "A a partial, the final, a correction and the final again": ([partial, final, corrected, dict(final)], Outcome(corrects, [0, 1], [], [])),
        "B two finals under two message ids with two values": (
            [final, {**final, "message_id": "lab-00001-v1-x", "result_text": "55.5", "lab_out_of_range": True}],
            Outcome(stands, [], ["version_conflict"], ["silver_results::quarantine_empty"]),
        ),
        "C a correction with no version number": (
            [final, {**corrected, "result_version": None}], Outcome(corrects, [1], [], ["bronze_results::result_version_not_null", disagrees]),
        ),
        "D a correction numbered below its final": ([final, {**corrected, "result_version": 0}], Outcome(corrects, [1], [], [disagrees])),
        "E one message id with two bodies": (
            [final, {**final, "result_text": "55.5", "lab_out_of_range": True}],
            Outcome([], [], ["message_id_reused", "message_id_reused"], ["silver_requisitions::reconciles_with_every_ordered_result_arrived", "silver_results::quarantine_empty"]),
        ),
        "F a correction left at its final's number": ([final, {**corrected, "result_version": 1}], Outcome(corrects, [1], [], [disagrees])),
        "G a partial numbered above the final": (
            [final, {**partial, "result_version": 2}], Outcome(stands, [0], [], ["silver_results_history::rule_version_agrees_with_the_integration"]),
        ),
        "H the final again under a new message id and a later report time": (
            [final, {**final, "message_id": "lab-00001-v1-r", "lab_reported_at": "2026-08-18T01:05:00Z"}], Outcome(stands, [], [], []),
        ),
        "I the final again with another draw time and reference range": (
            [final, {**final, "message_id": "lab-00001-v1-r", "reference_range": "1 - 2", "drawn_at": "2026-08-15T14:05:00Z"}],
            Outcome(stands, [], ["version_conflict"], ["silver_results::quarantine_empty"]),
        ),
    }


VERSION_CASES = [
    "A a partial, the final, a correction and the final again", "B two finals under two message ids with two values", "C a correction with no version number",
    "D a correction numbered below its final", "E one message id with two bodies", "F a correction left at its final's number",
    "G a partial numbered above the final", "H the final again under a new message id and a later report time",
    "I the final again with another draw time and reference range",
]


@pytest.mark.parametrize("name", VERSION_CASES)
def test_each_version_case_shows_one_value_and_turns_its_check_red_in_every_arrival_order(name: str, feed: Feed) -> None:
    _, _, finished, _ = _seeded(feed)
    final = only_delivery(feed, finished["id"])
    assert (final["message_id"], final["result_text"], final["lab_reported_at"], final["drawn_at"]) == ("lab-00001-v1", "17.5", "2026-08-17T20:05:00Z", "2026-08-16T14:05:00Z")
    cases_by_name = _version_cases(final)
    assert list(cases_by_name) == VERSION_CASES
    messages, expected = cases_by_name[name]
    arrivals = list(_every_arrival(feed, messages))
    assert len(arrivals) == (48 if name.startswith("A") else 4)  # 4! or 2! arrival orders, each at both ends of bronze
    for arrival in arrivals:
        assert _outcome(arrival, finished["id"]) == expected


def test_two_readings_for_a_version_below_the_current_one_set_one_aside_in_every_arrival_order(feed: Feed) -> None:
    """Two corrections reported at one time with 88.8 and 77.7, then a later one: version 2 holds one reading and the other is set aside."""
    _, _, finished, _ = _seeded(feed)
    final = only_delivery(feed, finished["id"])
    first = {**final, "message_id": "lab-00001-c1", "result_version": 2, "result_status": "corrected", "result_text": "88.8", "lab_out_of_range": True,
             "lab_reported_at": "2026-08-18T16:05:00Z"}
    other = {**first, "message_id": "lab-00001-c1-other", "result_text": "77.7"}
    latest = {**first, "message_id": "lab-00001-c2", "result_version": 3, "result_text": "19.25", "lab_out_of_range": False,
              "lab_reported_at": "2026-08-19T09:00:00Z"}
    expected = Outcome([("19.25", 3, "corrected")], [1, 2], ["version_conflict"], ["silver_results::quarantine_empty"])
    arrivals = list(_every_arrival(feed, [final, first, other, latest]))
    assert len(arrivals) == 48
    for arrival in arrivals:
        assert _outcome(arrival, finished["id"]) == expected


def test_with_dedup_by_first_arrival_put_back_a_replayed_message_id_is_settled_by_arrival(feed: Feed, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keeping the copy of a message id that arrived first lets arrival pick the value, with nothing set aside and no check red."""
    every_record = "FROM bronze_results)"
    first_arrival = "FROM bronze_results QUALIFY row_number() OVER (PARTITION BY result_id, message_id ORDER BY ingested_at, raw) = 1)"
    assert STAGED_SQL["result_messages"].count(every_record) == 1
    monkeypatch.setitem(STAGED_SQL, "result_messages", STAGED_SQL["result_messages"].replace(every_record, first_arrival))
    _, _, finished, _ = _seeded(feed)
    final = only_delivery(feed, finished["id"])
    replay = {**final, "result_text": "55.5", "lab_out_of_range": True}
    outcomes = [_outcome(arrival, finished["id"]) for arrival in _every_arrival(feed, [final, replay])]
    final_arrived_first, replay_arrived_first = Outcome([("17.5", 1, "final")], [], [], []), Outcome([("55.5", 1, "final")], [], [], [])
    assert outcomes == [final_arrived_first, final_arrived_first, replay_arrived_first, replay_arrived_first]
