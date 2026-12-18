"""The app's own range reader and classifier, against values typed by hand.

Nothing here comes from `oracles/` or `generator/`. Each expected value below was written
from how a lab report reads, so these tests judge app/flagging.py on its own. The
comparison with the answer key is in test_flag_differential.py.
"""

from __future__ import annotations

import dataclasses
from decimal import Decimal
from typing import Optional

import pytest

from app.flagging import (
    HIGHEST,
    LOWEST,
    Reading,
    Reference,
    Scanner,
    Span,
    UnreadableText,
    flag,
    judge,
    one_sided,
    over,
    read_range,
    read_result,
    under,
)


def D(text: str) -> Decimal:
    return Decimal(text)


# ---------------------------------------------------------------------------
# Ranges
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("text", [None, "", "   ", "\t\n"])
def test_no_range_text_means_no_range(text: Optional[str]) -> None:
    assert read_range(text) == Reference("none")


@pytest.mark.parametrize(
    ("text", "word"),
    [
        ("NEGATIVE", "NEGATIVE"),
        ("negative", "NEGATIVE"),
        ("None   Seen", "NONE SEEN"),
        ("Not Detected", "NOT DETECTED"),
        ("NON-REACTIVE", "NON-REACTIVE"),
        ("NONREACTIVE", "NONREACTIVE"),
        ("ABSENT", "ABSENT"),
        (" normal ", "NORMAL"),
    ],
)
def test_an_expected_word_is_read_in_capitals(text: str, word: str) -> None:
    assert read_range(text) == Reference("words", words=word)


@pytest.mark.parametrize(
    ("text", "start", "end"),
    [
        ("65 - 99", under(D("65")), over(D("99"))),
        ("65-99", under(D("65")), over(D("99"))),
        ("0.40-4.50", under(D("0.4")), over(D("4.5"))),
        ("4.6 - 20.6 mcg/dL", under(D("4.6")), over(D("20.6"))),
        ("55 - 335 % by wt", under(D("55")), over(D("335"))),
        ("3 - 8 /HPF", under(D("3")), over(D("8"))),
        ("-2.5 - 2.5", under(D("-2.5")), over(D("2.5"))),
        ("-10--5", under(D("-10")), over(D("-5"))),
        ("0 - 1e+06", under(D("0")), over(D("1000000"))),
        (".5 - 5.", under(D("0.5")), over(D("5"))),
        ("+1 - +2", under(D("1")), over(D("2"))),
        ("7 - 7", under(D("7")), over(D("7"))),
        ("<20", LOWEST, under(D("20"))),
        ("< 14", LOWEST, under(D("14"))),
        ("<= 5", LOWEST, over(D("5"))),
        ("=< 5", LOWEST, over(D("5"))),
        ("< OR = 99 mg/dL", LOWEST, over(D("99"))),
        ("<or=99", LOWEST, over(D("99"))),
        ("> 59", over(D("59")), HIGHEST),
        (">= 40", under(D("40")), HIGHEST),
        ("=> 40", under(D("40")), HIGHEST),
        ("> OR = 40 mg/dL", under(D("40")), HIGHEST),
        ("> -2.5", over(D("-2.5")), HIGHEST),
        ("< -1", LOWEST, under(D("-1"))),
        ("<2.5E3", LOWEST, under(D("2500"))),
        ("< 1138 nmol/L", LOWEST, under(D("1138"))),
        ("(,20)", LOWEST, under(D("20"))),
        ("(,1]", LOWEST, over(D("1"))),
        ("[5,17]", under(D("5")), over(D("17"))),
        ("[200,]", under(D("200")), HIGHEST),
        ("(.25,]", over(D("0.25")), HIGHEST),
        ("[0,1)", under(D("0")), under(D("1"))),
        ("( 100 , 200 ]", over(D("100")), over(D("200"))),
        ("[3,3]", under(D("3")), over(D("3"))),
    ],
)
def test_a_numeric_range_is_read_as_the_numbers_it_allows(text: str, start: object, end: object) -> None:
    got = read_range(text)
    assert got.kind == "numeric"
    assert got.words is None
    assert got.span is not None and (got.span.start, got.span.end) == (start, end)


@pytest.mark.parametrize(
    ("text", "start", "end"),
    [
        ("1:40", LOWEST, over(D("40"))),
        ("1 : 40", LOWEST, over(D("40"))),
        ("<1:40", LOWEST, under(D("40"))),
        ("< 1:40", LOWEST, under(D("40"))),
        ("<=1:10", LOWEST, over(D("10"))),
        (">1:80", over(D("80")), HIGHEST),
        (">=1:160", under(D("160")), HIGHEST),
    ],
)
def test_a_titer_range_is_read_by_its_dilution(text: str, start: object, end: object) -> None:
    got = read_range(text)
    assert got.kind == "titer"
    assert got.span is not None and (got.span.start, got.span.end) == (start, end)


