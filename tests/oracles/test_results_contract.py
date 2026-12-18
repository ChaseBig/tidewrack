"""Result parser contract: stored values, immutability, error text and open-ended range edges.

Each test here kills mutants that survived the nightly mutation run on oracles/results.py.
"""

from __future__ import annotations

import dataclasses
import math
from typing import Any

import pytest

from oracles.ranges import parse_range
from oracles.results import Censor, Result, ResultParseError, classify, parse_result
from oracles.results import Classification as C

INF = math.inf


def test_enum_values_are_stable() -> None:
    # Reports and fixtures store these strings.
    assert {c.name: c.value for c in Censor} == {
        "NONE": "none",
        "BELOW": "below",
        "BELOW_OR_EQUAL": "le",
        "ABOVE": "above",
        "ABOVE_OR_EQUAL": "ge",
    }
    assert {c.name: c.value for c in C} == {
        "IN_RANGE": "in_range",
        "ABOVE": "above",
        "BELOW": "below",
        "QUALITATIVE_MATCH": "qualitative_match",
        "QUALITATIVE_MISMATCH": "qualitative_mismatch",
        "NO_RANGE": "no_range",
        "INDETERMINATE": "indeterminate",
    }


def test_result_is_immutable() -> None:
    r = parse_result("15")
    with pytest.raises(dataclasses.FrozenInstanceError):
        r.value = 16  # type: ignore[misc]


@pytest.mark.parametrize(
    "censor,interval",
    [
        (Censor.NONE, (5.0, 5.0, True, True)),
        (Censor.BELOW, (-INF, 5.0, False, False)),
        (Censor.BELOW_OR_EQUAL, (-INF, 5.0, False, True)),
        (Censor.ABOVE, (5.0, INF, False, False)),
        (Censor.ABOVE_OR_EQUAL, (5.0, INF, True, False)),
    ],
)
def test_interval_of_each_censor(censor: Censor, interval: tuple[float, float, bool, bool]) -> None:
    assert Result(value=5.0, censor=censor).interval == interval


@pytest.mark.parametrize(
    "call,error,message",
    [
        (lambda: Result(), ValueError,
         "a result is either numeric (value) or qualitative (text), not both or neither"),
        (lambda: Result(value=INF), ValueError, "result value must be finite"),
        (lambda: Result(text="NEG").interval, TypeError, "qualitative results have no numeric interval"),
        (lambda: parse_result(5), TypeError, "result must be a str, got int"),
        (lambda: parse_result("   "), ResultParseError, "empty result"),
        (lambda: parse_result("??"), ResultParseError, "unrecognized result format: '??'"),
    ],
)
def test_errors_say_why(call: Any, error: type[Exception], message: str) -> None:
    with pytest.raises(error) as e:
        call()
    assert str(e.value) == message


def test_repeated_spaces_collapse_before_matching() -> None:
    assert parse_result("NONE   SEEN").text == "NONE SEEN"


@pytest.mark.parametrize(
    "display,range_text,expected",
    [
        # Interval notation leaves an open end exclusive; a censored value reaching it still fits.
        ("<5", "(,20)", C.IN_RANGE),
        ("<=5", "(,20)", C.IN_RANGE),
        ("<=5", "<20", C.IN_RANGE),
        (">300", "[100,)", C.IN_RANGE),
        (">=300", "[100,)", C.IN_RANGE),
        ("300+", "[100,)", C.IN_RANGE),
        # The true value may sit on an excluded bound, so no call either way.
        ("<=20", "<20", C.INDETERMINATE),
        ("<=15", "(,15)", C.INDETERMINATE),
        (">=15", "(15,)", C.INDETERMINATE),
    ],
)
def test_censored_values_at_open_ended_bounds(display: str, range_text: str, expected: C) -> None:
    assert classify(parse_result(display), parse_range(range_text)) is expected


@pytest.mark.parametrize("label", ["NEG", "NOT DETECTED", "NON-REACTIVE", "NONREACTIVE"])
def test_every_negative_label_matches_negative(label: str) -> None:
    assert classify(parse_result(label), parse_range("NEGATIVE")) is C.QUALITATIVE_MATCH
