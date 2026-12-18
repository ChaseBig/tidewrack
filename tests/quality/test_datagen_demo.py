"""scripts/datagen_demo.py: datagen run end to end on the seeded members, with controls that must be caught."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.member_view import MemberGate
from app.store import seeded_store
from datagen.check import Leak, Protection
from datagen.generate import SchemaError
from datagen.shapes import shape_of
from generator.catalog import Sex
from generator.member_app import member
from generator.scenarios import Scenario
from tests.datagen.support import load_demo, load_script

demo = load_demo()
results = load_script("datagen_results")

# Each control's name and where the checks reported it, in the order the demo runs them.
CONTROLS = [
    ("email upper-cased in a note", "leak check at $[0].physicianNotes, sample field email"),
    ("a result id as the requisition id", "leak check at $[0].id, sample field id"),
    ("reviewed as the string 'yes'", "schema check at $[].reviewed; API contract at reviewed"),
    ("status removed", "schema check at $[].status; API contract at status"),
    ("phone as +1 and its digits", "leak check at $[0].patient.patientContactInfo.phoneNumber, sample field phoneNumber"),
    ("created day spelled out", "leak check at $[0].createdAt, sample field createdAt"),
    ("a result row, new id, time at +02:00, as JSON", "leak check at $[0].physicianNotes, sample field dateOfService"),
    ("the street address all samples share", "leak check at $[0].visits[0].streetAddress, sample field streetAddress"),
    ("an extra field on a result", "schema check at $[].visits[].biomarkerResults[].comment"),
    ("status CANCELLED, outside the enum", "schema check at $[].status; API contract at status"),
    ("testResult null with its flag set", "schema check at $[].visits[].biomarkerResults[]; API contract at testResult"),
    ("patient id digits as a JSON number", "leak check at $[0].patient.patientIdentifier, sample field patientIdentifier"),
    ("a flag against its value and range", "schema check at $[].visits[].biomarkerResults[] saying 'testResultOutOfRange is'"),
    ("testResult a word no sample shows", "schema check at $[].visits[].biomarkerResults[].testResult"),
    ("another biomarker's name on a result", "schema check at $[].visits[].biomarkerResults[] saying 'not a combination the samples show'"),
    ("names and id as JSON in patientNotes", "leak check at $[0].patientNotes(json).member, sample field patientIdentifier"),
    ("visit time as Unix seconds", "leak check at $[0].patientNotes, sample field visitDate"),
    ("row rule, fixture with a one-member result", "leak check at $[0].visits[0].biomarkerResults[0], sample field testResult"),
    ("a result text no sample shows", "result check 'result shapes' off"),
    ("one flag against its range", "result check 'flags against their range' off"),
    ("every plain number moved above its range", "result check 'out-of-range share' off"),
    ("a unit no sample shows with its biomarker", "result check 'combinations the samples do not show' off"),
    ("a unit against its range's unit", "result check 'units against their range' off"),
    ("a word beside a numeric range", "result check 'words beside a numeric range' off"),
    ("every censored value straddling its bound", "result check 'censored values straddling a bound' off"),
    ("ALT ranges of the other sex", "result check 'ranges of the other sex' off"),
    ("an HbA1c of 19.90", "result check 'numbers outside their biomarker's spread' off"),
    ("an HbA1c of 1.00", "result check 'numbers under a quarter of a one-sided bound' off"),
]
CONTROL_LINES = [f"control {n}, {name}: caught ({where})" for n, (name, where) in enumerate(CONTROLS, 1)]
PASS_LINE = "PASS: 20 documents: 0 schema problems, 0 contract failures, 0 results off, 0 copies; 28/28 controls; 0 scenarios missing; 0 held results served, 0 left out"
SCENARIOS_LINE = "  coverage: 19 of 20 generator scenarios are in all 5 samples; checked because a case the samples lack is one datagen cannot learn"
HELD_LINE = (
    "  held from the member view until a clinician releases them: 107 results, so no sample has critical_high; datagen learns none (docs/critical-values.md)"
)
# Every seeded member is built with every scenario (app/store.py): 221 results each, three male members and two
# female. One finished result of the "reviewed" member is hidden from the requisitions answer. The answer key holds
# 37 results of a male member and 33 of a female one for a clinician (docs/critical-values.md). The members labelled
# "reviewed" (male) and "blocked" (female) are seeded without those, so held results come from two male members and one
# female, counted here by scenario:
# - above_reportable: glucose >297, LDL >300, triglycerides >450 and potassium >15.9 for each of the three, and ferritin
#   >1140 for the two male ones, whose row alone has a critical object: 14.
# - critical_high: glucose 400, LDL 190, triglycerides 500 and potassium 6.5 for each of the three: 12, and none is served.
# - qualitative_positive: the HIV screen's POSITIVE, one of its tier's three words, and hepatitis C RNA's POSITIVE, which
#   neither its tier nor its range names and the catalog does not accept, for each of the three: 6.
# - missing_unit: glucose, LDL, triglycerides, potassium and platelets with no unit for each of the three, and ferritin
#   for the two male ones: 17.
# - critical_bound: of the 32 texts around the bounds, 20 for a male member and 18 for a female one (ferritin 1000.01 and
#   >1000 are held on the Male row only; the HIV screen's EQUIVOCAL is an answer nobody can place, and REPEATEDLY  REACTIVE
#   is the tier's word with two spaces): 58. Hepatitis C RNA's NOT  DETECTED, and its NEGATIVE, which the catalog accepts
#   for the range's answer, are served: 12 for a male member and 14 for a female one, 3 x 12 + 2 x 14 = 64.
# A result left out of the two members seeded with nothing withheld is one the other three hold. So the served column
# is the one every member seeded whole would give, less hepatitis C RNA's POSITIVE and the HIV screen's EQUIVOCAL for
# each of the five members.
# (members, served results, held results) per scenario.
SCENARIO_RESULTS = {
    "normal": (5, 85, 0),
    "at_low_edge": (5, 50, 0),
    "at_high_edge": (5, 80, 0),
    "just_above": (5, 80, 0),
    "just_below": (5, 50, 0),
    "censored_at_cutoff": (5, 30, 0),
    "below_detection": (5, 10, 0),
    "above_reportable": (5, 57, 14),
    "critical_high": (0, 0, 12),
    "no_range": (5, 5, 0),
    "qualitative_negative": (5, 20, 0),
    "qualitative_positive": (5, 10, 6),
    "missing_unit": (5, 57, 17),
    "pending": (5, 110, 0),
    "censored_le_at_cutoff": (5, 5, 0),
    "censored_ge_at_low_edge": (5, 5, 0),
    "above_near_upper": (5, 80, 0),
    "below_on_two_sided": (5, 45, 0),
    "reported_precision": (5, 84, 0),
    "critical_bound": (5, 64, 58),
}
SEEDED_BIOMARKERS = {
    "ALT", "ANA Screen", "Apolipoprotein B", "Bacteria, Urine", "Creatinine", "Cyclic Citrullinated Peptide Ab", "Eosinophils %", "Ferritin", "Glucose",
    "HDL Cholesterol", "HIV Ag/Ab Screen", "Hemoglobin A1c", "Hepatitis C RNA", "LDL Cholesterol", "Platelet Count",
    "Potassium", "TSH", "Testosterone, Total", "Triglycerides", "Vitamin D, 25-OH", "WBC, Urine", "hs-CRP",
}  # fmt: skip
# Fields a health company calls patient data. None may appear among the values the leak
# check leaves unprotected alone.
PATIENT_DATA_FIELDS = ("fname", "lname", "email", "phoneNumber", "patientIdentifier", "streetAddress", "city", "zip", "confirmationCode", "phlebotomyProvider", "visitDate", "dateOfService", "dateTimeReviewed", "createdAt")


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, list[str]]:
    code = demo.main(list(argv))
    return code, capsys.readouterr().out.splitlines()


@pytest.fixture(scope="module")
def samples() -> list[Any]:
    return list(demo.seeded().samples)


def test_samples_are_one_requisition_list_per_seeded_member(samples: list[Any]) -> None:
    assert len(samples) == 5 and all(isinstance(s, list) and s for s in samples)
    assert {"id", "status", "visits"} <= set(samples[0][0])


def test_the_default_run_passes_and_lists_every_control_as_caught(capsys: pytest.CaptureFixture[str]) -> None:
    code, lines = _run(capsys)
    assert code == 0
    for expected in (
        "input, the samples: 5 documents, one per seeded member built by generator/, as the app serves them, holding 927 lab results",
        "hints (rules a person adds to what inference learns): status is one the samples show; lab code = questBiomarkerId; dateOfService = visitDate",
        # Draws of seed 7, recorded from a run; recounted apart from the demo in
        # test_the_generated_counts_the_default_run_prints_equal_a_second_count_of_the_documents_it_wrote, with the two below.
        "output: 20 generated documents (seed 7), 3713 lab results: 3274 with a value, 439 pending; four of them:",
        "not kept: each field is drawn on its own, so the email is the patient's first.last name in 1 of 20 documents (samples 5 of 5)",
        # Two samples read REVIEWED (the members seeded with nothing withheld) and three RESULTED; status and reviewed are
        # drawn apart, so they agree only by chance.
        "  and status is REVIEWED exactly when reviewed is true in 5 of 20 (samples 5 of 5); every visit falls on one day, as in the samples",
        "schema check: 0 problems",
        f"API contract (member_app.Requisition): 0 of 20 documents fail; {demo.CONTRACT_LIMITS}",
        "biomarkers: of 3713 results, 0 name a biomarker, code, unit and range together that no sample shows",
        "biomarkers: 0 units differ from the unit their range names (samples 0); 0 words stand beside a numeric range (samples 0)",
        "biomarkers: 0 results carry a range only the other sex's samples show (samples 0); 0 of 20 visits mix both sexes' ranges (samples 0 of 5)",
        "biomarkers: 0 numbers over a tenth past their biomarker's sample low or high; 0 under a quarter of an upper-only range's bound, as 1.2 for < 5.7 (samples 0)",
        # One review time and the reviewing physician's two name parts more than when no sample read reviewed (978 in 1004),
        # less the ids of the ten results no sample serves now (hepatitis C RNA POSITIVE, HIV EQUIVOCAL), and plus the ids of
        # the five NOT  DETECTED answers: 976 in 1006. Less the year and day of the year of the five days the samples' dates
        # fall on, searched as whole numbers only beside the serial day (datagen.check.whole_number_forms): 976 in 1001. Plus
        # the ids of the five hepatitis C RNA NEGATIVE answers, served now that the catalog accepts them: 981 in 1006.
        "leak check, value rule: 981 sample values, in 1006 forms (a date's other forms, an id's digits), each searched for alone in every generated string or number",
        "  and 12 personal values of 7+ characters with a digit (ids, phone, address) also with one character changed, added or dropped",
        # 380 is datagen's own count of the sample objects with a member-specific value (datagen.check.member_specific).
        # No second count exists: one would have to restate that rule, and a restated rule shares its reading. It was 380 before
        # hepatitis C RNA NEGATIVE was served; the two served on visit dates no other sample shares (the members drawn before
        # and after midnight) hold three member-specific values each, id, createdAt and dateOfService, and the other three
        # only their id.
        "leak check, row rule: an object holding 3+ member-specific values of one of 382 sample objects, under any keys or in JSON, is a copied row",
        # 183 distinct texts: counted again from the member routes in test_the_distinct_result_texts_the_leak_line_counts_equal_a_count_from_the_member_routes.
        "leak check: on these samples the row rule adds nothing beyond the value rule (0 of 183 testResult values are member-specific); control 18 tests it on a fixture",
        *demo.LEAK_MISSES,
        "leak check: 0 copies in 20 documents",
        "controls: 28 faults, each planted alone in a copy of a generated document; 28 of 28 caught (--verbose: where each was reported)",
        "  control 3 (planted: reviewed as the string 'yes') caught: schema: $[].reviewed: string where schema says boolean; contract: document 0: reviewed: bool_type",
        demo.EXIT_RULE,
        demo.DOC_SECTION,
        SCENARIOS_LINE,
        HELD_LINE,
    ):
        assert expected in lines
    # 281 of the samples' 817 flagged results are out of range: 34.4%. Before the word rule it was 291 of 817; the ten results
    # no sample serves now (hepatitis C RNA POSITIVE and HIV EQUIVOCAL, five each) are all flagged, and the five NOT  DETECTED
    # answers and the five hepatitis C RNA NEGATIVE answers served now are not.
    flags = r"results: 0 flags disagree with the answer key's reading of value and range; \d+\.\d% of \d+ flagged out of range \(samples 34\.4%\), allowed \d+\.\d% \(4 SE\) either way"
    assert any(re.fullmatch(flags, line) for line in lines)
    # The samples are defined in the first three lines, before any count of generated output.
    assert lines[0].startswith("input, the samples: ") and lines[1:3] == [SCENARIOS_LINE, HELD_LINE]
    listed = " ".join(line for line in lines if re.match(r"  \d+ ", line))
    assert re.findall(r"(\d+) ([^;]+);", listed) == [(str(n), name) for n, (name, _) in enumerate(CONTROLS, 1)]
    assert not any("NOT CAUGHT" in line for line in lines)
    assert lines[-1] == PASS_LINE


def test_verbose_prints_where_each_control_was_reported(capsys: pytest.CaptureFixture[str]) -> None:
    _, lines = _run(capsys, "--verbose")
    assert "controls: 28 faults, each planted alone in a copy of a generated document; 28 of 28 caught" in lines
    assert [line for line in lines if line.startswith("control ")] == CONTROL_LINES


def test_the_default_output_is_short_and_shows_example_rows_right_after_the_generated_count(capsys: pytest.CaptureFixture[str]) -> None:
    _, lines = _run(capsys)
    # make prints its command line first: 45 lines here are 46 through make datagen-demo.
    assert len(lines) == 45
    assert max(map(len, lines)) < 160
    assert lines[4].startswith("output: 20 generated documents") and all(line.startswith("  example: ") for line in lines[5:9])
    # The Hepatitis C RNA example has no unit; the line says how many sample results for it have none too: the three answers
    # each member is shown (NOT DETECTED, NOT  DETECTED with two spaces, and NEGATIVE) and the pending one, for five members.
    assert lines[8].endswith("; the samples give no unit in 20 of 20 Hepatitis C RNA results")


def test_the_examples_are_lab_results_one_of_each_kind() -> None:
    documents = demo.generate_documents(demo.infer_schema(demo.seeded().samples), 2, 7, {})
    examples = demo.example_rows(documents, {"NEGATIVE", "POSITIVE", "NONE SEEN"})
    kinds = [(shape_of(e["testResult"], {"NEGATIVE", "POSITIVE", "NONE SEEN"}), e["testResultOutOfRange"]) for e in examples]
    assert [shape for shape, _ in kinds] == ["number", "number", "censored", "word"]
    assert [flag for _, flag in kinds[:2]] == [False, True]
    assert {e["biomarkerName"] for e in examples} <= SEEDED_BIOMARKERS


@pytest.mark.parametrize(
    ("row", "printed"),
    [
        ({"biomarkerName": "ALT", "testResult": "27.5", "measurementUnits": "U/L", "questReferenceRange": "9 - 46", "testResultOutOfRange": False}, "ALT = 27.5 U/L; range 9 - 46; in range"),
        ({"biomarkerName": "Ferritin", "testResult": ">1140", "measurementUnits": None, "questReferenceRange": "38 - 380", "testResultOutOfRange": True}, "Ferritin = >1140 (no unit); range 38 - 380; flagged out of range"),
        ({"biomarkerName": "Eosinophils %", "testResult": "12.5", "measurementUnits": "%", "questReferenceRange": None, "testResultOutOfRange": None}, "Eosinophils % = 12.5 %; range (none); no flag"),
    ],
)
def test_an_example_is_printed_as_a_lab_report_line(row: dict[str, Any], printed: str) -> None:
    assert demo.describe_result(row) == printed


@pytest.mark.parametrize(
    ("row", "words"),
    [
        # The lab sends false on a censored value that straddles its range: "<70.8" may be 68 or 40, so no call was made.
        ({"testResult": "<70.8", "questReferenceRange": "65 - 99", "testResultOutOfRange": False}, "lab made no call"),
        ({"testResult": ">97.02", "questReferenceRange": "65 - 99", "testResultOutOfRange": False}, "lab made no call"),
        ({"testResult": "12.5", "questReferenceRange": None, "testResultOutOfRange": False}, "lab made no call"),
        ({"testResult": "See Note", "questReferenceRange": "65 - 99", "testResultOutOfRange": False}, "lab made no call"),
        ({"testResult": "<60", "questReferenceRange": "65 - 99", "testResultOutOfRange": False}, "not flagged, though its range puts it out of range"),
        ({"testResult": "POSITIVE", "questReferenceRange": "NEGATIVE", "testResultOutOfRange": False}, "not flagged, though its range puts it out of range"),
        ({"testResult": "<20", "questReferenceRange": "<20", "testResultOutOfRange": False}, "in range"),
        ({"testResult": "NONE SEEN", "questReferenceRange": "< OR = 5 /HPF", "testResultOutOfRange": False}, "in range"),
        ({"testResult": "<70.8", "questReferenceRange": "65 - 99", "testResultOutOfRange": True}, "flagged out of range"),
        ({"testResult": None, "questReferenceRange": "65 - 99", "testResultOutOfRange": None}, "no flag"),
    ],
)
def test_the_lab_flag_reads_in_range_only_where_the_answer_key_can_call_the_result(row: dict[str, Any], words: str) -> None:
    assert demo.lab_flag_words(row) == words


def test_the_censored_example_the_audit_found_says_the_lab_made_no_call() -> None:
    row = {"biomarkerName": "Glucose", "testResult": "<70.8", "measurementUnits": "mg/dL", "questReferenceRange": "65 - 99", "testResultOutOfRange": False}
    assert demo.describe_result(row) == "Glucose = <70.8 mg/dL; range 65 - 99; lab made no call"


# What the lab's flag says on each scenario's results, for both sexes and every biomarker the scenario applies to. The
# expected class each scenario states (generator/scenarios.py) decides it: a result the class leaves uncalled reads
# "lab made no call", never "in range".
FLAG_WORDS_BY_SCENARIO = {
    Scenario.NORMAL: {"in range"},
    Scenario.AT_LOW_EDGE: {"in range"},
    Scenario.AT_HIGH_EDGE: {"in range", "flagged out of range"},  # "< 100" leaves 100 out; "65 - 99" keeps 99
    Scenario.JUST_ABOVE: {"flagged out of range"},
    Scenario.JUST_BELOW: {"flagged out of range"},
    Scenario.CENSORED_AT_CUTOFF: {"in range"},
    Scenario.BELOW_DETECTION: {"in range"},
    Scenario.ABOVE_REPORTABLE: {"flagged out of range"},
    Scenario.CRITICAL_HIGH: {"flagged out of range"},
    Scenario.NO_RANGE: {"lab made no call"},
    Scenario.QUALITATIVE_NEGATIVE: {"in range"},
    Scenario.QUALITATIVE_POSITIVE: {"flagged out of range"},
    Scenario.MISSING_UNIT: {"in range"},
    Scenario.PENDING: {"no flag"},
    Scenario.CENSORED_LE_AT_CUTOFF: {"in range"},
    Scenario.CENSORED_GE_AT_LOW_EDGE: {"in range"},
    Scenario.ABOVE_NEAR_UPPER: {"lab made no call"},
    Scenario.BELOW_ON_TWO_SIDED: {"lab made no call"},
    Scenario.REPORTED_PRECISION: {"in range"},
    Scenario.CRITICAL_BOUND: {"flagged out of range", "in range"},  # "NOT  DETECTED" and "NEGATIVE" against "NOT DETECTED"
}


@pytest.mark.parametrize("scenario", list(Scenario), ids=[s.value for s in Scenario])
def test_the_lab_flag_words_on_every_scenario(scenario: Scenario) -> None:
    rows = [r for sex in Sex for r in member(seed=3, sex=sex, scenarios=[scenario]).results]
    assert rows
    assert {demo.lab_flag_words(r) for r in rows} == FLAG_WORDS_BY_SCENARIO[scenario]


def test_every_scenario_has_its_flag_words_written_down() -> None:
    assert set(FLAG_WORDS_BY_SCENARIO) == set(Scenario)


def test_verbose_prints_what_is_not_protected_alone_by_field_and_no_field_is_patient_data(capsys: pytest.CaptureFixture[str]) -> None:
    _, lines = _run(capsys, "-n", "2", "--verbose")
    start = next(n for n, line in enumerate(lines) if line.startswith("leak check, not searched alone: "))
    block = lines[start + 1 : start + 5]
    assert block[0] == "  under 4 characters: biomarkerName 2, measurementUnits 5, questReferenceRange 10, state 1, testResult 106"
    # One code for each of the catalog's 22 biomarkers. The served results gained six plain numbers of four or more digits:
    # 40.01, 249.99, 137.2, 270.00, 1000 and 1000.01.
    assert block[2] == "  numbers (only with their row): externalCode 22, questBiomarkerId 22, questReferenceRange 2, testResult 24"
    named = {item.rsplit(" ", 1)[0] for line in block for item in line.split(": ", 1)[1].split(", ")}
    assert named & set(PATIENT_DATA_FIELDS) == set()


def test_verbose_prints_one_line_per_scenario_under_the_seeded_members_line(capsys: pytest.CaptureFixture[str]) -> None:
    _, lines = _run(capsys, "-n", "2", "--verbose")
    start = lines.index(SCENARIOS_LINE)
    assert lines[start + 1] == HELD_LINE
    assert lines[start + 2 : start + 2 + len(SCENARIO_RESULTS)] == [
        f"  scenario {name}: {members} of 5 members, {served} served results" + (f", {held} held" if held else "")
        for name, (members, served, held) in SCENARIO_RESULTS.items()
    ]


def test_the_scenario_table_names_every_scenario_in_the_generator() -> None:
    from generator.scenarios import Scenario

    assert [s.value for s in Scenario] == list(SCENARIO_RESULTS)
    # 221 results for each of three members, 184 and 188 for the two seeded with nothing withheld: 1035 built, one of them
    # hidden, 107 held (2 x 37 + 33), 927 served.
    assert sum(served for _, served, _ in SCENARIO_RESULTS.values()) == 927
    assert sum(held for _, _, held in SCENARIO_RESULTS.values()) == 107


def test_a_scenario_no_member_exercises_fails_the_run(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    real = demo.seeded()
    relabeled = [{rid: ("normal" if sc == "no_range" else sc) for rid, sc in answer.items()} for answer in real.scenarios]
    monkeypatch.setattr(demo, "seeded", lambda: replace(real, scenarios=relabeled))
    code, lines = _run(capsys, "-n", "2", "--verbose")
    assert code == 1
    assert "  coverage: 18 of 20 generator scenarios are in all 5 samples; IN NO SAMPLE: no_range; checked because a case the samples lack is one datagen cannot learn" in lines
    assert "  scenario normal: 5 of 5 members, 90 served results" in lines
    assert lines[-1] == "FAIL: 2 documents: 0 schema problems, 0 contract failures, 0 results off, 0 copies; 28/28 controls; 1 scenarios missing; 0 held results served, 0 left out"


def _without_scenario(real: Any, scenario: str, held: bool) -> Any:
    """The seeded members with every result built for the scenario left out of the samples, and, when held, marked held by the answer key."""
    ids = [{rid for rid, name in answer.items() if name == scenario} for answer in real.scenarios]
    samples = [
        [{**req, "visits": [{**v, "biomarkerResults": [r for r in v["biomarkerResults"] if r["id"] not in gone]} for v in req["visits"]]} for req in sample]
        for sample, gone in zip(real.samples, ids, strict=True)
    ]
    marked = [withheld | gone for withheld, gone in zip(real.held, ids, strict=True)] if held else real.held
    return replace(real, samples=samples, held=marked)


def test_a_scenario_held_from_the_member_view_is_reported_as_held_not_missing(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    real = demo.seeded()
    monkeypatch.setattr(demo, "seeded", lambda: _without_scenario(real, "no_range", held=True))
    code, lines = _run(capsys, "-n", "2")
    assert code == 0
    assert lines[1:3] == [
        "  coverage: 18 of 20 generator scenarios are in all 5 samples; checked because a case the samples lack is one datagen cannot learn",
        # 107 held as seeded and the 5 no_range results.
        "  held from the member view until a clinician releases them: 112 results, so no sample has critical_high, no_range; datagen learns none (docs/critical-values.md)",
    ]
    assert lines[-1] == "PASS: 2 documents: 0 schema problems, 0 contract failures, 0 results off, 0 copies; 28/28 controls; 0 scenarios missing; 0 held results served, 0 left out"


def test_a_scenario_left_out_of_the_samples_and_not_held_fails_the_run(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    real = demo.seeded()
    monkeypatch.setattr(demo, "seeded", lambda: _without_scenario(real, "no_range", held=False))
    code, lines = _run(capsys, "-n", "2")
    assert code == 1
    assert lines[1:4] == [
        "  coverage: 18 of 20 generator scenarios are in all 5 samples; IN NO SAMPLE: no_range; checked because a case the samples lack is one datagen cannot learn",
        # One no_range result per member, five members.
        "  LEFT OUT THOUGH NOT HELD: the member view left out 5 results the answer key does not hold and the results record does not hide",
        HELD_LINE,
    ]
    assert lines[-1] == "FAIL: 2 documents: 0 schema problems, 0 contract failures, 0 results off, 0 copies; 28/28 controls; 1 scenarios missing; 0 held results served, 5 left out"
    assert max(map(len, lines)) < demo.LINE_LIMIT


def test_a_member_view_that_serves_held_results_fails_the_run_and_says_how_many(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(MemberGate, "_held", lambda self, record, result_id, version: False)
    code, lines = _run(capsys, "-n", "2")
    assert code == 1
    # The gate holds nothing, so the 107 results the answer key holds are served: 927 + 107 = 1034. critical_high is then in
    # three samples, not all five, since the two members seeded with nothing withheld have none, and no result is held.
    assert lines[:3] == [
        "input, the samples: 5 documents, one per seeded member built by generator/, as the app serves them, holding 1034 lab results",
        SCENARIOS_LINE,
        "  SERVED THOUGH HELD: the member view served 107 results the answer key holds for a clinician (docs/critical-values.md)",
    ]
    assert not any(line.startswith("  held from the member view") or line.startswith("PASS") for line in lines)
    assert lines[-1] == "FAIL: 2 documents: 0 schema problems, 0 contract failures, 0 results off, 0 copies; 28/28 controls; 0 scenarios missing; 107 held results served, 0 left out"
    # The served line takes the place of the held line: 45 lines, as in a passing run.
    assert len(lines) == 45 and max(map(len, lines)) < demo.LINE_LIMIT


def _first_result_built_for(scenario: str) -> str:
    """The id of the first result the answer key lists for the scenario, in the first seeded member."""
    return next(rid for rid, name in demo.seeded().scenarios[0].items() if name == scenario)


def _gate_deciding(monkeypatch: pytest.MonkeyPatch, result_id: str, held: bool) -> None:
    """The member gate as built, except for this one result, which it holds or serves as told."""
    as_built = MemberGate._held
    monkeypatch.setattr(MemberGate, "_held", lambda self, record, rid, version: held if rid == result_id else as_built(self, record, rid, version))


def test_a_member_view_that_serves_exactly_one_held_result_fails_the_run_and_says_one(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _gate_deciding(monkeypatch, _first_result_built_for("critical_high"), held=False)
    code, lines = _run(capsys, "-n", "2")
    assert code == 1
    # The answer key holds 107 results, and the gate serves one of them, a critical value
    # of the first member: 927 + 1 = 928 are served and 107 - 1 = 106 stay held. critical_high is then in
    # 1 of 5 samples: not in all 5 (still 19 of 20), not missing, and no longer held as a whole, so
    # the held line names no scenario.
    assert lines[:4] == [
        "input, the samples: 5 documents, one per seeded member built by generator/, as the app serves them, holding 928 lab results",
        SCENARIOS_LINE,
        "  SERVED THOUGH HELD: the member view served 1 result the answer key holds for a clinician (docs/critical-values.md)",
        "  held from the member view until a clinician releases them: 106 results; datagen learns none (docs/critical-values.md)",
    ]
    assert not any("LEFT OUT THOUGH NOT HELD" in line or line.startswith("PASS") for line in lines)
    assert lines[-1] == "FAIL: 2 documents: 0 schema problems, 0 contract failures, 0 results off, 0 copies; 28/28 controls; 0 scenarios missing; 1 held results served, 0 left out"
    # One line more than a passing run's 45: the served line.
    assert len(lines) == 46 and max(map(len, lines)) < demo.LINE_LIMIT


def test_one_result_is_written_in_the_singular_on_each_line_about_the_hold() -> None:
    counts = {
        "normal": demo.ScenarioCount(members=5, served=74, held=0, built=75, served_though_held=0, left_out_though_not_held=1),
        "critical_high": demo.ScenarioCount(members=1, served=1, held=1, built=2, served_though_held=1, left_out_though_not_held=0),
    }
    lines: list[str] = []
    demo.say_scenarios(counts, 5, lines.append, verbose=False)
    assert lines == [
        "  coverage: 1 of 2 generator scenarios are in all 5 samples; checked because a case the samples lack is one datagen cannot learn",
        "  SERVED THOUGH HELD: the member view served 1 result the answer key holds for a clinician (docs/critical-values.md)",
        "  LEFT OUT THOUGH NOT HELD: the member view left out 1 result the answer key does not hold and the results record does not hide",
        "  held from the member view until a clinician releases them: 1 result; datagen learns none (docs/critical-values.md)",
    ]


def test_a_member_view_that_holds_a_result_the_answer_key_does_not_hold_fails_the_run_and_says_how_many(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _gate_deciding(monkeypatch, _first_result_built_for("normal"), held=True)
    code, lines = _run(capsys, "-n", "2")
    assert code == 1
    # The gate holds one in-range result besides the 107 the answer key holds: 927 - 1 = 926 are served.
    # The member it was taken from keeps 16 of their 17 normal results, so normal is still in all 5
    # samples, and the held line counts only what the answer key holds, 107.
    assert lines[:4] == [
        "input, the samples: 5 documents, one per seeded member built by generator/, as the app serves them, holding 926 lab results",
        SCENARIOS_LINE,
        "  LEFT OUT THOUGH NOT HELD: the member view left out 1 result the answer key does not hold and the results record does not hide",
        HELD_LINE,
    ]
    assert not any("SERVED THOUGH HELD" in line or line.startswith("PASS") for line in lines)
    assert lines[-1] == "FAIL: 2 documents: 0 schema problems, 0 contract failures, 0 results off, 0 copies; 28/28 controls; 0 scenarios missing; 0 held results served, 1 left out"
    # One line more than a passing run's 45: the left-out line.
    assert len(lines) == 46 and max(map(len, lines)) < demo.LINE_LIMIT


def test_every_seeded_result_is_served_held_or_hidden_so_none_counts_as_left_out() -> None:
    data = demo.seeded()
    # 1035 built: 927 served, 107 held, and 1 the results record hides, for the third member (labelled "reviewed").
    assert [len(hidden) for hidden in data.hidden] == [0, 0, 1, 0, 0]
    assert demo.left_out_though_not_held(demo.scenario_counts(data)) == 0
    # Were the hidden id not known, that result, built for reported_precision, would be absent for no reason.
    unaware = demo.scenario_counts(replace(data, hidden=[frozenset()] * 5))
    assert {name: count.left_out_though_not_held for name, count in unaware.items() if count.left_out_though_not_held} == {"reported_precision": 1}


def _controls(caught: int, missed: int) -> list[Any]:
    return [results.ControlOutcome("a control", True, "")] * caught + [results.ControlOutcome("a control", False, "")] * missed


def test_the_last_line_gives_each_count_that_decides_the_verdict_in_its_own_place() -> None:
    result = demo.DemoResult(
        generated=20,
        schema_problems=["a problem"],
        contract_failures=2,
        results_off=["a check"] * 3,
        copied=[Leak(("x",), ("id",), 0, "$[0].id")] * 4,
        controls=_controls(caught=5, missed=1),
        missing_scenarios=["a scenario"] * 7,
        served_though_held=8,
        left_out_though_not_held=9,
    )
    assert demo.verdict_line(result) == (
        "FAIL: 20 documents: 1 schema problems, 2 contract failures, 3 results off, 4 copies; 5/6 controls; 7 scenarios missing; 8 held results served, 9 left out"
    )


@pytest.mark.parametrize(
    ("wrong_hold", "last_line"),
    [
        ({}, "PASS: 20 documents: 0 schema problems, 0 contract failures, 0 results off, 0 copies; 28/28 controls; 0 scenarios missing; 0 held results served, 0 left out"),
        ({"served_though_held": 1}, "FAIL: 20 documents: 0 schema problems, 0 contract failures, 0 results off, 0 copies; 28/28 controls; 0 scenarios missing; 1 held results served, 0 left out"),
        ({"left_out_though_not_held": 1}, "FAIL: 20 documents: 0 schema problems, 0 contract failures, 0 results off, 0 copies; 28/28 controls; 0 scenarios missing; 0 held results served, 1 left out"),
    ],
    ids=["no wrong hold", "one held result served", "one result left out"],
)
def test_one_result_on_the_wrong_side_of_the_hold_alone_turns_the_last_line_to_fail(wrong_hold: dict[str, int], last_line: str) -> None:
    result = demo.DemoResult(generated=20, controls=_controls(caught=28, missed=0), **wrong_hold)
    assert result.failed is bool(wrong_hold)
    assert demo.verdict_line(result) == last_line


def test_the_last_line_fits_the_line_limit_when_both_hold_counts_have_three_digits() -> None:
    result = demo.DemoResult(generated=20, controls=_controls(caught=28, missed=0), served_though_held=999, left_out_though_not_held=999)
    line = demo.verdict_line(result)
    assert line == "FAIL: 20 documents: 0 schema problems, 0 contract failures, 0 results off, 0 copies; 28/28 controls; 0 scenarios missing; 999 held results served, 999 left out"
    # One under the limit: the last line is not wrapped until a count on it outgrows what is shown here.
    assert (len(line), demo.LINE_LIMIT) == (159, 160)


@pytest.mark.parametrize(
    ("count", "held_by_design"),
    [
        (demo.ScenarioCount(members=0, served=0, held=15, built=15, served_though_held=0, left_out_though_not_held=0), True),
        # One result built for it is neither served nor held: the samples lack it for another reason.
        (demo.ScenarioCount(members=0, served=0, held=14, built=15, served_though_held=0, left_out_though_not_held=1), False),
        (demo.ScenarioCount(members=0, served=0, held=0, built=0, served_though_held=0, left_out_though_not_held=0), False),
        (demo.ScenarioCount(members=5, served=55, held=15, built=70, served_though_held=0, left_out_though_not_held=0), False),
    ],
)
def test_a_scenario_is_held_by_design_only_when_every_result_built_for_it_is_held(count: Any, held_by_design: bool) -> None:
    assert count.held_by_design is held_by_design


def test_a_leak_check_that_finds_nothing_fails_every_leak_control(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(demo, "protect", lambda samples, declared: Protection({}, [], set(), {}))
    code, lines = _run(capsys, "-n", "2")
    assert code == 1
    missed = [int(line.split(",")[0].removeprefix("control ")) for line in lines if line.startswith("control ") and "NOT CAUGHT" in line]
    assert missed == [1, 2, 5, 6, 7, 8, 12, 16, 17, 18]
    assert "control 2, a result id as the requisition id: NOT CAUGHT (wanted leak check at $[0].id, sample field id; got 0 leaks, 0 schema lines, 0 contract lines)" in lines
    assert "; 18/28 controls; " in lines[-1]


def test_a_leak_check_without_the_row_rule_misses_the_two_row_controls(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(Protection, "_row_leaks", lambda self, generated: [])
    code, lines = _run(capsys, "-n", "2")
    assert code == 1
    missed = [int(line.split(",")[0].removeprefix("control ")) for line in lines if line.startswith("control ") and "NOT CAUGHT" in line]
    # Control 16 is judged at the object inside the JSON, which only the row rule walks into.
    assert missed == [16, 18]
    assert "; 26/28 controls; " in lines[-1]


def test_a_schema_check_that_finds_nothing_fails_every_schema_control(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(demo, "conforms", lambda value, node, path="$": [])
    code, lines = _run(capsys, "-n", "2")
    assert code == 1
    missed = [int(line.split(",")[0].removeprefix("control ")) for line in lines if line.startswith("control ") and "NOT CAUGHT" in line]
    assert missed == [3, 4, 9, 10, 11, 13, 14, 15]
    assert "control 9, an extra field on a result: NOT CAUGHT (wanted schema check at $[].visits[].biomarkerResults[].comment; got 0 leaks, 0 schema lines, 0 contract lines)" in lines
    assert "; 20/28 controls; " in lines[-1]


def test_a_contract_that_finds_nothing_fails_every_contract_control(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(demo, "contract_errors", lambda document, n: [])
    code, lines = _run(capsys, "-n", "2")
    assert code == 1
    assert "control 4, status removed: NOT CAUGHT (wanted schema check at $[].status; API contract at status; got 0 leaks, 1 schema lines, 0 contract lines)" in lines
    # The control shown in full by default says so too, with only what the checks did report.
    assert "  control 3 (planted: reviewed as the string 'yes') NOT CAUGHT: schema: $[].reviewed: string where schema says boolean" in lines
    assert "; 24/28 controls; " in lines[-1]


def test_a_control_that_cannot_be_planted_counts_as_not_caught() -> None:
    controls = demo.run_controls(demo.seeded(), {"type": "array"}, [{"not": "a list"}], Protection({}, [], set(), {}), set())
    unplanted = [(False, "could not be planted: KeyError")]
    assert [(c.caught, c.detail) for c in controls] == unplanted * 12 + [(False, "could not be planted: LookupError")] + unplanted * 5


# Attribution: a report somewhere else, about another field, or from one check alone is not the control's fault.
LEAK_AT_ID = demo.Expected(leak_at=("$[0].id", "id"))
BREAK_AT_REVIEWED = demo.Expected(schema_at="$[].reviewed", contract_at="reviewed")
SCHEMA_LINE = "$[].reviewed: string where schema says boolean"
CONTRACT_ERROR = demo.ContractError(0, ("reviewed",), "bool_type")


def test_a_leak_at_the_planted_path_from_the_planted_field_is_caught() -> None:
    report = demo.Report((Leak(("x",), ("id",), 0, "$[0].id"),), (), ())
    assert demo.judge(LEAK_AT_ID, report) == (True, "leak check at $[0].id, sample field id")


def test_a_leak_at_another_path_is_not_caught() -> None:
    report = demo.Report((Leak(("x",), ("id",), 0, "$[0].visits[0].id"),), (), ())
    assert LEAK_AT_ID.seen_in(report) is False
    assert demo.judge(LEAK_AT_ID, report)[0] is False


def test_a_leak_from_another_sample_field_is_not_caught() -> None:
    report = demo.Report((Leak(("x",), ("email",), 0, "$[0].id"),), (), ())
    assert LEAK_AT_ID.seen_in(report) is False
    assert demo.judge(LEAK_AT_ID, report)[0] is False


def test_both_checks_at_the_planted_place_catch_a_break() -> None:
    report = demo.Report((), (SCHEMA_LINE,), (CONTRACT_ERROR,))
    assert demo.judge(BREAK_AT_REVIEWED, report) == (True, "schema check at $[].reviewed; API contract at reviewed")


def test_a_contract_error_for_another_field_is_not_caught() -> None:
    report = demo.Report((), (SCHEMA_LINE,), (demo.ContractError(0, ("status",), "missing"),))
    assert BREAK_AT_REVIEWED.seen_in(report) is False
    assert demo.judge(BREAK_AT_REVIEWED, report)[0] is False


def test_a_schema_line_at_another_path_is_not_caught() -> None:
    report = demo.Report((), ("$[].status: required field missing",), (CONTRACT_ERROR,))
    assert BREAK_AT_REVIEWED.seen_in(report) is False
    assert demo.judge(BREAK_AT_REVIEWED, report)[0] is False


def test_one_check_alone_does_not_catch_a_fault_meant_for_two() -> None:
    for report in (demo.Report((), (SCHEMA_LINE,), ()), demo.Report((), (), (CONTRACT_ERROR,))):
        assert BREAK_AT_REVIEWED.seen_in(report) is False
        assert demo.judge(BREAK_AT_REVIEWED, report)[0] is False


def test_a_schema_line_at_the_planted_path_saying_something_else_is_not_caught() -> None:
    flag_at_result = demo.Expected(schema_at="$[].r", schema_says="flag is")
    assert demo.judge(flag_at_result, demo.Report((), ("$[].r: flag is True while value is inside range",), ())) == (True, "schema check at $[].r saying 'flag is'")
    assert flag_at_result.seen_in(demo.Report((), ("$[].r: name, unit together are not a combination the samples show",), ())) is False


def test_a_judge_that_also_counts_a_decoy_leaves_the_control_not_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(demo.Expected, "seen_in", lambda self, report: True)
    report = demo.Report((Leak(("x",), ("id",), 0, "$[0].id"),), (), ())
    assert demo.judge(LEAK_AT_ID, report) == (False, "the judge also counts a leak at another path, a leak from another sample field, no leak report")
    assert demo.judge(BREAK_AT_REVIEWED, report) == (False, "the judge also counts a schema line at another path, no schema line, a contract line for another field, no contract line")
    saying = demo.Expected(schema_at="$[].r", schema_says="flag is")
    assert demo.judge(saying, report) == (False, "the judge also counts a schema line at another path, no schema line, a schema line saying something else")


@pytest.mark.parametrize(
    ("error", "field", "printed"),
    [
        (demo.ContractError(0, ("reviewed",), "bool_type"), "reviewed", "document 0: reviewed: bool_type"),
        (demo.ContractError(3, ("visits", "0", "biomarkerResults", "0", "testResult"), "string_type"), "testResult", "document 3: visits.0.biomarkerResults.0.testResult: string_type"),
        (demo.ContractError(0, (), "requisitions payload must be a list"), "", "document 0: requisitions payload must be a list"),
    ],
)
def test_a_contract_error_names_its_field_and_prints_its_place(error: Any, field: str, printed: str) -> None:
    assert error.field == field and str(error) == printed


def _one_sample_resulted(real: Any) -> Any:
    """The seeded members with every requisition but the first sample's RESULTED one reading as reviewed, so one sample alone shows RESULTED."""
    first = next(n for n, sample in enumerate(real.samples) if sample[0]["status"] == "RESULTED")
    samples = [sample if n == first else [{**req, "status": "REVIEWED", "reviewed": True} for req in sample] for n, sample in enumerate(real.samples)]
    return replace(real, samples=samples)