@pytest.mark.parametrize(
    ("text", "end", "word"),
    [
        ("<1.0 NEGATIVE", under(D("1")), "NEGATIVE"),
        ("<5 negative", under(D("5")), "NEGATIVE"),
        ("<= 5 mg/dL NOT DETECTED", over(D("5")), "NOT DETECTED"),
    ],
)
def test_a_cutoff_may_carry_the_word_the_lab_expects(text: str, end: object, word: str) -> None:
    got = read_range(text)
    assert got.kind == "numeric" and got.words == word
    assert got.span is not None and (got.span.start, got.span.end) == (LOWEST, end)


@pytest.mark.parametrize(
    "text",
    [
        "abc",
        "5",
        "1 - ",
        " - 5",
        "5 to 10",
        "<<5",
        "<",
        "< OR 5",
        "< = 5",
        "5 - 10mg",
        "(calc)",
        "5 - 10 (calc) mg",
        "5 - 10 (calc) (calc)",
        "- - 2 - 2",
        "+ - 2 - 2",
        "YELLOW CLEAR",
        "AMBER",
        "5 - 10 mg %x",
        "< 5 mg /dL",
        "<5NEGATIVE",
        "<5 9",
        "1-2-3",
        "1e-5",
        "[,]",
        "(,)",
        "[5 17]",
        "[5,17",
        "[5,17] mg",
        "(20,5)",
        "[5,5)",
        "(5,5]",
        "(5,5)",
        "9 - 3",
        "=<1:40",
        "1:40 NEGATIVE",
        "<5 NORMAL NEGATIVE",  # R4: read as a cutoff with the word NEGATIVE before 2026-12-07; two expected words are now refused
        "<5 NEGATIVE NEGATIVE",
        "65 - 99 OR HIGHER",
        "< 20 or more",
        "> 3 x upper limit",
        "5 - 10 mg/dL or less",
        "5 - 1e13",
        "< 1e401",
        "1:1000000000001",
        "NORMAL NEGATIVE",
        "x NEGATIVE",
        "2:40",
        "1:",
        "1:4x",
    ],
)
def test_a_range_in_no_known_form_is_refused(text: str) -> None:
    with pytest.raises(UnreadableText):
        read_range(text)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("abc", "not a range this app reads"),
        ("5 - 10mg", "text runs on after the number"),
        ("5 - 10 (calc) mg", "a unit must start with a letter, % or /"),
        ("1:40 NEGATIVE", "an expected word may only follow a numeric range"),
        ("<5 NORMAL NEGATIVE", "a range carries one expected word at most"),
        ("65 - 99 OR HIGHER", "words after a range that are not a unit"),
        ("0 - 1e13", "a number is too large to read"),
        ("[5 17]", "a bracketed range needs a comma"),
        ("[5,17", "a bracketed range must close and then stop"),
        ("[5,17] mg", "a bracketed range must close and then stop"),
        ("[,]", "a bracketed range needs at least one end"),
        ("1 - ", "a two-sided range needs its upper number"),
        ("< OR 5", 'the letters "OR" after a comparison sign must be followed by "="'),
        ("<= OR = 5", '"OR =" after \'<=\', which has its own "="'),
        (">= OR = 40 mg/dL", '"OR =" after \'>=\', which has its own "="'),
        ("=< OR = 5", '"OR =" after \'=<\', which has its own "="'),
        ("=>or=5", '"OR =" after \'=>\', which has its own "="'),
        ("<", "a cutoff needs a number"),
        ("9 - 3", "a range must leave room for at least one number"),
    ],
)
def test_a_refused_range_says_why(text: str, message: str) -> None:
    with pytest.raises(UnreadableText) as refused:
        read_range(text)
    assert str(refused.value) == message


def test_a_range_that_is_not_text_is_a_type_error() -> None:
    with pytest.raises(TypeError, match="a range is text or None, not int"):
        read_range(42)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "start", "end", "number"),
    [
        ("15", under(D("15")), over(D("15")), D("15")),
        ("5.40", under(D("5.4")), over(D("5.4")), D("5.4")),
        ("-3", under(D("-3")), over(D("-3")), D("-3")),
        ("1e3", under(D("1000")), over(D("1000")), D("1000")),
        ("<20", LOWEST, under(D("20")), D("20")),
        ("< 10", LOWEST, under(D("10")), D("10")),
        ("<1.0 NEG", LOWEST, under(D("1")), D("1")),
        ("<5 not detected", LOWEST, under(D("5")), D("5")),
        ("<5 ABSENT", LOWEST, under(D("5")), D("5")),  # R7: this row was "<5 A b", which is refused since 2026-12-08
        ("<=5", LOWEST, over(D("5")), D("5")),
        (">300", over(D("300")), HIGHEST, D("300")),
        (">=300", under(D("300")), HIGHEST, D("300")),
        ("> OR = 400", under(D("400")), HIGHEST, D("400")),
        ("< OR = 0.5", LOWEST, over(D("0.5")), D("0.5")),
        (">OR=60", under(D("60")), HIGHEST, D("60")),
        ("> or = 60", under(D("60")), HIGHEST, D("60")),
        ("300+", under(D("300")), HIGHEST, D("300")),
        ("300 +", under(D("300")), HIGHEST, D("300")),
        ("1:80", under(D("80")), over(D("80")), D("80")),
        ("1 : 20", under(D("20")), over(D("20")), D("20")),
        ("<1:40", LOWEST, under(D("40")), D("40")),
        (">=1:160", under(D("160")), HIGHEST, D("160")),
        # R6: a number with the lab's own abnormal mark is read as the number.
        ("450 H", under(D("450")), over(D("450")), D("450")),
        ("3.1 l", under(D("3.1")), over(D("3.1")), D("3.1")),
        ("450 HH", under(D("450")), over(D("450")), D("450")),
        ("2.0 Ll", under(D("2")), over(D("2")), D("2")),
        ("7.2 A", under(D("7.2")), over(D("7.2")), D("7.2")),
        ("450 *", under(D("450")), over(D("450")), D("450")),
    ],
)
def test_a_numeric_result_is_read_as_the_values_it_may_be(text: str, start: object, end: object, number: Decimal) -> None:
    got = read_result(text)
    assert got.words is None and got.number == number
    assert got.span is not None and (got.span.start, got.span.end) == (start, end)


