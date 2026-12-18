"""The bronze, silver and gold build against the oracles, which never read the SQL's output to make their answer."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import pytest

from dataplatform import oracle
from dataplatform.contract import load_contracts
from dataplatform.drift_limits import SHIFTS, shifted
from dataplatform.feed import DAYS, SI_UNITS, Feed, build_feed
from dataplatform.feed_faults import STAMP
from dataplatform.oracle import EXPECTED_SILVER_COLUMNS, compare, expected_gold, expected_silver_results
from dataplatform.pipeline import GOLD, build, main, rows
from dataplatform.result_text import NOTHING_FOUND, is_number, same_answer_sql
from dataplatform.tracking import MEMBER_KEY_SALT, member_key
from generator.catalog import CATALOG
from oracles.results import _NEGATIVE_LABELS
from tests.dataplatform.support import failed_without_answer_key, with_bronze, with_results


@pytest.mark.parametrize("table", GOLD)
def test_gold_matches_the_oracle(table: str, con: duckdb.DuckDBPyConnection, feed: Feed) -> None:
    expected = expected_gold(feed.truth)[table]
    assert expected, "an empty oracle would pass any table"
    assert compare(table, KEYS[table], rows(con, table), expected) == []


KEYS = {"gold_biomarker_summary": ("biomarker",), "gold_member_summary": ("member_key",), "gold_booking_funnel": ("stage",), "gold_ai_summary_daily": ("day",)}


def test_the_oracle_matches_on_the_keys_the_contracts_declare() -> None:
    assert {table: contract.key for table, contract in load_contracts().items() if table in KEYS} == KEYS


def test_silver_results_match_the_oracle_on_every_column_it_speaks_for(con: duckdb.DuckDBPyConnection, feed: Feed) -> None:
    expected = expected_silver_results(feed.truth)
    # Eight members with 221 results of the generator's biomarkers and 7 of the word panel each, and three members with 3 draws
    # each: 8 * 228 + 9. The 221 are 160 for the eighteen biomarkers the generator had before critical values, 16 for platelets,
    # 18 for potassium, 7 for hepatitis C RNA, 8 for the HIV screen, and the critical bound texts of glucose (7), A1c (2) and ferritin (3).
    assert len(expected) == 1833 and set(expected[0]) == set(EXPECTED_SILVER_COLUMNS)
    assert compare("silver_results", ("result_id",), rows(con, "silver_results"), expected) == []


def test_the_silver_oracle_sees_a_changed_text_a_moved_value_and_a_missing_result(con: duckdb.DuckDBPyConnection, feed: Feed) -> None:
    expected = expected_silver_results(feed.truth)
    first = feed.truth.members[0].results[0]["id"]
    actual = [dict(r) for r in rows(con, "silver_results")]
    row = next(r for r in actual if r["result_id"] == first)
    row.update(result_text="17.50", value=17.6)
    actual.remove(next(r for r in actual if r["result_id"] != first))
    problems = compare("silver_results", ("result_id",), actual, expected)
    assert len(problems) == 3 and problems[0].endswith(": missing")
    assert problems[1:] == [
        f"silver_results ('{first}',): result_text is '17.50', expected '17.5'",
        f"silver_results ('{first}',): value is 17.6, expected 17.5",
    ]


def test_the_biomarker_summary_counts_every_kind_and_names_what_its_statistics_cover(con: duckdb.DuckDBPyConnection) -> None:
    """hs-CRP, eight members with ten results each: 1, 1.02, 0.8, 0.8 and 0.80 are numbers, <0.2 and <1 censored low, >0.98 and >3 censored high, one pending."""
    (row,) = [r for r in rows(con, "gold_biomarker_summary") if r["biomarker"] == "hs_crp"]
    assert {k: row[k] for k in ("results", "members", "numeric_results", "censored_low", "censored_high", "qualitative", "pending")} == {
        "results": 80, "members": 8, "numeric_results": 40, "censored_low": 16, "censored_high": 16, "qualitative": 0, "pending": 8,
    }
    assert row["mean_of_numeric"] == 0.884   # (1 + 1.02 + 0.8 + 0.8 + 0.8) / 5
    assert row["median_of_numeric"] == 0.8
    (words,) = [r for r in rows(con, "gold_biomarker_summary") if r["biomarker"] == "ana_screen"]
    assert (words["results"], words["qualitative"], words["pending"], words["numeric_results"], words["mean_of_numeric"], words["median_of_numeric"]) == (24, 16, 8, 0, None, None)


@pytest.mark.parametrize(
    "text,kind,value",
    [
        ("17.5", "numeric", 17.5), ("0", "numeric", 0.0), ("<5", "censored_low", None), ("<= 5", "censored_low", None), (">200", "censored_high", None),
        (">=200", "censored_high", None), ("NEGATIVE", "qualitative", None), ("17.5 H", "qualitative", None), ("nan", "qualitative", None),
        ("1e5", "qualitative", None), ("-3", "qualitative", None), (" 17.5", "qualitative", None), (None, "pending", None),
    ],
)
def test_silver_reads_each_result_text_as_one_kind_and_only_a_number_has_a_value(text: str | None, kind: str, value: float | None, feed: Feed) -> None:
    def rewrite(results: list[dict[str, Any]]) -> None:
        next(r for r in results if r["message_id"] == "lab-00001-v1")["result_text"] = text
    planted = build(feed=with_results(feed, rewrite))
    try:
        assert planted.execute("SELECT result_kind, value, pending FROM silver_results WHERE result_id = ?", [feed.truth.members[0].results[0]["id"]]).fetchall() == [(kind, value, text is None)]
    finally:
        planted.close()


def test_silver_and_the_answer_key_name_the_same_words_for_nothing_found() -> None:
    """Silver keeps its own list on purpose; this is the one place the two lists are held to each other and to the seven words."""
    assert set(NOTHING_FOUND) == {"ABSENT", "NEG", "NEGATIVE", "NONEDETECTED", "NONESEEN", "NONREACTIVE", "NOTDETECTED"} == _NEGATIVE_LABELS


@pytest.mark.parametrize(
    "text,call",
    [
        ("NOT DETECTED", "inside"), ("Not Detected", "inside"), ("NOT  DETECTED", "inside"), ("NOT-DETECTED", "inside"), ("NOT DETECTED.", "inside"),
        ("NOT\tDETECTED", "inside"), ("NEGATIVE ", "inside"), ("NEGATIVE\xa0", "inside"), ("NOT\xa0DETECTED", "inside"),
        ("NEGATIVE", "inside"), ("NON-REACTIVE", "inside"), ("NEG", "inside"), ("NONE SEEN", "inside"), ("None Detected", "inside"), ("ABSENT", "inside"),
        ("DETECTED", "outside"), ("NOT DETECTED..", "outside"), ("POSITIVE", "outside"), ("NEGATIVE NOT DETECTED", "outside"),
    ],
)
def test_a_word_is_inside_a_range_in_words_when_it_is_the_answer_the_range_names(text: str, call: str, feed: Feed) -> None:
    """Against NOT DETECTED, a word is inside in any letter case, spacing or hyphenation with at most one closing period, and as another word for nothing found."""
    (result_id,) = [e.result_id for e in feed.truth.members[0].expectations if e.biomarker == "hcv_rna" and e.scenario == "qualitative_negative"]

    def rewrite(results: list[dict[str, Any]]) -> None:
        for r in results:
            if r["result_id"] == result_id and r["result_text"] is not None:
                r["result_text"] = text
    planted = build(feed=with_results(feed, rewrite))
    try:
        assert planted.execute("SELECT reference_range, range_call FROM silver_results WHERE result_id = ?", [result_id]).fetchall() == [("NOT DETECTED", call)]
    finally:
        planted.close()


# A result text and the lab's range, with the kind and call silver must give the pair. "> OR = 99" is 99 or more, so
# against `65 - 99` it may be 99 (inside) or above it (outside): unknown.
OR_EQUAL_CALLS = {
    ("> OR = 99", "65 - 99"): ("censored_high", "unknown"),
    (">=99", "65 - 99"): ("censored_high", "unknown"),
    ("> 99", "65 - 99"): ("censored_high", "outside"),
    ("> OR = 400", "65 - 99"): ("censored_high", "outside"),
    ("< OR = 65", "65 - 99"): ("censored_low", "unknown"),
    ("< or = 64", "65 - 99"): ("censored_low", "outside"),
    ("< OR = 5", "< 5"): ("censored_low", "unknown"),
    ("<5", "< 5"): ("censored_low", "inside"),
    ("> OR = 5", "< 5"): ("censored_high", "outside"),
    ("< OR = 20", "> 20"): ("censored_low", "outside"),
    ("<OR=0.5", "< 1"): ("censored_low", "inside"),
    ("> OR = 20", "> 20"): ("censored_high", "unknown"),
    (">OR=20", "> OR = 20"): ("censored_high", "inside"),
    ("> OR = 5", "<= 5"): ("censored_high", "unknown"),
    ("< 5", "< OR = 5"): ("censored_low", "inside"),
    ("<= OR = 5", "< 5"): ("qualitative", "unknown"),
}


def test_silver_reads_or_equal_in_a_result_as_the_bound_itself(feed: Feed) -> None:
    """Each pair is set on its own ALT result, delivered once in U/L, so no unit conversion moves a bound."""
    singles = Counter(r["result_id"] for r in feed.bronze["bronze_results"])
    alt = [r["result_id"] for r in feed.bronze["bronze_results"] if r["biomarker_name"] == "ALT" and r["unit"] == "U/L" and singles[r["result_id"]] == 1]
    pairs = dict(zip(alt, OR_EQUAL_CALLS, strict=False))
    assert len(pairs) == len(OR_EQUAL_CALLS)

    def rewrite(results: list[dict[str, Any]]) -> None:
        for r in results:
            if r["result_id"] in pairs:
                r["result_text"], r["reference_range"] = pairs[r["result_id"]]
    planted = build(feed=with_results(feed, rewrite))
    try:
        called = planted.execute("SELECT result_id, result_kind, range_call FROM silver_results WHERE result_id IN ?", [list(pairs)]).fetchall()
    finally:
        planted.close()
    assert {pairs[result_id]: (kind, call) for result_id, kind, call in called} == OR_EQUAL_CALLS


def test_silver_removes_from_a_word_what_classify_reads_as_whitespace_the_hyphen_and_nothing_else() -> None:
    """parse_result collapses every character Python's `\\s` matches before classify spells a word, so silver must remove the same ones."""
    word_with_one_character_inside = "'NOT' || chr(code::INTEGER) || 'DETECTED'"
    one_word = same_answer_sql(word_with_one_character_inside, "'NOTDETECTED'")
    every_character = "range(1, 1114112) AS t(code) WHERE code NOT BETWEEN 55296 AND 57343"
    with duckdb.connect() as con:
        removed = {chr(code) for (code,) in con.execute(f"SELECT code FROM {every_character} AND {one_word}").fetchall()}
    assert removed == {chr(code) for code in range(1, 0x110000) if re.fullmatch(r"[\s-]", chr(code))}


