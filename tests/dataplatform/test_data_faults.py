"""Plant each data fault and prove the matching data checks catch it, and only those.

CATCHES names the seven coarse data checks, the two oracles among them, and is the mapping the
release check reads. A fault of the lab integration is planted in the two-day feed and in the
five-day delivery, and a check is listed when either build turns it red (dataplatform/checks.py). tests/dataplatform/test_feed_faults.py names, for each fault in the feed, the
generated checks that catch it with no answer key.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from dataplatform import fault_demo, pipeline
from dataplatform.checks import DATA_CHECKS, Examined, built, red_checks
from dataplatform.contract import load_contracts
from dataplatform.contract_checks import generate, run_all
from dataplatform.faults import DATA_FAULTS, READER_PLANTS, SQL_PLANTS, planted
from dataplatform.pipeline import GOLD_SQL, SILVER_SQL, STAGED_SQL, gold_sql, rows, silver_sql, staged_sql

CATCHES: dict[str, tuple[str, ...]] = {
    # A superseded partial kept as current is pending, and none is old enough for the overdue monitor: see test_promote's REFUSED.
    "silver_no_dedup": ("contract_checks", "gold_matches_oracle", "silver_matches_oracle"),
    "silver_last_arrival_wins": ("contract_checks", "gold_matches_oracle", "silver_matches_oracle"),
    "unit_factor_wrong": ("contract_checks", "gold_matches_oracle", "silver_matches_oracle"),
    "censored_cast_to_bound": ("contract_checks", "silver_matches_oracle"),
    "join_fans_out": ("contract_checks", "gold_matches_oracle"),
    "phi_leak_gold": ("contract_checks", "gold_matches_oracle", "phi_policy"),
    "event_breaking_change": ("event_schema_evolution",),
    "stale_feed": ("freshness_volume_monitors",),
    "tracker_skips_validation": ("contract_checks", "events_valid_at_source", "gold_matches_oracle"),
    "number_read_as_float": ("contract_checks", "gold_matches_oracle", "silver_matches_oracle"),
    # Faults in the lab integration that files each ORU^R01 (dataplatform/lab_receiver.py). The answer key holds the text the
    # lab wrote, so it sees every value the integration files wrongly.
    "hl7_correction_read_as_final": ("contract_checks", "gold_matches_oracle", "silver_matches_oracle"),
    "hl7_preliminary_filed_as_final": ("contract_checks", "gold_matches_oracle", "silver_matches_oracle"),
    "hl7_censored_comparator_dropped": ("contract_checks", "gold_matches_oracle", "silver_matches_oracle"),
    "hl7_control_ids_forgotten": ("contract_checks", "gold_matches_oracle", "silver_matches_oracle"),
    # The silver oracle does not compare draw times; gold's last draw does.
    "hl7_draw_time_from_report_time": ("contract_checks", "gold_matches_oracle"),
    # A coded word is counted the same in gold whichever spelling it has; silver shows the code.
    "hl7_coded_answer_filed_as_code": ("contract_checks", "silver_matches_oracle"),
    "hl7_numeric_separator_dropped": ("contract_checks", "gold_matches_oracle", "silver_matches_oracle"),
    # Every result is filed under the lab's patient id, so silver and every gold table are empty, below their volume floors.
    "hl7_first_patient_id_taken": ("contract_checks", "freshness_volume_monitors", "gold_matches_oracle", "silver_matches_oracle"),
    # Seen on the five-day delivery alone, where one facility writes an SPM ahead of its results
    "hl7_results_after_specimen_dropped": ("contract_checks", "gold_matches_oracle", "silver_matches_oracle"),
    # and writes its times to the minute with no offset.
    "hl7_facility_zone_ignored": ("contract_checks", "gold_matches_oracle"),
    # sends a trend flag beside H or L,
    "hl7_last_flag_taken": ("contract_checks", "gold_matches_oracle", "silver_matches_oracle"),
    # and adds a result to each order. The answer key holds that result as filed, added or not, so neither oracle sees this one.
    "hl7_added_result_filed_as_ordered": ("contract_checks",),
    # Faults in the feed. The answer key sees a result's text, value, flag and range, and the gold counts built on them.
    # It holds no draw time, report time, unit as sent, biomarker name or order status, so six of these pass both oracles.
    "final_resent_with_another_unit": ("contract_checks",),
    "two_corrections_claim_one_version": ("contract_checks", "gold_matches_oracle", "silver_matches_oracle"),
    "order_reopened_with_results": ("contract_checks",),
    "draw_time_a_day_early": ("contract_checks", "freshness_volume_monitors", "gold_matches_oracle"),  # two held-back results become overdue
    "range_of_the_other_sex": ("contract_checks", "silver_matches_oracle"),
    "ldl_under_the_hdl_code": ("contract_checks", "gold_matches_oracle", "silver_matches_oracle"),
    "order_duplicated_under_another_member": ("contract_checks", "gold_matches_oracle", "silver_matches_oracle"),
    "member_updated_beside_its_old_row": ("contract_checks", "gold_matches_oracle", "silver_matches_oracle"),
    "catalog_range_for_all_beside_one_per_sex": ("contract_checks", "gold_matches_oracle", "silver_matches_oracle"),
    "censored_bounds_times_ten": ("contract_checks", "silver_matches_oracle"),
    "positive_read_as_negative": ("contract_checks", "silver_matches_oracle"),
    "negative_in_another_case": ("contract_checks", "silver_matches_oracle"),
    "vitamin_d_lost_for_half_the_members": ("contract_checks", "gold_matches_oracle", "silver_matches_oracle"),
    "decimal_read_through_a_float": ("silver_matches_oracle",),
    "ios_clock_an_hour_ahead": ("contract_checks", "gold_matches_oracle"),
    "event_id_reused_for_another_event": ("contract_checks",),
    "booking_completed_by_a_member_who_never_started": ("contract_checks", "gold_matches_oracle"),
    "events_filed_under_another_member": ("contract_checks", "gold_matches_oracle"),
    "views_name_results_the_platform_never_received": ("contract_checks", "gold_matches_oracle"),
    "finals_stamped_three_days_late": ("contract_checks",),
    "correction_numbered_below_its_final": ("contract_checks", "gold_matches_oracle", "silver_matches_oracle"),
    "message_id_replayed_with_another_body": ("contract_checks", "gold_matches_oracle", "silver_matches_oracle"),
    "crp_labelled_mg_dl": ("contract_checks", "silver_matches_oracle"),
    "flags_swapped_pairwise": ("contract_checks", "gold_matches_oracle", "silver_matches_oracle"),
    "glucose_ten_times_too_large": ("contract_checks", "gold_matches_oracle", "silver_matches_oracle"),
    "drawn_after_reported": ("contract_checks", "gold_matches_oracle"),
    "sex_swapped_on_two_members": ("contract_checks", "gold_matches_oracle"),
    # The moved result reaches silver once, under the other order; silver's oracle does not compare the order a result is filed under.
    "result_filed_under_the_members_other_order": ("contract_checks", "gold_matches_oracle"),
    "flag_dropped_on_finished_results": ("contract_checks", "gold_matches_oracle", "silver_matches_oracle"),
    "range_text_cut_short": ("contract_checks", "silver_matches_oracle"),
    "partial_carries_a_value": ("contract_checks", "gold_matches_oracle", "silver_matches_oracle"),
    "mg_dl_labelled_mmol": ("contract_checks", "gold_matches_oracle", "silver_matches_oracle"),
    "name_of_another_biomarker": ("contract_checks",),
    "observation_sent_twice_under_two_result_ids": ("contract_checks", "gold_matches_oracle", "silver_matches_oracle"),
    "catalog_factor_a_tenth": ("contract_checks", "gold_matches_oracle", "silver_matches_oracle"),
    "lab_clock_weeks_fast": ("contract_checks",),
    "correction_sent_as_a_final": ("contract_checks",),
}


def test_every_fault_has_a_catching_check() -> None:
    assert set(CATCHES) == set(DATA_FAULTS)
    assert all(set(checks) <= set(DATA_CHECKS) for checks in CATCHES.values())


def test_every_check_is_proven_by_a_fault() -> None:
    assert {c for checks in CATCHES.values() for c in checks} == set(DATA_CHECKS)


def test_the_clean_build_passes_every_data_check() -> None:
    assert red_checks(frozenset()) == {}


@pytest.mark.parametrize("fault", sorted(DATA_FAULTS))
def test_data_fault_turns_exactly_its_checks_red(fault: str) -> None:
    red = red_checks(frozenset({fault}))
    assert sorted(red) == sorted(CATCHES[fault]), {k: v[:3] for k, v in red.items()}


def test_the_fault_demo_writes_the_release_check_format(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "data-faults.json"
    assert fault_demo.main(["--json", str(out)]) == 0
    data = json.loads(out.read_text())
    assert data["clean_app_passes"] is True
    assert {f["fault"]: f["caught_by"] for f in data["faults"]} == {k: sorted(v) for k, v in CATCHES.items()}
    printed = capsys.readouterr().out
    assert "Clean build: all 7 data checks pass, and the five-day lab delivery passes its 3." in printed
    # Under the table, each fault of the lab integration with the generated checks that catch it on each feed.
    assert """hl7_results_after_specimen_dropped
  two-day feed:      nothing: no message of this feed carries what the fault gets wrong
  five-day delivery: silver_requisitions::reconciles_with_every_ordered_result_arrived, silver_requisitions::reconciles_with_status_agrees_with_its_results