@pytest.mark.parametrize(
    ("text", "words"),
    [("NEGATIVE", "NEGATIVE"), ("none  seen", "NONE SEEN"), ("RH(D) POSITIVE", "RH(D) POSITIVE"), ("A1c 5.7/6-7: +", "A1C 5.7/6-7: +")],
)
def test_a_result_in_words_is_read_in_capitals(text: str, words: str) -> None:
    assert read_result(text) == Reading(words=words)


@pytest.mark.parametrize(
    ("text", "words"),
    [("TNP", "TNP"), (" qns ", "QNS"), ("See  Note.", "SEE NOTE."), ("Test not performed .", "TEST NOT PERFORMED ."), ("CANCELED", "CANCELED"), ("invalid", "INVALID")],
)
def test_a_code_for_no_result_is_read_as_words_and_marked(text: str, words: str) -> None:
    assert read_result(text) == Reading(words=words, no_result=True)


@pytest.mark.parametrize("text", ["TNP..", "TNP POSITIVE", "SEE NOTES", "SEE-NOTE", "NOT PERFORMEDX", "POSITIVE", "NEGATIVE"])
def test_a_word_that_is_not_a_code_is_not_marked(text: str) -> None:
    assert read_result(text).no_result is False


@pytest.mark.parametrize(
    ("text", "scale", "start"),
    [
        ("1:80", "titer", under(D("80"))),
        (">=1:160", "titer", under(D("160"))),
        ("1+", "grade", under(D("1"))),
        ("2+", "grade", under(D("2"))),
        ("3+", "grade", under(D("3"))),
        ("4+", "grade", under(D("4"))),
        ("3 +", "grade", under(D("3"))),
        ("5+", "plain", under(D("5"))),
        ("0+", "plain", under(D("0"))),
        ("3.0+", "plain", under(D("3"))),
        ("+3+", "plain", under(D("3"))),
        ("300+", "plain", under(D("300"))),
        ("15", "plain", under(D("15"))),
    ],
)
def test_a_number_carries_the_scale_it_was_printed_on(text: str, scale: str, start: object) -> None:
    got = read_result(text)
    assert got.scale == scale
    assert got.span is not None and got.span.start == start


@pytest.mark.parametrize(
    "text",
    ["", "  ", "<", "12..3", "@@", "5 mg", "5 e3", "5e", "5++", "5+ x", "<5 mg/dL", "<5 9", "=<5", "1+ POSITIVE", "POSITIVE!", "N\u00e9gatif", "1:8x", "1:",
     "5H", "5 HHH", "5 H L", "5 N", "5 **", "5 H.", "5 \u0397", "1:80 H", "3+ H", "<5 **",
     "5 C", "5 HL", "5 AA", "<5 A b", "<5 mg", "<5 EQUIVOCAL", "<5 POS", "<5 NORMAL", "<5 DETECTED X", "<5 C",
     "<5 POSITIVE..", "<5 -NEG", "<5 NEG/", "<5 A.", "<5 H-", "<5 .", "<5 NEG\u00ad"],
)
def test_a_result_in_no_known_form_is_refused(text: str) -> None:
    with pytest.raises(UnreadableText):
        read_result(text)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "an empty result"),
        ("<", "a comparison sign needs a number"),
        ("> OR 400", 'the letters "OR" after a comparison sign must be followed by "="'),
        ("< ORAL 5", 'the letters "OR" after a comparison sign must be followed by "="'),
        ("<= OR = 5", '"OR =" after \'<=\', which has its own "="'),
        (">=or=400", '"OR =" after \'>=\', which has its own "="'),
        ("<5 mg/dL", "only a word may follow a censored number"),
        ("<5x", "only a word may follow a censored number"),
        ("<5 NEG/", "only a word may follow a censored number"),
        ("<5 NEG/.", "only a word may follow a censored number"),
        ("<5 mg", "a word after a censored number that this app does not know"),
        ("<5 EQUIVOCAL", "a word after a censored number that this app does not know"),
        ("POSITIVE!", "a result in words uses letters, digits and ( ) / + - : . only"),
        ("5 mg", "text runs on after the number"),
        ("@@", "not a result this app reads"),
    ],
)
def test_a_refused_result_says_why(text: str, message: str) -> None:
    with pytest.raises(UnreadableText) as refused:
        read_result(text)
    assert str(refused.value) == message


