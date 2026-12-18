"""Result classification tests, centered on censored values and missing ranges."""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from oracles.ranges import Range, RangeKind, parse_range
from oracles.results import Censor, Measure, Result, ResultParseError, classify, is_no_result_code, parse_result, place
from oracles.results import Classification as C


@pytest.mark.parametrize(
    "display,value,censor,text",
    [
        ("15", 15, Censor.NONE, None),
        ("450 H", 450, Censor.NONE, None),
        ("3.1 l", 3.1, Censor.NONE, None),
        ("450 HH", 450, Censor.NONE, None),
        ("2.0 Ll", 2.0, Censor.NONE, None),
        ("7.2 A", 7.2, Censor.NONE, None),
        ("450 *", 450, Censor.NONE, None),
        ("0.4", 0.4, Censor.NONE, None),
        ("<20", 20, Censor.BELOW, None),
        ("< 10", 10, Censor.BELOW, None),
        ("<1.0 NEG", 1.0, Censor.BELOW, None),
        ("<=5", 5, Censor.BELOW_OR_EQUAL, None),
        # Quest's spelling of an inclusive bound, read as its range form is.
        ("< OR = 0.5", 0.5, Censor.BELOW_OR_EQUAL, None),
        ("> OR = 400", 400, Censor.ABOVE_OR_EQUAL, None),
        (">or=40", 40, Censor.ABOVE_OR_EQUAL, None),
        (">300", 300, Censor.ABOVE, None),
        ("300+", 300, Censor.ABOVE_OR_EQUAL, None),
        ("NEGATIVE", None, Censor.NONE, "NEGATIVE"),
        ("none seen", None, Censor.NONE, "NONE SEEN"),
        ("RH(D) POSITIVE", None, Censor.NONE, "RH(D) POSITIVE"),
    ],
)
def test_parse_result(display: str, value: float | None, censor: Censor, text: str | None) -> None:
    r = parse_result(display)
    assert (r.value, r.censor, r.text) == (value, censor, text)


@pytest.mark.parametrize("display", ["", "  ", "<", "12..3", "@@", "- 5", "< - 5"])
def test_parse_result_rejects_garbage(display: str) -> None:
    with pytest.raises(ResultParseError):
        parse_result(display)


def test_result_must_be_one_kind() -> None:
    with pytest.raises(ValueError):
        Result()
    with pytest.raises(ValueError):
        Result(value=1.0, text="X")
    with pytest.raises(ValueError):
        Result(value=float("inf"))


# The bug a naive oracle has: stored 20 vs. "below 20" looks out of range.
def test_censored_value_at_strict_cutoff_is_in_range() -> None:
    assert classify(parse_result("<20"), parse_range("<20")) is C.IN_RANGE


def test_naive_comparison_would_have_failed() -> None:
    naive = parse_range("<20").contains(20.0)
    assert naive is False  # what a plain numeric check concludes
    assert classify(parse_result("<20"), parse_range("<20")) is C.IN_RANGE  # what is true


@pytest.mark.parametrize(
    "display,rng,expected",
    [
        ("<10", "10 - 50", C.BELOW),          # below detection, under the range
        ("<10", "5 - 50", C.INDETERMINATE),   # could be 4 or 9
        ("<1.0 NEG", "<1.0 NEGATIVE", C.IN_RANGE),
        (">300", "55 - 300", C.ABOVE),
        (">300", "> OR = 40 mg/dL", C.IN_RANGE),
        ("300+", "55 - 300", C.INDETERMINATE),  # 300 itself is in range
        ("90", "3 - 90", C.IN_RANGE),
        ("91", "3 - 90", C.ABOVE),
        ("2.9", "3 - 90", C.BELOW),
        ("40", "> 40", C.BELOW),
        ("40", ">= 40", C.IN_RANGE),
    ],
)
def test_numeric_classification(display: str, rng: str, expected: C) -> None:
    assert classify(parse_result(display), parse_range(rng)) is expected


@pytest.mark.parametrize("display", ["41.2", "16.3", "A", "NONE SEEN"])
def test_no_range_never_reads_as_normal(display: str) -> None:
    assert classify(parse_result(display), Range(RangeKind.NONE)) is C.NO_RANGE


