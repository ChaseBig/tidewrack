"""Source fields, foreign keys and quarantine, all generated from the contracts. No test here reads the answer key."""

from __future__ import annotations

from typing import Any

import duckdb
import pytest

from dataplatform.contract import load_contracts, parse
from dataplatform.contract_checks import generate
from dataplatform.feed import Feed
from dataplatform.pipeline import GOLD, build, rows
from tests.dataplatform.support import failed_without_answer_key, only_delivery, with_bronze, with_results
from tests.dataplatform.test_contracts import GOOD


def _seed(feed: Feed) -> dict[str, Any]:
    """The first result of the first member: one version 1 final, message lab-00001-v1."""
    seed = only_delivery(feed, feed.truth.members[0].results[0]["id"])
    assert seed["message_id"] == "lab-00001-v1"
    return seed


def test_a_result_with_a_code_the_catalog_does_not_hold_is_named_and_set_aside(feed: Feed) -> None:
    stray = {**_seed(feed), "message_id": "m-stray", "result_id": "r-stray", "biomarker_code": "99999999"}
    assert failed_without_answer_key(with_results(feed, lambda results: results.append(stray))) == {
        "bronze_results::biomarker_code_references": [
            "bronze_results.biomarker_code: 1 row(s) hold a value bronze_biomarkers.biomarker_code does not; "
            "first: message_id=m-stray, result_id=r-stray, biomarker_code=99999999"
        ],
        "silver_results::quarantine_empty": [
            "silver_results: 1 row(s) set aside in quarantine_results; first: message_id=m-stray, result_id=r-stray, reason=unknown_biomarker_code"
        ],
    }


def test_a_result_with_an_unknown_requisition_is_named_and_set_aside(feed: Feed) -> None:
    orphan = {**_seed(feed), "message_id": "m-orphan", "result_id": "r-orphan", "requisition_id": "no-such-requisition"}
    assert failed_without_answer_key(with_results(feed, lambda results: results.append(orphan))) == {
        "bronze_results::requisition_id_references": [
            "bronze_results.requisition_id: 1 row(s) hold a value bronze_requisitions.requisition_id does not; "
            "first: message_id=m-orphan, result_id=r-orphan, requisition_id=no-such-requisition"
        ],
        "silver_results::quarantine_empty": [
            "silver_results: 1 row(s) set aside in quarantine_results; first: message_id=m-orphan, result_id=r-orphan, reason=unknown_requisition"
        ],
    }


def _under_another_member(feed: Feed) -> Feed:
    seed, other = _seed(feed), feed.truth.members[1].patient_id

    def refile(results: list[dict[str, Any]]) -> None:
        next(r for r in results if r["message_id"] == seed["message_id"])["member_id"] = other
    return with_results(feed, refile)


def test_one_members_result_filed_under_another_member_is_named_and_reaches_no_member_table(feed: Feed) -> None:
    seed = _seed(feed)
    planted = _under_another_member(feed)
    assert failed_without_answer_key(planted) == {
        "bronze_results::consistent_with_requisition_member": [
            "bronze_results: 1 row(s) break requisition_member against bronze_requisitions (this.member_id = other.member_id); "
            f"first: message_id=lab-00001-v1, result_id={seed['result_id']}, requisition_id={seed['requisition_id']}"
        ],
        "silver_results::quarantine_empty": [
            f"silver_results: 1 row(s) set aside in quarantine_results; first: message_id=lab-00001-v1, result_id={seed['result_id']}, reason=member_mismatch"
        ],
        # The order asked for 228 results and silver now holds 227 of them.
        "silver_requisitions::reconciles_with_every_ordered_result_arrived": [
            "silver_requisitions: 1 row(s) break every_ordered_result_arrived against their rows in silver_results (this.ordered_results = count(other.result_id) FILTER (WHERE NOT other.added_by_lab)); "
            f"first: requisition_id={seed['requisition_id']}"
        ],
    }
    con = build(feed=planted)
    try:
        assert con.execute("SELECT count(*) FROM silver_results WHERE result_id = ?", [seed["result_id"]]).fetchall() == [(0,)]
        assert con.execute("SELECT count(*) FROM silver_results").fetchall() == [(1832,)]
    finally:
        con.close()


def test_a_second_message_for_the_current_version_with_another_value_is_a_conflict(feed: Feed) -> None:
    seed = _seed(feed)
    twin = {**seed, "message_id": "lab-00001-v1-again", "result_text": "7.77"}
    assert failed_without_answer_key(with_results(feed, lambda results: results.append(twin))) == {
        "silver_results::quarantine_empty": [
            f"silver_results: 1 row(s) set aside in quarantine_results; first: message_id=lab-00001-v1-again, result_id={seed['result_id']}, reason=version_conflict"
        ],
    }


def test_the_same_reading_under_a_new_message_id_is_a_resend_and_not_a_conflict(feed: Feed) -> None:
    resend = {**_seed(feed), "message_id": "lab-00001-v1-again", "ingested_at": "2026-08-21T05:00:00Z"}
    assert failed_without_answer_key(with_results(feed, lambda results: results.append(resend))) == {}


