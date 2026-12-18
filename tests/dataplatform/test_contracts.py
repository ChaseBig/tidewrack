"""Every check here comes from a YAML contract. The tests below prove each kind can fail."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import duckdb
import pytest

from dataplatform.contract import CONTRACTS, load_contracts, parse
from dataplatform.contract_checks import generate, main, run_all
from dataplatform.feed import AS_OF, Feed, build_feed
from dataplatform.pipeline import BRONZE, GOLD, SILVER, VAULT
from tests.dataplatform.support import failed_without_answer_key, scratch_copy, with_results

CHECKS = generate(load_contracts())


def test_every_table_has_a_contract_and_every_contract_a_table() -> None:
    assert set(load_contracts()) == {*BRONZE, *VAULT, *SILVER, *GOLD}


def test_every_contract_declares_an_owner_a_tier_and_volume() -> None:
    contracts = load_contracts().values()
    for c in contracts:
        assert c.owner and c.tier and c.max_rows >= c.min_rows >= 0, c.table
    assert [c.table for c in contracts if c.min_rows == 0] == ["quarantine_results"]
    assert len(CHECKS) > 100


@pytest.mark.parametrize("check", CHECKS, ids=[c.id for c in CHECKS])
def test_generated_check_passes_on_the_clean_build(check: Any, con: duckdb.DuckDBPyConnection) -> None:
    assert check.run(con) == []


def _failed(copy: duckdb.DuckDBPyConnection, table: str, now: Any = AS_OF) -> dict[str, list[str]]:
    checks = [c for c in generate(load_contracts(), now=now) if c.table == table]
    return run_all(copy, checks)


# (table, the statement that breaks it, the check that must go red, any other check the same break cannot avoid)
BREAKS: list[tuple[str, str, str, tuple[str, ...]]] = [
    ("gold_member_summary", "UPDATE gold_member_summary SET sex = NULL WHERE member_key = (SELECT min(member_key) FROM gold_member_summary)", "gold_member_summary::sex_not_null", ()),
    ("gold_member_summary", "UPDATE gold_member_summary SET sex = 'other' WHERE member_key = (SELECT min(member_key) FROM gold_member_summary)", "gold_member_summary::sex_allowed_values", ()),
    ("silver_events", "UPDATE silver_events SET version = 'one' WHERE event_id = 'ev-00000'", "silver_events::version_pattern", ()),
    # A member key no member holds also has no results in silver to reconcile with.
    ("gold_member_summary", "UPDATE gold_member_summary SET member_key = repeat('0', 64) WHERE member_key = (SELECT min(member_key) FROM gold_member_summary)", "gold_member_summary::member_key_references",
     ("gold_member_summary::reconciles_with_counts_are_the_members_results",)),
    ("silver_results", "UPDATE silver_results SET member_key = (SELECT max(member_key) FROM silver_members) WHERE member_key = (SELECT min(member_key) FROM silver_members)", "silver_results::consistent_with_requisition_member", ()),
    ("silver_results", "INSERT INTO quarantine_results VALUES ('m', 'r', repeat('0', 64), 'member_mismatch', 'q', '90000000', TIMESTAMP '2026-08-21 00:00:00')", "silver_results::quarantine_empty", ()),
    ("gold_member_summary", "UPDATE gold_member_summary SET requisitions = 0 WHERE member_key = (SELECT min(member_key) FROM gold_member_summary)", "gold_member_summary::requisitions_min", ()),
    # The copied row joins the same results, so each of them is counted twice.
    ("gold_member_summary", "INSERT INTO gold_member_summary SELECT * FROM gold_member_summary LIMIT 1", "gold_member_summary::unique_key",
     ("gold_member_summary::reconciles_with_counts_are_the_members_results",)),
    ("gold_member_summary", "ALTER TABLE gold_member_summary ADD COLUMN email VARCHAR", "gold_member_summary::columns_and_types", ()),
    ("gold_member_summary", "DELETE FROM gold_member_summary WHERE results > 3", "gold_member_summary::volume", ()),
    # A value of a billion is also not the lab's number, and not one the glucose assay measures.
    ("silver_results", "UPDATE silver_results SET value = 1e9 WHERE biomarker = 'glucose' AND result_kind = 'numeric'", "silver_results::value_max",
     ("silver_results::consistent_with_value_is_the_lab_number_in_the_catalog_unit", "silver_results::consistent_with_number_is_one_the_assay_measures")),
    ("silver_results_history", "UPDATE silver_results_history SET current_version = result_version WHERE message_id = 'lab-00011-v1'", "silver_results_history::rule_older_than_current", ()),
    ("gold_biomarker_summary", "UPDATE gold_biomarker_summary SET members = members + 1 WHERE biomarker = 'alt'", "gold_biomarker_summary::reconciles_with_counts_are_the_biomarkers_results", ()),
    ("silver_requisitions", "UPDATE silver_requisitions SET ordered_results = ordered_results + 1 WHERE requisition_id = (SELECT min(requisition_id) FROM silver_requisitions)",
     "silver_requisitions::reconciles_with_every_ordered_result_arrived", ()),
]


@pytest.mark.parametrize("table,sql,check_id,also", BREAKS, ids=[b[2] for b in BREAKS])
def test_each_generated_check_kind_can_fail(table: str, sql: str, check_id: str, also: tuple[str, ...], con: duckdb.DuckDBPyConnection, tmp_path: Path) -> None:
    copy = scratch_copy(con, tmp_path)
    assert _failed(copy, table) == {}
    copy.execute(sql)
    failed = _failed(copy, table)
    assert sorted(failed) == sorted([check_id, *also]), failed


def test_a_booking_completed_in_the_second_its_start_was_stamped_passes_and_one_a_second_before_it_fails(con: duckdb.DuckDBPyConnection, tmp_path: Path) -> None:
    """Events are stamped to the second, so the same second says nothing about which came first. A completion stamped before any start does."""
    copy = scratch_copy(con, tmp_path)
    member = "(SELECT min(member_key) FROM silver_events WHERE event = 'booking_completed')"
    completion = f"event = 'booking_completed' AND member_key = {member}"
    copy.execute(f"UPDATE silver_events SET occurred_at = (SELECT min(occurred_at) FROM silver_events WHERE event = 'booking_started' AND member_key = {member}) WHERE {completion}")
    assert _failed(copy, "silver_events") == {}
    copy.execute(f"UPDATE silver_events SET occurred_at = occurred_at - INTERVAL 1 SECOND WHERE {completion}")
    assert list(_failed(copy, "silver_events")) == ["silver_events::reconciles_with_booking_completed_after_booking_started"]


def test_a_bound_printed_in_si_units_matches_the_catalog_at_the_catalogs_precision_and_one_printed_as_sent_matches_exactly(con: duckdb.DuckDBPyConnection, tmp_path: Path) -> None:
    """The catalog's glucose range is 65 - 99, whole numbers. 65.49 rounds to 65 and 65.5 to 66."""
    copy = scratch_copy(con, tmp_path)
    second_lab, first_lab = "lab_unit = 'mmol/L' AND biomarker = 'glucose'", "lab_unit = 'mg/dL' AND biomarker = 'glucose'"
    copy.execute(f"UPDATE silver_results SET range_low = 65.49 WHERE {second_lab}")
    assert _failed(copy, "silver_results") == {}
    copy.execute(f"UPDATE silver_results SET range_low = 65.5 WHERE {second_lab}")
    assert list(_failed(copy, "silver_results")) == ["silver_results::consistent_with_range_is_the_catalogs_for_this_sex"]
    copy.execute(f"UPDATE silver_results SET range_low = 64.98 WHERE {second_lab}")
    copy.execute(f"UPDATE silver_results SET range_low = 65.01 WHERE {first_lab}")
    assert list(_failed(copy, "silver_results")) == ["silver_results::consistent_with_range_is_the_catalogs_for_this_sex"]