@pytest.mark.parametrize(
    "display,rng,expected",
    [
        ("NONE SEEN", "NONE SEEN", C.QUALITATIVE_MATCH),
        ("NEGATIVE", "NEGATIVE", C.QUALITATIVE_MATCH),
        ("NONE SEEN", "NEGATIVE", C.QUALITATIVE_MATCH),
        ("POSITIVE", "NEGATIVE", C.QUALITATIVE_MISMATCH),
        ("12", "NEGATIVE", C.INDETERMINATE),
        ("NEGATIVE", "<1.0 NEGATIVE", C.QUALITATIVE_MATCH),
        ("POSITIVE", "<1.0 NEGATIVE", C.QUALITATIVE_MISMATCH),  # R3: was INDETERMINATE; POSITIVE says something was found
    ],
)
def test_qualitative_classification(display: str, rng: str, expected: C) -> None:
    assert classify(parse_result(display), parse_range(rng)) is expected


@pytest.mark.parametrize(
    "display,range_text,expected",
    [
        # The replay fixture's urine microscopy: requisitions[0].visits[0].biomarkerResults[66], [67] and [68] and the same
        # three results in requisitions 2, 3, 5 and 6, fifteen in all, every one flagged in range by the lab.
        ("NONE SEEN", "< OR = 12 /HPF", C.IN_RANGE),
        ("NONE SEEN", "< OR = 4 /HPF", C.IN_RANGE),
        ("not detected", "<20", C.IN_RANGE),
        ("NEGATIVE", "(,20]", C.IN_RANGE),
        ("NONE SEEN", "<= 0", C.IN_RANGE),
        # Zero is not under the cutoff, or the range has a lower end, or the word does not say nothing was found.
        ("NONE SEEN", "< 0", C.INDETERMINATE),
        ("NONE SEEN", "< -1", C.INDETERMINATE),
        ("NONE SEEN", "0 - 5 /HPF", C.INDETERMINATE),
        ("NONE SEEN", "> OR = 2", C.INDETERMINATE),
        ("NONE SEEN", "<1:40", C.INDETERMINATE),
        ("NORMAL", "< OR = 5 /HPF", C.INDETERMINATE),
        ("POSITIVE", "< OR = 5 /HPF", C.INDETERMINATE),
    ],
)
def test_nothing_found_under_a_cutoff_that_takes_zero_in_is_a_count_of_zero(display: str, range_text: str, expected: C) -> None:
    # rule: BR-RANGE-006. Until 2026-12-12 every one of these was indeterminate.
    assert classify(parse_result(display), parse_range(range_text)) is expected


bounds = st.tuples(
    st.floats(min_value=0, max_value=1000, allow_nan=False), st.floats(min_value=0, max_value=1000, allow_nan=False)
).map(sorted)


@given(b=bounds, v=st.floats(min_value=-10, max_value=2000, allow_nan=False))
def test_exact_values_agree_with_contains(b: list[float], v: float) -> None:
    lo, hi = round(b[0], 2), round(b[1], 2)
    rng = Range(RangeKind.NUMERIC, low=lo, high=hi)
    got = classify(Result(value=v), rng)
    assert (got is C.IN_RANGE) == rng.contains(v)
    if got is C.BELOW:
        assert v < lo
    if got is C.ABOVE:
        assert v > hi


@given(cut=st.floats(min_value=0.01, max_value=1e4, allow_nan=False), shift=st.floats(min_value=0, max_value=1e4))
def test_below_detection_under_strict_cutoff_is_always_in_range(cut: float, shift: float) -> None:
    # "<x" against "<y" with x <= y: every possible true value is under y.
    x = round(cut, 3)
    y = round(cut + shift, 3)
    assert classify(Result(value=x, censor=Censor.BELOW), Range(RangeKind.NUMERIC, high=y, high_inclusive=False)) is C.IN_RANGE


@pytest.mark.parametrize(
    "display,value,censor",
    [("1:80", 80, Censor.NONE), ("1 : 20", 20, Censor.NONE), ("<1:40", 40, Censor.BELOW), (">=1:160", 160, Censor.ABOVE_OR_EQUAL)],
)
def test_titer_results_parse_by_dilution(display: str, value: float, censor: Censor) -> None:
    r = parse_result(display)
    assert (r.value, r.censor, r.text) == (value, censor, None)


@pytest.mark.parametrize(
    "display,range_text,expected",
    [
        ("1:20", "<1:40", C.IN_RANGE),
        ("1:40", "<1:40", C.ABOVE),  # the cutoff itself is outside a strict "<"
        ("1:80", "<1:40", C.ABOVE),
        ("<1:40", "<1:40", C.IN_RANGE),
        ("1:40", "1:40", C.IN_RANGE),  # a bare titer range means "up to and including"
        ("1:80", "NEGATIVE", C.INDETERMINATE),
        ("1:80", None, C.NO_RANGE),
    ],
)
def test_titers_classify_against_titer_ranges(display: str, range_text: str | None, expected: C) -> None:
    # rule: BR-RANGE-003. Before this, "1:80" could not be parsed at all.
    assert classify(parse_result(display), parse_range(range_text)) is expected