def test_the_status_hint_takes_the_statuses_the_samples_show(samples: list[Any]) -> None:
    # The members seeded with nothing withheld read REVIEWED; the three with critical results held read RESULTED.
    assert [sample[0]["status"] for sample in samples].count("REVIEWED") == 2
    assert demo.status_hint(samples) == {"$[].status": {"type": "string", "enum": ["RESULTED", "REVIEWED"]}}
    assert demo.status_hint([samples[0]]) == {"$[].status": {"type": "string", "enum": [samples[0][0]["status"]]}}
    # With one sample alone RESULTED, the hint still names both statuses.
    assert demo.status_hint(_one_sample_resulted(demo.seeded()).samples) == {"$[].status": {"type": "string", "enum": ["RESULTED", "REVIEWED"]}}


def test_without_the_status_hint_the_api_contract_rejects_what_the_inferred_schema_passes(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    # Inference keeps no text seen once, so a status one sample alone shows is drawn as random words unless the hint names it.
    real = demo.seeded()
    monkeypatch.setattr(demo, "seeded", lambda: _one_sample_resulted(real))
    monkeypatch.setattr(demo, "status_hint", lambda samples: {})
    code, lines = _run(capsys)
    assert code == 1
    assert "hints (rules a person adds to what inference learns): lab code = questBiomarkerId; dateOfService = visitDate" in lines
    assert "schema check: 0 problems" in lines
    assert f"API contract (member_app.Requisition): 20 of 20 documents fail; {demo.CONTRACT_LIMITS}" in lines
    assert "  contract: document 0: status: literal_error" in lines


def _with_results(change: Callable[[dict[str, Any]], None]) -> Callable[..., list[Any]]:
    real = demo.generate_documents

    def generate(schema: Any, count: int, seed: int, hints: Any) -> list[Any]:
        documents = real(schema, count, seed, hints)
        for row in demo.result_rows(documents):
            change(row)
        return list(documents)

    return generate


def _failing_run(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], change: Callable[[dict[str, Any]], None]) -> list[str]:
    monkeypatch.setattr(demo, "generate_documents", _with_results(change))
    code, lines = _run(capsys, "-n", "2")
    assert code == 1 and lines[-1].startswith("FAIL: ")
    return lines