def test_a_lost_trailing_zero_is_a_difference_from_what_the_member_must_be_shown(feed: Feed) -> None:
    """The lab wrote 0.80 and the feed delivers 0.8: the value is the same and the text a member reads is not."""
    printed = next(r for r in feed.bronze["bronze_results"] if r["result_text"] == "0.80")
    planted = shifted(feed, SHIFTS["trailing_zero_lost"])
    built_from = build(feed=planted)
    try:
        problems = compare("silver_results", ("result_id",), rows(built_from, "silver_results"), expected_silver_results(feed.truth))
    finally:
        built_from.close()
    assert f"silver_results ('{printed['result_id']}',): result_text is '0.8', expected '0.80'" in problems
    # Seventeen biomarkers have a reported_precision result per member, each printed with a trailing zero: 8 * 17 = 136. The
    # second lab prints 4 of the glucose ones (82 mg/dL as 4.56) and 4 of the LDL ones (80 mg/dL as 2.07) without one, which
    # leaves 128, and prints 4 glucose results at the range's upper edge as 5.50 mmol/L: 132.
    assert len(problems) == 132 and all(": result_text is " in p for p in problems)


def _count(con: duckdb.DuckDBPyConnection, sql: str) -> int:
    value = con.execute(sql).fetchone()
    assert value is not None
    return int(value[0])