def test_a_retyped_column_fails_the_shape_check(con: duckdb.DuckDBPyConnection, tmp_path: Path) -> None:
    copy = scratch_copy(con, tmp_path)
    copy.execute("ALTER TABLE gold_booking_funnel ALTER step TYPE VARCHAR")
    failed = _failed(copy, "gold_booking_funnel")
    assert failed["gold_booking_funnel::columns_and_types"] == ["gold_booking_funnel.step: type VARCHAR, contract says INTEGER"]
    copy.execute("ALTER TABLE gold_booking_funnel DROP COLUMN events")
    assert "gold_booking_funnel: column events missing" in _failed(copy, "gold_booking_funnel")["gold_booking_funnel::columns_and_types"]


def test_freshness_fails_when_the_newest_row_is_too_old(con: duckdb.DuckDBPyConnection, tmp_path: Path) -> None:
    copy = scratch_copy(con, tmp_path)
    assert _failed(copy, "silver_results", now=AS_OF + timedelta(hours=30))["silver_results::freshness"] == [
        "silver_results: 0 of 1833 rows have ingested_at within 24 hours of 2026-08-22 12:00; the contract needs 150"
    ]
    copy.execute("DELETE FROM silver_results")
    assert _failed(copy, "silver_results")["silver_results::freshness"] == ["silver_results: no rows, so no freshness"]