def test_results_that_are_random_words_fail_the_run(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def to_words(row: dict[str, Any]) -> None:
        if row["testResult"] is not None:
            row["testResult"] = "amber kel"

    lines = _failing_run(monkeypatch, capsys, to_words)
    shapes = next(line for line in lines if line.startswith("results: ") and " (samples' share): " in line)
    # Two documents hold 334 values. The samples' word share is 40 of 817, 4.9%, so one standard error is
    # sqrt(0.049 x 0.951 / 334) = 1.18%, and a word share of 0% is 4.1 of them off. Every shape is off: the numbers, the
    # censored numbers, the words and the text.
    assert "text 100.0% (0.0%)" in shapes and shapes.endswith("; 4 shapes off by over 4 standard errors (SE)")
    # A word against a word range (ANA Screen, Bacteria, Urine) now reads as a mismatch its flag
    # does not say, and no censored value is left to compare the straddling share with.
    assert "result checks off: result shapes, flags against their range, censored values straddling a bound" in lines
    assert ", 3 results off, " in lines[-1]


def test_flags_that_disagree_with_their_range_fail_the_run(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def flip(row: dict[str, Any]) -> None:
        if isinstance(row["testResultOutOfRange"], bool):
            row["testResultOutOfRange"] = not row["testResultOutOfRange"]

    lines = _failing_run(monkeypatch, capsys, flip)
    assert any(re.match(r"results: [1-9]\d* flags disagree with the answer key's reading of value and range; ", line) for line in lines)
    # Every flag turned over also turns the share out of range from about a third to about two thirds.
    assert "result checks off: flags against their range, out-of-range share" in lines


def test_a_biomarker_the_samples_do_not_show_fails_the_run(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def rename(row: dict[str, Any]) -> None:
        row["biomarkerName"] = "kelp lum"

    lines = _failing_run(monkeypatch, capsys, rename)
    assert any(re.fullmatch(r"biomarkers: of \d+ results, [1-9]\d* name a biomarker, code, unit and range together that no sample shows", line) for line in lines)
    assert "biomarkers: 0 units differ from the unit their range names (samples 0); 0 words stand beside a numeric range (samples 0)" in lines
    # A biomarker no sample shows has no spread to draw in, so its numbers are off that check too.
    assert "result checks off: combinations the samples do not show, numbers outside their biomarker's spread" in lines


def test_a_unit_against_its_range_fails_the_run(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def wrong_unit(row: dict[str, Any]) -> None:
        if row["questReferenceRange"] in ("> OR = 40 mg/dL", "> OR = 50 mg/dL"):
            row["measurementUnits"] = "ng/dL"

    lines = _failing_run(monkeypatch, capsys, wrong_unit)
    assert any(re.fullmatch(r"biomarkers: of \d+ results, [1-9]\d* name a biomarker, code, unit and range together that no sample shows", line) for line in lines)
    assert any(re.fullmatch(r"biomarkers: [1-9]\d* units differ from the unit their range names \(samples 0\); 0 words stand beside a numeric range \(samples 0\)", line) for line in lines)
    # A unit is a catalog field, so the combination is one no sample shows as well.
    assert "result checks off: combinations the samples do not show, units against their range" in lines


def test_a_word_beside_a_numeric_range_fails_the_run(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    changed: list[str] = []

    def one_word(row: dict[str, Any]) -> None:
        if not changed and row["testResult"] and shape_of(row["testResult"]) == "number":
            changed.append(row["testResult"])
            row["testResult"] = "NEGATIVE"

    lines = _failing_run(monkeypatch, capsys, one_word)
    assert any(re.fullmatch(r"biomarkers: of \d+ results, 0 name a biomarker, code, unit and range together that no sample shows", line) for line in lines)
    assert "biomarkers: 0 units differ from the unit their range names (samples 0); 1 words stand beside a numeric range (samples 0)" in lines
    assert "result checks off: words beside a numeric range" in lines


def test_a_range_of_the_other_sex_fails_the_run(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    swapped = {"9 - 46": "6 - 29", "6 - 29": "9 - 46"}

    def swap_alt_range(row: dict[str, Any]) -> None:
        if row["questReferenceRange"] in swapped:
            row["questReferenceRange"] = swapped[row["questReferenceRange"]]
            # The flag follows the new range, so only the range's sex is wrong.
            row["testResultOutOfRange"] = demo.OUT_OF_RANGE.get(demo.placement(row), row["testResultOutOfRange"])

    lines = _failing_run(monkeypatch, capsys, swap_alt_range)
    assert any(re.fullmatch(r"biomarkers: [1-9]\d* results carry a range only the other sex's samples show \(samples 0\); 2 of 2 visits mix both sexes' ranges \(samples 0 of 5\)", line) for line in lines)
    assert "result checks off: ranges of the other sex" in lines
    assert ", 1 results off, " in lines[-1]


def test_a_number_far_outside_its_biomarkers_spread_fails_the_run(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def tiny_hba1c(row: dict[str, Any]) -> None:
        if row["biomarkerName"] == "Hemoglobin A1c" and row["testResult"] and shape_of(row["testResult"]) == "number":
            row["testResult"], row["testResultOutOfRange"] = "0.01", False

    lines = _failing_run(monkeypatch, capsys, tiny_hba1c)
    line = next(line for line in lines if " past their biomarker's sample low or high; " in line)
    assert re.fullmatch(r"biomarkers: ([1-9]\d*) numbers over a tenth past their biomarker's sample low or high; \1 under a quarter of an upper-only range's bound, as 1\.2 for < 5\.7 \(samples 0\)", line)
    assert "result checks off: numbers outside their biomarker's spread, numbers under a quarter of a one-sided bound" in lines


# Each comparison switched off in turn: its own control, and only it, is then not caught.
SWITCHED_OFF = [
    ("shapes_off", lambda samples, documents: ([], "results: shapes not compared"), [19]),
    ("flag_disagreements", lambda rows: 0, [20]),
    ("_unit_off", lambda row: False, [23]),
    ("_word_beside_numeric", lambda row, words: False, [24]),
    ("_sex_mismatches", lambda documents, sexes: (0, 0, 1), [26]),
    ("_outside_spread", lambda rows, spreads: 0, [27]),
    ("_under_quarter", lambda rows: 0, [28]),
    # Review three's E14 and E12: the catalog check comparing name and code only, and every share's
    # tolerance ten times wider. With name and code only, each ALT combination is seen with both
    # sexes, so the sex check goes blind as well.
    ("CATALOG_KEYS", ("biomarkerName", "questBiomarkerId"), [22, 26]),
    ("TOLERANCE_SE", 40, [21, 25]),
]


@pytest.mark.parametrize(("name", "replacement", "missed"), SWITCHED_OFF, ids=[name for name, _, _ in SWITCHED_OFF])
def test_a_result_check_switched_off_leaves_its_control_not_caught(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], name: str, replacement: Any, missed: list[int]) -> None:
    monkeypatch.setattr(results, name, replacement)
    code, lines = _run(capsys, "-n", "2")
    assert code == 1
    assert [int(line.split(",")[0].removeprefix("control ")) for line in lines if line.startswith("control ") and "NOT CAUGHT" in line] == missed


@pytest.mark.parametrize(("text", "outside"), [("5.61", 0), ("5.62", 1), ("3.6", 0), ("3.59", 1)])
def test_a_number_on_the_widened_end_of_its_spread_is_inside_it(text: str, outside: int) -> None:
    # Samples 4.0 to 5.1 widen by a tenth to 3.6 and 5.61; 5.1 + 0.51 is 5.609999999999999 in floating point.
    row = {"biomarkerName": "WBC, Urine", "testResult": text}
    assert results._outside_spread([row], {("WBC, Urine", False): (4.0, 5.1)}) == outside


def test_censored_values_far_from_the_samples_straddling_share_fail_the_run(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def straddle(row: dict[str, Any]) -> None:
        if row["testResult"] and shape_of(row["testResult"]) == "censored":
            row["testResult"] = ">0.01"

    lines = _failing_run(monkeypatch, capsys, straddle)
    assert any(re.fullmatch(r"biomarkers: 100\.0% of \d+ censored results could lie inside or outside their numeric range \(samples 51\.2%\), allowed \d+\.\d% \(4 SE\) either way", line) for line in lines)
    # 0.01 is far under every censored number the samples show, so the spread check is off too.
    assert "result checks off: censored values straddling a bound, numbers outside their biomarker's spread" in lines


def test_generated_documents_fit_the_schema_and_copy_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str], samples: list[Any]) -> None:
    code, lines = _run(capsys, "-n", "12", "--seed", "3", "--out-dir", str(tmp_path))
    assert code == 0 and lines[-1].startswith("PASS: 12 documents")
    documents = json.loads((tmp_path / "synthetic.json").read_text())
    assert len(documents) == 12 and documents[0] != documents[1]
    assert set(json.loads((tmp_path / "hints.json").read_text())) == {
        "$[].status",
        "$[].visits[].biomarkerResults[].biomarkerLabCodes[].externalCode",
        "$[].visits[].biomarkerResults[].dateOfService",
    }
    rows = demo.result_rows(documents)
    assert all(row["biomarkerLabCodes"][0]["externalCode"] == row["questBiomarkerId"] for row in rows)
    visits = [visit for document in documents for req in document for visit in req["visits"]]
    assert all(row["dateOfService"] == visit["visitDate"] and visit["visitDate"].endswith("Z") for visit in visits for row in visit["biomarkerResults"])
    sample_text = json.dumps(samples)
    emails = [req["patient"]["patientContactInfo"]["email"] for doc in documents for req in doc]
    assert len(emails) == 12 and all(email not in sample_text for email in emails)


def test_the_same_seed_gives_the_same_documents(tmp_path: Path) -> None:
    for name, seed in (("a", 11), ("b", 11), ("c", 12)):
        demo.run(3, seed, tmp_path / name, say=lambda line: None)
    a, b, c = ((tmp_path / name / "synthetic.json").read_text() for name in "abc")
    assert a == b and a != c


def test_a_copied_sample_fails_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], samples: list[Any]) -> None:
    monkeypatch.setattr(demo, "generate_documents", lambda schema, count, seed, hints: samples[:1])
    code, lines = _run(capsys, "--out-dir", str(tmp_path))
    assert code == 1
    assert "leak check: 0 copies in 1 documents" not in lines
    assert "  copied: document 0 $[0].id holds a value from sample field id" in lines
    assert lines[-1].startswith("FAIL: ")


def test_a_document_that_breaks_the_schema_fails_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    broken: list[Any] = [{"not": "a requisition list"}]
    monkeypatch.setattr(demo, "generate_documents", lambda schema, count, seed, hints: broken)
    code, lines = _run(capsys, "--out-dir", str(tmp_path))
    assert code == 1
    assert "schema check: 1 problems" in lines
    assert "  schema: $: object where schema says array" in lines
    assert "  contract: document 0: requisitions payload must be a list" in lines


def test_a_count_below_one_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    assert demo.main(["-n", "0"]) == 2
    assert "count must be at least 1" in capsys.readouterr().err


def _raises(error: Exception) -> Callable[..., Any]:
    def step(*args: Any) -> Any:
        raise error

    return step


def test_a_seeded_store_that_cannot_serve_exits_2_and_names_the_cause(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(demo, "seeded", _raises(RuntimeError("the seeded store has no members")))
    assert demo.main([]) == 2
    assert capsys.readouterr().err == "datagen demo failed: RuntimeError: the seeded store has no members\n"


def test_a_schema_the_generator_refuses_exits_2_and_names_the_cause(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(demo, "generate_documents", _raises(SchemaError("empty enum at 'status'")))
    assert demo.main([]) == 2
    assert capsys.readouterr().err == "datagen demo failed: SchemaError: empty enum at 'status'\n"


def test_an_out_dir_under_a_file_exits_2_and_names_the_cause(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    a_file = tmp_path / "a-file"
    a_file.write_text("")
    assert demo.main(["--out-dir", str(a_file / "out")]) == 2
    assert capsys.readouterr().err.startswith("datagen demo failed: NotADirectoryError: ")


@pytest.mark.parametrize("error", [KeyError("visits"), IndexError("list index out of range")], ids=["KeyError", "IndexError"])
def test_an_error_no_step_raises_on_purpose_keeps_its_traceback(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    monkeypatch.setattr(demo, "seeded", _raises(error))
    with pytest.raises(type(error)):
        demo.main([])


# Second counts, written apart from datagen and the demo's own counting code, for the values the default run pins that come
# from datagen's random draws on seed 7. They check that the demo counts its output right. They cannot derive the draws
# themselves: those are the output of random.Random(7) through the generator, so each pinned draw count was recorded from
# a run, and only this recount, not a hand derivation, stands beside it.
def _walk_results(node: Any) -> list[dict[str, Any]]:
    """Every object that has a testResult key, at any depth."""
    if isinstance(node, list):
        return [found for item in node for found in _walk_results(item)]
    if isinstance(node, dict):
        return ([node] if "testResult" in node else []) + [found for value in node.values() for found in _walk_results(value)]
    return []


def _every_requisition(document: list[dict[str, Any]], holds: Callable[[dict[str, Any]], bool]) -> bool:
    return bool(document) and all(holds(req) for req in document)


def _local_part_is_the_name(req: dict[str, Any]) -> bool:
    patient = req["patient"]
    return bool(patient["patientContactInfo"]["email"].partition("@")[0] == f"{patient['fname']}.{patient['lname']}".lower())


def test_the_generated_counts_the_default_run_prints_equal_a_second_count_of_the_documents_it_wrote(tmp_path: Path) -> None:
    lines: list[str] = []
    demo.run(20, 7, tmp_path, say=lines.append)
    documents = json.loads((tmp_path / "synthetic.json").read_text())
    results = _walk_results(documents)
    with_value = sum(row["testResult"] is not None for row in results)
    names = sum(_every_requisition(d, _local_part_is_the_name) for d in documents)
    status = sum(_every_requisition(d, lambda req: (req["status"] == "REVIEWED") is (req["reviewed"] is True)) for d in documents)
    assert (len(results), with_value, len(results) - with_value, names, status) == (3713, 3274, 439, 1, 5)
    assert f"output: 20 generated documents (seed 7), {len(results)} lab results: {with_value} with a value, {len(results) - with_value} pending; four of them:" in lines


def test_the_distinct_result_texts_the_leak_line_counts_equal_a_count_from_the_member_routes() -> None:
    # 183: every text the member view serves, counted from the app's routes with this file's own walker.
    store = seeded_store()
    client = TestClient(create_app(store))
    texts = set()
    for member_id in store.ids():
        served = client.get(f"/members/{member_id}/requisitions", headers={"X-Member-Id": member_id}).json()
        texts |= {row["testResult"] for row in _walk_results(served) if row["testResult"] is not None}
    assert len(texts) == 183
