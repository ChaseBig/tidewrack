"""Lab-shaped results: shapes inferred from samples, drawn at their rates, and flags that agree with value and range."""

from __future__ import annotations

import math
from collections import Counter
from typing import Any, Optional

import pytest

from datagen.check import conforms
from datagen.generate import SchemaError, apply_hints, generate_documents
from datagen.infer import infer_schema
from datagen.shapes import Interval, against_bound, decimals, infer_shapes, out_of_range, parse_range, parse_value, repeated_words, shape_of

INF = math.inf


@pytest.mark.parametrize(
    ("text", "shape"),
    [
        ("94", "number"),
        ("5.40", "number"),
        ("-2", "number"),
        ("<20", "censored"),
        ("<= 5", "censored"),
        ("> OR = 40 mg/dL", "censored"),
        ("9 - 46", "interval"),
        ("0.40-4.50", "interval"),
        ("NEGATIVE", "text"),
        ("1:40", "text"),
        ("", "text"),
    ],
)
def test_the_shape_of_a_value(text: str, shape: str) -> None:
    assert shape_of(text) == shape


def test_a_word_is_a_word_only_when_listed() -> None:
    assert shape_of("NEGATIVE", {"NEGATIVE"}) == "word"
    assert shape_of("POSITIVE", {"NEGATIVE"}) == "text"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("9 - 46", Interval(9.0, 46.0, True, True)),
        ("0.40-4.50", Interval(0.4, 4.5, True, True)),
        ("<20", Interval(-INF, 20.0, False, False)),
        ("<= 5", Interval(-INF, 5.0, False, True)),
        ("> 3", Interval(3.0, INF, False, False)),
        ("> OR = 40 mg/dL", Interval(40.0, INF, True, False)),
        ("< OR = 1.0", Interval(-INF, 1.0, False, True)),
        ("46 - 9", None),
        ("NEGATIVE", None),
        ("27.5", None),
        (None, None),
    ],
)
def test_parse_range(text: Any, expected: Optional[Interval]) -> None:
    assert parse_range(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("27.5", Interval(27.5, 27.5, True, True)),
        ("<0.61", Interval(-INF, 0.61, False, False)),
        (">=40", Interval(40.0, INF, True, False)),
        ("> OR = 40 mg/dL", None),
        ("9 - 46", None),
        ("NEGATIVE", None),
        (None, None),
    ],
)
def test_parse_value(text: Any, expected: Optional[Interval]) -> None:
    assert parse_value(text) == expected


@pytest.mark.parametrize(
    ("value", "range_text", "expected"),
    [
        ("27.5", "9 - 46", False),
        ("9", "9 - 46", False),
        ("46", "9 - 46", False),
        ("46.92", "9 - 46", True),
        ("8.99", "9 - 46", True),
        ("20", "<20", True),
        ("19.9", "<20", False),
        ("5", "<= 5", False),
        ("40", "> OR = 40 mg/dL", False),
        ("39.9", "> OR = 40 mg/dL", True),
        ("<5", "9 - 46", True),
        ("<9", "9 - 46", True),
        ("<=9", "9 - 46", None),
        (">46", "9 - 46", True),
        (">=46", "9 - 46", None),
        ("<0.5", "< 1.0", False),
        ("<1.0", "< 1.0", False),
        ("<=1.0", "< 1.0", None),
        ("<30.6", "30 - 100", None),
        ("NEGATIVE", "9 - 46", None),
        ("27.5", "NEGATIVE", None),
        ("27.5", None, None),
        ("NEGATIVE", "NEGATIVE", False),
        ("POSITIVE", "NEGATIVE", True),
        ("NONE SEEN", "NONE SEEN", False),
        ("NEGATIVE", None, None),
    ],
)
def test_out_of_range(value: str, range_text: Optional[str], expected: Optional[bool]) -> None:
    assert out_of_range(value, range_text) is expected