def test_bronze_has_resent_rows_and_silver_keeps_one(con: duckdb.DuckDBPyConnection, feed: Feed) -> None:
    results = sum(len(m.results) for m in feed.truth.members)
    assert _count(con, "SELECT count(*) FROM bronze_results") > results
    assert _count(con, "SELECT count(*) FROM silver_results") == results == _count(con, "SELECT count(DISTINCT result_id) FROM silver_results")
    assert _count(con, "SELECT count(*) FROM bronze_events") > len(feed.truth.events)
    assert _count(con, "SELECT count(*) FROM silver_events") == len(feed.truth.events)


# A delivery in SI units is one whose unit is the SI unit the catalog row names for its biomarker. Potassium arrives in
# mmol/L from every lab, and that is its catalog unit, not an SI delivery.
IN_SI = "FROM silver_results s JOIN bronze_biomarkers k ON k.biomarker = s.biomarker WHERE s.lab_unit = k.si_unit"


def test_si_deliveries_are_converted_to_the_catalog_unit(con: duckdb.DuckDBPyConnection, feed: Feed) -> None:
    """The second lab rounded to two decimals in its SI unit, so the value is that printed number converted, within half a printed step of the generator's."""
    assert _count(con, f"SELECT count(*) {IN_SI}") >= 4
    shown = {e.result_id: e for m in feed.truth.members for e in m.expectations}
    converted = con.execute(f"SELECT s.result_id, s.unit, s.value, s.biomarker, s.result_text {IN_SI}").fetchall()
    assert {b for *_, b, _ in converted} == set(SI_UNITS)
    for result_id, unit, value, biomarker, printed in converted:
        _, per_si_unit = SI_UNITS[biomarker]
        assert unit == CATALOG[biomarker].unit
        assert value == pytest.approx(float(printed) * per_si_unit, abs=1e-6)
        assert abs(value - float(shown[result_id].display or "nan")) <= 0.005 * per_si_unit