def test_a_quarantined_message_that_arrives_twice_is_one_quarantine_row(feed: Feed) -> None:
    stray = {**_seed(feed), "message_id": "m-stray", "result_id": "r-stray", "biomarker_code": "99999999"}
    again = {**stray, "ingested_at": "2026-08-21T05:00:00Z"}
    con = build(feed=with_results(feed, lambda results: results.extend([stray, again])))
    try:
        assert con.execute("SELECT message_id, result_id, reason, biomarker_code FROM quarantine_results").fetchall() == [
            ("m-stray", "r-stray", "unknown_biomarker_code", "99999999")
        ]
    finally:
        con.close()


def test_a_quarantined_delivery_moves_no_gold_row(feed: Feed, con: Any) -> None:
    stray = {**_seed(feed), "message_id": "m-stray", "result_id": "r-stray", "biomarker_code": "99999999"}
    orphan = {**_seed(feed), "message_id": "m-orphan", "result_id": "r-orphan", "requisition_id": "no-such-requisition"}
    planted = build(feed=with_results(feed, lambda results: results.extend([stray, orphan])))
    try:
        assert {table: rows(planted, table) for table in GOLD} == {table: rows(con, table) for table in GOLD}
    finally:
        planted.close()


def test_a_renamed_source_field_fails_the_build_by_name(feed: Feed) -> None:
    """With `unit` gone silver cannot tell which numbers the second lab sent in mmol/L, so those and their ranges are left unconverted."""
    def rename(results: list[dict[str, Any]]) -> None:
        for row in results:
            row["units"] = row.pop("unit")
    seed = _seed(feed)
    failed = failed_without_answer_key(with_results(feed, rename))
    assert failed["bronze_results::source_fields"] == [
        f"bronze_results: 2286 record(s) lack the field unit; first: message_id=lab-00001-v1, result_id={seed['result_id']}",
        f"bronze_results: 2286 record(s) carry the field units, which the contract does not declare; first: message_id=lab-00001-v1, result_id={seed['result_id']}",
    ]
    assert sorted(failed) == [
        "bronze_results::source_fields", "silver_results::consistent_with_number_is_one_the_assay_measures", "silver_results::consistent_with_range_is_the_catalogs_for_this_sex",
    ]


def test_a_field_the_contract_does_not_declare_fails_the_build_and_stays_in_the_raw_record(feed: Feed) -> None:
    def add(results: list[dict[str, Any]]) -> None:
        results[0]["abnormal_flag"] = "H"
    planted = with_results(feed, add)
    first = planted.bronze["bronze_results"][0]
    assert failed_without_answer_key(planted) == {
        "bronze_results::source_fields": [
            "bronze_results: 1 record(s) carry the field abnormal_flag, which the contract does not declare; "
            f"first: message_id={first['message_id']}, result_id={first['result_id']}"
        ],
    }
    con = build(feed=planted)
    try:
        kept = con.execute("SELECT raw ->> 'abnormal_flag' FROM bronze_results WHERE message_id = ? AND result_id = ?", [first["message_id"], first["result_id"]]).fetchall()
    finally:
        con.close()
    assert ("H",) in kept


def test_a_field_delivered_as_null_is_present(feed: Feed) -> None:
    assert any(r["unit"] is None for r in feed.bronze["bronze_results"])
    assert failed_without_answer_key(feed) == {}