def test_one_fresh_row_does_not_make_a_stopped_feed_fresh(feed: Feed) -> None:
    """The feed stopped three days ago and one row is stamped an hour before the build."""
    def stamp_one(results: list[dict[str, Any]]) -> None:
        results[0]["ingested_at"] = "2026-08-21T05:00:00Z"
    stopped = with_results(build_feed(frozenset({"stale_feed"})), stamp_one)
    failed = failed_without_answer_key(stopped)
    assert failed["bronze_results::freshness"] == [
        "bronze_results: 1 of 2286 rows have ingested_at within 24 hours of 2026-08-21 06:00; the contract needs 150"
    ]
    assert set(failed) == {"bronze_results::freshness", "silver_results::freshness"}
    assert failed_without_answer_key(feed) == {}


def test_freshness_counts_the_rows_inside_the_limit(con: duckdb.DuckDBPyConnection, tmp_path: Path) -> None:
    """A count and not a share: the table keeps its history, so the share of fresh rows falls with every load."""
    copy = scratch_copy(con, tmp_path)
    # Every row arrived within 22 hours of the build, so moving all but the last 150 of 2286 out of the window leaves 150 fresh.
    copy.execute("UPDATE bronze_results SET ingested_at = '2026-08-19T00:00:00Z' WHERE rowid < 2136")
    assert _failed(copy, "bronze_results") == {}  # 150 of 2286 rows are fresh, and the contract needs 150
    copy.execute("UPDATE bronze_results SET ingested_at = '2026-08-19T00:00:00Z' WHERE rowid < 2137")
    assert _failed(copy, "bronze_results") == {
        "bronze_results::freshness": ["bronze_results: 149 of 2286 rows have ingested_at within 24 hours of 2026-08-21 06:00; the contract needs 150"]
    }


def test_a_result_pending_exactly_five_days_after_its_draw_is_not_overdue_and_one_a_second_later_is(con: duckdb.DuckDBPyConnection) -> None:
    """The oldest pending results of day one were drawn at 2026-08-16 14:05, 44 of them: two members, one per biomarker of the generator."""
    five_days_on = datetime(2026, 8, 21, 14, 5, tzinfo=timezone.utc)
    assert "silver_results::overdue" not in _failed(con, "silver_results", now=five_days_on)
    (overdue,) = _failed(con, "silver_results", now=five_days_on + timedelta(seconds=1))["silver_results::overdue"]
    assert overdue.startswith("silver_results: 44 row(s) where pending have drawn_at more than 120 hours before 2026-08-21 14:05; first: result_id=")


