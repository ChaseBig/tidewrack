"""Each planted fault in the lab integration: the generated checks that see it with no answer key, and what promotion does with what it moves.

tests/dataplatform/test_data_faults.py holds the coarse checks each one turns red, which the data
demo prints. These are the generated checks underneath, so a lab feed with no answer key still
catches every one, and the promotion cells docs/data-platform.md states.

Each fault is planted in two feeds. RED is the two-day feed, with its monitors. RED_ON_THE_DELIVERY
is the five-day delivery of dataplatform/hl7_delivery.py, by its contract checks alone: it is two
members, too few for a volume or a freshness floor. A fault is empty in the table of a feed whose
messages give it nothing to get wrong.
"""

from __future__ import annotations

import pytest

from dataplatform import promotion_matrix
from dataplatform.checks import built_delivery
from dataplatform.contract import load_contracts
from dataplatform.contract_checks import generate, run_all
from dataplatform.faults import READER_FAULTS
from dataplatform.feed import build_feed
from dataplatform.promotion_matrix import PROMOTED
from tests.dataplatform.support import failed_without_answer_key

FLAG_RULE = "silver_results::rule_lab_flag_agrees_with_its_range"
MEASURING_SPAN = "silver_results::consistent_with_number_is_one_the_assay_measures"
QUARANTINE = "silver_results::quarantine_empty"
DAY_OF_THE_VISIT = "silver_results::consistent_with_drawn_on_the_day_of_the_visit"
WITHIN_THE_VISIT = "silver_results::consistent_with_drawn_within_two_hours_of_the_visit"
ANSWER_LIST = "silver_results::consistent_with_qualitative_text_is_one_the_assay_reports"
EVERY_RESULT_ARRIVED = "silver_requisitions::reconciles_with_every_ordered_result_arrived"
STATUS_AGREES = "silver_requisitions::reconciles_with_status_agrees_with_its_results"
RED: dict[str, tuple[str, ...]] = {
    # Every correction of day one arrives ahead of its final, so it is filed as the result's final and the real final is
    # refused as contradicting it: the value shown is the corrected one, under the wrong status, and no check reads that.
    "hl7_correction_read_as_final": (),
    "hl7_preliminary_filed_as_final": (MEASURING_SPAN, QUARANTINE, FLAG_RULE),
    # `<5` read as 5 is a number the assay's span may not hold, flagged against a range it now sits inside.
    "hl7_censored_comparator_dropped": (MEASURING_SPAN, FLAG_RULE),
    # The correction the lab sent under its final's control id is filed, so one message id carries two bodies and both are set
    # aside: the result reaches no member, its order is short of a result, and an event that viewed it points at nothing.
    "hl7_control_ids_forgotten": (QUARANTINE, "silver_events::result_id_references", EVERY_RESULT_ARRIVED),
    # Every draw is filed on the day its results came back, a day or more after the visit.
    "hl7_draw_time_from_report_time": (DAY_OF_THE_VISIT, WITHIN_THE_VISIT),
    # NEG is not a word the assay reports, and the flag rule cannot judge a code against the range.
    "hl7_coded_answer_filed_as_code": (ANSWER_LIST, FLAG_RULE),
    # 0/1 read as 01 and 3+ read as 3 are numbers, each judged against a range that holds words.
    "hl7_numeric_separator_dropped": (MEASURING_SPAN, FLAG_RULE),
    # Every result is filed under the lab's patient id: no member has it, so nothing reaches silver or gold.
    "hl7_first_patient_id_taken": (
        "bronze_results::consistent_with_requisition_member", "bronze_results::member_id_references",
        "gold_biomarker_summary::volume", "gold_member_summary::volume", "silver_events::result_id_references",
        EVERY_RESULT_ARRIVED, STATUS_AGREES,
        "silver_results::freshness", QUARANTINE, "silver_results::volume", "silver_results_history::volume",
    ),
    # No message of the two-day feed carries an SPM,
    "hl7_results_after_specimen_dropped": (),
    # every time in it carries its offset,
    "hl7_facility_zone_ignored": (),
    # no result carries two flags,
    "hl7_last_flag_taken": (),
    # and the lab adds no result to an order.
    "hl7_added_result_filed_as_ordered": (),
}
RED_ON_THE_DELIVERY: dict[str, tuple[str, ...]] = {
    # The woman's corrected ALT is a second final with another value, set aside as a version conflict.
    "hl7_correction_read_as_final": (QUARANTINE,),
    "hl7_preliminary_filed_as_final": (QUARANTINE, FLAG_RULE),
    "hl7_censored_comparator_dropped": (MEASURING_SPAN, FLAG_RULE),
    # The lab of the five-day delivery reuses no control id.
    "hl7_control_ids_forgotten": (),
    "hl7_draw_time_from_report_time": (DAY_OF_THE_VISIT, WITHIN_THE_VISIT),
    "hl7_coded_answer_filed_as_code": (ANSWER_LIST, FLAG_RULE),
    "hl7_numeric_separator_dropped": (MEASURING_SPAN, FLAG_RULE),
    "hl7_first_patient_id_taken": (
        "bronze_results::consistent_with_requisition_member", "bronze_results::member_id_references", EVERY_RESULT_ARRIVED, STATUS_AGREES, QUARANTINE),
    # The man's facility writes an SPM ahead of each order's results, so every one of his results is dropped: his order is
    # reviewed with no result under it.
    "hl7_results_after_specimen_dropped": (EVERY_RESULT_ARRIVED, STATUS_AGREES),
    # The man's 18:35 in Mountain time is filed as 18:35 UTC, five hours and a quarter before he checked in. Neither check reads
    # the answer key or the offset the integration filed: each reads the draw's instant against the check-in.
    "hl7_facility_zone_ignored": (
        "silver_results::consistent_with_drawn_no_earlier_than_the_visit", "silver_results::consistent_with_drawn_within_two_hours_of_the_visit"),
    # The woman's three lipid results outside their range carry `H~U` or `L~D`: filed with no call, against a range they are outside.
    "hl7_last_flag_taken": (FLAG_RULE,),
    # The antibody index the lab added to each order: one result more than the order asked for, under a row that still
    # carries the wire's name as only an added result does.
    "hl7_added_result_filed_as_ordered": ("bronze_results::rule_name_as_sent_is_kept_for_an_added_result_alone", EVERY_RESULT_ARRIVED),
}
# The faults the two-day feed's messages cannot show, so they move no table of that feed and have no promotion cell.
MOVES_NOTHING_OF_THE_TWO_DAY_FEED = {"hl7_results_after_specimen_dropped", "hl7_facility_zone_ignored", "hl7_last_flag_taken", "hl7_added_result_filed_as_ordered"}
# The faults no generated check sees on the two-day feed; the five-day delivery's checks see each.
SEEN_ON_THE_DELIVERY_ALONE = MOVES_NOTHING_OF_THE_TWO_DAY_FEED | {"hl7_correction_read_as_final"}
REFUSED_AT_SILVER = "contract, oracle"
REFUSED_AT_GOLD = "upstream_contract, oracle"
# Every table each fault moves, promoted alone into an empty warehouse with every owner signing. None is a matrix cell that
# `make data-promote-matrix` requires refused: these faults move bronze rows each valid alone, as a fault in the feed does.
PROMOTION: dict[tuple[str, str], str] = {
    ("hl7_censored_comparator_dropped", "bronze_results"): PROMOTED,
    ("hl7_censored_comparator_dropped", "silver_results"): REFUSED_AT_SILVER,
    ("hl7_censored_comparator_dropped", "gold_biomarker_summary"): REFUSED_AT_GOLD,
    ("hl7_control_ids_forgotten", "bronze_results"): PROMOTED,
    ("hl7_control_ids_forgotten", "silver_results"): REFUSED_AT_SILVER,
    ("hl7_control_ids_forgotten", "quarantine_results"): PROMOTED,
    ("hl7_control_ids_forgotten", "gold_biomarker_summary"): REFUSED_AT_GOLD,
    ("hl7_control_ids_forgotten", "gold_member_summary"): REFUSED_AT_GOLD,
    # Promoted: on this feed the fault changes a status and no value (see RED above). The five-day delivery is where it is caught.
    ("hl7_correction_read_as_final", "bronze_results"): PROMOTED,
    ("hl7_correction_read_as_final", "silver_results"): PROMOTED,
    ("hl7_correction_read_as_final", "silver_results_history"): PROMOTED,
    ("hl7_draw_time_from_report_time", "bronze_results"): PROMOTED,
    ("hl7_draw_time_from_report_time", "silver_results"): "contract",
    ("hl7_draw_time_from_report_time", "gold_member_summary"): REFUSED_AT_GOLD,
    ("hl7_coded_answer_filed_as_code", "bronze_results"): PROMOTED,
    ("hl7_coded_answer_filed_as_code", "silver_results"): REFUSED_AT_SILVER,
    ("hl7_numeric_separator_dropped", "bronze_results"): PROMOTED,
    ("hl7_numeric_separator_dropped", "silver_results"): REFUSED_AT_SILVER,
    ("hl7_numeric_separator_dropped", "gold_biomarker_summary"): REFUSED_AT_GOLD,
    ("hl7_first_patient_id_taken", "bronze_results"): "contract",
    ("hl7_first_patient_id_taken", "silver_results"): "contract, monitors, upstream_contract, oracle",
    ("hl7_first_patient_id_taken", "silver_results_history"): "monitors, upstream_contract",
    ("hl7_first_patient_id_taken", "quarantine_results"): "upstream_contract",
    ("hl7_first_patient_id_taken", "gold_biomarker_summary"): "monitors, upstream_contract, upstream_monitors, oracle",
    ("hl7_first_patient_id_taken", "gold_member_summary"): "monitors, upstream_contract, upstream_monitors, oracle",
    ("hl7_preliminary_filed_as_final", "bronze_results"): PROMOTED,
    ("hl7_preliminary_filed_as_final", "silver_results"): REFUSED_AT_SILVER,
    ("hl7_preliminary_filed_as_final", "silver_results_history"): PROMOTED,
    ("hl7_preliminary_filed_as_final", "quarantine_results"): PROMOTED,
    ("hl7_preliminary_filed_as_final", "gold_biomarker_summary"): REFUSED_AT_GOLD,
    ("hl7_preliminary_filed_as_final", "gold_member_summary"): REFUSED_AT_GOLD,
}


