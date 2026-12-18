"""Range parser tests. Every format here appeared in an actual lab-results feed."""

from __future__ import annotations

import math

import pytest
from hypothesis import given
from hypothesis import strategies as st

from oracles.ranges import Range, RangeKind, RangeParseError, parse_interval, parse_range, spelling_of

INF = math.inf


@pytest.mark.parametrize(
    "text,low,high,lo_inc,hi_inc,unit",
    [
        ("3 - 90", 3, 90, True, True, None),
        ("3-90", 3, 90, True, True, None),
        ("4.6 - 20.6 mcg/dL", 4.6, 20.6, True, True, "mcg/dL"),
        ("55 - 335 % by wt", 55, 335, True, True, "% by wt"),
        ("<20", -INF, 20, True, False, None),
        ("< 14", -INF, 14, True, False, None),
        ("<= 5", -INF, 5, True, True, None),
        ("<=5", -INF, 5, True, True, None),
        ("> 59", 59, INF, False, True, None),
        (">= 40", 40, INF, True, True, None),
        ("> OR = 40 mg/dL", 40, INF, True, True, "mg/dL"),
        ("< OR = 99 mg/dL", -INF, 99, True, True, "mg/dL"),
        ("< 1138 nmol/L", -INF, 1138, True, False, "nmol/L"),
    ],
)
def test_numeric_formats(text: str, low: float, high: float, lo_inc: bool, hi_inc: bool, unit: str | None) -> None:
    r = parse_range(text)
    assert r.kind is RangeKind.NUMERIC
    assert (r.low, r.high, r.unit) == (low, high, unit)
    if low != -INF:
        assert r.low_inclusive is lo_inc
    if high != INF:
        assert r.high_inclusive is hi_inc


@pytest.mark.parametrize("text", ["NEGATIVE", "negative", "NONE SEEN", "Not Detected", "NON-REACTIVE"])
def test_qualitative_formats(text: str) -> None:
    r = parse_range(text)
    assert r.kind is RangeKind.QUALITATIVE
    assert r.expected_text == text.upper()


@pytest.mark.parametrize(
    "text,expected",
    [
        # Quest's mark on a calculated result, from the replay fixture's globulin, A/G ratio, non-HDL and PSA rows.
        ("3.2 - 6.3 g/dL (calc)", Range(RangeKind.NUMERIC, low=3.2, high=6.3, unit="g/dL")),
        ("2.0 - 5.0 (calc)", Range(RangeKind.NUMERIC, low=2.0, high=5.0)),
        ("< 76 mg/dL (calc)", Range(RangeKind.NUMERIC, high=76, high_inclusive=False, unit="mg/dL")),
        ("> 39 % (calc)", Range(RangeKind.NUMERIC, low=39, low_inclusive=False, unit="%")),
        ("<= 7.3 (CALC)", Range(RangeKind.NUMERIC, high=7.3)),
        # The Z score's upper bound, with its sign printed apart from its digits.
        ("-3.7 - + 3.7 SD", Range(RangeKind.NUMERIC, low=-3.7, high=3.7, unit="SD")),
        ("- 2 - 2", Range(RangeKind.NUMERIC, low=-2, high=2)),
        ("< - 1", Range(RangeKind.NUMERIC, high=-1, high_inclusive=False)),
        ("[- 5, + 5]", Range(RangeKind.NUMERIC, low=-5, high=5)),
        # Quest's expected urine color, urine appearance and LDL pattern.
        ("YELLOW", Range(RangeKind.QUALITATIVE, expected_text="YELLOW")),
        ("Clear", Range(RangeKind.QUALITATIVE, expected_text="CLEAR")),
        ("A", Range(RangeKind.QUALITATIVE, expected_text="A")),
    ],
)
def test_quest_forms_from_functions_member_data(text: str, expected: Range) -> None:
    # Until 2026-12-12 every one of these was refused, and 58 of the replay fixture's 688 results went unjudged for it.
    assert parse_range(text) == expected


@pytest.mark.parametrize("text", ["(calc)", "65 - 99 (calc) mg/dL", "65 - 99 (calc) (calc)", "- - 2 - 2", "+ - 2 - 2", "YELLOW CLEAR", "AMBER"])
def test_the_quest_forms_are_read_only_where_quest_prints_them(text: str) -> None:
    with pytest.raises(RangeParseError):
        parse_range(text)


