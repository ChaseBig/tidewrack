"""Inference over sample objects: fields null together, the flag rule, the catalog, and date windows."""

from __future__ import annotations

import json
from typing import Any, Optional

import pytest

from datagen.check import conforms
from datagen.generate import generate_documents
from datagen.infer import (
    catalog_fields,
    catalog_name_paths,
    document_fields,
    flag_rules,
    infer_catalog,
    infer_schema,
    move_dates_back,
    null_together,
)

# Fields null together: a pending result has no value and no out-of-range call.
OBJECTS: list[dict[str, Any]] = [
    {"value": None, "outOfRange": None, "note": 1, "never": None},
    {"value": "94", "outOfRange": False, "note": None, "never": None},
    {"value": "5.4", "outOfRange": True, "note": 2, "never": None},
]


def test_null_together_groups_fields_null_in_the_same_objects() -> None:
    assert null_together(OBJECTS) == [["value", "outOfRange"]]


def test_null_together_ignores_fields_missing_from_some_objects() -> None:
    assert null_together([{"a": None, "b": None}, {"a": 1}, {"a": 2, "b": 3}]) == []
    assert null_together([]) == []


def test_inference_records_the_group_on_the_object() -> None:
    assert infer_schema(OBJECTS)["root"]["null_together"] == [["value", "outOfRange"]]


def test_generated_objects_keep_the_group_null_together() -> None:
    docs = generate_documents(infer_schema(OBJECTS * 4), 300, seed=4)
    assert {(d["value"] is None, d["outOfRange"] is None) for d in docs} == {(True, True), (False, False)}


def test_conforms_reports_a_group_that_is_only_partly_null() -> None:
    root = infer_schema(OBJECTS)["root"]
    assert conforms({"value": None, "outOfRange": True, "note": 1, "never": None}, root) == ["$: value, outOfRange must be null together, and only some are"]
    assert conforms({"value": None, "outOfRange": None, "note": 1, "never": None}, root) == []


def _result_rows(n: int, flag_wrong_at: Optional[int] = None) -> list[dict[str, Any]]:
    rows = []
    for i in range(n):
        value = f"{i % 60}.5"
        rows.append({"value": value, "range": "10 - 40", "flag": not (10 <= float(value) <= 40), "word": "x"})
    if flag_wrong_at is not None:
        rows[flag_wrong_at]["flag"] = not rows[flag_wrong_at]["flag"]
    return rows


def test_a_flag_rule_is_learned_from_rows_that_all_agree() -> None:
    assert flag_rules(_result_rows(12)) == [{"value": "value", "range": "range", "flag": "flag", "rows": 12}]


def test_one_disagreeing_row_and_too_few_rows_each_stop_the_rule() -> None:
    assert flag_rules(_result_rows(12, flag_wrong_at=3)) == []
    assert flag_rules(_result_rows(9)) == []
    assert flag_rules(_result_rows(10)) == [{"value": "value", "range": "range", "flag": "flag", "rows": 10}]
    assert flag_rules([]) == []


def test_censored_values_alone_do_not_make_a_rule() -> None:
    rows = [{"value": "<5", "range": "10 - 40", "flag": True} for _ in range(20)]
    assert flag_rules(rows) == []


def test_a_word_against_a_word_range_counts_toward_the_rule() -> None:
    words = [{"value": "POSITIVE", "range": "NEGATIVE", "flag": True}, {"value": "NEGATIVE", "range": "NEGATIVE", "flag": False}]
    assert flag_rules(_result_rows(10) + words) == [{"value": "value", "range": "range", "flag": "flag", "rows": 12}]
    assert flag_rules(_result_rows(10) + [{"value": "POSITIVE", "range": "NEGATIVE", "flag": False}]) == []


RULE = {"value": "value", "range": "range", "flag": "flag"}


def _row(biomarker: str, code: str, unit: Optional[str], range_text: str, value: Optional[str], flag: Optional[bool]) -> dict[str, Any]:
    return {
        "id": "ce0c3f08-e126-46f1-8e11-160004524a7c",
        "biomarker": biomarker,
        "code": code,
        "drawnAt": "2026-07-15T23:50:00Z",
        "unit": unit,
        "range": range_text,
        "value": value,
        "flag": flag,
        "patientName": "Casey",
    }


def test_catalog_fields_are_the_text_that_describes_the_test() -> None:
    rows = [_row("ALT", "111", "U/L", "9 - 46", "27.5", False), _row("ANA", "222", None, "NEGATIVE", None, None)]
    assert catalog_fields(rows, RULE) == ["biomarker", "code", "unit", "range"]