@pytest.mark.parametrize(
    ("value", "range_text", "expected"),
    [
        (">45.08", "9 - 46", {"operator": ">", "unit": "", "decimals": 2, "bound": "high", "ratio": 0.98}),
        ("<9.18", "9 - 46", {"operator": "<", "unit": "", "decimals": 2, "bound": "low", "ratio": 1.02}),
        (">138", "9 - 46", {"operator": ">", "unit": "", "decimals": 0, "bound": "high", "ratio": 3.0}),
        ("<90", "< 90", {"operator": "<", "unit": "", "decimals": 0, "bound": "high", "ratio": 1.0}),
        ("> OR = 20 mg/dL", "> OR = 40 mg/dL", {"operator": "> OR = ", "unit": " mg/dL", "decimals": 0, "bound": "low", "ratio": 0.5}),
        ("27.5", "9 - 46", None),
        ("<5", "NEGATIVE", None),
        ("<0.2", "0 - 9", None),
        ("<0", "1 - 9", None),
    ],
)
def test_against_bound_places_a_censored_value_by_its_nearest_bound(value: str, range_text: str, expected: Optional[dict[str, Any]]) -> None:
    assert against_bound(value, range_text) == expected


@pytest.mark.parametrize(("number", "places"), [("5.40", 2), ("94", 0), ("0.945", 3)])
def test_decimals_counts_the_digits_after_the_point(number: str, places: int) -> None:
    assert decimals(number) == places


def test_repeated_words_are_words_seen_twice() -> None:
    assert repeated_words(["NEGATIVE", "NEGATIVE", "POSITIVE", "NONE SEEN", "NONE SEEN", "12", "12", "<5", "<5"]) == {"NEGATIVE", "NONE SEEN"}


def test_infer_shapes_records_each_shape_with_its_rate() -> None:
    values = ["5.4", "94", "94", "<20", ">=40.5", "NEGATIVE", "NEGATIVE", "POSITIVE", "9 - 46", "odd"]
    assert infer_shapes(values) == {
        "censored": {"rate": 0.2, "min": 20.0, "max": 40.5, "decimals": [0, 1], "operators": ["<", ">="], "units": [""]},
        "interval": {"rate": 0.1, "min": 9.0, "max": 46.0, "decimals": [0], "separators": [" - "]},
        "number": {"rate": 0.3, "min": 5.4, "max": 94.0, "decimals": [0, 1]},
        "text": {"rate": 0.2, "min_length": 3, "max_length": 8},
        "word": {"rate": 0.2, "words": ["NEGATIVE"]},
    }


def test_a_unit_after_a_censored_number_is_kept_only_when_two_values_show_it() -> None:
    shapes = infer_shapes(["> OR = 40 mg/dL", "> OR = 50 mg/dL", "< 7 mmol/L"])
    assert shapes is not None and shapes["censored"]["units"] == [" mg/dL"]
    once = infer_shapes(["< 7 mmol/L"])
    assert once is not None and once["censored"]["units"] == [""]


def test_an_answer_with_a_hyphen_or_two_spaces_is_a_word_and_two_spacings_of_one_word_count_as_that_word_twice() -> None:
    shapes = infer_shapes(["12.5", "NON-REACTIVE", "NON-REACTIVE", "Repeatedly  Reactive", " Repeatedly Reactive"])
    assert shapes == {"number": {"rate": 0.2, "min": 12.5, "max": 12.5, "decimals": [1]}, "word": {"rate": 0.8, "words": ["NON-REACTIVE", "Repeatedly Reactive"]}}


def test_a_word_compared_with_its_range_is_read_single_spaced() -> None:
    assert (out_of_range("NOT  DETECTED", "NOT DETECTED"), out_of_range("NOT DETECTED ", " NOT  DETECTED"), out_of_range("DETECTED", "NOT  DETECTED")) == (False, False, True)


def test_free_text_without_numbers_has_no_shapes() -> None:
    assert infer_shapes(["see note", "see note", "call the lab"]) is None