def test_a_result_that_is_not_text_is_a_type_error() -> None:
    with pytest.raises(TypeError, match="a result is text, not float"):
        read_result(5.0)  # type: ignore[arg-type]


def test_dropping_the_sign_of_a_censored_result_leaves_the_bare_number() -> None:
    bare = read_result("<20").as_bare_number()
    assert bare == read_result("20")
    with pytest.raises(TypeError, match="a result in words has no number"):
        read_result("NEGATIVE").as_bare_number()
    # A titer and a grade stay what they are, so the fault cannot make one a plain number.
    assert read_result("<1:40").as_bare_number() == read_result("1:40")
    assert read_result("3+").as_bare_number().scale == "grade"


# ---------------------------------------------------------------------------
# Flags
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("range_text", "result_text", "expected"),
    [
        # Two-sided ranges take both ends in.
        ("65 - 99", "65", "in_range"),
        ("65 - 99", "99", "in_range"),
        ("65 - 99", "64.99", "below"),
        ("65 - 99", "99.01", "above"),
        ("0.40-4.50", "4.5", "in_range"),
        ("-2.5 - 2.5", "-2.5", "in_range"),
        ("-2.5 - 2.5", "-2.6", "below"),
        # The same number written three ways is one number.
        ("65 - 99", "9.9e1", "in_range"),
        ("65 - 99", "99.000", "in_range"),
        ("6.5E1 - 99", "65", "in_range"),
        # One-sided cutoffs.
        ("< 100", "99.99", "in_range"),
        ("< 100", "100", "above"),
        ("<= 5", "5", "in_range"),
        ("<= 5", "5.01", "above"),
        ("> 59", "59", "below"),
        ("> 59", "59.1", "in_range"),
        (">= 40", "40", "in_range"),
        (">= 40", "39.9", "below"),
        ("> -2.5", "-2.5", "below"),
        ("> -2.5", "-2", "in_range"),
        ("> -2.5", "2.5", "in_range"),
        ("< -1", "-1", "above"),
        ("< -1", "-1.5", "in_range"),
        # Brackets.
        ("[5,17)", "5", "in_range"),
        ("[5,17)", "17", "above"),
        ("(5,17]", "5", "below"),
        ("(5,17]", "17", "in_range"),
        ("[200,]", "200", "in_range"),
        ("(,20)", "<20", "in_range"),
        ("(,20)", "<=20", "indeterminate"),
        # Censored results: a flag only when every possible value lands on one side.
        ("<20", "<20", "in_range"),
        ("<20", "<=20", "indeterminate"),
        ("<= 20", "<=20", "in_range"),
        ("<20", "<25", "indeterminate"),
        ("10 - 50", "<10", "below"),
        ("10 - 50", "<=10", "indeterminate"),
        ("5 - 50", "<10", "indeterminate"),
        ("55 - 300", ">300", "above"),
        ("55 - 300", ">=300", "indeterminate"),
        ("55 - 300", "300+", "indeterminate"),
        ("> OR = 40 mg/dL", ">300", "in_range"),
        ("> OR = 40 mg/dL", ">=40", "in_range"),
        ("> 40", ">=40", "indeterminate"),
        ("> 40", ">40", "in_range"),
        ("> 40", "<=40", "below"),
        ("< 40", ">=40", "above"),
        ("40 - 100", ">50", "indeterminate"),
        # Titers compare by dilution.
        ("<1:40", "1:20", "in_range"),
        ("<1:40", "1:40", "above"),
        ("1:40", "1:40", "in_range"),
        ("1:40", "1:80", "above"),
        (">=1:160", "1:80", "below"),
        ("<1:40", "30", "indeterminate"),  # R5: was in_range; a plain number is not a dilution
        ("< 100", "1:80", "indeterminate"),  # R5: was in_range; a dilution is not a number of the range's unit
        # Words.
        ("NEGATIVE", "NEGATIVE", "qualitative_match"),
        ("NEGATIVE", "none seen", "qualitative_match"),
        ("NOT DETECTED", "NEG", "qualitative_match"),
        ("NEGATIVE", "NOT DETECTED", "qualitative_match"),
        ("NEGATIVE", "NON-REACTIVE", "qualitative_match"),
        ("NEGATIVE", "NONREACTIVE", "qualitative_match"),
        ("NONREACTIVE", "NEGATIVE", "qualitative_match"),
        ("NON-REACTIVE", "NEGATIVE", "qualitative_match"),
        ("NONE SEEN", "NEGATIVE", "qualitative_match"),
        ("NORMAL", "NORMAL", "qualitative_match"),
        ("NORMAL", "NEGATIVE", "qualitative_mismatch"),
        ("NEGATIVE", "ABSENT", "qualitative_match"),  # R2: was a mismatch; ABSENT is now one of the "nothing found" words
        ("NEGATIVE", "POSITIVE", "qualitative_mismatch"),
        ("NEGATIVE", "12", "indeterminate"),
        ("NEGATIVE", "<12", "indeterminate"),
        ("<1.0 NEGATIVE", "NEGATIVE", "qualitative_match"),
        ("<1.0 NEGATIVE", "NOT DETECTED", "qualitative_match"),
        ("<1.0 NEGATIVE", "POSITIVE", "qualitative_mismatch"),  # R3: was indeterminate; POSITIVE says something was found
        ("<1.0 NORMAL", "NEGATIVE", "indeterminate"),
        ("<1.0 NORMAL", "NORMAL", "indeterminate"),
        ("<1.0 NEGATIVE", "<1.0 NEG", "in_range"),
        ("<1.0 NEGATIVE", "1.0", "above"),
        ("<1.0", "NEGATIVE", "in_range"),  # was indeterminate until 2026-12-12; nothing found is zero, and zero is under 1.0
        ("<1:40", "NEGATIVE", "indeterminate"),
        # No range printed: never in range.
        (None, "12.5", "no_range"),
        ("", "NEGATIVE", "no_range"),
        ("  ", "<5", "no_range"),
    ],
)
def test_flag(range_text: Optional[str], result_text: str, expected: str) -> None:
    assert flag(result_text, range_text) == expected