def test_the_second_lab_prints_its_value_and_its_range_in_si_units_to_two_decimals(con: duckdb.DuckDBPyConnection) -> None:
    """65 - 99 mg/dL is 3.61 - 5.50 mmol/L, and < 100 mg/dL of LDL is < 2.59. Silver reads the bounds back in the catalog unit, as it does the value."""
    assert _count(con, f"SELECT count(*) {IN_SI} AND NOT regexp_full_match(s.result_text, '[0-9]+[.][0-9]{{2}}')") == 0
    assert con.execute(f"SELECT s.biomarker, s.reference_range, s.range_low, s.range_high {IN_SI} GROUP BY ALL ORDER BY ALL").fetchall() == [
        ("glucose", "3.61 - 5.50", 64.98, 99.0), ("ldl_c", "< 2.59", None, 100.1553),
    ]


@pytest.mark.parametrize("day", DAYS)
def test_no_number_a_lab_prints_carries_a_floats_tail(day: int) -> None:
    """A lab prints a value to its assay's precision. 0.39 + 1.0 written by repr reads 1.3900000000000001."""
    printed = [r["result_text"] for r in build_feed(day=day).bronze["bronze_results"] if is_number(r["result_text"])]
    assert max(len(text.partition(".")[2]) for text in printed) == 3


def test_a_biomarker_whose_catalog_unit_is_mmol_per_litre_is_not_converted(con: duckdb.DuckDBPyConnection, feed: Feed) -> None:
    # Potassium is reported in mmol/L by every lab. Converting by unit alone, and not by the SI unit of the biomarker, would rescale it.
    shown = {e.result_id: e for m in feed.truth.members for e in m.expectations if e.biomarker == "potassium" and e.scenario == "critical_high"}
    assert len(shown) == 8
    kept = con.execute("SELECT result_id, unit, value FROM silver_results WHERE biomarker = 'potassium' AND result_text = '6.5'").fetchall()
    assert sorted(kept) == sorted((result_id, "mmol/L", 6.5) for result_id in shown)


def test_silver_and_events_carry_no_raw_member_id(con: duckdb.DuckDBPyConnection, feed: Feed) -> None:
    ids = {m.patient_id for m in feed.truth.members}
    for table in ("silver_results", "silver_requisitions", "silver_events", *GOLD):
        for row in rows(con, table):
            assert not ids & {str(v) for v in row.values()}, table


