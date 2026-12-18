"""Range parser contract: stored values, immutability, error text and the less common formats.

Each test here kills mutants that survived the nightly mutation run on oracles/ranges.py.
"""

from __future__ import annotations

import dataclasses
import math
from typing import Any

import pytest

from oracles.ranges import Range, RangeKind, RangeParseError, _from_operator, parse_interval, parse_range


def test_kind_values_are_stable() -> None:
    # Reports and fixtures store these strings.
    assert {k.name: k.value for k in RangeKind} == {
        "NUMERIC": "numeric",
        "QUALITATIVE": "qualitative",
        "TITER": "titer",
        "NONE": "none",
    }


def test_range_is_immutable() -> None:
    r = parse_range("3-90")
    with pytest.raises(dataclasses.FrozenInstanceError):
        r.low = 0  # type: ignore[misc]


def test_defaults_have_no_unit_or_expected_text() -> None:
    r = Range(RangeKind.NONE)
    assert r.unit is None
    assert r.expected_text is None


@pytest.mark.parametrize("low,high", [(math.nan, 5.0), (0.0, math.nan)])
def test_either_nan_bound_is_rejected(low: float, high: float) -> None:
    with pytest.raises(ValueError) as e:
        Range(RangeKind.NUMERIC, low=low, high=high)
    assert str(e.value) == "range bounds must not be NaN"


@pytest.mark.parametrize(
    "kwargs,message",
    [
        ({"kind": RangeKind.NUMERIC, "low": 5.0, "high": 1.0}, "low bound 5.0 is above high bound 1.0"),
        ({"kind": RangeKind.NUMERIC, "low": 5.0, "high": 5.0, "high_inclusive": False},
         "a single-point range must be closed on both ends"),
        ({"kind": RangeKind.NUMERIC, "low": 5.0, "high": 5.0, "low_inclusive": False},
         "a single-point range must be closed on both ends"),
        ({"kind": RangeKind.QUALITATIVE}, "a qualitative range needs expected_text"),
    ],
)
def test_invalid_ranges_say_why(kwargs: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError) as e:
        Range(**kwargs)
    assert str(e.value) == message


def test_contains_refuses_a_non_numeric_range() -> None:
    with pytest.raises(TypeError) as e:
        Range(RangeKind.NONE).contains(1.0)
    assert str(e.value) == "contains() needs a numeric range, not none"


def test_exclusive_low_bound_excludes_the_bound() -> None:
    r = Range(RangeKind.NUMERIC, low=5.0, low_inclusive=False)
    assert not r.contains(5.0)
    assert r.contains(5.0001)


@pytest.mark.parametrize(
    "call,error,message",
    [
        (lambda: _from_operator("=", 1.0, None), RangeParseError, "unknown operator '='"),
        (lambda: parse_interval(5), TypeError, "interval must be a str, got int"),  # type: ignore[arg-type]
        (lambda: parse_interval("5,6"), RangeParseError, "not interval notation: '5,6'"),
        (lambda: parse_interval("(,)"), RangeParseError, "interval has no bounds: '(,)'"),
        # Interval text before an expected word: the refusal quotes the text the lab sent, not the interval read from it.
        (lambda: parse_range("[5,x] NEGATIVE"), RangeParseError, "not interval notation: '[5,x] NEGATIVE'"),
        (lambda: parse_range("(,) NEGATIVE"), RangeParseError, "interval has no bounds: '(,) NEGATIVE'"),
        (lambda: parse_range("[5,2e12] NEGATIVE"), RangeParseError, "a bound above 1e+12 is not a lab range: '[5,2e12] NEGATIVE'"),
        (lambda: parse_range(5), TypeError, "range must be a str or None, got int"),  # type: ignore[arg-type]
        # Starts with a letter, so it must not be read as interval notation.
        (lambda: parse_range("XYZ"), RangeParseError, "unrecognized range format: 'XYZ'"),
    ],
)
def test_parse_errors_say_why(call: Any, error: type[Exception], message: str) -> None:
    with pytest.raises(error) as e:
        call()
    assert str(e.value) == message


@pytest.mark.parametrize("word", ["NONREACTIVE", "ABSENT", "NORMAL"])
def test_every_qualitative_word_parses(word: str) -> None:
    r = parse_range(word)
    assert r.kind is RangeKind.QUALITATIVE
    assert r.expected_text == word


def test_repeated_spaces_collapse_before_matching() -> None:
    assert parse_range("NONE   SEEN").expected_text == "NONE SEEN"


@pytest.mark.parametrize(
    "text,low,high,low_inc,high_inc",
    [
        ("=< 5", -math.inf, 5.0, True, True),
        ("=> 5", 5.0, math.inf, True, True),
        ("< OR = 5", -math.inf, 5.0, True, True),
        ("> or = 5", 5.0, math.inf, True, True),
    ],
)
def test_reversed_and_spelled_out_or_equal_operators(
    text: str, low: float, high: float, low_inc: bool, high_inc: bool
) -> None:
    r = parse_range(text)
    assert (r.low, r.high, r.low_inclusive, r.high_inclusive) == (low, high, low_inc, high_inc)


@pytest.mark.parametrize(
    "text,message",
    [
        ("<= OR = 5", "\"OR =\" after '<=', which has its own \"=\": '<= OR = 5'"),
        (">= OR = 40 mg/dL", "\"OR =\" after '>=', which has its own \"=\": '>= OR = 40 mg/dL'"),
        ("=< OR = 5", "\"OR =\" after '=<', which has its own \"=\": '=< OR = 5'"),
        ("=>or=5", "\"OR =\" after '=>', which has its own \"=\": '=>or=5'"),
        # The refusal quotes the text the lab sent, not the cutoff read before its expected word.
        ("<= OR = 5 NEGATIVE", "\"OR =\" after '<=', which has its own \"=\": '<= OR = 5 NEGATIVE'"),
    ],
)
def test_or_equal_after_an_operator_with_its_own_equals_sign_is_refused(text: str, message: str) -> None:
    with pytest.raises(RangeParseError) as refused:
        parse_range(text)
    assert str(refused.value) == message


def test_or_equal_keeps_its_unit() -> None:
    r = parse_range("> OR = 40 mg/dL")
    assert (r.low, r.low_inclusive, r.unit) == (40.0, True, "mg/dL")


def test_cutoff_with_label_takes_only_the_cutoff_as_numeric() -> None:
    r = parse_range("<5 NEGATIVE")
    assert (r.kind, r.high, r.high_inclusive) == (RangeKind.NUMERIC, 5.0, False)
    assert r.unit is None
    assert r.expected_text == "NEGATIVE"