# ---------------------------------------------------------------------------
# The rule change after the review of 2026-12-07. Each expected value was typed by hand.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    ["TNP", "qns", "DNR", "See Note", "SEE COMMENT.", "PENDING", "CANCELLED", "Canceled", "NOT PERFORMED", "TEST NOT PERFORMED",
     "QUANTITY NOT SUFFICIENT", "SPECIMEN REJECTED", "hemolyzed", "INVALID", "TNP .", "tnp."],
)
def test_a_no_result_code_is_recognised(text: str) -> None:
    # rule: BR-RANGE-004
    assert is_no_result_code(text)


@pytest.mark.parametrize("text", ["TNP..", "TNP POSITIVE", "XTNP", "SEE NOTES", "SEE-NOTE", "NOT PERFORMEDX", "POSITIVE", "NEGATIVE", "TNP  .", ""])
def test_other_text_is_not_a_no_result_code(text: str) -> None:
    assert not is_no_result_code(text)


@pytest.mark.parametrize("range_text", [None, "NEGATIVE", "65 - 99", "<1.0 NEGATIVE", "<1:40", "[5,17]"])
@pytest.mark.parametrize("display", ["TNP", "See note.", "quantity not sufficient"])
def test_a_no_result_code_is_indeterminate_against_any_range(display: str, range_text: str | None) -> None:
    # rule: BR-RANGE-004. Before 2026-12-07, TNP against NEGATIVE was a mismatch.
    assert classify(parse_result(display), parse_range(range_text)) is C.INDETERMINATE


@pytest.mark.parametrize(
    "display,range_text,expected",
    [
        ("NON REACTIVE", "NON-REACTIVE", C.QUALITATIVE_MATCH),
        ("Nonreactive.", "NON-REACTIVE", C.QUALITATIVE_MATCH),
        ("NEGATIVE.", "NEGATIVE", C.QUALITATIVE_MATCH),
        ("NEGATIVE", "Negative.", C.QUALITATIVE_MATCH),
        ("NONREACTIVE", "Non Reactive", C.QUALITATIVE_MATCH),
        ("ABSENT", "NEGATIVE", C.QUALITATIVE_MATCH),
        ("NONE SEEN", "ABSENT", C.QUALITATIVE_MATCH),
        ("NONE DETECTED", "NEGATIVE", C.QUALITATIVE_MATCH),
        ("not-detected", "NONE SEEN", C.QUALITATIVE_MATCH),
        ("Normal.", "NORMAL", C.QUALITATIVE_MATCH),
        ("NEGATIVE", "NORMAL", C.QUALITATIVE_MISMATCH),
        ("NORMAL", "NEGATIVE", C.QUALITATIVE_MISMATCH),
        ("ABSENT", "NORMAL", C.QUALITATIVE_MISMATCH),
        ("TRACE", "NEGATIVE", C.QUALITATIVE_MISMATCH),
        ("REACTIVE", "NON-REACTIVE", C.QUALITATIVE_MISMATCH),
        ("NEGATIVE..", "NEGATIVE", C.QUALITATIVE_MISMATCH),
    ],
)
def test_two_spellings_of_one_word_are_one_word(display: str, range_text: str, expected: C) -> None:
    # rule: BR-RANGE-005
    assert classify(parse_result(display), parse_range(range_text)) is expected


@pytest.mark.parametrize(
    "display,range_text,expected",
    [
        ("POSITIVE", "<1.0 NEGATIVE", C.QUALITATIVE_MISMATCH),
        ("detected", "<1.0 NEGATIVE", C.QUALITATIVE_MISMATCH),
        ("REACTIVE", "<20 NOT DETECTED", C.QUALITATIVE_MISMATCH),
        ("Present.", "5 - 20 NEGATIVE", C.QUALITATIVE_MISMATCH),
        ("ABNORMAL", "<20 NORMAL", C.QUALITATIVE_MISMATCH),
        ("NEGATIVE", "<1.0 NEGATIVE", C.QUALITATIVE_MATCH),
        ("None Detected", "<1.0 NEGATIVE", C.QUALITATIVE_MATCH),
        ("ABSENT", "<20 NOT DETECTED", C.QUALITATIVE_MATCH),
        ("NEGATIVE", "<20 NORMAL", C.INDETERMINATE),
        ("NORMAL", "<20 NORMAL", C.INDETERMINATE),
        ("EQUIVOCAL", "<1.0 NEGATIVE", C.INDETERMINATE),
        ("RH(D) POSITIVE", "<1.0 NEGATIVE", C.INDETERMINATE),
        ("POSITIVE", "<1.0", C.INDETERMINATE),
        ("POSITIVE", "<1:40", C.INDETERMINATE),
        ("NEGATIVE", "65 - 99", C.INDETERMINATE),
    ],
)
def test_a_word_against_a_cutoff_that_carries_a_label(display: str, range_text: str, expected: C) -> None:
    # rule: BR-RANGE-006
    assert classify(parse_result(display), parse_range(range_text)) is expected


