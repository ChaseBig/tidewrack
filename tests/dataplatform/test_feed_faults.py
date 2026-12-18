"""Faults that arrive in the feed, each caught with the answer key switched off.

A lab feed has no answer key. Every test here builds from a feed with one fault planted and runs
only the checks the contracts generate, or promotes over a live version with the oracle requirement
replaced by one that passes. RED names, for each fault, every generated check that must go red and
no other.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from dataplatform import promote as promote_module
from dataplatform.contract import load_contracts
from dataplatform.contract_checks import generate
from dataplatform.faults import CODE_FAULTS, DATA_FAULTS, READER_FAULTS
from dataplatform.feed import build_feed
from dataplatform.feed_faults import FEED_FAULTS
from dataplatform.pipeline import build
from dataplatform.promote import promote
from tests.dataplatform.support import failed_without_answer_key

FLAG = "silver_results::rule_lab_flag_agrees_with_its_range"
RANGE = "silver_results::consistent_with_range_is_the_catalogs_for_this_sex"
MEASURES = "silver_results::consistent_with_number_is_one_the_assay_measures"
QUARANTINE = "silver_results::quarantine_empty"
VERSION = "silver_results::rule_version_agrees_with_the_integration"
ARRIVED = "silver_requisitions::reconciles_with_every_ordered_result_arrived"
STATUS = "silver_requisitions::reconciles_with_status_agrees_with_its_results"
VISIT = "silver_results::consistent_with_drawn_on_the_day_of_the_visit"
BEFORE_THE_VISIT = "silver_results::consistent_with_drawn_no_earlier_than_the_visit"
# A draw moved by a day or more is also outside the two hours around its visit.
WITHIN_THE_VISIT = "silver_results::consistent_with_drawn_within_two_hours_of_the_visit"
WORD = "silver_results::consistent_with_qualitative_text_is_one_the_assay_reports"
CENSORED = "silver_results::consistent_with_censored_value_is_one_the_assay_reports"
UNIT = "silver_results::consistent_with_unit_is_the_biomarkers"
NAME = "bronze_results::consistent_with_name_is_the_catalogs_for_its_code"
# Members viewed, in the app, results a fault loses or sets aside, so those views name results silver does not hold.
VIEWED = "silver_events::result_id_references"

RED: dict[str, tuple[str, ...]] = {
    # Messages and versions.
    "final_resent_with_another_unit": (QUARANTINE,),
    "two_corrections_claim_one_version": (VERSION,),
    "correction_numbered_below_its_final": (VERSION,),
    "correction_sent_as_a_final": (QUARANTINE,),
    "message_id_replayed_with_another_body": (ARRIVED, QUARANTINE, VIEWED),  # both bodies are set aside, so each order is one result short
    "partial_carries_a_value": (MEASURES, FLAG, "silver_results::rule_only_a_partial_has_no_value"),
    "observation_sent_twice_under_two_result_ids": (ARRIVED, "silver_results::unique_lab_observation"),
    # Orders and members.
    "order_reopened_with_results": (STATUS,),
    # A dimension row delivered twice: the table's own check names it, and the results it fans out are set aside, one row each.
    "order_duplicated_under_another_member": (
        "bronze_requisitions::unique_key", "bronze_results::consistent_with_requisition_member", ARRIVED, STATUS, "silver_requisitions::unique_key", QUARANTINE, VIEWED,
    ),
    "member_updated_beside_its_old_row": (
        "bronze_members::unique_key", "silver_members::unique_key", "vault_member_identity::unique_key", ARRIVED, STATUS, QUARANTINE, VIEWED,
    ),
    "catalog_range_for_all_beside_one_per_sex": ("bronze_biomarker_details::consistent_with_one_range_for_all_or_one_per_sex", ARRIVED, QUARANTINE, VIEWED),
    # The moved result arrives once and lands whole in the other order, beside that order's own result for the code, on another day.
    # The moved result was drawn at the visit of the order it left, a year before the visit of the order it is filed under.
    "result_filed_under_the_members_other_order": (ARRIVED, STATUS, VISIT, BEFORE_THE_VISIT, WITHIN_THE_VISIT, "silver_results::unique_lab_observation"),
    "vitamin_d_lost_for_half_the_members": (ARRIVED, STATUS, VIEWED),
    "sex_swapped_on_two_members": (RANGE,),
    # Clocks.
    "draw_time_a_day_early": (VISIT, BEFORE_THE_VISIT, WITHIN_THE_VISIT, "silver_results::overdue"),  # two results still pending now read as drawn 136 hours before the build
    "drawn_after_reported": (VISIT, WITHIN_THE_VISIT, "silver_results::rule_drawn_before_reported"),
    # Three days late is also after most of those finals arrived.
    "finals_stamped_three_days_late": ("silver_results::consistent_with_no_lower_version_was_issued_later", "silver_results::rule_reported_before_it_arrived"),
    "lab_clock_weeks_fast": ("silver_results::rule_reported_before_it_arrived",),
    "ios_clock_an_hour_ahead": ("silver_events::rule_sent_before_it_was_received",),
    # Both bodies stay in silver, so neither clock nor arrival picks one, and the key fails.
    "event_id_reused_for_another_event": ("silver_events::unique_key",),
    "booking_completed_by_a_member_who_never_started": ("silver_events::reconciles_with_booking_completed_after_booking_started",),
    "events_filed_under_another_member": ("silver_events::consistent_with_viewed_result_is_the_members",),  # the result viewed is another member's
    # No view joins a result, so the member rule has nothing to compare; the views name results silver does not hold.
    "views_name_results_the_platform_never_received": ("silver_events::result_id_references",),
    # Codes, names, units and ranges.
    # mmol/L is an allowed unit, potassium's, so the second lab's LDL under the HDL code is caught as a unit HDL is not reported in.
    "ldl_under_the_hdl_code": (NAME, CENSORED, MEASURES, RANGE, UNIT, "silver_results::unique_lab_observation"),
    "name_of_another_biomarker": (NAME,),
    "crp_labelled_mg_dl": (UNIT,),
    # A lab that prints in SI units prints its range in them too. A wrong factor, or a unit wrongly called SI, converts both,
    # so the flag still agrees with the range, and the range read back is not the catalog's.
    "mg_dl_labelled_mmol": (MEASURES, RANGE),
    "catalog_factor_a_tenth": (MEASURES, RANGE),
    "range_of_the_other_sex": (RANGE, FLAG),  # the lab set its flags against the range it should have printed
    "range_text_cut_short": (RANGE, FLAG),
    # Values and flags.
    "censored_bounds_times_ten": (CENSORED, FLAG),
    "positive_read_as_negative": (WORD, FLAG),  # urine bacteria never reads NEGATIVE, and the ANA flag still says abnormal
    # `negative` is the answer the range NEGATIVE names, so the lab's flag agrees; the assay never writes it in lower case.
    "negative_in_another_case": (WORD,),
    "glucose_ten_times_too_large": (MEASURES, FLAG),
    "flags_swapped_pairwise": (FLAG,),
    "flag_dropped_on_finished_results": (FLAG,),
    "decimal_read_through_a_float": (),  # every row is valid alone; the table's profile of decimals moves, which promotion sees
}


def test_every_feed_fault_has_its_red_checks_written_down_and_is_no_code_fault() -> None:
    assert set(RED) == set(FEED_FAULTS)
    assert len(FEED_FAULTS) + len(CODE_FAULTS) + len(READER_FAULTS) == len(DATA_FAULTS)
    assert set(FEED_FAULTS) | set(CODE_FAULTS) | set(READER_FAULTS) == set(DATA_FAULTS)
    assert {check for checks in RED.values() for check in checks} <= {check.id for check in generate(load_contracts())}


@pytest.mark.parametrize("fault", sorted(RED))
def test_a_feed_fault_turns_exactly_its_generated_checks_red_with_no_answer_key(fault: str) -> None:
    assert sorted(failed_without_answer_key(build_feed(frozenset({fault})))) == sorted(RED[fault])


# The fault, and how many messages it sets aside: every message about the fanned-out results, each once.
DIMENSION_FAULTS = {
    # Every message of the first order, which matches two requisition rows: 228 results, 11 first values the lab corrected and 16 partials.
    "order_duplicated_under_another_member": 255,
    # Every message of the fourth member's one order, which matches two member rows: 228 results, 4 corrected first values and 15 partials.
    "member_updated_beside_its_old_row": 247,
    # Every message of an ALT result, which matches the member's own range and the new one for every sex: 88 results and 3 corrected first values.
    "catalog_range_for_all_beside_one_per_sex": 91,
}


@pytest.mark.parametrize("fault", sorted(DIMENSION_FAULTS))
def test_a_dimension_row_delivered_twice_sets_its_results_aside_under_that_reason_and_not_as_a_reused_message_id(fault: str) -> None:
    con = build(feed=build_feed(frozenset({fault})))
    try:
        set_aside = con.execute("SELECT reason, count(*), count(DISTINCT (message_id, result_id)) FROM quarantine_results GROUP BY reason").fetchall()
    finally:
        con.close()
    assert set_aside == [("dimension_not_unique", DIMENSION_FAULTS[fault], DIMENSION_FAULTS[fault])]


def test_a_feed_fault_leaves_the_answer_key_as_it_was() -> None:
    clean = build_feed()
    for fault in ("positive_read_as_negative", "sex_swapped_on_two_members", "vitamin_d_lost_for_half_the_members"):
        assert build_feed(frozenset({fault})).truth == clean.truth
        assert build_feed(frozenset({fault})).bronze != clean.bronze


def test_a_float_tail_on_one_decimal_in_twelve_is_refused_at_promotion_by_the_profile_of_decimals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each of the 73 edited records holds a number the assay can report, so no row rule can object. The table's count of decimal places can.

    Of the numbers with one, two and three decimal places, 243, 476 and 8, the fault leaves 220, 428 and 6, and 59, 6 and 8 read
    with 13, 15 and 16.
    """
    monkeypatch.setitem(promote_module.RULES, "oracle", lambda case: None)
    wh = tmp_path / "wh.duckdb"
    assert promote("bronze_results", wh, signoffs=frozenset({"lab-integrations"})).ok
    d = promote("bronze_results", wh, feed=build_feed(frozenset({"decimal_read_through_a_float"})))
    assert d.refused_by == ["distribution"]
    assert d.results["distribution"] == [
        "bronze_results.result_text: PSI of decimals went from 0 to 0.2685 (limit 0.1 at these row counts), "
        "and no Data-Change: bronze_results.result_text [distribution] trailer"
    ]