def test_a_combination_in_two_samples_is_kept_with_how_its_results_look() -> None:
    rows = [
        _row("ALT", "111", "U/L", "9 - 46", "27.5", False),
        _row("ALT", "111", "U/L", "9 - 46", ">45.08", False),
        _row("ALT", "111", "U/L", "9 - 46", "30.1", False),
        _row("ALT", "111", "U/L", "9 - 46", None, None),
        _row("ANA", "222", None, "NEGATIVE", "NEGATIVE", False),
        _row("ANA", "222", None, "NEGATIVE", "NEGATIVE", False),
        _row("Rare", "333", "mg/dL", "1 - 2", "1.5", False),
    ]
    sources = [0, 0, 1, 1, 0, 1, 1]
    assert infer_catalog(rows, sources, RULE) == {
        "rule": RULE,
        "fields": ["biomarker", "code", "unit", "range"],
        "entries": [
            {
                "values": {"biomarker": "ALT", "code": "111", "unit": "U/L", "range": "9 - 46"},
                "rate": 0.6,
                "result": {
                    "shapes": {
                        "censored": {"rate": 0.333, "min": 45.08, "max": 45.08, "decimals": [2], "operators": [">"], "units": [""]},
                        "number": {"rate": 0.667, "min": 27.5, "max": 30.1, "decimals": [1]},
                    },
                    "outside_rate": 0.0,
                    "censored_near": [{"bound": "high", "decimals": 2, "flag": False, "operator": ">", "ratio": 0.98, "unit": "", "weight": 1}],
                },
                "pending_rate": 1.0,
            },
            {
                "values": {"biomarker": "ANA", "code": "222", "unit": None, "range": "NEGATIVE"},
                "rate": 0.4,
                "result": {"shapes": {"word": {"rate": 1.0, "words": ["NEGATIVE"]}}},
            },
        ],
    }


@pytest.mark.parametrize("other_first", [True, False])
def test_with_two_flag_rules_the_catalog_follows_the_one_more_rows_agree_with(other_first: bool) -> None:
    # "value" places the flag in all 14 rows. "other" repeats it in 10 rows and holds "NA" in 4,
    # where no call can be made: a second rule, with 10 agreeing rows against 14.
    values = ["5", "20", "30", "45", "50", "25", "35"]
    rows = []
    for n, value in enumerate(values * 2):
        row = {"value": value, "other": value if n % 7 < 5 else "NA", "range": "10 - 40", "flag": not 10 <= float(value) <= 40, "biomarker": "ALT"}
        rows.append({name: row[name] for name in (["other", "value"] if other_first else ["value", "other"]) + ["range", "flag", "biomarker"]})
    root = infer_schema(rows)["root"]
    assert [(rule["value"], rule["rows"]) for rule in root["out_of_range"]] == ([("other", 10), ("value", 14)] if other_first else [("value", 14), ("other", 10)])
    assert root["catalog"]["rule"] == RULE
    assert root["catalog"]["fields"] == ["other", "range", "biomarker"]


def test_a_combination_in_one_sample_only_gives_no_catalog() -> None:
    rows = [_row("Rare", "333", "mg/dL", "1 - 2", "1.5", False), _row("Rare", "333", "mg/dL", "1 - 2", "1.7", False)]
    assert infer_catalog(rows, [4, 4], RULE) is None


def test_one_catalog_field_alone_is_not_a_catalog() -> None:
    rows = [{"biomarker": "ALT", "value": "27.5", "range": None, "flag": False}, {"biomarker": "ALT", "value": "28.5", "range": None, "flag": False}]
    assert infer_catalog(rows, [0, 1], RULE) is None


def _visit(patient: str, package: str = "Annual Panel") -> dict[str, Any]:
    return {"name": "Visit", "patient": {"name": patient}, "orderedBy": {"name": "Dr Real"}, "packages": [{"name": package}], "lab": {"name": "quest"}}


def test_a_name_every_sample_holds_under_an_object_that_names_no_person_is_a_catalog_value() -> None:
    assert catalog_name_paths([_visit("Jo Real"), _visit("Al Other")]) == frozenset({"$.packages[].name", "$.lab.name"})


def test_a_name_stays_personal_under_a_person_at_the_top_when_samples_differ_or_with_one_sample() -> None:
    # The same patient and the same ordering physician in both samples: still people.
    assert catalog_name_paths([_visit("Jo Real"), _visit("Jo Real")]) == frozenset({"$.packages[].name", "$.lab.name"})
    assert catalog_name_paths([_visit("Jo Real", "Annual Panel"), _visit("Al Other", "Heart Panel")]) == frozenset({"$.lab.name"})
    assert catalog_name_paths([_visit("Jo Real")]) == frozenset()


def test_inference_keeps_a_catalog_name_as_written_and_no_person_name() -> None:
    schema = infer_schema([_visit("Jo Real"), _visit("Al Other")])
    fields = schema["root"]["fields"]
    assert fields["packages"]["items"]["fields"]["name"]["enum"] == ["Annual Panel"]
    assert fields["patient"]["fields"]["name"]["pii"] is True
    assert fields["orderedBy"]["fields"]["name"]["pii"] is True
    assert "Jo Real" not in json.dumps(schema) and "Dr Real" not in json.dumps(schema)
    assert {package["name"] for document in generate_documents(schema, 5, seed=1) for package in document["packages"]} == {"Annual Panel"}


def test_a_catalog_name_on_a_result_is_a_catalog_field() -> None:
    rows = [{"name": "ALT", "value": value, "range": "10 - 40", "flag": not 10 <= float(value) <= 40} for value in ("5", "20", "30", "45", "50", "25")]
    root = infer_schema([{"results": rows}, {"results": rows}])["root"]
    assert root["fields"]["results"]["items"]["catalog"]["fields"] == ["name", "range"]