@pytest.mark.parametrize(
    ("range_text", "result_text", "expected"),
    [
        # Quest's mark on a calculated result: the replay fixture's globulin, A/G ratio, non-HDL and PSA ranges.
        ("3.2 - 6.3 g/dL (calc)", "2.4", "below"),
        ("2.0 - 5.0 (calc)", "2.0", "in_range"),
        ("< 76 mg/dL (calc)", "76", "above"),
        ("> 39 % (calc)", "39.1", "in_range"),
        ("<= 7.3 (Calc)", "7.3", "in_range"),
        # The Z score's bounds, the upper one with its sign printed apart from its digits.
        ("-3.7 - + 3.7 SD", "3.7", "in_range"),
        ("-3.7 - + 3.7 SD", "-3.8", "below"),
        ("- 2 - 2", "-2", "in_range"),
        ("< - 1", "-1", "above"),
        ("[- 5, + 5]", "5", "in_range"),
        # Quest's expected urine color, urine appearance and LDL pattern.
        ("YELLOW", "YELLOW", "qualitative_match"),
        ("CLEAR", "clear", "qualitative_match"),
        ("A", "A", "qualitative_match"),
        ("A", "B", "qualitative_mismatch"),
        ("YELLOW", "AMBER", "qualitative_mismatch"),
        ("CLEAR", "5", "indeterminate"),
        # Urine microscopy: nothing seen is a count of zero, inside every cutoff with no lower end that takes zero in.
        ("< OR = 12 /HPF", "NONE SEEN", "in_range"),
        ("< OR = 4 /HPF", "none seen", "in_range"),
        ("(,20]", "NOT DETECTED", "in_range"),
        ("<= 0", "NEGATIVE", "in_range"),
        ("< 0", "NONE SEEN", "indeterminate"),
        ("0 - 5 /HPF", "NONE SEEN", "indeterminate"),
        ("> OR = 2", "NONE SEEN", "indeterminate"),
        ("< OR = 5 /HPF", "NORMAL", "indeterminate"),
        # A dipstick grade where nothing is expected.
        ("NEGATIVE", "1+", "qualitative_mismatch"),
        ("NONE SEEN", "4 +", "qualitative_mismatch"),
        ("NORMAL", "2+", "indeterminate"),
        ("NEGATIVE", "4", "indeterminate"),
        # An allergy class, read as words: the replay fixture's wheat and soybean classes have no range.
        (None, "0/1", "no_range"),
        ("< 0.35", "2/3", "indeterminate"),
    ],
)
def test_the_quest_forms_in_functions_member_data(range_text: Optional[str], result_text: str, expected: str) -> None:
    # Until 2026-12-12 each of these ranges was refused, and the microscopy, grade and class rows were indeterminate or refused.
    assert flag(result_text, range_text) == expected


@pytest.mark.parametrize("text", ["0/", "/1", "0/1/2", "0 /1", "0.5/1", "٠/1"])
def test_a_slash_between_anything_but_two_whole_numbers_is_not_a_result(text: str) -> None:
    with pytest.raises(UnreadableText):
        read_result(text)


@pytest.mark.parametrize("text", ["- 5", "+ 5", "< - 5", ">= + 5"])
def test_a_sign_apart_from_its_digits_is_read_only_in_a_range(text: str) -> None:
    # Quest prints a Z-score bound that way; no lab prints a result that way, so "- 5" may be a typo for "5" as well as "-5".
    with pytest.raises(UnreadableText):
        read_result(text)