# The seeded members' results: 1035 rows, 925 with a testResult (110 pending). Counted by shape for a member with every
# seeded result: 125 numbers, 57 censored numbers and 17 words, and 86 of the 199 flags are True (of the three answers
# seeded last, only REPEATEDLY  REACTIVE is flagged). The two members seeded with nothing held have fewer. Counted from
# tests/critical_cases.SEEDED_CASES with LDL and triglycerides (each a cutoff, a value censored above it and an in-range
# number with no unit): the male one lacks 19 numbers, 9 censored numbers and 9 words, 31 of them flagged; the female
# one, with no ferritin held, lacks 17, 7 and 9, 28 of them flagged.
SAMPLE_SHARES = {"number": 589 / 925, "censored": 269 / 925, "word": 67 / 925}
SAMPLE_FLAG_TRUE = 371 / 925
# Over 200 documents (about 28,000 results) one standard error of a share is under 0.003.
SHARE_TOLERANCE = 0.02


@pytest.fixture(scope="module")
def generated_results(seeded_samples: list[Any]) -> list[dict[str, Any]]:
    documents = generate_documents(infer_schema(seeded_samples), 200, seed=5, hints={"$[].status": {"type": "string", "enum": ["RESULTED", "REVIEWED"]}})
    return [row for d in documents for req in d for v in req["visits"] for row in v["biomarkerResults"]]


SAMPLE_WORDS = {"NEGATIVE", "POSITIVE", "NONE SEEN", "NOT DETECTED", "DETECTED", "Detected", "NON-REACTIVE", "REACTIVE", "REPEATEDLY REACTIVE",
                "Repeatedly Reactive", "EQUIVOCAL"}


def test_generated_results_take_each_shape_at_the_samples_rate(generated_results: list[dict[str, Any]]) -> None:
    texts = [r["testResult"] for r in generated_results if r["testResult"] is not None]
    counts = Counter(shape_of(t, SAMPLE_WORDS) for t in texts)
    assert set(counts) == set(SAMPLE_SHARES)
    for shape, share in SAMPLE_SHARES.items():
        assert abs(counts[shape] / len(texts) - share) <= SHARE_TOLERANCE, shape


def test_generated_words_are_the_sample_words_and_numbers_take_many_values(generated_results: list[dict[str, Any]]) -> None:
    texts = [r["testResult"] for r in generated_results if r["testResult"] is not None]
    assert {t for t in texts if shape_of(t, SAMPLE_WORDS) == "word"} == SAMPLE_WORDS
    assert {t for t in texts if shape_of(t, SAMPLE_WORDS) == "text"} == set()
    numbers = {r["testResult"] for r in generated_results if r["testResult"] and shape_of(r["testResult"]) == "number"}
    assert len(numbers) > 5_000


def test_every_generated_flag_agrees_with_its_value_and_range_but_the_samples_one_exception(generated_results: list[dict[str, Any]]) -> None:
    # The stored samples hold hepatitis C RNA "NEGATIVE" against "NOT DETECTED" unflagged for each of the five members: 5 rows
    # of the 795 where the call is certain, so the rule is kept with that exception, and every generated NEGATIVE there
    # carries the samples' False (5 of 5).
    certain = [(r, out_of_range(r["testResult"], r["questReferenceRange"])) for r in generated_results]
    checked = [(r, call) for r, call in certain if call is not None]
    assert len(checked) > 20_000
    disagreeing = {(r["biomarkerName"], r["testResult"], r["questReferenceRange"], r["testResultOutOfRange"]) for r, call in checked if call != r["testResultOutOfRange"]}
    assert disagreeing == {("Hepatitis C RNA", "NEGATIVE", "NOT DETECTED", False)}
    flags = [r["testResultOutOfRange"] for r in generated_results if r["testResultOutOfRange"] is not None]
    assert abs(sum(flags) / len(flags) - SAMPLE_FLAG_TRUE) <= SHARE_TOLERANCE