def test_a_document_field_has_one_value_per_sample_each_value_in_two_or_more() -> None:
    documents = [
        {"status": "A", "sex": "male", "fasting": True, "lab": "quest", "fname": "Jo", "drawn": "2026-07-15", "tags": ["x", "y"]},
        {"status": "A", "sex": "female", "fasting": False, "lab": "quest", "fname": "Al", "drawn": "2026-07-16", "tags": ["x", "y"]},
        {"status": "A", "sex": "male", "fasting": True, "lab": "quest", "fname": "Jo", "drawn": "2026-07-15", "tags": ["x", "y"]},
        {"status": "B", "sex": "female", "fasting": False, "lab": "quest", "fname": "Al", "drawn": "2026-07-16", "tags": ["x", "y"]},
    ]
    # status: B is in one sample only. lab: one value. fname: personal. drawn: a date. tags: two values per sample.
    assert document_fields(documents, frozenset()) == {"$.fasting": [True, False, True, False], "$.sex": ["male", "female", "male", "female"]}


ALT_RANGE = {"male": "9 - 46", "female": "6 - 29"}
# (value, flag) against each range.
RESULTS = {"9 - 46": [("7", True), ("20", False), ("40", False)], "6 - 29": [("7", False), ("20", False), ("40", True)], "65 - 99": [("60", True), ("80", False), ("120", True)]}


def member(sex: str, alt_range: Optional[str] = None) -> dict[str, Any]:
    """One member's results: ALT with the range of the member's sex (or the one given), and Glucose, whose range is the same for everyone."""
    tests = [("ALT", alt_range or ALT_RANGE[sex]), ("Glucose", "65 - 99")]
    rows = [{"test": name, "range": range_text, "value": value, "flag": flag} for name, range_text in tests for value, flag in RESULTS[range_text]]
    return {"patient": {"sex": sex, "fname": "Jo"}, "results": rows}


def test_a_catalog_field_that_co_varies_with_a_document_field_is_drawn_given_it() -> None:
    catalog = infer_schema([member("male"), member("female"), member("male"), member("female")])["root"]["fields"]["results"]["items"]["catalog"]
    assert catalog["given"] == ["$.patient.sex"]
    assert [(e["values"], e["seen_with"]) for e in catalog["entries"]] == [
        ({"test": "ALT", "range": "9 - 46"}, {"$.patient.sex": [["male", 1.0]]}),
        ({"test": "Glucose", "range": "65 - 99"}, {"$.patient.sex": [["female", 0.5], ["male", 0.5]]}),
        ({"test": "ALT", "range": "6 - 29"}, {"$.patient.sex": [["female", 1.0]]}),
    ]


def test_a_combination_one_value_holds_by_chance_is_not_a_co_variation() -> None:
    # Every member has ALT 9 - 46; only the two male members also have a "Rare" test. No
    # combination differs from another in one field, so nothing is drawn given sex.
    documents = [member(sex, "9 - 46") for sex in ("male", "female", "male", "female")]
    for document in documents[::2]:
        document["results"].append({"test": "Rare", "range": "1 - 2", "value": "1.5", "flag": False})
    catalog = infer_schema(documents)["root"]["fields"]["results"]["items"]["catalog"]
    assert "given" not in catalog and all("seen_with" not in entry for entry in catalog["entries"])


def test_with_one_sample_of_a_value_the_co_variation_is_not_learned() -> None:
    # The stated limit: the one female member's ALT range is in one sample only, so it is not
    # kept, and with no second combination to differ from, sex is not given.
    catalog = infer_schema([member("male"), member("female"), member("male")])["root"]["fields"]["results"]["items"]["catalog"]
    assert "given" not in catalog
    assert [e["values"] for e in catalog["entries"]] == [{"test": "ALT", "range": "9 - 46"}, {"test": "Glucose", "range": "65 - 99"}]


def test_dates_move_back_by_whole_weeks_past_the_sample_window() -> None:
    root: dict[str, Any] = {
        "type": "object",
        "fields": {
            "drawn": {"type": "string", "format": "datetime", "min": "2026-07-08", "max": "2026-07-08"},
            "items": {"type": "array", "items": {"type": "string", "format": "date", "min": "2026-07-10", "max": "2026-07-15"}},
            "note": {"type": "string", "format": "text"},
        },
    }
    move_dates_back(root)
    assert root["fields"]["drawn"] == {"type": "string", "format": "datetime", "min": "2026-06-24", "max": "2026-06-24"}
    assert root["fields"]["items"]["items"] == {"type": "string", "format": "date", "min": "2026-06-26", "max": "2026-07-01"}
    assert root["fields"]["note"] == {"type": "string", "format": "text"}


def test_a_window_of_exactly_one_week_moves_back_two() -> None:
    root = {"type": "string", "format": "date", "min": "2026-07-01", "max": "2026-07-08"}
    move_dates_back(root)
    assert (root["min"], root["max"]) == ("2026-06-17", "2026-06-24")