@pytest.mark.parametrize(
    "display,value,censor,measure",
    [
        ("1:80", 80, Censor.NONE, Measure.DILUTION),
        ("<1:40", 40, Censor.BELOW, Measure.DILUTION),
        ("1+", 1, Censor.ABOVE_OR_EQUAL, Measure.GRADE),
        ("2+", 2, Censor.ABOVE_OR_EQUAL, Measure.GRADE),
        ("3+", 3, Censor.ABOVE_OR_EQUAL, Measure.GRADE),
        ("4+", 4, Censor.ABOVE_OR_EQUAL, Measure.GRADE),
        ("3 +", 3, Censor.ABOVE_OR_EQUAL, Measure.GRADE),
        ("5+", 5, Censor.ABOVE_OR_EQUAL, Measure.AMOUNT),
        ("0+", 0, Censor.ABOVE_OR_EQUAL, Measure.AMOUNT),
        ("3.0+", 3, Censor.ABOVE_OR_EQUAL, Measure.AMOUNT),
        ("300+", 300, Censor.ABOVE_OR_EQUAL, Measure.AMOUNT),
        ("15", 15, Censor.NONE, Measure.AMOUNT),
        (">300", 300, Censor.ABOVE, Measure.AMOUNT),
    ],
)
def test_a_number_carries_what_it_measures(display: str, value: float, censor: Censor, measure: Measure) -> None:
    assert parse_result(display) == Result(value=value, censor=censor, measure=measure)


def test_the_three_measures_have_their_names() -> None:
    assert [(m.name, m.value) for m in Measure] == [("AMOUNT", "amount"), ("DILUTION", "dilution"), ("GRADE", "grade")]
    assert Result(value=1.0).measure is Measure.AMOUNT


@pytest.mark.parametrize(
    "display,range_text,expected",
    [
        ("1:80", "65 - 99", C.INDETERMINATE),
        ("1:80", "< 100", C.INDETERMINATE),
        ("<1:40", "65 - 99", C.INDETERMINATE),
        ("3+", "0 - 2", C.INDETERMINATE),
        ("1+", "<2", C.INDETERMINATE),
        ("4+", "[0,10]", C.INDETERMINATE),
        ("3+", "<1:40", C.INDETERMINATE),
        ("30", "<1:40", C.INDETERMINATE),
        ("<20", "<1:40", C.INDETERMINATE),
        ("3+", "NORMAL", C.INDETERMINATE),
        ("3+", None, C.NO_RANGE),
        ("5+", "0 - 2", C.ABOVE),
        ("300+", "0 - 100", C.ABOVE),
        ("1:80", "<1:40", C.ABOVE),
    ],
)
def test_a_result_measured_another_way_than_its_range_is_indeterminate(display: str, range_text: str | None, expected: C) -> None:
    # rule: BR-RANGE-008. Before 2026-12-07, 1:80 against "65 - 99" was in range and 3+ against "0 - 2" was above.
    assert classify(parse_result(display), parse_range(range_text)) is expected


@pytest.mark.parametrize(
    "display,range_text,expected",
    [
        # The replay fixture's urine glucose at requisitions[6].visits[1].biomarkerResults[8]: a grade, flagged out of range.
        ("1+", "NEGATIVE", C.QUALITATIVE_MISMATCH),
        ("3+", "NEGATIVE", C.QUALITATIVE_MISMATCH),
        ("4 +", "Negative.", C.QUALITATIVE_MISMATCH),
        ("2+", "NONE SEEN", C.QUALITATIVE_MISMATCH),
        # NORMAL does not say nothing was found, and a bare number has no scale to say it. The fixture's one bare number
        # against NEGATIVE (requisitions[5].visits[0].biomarkerResults[43], flagged out of range) is one row; it stays unjudged.
        ("1+", "NORMAL", C.INDETERMINATE),
        ("4", "NEGATIVE", C.INDETERMINATE),
        ("300+", "NEGATIVE", C.INDETERMINATE),
    ],
)
def test_a_dipstick_grade_where_nothing_is_expected_is_a_mismatch(display: str, range_text: str, expected: C) -> None:
    # rule: BR-RANGE-008. Until 2026-12-12 a grade against NEGATIVE was indeterminate.
    assert classify(parse_result(display), parse_range(range_text)) is expected