def test_numeric_cutoff_with_label() -> None:
    r = parse_range("<1.0 NEGATIVE")
    assert r.kind is RangeKind.NUMERIC
    assert r.high == 1.0 and r.high_inclusive is False
    assert r.expected_text == "NEGATIVE"


@pytest.mark.parametrize("text,high,hi_inc", [("1:40", 40, True), ("<1:40", 40, False), ("<=1:10", 10, True)])
def test_titers(text: str, high: float, hi_inc: bool) -> None:
    r = parse_range(text)
    assert r.kind is RangeKind.TITER
    assert r.high == high and r.high_inclusive is hi_inc


@pytest.mark.parametrize("text", [None, "", "   "])
def test_missing_range_is_none_not_normal(text: str | None) -> None:
    assert parse_range(text).kind is RangeKind.NONE


@pytest.mark.parametrize(
    "text,low,high,lo_inc,hi_inc",
    [
        ("(,20)", -INF, 20, False, False),
        ("(,1]", -INF, 1, False, True),
        ("[5,17]", 5, 17, True, True),
        ("[200,]", 200, INF, True, False),
        ("(.25,]", 0.25, INF, False, False),
        ("[0,1)", 0, 1, True, False),
        ("[100,200)", 100, 200, True, False),
    ],
)
def test_interval_notation(text: str, low: float, high: float, lo_inc: bool, hi_inc: bool) -> None:
    r = parse_interval(text)
    assert (r.low, r.high, r.low_inclusive, r.high_inclusive) == (low, high, lo_inc, hi_inc)
    assert parse_range(text) == r


def test_open_vs_closed_cutoff_changes_the_boundary_value() -> None:
    # The same family of antibody tests used both "(,1)" and "(,1]" for one cutoff.
    assert parse_interval("(,1)").contains(1.0) is False
    assert parse_interval("(,1]").contains(1.0) is True


@pytest.mark.parametrize("text", ["abc", "1 - ", "[,]", "(20,5)", "<<5", "5 to 10"])
def test_garbage_is_rejected(text: str) -> None:
    with pytest.raises((RangeParseError, ValueError)):
        parse_range(text)


def test_type_errors() -> None:
    with pytest.raises(TypeError):
        parse_range(42)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        parse_interval(None)  # type: ignore[arg-type]


def test_invalid_range_objects() -> None:
    with pytest.raises(ValueError):
        Range(RangeKind.NUMERIC, low=10, high=5)
    with pytest.raises(ValueError):
        Range(RangeKind.QUALITATIVE)
    with pytest.raises(TypeError):
        Range(RangeKind.NONE).contains(1.0)


finite = st.floats(min_value=-1e6, max_value=1e6, allow_nan=False, allow_infinity=False)


@given(a=finite, b=finite)
def test_between_round_trip(a: float, b: float) -> None:
    lo, hi = sorted((round(a, 3), round(b, 3)))
    r = parse_range(f"{lo!r} - {hi!r}") if lo >= 0 else parse_interval(f"[{lo!r},{hi!r}]")
    assert r.contains(lo) and r.contains(hi)
    assert r.low == lo and r.high == hi


@given(cut=st.floats(min_value=0, max_value=1e5, allow_nan=False), delta=st.floats(min_value=1e-3, max_value=1e3))
def test_strict_upper_bound_excludes_cutoff(cut: float, delta: float) -> None:
    cut = round(cut, 3)
    r = parse_range(f"<{cut!r}")
    assert not r.contains(cut)
    assert r.contains(cut - delta)


# Regression: scientific notation in a bound failed to parse.
@pytest.mark.parametrize("text,high", [("0 - 1e+06", 1e6), ("<2.5E3", 2500.0)])
def test_scientific_notation_bounds(text: str, high: float) -> None:
    assert parse_range(text).high == high


# ---------------------------------------------------------------------------
# The rule change after the review of 2026-12-07. Each expected value was typed by hand.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,spelled",
    [
        ("NEGATIVE", "NEGATIVE"),
        ("Negative.", "NEGATIVE"),
        ("Non Reactive", "NONREACTIVE"),
        ("NON-REACTIVE", "NONREACTIVE"),
        ("non - reactive .", "NONREACTIVE"),
        ("NONE SEEN", "NONESEEN"),
        ("NEGATIVE..", "NEGATIVE."),
        ("A.B", "A.B"),
        ("", ""),
    ],
)
def test_spelling_ignores_case_spaces_hyphens_and_one_trailing_period(text: str, spelled: str) -> None:
    # rule: BR-RANGE-005
    assert spelling_of(text) == spelled