@pytest.mark.parametrize(
    "change,message",
    [
        ({"columns": {"a": {**GOOD["columns"]["a"], "references": "other"}}}, "column a references 'other'; write it as table.column"),
        ({"consistent_with": {"pair": {"table": "u", "expect": "true"}}}, "consistent_with pair needs exactly expect, join, table"),
        ({"consistent_with": {"pair": {"table": "u", "join": ["b"], "expect": "true"}}}, "consistent_with pair names column\\(s\\) the contract does not declare: b"),
    ],
)
def test_a_malformed_link_is_refused(change: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        parse({**GOOD, **change})


CONTRACT = """table: {table}
layer: gold
tier: internal
owner: o
key: [a]
{extra}columns:
  a: {{type: VARCHAR, nullable: false, phi: none{column}}}
volume: {{min_rows: 1, max_rows: 2}}
"""


@pytest.mark.parametrize(
    "extra,column,message",
    [
        ("", ", references: u.b", "t.a references u.b, which no contract declares"),
        ("", ", references: nope.a", "t.a references nope.a, which no contract declares"),
        ("consistent_with: {pair: {table: u, join: [a], expect: 'true'}}\n", "", ""),
        ("consistent_with: {pair: {table: nope, join: [a], expect: 'true'}}\n", "", "t: consistent_with pair joins nope on \\(a\\), which its contract does not declare"),
        ("quarantine: nope\n", "", "t: quarantine table nope has no contract"),
    ],
    ids=["unknown column", "unknown table", "known join", "unknown join table", "unknown quarantine"],
)
def test_a_contract_may_only_point_at_tables_and_columns_that_exist(tmp_path: Any, extra: str, column: str, message: str) -> None:
    (tmp_path / "t.yaml").write_text(CONTRACT.format(table="t", extra=extra, column=column))
    (tmp_path / "u.yaml").write_text(CONTRACT.format(table="u", extra="", column=""))
    if not message:
        assert set(load_contracts(tmp_path)) == {"t", "u"}
        return
    with pytest.raises(ValueError, match=message):
        load_contracts(tmp_path)


def test_a_cross_table_rule_counts_a_null_as_a_break_and_ignores_rows_with_no_partner() -> None:
    this = parse({**GOOD, "columns": {**GOOD["columns"], "owner": {"type": "VARCHAR", "nullable": True, "phi": "none"}},
                  "consistent_with": {"same_owner": {"table": "u", "join": ["a"], "expect": "this.owner = other.owner"}}})
    db = duckdb.connect()
    db.execute("CREATE TABLE t (a VARCHAR, owner VARCHAR)")
    db.execute("CREATE TABLE u (a VARCHAR, owner VARCHAR)")
    db.execute("INSERT INTO u VALUES ('1', 'x'), ('2', 'y'), ('3', 'z')")
    db.execute("INSERT INTO t VALUES ('1', 'x'), ('9', 'no partner')")
    (check,) = [c for c in generate({"t": this}) if c.name == "consistent_with_same_owner"]
    assert check.run(db) == []
    db.execute("INSERT INTO t VALUES ('3', NULL), ('2', 'x')")
    assert check.run(db) == ["t: 2 row(s) break same_owner against u (this.owner = other.owner); first: a=2"]
    db.execute("DROP TABLE u")
    assert check.run(db)[0].startswith("t: cannot check same_owner: ")


def test_an_event_retried_under_a_new_event_id_is_caught_without_the_answer_key(feed: Feed) -> None:
    def retry(events: list[dict[str, Any]]) -> None:
        events.append({**events[0], "event_id": "ev-retried"})
    assert feed.bronze["bronze_events"][0]["event_id"] == "ev-00000"
    assert failed_without_answer_key(with_bronze(feed, "bronze_events", retry)) == {
        "silver_events::unique_member_event_instant": [
            "silver_events: 2 row(s) share a member_event_instant (member_key, event, occurred_at, properties) with another row; first: event_id=ev-00000"
        ],
    }


@pytest.mark.parametrize("text", ["nan", "17.5 H", "1e5"])
def test_one_result_whose_text_is_not_a_number_a_censored_value_or_a_known_word_fails_by_name(text: str, feed: Feed) -> None:
    seed = _seed(feed)

    def rewrite(results: list[dict[str, Any]]) -> None:
        next(r for r in results if r["message_id"] == seed["message_id"])["result_text"] = text
    assert failed_without_answer_key(with_results(feed, rewrite)) == {
        "silver_results::consistent_with_qualitative_text_is_one_the_assay_reports": [
            "silver_results: 1 row(s) break qualitative_text_is_one_the_assay_reports against bronze_biomarkers "
            "(this.result_kind <> 'qualitative' OR contains(other.qualitative_values, '\"' || this.result_text || '\"')); "
            f"first: result_id={seed['result_id']}, biomarker=alt"
        ],
    }


CHECKED_IN = "2026-08-13 09:00:00"
OUTSIDE_THE_WINDOW = (
    "silver_results: 1 row(s) break drawn_within_two_hours_of_the_visit against silver_requisitions "
    "(this.drawn_at BETWEEN other.visit_at - to_hours(2) AND other.visit_at + to_hours(2)); first: result_id=result-1, requisition_id=req-1")


@pytest.mark.parametrize("drawn_at, problems", [
    ("2026-08-13 11:00:00", []),
    ("2026-08-13 07:00:00", []),
    ("2026-08-13 11:01:00", [OUTSIDE_THE_WINDOW]),
    ("2026-08-13 12:00:00", [OUTSIDE_THE_WINDOW]),
    ("2026-08-13 06:59:00", [OUTSIDE_THE_WINDOW]),
    ("2026-08-13 06:00:00", [OUTSIDE_THE_WINDOW]),
], ids=["two hours after", "two hours before", "two hours and a minute after", "three hours after", "two hours and a minute before",
        "three hours before"])
def test_a_draw_within_two_hours_of_the_check_in_either_way_passes_and_one_a_minute_further_breaks_the_window(
    drawn_at: str, problems: list[str],
) -> None:
    db = duckdb.connect()
    db.execute("CREATE TABLE silver_requisitions (requisition_id VARCHAR, visit_at TIMESTAMP)")
    db.execute("CREATE TABLE silver_results (result_id VARCHAR, requisition_id VARCHAR, drawn_at TIMESTAMP)")
    db.execute("INSERT INTO silver_requisitions VALUES ('req-1', ?)", [CHECKED_IN])
    db.execute("INSERT INTO silver_results VALUES ('result-1', 'req-1', ?)", [drawn_at])
    (check,) = [c for c in generate(load_contracts()) if c.name == "consistent_with_drawn_within_two_hours_of_the_visit"]
    assert check.run(db) == problems
