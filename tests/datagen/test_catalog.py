"""Catalog combinations: drawn as a unit, with results drawn the way each biomarker's samples show."""

from __future__ import annotations

from collections import Counter
from typing import Any

import pytest

from datagen.check import conforms
from datagen.generate import SchemaError, apply_hints, check_node, generate_documents
from datagen.infer import infer_schema
from datagen.shapes import out_of_range, shape_of

RULE = {"value": "value", "range": "range", "flag": "flag"}
ALT = {"biomarker": "ALT", "unit": "U/L", "range": "9 - 46"}
ANA = {"biomarker": "ANA Screen", "unit": None, "range": "NEGATIVE"}


def _node(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """A result object whose fields alone would draw anything; its catalog decides what a row holds."""
    return {
        "type": "object",
        "fields": {
            "biomarker": {"type": "string", "format": "text", "min_length": 3, "max_length": 9},
            "unit": {"type": "string", "enum": ["U/L", "mg/dL"], "null_rate": 0.5},
            "range": {"type": "string", "format": "text", "min_length": 3, "max_length": 9},
            "value": {"type": "string", "shapes": {"number": {"rate": 1.0, "min": 0.0, "max": 1000.0, "decimals": [3]}}, "null_rate": 0.2},
            "flag": {"type": "boolean", "true_rate": 0.5, "null_rate": 0.2},
        },
        "null_together": [["value", "flag"]],
        "out_of_range": [dict(RULE)],
        "catalog": {"rule": dict(RULE), "fields": ["biomarker", "unit", "range"], "entries": entries},
    }


NUMBERS = {"shapes": {"number": {"rate": 1.0, "min": 20.0, "max": 30.0, "decimals": [1]}}}
STRADDLING = {"bound": "high", "decimals": 2, "flag": False, "operator": ">", "ratio": 0.98, "unit": "", "weight": 1}
CENSORED = {"shapes": {"censored": {"rate": 1.0, "min": 45.08, "max": 45.08, "decimals": [2], "operators": [">"], "units": [""]}}, "censored_near": [STRADDLING]}
WORDS = {"shapes": {"word": {"rate": 1.0, "words": ["NEGATIVE", "POSITIVE"]}}}


def _rows(entries: list[dict[str, Any]], count: int = 400) -> list[dict[str, Any]]:
    return generate_documents({"root": _node(entries)}, count, seed=3)


def test_every_row_takes_one_whole_combination() -> None:
    rows = _rows([{"values": ALT, "rate": 0.5, "result": NUMBERS, "pending_rate": 0.5}, {"values": ANA, "rate": 0.5, "result": WORDS, "pending_rate": 0.5}])
    combinations = Counter((r["biomarker"], r["unit"], r["range"]) for r in rows)
    assert set(combinations) == {("ALT", "U/L", "9 - 46"), ("ANA Screen", None, "NEGATIVE")}


def test_a_word_appears_only_for_a_biomarker_whose_samples_show_words() -> None:
    rows = _rows([{"values": ALT, "rate": 0.5, "result": NUMBERS}, {"values": ANA, "rate": 0.5, "result": WORDS, "pending_rate": 1.0}])
    by_biomarker = {(r["biomarker"], shape_of(r["value"], {"NEGATIVE", "POSITIVE"})) for r in rows if r["value"] is not None}
    assert by_biomarker == {("ALT", "number"), ("ANA Screen", "word")}


def test_a_word_result_takes_its_flag_from_the_word_range() -> None:
    rows = _rows([{"values": ANA, "rate": 1.0, "result": WORDS, "pending_rate": 1.0}])
    assert {(r["value"], r["flag"]) for r in rows if r["value"] is not None} == {("NEGATIVE", False), ("POSITIVE", True)}


def test_a_number_keeps_its_biomarker_decimals_and_follows_its_flag() -> None:
    rows = [r for r in _rows([{"values": ALT, "rate": 1.0, "result": NUMBERS, "pending_rate": 1.0}]) if r["value"] is not None]
    assert {len(r["value"].split(".")[1]) for r in rows} == {1}
    assert all(out_of_range(r["value"], "9 - 46") is r["flag"] for r in rows)


# Samples from 5.0 to 60.0: draws from 4.5 to 66.0, against ALT's 9 - 46.
WIDE = {"shapes": {"number": {"rate": 1.0, "min": 5.0, "max": 60.0, "decimals": [1]}}}


@pytest.mark.parametrize(("outside_rate", "windows"), [(0.0, [(9.0, 46.0)]), (1.0, [(4.5, 8.9), (46.1, 66.0)])])
def test_a_plain_number_is_out_of_range_as_often_as_its_combinations_numbers_were(outside_rate: float, windows: list[tuple[float, float]]) -> None:
    # The flag field alone is True half the time; the combination's own rate decides.
    rows = [r for r in _rows([{"values": ALT, "rate": 1.0, "result": {**WIDE, "outside_rate": outside_rate}, "pending_rate": 1.0}]) if r["value"] is not None]
    assert rows and {r["flag"] for r in rows} == {outside_rate == 1.0}
    assert all(any(low <= float(r["value"]) <= high for low, high in windows) for r in rows)


def test_a_censored_value_sits_next_to_the_bound_where_the_sample_did() -> None:
    rows = [r for r in _rows([{"values": ALT, "rate": 1.0, "result": CENSORED, "pending_rate": 1.0}]) if r["value"] is not None]
    # The sample's ">45.08" is 0.98 of the bound 46. A tenth either side of 45.08 is 40.572 to
    # 49.588; it may not reach the bound, so it stops one step of two decimals below 46:
    # 40.58 to 45.99. Each straddles 46, so each keeps the sample's flag.
    assert rows and all(r["value"].startswith(">") and 40.58 <= float(r["value"][1:]) <= 45.99 for r in rows)
    assert {r["flag"] for r in rows} == {False}
    assert {out_of_range(r["value"], "9 - 46") for r in rows} == {None}


def test_a_censored_value_outside_its_range_takes_the_flag_its_value_gives() -> None:
    far = {**STRADDLING, "ratio": 3.0, "decimals": 0, "flag": False}
    rows = [r for r in _rows([{"values": ALT, "rate": 1.0, "result": {**CENSORED, "censored_near": [far]}, "pending_rate": 1.0}]) if r["value"] is not None]
    # 3.0 times 46 is 138; a tenth either side is 124.2 to 151.8, in whole numbers 125 to 151, every one above the range.
    assert rows and all(125 <= float(r["value"][1:]) <= 151 for r in rows)
    assert {r["flag"] for r in rows} == {True}


def test_a_second_rule_on_the_catalog_value_takes_its_flag_from_the_value_the_catalog_placed() -> None:
    node = _node([{"values": ALT, "rate": 1.0, "result": NUMBERS, "pending_rate": 1.0}])
    node["fields"]["wide"] = {"type": "string", "enum": ["0 - 25"]}
    node["fields"]["wideFlag"] = {"type": "boolean", "true_rate": 0.5}
    node["out_of_range"].append({"value": "value", "range": "wide", "flag": "wideFlag"})
    rows = [r for r in generate_documents({"root": node}, 400, seed=3) if r["value"] is not None]
    # The value stays where the catalog placed it against 9 - 46, and the flag against 0 - 25
    # follows the value, whatever wideFlag was drawn as. No value is negative, so outside 0 - 25 is above 25.
    assert rows and all(out_of_range(r["value"], "9 - 46") is r["flag"] for r in rows)
    assert all(r["wideFlag"] is (float(r["value"]) > 25) for r in rows)
    assert {r["wideFlag"] for r in rows} == {True, False}


SEX = {"type": "string", "enum": ["female", "male"]}


def _given_sex(sex_at: str, sex_null_rate: float = 0.0) -> dict[str, Any]:
    """A patient with a sex and six results, whose ALT range is drawn given the sex at ``sex_at``."""
    male = {"values": ALT, "rate": 0.5, "result": NUMBERS, "pending_rate": 0.5, "seen_with": {sex_at: [["male", 1.0]]}}
    female = {"values": {**ALT, "range": "6 - 29"}, "rate": 0.5, "result": NUMBERS, "pending_rate": 0.5, "seen_with": {sex_at: [["female", 1.0]]}}
    results = _node([male, female])
    results["catalog"]["given"] = [sex_at]
    return {"type": "object", "fields": {"sex": {**SEX, "null_rate": sex_null_rate}, "results": {"type": "array", "min_items": 6, "max_items": 6, "items": results}}}


def test_a_combination_is_drawn_only_beside_a_document_value_its_samples_show_it_with() -> None:
    documents = generate_documents({"root": _given_sex("$.sex")}, 100, seed=3)
    assert {(d["sex"], r["range"]) for d in documents for r in d["results"]} == {("male", "9 - 46"), ("female", "6 - 29")}


def test_the_given_value_is_read_in_the_element_that_holds_both_it_and_the_row() -> None:
    # Two requisitions per document, each with its own patient: each row follows its own requisition's sex.
    documents = generate_documents({"root": {"type": "array", "min_items": 2, "max_items": 2, "items": _given_sex("$[].sex")}}, 100, seed=3)
    pairs = {(req["sex"], r["range"]) for d in documents for req in d for r in req["results"]}
    assert pairs == {("male", "9 - 46"), ("female", "6 - 29")}
    assert any({req["sex"] for req in d} == {"male", "female"} for d in documents)


def test_a_document_without_the_given_value_leaves_every_combination_open() -> None:
    documents = generate_documents({"root": _given_sex("$.sex", sex_null_rate=1.0)}, 100, seed=3)
    assert {(d["sex"], r["range"]) for d in documents for r in d["results"]} == {(None, "9 - 46"), (None, "6 - 29")}


def test_beside_a_given_value_a_combination_is_drawn_at_its_share_of_the_rows_beside_that_value() -> None:
    # Female ALT: 0.2 of all rows, all of them beside "female". Glucose: 0.8 of all rows, 0.4 of
    # them beside "female". In a female document ALT weighs 0.2 * 1.0 against Glucose's
    # 0.8 * 0.4 = 0.32: 0.2 / 0.52 = 0.385 of the rows, not the 0.2 of all rows.
    female_alt = {"values": {**ALT, "range": "6 - 29"}, "rate": 0.2, "result": NUMBERS, "pending_rate": 0.2, "seen_with": {"$.sex": [["female", 1.0]]}}
    glucose = {"values": {"biomarker": "Glucose", "unit": "mg/dL", "range": "65 - 99"}, "rate": 0.8, "result": NUMBERS, "pending_rate": 0.8, "seen_with": {"$.sex": [["female", 0.4], ["male", 0.6]]}}
    root = _given_sex("$.sex")
    root["fields"]["sex"] = {"type": "string", "enum": ["female"]}
    root["fields"]["results"]["items"]["catalog"]["entries"] = [female_alt, glucose]
    rows = [r for d in generate_documents({"root": root}, 200, seed=3) for r in d["results"]]
    # 1,200 rows: one standard error of the share is 0.014.
    assert 0.34 <= sum(r["biomarker"] == "ALT" for r in rows) / len(rows) <= 0.43


def test_a_document_value_no_combination_was_seen_with_is_a_schema_error() -> None:
    root = _given_sex("$.sex")
    root["fields"]["sex"] = {"type": "string", "enum": ["other"]}
    with pytest.raises(SchemaError, match=r"no catalog entry at value seen with \{'\$\.sex': 'other'\} has a "):
        generate_documents({"root": root}, 1, seed=1)


def test_pending_rows_and_rows_with_a_value_draw_at_their_own_rates() -> None:
    rows = _rows([{"values": ALT, "rate": 1.0, "result": NUMBERS}, {"values": ANA, "pending_rate": 1.0}], count=600)
    assert {(r["biomarker"], r["value"] is None) for r in rows} == {("ALT", False), ("ANA Screen", True)}


def test_a_hinted_field_leaves_the_catalog() -> None:
    node = _node([{"values": ALT, "rate": 1.0, "result": NUMBERS}])
    hinted = apply_hints(node, {"$.unit": {"type": "string", "enum": ["mg/dL"]}})
    assert hinted["catalog"]["fields"] == ["biomarker", "range"]
    assert hinted["catalog"]["entries"] == [{"values": {"biomarker": "ALT", "range": "9 - 46"}, "rate": 1.0, "result": NUMBERS}]
    every_field = apply_hints(node, {f"$.{name}": {"type": "string", "enum": ["x"]} for name in ("biomarker", "unit", "range")})
    assert "catalog" not in every_field


def test_conforms_reports_a_combination_the_samples_do_not_show() -> None:
    node = _node([{"values": ALT, "rate": 1.0, "result": NUMBERS}])
    assert conforms({"biomarker": "ALT", "unit": "U/L", "range": "9 - 46", "value": "27.5", "flag": False}, node) == []
    assert conforms({"biomarker": "ALT", "unit": "mg/dL", "range": "9 - 46", "value": "27.5", "flag": False}, node) == ["$: biomarker, unit, range together are not a combination the samples show"]


@pytest.mark.parametrize(
    ("catalog", "message"),
    [
        ({"rule": {"value": "range", "range": "value", "flag": "flag"}, "fields": ["unit"], "entries": [{"values": {"unit": "U/L"}}]}, "must name one of this object's out_of_range rules"),
        ({"fields": ["unit"], "entries": [{"values": {"unit": "U/L"}}]}, "must name one of this object's out_of_range rules"),
        ({"rule": RULE, "fields": ["missing"], "entries": [{"values": {"missing": "x"}}]}, "must list this object's field names under fields"),
        ({"rule": RULE, "fields": "unit", "entries": [{"values": {"unit": "U/L"}}]}, "must list this object's field names under fields"),
        ({"rule": RULE, "fields": ["unit"], "entries": []}, "must hold at least one entry"),
        ({"rule": RULE, "fields": ["unit"], "entries": {"values": {"unit": "U/L"}}}, "must hold at least one entry"),
        ({"rule": RULE, "fields": ["unit"], "entries": [{"values": {"unit": "U/L"}}], "given": "$.sex"}, "must list paths such as"),
        ({"rule": RULE, "fields": ["unit"], "entries": [{"values": {"unit": "U/L"}, "seen_with": {}}], "given": ["$.sex"]}, "must list the values of every given field"),
        ({"rule": RULE, "fields": ["unit", "range"], "entries": [{"values": {"unit": "U/L"}}]}, "must give a value for every catalog field"),
    ],
)
def test_a_malformed_catalog_is_a_schema_error(catalog: dict[str, Any], message: str) -> None:
    with pytest.raises(SchemaError, match=message):
        check_node({**_node([]), "catalog": catalog})


def test_a_catalog_with_nothing_to_draw_for_a_value_is_a_schema_error() -> None:
    node = _node([{"values": ALT, "pending_rate": 1.0}])
    node["fields"]["value"]["null_rate"] = 0.0
    with pytest.raises(SchemaError, match="no catalog entry at value has a rate to draw from"):
        generate_documents({"root": node}, 1, seed=1)


# The seeded members: 18 biomarkers, each with one code. Read off app/store.py's payloads.
SEEDED_CODES = {
    "ALT": "98750603",
    "ANA Screen": "99048934",
    "Apolipoprotein B": "96372918",
    "Bacteria, Urine": "94391383",
    "Creatinine": "90286290",
    "Cyclic Citrullinated Peptide Ab": "92711114",
    "Eosinophils %": "98082550",
    "Ferritin": "91125062",
    "Glucose": "97339417",
    "HDL Cholesterol": "96845048",
    "HIV Ag/Ab Screen": "95692119",
    "Hemoglobin A1c": "90586590",
    "Hepatitis C RNA": "95386314",
    "LDL Cholesterol": "93961144",
    "Platelet Count": "97826352",
    "Potassium": "96767935",
    "TSH": "95415745",
    "Testosterone, Total": "98954339",
    "Triglycerides": "92880875",
    "Vitamin D, 25-OH": "91574563",
    "WBC, Urine": "97750046",
    "hs-CRP": "95695310",
}
# Of the seeded members' 285 censored results, 125 straddle a range bound: 57 and 25 for each of five members.
SAMPLE_STRADDLING = 125 / 285


@pytest.fixture(scope="module")
def seeded_rows(seeded_samples: list[Any]) -> list[dict[str, Any]]:
    documents = generate_documents(infer_schema(seeded_samples), 100, seed=9, hints={"$[].status": {"type": "string", "enum": ["RESULTED", "REVIEWED"]}})
    return [row for d in documents for req in d for v in req["visits"] for row in v["biomarkerResults"]]


def test_generated_biomarkers_are_the_seeded_names_each_with_its_code(seeded_rows: list[dict[str, Any]]) -> None:
    assert {(r["biomarkerName"], r["questBiomarkerId"]) for r in seeded_rows} == set(SEEDED_CODES.items())


def test_a_unit_never_disagrees_with_the_unit_its_range_names(seeded_rows: list[dict[str, Any]]) -> None:
    # The only ranges that name a unit are HDL's "> OR = 40 mg/dL" and "> OR = 50 mg/dL".
    with_unit = {(r["questReferenceRange"], r["measurementUnits"]) for r in seeded_rows if r["questReferenceRange"] and r["questReferenceRange"].endswith(" mg/dL")}
    assert with_unit == {("> OR = 40 mg/dL", "mg/dL"), ("> OR = 50 mg/dL", "mg/dL"), ("> OR = 40 mg/dL", None), ("> OR = 50 mg/dL", None)}


def test_words_stand_only_beside_the_qualitative_ranges_the_samples_show(seeded_rows: list[dict[str, Any]]) -> None:
    words = {(r["biomarkerName"], r["testResult"], r["questReferenceRange"]) for r in seeded_rows if r["testResult"] in ("NEGATIVE", "POSITIVE", "NONE SEEN")}
    assert words == {
        ("ANA Screen", "NEGATIVE", "NEGATIVE"),
        ("ANA Screen", "POSITIVE", "NEGATIVE"),
        ("Bacteria, Urine", "NONE SEEN", "NONE SEEN"),
        ("Bacteria, Urine", "POSITIVE", "NONE SEEN"),
        # The stored payloads, which these samples are, hold every seeded answer, withheld ones included.
        ("Hepatitis C RNA", "NEGATIVE", "NOT DETECTED"),
        ("Hepatitis C RNA", "POSITIVE", "NOT DETECTED"),
        ("HIV Ag/Ab Screen", "POSITIVE", "NON-REACTIVE"),
    }


def test_censored_results_straddle_a_bound_about_as_often_as_the_samples(seeded_rows: list[dict[str, Any]]) -> None:
    censored = [r for r in seeded_rows if r["testResult"] and shape_of(r["testResult"]) == "censored" and r["questReferenceRange"] not in (None, "NEGATIVE", "NONE SEEN")]
    straddling = sum(1 for r in censored if out_of_range(r["testResult"], r["questReferenceRange"]) is None)
    # About 4,000 censored results: one standard error of the share is under 0.008.
    assert len(censored) > 3_000
    assert abs(straddling / len(censored) - SAMPLE_STRADDLING) <= 0.03


# The seeded members' five biomarkers with a range for each sex: men (members 0, 2, 4) carry
# the first, women (members 1, 3) the second. Read off app/store.py's payloads.
SEX_RANGES = {
    ("male", "ALT", "9 - 46"),
    ("female", "ALT", "6 - 29"),
    ("male", "Creatinine", "0.60 - 1.29"),
    ("female", "Creatinine", "0.50 - 0.96"),
    ("male", "Ferritin", "38 - 380"),
    ("female", "Ferritin", "16 - 232"),
    ("male", "HDL Cholesterol", "> OR = 40 mg/dL"),
    ("female", "HDL Cholesterol", "> OR = 50 mg/dL"),
    ("male", "Testosterone, Total", "250 - 1100"),
    ("female", "Testosterone, Total", "2 - 45"),
}


def test_each_generated_patient_carries_only_the_ranges_of_their_sex(seeded_samples: list[Any]) -> None:
    documents = generate_documents(infer_schema(seeded_samples), 30, seed=9, hints={"$[].status": {"type": "string", "enum": ["RESULTED", "REVIEWED"]}})
    names = {name for _, name, _ in SEX_RANGES}
    carried = {(req["patient"]["biologicalSex"], r["biomarkerName"], r["questReferenceRange"]) for d in documents for req in d for v in req["visits"] for r in v["biomarkerResults"]}
    assert {triple for triple in carried if triple[1] in names} == SEX_RANGES


def test_no_hba1c_falls_more_than_a_tenth_under_the_lowest_the_samples_show(seeded_rows: list[dict[str, Any]]) -> None:
    # The seeded members' lowest plain HbA1c is 4.56; a tenth under it is 4.104, in two decimals 4.11.
    hba1c = [float(r["testResult"]) for r in seeded_rows if r["biomarkerName"] == "Hemoglobin A1c" and r["testResult"] and shape_of(r["testResult"]) == "number"]
    assert hba1c and min(hba1c) >= 4.11


# The seeded biomarkers whose range has no lower end, with its bound.
ONE_SIDED = {"Apolipoprotein B": 90.0, "Cyclic Citrullinated Peptide Ab": 20.0, "Hemoglobin A1c": 5.7, "LDL Cholesterol": 100.0, "Triglycerides": 150.0, "WBC, Urine": 5.0, "hs-CRP": 1.0}


def test_no_plain_number_falls_under_a_quarter_of_a_one_sided_bound(seeded_rows: list[dict[str, Any]]) -> None:
    # No seeded member's does: the lowest against its bound is hs-CRP's 0.8 against 1.0.
    plain = [r for r in seeded_rows if r["biomarkerName"] in ONE_SIDED and r["testResult"] and shape_of(r["testResult"]) == "number"]
    assert len(plain) > 1_000
    assert [r["testResult"] for r in plain if float(r["testResult"]) < ONE_SIDED[r["biomarkerName"]] / 4] == []


def test_a_censored_value_whose_sample_bound_is_open_in_a_hinted_range_is_drawn_by_its_shape() -> None:
    # The sample's ">45.08" sat by the high bound of 9 - 46. A hint takes the range out of the
    # catalog and gives "> 40", open above: there is no high bound to sit by, so the value is
    # drawn from its shape (45.08 alone, widened by a tenth) and its flag follows it.
    rows = generate_documents({"root": _node([{"values": ALT, "rate": 1.0, "result": CENSORED, "pending_rate": 1.0}])}, 100, seed=3, hints={"$.range": {"type": "string", "enum": ["> 40"]}})
    values = [r for r in rows if r["value"] is not None]
    assert values and all(r["range"] == "> 40" and r["value"].startswith(">") and 40.58 <= float(r["value"][1:]) <= 49.58 for r in values)
    assert all(out_of_range(r["value"], "> 40") in (None, r["flag"]) for r in values)