@pytest.mark.parametrize("display", ["0/1", "2/3", "0/0", "10/2"])
def test_an_allergy_class_is_read_as_text(display: str) -> None:
    # The replay fixture's wheat and soybean allergy classes, requisitions[1].visits[0].biomarkerResults[11] and [19],
    # have no range. Until 2026-12-12 the parser refused them before the missing range could say "no range".
    assert parse_result(display) == Result(text=display)
    assert classify(parse_result(display), parse_range(None)) is C.NO_RANGE


@pytest.mark.parametrize("display", ["0/", "/1", "0/1/2", "0 /1", "0.5/1", "٠/1"])
def test_a_slash_between_anything_but_two_whole_numbers_is_refused(display: str) -> None:
    with pytest.raises(ResultParseError):
        parse_result(display)


@pytest.mark.parametrize("display", ["1e13", "-1e13", "1000000000001", "1e400", ">1e13", "<=1e13", "1e13+", "1:1000000000001", "1000000000000.5"])
def test_a_number_above_1e12_is_refused(display: str) -> None:
    # rule: BR-RANGE-008. Before 2026-12-07, 1e400 raised a plain ValueError from Result and 1e13 was judged.
    with pytest.raises(ResultParseError, match="no lab reports a number above 1e\\+12"):
        parse_result(display)


@pytest.mark.parametrize("display,value", [("1e12", 1e12), ("-1e12", -1e12), ("999999999999.5", 999999999999.5), ("1:1000000000000", 1e12)])
def test_a_number_up_to_1e12_is_read(display: str, value: float) -> None:
    assert parse_result(display).value == value


@pytest.mark.parametrize("display", ["450H", "450 HHH", "450 H L", "450 N", "450 **", "450 H.", "450 \u0397", "1:80 H", "3+ H", "<5 **", "450 mg/dL", "450 C", "450 c", "450 HL", "450 AA"])
def test_a_number_followed_by_anything_but_a_lab_mark_is_refused(display: str) -> None:
    # rule: BR-RANGE-009. The lab's marks are H, L, HH, LL, A and * after one space.
    with pytest.raises(ResultParseError):
        parse_result(display)


@pytest.mark.parametrize(
    "display,range_text,expected",
    [("450 H", "9 - 46", C.ABOVE), ("3.1 L", "3.5 - 5.3", C.BELOW), ("5.4 H", "4 - 6", C.INDETERMINATE), ("450 H", None, C.NO_RANGE), ("450 H", "NEGATIVE", C.INDETERMINATE), ("450 H", "<1:40", C.INDETERMINATE)],
)
def test_a_number_with_the_labs_mark_is_judged_as_the_number(display: str, range_text: str | None, expected: C) -> None:
    # rule: BR-RANGE-009. Before 2026-12-07, "450 H" matched no result format.
    assert classify(parse_result(display), parse_range(range_text)) is expected


# ---------------------------------------------------------------------------
# After the review of 2026-12-08. Each expected value was typed by hand.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "display,range_text,expected",
    [
        ("450 H", "9 - 46", C.ABOVE),
        ("46.1 HH", "9 - 46", C.ABOVE),
        ("5.4 H", "4 - 6", C.INDETERMINATE),
        ("12 HH", "> 10", C.INDETERMINATE),
        ("5 H", "9 - 46", C.INDETERMINATE),
        ("46 h", "9 - 46", C.INDETERMINATE),
        ("3.1 L", "3.5 - 5.3", C.BELOW),
        ("5 LL", "9 - 46", C.BELOW),
        ("20 L", "9 - 46", C.INDETERMINATE),
        ("450 ll", "9 - 46", C.INDETERMINATE),
        ("3 A", "0 - 5", C.INDETERMINATE),
        ("3 *", "0 - 5", C.INDETERMINATE),
        ("7.2 A", "< 5.7", C.ABOVE),
        ("5 *", "9 - 46", C.BELOW),
        ("<5 H", "9 - 46", C.INDETERMINATE),
        ("<5 L", "9 - 46", C.BELOW),
        ("<5 *", "9 - 46", C.BELOW),
        (">50 H", "9 - 46", C.ABOVE),
        ("<50 H", "9 - 46", C.INDETERMINATE),
        ("<= 46 A", "9 - 46", C.INDETERMINATE),
        ("<5 A", "< 10", C.INDETERMINATE),
        ("<5 *", "< 10", C.INDETERMINATE),
        (">5 a", "> 2", C.INDETERMINATE),
        ("0.5 A", "<1.0 NEGATIVE", C.INDETERMINATE),
        ("0.5 *", "<1.0 NEGATIVE", C.INDETERMINATE),
        ("<0.5 A", "<1.0 NEGATIVE", C.INDETERMINATE),
        ("0.5 H", "<1.0 NEGATIVE", C.INDETERMINATE),
        ("5 A", "<1.0 NEGATIVE", C.ABOVE),
        ("450 H", None, C.NO_RANGE),
        ("450 H", "NEGATIVE", C.INDETERMINATE),
    ],
)
def test_the_labs_mark_is_never_overruled_by_the_number(display: str, range_text: str | None, expected: C) -> None:
    # rule: BR-RANGE-009. On 2026-12-07 the mark was thrown away, so "5.4 H" against "4 - 6" was in range.
    assert classify(parse_result(display), parse_range(range_text)) is expected


