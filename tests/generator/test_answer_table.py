"""generator/answer_table.json is the oracles' own calls, written down, and the seeding reads them from there.

The app seeds its members when app.main is imported, so the generator reads the answer key's calls
(what each seeded text is expected to be, how a critical_bound text reads and which results are held)
from a committed table instead of loading the oracles (ADR 0003). The table is only as good as its
freshness: the first test rebuilds it from the oracles and compares.

A scenario also states the class it is built to reach, from arithmetic on bounds the generator's own
reader gave it. That statement judges no seeded result; one test here holds it to the oracles' call
on every case, so the two paths to a classification are still compared.
"""

from __future__ import annotations

import pytest

from contracts.classification import Classification
from generator import answer_table, oracle_calls
from generator.answer_table import TABLE_PATH, BoundReading, NotInTable, bound_reading, held
from generator.catalog import CATALOG, Sex, get
from generator.member_app import judged, member
from generator.member_app import test_result_text as lab_text  # under its own name pytest would collect it
from generator.scenarios import Case, Scenario, cases


def test_the_committed_table_is_what_the_oracles_say_today() -> None:
    assert TABLE_PATH.read_text(encoding="utf-8") == oracle_calls.written(oracle_calls.table()), (
        f"generator/answer_table.json is stale; rewrite it with {answer_table.REBUILD}")


@pytest.mark.parametrize(("biomarker", "sex", "text", "call"), [
    ("ldl_c", "male", "100", "above"),  # "< 100" is open at 100
    ("ldl_c", "male", "<100", "in_range"),
    ("ldl_c", "female", ">98", "indeterminate"),
    ("urine_wbc", "male", "5", "in_range"),  # "<= 5" is closed at 5
    ("urine_wbc", "male", "<=5", "in_range"),
    ("hdl_c", "male", "40", "in_range"),  # "> OR = 40 mg/dL" for a male member, "> OR = 50 mg/dL" for a female one
    ("hdl_c", "female", "49", "below"),
    ("glucose", "female", "<66.3", "indeterminate"),
    ("eosinophils_pct", "male", "12.5", "no_range"),
    ("urine_bacteria", "female", "NONE SEEN", "qualitative_match"),
    ("ana_screen", "male", "POSITIVE", "qualitative_mismatch"),
])
def test_an_expected_call_in_the_table(biomarker: str, sex: str, text: str, call: str) -> None:
    assert answer_table.expected(biomarker, sex, text).value == call


def test_every_scenario_builds_the_class_the_oracles_call_its_text() -> None:
    built = [(case, sex) for b in CATALOG.values() for sex in Sex for scenario in Scenario for case in cases(b, scenario, sex) if not case.pending]
    apart = [(case.biomarker, case.scenario.value, sex.value, text, case.expected, call) for case, sex in built
             if (call := answer_table.expected(case.biomarker, sex.value, text := str(lab_text(case)))) is not case.expected]
    assert apart == []
    assert len(built) == 398  # 64 critical_bound texts (32 for each sex) and 334 results of the other scenarios


def test_a_seeded_result_is_expected_to_be_what_the_table_says_whatever_its_scenario_states() -> None:
    stated_in_range = Case(Scenario.AT_HIGH_EDGE, "ldl_c", "100", 100.0, None, "mg/dL", Classification.IN_RANGE)
    assert judged(stated_in_range, Sex.MALE).expected is Classification.ABOVE
    pending = Case(Scenario.PENDING, "ldl_c", None, None, None, "mg/dL", None, pending=True)
    assert judged(pending, Sex.MALE) is pending
    (at_high_edge,) = [e for e in member(seed=21, sex=Sex.MALE, scenarios=[Scenario.AT_HIGH_EDGE], biomarkers=["ldl_c"]).expectations]
    assert (at_high_edge.display, at_high_edge.expected) == ("100", "above")


def test_a_text_the_oracles_did_not_classify_is_refused_at_seeding() -> None:
    never_seeded = Case(Scenario.NORMAL, "ldl_c", "81", 81.0, None, "mg/dL", Classification.IN_RANGE)
    with pytest.raises(NotInTable, match=r"expected has no entry 'ldl_c\|female\|81'; rewrite answer_table.json with python -m generator.oracle_calls"):
        judged(never_seeded, Sex.FEMALE)


@pytest.mark.parametrize(("biomarker", "sex", "text", "unit", "expected"), [
    # Glucose: priority 1 is "[,40]" and "[400,]", priority 2 "[250,400)".
    ("glucose", "male", "40", "mg/dL", True),
    ("glucose", "male", "40.01", "mg/dL", False),
    ("glucose", "male", "<40", "mg/dL", True),
    ("glucose", "male", "249.99", "mg/dL", False),
    ("glucose", "male", "250", "mg/dL", True),
    # Ferritin's tier "(1000,]" is on the Male row only.
    ("ferritin", "male", ">1000", "ng/mL", True),
    ("ferritin", "male", "1000", "ng/mL", False),
    # Hepatitis C RNA: "DETECTED" is the tier's word, and the catalog accepts "NEGATIVE" for the range's answer.
    ("hcv_rna", "female", "DETECTED", None, True),
    ("hcv_rna", "female", "NEGATIVE", None, False),
])
def test_a_held_call_in_the_table(biomarker: str, sex: str, text: str, unit: str | None, expected: bool) -> None:
    assert held(biomarker, sex, text, unit) is expected


@pytest.mark.parametrize(("biomarker", "sex", "text", "reading"), [
    ("glucose", "male", "<40", BoundReading(40.0, "<", Classification.BELOW)),
    ("glucose", "female", "40.01", BoundReading(40.01, None, Classification.BELOW)),
    ("platelets", "male", "<=20", BoundReading(20.0, "<=", Classification.BELOW)),
    ("ferritin", "female", ">1000", BoundReading(1000.0, ">", Classification.ABOVE)),
    ("hba1c", "male", "9", BoundReading(9.0, None, Classification.ABOVE)),
    ("hcv_rna", "male", "NOT  DETECTED", BoundReading(None, None, Classification.QUALITATIVE_MATCH)),
    ("hiv_screen", "male", "EQUIVOCAL", BoundReading(None, None, Classification.QUALITATIVE_MISMATCH)),
])
def test_a_critical_bound_reading_in_the_table(biomarker: str, sex: str, text: str, reading: BoundReading) -> None:
    assert bound_reading(biomarker, sex, text) == reading


def test_a_call_the_table_lacks_names_the_command_that_rewrites_it() -> None:
    with pytest.raises(NotInTable, match=r"held has no entry 'glucose\|male\|41\|mg/dL'; rewrite answer_table.json with python -m generator.oracle_calls"):
        held("glucose", "male", "41", "mg/dL")


def test_a_seeded_member_holds_exactly_the_results_the_oracles_hold() -> None:
    seeded = member(seed=21, sex=Sex.FEMALE, scenarios=list(Scenario))
    by_id = {r["id"]: r for r in seeded.results}
    for e in seeded.expectations:
        result = by_id[e.result_id]
        if result["testResult"] is not None:
            assert e.held is oracle_calls.held(get(e.biomarker), Sex.FEMALE, result["testResult"], result["measurementUnits"]), e
    assert {e.held for e in seeded.expectations} == {True, False}