@pytest.mark.parametrize(
    "text,expected_text",
    [("Non Reactive", "NON REACTIVE"), ("Negative.", "NEGATIVE."), ("NONE-SEEN", "NONE-SEEN"), ("not  detected", "NOT DETECTED"), ("ABSENT.", "ABSENT.")],
)
def test_an_expected_word_in_another_spelling_is_a_qualitative_range(text: str, expected_text: str) -> None:
    # rule: BR-RANGE-005. The text is kept as printed, in capitals.
    assert parse_range(text) == Range(RangeKind.QUALITATIVE, expected_text=expected_text)


@pytest.mark.parametrize(
    "text",
    [
        "65 - 99 OR HIGHER",
        "65 - 99 or higher.",
        "< 20 or more",
        "> 3 x upper limit",
        "65 - 99 and above",
        "< 5 if fasting",
        "< 20 mg/dL or less",
        "> 40 mg/dL to max",
        "65 - 99 normal range",
        "0 - 5 below:",
        "> 60 than lower",
        "< 5 mg limits",
        "< 5 over",
        "< 5 under",
        "< 5 greater",
        "< 5 not established",
        "< 5 X",
        "65 - 99 OR", "65 - 99 and", "65 - 99 TO", "65 - 99 x", "65 - 99 IF", "65 - 99 than", "65 - 99 ABOVE", "65 - 99 below", "65 - 99 HIGHER", "65 - 99 lower", "65 - 99 MORE",
        "65 - 99 less", "65 - 99 UPPER", "65 - 99 limit", "65 - 99 LIMITS", "65 - 99 normal values", "65 - 99 RANGE", "65 - 99 over", "65 - 99 UNDER", "65 - 99 greater", "65 - 99 NOT",
    ],
)
def test_words_after_a_range_that_are_not_a_unit_are_refused(text: str) -> None:
    # rule: BR-RANGE-007. Before 2026-12-07, "65 - 99 OR HIGHER" was read as 65 to 99 with the unit "OR HIGHER".
    with pytest.raises(RangeParseError, match="words after the range are not a unit"):
        parse_range(text)


@pytest.mark.parametrize(
    "text,unit",
    [
        ("65 - 99 mg/dL", "mg/dL"),
        ("55 - 335 % by wt", "% by wt"),
        ("3 - 8 /HPF", "/HPF"),
        ("< 5 x10E3/uL", "x10E3/uL"),
        ("3 - 5 mL/min/1.73m2", "mL/min/1.73m2"),
        ("< 5 ORG/mL", "ORG/mL"),
        ("< 5 torr", "torr"),
        ("< 5 mg.", "mg."),
    ],
)
def test_a_unit_is_still_read(text: str, unit: str) -> None:
    assert parse_range(text).unit == unit


@pytest.mark.parametrize("text", ["<1.0 NEGATIVE NEGATIVE", "<1.0 NEGATIVE NORMAL", "<1.0 NORMAL negative", "[5,17] NONE SEEN Not Detected", "<1" + " NEGATIVE" * 5000,
                                  "<1 normal NEGATIVE", "<1 negative negative", "<1 Not Detected NEGATIVE"])
def test_a_second_expected_word_after_a_range_is_refused(text: str) -> None:
    # rule: BR-RANGE-007. Before 2026-12-07 the last word was taken, and 5,000 of them ended in RecursionError.
    with pytest.raises(RangeParseError, match="more than one expected word after the range"):
        parse_range(text)


def test_one_expected_word_after_a_range_is_still_read() -> None:
    got = parse_range("<1.0 NEGATIVE")
    assert (got.kind, got.high, got.high_inclusive, got.expected_text) == (RangeKind.NUMERIC, 1.0, False, "NEGATIVE")


@pytest.mark.parametrize("text", ["0 - 1e13", "-1e13 - 5", "< 1e401", ">= 1000000000001", "[5,1e13]", "(-1e13,]", "<1:1000000000001", "1:9999999999999"])
def test_a_bound_above_1e12_is_refused(text: str) -> None:
    # rule: BR-RANGE-008
    with pytest.raises(RangeParseError, match="a bound above 1e\\+12 is not a lab range"):
        parse_range(text)


@pytest.mark.parametrize("text,high", [("0 - 1e12", 1e12), ("< 1000000000000", 1e12), ("[5,1e12]", 1e12), ("<1:1000000000000", 1e12)])
def test_a_bound_of_1e12_is_read(text: str, high: float) -> None:
    assert parse_range(text).high == high