def _rows_against(range_text: str, low: float = 0.0, high: float = 1000.0, places: int = 1) -> list[dict[str, Any]]:
    node = {
        "type": "object",
        "fields": {
            "value": {"type": "string", "shapes": {"number": {"rate": 1.0, "min": low, "max": high, "decimals": [places]}}},
            "range": {"type": "string", "enum": [range_text]},
            "flag": {"type": "boolean", "true_rate": 0.5},
        },
        "out_of_range": [{"value": "value", "range": "range", "flag": "flag"}],
    }
    return generate_documents({"root": node}, 400, seed=1)


@pytest.mark.parametrize(
    ("range_text", "inside", "outside"),
    [
        # Samples from 0 to 1000, written with one decimal: draws from 0.0 to 1100.0.
        ("10 - 20", (10.0, 20.0), [(0.0, 9.9), (20.1, 1100.0)]),
        ("< 100", (0.0, 99.9), [(100.0, 1100.0)]),
        ("> OR = 40 mg/dL", (40.0, 1100.0), [(0.0, 39.9)]),
        ("0 - 9", (0.0, 9.0), [(9.1, 1100.0)]),
    ],
)
def test_a_drawn_number_sits_on_its_flags_side_of_the_range_within_its_samples_spread(range_text: str, inside: tuple[float, float], outside: list[tuple[float, float]]) -> None:
    rows = _rows_against(range_text)
    assert {r["flag"] for r in rows} == {True, False}
    for row in rows:
        value = float(row["value"])
        windows = outside if row["flag"] else [inside]
        assert any(low <= value <= high for low, high in windows), (row, windows)
    if len(outside) == 2:
        assert any(float(r["value"]) < 10 for r in rows) and any(float(r["value"]) > 20 for r in rows)


def test_a_number_stays_within_a_tenth_of_the_lowest_and_highest_its_samples_show() -> None:
    # HbA1c samples from 4.56 to 5.81: draws from 4.104 to 6.391, in two decimals 4.11 to 6.39.
    values = [float(r["value"]) for r in _rows_against("< 5.7", 4.56, 5.81, 2)]
    assert 4.11 <= min(values) < 4.30 and 6.20 < max(values) <= 6.39


def test_rounding_to_the_samples_decimals_never_leaves_the_spread() -> None:
    # hs-CRP samples from 0.8 to 1.02 in one decimal: 0.72 to 1.122 holds 0.8, 0.9, 1.0 and 1.1, never 0.7.
    assert {r["value"] for r in _rows_against("< 1.0", 0.8, 1.02, 1)} == {"0.8", "0.9", "1.0", "1.1"}


def test_a_flag_the_spread_cannot_reach_follows_the_value_drawn_in_the_spread() -> None:
    # Samples from 50 to 80 never reach the range 10 - 20: every value lies in 45.0 to 88.0 and is out of range.
    rows = _rows_against("10 - 20", 50.0, 80.0, 1)
    assert all(45.0 <= float(r["value"]) <= 88.0 and r["flag"] is True for r in rows)


def test_a_word_or_a_range_that_does_not_parse_leaves_the_flag_as_drawn() -> None:
    node = {
        "type": "object",
        "fields": {
            "value": {"type": "string", "enum": ["NEGATIVE", "12"]},
            "range": {"type": "string", "enum": ["9 - 46", "NEGATIVE"]},
            "flag": {"type": "boolean", "true_rate": 0.5},
        },
        "out_of_range": [{"value": "value", "range": "range", "flag": "flag"}],
    }
    rows = generate_documents({"root": node}, 400, seed=2)
    left = {(r["value"], r["range"], r["flag"]) for r in rows if r["value"] == "NEGATIVE" or r["range"] == "NEGATIVE"}
    assert {flag for _, _, flag in left} == {True, False}


@pytest.mark.parametrize("rules", [[{"value": "value", "range": "missing", "flag": "flag"}], "value", [3]])
def test_a_malformed_flag_rule_is_a_schema_error(rules: object) -> None:
    node = {"type": "object", "fields": {"value": {"type": "string"}, "flag": {"type": "boolean"}}, "out_of_range": rules}
    with pytest.raises(SchemaError, match="out_of_range at \\$ must list rules"):
        generate_documents({"root": node}, 1, seed=1)


