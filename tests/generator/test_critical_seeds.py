"""The fixture catalog's critical objects and the results seeded around their bounds, against tables typed by hand in tests/critical_cases.py."""

from __future__ import annotations

from typing import Any, Optional

import pytest

from app.store import seeded_store
from contracts.member_app import Critical
from generator.catalog import CATALOG, OFF, Biomarker, CriticalTiers, Sex, Tier, off_beside, on
from generator.member_app import details, member
from generator.scenarios import Scenario
from tests.critical_cases import CATALOG_CRITICAL, SEEDED_CASES

SEEDED_BIOMARKERS = {case.biomarker for case in SEEDED_CASES}
# The seeded members with no critical result, by label, typed here: each has every seeded result but the ones typed as placed.
NOTHING_WITHHELD = {"reviewed", "blocked"}


def _flags_and_lists(critical: Critical) -> dict[str, Any]:
    return critical.model_dump(exclude={"id", "sexSpecificId"})


def test_the_details_payload_states_exactly_the_critical_objects_typed_by_hand() -> None:
    by_id = {b.catalog_id: key for key, b in CATALOG.items()}
    stated = {(by_id[row["biomarkerId"]], row["sex"]): {k: v for k, v in row["critical"].items() if k not in ("id", "sexSpecificId")}
              for row in details() if row["critical"] is not None}
    assert stated == {where: _flags_and_lists(critical) for where, critical in CATALOG_CRITICAL.items()}


def test_ferritin_has_a_male_row_with_a_critical_object_and_a_female_row_with_none() -> None:
    ferritin = [row for row in details() if row["biomarkerId"] == CATALOG["ferritin"].catalog_id]
    assert {row["sex"]: row["critical"] is not None for row in ferritin} == {"Male": True, "Female": False}


def test_each_seeded_case_names_the_critical_object_its_members_row_states() -> None:
    for case in SEEDED_CASES:
        row_sex = "All" if not CATALOG[case.biomarker].sex_ranges else case.sexes[0]
        assert len(case.sexes) == 1 or row_sex == "All", f"{case.biomarker}: one row per sex needs one case per sex"
        assert CATALOG_CRITICAL.get((case.biomarker, row_sex)) == case.critical, (case.biomarker, case.text)


def test_the_seeded_results_of_those_biomarkers_are_the_typed_cases_and_the_answer_key_holds_the_ones_typed_as_placed() -> None:
    store = seeded_store()
    for member_id in store.ids():
        record = store.get(member_id)
        assert record is not None
        sex = record.sex.value.title()
        typed = {(case.biomarker, case.text, case.unit): case.placed is not None for case in SEEDED_CASES if sex in case.sexes}
        if record.label in NOTHING_WITHHELD:
            typed = {result: False for result, placed in typed.items() if not placed}
        seeded = {(e.biomarker, e.display, e.unit): e.held for e in record.expectations if e.biomarker in SEEDED_BIOMARKERS and not e.pending}
        assert seeded == typed, record.label


def test_the_members_seeded_with_nothing_withheld_are_the_two_typed_here_and_the_answer_key_holds_none_of_their_results() -> None:
    store = seeded_store()
    records = [record for record in map(store.get, store.ids()) if record is not None]
    assert {record.label for record in records if not any(e.held for e in record.expectations)} == NOTHING_WITHHELD
    assert {record.label: len(record.results) for record in records} == {
        # 221 results seeded for a member; a male one has 37 the answer key holds and a female one 33.
        "reviewed": 184, "blocked": 188, "awaiting": 221, "drawn_after_midnight": 221, "drawn_before_midnight": 221,
    }


def test_a_result_that_stays_keeps_its_id_when_the_held_ones_are_left_out() -> None:
    scenarios = list(Scenario)
    whole = member(seed=11, sex=Sex.MALE, scenarios=scenarios)
    without = member(seed=11, sex=Sex.MALE, scenarios=scenarios, nothing_withheld=True)
    held = {e.result_id for e in whole.expectations if e.held}
    assert len(held) == 37
    assert without.results == [row for row in whole.results if row["id"] not in held]
    for kept, full in zip(without.requisitions, whole.requisitions, strict=True):
        assert (kept["id"], kept["visits"][0]["id"], kept["visits"][0]["confirmationCode"]) == (full["id"], full["visits"][0]["id"], full["visits"][0]["confirmationCode"])


def test_every_bound_text_of_the_catalog_is_seeded_for_every_member_that_has_its_critical_results() -> None:
    store = seeded_store()
    listed = sorted((key, text) for key, b in CATALOG.items() for text in b.critical_bound_texts)
    assert len(listed) == 32
    for record in (record for record in map(store.get, store.ids()) if record is not None and record.label not in NOTHING_WITHHELD):
        assert sorted((e.biomarker, e.display) for e in record.expectations if e.scenario == "critical_bound") == listed