""" in printed
    assert """hl7_draw_time_from_report_time
  two-day feed:      silver_results::consistent_with_drawn_on_the_day_of_the_visit, silver_results::consistent_with_drawn_within_two_hours_of_the_visit
  five-day delivery: silver_results::consistent_with_drawn_on_the_day_of_the_visit, silver_results::consistent_with_drawn_within_two_hours_of_the_visit
""" in printed


def test_the_demo_table_gives_each_column_the_width_of_its_longest_cell() -> None:
    printed = fault_demo.table(("Fault", "Caught by", "Example"), [("a_long_fault_name", "x", "first"), ("b", "one, two", "second")])
    assert printed == "Fault              Caught by  Example\na_long_fault_name  x          first\nb                  one, two   second"


def test_the_fault_demo_fails_when_a_mapping_is_wrong(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    planted = {k: list(v) for k, v in CATCHES.items()}
    with_a_check = {"two-day feed": ["silver_results::quarantine_empty"]}
    monkeypatch.setattr(fault_demo, "examine", lambda faults: Examined({c: ["x"] for f in faults for c in planted[f]}, with_a_check))
    assert fault_demo.main([]) == 0
    monkeypatch.setitem(CATCHES, "stale_feed", ("phi_policy",))
    assert fault_demo.main([]) == 1
    assert "<-- unexpected" in capsys.readouterr().out
    monkeypatch.setattr(fault_demo, "examine", lambda faults: Examined({"phi_policy": ["x"]} if faults else {}, with_a_check))
    assert fault_demo.main([]) == 1


def test_the_fault_demo_fails_when_a_reader_fault_is_caught_by_the_answer_key_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    planted = {k: list(v) for k, v in CATCHES.items()}
    monkeypatch.setattr(fault_demo, "examine", lambda faults: Examined({c: ["x"] for f in faults for c in planted[f]}, {"two-day feed": [], "five-day delivery": []}))
    assert fault_demo.main([]) == 1


def test_a_censored_value_cast_to_its_bound_fails_one_generated_check_and_moves_no_gold_row() -> None:
    """Gold reads `value` for numeric results only, so the cast shows in silver and nowhere a member or analyst reads."""
    faulty, clean = built(frozenset({"censored_cast_to_bound"})), built()
    try:
        failed = run_all(faulty.con, generate(load_contracts()))
        cast = faulty.con.execute("SELECT DISTINCT result_text, result_kind, value FROM silver_results WHERE biomarker = 'hs_crp' AND result_kind LIKE 'censored%' ORDER BY 1").fetchall()
        kept = clean.con.execute("SELECT DISTINCT result_text, result_kind, value FROM silver_results WHERE biomarker = 'hs_crp' AND result_kind LIKE 'censored%' ORDER BY 1").fetchall()
        gold = [rows(b.con, "gold_biomarker_summary") for b in (faulty, clean)]
    finally:
        faulty.con.close()
        clean.con.close()
    assert list(failed) == ["silver_results::rule_value_exactly_when_numeric"]
    assert failed["silver_results::rule_value_exactly_when_numeric"][0].startswith(
        "silver_results: 464 row(s) break value_exactly_when_numeric ((value IS NOT NULL) = (result_kind = 'numeric')); first: result_id="
    )
    # 456 censored results of the generator's biomarkers, 57 per full order, and the antibody index <1.0 NEG of each of those eight members.
    assert cast == [("<0.2", "censored_low", 0.2), ("<1", "censored_low", 1.0), (">0.98", "censored_high", 0.98), (">3", "censored_high", 3.0)]
    assert kept == [("<0.2", "censored_low", None), ("<1", "censored_low", None), (">0.98", "censored_high", None), (">3", "censored_high", None)]
    assert gold[0] == gold[1]


SQL_FAULTS = ["censored_cast_to_bound", "join_fans_out", "number_read_as_float", "phi_leak_gold", "silver_last_arrival_wins", "silver_no_dedup", "unit_factor_wrong"]


def test_the_pipelines_statements_hold_no_fault_switch() -> None:
    """A fault is a text replacement applied to a copy; the statements themselves never mention one."""
    assert sorted(SQL_PLANTS) == SQL_FAULTS
    assert staged_sql() == STAGED_SQL and silver_sql() == SILVER_SQL and gold_sql() == GOLD_SQL
    source = Path(pipeline.__file__).read_text(encoding="utf-8")
    assert not [fault for fault in DATA_FAULTS if fault in source]


@pytest.mark.parametrize("fault", SQL_FAULTS)
def test_a_sql_plant_changes_the_statement_of_every_table_it_names_and_no_other(fault: str) -> None:
    clean = {**STAGED_SQL, **SILVER_SQL, **GOLD_SQL}
    faulty = {**staged_sql(frozenset({fault})), **silver_sql(frozenset({fault})), **gold_sql(frozenset({fault}))}
    assert sorted(table for table in clean if faulty[table] != clean[table]) == sorted({plant.table for plant in SQL_PLANTS[fault]})


def test_a_plant_whose_target_text_is_gone_raises_instead_of_planting_nothing() -> None:
    assert planted({"silver_results": "SELECT 1 WHERE standing = 1"}, ["silver_no_dedup"]) == {"silver_results": "SELECT 1 "}
    with pytest.raises(ValueError, match=r"silver_no_dedup: 'WHERE standing = 1' occurs 0 times in the statement for silver_results; a plant needs exactly one"):
        planted({"silver_results": "SELECT 1 WHERE rank = 1"}, ["silver_no_dedup"])
    with pytest.raises(ValueError, match="occurs 2 times"):
        planted({"silver_results": "WHERE standing = 1 OR WHERE standing = 1"}, ["silver_no_dedup"])
    assert planted({"gold_booking_funnel": "SELECT 1"}, ["silver_no_dedup", "stale_feed"]) == {"gold_booking_funnel": "SELECT 1"}


def test_no_module_of_the_platform_names_a_fault_except_the_two_that_define_them() -> None:
    """Every fault is data in faults.py or feed_faults.py, applied by code that never asks which fault is on."""
    named = {
        path.name: sorted(fault for fault in DATA_FAULTS if f'"{fault}"' in path.read_text(encoding="utf-8"))
        for path in sorted(Path(pipeline.__file__).parent.glob("*.py"))
    }
    assert {name: faults for name, faults in named.items() if faults and name not in ("faults.py", "feed_faults.py")} == {}
    assert named["faults.py"] == sorted({"stale_feed", "event_breaking_change", "tracker_skips_validation", *SQL_PLANTS, *READER_PLANTS})