def _retried(feed: Feed, properties: Callable[[dict[str, Any]], dict[str, Any]]) -> tuple[Feed, dict[str, Any]]:
    """The feed with its first result view sent again five seconds later, the properties as `properties` writes them."""
    first = next(e for e in feed.bronze["bronze_events"] if e["event"] == "result_viewed")
    received = datetime.strptime(first["received_at"], STAMP) + timedelta(seconds=5)
    retry = {**first, "properties": json.dumps(properties(json.loads(first["properties"]))), "received_at": received.strftime(STAMP)}
    return with_bronze(feed, "bronze_events", lambda events: events.append(retry)), first


def _silver_events_with_id(feed: Feed, event_id: str) -> list[tuple[Any, ...]]:
    con = build(feed=feed)
    try:
        return con.execute("SELECT properties FROM silver_events WHERE event_id = ?", [event_id]).fetchall()
    finally:
        con.close()


def test_an_event_retried_with_its_properties_written_in_another_key_order_is_one_event(feed: Feed) -> None:
    retried, first = _retried(feed, lambda properties: dict(reversed(properties.items())))
    assert retried.bronze["bronze_events"][-1]["properties"] != first["properties"]
    assert _silver_events_with_id(retried, first["event_id"]) == [(first["properties"],)]
    assert failed_without_answer_key(retried) == {}


def test_an_event_retried_with_another_property_value_is_two_bodies_and_fails_the_key(feed: Feed) -> None:
    retried, first = _retried(feed, lambda properties: {**properties, "surface": "android" if properties["surface"] != "android" else "web"})
    assert len(_silver_events_with_id(retried, first["event_id"])) == 2
    assert list(failed_without_answer_key(retried)) == ["silver_events::unique_key"]


def test_invalid_events_are_rejected_at_the_source(con: duckdb.DuckDBPyConnection, feed: Feed) -> None:
    assert feed.truth.invalid_sent > 0
    assert feed.rejected == feed.truth.invalid_sent
    assert _count(con, "SELECT count(*) FROM bronze_events WHERE properties LIKE '%smart_tv%'") == 0


def test_compare_reports_each_kind_of_difference() -> None:
    want = [{"stage": "a", "step": 1, "members": 2, "events": 3}, {"stage": "b", "step": 2, "members": 1, "events": 1}]
    assert compare("gold_booking_funnel", ("stage",), want, want) == []
    got = [{"stage": "a", "step": 1, "members": 2, "events": 4, "email": "x"}, {"stage": "c", "step": 3, "members": 0, "events": 0}]
    assert compare("gold_booking_funnel", ("stage",), got, want) == [
        "gold_booking_funnel ('b',): missing",
        "gold_booking_funnel ('c',): not expected",
        "gold_booking_funnel ('a',): events is 4, expected 3",
        "gold_booking_funnel ('a',): unexpected column(s) email",
    ]
    assert compare("gold_booking_funnel", ("stage",), want + want[:1], want) == ["gold_booking_funnel: 1 duplicate key(s)"]
    floats = [{"day": 1, "opens": 1.0}]
    assert compare("gold_ai_summary_daily", ("day",), [{"day": 1, "opens": 1.0000001}], floats) == []
    assert compare("gold_ai_summary_daily", ("day",), [{"day": 1, "opens": 1.01}], floats) == ["gold_ai_summary_daily (1,): opens is 1.01, expected 1.0"]
    assert compare("gold_ai_summary_daily", ("day",), [{"day": 1, "opens": None}], floats) == ["gold_ai_summary_daily (1,): opens is None, expected 1.0"]
    assert compare("gold_ai_summary_daily", ("day",), [{"day": 1}], floats) == ["gold_ai_summary_daily (1,): column opens missing"]


def test_unknown_faults_are_refused() -> None:
    with pytest.raises(ValueError, match="unknown data fault"):
        build(frozenset({"nope"}))


def test_the_cli_writes_a_warehouse_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "w.duckdb"
    assert main(["--out", str(out)]) == 0
    assert "gold_member_summary" in capsys.readouterr().out
    con = duckdb.connect(str(out), read_only=True)
    assert _count(con, "SELECT count(*) FROM gold_member_summary") == 11
    con.close()