@pytest.mark.parametrize(
    ("range_text", "result_text", "expected"),
    [
        # Urine microscopy prints a count per high-power field as a span against a cutoff.
        ("< OR = 5 /HPF", "0-2", "in_range"),
        ("< OR = 5 /HPF", "3 - 5", "in_range"),  # 5 itself is in "< OR = 5"
        ("< OR = 5 /HPF", "6-10", "above"),
        ("< OR = 5 /HPF", "4-8", "above"),  # 8 is above 5, though 4 is not
        ("< 5", "4-5", "above"),  # 5 is not under "< 5"
        ("< OR = 5 /HPF", "0.5-1.5", "in_range"),
        # The low end on the range's low bound is in range when the bound takes it in, and below when it does not.
        ("2 - 10", "2-4", "in_range"),
        ("(2,10]", "2-4", "below"),
        ("2 - 10", "1-3", "below"),
        ("2 - 10", "0-20", "above"),  # past both bounds: a counted finding is judged by its upper limit
        # Equal ends are the one count.
        ("< OR = 5 /HPF", "1-1", "in_range"),
        ("< OR = 5 /HPF", "6-6", "above"),
        # A span is a number of the range's unit, so it is judged only against a numeric range.
        (None, "0-1", "no_range"),
        ("NEGATIVE", "0-1", "indeterminate"),
        ("1:40", "0-1", "indeterminate"),
    ],
)
def test_a_span_of_counts_is_flagged_by_its_highest_count_then_its_lowest(range_text: Optional[str], result_text: str, expected: str) -> None:
    assert flag(result_text, range_text) == expected


def test_a_span_of_counts_is_read_as_every_count_from_its_low_end_to_its_high_end() -> None:
    assert read_result("0 - 2") == Reading(span=Span(under(D("0")), over(D("2"))), number=D("0"), counted=True)
    assert read_result("1-1") == Reading(span=Span(under(D("1")), over(D("1"))), number=D("1"), counted=True)
    assert read_result("1").counted is False and read_result("<1").counted is False


def test_a_span_of_counts_whose_ends_are_out_of_order_is_refused() -> None:
    with pytest.raises(UnreadableText) as refused:
        read_result("2-1")
    assert str(refused.value) == "a span of counts must run from its lower count to its higher one"


@pytest.mark.parametrize("text", ["<0-1", "0-<1", ">=0-1", "-1-2", "1--2", "+1-2", "1-2e1", "1.-2", ".5-1", "0-1 H", "0-1-2", "0-", "0 -  "])
def test_a_span_with_a_censored_signed_or_marked_end_is_refused(text: str) -> None:
    with pytest.raises(UnreadableText):
        read_result(text)


def test_a_bad_range_is_refused_before_the_result_is_read() -> None:
    with pytest.raises(UnreadableText, match="not a range this app reads"):
        flag("@@", "abc")
    with pytest.raises(UnreadableText, match="not a result this app reads"):
        flag("@@", None)


def test_exact_decimals_are_compared_beyond_what_a_float_keeps() -> None:
    # As floats, both of these results equal 65.0 and would be flagged in range.
    assert flag("64.99999999999999999", "65 - 99") == "below"
    assert flag("65.00000000000000001", "<= 65") == "above"
    assert flag("999999999999.99999999", "< 1e12") == "in_range"
    # R5: 1e400 against "< 1e401" was in_range; a number above 1e12 is now refused, in a result and in a range.
    for result_text, range_text in (("1e400", "< 1e401"), ("1e400", "< 5"), ("5", "< 1e401"), ("1000000000000.00001", "> 0")):
        with pytest.raises(UnreadableText, match="a number is too large to read"):
            flag(result_text, range_text)


def test_digits_from_other_scripts_are_read_as_numbers() -> None:
    # Python's own number readers take these, and so did the app before it had its own reader.
    assert flag("\u0663", "<\u0665") == "in_range"
    assert flag("\u0665", "<\u0665") == "above"


# ---------------------------------------------------------------------------
# The parts
# ---------------------------------------------------------------------------


def test_a_cut_is_a_rank_a_number_and_a_side() -> None:
    assert under(D("5")) == (0, D("5"), -1)
    assert over(D("5")) == (0, D("5"), 1)
    assert LOWEST == (-1, D("0"), 0)
    assert HIGHEST == (1, D("0"), 0)


def test_what_was_read_cannot_be_changed_afterwards() -> None:
    span = Span(LOWEST, HIGHEST)
    with pytest.raises(dataclasses.FrozenInstanceError):
        span.end = LOWEST  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        read_range("<20").kind = "none"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        read_result("<20").number = D("1")  # type: ignore[misc]