def test_a_row_stamped_ahead_of_the_clock_fails_freshness_by_name(con: duckdb.DuckDBPyConnection, tmp_path: Path) -> None:
    copy = scratch_copy(con, tmp_path)
    copy.execute("UPDATE bronze_results SET ingested_at = '2026-08-21T06:05:00Z' WHERE message_id = 'lab-00001-v1'")
    assert _failed(copy, "bronze_results") == {}
    copy.execute("UPDATE bronze_results SET ingested_at = '2026-08-21T06:05:01Z' WHERE message_id = 'lab-00001-v1'")
    assert _failed(copy, "bronze_results") == {
        "bronze_results::freshness": ["bronze_results: 1 row(s) have ingested_at more than 5 minutes after 2026-08-21 06:00; the newest is 2026-08-21 06:05:01"]
    }


def test_a_check_on_a_missing_column_reports_instead_of_raising(con: duckdb.DuckDBPyConnection, tmp_path: Path) -> None:
    copy = scratch_copy(con, tmp_path)
    copy.execute("ALTER TABLE gold_ai_summary_daily DROP COLUMN opens")
    failed = _failed(copy, "gold_ai_summary_daily")
    assert failed["gold_ai_summary_daily::opens_min"][0].startswith("gold_ai_summary_daily.opens: cannot check below 1")


GOOD = {"table": "t", "layer": "gold", "tier": "internal", "owner": "o", "key": ["a"], "columns": {"a": {"type": "VARCHAR", "nullable": False, "phi": "none"}}, "volume": {"min_rows": 1, "max_rows": 2}}


@pytest.mark.parametrize(
    "change,message",
    [
        ({"colour": "x"}, "unknown key"),
        ({"tier": "public"}, "tier must be"),
        ({"layer": "platinum"}, "layer must be"),
        ({"owner": ""}, "needs an owner"),
        ({"columns": {"a": {"type": "VARCHAR", "nullable": False}}}, "needs phi"),
        ({"columns": {"a": {"type": "VARCHAR", "nullable": False, "phi": "none", "unique": True}}}, "unknown key"),
        ({"columns": {}}, "no columns"),
        ({"key": ["b"]}, "key"),
        ({"freshness": {"column": "b", "max_age_hours": 1, "min_fresh_rows": 9, "max_future_skew_minutes": 5}}, "freshness column"),
        ({"columns": {"a": {"nullable": False, "phi": "none"}}}, "column a needs type"),
        ({"columns": {"a": {"type": "VARCHAR", "phi": "none"}}}, "column a needs nullable"),
        ({"key": ["b"]}, "key names column\\(s\\) the contract does not declare: b"),
        ({"row_label": ["b"]}, "row_label names column\\(s\\) the contract does not declare: b"),
        ({"unique": {"pair": ["a", "b"]}}, "unique pair names column\\(s\\) the contract does not declare: b"),
        ({"freshness": {"column": "a", "max_age_hours": 1}}, "freshness needs exactly column, max_age_hours, max_future_skew_minutes, min_fresh_rows"),
        ({"overdue": {"column": "a", "max_age_hours": 1}}, "overdue needs exactly column, max_age_hours, where"),
        ({"overdue": {"column": "nope", "where": "true", "max_age_hours": 1}}, "overdue column names column\\(s\\) the contract does not declare: nope"),
        ({"revision": ["b"]}, "revision names column\\(s\\) the contract does not declare: b"),
        ({"volume": {"min_rows": 1}}, "volume needs min_rows and max_rows"),
        ({"volume": {"min_rows": 1, "max_rows": 2, "max_shrink": 0.2}}, "volume needs min_rows and max_rows, and may give max_change"),
        ({"raw_record": "a"}, "only a bronze table, names its raw_record"),
        ({"layer": "bronze"}, "only a bronze table, names its raw_record"),
        ({"layer": "bronze", "raw_record": "b"}, "raw_record names column\\(s\\) the contract does not declare: b"),
    ],
)
def test_a_malformed_contract_is_refused(change: dict[str, Any], message: str) -> None:
    assert parse(GOOD).table == "t"
    with pytest.raises(ValueError, match=message):
        parse({**GOOD, **change})


def test_the_file_name_must_match_the_table(tmp_path: Any) -> None:
    (tmp_path / "other.yaml").write_text((CONTRACTS / "gold_booking_funnel.yaml").read_text())
    with pytest.raises(ValueError, match="file name must match"):
        load_contracts(tmp_path)