@pytest.mark.parametrize(
    "display,range_text,expected",
    [
        ("<20 DETECTED", "<20 NOT DETECTED", C.QUALITATIVE_MISMATCH),
        ("<1.0 POSITIVE", "<1.0 NEGATIVE", C.QUALITATIVE_MISMATCH),
        (">5 present", "<1.0 NEGATIVE", C.QUALITATIVE_MISMATCH),
        ("<20 Abnormal", "<20 NORMAL", C.QUALITATIVE_MISMATCH),
        ("<1.0 reactive", "NON-REACTIVE", C.QUALITATIVE_MISMATCH),
        ("<20 DETECTED", "< 20", C.INDETERMINATE),
        ("<20 DETECTED", "<1:40", C.INDETERMINATE),
        ("<20 DETECTED", None, C.NO_RANGE),
        ("<1.0 NEG", "<1.0 NEGATIVE", C.IN_RANGE),
        ("<20 not detected", "<20 NOT DETECTED", C.IN_RANGE),
        ("<5 ABSENT", "9 - 46", C.BELOW),
        ("<5 None Detected", "9 - 46", C.BELOW),
        ("<20 NEG", "NEGATIVE", C.INDETERMINATE),
        ("<0.90 NON-REACTIVE", "<0.90 NON-REACTIVE", C.IN_RANGE),
        ("<0.90 Non Reactive", "<0.90 NON-REACTIVE", C.IN_RANGE),
        ("<0.90 nonreactive.", "<0.90 NONREACTIVE", C.IN_RANGE),
        ("<1.0 NEGATIVE.", "<1.0 NEGATIVE", C.IN_RANGE),
        ("<1.0 NEG.", "<1.0 NEGATIVE", C.IN_RANGE),
        ("<1.0 NONE SEEN", "<1.0 NONE SEEN", C.IN_RANGE),
        ("<1.0 none-seen", "<1.0 NONE SEEN", C.IN_RANGE),
        ("<20 NOT-DETECTED", "<20 NOT DETECTED", C.IN_RANGE),
        ("<20 None Detected.", "<20 NOT DETECTED", C.IN_RANGE),
        ("<1.0 ABSENT", "<1.0 ABSENT", C.IN_RANGE),
        (">5 NON-REACTIVE", "<1.0 NEGATIVE", C.ABOVE),
        ("<1.0 POSITIVE.", "<1.0 NEGATIVE", C.QUALITATIVE_MISMATCH),
        ("<1.0 Re-active", "<1.0 NEGATIVE", C.QUALITATIVE_MISMATCH),
    ],
)
def test_a_word_after_a_censored_number_is_read_for_what_it_says(display: str, range_text: str | None, expected: C) -> None:
    # rule: BR-RANGE-011. Until 2026-12-08 the word was dropped, so "<20 DETECTED" against "<20 NOT DETECTED" was in range.
    assert classify(parse_result(display), parse_range(range_text)) is expected


@pytest.mark.parametrize("display", ["<5 A b", "<5 mg", "<5 U", "<1.0 EQUIVOCAL", "<1.0 POS", "<1.0 NORMAL", "<1.0 TNP", "<1.0 NOT", "<1.0 DETECTED X", "<5 C", "<5 HL", "<5 **",
                                     "<1.0 POSITIVE..", "<1.0 -NEG", "<1.0 NEG/", "<1.0 A.", "<1.0 H-", "<1.0 ."])