def test_cuts_order_under_before_over_and_ends_outside_everything() -> None:
    five = D("5")
    assert LOWEST < under(five) < over(five) < HIGHEST
    assert over(D("4.999")) < under(five)
    assert under(D("-1e30")) > LOWEST and over(D("1e30")) < HIGHEST
    assert under(D("5.0")) == under(D("5.00"))


@pytest.mark.parametrize(("start", "end"), [(over(D("5")), under(D("5"))), (under(D("5")), under(D("5"))), (HIGHEST, LOWEST), (over(D("6")), under(D("5")))])
def test_a_span_with_no_room_for_a_number_is_refused(start: object, end: object) -> None:
    with pytest.raises(UnreadableText, match="a range must leave room for at least one number"):
        Span(start, end)  # type: ignore[arg-type]


def test_one_sided_refuses_a_sign_it_does_not_know() -> None:
    with pytest.raises(UnreadableText, match="unknown comparison sign '='"):
        one_sided("=", D("1"))


def test_the_scanner_moves_only_when_it_finds_its_part() -> None:
    scan = Scanner("<= 12.5e")
    assert scan.take_sign(("<", "<=")) == "<"
    scan.at = 0
    assert scan.take_sign(("<=", "<")) == "<="
    assert scan.take_number() is None and scan.at == 2
    assert scan.take_space() and not scan.take_space()
    assert scan.take_number() == D("12.5") and scan.peek() == "e"
    assert not scan.done() and scan.take("e") and scan.done() and scan.peek() == ""
    assert Scanner("x").take("y") is False and Scanner("x").take("x") is True
    assert Scanner("-").take_number() is None
    assert Scanner(".").take_number() is None
    assert Scanner("-.").take_number() is None
    after_dot = Scanner("7.x")
    assert after_dot.take_number() == D("7") and after_dot.peek() == "x"
    exponent = Scanner("2e-3-4")
    assert exponent.take_number() == D("0.002") and exponent.peek() == "-"
    signless = Scanner("2e-")
    assert signless.take_number() == D("2") and signless.peek() == "e"


def test_or_equal_is_taken_whole_or_the_place_stays() -> None:
    spaced = Scanner("> OR = 400")
    assert spaced.take(">") and spaced.take_space() and spaced.take_or_equal() and spaced.at == 7
    tight = Scanner("or=5")
    assert tight.take_or_equal() and tight.at == 3
    other = Scanner("400")
    assert other.take_or_equal() is False and other.at == 0
    no_equals = Scanner("> OR 400")
    assert no_equals.take(">") and no_equals.take_space()
    with pytest.raises(UnreadableText, match='^the letters "OR" after a comparison sign must be followed by "="$'):
        no_equals.take_or_equal()
    assert no_equals.at == 2
    word = Scanner("ORANGE")
    with pytest.raises(UnreadableText, match='^the letters "OR" after a comparison sign must be followed by "="$'):
        word.take_or_equal()
    assert word.at == 0


def test_a_count_is_digits_with_a_point_only_between_digits() -> None:
    fraction = Scanner("0.5-")
    assert fraction.take_count() == D("0.5") and fraction.peek() == "-"
    bare_point = Scanner("5.-")
    assert bare_point.take_count() == D("5") and bare_point.peek() == "."
    for text in ("-1", "+1", ".5", "x"):
        scan = Scanner(text)
        assert scan.take_count() is None and scan.at == 0


def test_a_titer_is_taken_only_when_it_runs_to_the_end() -> None:
    whole = Scanner(" 1 : 80")
    assert whole.take_titer() == D("80") and whole.done()
    for text in ("1:80 x", "1;80", "2:80", "1:", "1"):
        scan = Scanner(text)
        assert scan.take_titer() is None and scan.at == 0


def test_a_number_too_large_for_decimal_arithmetic_is_refused() -> None:
    with pytest.raises(UnreadableText, match="a number is too large to read"):
        read_result("1e9999999999999999999")


def test_judge_refuses_a_numeric_range_without_its_span() -> None:
    with pytest.raises(ValueError, match="a numeric range needs a span"):
        judge(read_result("5"), Reference("numeric"))


def test_an_expected_word_counts_only_after_a_space() -> None:
    """Found by the diff mutation run of 2026-12-07: no test failed when the space was dropped from the check."""
    assert read_range("<10 NEGATIVE") == Reference("numeric", one_sided("<", D("10")), "NEGATIVE")
    with pytest.raises(UnreadableText, match="text runs on after the number"):
        read_range("<10NEGATIVE")
    assert read_range("<10 xNEGATIVE") == Reference("numeric", one_sided("<", D("10")))  # a unit that ends like a word


# ---------------------------------------------------------------------------
# The word lists, typed here a third time (the app and the answer key each type them once).
# A review on 2026-12-08 added POS to the "nothing found" words on both sides and a mark C
# to the lab's marks, and no test failed.
# ---------------------------------------------------------------------------