def test_the_cli_runs_every_check(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 0
    assert f"{len(CHECKS)} passed, 0 failed" in capsys.readouterr().out
    assert main(["--kind", "monitor"]) == 0


def test_the_cli_measures_freshness_from_the_time_it_is_given(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--kind", "monitor", "--now", "2026-08-21T06:00:00+00:00"]) == 0
    capsys.readouterr()
    assert main(["--kind", "monitor", "--now", "2026-08-25T06:00:00+00:00"]) == 1
    out = capsys.readouterr().out
    assert "FAIL bronze_results::freshness: bronze_results: 0 of 2286 rows have ingested_at within 24 hours of 2026-08-25 06:00; the contract needs 150" in out
    # Every pending result of the eight full orders, 22 each.
    assert "FAIL silver_results::overdue: silver_results: 176 row(s) where pending have drawn_at more than 120 hours before 2026-08-25 06:00" in out
    assert "5 failed" in out


def test_an_empty_table_fails_its_volume_check(con: duckdb.DuckDBPyConnection, tmp_path: Path) -> None:
    copy = scratch_copy(con, tmp_path)
    copy.execute("DELETE FROM gold_member_summary")
    failed = _failed(copy, "gold_member_summary")
    assert "gold_member_summary::volume" in failed, failed
    assert failed["gold_member_summary::volume"][0].startswith("gold_member_summary: 0 rows, expected ")


def test_a_table_over_its_row_ceiling_fails_its_volume_check() -> None:
    # A volume monitor that ignored max_rows passed every test.
    contract = parse({**GOOD, "volume": {"min_rows": 1, "max_rows": 1}})
    db = duckdb.connect()
    db.execute("CREATE TABLE t (a VARCHAR)")
    db.execute("INSERT INTO t VALUES ('x'), ('y')")
    (volume,) = [check for check in generate({"t": contract}) if check.name == "volume"]
    assert volume.run(db) == ["t: 2 rows, expected 1 to 1"]
    db.execute("DELETE FROM t WHERE a = 'y'")
    assert volume.run(db) == []


def test_a_rule_names_the_first_row_that_breaks_it_and_counts_a_null_as_a_break() -> None:
    contract = parse({**GOOD, "columns": {**GOOD["columns"], "low": {"type": "INTEGER", "nullable": True, "phi": "none"}, "high": {"type": "INTEGER", "nullable": True, "phi": "none"}},
                      "rules": {"low_below_high": "low < high"}})
    db = duckdb.connect()
    db.execute("CREATE TABLE t (a VARCHAR, low INTEGER, high INTEGER)")
    db.execute("INSERT INTO t VALUES ('ok', 1, 2)")
    (rule,) = [check for check in generate({"t": contract}) if check.name == "rule_low_below_high"]
    assert rule.run(db) == []
    db.execute("INSERT INTO t VALUES ('z-null', NULL, 2), ('m-equal', 2, 2)")
    assert rule.run(db) == ["t: 2 row(s) break low_below_high (low < high); first: a=m-equal"]
    db.execute("ALTER TABLE t DROP COLUMN high")
    assert rule.run(db)[0].startswith("t: cannot check low_below_high: ")


def test_a_unique_set_counts_every_row_that_shares_its_columns() -> None:
    contract = parse({**GOOD, "columns": {**GOOD["columns"], "b": {"type": "VARCHAR", "nullable": True, "phi": "none"}}, "unique": {"b_once": ["b"]}})
    db = duckdb.connect()
    db.execute("CREATE TABLE t (a VARCHAR, b VARCHAR)")
    db.execute("INSERT INTO t VALUES ('1', 'x'), ('2', 'y')")
    (unique,) = [check for check in generate({"t": contract}) if check.name == "unique_b_once"]
    assert unique.run(db) == []
    db.execute("INSERT INTO t VALUES ('3', 'y'), ('4', 'y')")
    assert unique.run(db) == ["t: 3 row(s) share a b_once (b) with another row; first: a=2"]