def test_any_other_word_after_a_censored_number_is_refused(display: str) -> None:
    # rule: BR-RANGE-011
    with pytest.raises(ResultParseError):
        parse_result(display)


def test_the_answer_keys_word_lists_are_exactly_these() -> None:
    # Typed here a third time. A review on 2026-12-08 added POS to the first set on both sides and no test failed.
    import oracles.ranges as key_ranges
    import oracles.results as key

    assert key._NEGATIVE_LABELS == {"NEG", "NEGATIVE", "NONESEEN", "NOTDETECTED", "NONEDETECTED", "NONREACTIVE", "ABSENT"}
    assert key._FOUND_LABELS == {"POSITIVE", "DETECTED", "REACTIVE", "PRESENT", "ABNORMAL"}
    assert key_ranges._EXPECTED_SPELLINGS == {"NEGATIVE", "NONESEEN", "NOTDETECTED", "NONREACTIVE", "ABSENT", "NORMAL", "YELLOW", "CLEAR", "A"}
    assert not key._NEGATIVE_LABELS & key._FOUND_LABELS


def _key_reads(display: str) -> bool:
    try:
        parse_result(display)
    except ResultParseError:
        return False
    return True


def test_the_answer_key_reads_exactly_six_lab_marks() -> None:
    letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    assert [c for c in letters + "*#!?%" if _key_reads(f"450 {c}")] == ["A", "H", "L", "*"]
    assert [c for c in letters.lower() if _key_reads(f"450 {c}")] == ["a", "h", "l"]
    assert [a + b for a in letters + "*" for b in letters + "*" if _key_reads(f"450 {a}{b}")] == ["HH", "LL"]
    assert [c for c in letters + "*#!?" if _key_reads(f"<5 {c}")] == ["A", "H", "L", "*"]
    assert [a + b for a in letters for b in letters if _key_reads(f"<5 {a}{b}")] == ["HH", "LL"]


@pytest.mark.parametrize("display", ["1e1000000", "-1e1000000", "<1e1000000", "1e1000000 H"])
def test_a_number_with_a_seven_digit_exponent_is_refused(display: str) -> None:
    with pytest.raises(ResultParseError, match="no lab reports a number above 1e\\+12"):
        parse_result(display)


def test_the_three_lab_calls_have_their_names() -> None:
    from oracles.results import LabCall

    assert [(c.name, c.value) for c in LabCall] == [("HIGH", "high"), ("LOW", "low"), ("ABNORMAL", "abnormal")]
    assert parse_result("450 H").lab_called is LabCall.HIGH and parse_result("3 ll").lab_called is LabCall.LOW
    assert parse_result("7 *").lab_called is LabCall.ABNORMAL and parse_result("7 a").lab_called is LabCall.ABNORMAL
    assert parse_result("450").lab_called is None and parse_result("<5 NEG").lab_called is None


@pytest.mark.parametrize(("display", "range_text", "expected"), [
    ("1+", "NEGATIVE", C.QUALITATIVE_MISMATCH),
    ("3+", "NEGATIVE", C.QUALITATIVE_MISMATCH),
    ("4+", "NONE SEEN", C.QUALITATIVE_MISMATCH),
    ("TRACE", "NEGATIVE", C.QUALITATIVE_MISMATCH),
    ("3+", "YELLOW", C.INDETERMINATE),
    ("NEGATIVE", "NEGATIVE", C.QUALITATIVE_MATCH),
])
def test_a_dipstick_grade_against_a_word_that_expects_nothing_found_is_a_mismatch(display: str, range_text: str, expected: C) -> None:
    """The strip found something. TRACE was already unexpected, and 3+ was "indeterminate": the stronger finding read
    weaker than the weaker one. A clinician, and the provider's own testResultOutOfRange, call any grade against NEGATIVE abnormal."""
    assert classify(parse_result(display), parse_range(range_text)) is expected


@pytest.mark.parametrize(("display", "range_text", "expected"), [
    ("YELLOW", "YELLOW", C.QUALITATIVE_MATCH),
    ("AMBER", "YELLOW", C.QUALITATIVE_MISMATCH),
    ("CLEAR", "CLEAR", C.QUALITATIVE_MATCH),
    ("CLOUDY", "Clear", C.QUALITATIVE_MISMATCH),
])
def test_a_urine_color_or_clarity_is_read_against_the_word_its_range_expects(display: str, range_text: str, expected: C) -> None:
    assert classify(parse_result(display), parse_range(range_text)) is expected