def test_conforms_reports_a_shape_the_samples_never_show_and_a_flag_against_its_range() -> None:
    node = {
        "type": "object",
        "fields": {
            "value": {"type": "string", "shapes": {"number": {"rate": 1.0, "min": 1.0, "max": 9.0, "decimals": [0]}, "word": {"rate": 0.0, "words": ["NEGATIVE"]}}},
            "range": {"type": "string"},
            "flag": {"type": "boolean"},
        },
        "out_of_range": [{"value": "value", "range": "range", "flag": "flag"}],
    }
    assert conforms({"value": "5", "range": "1 - 9", "flag": False}, node) == []
    assert conforms({"value": "NEGATIVE", "range": "1 - 9", "flag": True}, node) == []
    assert conforms({"value": "<5", "range": "1 - 9", "flag": False}, node) == ["$.value: '<5' is a censored, a shape the samples never show"]
    assert conforms({"value": "POSITIVE", "range": "1 - 9", "flag": False}, node) == ["$.value: 'POSITIVE' is a text, a shape the samples never show"]
    assert conforms({"value": "12", "range": "1 - 9", "flag": False}, node) == ["$: flag is False while value is outside range"]
    assert conforms({"value": "5", "range": "1 - 9", "flag": True}, node) == ["$: flag is True while value is inside range"]


def test_no_generated_day_is_a_sample_day(seeded_samples: list[Any], generated_results: list[dict[str, Any]]) -> None:
    sample_days = {r["dateOfService"][:10] for sample in seeded_samples for req in sample for v in req["visits"] for r in v["biomarkerResults"]}
    generated_days = {r["dateOfService"][:10] for r in generated_results}
    assert sample_days == {"2026-07-15"}
    assert generated_days and generated_days.isdisjoint(sample_days)


def test_apply_hints_puts_each_hint_in_place_and_keeps_presence() -> None:
    root: dict[str, Any] = {
        "type": "object",
        "fields": {
            "status": {"type": "string", "format": "text", "presence": 0.5},
            "ids": {"type": "array", "items": {"type": "string", "format": "uuid", "presence": 1.0}},
            "parent": {"type": "string", "format": "uuid", "presence": 1.0},
        },
    }
    hints: dict[str, dict[str, Any]] = {"$.status": {"enum": ["final"]}, "$.ids[]": {"type": "string", "format": "uuid", "shared_within": "$"}, "$.parent": {"ref": "$.ids[]"}}
    assert apply_hints(root, hints)["fields"] == {
        "status": {"enum": ["final"], "presence": 0.5, "type": "string"},
        "ids": {"type": "array", "items": {"type": "string", "format": "uuid", "shared_within": "$", "presence": 1.0}},
        "parent": {"type": "string", "format": "uuid", "presence": 1.0, "ref": "$.ids[]"},
    }
    assert apply_hints(root, None) == root


def test_a_hint_that_is_not_an_object_is_a_schema_error() -> None:
    with pytest.raises(SchemaError, match="the hint for \\$.status must be an object, got str"):
        apply_hints({"type": "object", "fields": {"status": {"type": "string"}}}, {"$.status": "final"})  # type: ignore[dict-item]


def test_a_spread_one_written_number_wide_gives_that_number() -> None:
    # Samples all 5, in whole numbers: 4.5 to 5.5 holds only 5, which lies below 10 - 20, so every flag follows it.
    assert {(r["value"], r["flag"]) for r in _rows_against("10 - 20", 5.0, 5.0, 0)} == {("5", True)}


def test_a_spread_narrower_than_one_step_of_the_decimals_gives_its_middle() -> None:
    # Samples all 0.04, in whole numbers: 0.036 to 0.044 holds no whole number, so its middle, written 0.
    assert {r["value"] for r in _rows_against("10 - 20", 0.04, 0.04, 0)} == {"0"}