def test_a_corrected_resend_replaces_the_first_delivery(feed: Feed) -> None:
    """A correction must win over the final it corrects, whatever order bronze stores them in and whenever each arrived."""
    bronze = copy.deepcopy(feed.bronze)
    first = next(r for r in bronze["bronze_results"] if r["message_id"] == "lab-00001-v1")
    corrected = {**first, "message_id": "m-corrected", "result_version": 2, "result_status": "corrected", "result_text": "123.45", "ingested_at": "2000-01-01T00:00:00Z"}
    partial = {**first, "message_id": "m-partial", "result_version": 0, "result_status": "partial", "result_text": None, "ingested_at": "2099-01-01T00:00:00Z"}
    bronze["bronze_results"] = [corrected, *bronze["bronze_results"], partial]
    con = build(feed=replace(feed, bronze=bronze))
    try:
        kept = con.execute("SELECT result_text, value FROM silver_results WHERE result_id = ?", [first["result_id"]]).fetchall()
    finally:
        con.close()
    assert kept == [("123.45", 123.45)]


# One result of the day-one feed that the lab reported preliminary, then final, then corrected, a day apart. Its correction
# arrived half an hour before its final, so the last to arrive is not the version that stands.
PRELIMINARY_FINAL_CORRECTED = "ea0fc100-8ea7-512f-9ee6-944f51ce2a2e"


def test_a_result_reported_preliminary_then_final_then_corrected_shows_the_correction_and_keeps_each_earlier_version(
    con: duckdb.DuckDBPyConnection, feed: Feed,
) -> None:
    rid = PRELIMINARY_FINAL_CORRECTED
    assert con.execute("SELECT message_id, result_status, result_text FROM bronze_results WHERE result_id = ? ORDER BY ingested_at", [rid]).fetchall() == [
        ("lab-00143-v0", "partial", None), ("lab-00143-v2", "corrected", "270.00"), ("lab-00143-v1", "final", "271.00")]
    assert con.execute("SELECT result_version, result_status, result_text, message_id FROM silver_results WHERE result_id = ?", [rid]).fetchall() == [
        (2, "corrected", "270.00", "lab-00143-v2")]
    assert con.execute(
        "SELECT result_version, result_status, result_text, message_id FROM silver_results_history WHERE result_id = ? ORDER BY result_version", [rid],
    ).fetchall() == [(0, "partial", None, "lab-00143-v0"), (1, "final", "271.00", "lab-00143-v1")]
    (expected,) = [row for row in expected_silver_results(feed.truth) if row["result_id"] == rid]
    assert (expected["result_text"], expected["value"], expected["pending"]) == ("270.00", 270.0, False)


def test_member_keys_are_salted_in_python_and_sql(con: duckdb.DuckDBPyConnection, feed: Feed) -> None:
    """An unsalted sha256 of a member id can be reversed by hashing candidate ids."""
    assert MEMBER_KEY_SALT, "an empty salt makes member_key a plain hash of the id"
    for m in feed.truth.members:
        plain = hashlib.sha256(m.patient_id.encode("utf-8")).hexdigest()
        assert member_key(m.patient_id) != plain
        (sql_key,) = con.execute("SELECT member_key FROM vault_member_identity WHERE member_id = ?", [m.patient_id]).fetchone() or (None,)
        assert sql_key == member_key(m.patient_id) != plain


def test_the_oracle_and_the_pipeline_agree_on_what_a_number_is_for_every_text_the_feed_carries(con: duckdb.DuckDBPyConnection) -> None:
    """The oracle reads a number its own way on purpose; on the feed's texts it must agree with the one definition the pipeline uses."""
    texts = {r["result_text"] for day in DAYS for r in build_feed(day=day).bronze["bronze_results"]}
    assert {"<1.0 NEG", "3+", "0/1", "RH(D) POSITIVE", "YELLOW", "0.98", "<66.3"} <= texts  # the shapes the feed is built to carry
    assert [t for t in texts if (oracle._number(t) is not None) != is_number(t)] == []
    disagree = [(text, kind) for text, kind in con.execute("SELECT DISTINCT result_text, result_kind FROM silver_results").fetchall() if (kind == "numeric") != is_number(text)]
    assert disagree == []
    assert [is_number(t) for t in ("17.5", "0", "nan", "1e5", "17.5 H", "<5", "", None)] == [True, True, False, False, False, False, False, False]