def test_the_word_lists_are_exactly_these() -> None:
    import app.flagging as rule

    assert rule.NOTHING_FOUND == frozenset({"NEG", "NEGATIVE", "NONESEEN", "NOTDETECTED", "NONEDETECTED", "NONREACTIVE", "ABSENT"})
    assert rule.SOMETHING_FOUND == frozenset({"POSITIVE", "DETECTED", "REACTIVE", "PRESENT", "ABNORMAL"})
    assert rule.EXPECTED_SPELLINGS == frozenset({"NEGATIVE", "NONESEEN", "NOTDETECTED", "NONREACTIVE", "ABSENT", "NORMAL", "YELLOW", "CLEAR", "A"})
    assert rule.EXPECTED_WORDS == ("NEGATIVE", "NONE SEEN", "NOT DETECTED", "NON-REACTIVE", "NONREACTIVE", "ABSENT", "NORMAL")
    assert rule.CALCULATED_MARK == " (CALC)"
    assert not rule.NOTHING_FOUND & rule.SOMETHING_FOUND
    assert sorted(rule.NO_RESULT_CODES) == [
        "CANCELED", "CANCELLED", "DNR", "HEMOLYZED", "INVALID", "NOT PERFORMED", "PENDING", "QNS", "QUANTITY NOT SUFFICIENT",
        "SEE COMMENT", "SEE NOTE", "SPECIMEN REJECTED", "TEST NOT PERFORMED", "TNP",
    ]
    assert sorted(rule.NOT_A_UNIT) == [
        "ABOVE", "AND", "BELOW", "GREATER", "HIGHER", "IF", "LESS", "LIMIT", "LIMITS", "LOWER", "MORE", "NORMAL", "NOT", "OR", "OVER",
        "RANGE", "THAN", "TO", "UNDER", "UPPER", "X",
    ]


def test_the_labs_marks_are_exactly_these_six() -> None:
    letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    one = [c for c in letters + "*#!?+%" if _reads(f"450 {c}") and c != "+"]
    two = [a + b for a in letters + "*" for b in letters + "*" if _reads(f"450 {a}{b}")]
    assert (one, two) == (["A", "H", "L", "*"], ["HH", "LL"])
    assert [c for c in letters.lower() if _reads(f"450 {c}")] == ["a", "h", "l"]
    assert not any(_reads(f"450 {a}{b}{c}") for a in "HLA*" for b in "HLA*" for c in "HLA*")
    # After a censored number the same six marks are read, beside the words the lists above name.
    assert [c for c in letters + "*#!?" if _reads(f"<5 {c}")] == ["A", "H", "L", "*"]
    assert [a + b for a in letters for b in letters if _reads(f"<5 {a}{b}")] == ["HH", "LL"]


def _reads(text: str) -> bool:
    try:
        read_result(text)
    except UnreadableText:
        return False
    return True


@pytest.mark.parametrize(
    ("text", "mark"),
    [("450 H", "H"), ("450 h", "H"), ("450 HH", "HH"), ("450 Hh", "HH"), ("3 L", "L"), ("3 ll", "LL"), ("7 A", "A"), ("7 a", "A"), ("7 *", "*"), ("<5 H", "H"), (">5 ll", "LL"), ("<=5 *", "*"),
     ("450", None), ("<5", None), ("<5 NEG", None), ("300+", None), ("1:80", None), ("NEGATIVE", None)],
)
def test_the_labs_mark_stays_on_the_reading(text: str, mark: Optional[str]) -> None:
    assert read_result(text).mark == mark


@pytest.mark.parametrize(
    ("text", "found"),
    [("<20 DETECTED", True), ("<1.0 positive", True), (">5 Reactive", True), ("<5 PRESENT", True), ("<5 ABNORMAL", True),
     ("<20 NOT DETECTED", False), ("<1.0 NEG", False), ("<5", False), ("<5 H", False), ("450", False), ("POSITIVE", False),
     ("<20 DETECTED.", True), ("<20 Re-active", True), ("<0.90 NON-REACTIVE", False), ("<1.0 NEGATIVE.", False), ("<1.0 none-seen", False),
     ("<5 N-EG", False), ("<5 D-ETECTED", True), ("<5 N EG.", False)],
)
def test_a_word_after_a_censored_number_that_says_something_was_found_is_kept(text: str, found: bool) -> None:
    assert read_result(text).found is found


def test_dropping_the_sign_keeps_the_mark_and_the_word() -> None:
    assert read_result("<5 H").as_bare_number() == read_result("5 H")
    assert read_result("<20 DETECTED").as_bare_number().found is True


def test_a_number_with_a_seven_digit_exponent_is_refused_and_raises_nothing_else() -> None:
    for text in ("1e1000000", "-1e1000000", "1e999999999", "<1e1000000", "1e1000000 H", "1e1000000+"):
        with pytest.raises(UnreadableText, match="a number is too large to read"):
            read_result(text)
    for text in ("0 - 1e1000000", "< 1e1000000", "[5,1e1000000]", "-1e1000000 - 5"):
        with pytest.raises(UnreadableText, match="a number is too large to read"):
            read_range(text)
    assert flag("1e-1000000", "> 0") == "in_range"
    assert flag("-1e-1000000", "> 0") == "below"