# --- a span of counts ("6-10" cells per high-power field) ------------------------------------------------------------


@pytest.mark.parametrize(("display", "low", "high"), [("0-2", 0, 2), ("6-10", 6, 10), ("5 - 10", 5, 10), ("2-2", 2, 2), ("0.5-1.5", 0.5, 1.5)])
def test_a_span_is_read_as_its_bottom_and_its_top(display: str, low: float, high: float) -> None:
    parsed = parse_result(display)
    assert (parsed.value, parsed.span_top, parsed.censor, parsed.measure) == (low, high, Censor.NONE, Measure.AMOUNT)
    assert parsed.interval == (low, high, True, True)


# Until 2026-12-12 a span that crossed a bound ("4-8" against "< OR = 5") was indeterminate, as a censored value is. A span
# reports counts, and one that reaches past a bound reports counts past it, so it is placed there.
@pytest.mark.parametrize(("display", "placed"), [
    ("0-2", C.IN_RANGE),  # every count from 0 to 2 is at most 5
    ("3-5", C.IN_RANGE),  # 5 itself is in "< OR = 5"
    ("1-1", C.IN_RANGE),  # a span with equal ends is that one count
    ("6-10", C.ABOVE),  # every count from 6 to 10 is above 5
    ("4-8", C.ABOVE),  # 4 is in the range and 8 is above it
    ("5-6", C.ABOVE),
])
def test_a_span_with_any_count_above_the_range_is_above_it(display: str, placed: C) -> None:
    assert classify(parse_result(display), parse_range("< OR = 5 /HPF")) is placed


@pytest.mark.parametrize(("display", "placed"), [
    ("0-2", C.BELOW),
    ("1-3", C.BELOW),  # 1 and 2 are below 3
    ("3-5", C.IN_RANGE),  # 3 itself is in "3 - 10"
    ("0-20", C.ABOVE),  # past both bounds: a counted finding is judged by its upper limit
])
def test_a_span_with_any_count_below_the_range_and_none_above_it_is_below_it(display: str, placed: C) -> None:
    assert classify(parse_result(display), parse_range("3 - 10")) is placed


def test_a_span_whose_bottom_is_above_its_top_is_refused() -> None:
    with pytest.raises(ResultParseError, match=r"^a span whose bottom is above its top: '10-6'$"):
        parse_result("10-6")


@pytest.mark.parametrize(
    ("display", "message"),
    [
        ("<= OR = 5", "\"OR =\" after '<=', which has its own \"=\": '<= OR = 5'"),
        (">=or=400", "\"OR =\" after '>=', which has its own \"=\": '>=or=400'"),
        (">= OR = 400 H", "\"OR =\" after '>=', which has its own \"=\": '>= OR = 400 H'"),
    ],
)
def test_or_equal_after_a_sign_with_its_own_equals_sign_is_refused(display: str, message: str) -> None:
    with pytest.raises(ResultParseError) as refused:
        parse_result(display)
    assert str(refused.value) == message
    assert place(display, "65 - 99") is C.INDETERMINATE


@pytest.mark.parametrize("display", ["<0-1", "0-<1", ">0-1", "-1-2", "0-1 H"])
def test_a_span_with_a_censored_signed_or_marked_end_is_refused(display: str) -> None:
    with pytest.raises(ResultParseError, match=r"^unrecognized result format: "):
        parse_result(display)


@pytest.mark.parametrize("fields", [
    {"value": 3.0, "span_top": 2.0},
    {"value": 3.0, "censor": Censor.BELOW, "span_top": 5.0},
    {"text": "NEGATIVE", "span_top": 5.0},
])
def test_a_span_runs_from_a_plain_number_up_to_its_top(fields: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="a span runs from a plain number up to its top"):
        Result(**fields)  # type: ignore[arg-type]


@pytest.mark.parametrize(("result", "printed_range", "placed"), [
    ("25", "16 - 232", C.IN_RANGE),
    ("412", "65 - 99", C.ABOVE),
    ("6-10", "< OR = 5 /HPF", C.ABOVE),
    ("NEGATIVE", "NEGATIVE", C.QUALITATIVE_MATCH),
    ("1.2 POS", "<1.0 NEGATIVE", C.INDETERMINATE),  # a result this module cannot read
    ("5", "10 - 5", C.INDETERMINATE),  # a range whose bounds are out of order
    ("25", None, C.NO_RANGE),
    (None, "16 - 232", None),  # pending
])
def test_place_reads_a_printed_result_against_a_printed_range(result: str | None, printed_range: str | None, placed: C | None) -> None:
    assert place(result, printed_range) is placed