def test_every_reader_fault_is_written_down() -> None:
    assert set(RED) == set(RED_ON_THE_DELIVERY) == set(READER_FAULTS)
    assert {fault for fault, _ in PROMOTION} == set(READER_FAULTS) - MOVES_NOTHING_OF_THE_TWO_DAY_FEED
    assert {fault for fault, red in RED.items() if not red} == SEEN_ON_THE_DELIVERY_ALONE
    assert all(RED[fault] or RED_ON_THE_DELIVERY[fault] for fault in READER_FAULTS)


@pytest.mark.parametrize("fault", sorted(READER_FAULTS))
def test_a_reader_fault_turns_exactly_its_generated_checks_red_with_no_answer_key(fault: str) -> None:
    assert sorted(failed_without_answer_key(build_feed(frozenset({fault})))) == sorted(RED[fault])


@pytest.mark.parametrize("fault", sorted(READER_FAULTS))
def test_a_reader_fault_turns_exactly_its_contract_checks_red_on_the_five_day_delivery_with_no_answer_key(fault: str) -> None:
    b = built_delivery(frozenset({fault}))
    try:
        red = run_all(b.con, generate(load_contracts(), now=b.feed.as_of), "contract")
    finally:
        b.con.close()
    assert sorted(red) == sorted(RED_ON_THE_DELIVERY[fault])


def test_promotion_decides_each_table_a_reader_fault_moves_on_the_two_day_feed_as_written_here() -> None:
    cells = {(c.fault, c.table): c.outcome for fault in sorted(READER_FAULTS) for c in promotion_matrix.fault_cells(fault)}
    assert cells == {cell: outcome if outcome == PROMOTED else f"refused by {outcome}" for cell, outcome in PROMOTION.items()}