def _biomarker(unit: Optional[str], range_text: str, **critical: Any) -> Biomarker:
    return Biomarker("x_marker", "X", "1-1", unit, range_text, **critical)


@pytest.mark.parametrize(
    ("unit", "range_text", "critical", "message"),
    [
        ("mg/dL", "< 100", {"critical": CriticalTiers(priority2=on("DETECTED"))}, r"x_marker: priority 2 entry 'DETECTED' is a word, and this biomarker's results are numbers"),
        (None, "NEGATIVE", {"critical": CriticalTiers(on("[400,]"))}, r"x_marker: priority 1 entry '\[400,\]' is an interval, and this biomarker's results are words"),
        ("mg/dL", "< 100", {"critical": CriticalTiers(on("[400"))}, r"x_marker: priority 1 entry '\[400' is not an interval"),
        ("mg/dL", "< 100", {"critical": CriticalTiers(on("[,]"))}, r"x_marker: priority 1 entry '\[,\]' is not an interval"),
        ("mg/dL", "< 100", {"critical": CriticalTiers(on("[500,400]"))}, r"x_marker: priority 1 entry '\[500,400\]' is not an interval"),
        ("mg/dL", "< 100", {"critical": CriticalTiers(priority2=off_beside("9 or more"))}, r"x_marker: priority 2 entry '9 or more' is a word"),
        ("mg/dL", "< 100", {"critical": CriticalTiers(Tier(True, ()))}, "x_marker: priority 1 is on with no entries"),
        ("mg/dL", "< 100", {"critical": CriticalTiers(OFF, Tier(True, None))}, "x_marker: priority 2 is on with no entries"),
        ("mg/dL", "< 100", {"sex_critical": {Sex.MALE: CriticalTiers(on("[400,]"))}}, "x_marker: a critical object for one sex needs sex-specific details rows"),
        ("mg/dL", "< 100", {"critical_bound_texts": ("400",)}, "x_marker: critical bound texts need a critical object"),
        ("mg/dL", "< 100", {"critical": CriticalTiers(on("[400,]")), "critical_bound_texts": ("400", "400")}, "x_marker: a critical bound text is listed twice"),
        ("mg/dL", "< 100", {"accepted_answers": ("NEGATIVE",)}, "x_marker: accepted answers are spellings of an answer in words, and this biomarker's results are numbers"),
    ],
)
def test_a_catalog_entry_the_payload_could_not_state_fails_when_it_is_built(unit: Optional[str], range_text: str, critical: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _biomarker(unit, range_text, **critical)


def test_a_catalog_entry_states_every_observed_shape() -> None:
    both_sides = CriticalTiers(on("[,40)", "(400,]"), on("[40,60]", "[0,1)"))
    assert _biomarker("mg/dL", "65 - 99", critical=both_sides).critical == both_sides
    words = CriticalTiers(priority2=on("POSITIVE", "DETECTED", "Signal Detected"))
    assert _biomarker(None, "NEGATIVE", critical=words).critical == words
    stale = CriticalTiers(priority2=off_beside("[9,]"))
    assert _biomarker("%", "< 5.7", critical=stale).critical_for(Sex.FEMALE) == stale
    by_sex = Biomarker("x_marker", "X", "1-1", "ng/mL", "38 - 380", sex_ranges={Sex.FEMALE: "16 - 232"}, sex_critical={Sex.MALE: both_sides})
    assert (by_sex.critical_for(Sex.MALE), by_sex.critical_for(Sex.FEMALE)) == (both_sides, None)


def test_the_high_cutoff_is_the_closed_start_of_the_priority_1_entry_with_no_upper_end() -> None:
    assert {key: b.critical_high_for(Sex.MALE) for key, b in CATALOG.items() if b.critical_high_for(Sex.MALE) is not None} == {
        "glucose": 400, "ldl_c": 190, "triglycerides": 500, "potassium": 6.5,
    }


def test_each_biomarker_whose_tiers_are_words_has_one_reference_range_for_both_sexes() -> None:
    # tests/api/critical_checks.Kind.rule gives the oracle the catalog range for every sex. A range by sex on one of these
    # would make the oracle's expected answer wrong for one sex, so it fails here first.
    assert {key: CATALOG[key].sex_ranges for key in ("hcv_rna", "hiv_screen")} == {"hcv_rna": {}, "hiv_screen": {}}
    assert {key: CATALOG[key].range_text for key in ("hcv_rna", "hiv_screen")} == {"hcv_rna": "NOT DETECTED", "hiv_screen": "NON-REACTIVE"}
