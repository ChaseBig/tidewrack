"""The app's classifier and the answer key's, compared case by case.

app/flagging.py and oracles/ are two separate implementations of one rule: the app scans
characters and compares exact decimals, and the answer key matches regular expressions
and compares floats. This file feeds both the same range text and result text and fails
on any case where they give different answers.

Cases per run:

- 6,732 fixed cases: every pair from 68 range texts and 99 result texts (GRID).
- 544 fixed cases: every pair from the 68 range texts and 8 results written with Quest's "OR =" (OR_EQUAL_RESULTS).
- 14 fixed cases with the flag typed by hand (OR_EQUAL_FLAGS) and 10 that both sides must refuse (OR_EQUAL_REFUSALS).
  10 and 2 of them are among the 544; the other 12 use a range or a result the 544 do not hold.
- 2,000 generated cases (more than 1,500 distinct) built from range and result forms, with numbers placed on and
  beside the bounds and one stray character added to some texts.
- 1,000 generated cases built from the forms the rule change of 2026-12-07 is about: codes for "no result",
  other spellings of the expected words, words that say something was found, titers, dipstick grades, numbers
  around 1e12, numbers with the lab's own abnormal mark, words after a range that are not a unit and a second
  expected word.
- 2,000 generated cases of short text over the characters ranges and results are made of.
- 1,000 generated spans of counts ("0-2", "6 - 10") whose ends sit around the bounds of a range in the forms Quest
  prints ("< OR = 5 /HPF", "2 - 10"), with the ends in order, equal or reversed.

The generated cases come from Hypothesis with a fixed seed, so every run sees the same
ones. KNOWN_DIFFERENCES lists the inputs where the two are known to differ and why; the
generators stay off that ground.

The last tests plant a bug on each side in turn. A bug in the app's reader fails the
answer-key check that tests/api/test_api.py runs. A bug in the answer key's parser or
classifier is reported as a disagreement here and as a committed answer table that no
longer equals a rebuild; once the table is rewritten, the seeded members' expectations
move and the answer-key check fails. Before the app had its own reader, both moved
together and every one of these comparisons passed.

The seeded members take every expectation from generator/answer_table.json, which the
oracles wrote (ADR 0003). The generator has a range reader of its own, and one test
plants the same bug there: that reader chooses which texts are seeded and judges none,
so the seeding refuses the text it newly seeds and no expectation moves.
"""

from __future__ import annotations

import math
import os
import re
import subprocess
import sys
import tempfile
from decimal import Decimal
from pathlib import Path
from typing import Optional

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

import app.flagging as flagging
import generator.range_text as generator_ranges
import oracles.ranges as key_ranges
import oracles.results as key_results
from app.logic import result_flag
from app.main import create_app
from app.store import seeded_store
from generator import answer_table, oracle_calls
from generator.range_text import Bounds
from tests.api.checks import results_match_answer_key
from tests.generator.test_range_text import catalog_range_disagreements

REPO = Path(__file__).resolve().parents[2]
REFUSED = "refused"
FLAGS = {"in_range", "above", "below", "qualitative_match", "qualitative_mismatch", "no_range", "indeterminate"}

Case = tuple[Optional[str], str]


def app_says(range_text: Optional[str], result_text: str) -> str:
    try:
        return flagging.flag(result_text, range_text)
    except (ValueError, TypeError):
        return REFUSED


def key_says(range_text: Optional[str], result_text: str) -> str:
    try:
        return key_results.classify(key_results.parse_result(result_text), key_ranges.parse_range(range_text)).value
    except (ValueError, TypeError):
        return REFUSED


def disagreements(cases: list[Case]) -> list[tuple[Optional[str], str, str, str]]:
    """(range, result, the app's answer, the answer key's answer) for every case where the two differ."""
    return [(r, v, a, k) for r, v in cases if (a := app_says(r, v)) != (k := key_says(r, v))]


RANGES: list[Optional[str]] = [
    # No range.
    None, "", "   ",
    # Expected words.
    "NEGATIVE", "negative", "NONE SEEN", "Not Detected", "NON-REACTIVE", "NONREACTIVE", "ABSENT", "NORMAL",
    # Two numbers. The first six are the forms the synthetic catalog uses.
    "65 - 99", "0.40-4.50", "0.60 - 1.29", "250 - 1100", "30 - 100", "16 - 232",
    "65-99", "4.6 - 20.6 mcg/dL", "55 - 335 % by wt", "-2.5 - 2.5", "-10 - -5", "0 - 1e+06", "20 - 20",
    # One cutoff.
    "<20", "< 20", "<= 20", "=< 20", "< OR = 20", "< 5.7", "< 1.0", "<2.5E3", "< -1",
    "> 20", ">= 20", "=> 20", "> OR = 20", "> OR = 40 mg/dL", "> -2.5",
    # Titers.
    "1:40", "<1:40", "<=1:40", ">1:40", ">=1:40",
    # Brackets.
    "(,20)", "(,20]", "[20,]", "(20,]", "[5,20]", "[5,20)", "(5,20]", "(5,20)",
    # A cutoff with its expected word.
    "<1.0 NEGATIVE", "<20 NOT DETECTED", "<20 NORMAL", "5 - 20 NEGATIVE",
    # Quest forms from the sample data, read by both sides since 2026-12-12.
    "2.0 - 5.0 (calc)", "< 76 mg/dL (calc)", "-3.7 - + 3.7 SD", "< OR = 12 /HPF", "YELLOW", "Clear", "A",
    # Text neither side reads. The fourth is an en dash, which labs print and neither side takes. The last says "or
    # equal" twice, and both sides refuse a sign that arrives garbled.
    "abc", "5 to 10", "9 - 3", "3.5\u20135.0", "<= OR = 20 mg/dL",
]

RESULTS: list[str] = [
    # Plain numbers, on and beside the bounds above.
    "19.99", "20", "20.0", "20.01", "2e1", "0", "0.4", "0.6", "1", "1.0", "1.29", "1.3", "4.5", "4.50", "4.51", "5", "5.0", "5.40",
    "5.7", "16", "30", "39", "40", "41", "64", "64.99", "65", "82", "99", "99.01", "100", "232", "250", "1100", "1101", "2500",
    "1e6", "1000001", "-1", "-2.5", "-2.51", "-5", "-10", "-11", "+20",
    # Censored numbers.
    "<20", "< 20", "<=20", ">20", ">=20", "20+", "<5", "<=5", ">5", ">=5", "<0.5", "<1.0 NEG", "<1.0", ">100", ">300", "<65", ">99", "<-1", ">-2.5", "<=-10",
    # Titers.
    "1:20", "1:40", "1:80", "1 : 40", "<1:40", "<=1:40", ">1:40", ">=1:40",
    # Words.
    "NEGATIVE", "negative", "NEG", "NONE SEEN", "NOT DETECTED", "NON-REACTIVE", "NONREACTIVE", "ABSENT", "NORMAL", "POSITIVE", "DETECTED", "RH(D) POSITIVE",
    # Quest forms from the sample data: urine color and LDL pattern, dipstick grades and allergy classes.
    "YELLOW", "A", "1+", "3+", "0/1", "2/3",
    # Text neither side reads.
    "", "@@", "12..3", "5 mg", "<", "1+ POSITIVE", "\u22645", "5,0",
]

GRID: list[Case] = [(r, v) for r in RANGES for v in RESULTS]


def test_the_fixed_cases_agree() -> None:
    assert (len(RANGES), len(RESULTS), len(GRID)) == (68, 99, 6732)
    assert disagreements(GRID) == []


def test_the_fixed_cases_reach_every_answer() -> None:
    """A comparison in which both sides refuse everything would also pass, so count the answers."""
    answers = [app_says(r, v) for r, v in GRID]
    assert set(answers) == FLAGS | {REFUSED}
    counts = {answer: answers.count(answer) for answer in sorted(set(answers))}
    # The rule change after the review of 2026-12-07 moved 555 of these cases. R5: 241 pairs of
    # a titer result with a numeric range and 290 pairs of a plain number with a titer range
    # went from above, below or in_range to indeterminate. R2: 13 pairs with ABSENT on one
    # side went from mismatch to match. R3: against a cutoff that carries a word, 8 pairs with
    # POSITIVE or DETECTED went from indeterminate to mismatch and 3 with ABSENT to match.
    # The review of 2026-12-12 moved 88 more, the 8 "nothing found" results against the 11 cutoffs with no lower end
    # that take zero in, from indeterminate to in_range. It added 7 ranges and 6 results, 1,059 cases: 119 above,
    # 22 below, 103 in_range, 623 indeterminate, 18 no_range, 2 match, 92 mismatch and 80 refused.
    # All 99 pairs on the range "<= OR = 20 mg/dL" are among the 999 refused. Read as "<= 20" they would be 23 above,
    # 44 in_range, 24 indeterminate and 8 refused, as the 99 pairs on "<= 20" are.
    assert counts == {
        "above": 927,
        "below": 715,
        "in_range": 1006,
        "indeterminate": 2590,
        "no_range": 273,
        "qualitative_match": 83,
        "qualitative_mismatch": 139,
        "refused": 999,
    }


# Quest's inclusive bound in a result, written as it is in a range: "> OR = 400". unverified: that Quest prints it in a
# result; 38 of the ranges in tests/target/replay_ranges_on_details/requisitions.json have the form and none of its 688
# results does. No result in GRID is written this way. These are kept out of RESULTS so the counts pinned on GRID stay as they are. Both
# sides refuse three of them: the fifth says "or equal" twice, the sixth has no "=" and the seventh is a titer.
OR_EQUAL_RESULTS = ["> OR = 20", "< OR = 20", ">OR=20", "> or = 5", "<= OR = 5", "> OR 20", "> OR = 1:40", "< OR = 20 NEG"]
# (range, result, the flag typed by hand). The first ten rows are five pairs. The two rows of a pair differ only in
# whether the range takes its bound in. A reader that drops the "OR =" and keeps the bare "<" or ">" calls both rows in
# range, so the second row of each pair is the one that catches it. The four rows after them are the form against a
# two-sided range, a word and no range.
OR_EQUAL_FLAGS: list[tuple[Optional[str], str, str]] = [
    ("> OR = 20", "> OR = 20", "in_range"),
    ("> 20", "> OR = 20", "indeterminate"),
    ("<= 20", "< OR = 20", "in_range"),
    ("< 20", "< OR = 20", "indeterminate"),
    (">= 20", ">OR=20", "in_range"),
    ("> 20", ">OR=20", "indeterminate"),
    (">= 5", "> or = 5", "in_range"),
    ("> 5", "> or = 5", "indeterminate"),
    ("< OR = 20", "< OR = 20 NEG", "in_range"),
    ("< 20", "< OR = 20 NEG", "indeterminate"),
    ("65 - 99", "> OR = 400", "above"),
    ("65 - 99", "< OR = 64.9", "below"),
    ("NEGATIVE", "> OR = 20", "indeterminate"),
    (None, "> OR = 20", "no_range"),
]
# (range, result). "OR" with no "=", a titer after the words, and "OR =" after a sign that has its own "=", in a result
# and in a range. Each of the last seven would be in range, above or below if the extra "OR =" were ignored.
OR_EQUAL_REFUSALS: list[tuple[Optional[str], str]] = [
    ("65 - 99", "> OR 20"),
    ("65 - 99", "> OR = 1:40"),
    ("<1:40", "< OR = 1:40"),
    ("<= 5", "<= OR = 5"),
    ("65 - 99", ">= OR = 400"),
    ("65 - 99", "<=OR=64.9"),
    ("<= OR = 5", "4"),
    (">= OR = 20", "25"),
    ("=< OR = 5", "4"),
    ("=> or = 20 mg/dL", "25"),
]


def test_both_sides_read_or_equal_in_a_result() -> None:
    assert disagreements([(r, v) for r in RANGES for v in OR_EQUAL_RESULTS]) == []


@pytest.mark.parametrize(("range_text", "result_text", "flag"), OR_EQUAL_FLAGS, ids=[f"{v} against {r}" for r, v, _ in OR_EQUAL_FLAGS])
def test_both_sides_give_the_typed_flag_for_or_equal_in_a_result(range_text: Optional[str], result_text: str, flag: str) -> None:
    assert (app_says(range_text, result_text), key_says(range_text, result_text)) == (flag, flag)


@pytest.mark.parametrize(("range_text", "result_text"), OR_EQUAL_REFUSALS, ids=[f"{v} against {r}" for r, v in OR_EQUAL_REFUSALS])
def test_both_sides_refuse_or_with_no_equals_a_titer_after_it_or_a_sign_that_says_or_equal_twice(
    range_text: Optional[str], result_text: str
) -> None:
    assert (app_says(range_text, result_text), key_says(range_text, result_text)) == (REFUSED, REFUSED)


def _flag_through_the_app(range_text: Optional[str], result_text: str, faults: frozenset[str]) -> str:
    """The flag as the results route computes it, through app.logic.result_flag."""
    try:
        got = result_flag({"id": "r", "testResult": result_text, "questReferenceRange": range_text}, faults)
    except (ValueError, TypeError):
        return REFUSED
    assert got is not None
    return got


def _key_with_the_sign_dropped(range_text: Optional[str], result_text: str) -> str:
    """What the naive_censor fault did when the app classified with oracles/: on a numeric
    range, the result's "<" or ">" is dropped and the bare number is compared. A titer stays
    a titer, so the fault does not turn it into a number of the range's unit (R5)."""
    try:
        rng = key_ranges.parse_range(range_text)
        parsed = key_results.parse_result(result_text)
        if parsed.value is not None and rng.kind is key_ranges.RangeKind.NUMERIC:
            parsed = key_results.Result(value=parsed.value, measure=parsed.measure)
        return key_results.classify(parsed, rng).value
    except (ValueError, TypeError):
        return REFUSED


def test_the_results_route_function_gives_the_same_flags_as_before() -> None:
    assert [(r, v) for r, v in GRID if _flag_through_the_app(r, v, frozenset()) != key_says(r, v)] == []
    assert result_flag({"id": "r", "testResult": None, "questReferenceRange": "<20"}, frozenset()) is None


def test_the_naive_censor_fault_changes_the_same_flags_as_before() -> None:
    on = frozenset({"naive_censor"})
    assert [(r, v) for r, v in GRID if _flag_through_the_app(r, v, on) != _key_with_the_sign_dropped(r, v)] == []
    changed = [(r, v) for r, v in GRID if _flag_through_the_app(r, v, on) != _flag_through_the_app(r, v, frozenset())]
    assert ("<20", "<20") in changed and ("<1:40", "<1:40") not in changed
    # 450 before the rule change of 2026-12-07. The 88 that left are a censored titer against a
    # numeric range, such as ("65 - 99", "<1:40"): R5 leaves it indeterminate with the fault on or off.
    assert ("65 - 99", "<1:40") not in changed
    # 362 before 2026-12-12. The 33 that joined are censored results against the Quest ranges added to the grid then.
    # 7 pairs on "<= OR = 20 mg/dL" would be among them if that range were read as "<= 20" ("20+", "<65", ">-2.5", ">20",
    # ">5", ">=20" and ">=5"); it is refused with the fault on or off, so none is.
    assert len(changed) == 388


def test_the_naive_censor_fault_reaches_or_equal_in_a_result() -> None:
    """With the sign and its "OR =" dropped, 5 is not under 5 and 20 is not over 20; clean, each may be the bound itself."""
    on = frozenset({"naive_censor"})
    assert (_flag_through_the_app("< 5", "< OR = 5", on), _flag_through_the_app("< 5", "< OR = 5", frozenset())) == ("above", "indeterminate")
    assert (_flag_through_the_app("> 20", "> OR = 20", on), _flag_through_the_app("> 20", "> OR = 20", frozenset())) == ("below", "indeterminate")
    cases = [(r, v) for r in RANGES for v in OR_EQUAL_RESULTS]
    assert [(r, v) for r, v in cases if _flag_through_the_app(r, v, on) != _key_with_the_sign_dropped(r, v)] == []


# ---------------------------------------------------------------------------
# Generated cases
# ---------------------------------------------------------------------------

UNITS = ["", "", " mg/dL", " % by wt", " /HPF", " mcg/dL", " x10E3/uL", " U/L", " SD", " (calc)", " mg/dL (calc)"]
WORDS = ["NEGATIVE", "NONE SEEN", "NOT DETECTED", "NON-REACTIVE", "NONREACTIVE", "ABSENT", "NORMAL"]
STRAY = "0123456789<>=+-.,:[]() eEORxN%/\t"
gap = st.sampled_from(["", " "])


def spellings(mantissa: int, places: int) -> list[str]:
    """One number, mantissa / 10**places, written the ways a feed can write it."""
    plain = format(Decimal(mantissa).scaleb(-places), "f")
    out = [plain, plain, plain + ("0" if "." in plain else ".0"), f"{mantissa}e-{places}", f"{mantissa}E-{places}"]
    if mantissa >= 0:
        out.append("+" + plain)
    if plain.startswith("0."):
        out.append(plain[1:])
    if "." not in plain:
        out.append(plain + ".")
    return out


def bound_spellings(mantissa: int, places: int) -> list[str]:
    """The spellings of a range bound: those of any number, and the sign apart from the digits, as Quest prints the
    bounds of a Z score ("-3.7 - + 3.7 SD")."""
    out = spellings(mantissa, places)
    plain = out[0]
    return out + ["- " + plain[1:] if plain.startswith("-") else "+ " + plain]


@st.composite
def numbers_near(draw: st.DrawFn, anchors: list[int], places: int) -> str:
    mantissa = draw(st.sampled_from(anchors)) + draw(st.sampled_from([0, 0, 0, 1, -1, 3, -3, 40, -40]))
    return draw(st.sampled_from(spellings(mantissa, places)))


@st.composite
def cases(draw: st.DrawFn) -> Case:
    places = draw(st.sampled_from([0, 0, 1, 2]))
    low = draw(st.integers(-300, 300))
    high = low + draw(st.sampled_from([0, 1, 5, 20, 20, 200, -3]))
    lo = draw(st.sampled_from(bound_spellings(low, places)))
    hi = draw(st.sampled_from(bound_spellings(high, places)))
    unit = draw(st.sampled_from(UNITS))
    sign = draw(st.sampled_from(["<", "<=", ">", ">=", "=<", "=>"]))
    dilution = draw(st.sampled_from([10, 20, 40, 80, 160]))
    form = draw(st.sampled_from(["none", "word", "between", "cutoff", "or_equal", "titer", "bracket", "labelled"]))
    range_text: Optional[str]
    if form == "none":
        range_text = draw(st.sampled_from([None, "", " "]))
    elif form == "word":
        range_text = draw(st.sampled_from(WORDS + [w.lower() for w in WORDS]))
    elif form == "between":
        range_text = f"{lo}{draw(gap)}-{draw(gap)}{hi}{unit}"
    elif form == "cutoff":
        range_text = f"{sign}{draw(gap)}{lo}{unit}"
    elif form == "or_equal":
        # Quest's words after a bare sign seven times in eight. The eighth keeps the sign as drawn, and with its own "="
        # that is the text both sides refuse for saying "or equal" twice.
        bare = "<" if "<" in sign else ">"
        range_text = f"{draw(st.sampled_from([bare] * 7 + [sign]))}{draw(gap)}{draw(st.sampled_from(['OR', 'or']))}{draw(gap)}={draw(gap)}{lo}{unit}"
    elif form == "titer":
        range_text = f"{draw(st.sampled_from(['', '<', '<=', '>', '>=']))}{draw(gap)}1{draw(gap)}:{draw(gap)}{dilution}"
    elif form == "bracket":
        left = draw(st.sampled_from([lo, lo, ""]))
        right = draw(st.sampled_from([hi, hi, ""]))
        range_text = f"{draw(st.sampled_from('[('))}{draw(gap)}{left}{draw(gap)},{draw(gap)}{right}{draw(gap)}{draw(st.sampled_from('])'))}"
    else:
        range_text = f"<{draw(gap)}{lo}{unit} {draw(st.sampled_from(WORDS))}"

    anchors = [low, high, dilution] if places == 0 else [low, high]
    number = draw(numbers_near(anchors, places))
    kind = draw(st.sampled_from(["plain", "plain", "censored", "censored", "plus", "titer", "word"]))
    if kind == "plain":
        result_text = number
    elif kind == "censored":
        result_text = f"{draw(st.sampled_from(['<', '<=', '>', '>=', '< OR = ', '> OR = ', '>OR=']))}{draw(gap)}{number}{draw(st.sampled_from(['', '', ' NEG', ' not detected']))}"
    elif kind == "plus":
        result_text = f"{number}{draw(gap)}+"
    elif kind == "titer":
        result_text = f"{draw(st.sampled_from(['', '', '<', '>=']))}1:{draw(st.sampled_from([dilution, dilution * 2, dilution // 2]))}"
    else:
        result_text = draw(st.sampled_from(["NEGATIVE", "neg", "None Seen", "NOT DETECTED", "NON-REACTIVE", "ABSENT", "NORMAL", "POSITIVE", "DETECTED"]))

    # One stray character in one text out of four, so near misses are compared as well.
    if range_text and draw(st.integers(0, 3)) == 0:
        at = draw(st.integers(0, len(range_text)))
        range_text = range_text[:at] + draw(st.sampled_from(STRAY)) + range_text[at:]
    if draw(st.integers(0, 3)) == 0:
        at = draw(st.integers(0, len(result_text)))
        result_text = result_text[:at] + draw(st.sampled_from(STRAY)) + result_text[at:]
    return range_text, result_text


def run_generated(strategy: st.SearchStrategy[Case], examples: int) -> list[Case]:
    seen: list[Case] = []

    @settings(max_examples=examples, derandomize=True, deadline=None, database=None, suppress_health_check=list(HealthCheck))
    @given(case=strategy)
    def compare(case: Case) -> None:
        range_text, result_text = case
        # A float cannot carry more than 15 digits or an exponent past 308 (KNOWN_DIFFERENCES).
        for text in (range_text or "", result_text):
            assume(sum(c.isdigit() for c in text) <= 15 and not re.search(r"[eE][+-]?\d{3}", text))
        seen.append(case)
        assert app_says(range_text, result_text) == key_says(range_text, result_text), case

    compare()
    return seen


# The floors hold for the strategy, not for one draw. cases() at 2,000 examples, under @seed(0) to @seed(39) with
# derandomize off, gave 1,638 to 1,697 distinct cases and these counts read by both sides: 1060 989 1040 1040 1029
# 1063 1044 1083 1037 1081 969 1050 1058 975 999 1025 1016 987 1030 1050 1085 1074 1008 1055 1032 1055 1020 1027 1012
# 1011 1060 945 1054 993 1020 984 1004 1078 1033 996 (mean 1,029, standard deviation 34). The floor of 900 is the
# lowest of the 40 less 45, 3.8 deviations under the mean. Without the cases whose range or result holds "OR =", the
# same draws read 710 to 825, so a change that makes both sides refuse every "OR =" text, which no comparison of the
# two can see, falls under the floor on each of the 40.
READ_BY_BOTH_FLOOR = 900


def test_generated_ranges_and_results_agree() -> None:
    seen = run_generated(cases(), 2000)
    assert len(seen) == 2000
    both_read = sum(app_says(r, v) != REFUSED for r, v in set(seen))
    assert len(set(seen)) >= 1500 and both_read >= READ_BY_BOTH_FLOOR, (len(set(seen)), both_read)


# The forms the rule change of 2026-12-07 is about. test_flag_rule_cases.py states the flag
# for each form by hand. This strategy only checks that the two sides agree on many of them.
RULE_WORDS = ["TNP", "QNS", "DNR", "SEE NOTE", "See Comment", "PENDING", "CANCELLED", "Canceled", "NOT PERFORMED", "Test Not Performed", "QUANTITY NOT SUFFICIENT",
              "SPECIMEN REJECTED", "HEMOLYZED", "INVALID", "NEGATIVE", "NEG", "NON REACTIVE", "Non-Reactive", "Nonreactive", "NONE SEEN", "none-seen", "NONE DETECTED",
              "NOT DETECTED", "ABSENT", "NORMAL", "POSITIVE", "DETECTED", "REACTIVE", "PRESENT", "ABNORMAL", "TRACE", "EQUIVOCAL", "RH(D) POSITIVE",
              "YELLOW", "CLEAR", "AMBER", "A", "B", "0/1", "2/3"]
RULE_NUMBERS = ["1+", "2+", "3+", "4+", "3 +", "5+", "0+", "10+", "3.0+", "1:80", "1:20", "<1:40", ">=1:160", "30", "<20", "0.5", "5", "150",
                "1e12", "1e13", "-1e13", "999999999999", "1000000000001", "1e400", ">1e12", "<1e13",
                "450 H", "3.1 L", "70 HH", "2 LL", "7.2 A", "70 *", "450 N", "450H", "70 H L",
                "450 C", "5.4 H", "20 A", "20 *", "5 L", "<5 H", ">50 H", "<5 *", "1e1000000", "-1e1000000", "1e-1000000",
                "<20 DETECTED", "<1.0 POSITIVE", "<5 NEG", "<20 not detected", "<5 mg", "<5 EQUIVOCAL", "<5 POS",
                "> OR = 400", "< OR = 5"]
RULE_RANGES: list[Optional[str]] = [None, "NEGATIVE", "Negative.", "NON-REACTIVE", "Non Reactive", "NONREACTIVE", "NONE SEEN", "NOT-DETECTED", "ABSENT", "NORMAL",
                                    "65 - 99", "0 - 2", "< 20", ">= 40", "[5,17]", "<1:40", "1:40", ">=1:160", "<1.0 NEGATIVE", "<20 NOT DETECTED", "<20 NORMAL",
                                    "5 - 20 NEGATIVE", "0 - 1e12", "0 - 1e13", "< 1e401",
                                    "4 - 6", "9 - 46", "0 - 1e1000000", "<1 normal NEGATIVE",
                                    "< OR = 12 /HPF", "-3.7 - + 3.7 SD", "YELLOW", "Clear", "A"]
RULE_TAILS = [""] * 14 + [" mg/dL", " OR HIGHER", " or more", " x upper limit", " and above", " mg/dL or less", " NEGATIVE", " NORMAL", " NEGATIVE NEGATIVE", ".", " .",
                          " (calc)", " (CALC)", " mg/dL (calc)"]


@st.composite
def rule_cases(draw: st.DrawFn) -> Case:
    range_text = draw(st.sampled_from(RULE_RANGES))
    if range_text is not None:
        range_text += draw(st.sampled_from(RULE_TAILS))
    result_text = draw(st.sampled_from(RULE_WORDS + RULE_NUMBERS))
    result_text = draw(st.sampled_from([result_text] * 3 + [result_text.lower(), result_text + ".", " " + result_text + " ", result_text.replace(" ", "  "), result_text.replace(" ", "-")]))
    return range_text, result_text


def test_generated_cases_for_the_rule_change_agree() -> None:
    seen = run_generated(rule_cases(), 1000)
    assert len(seen) == 1000
    answers = {app_says(r, v) for r, v in seen}
    assert answers == FLAGS | {REFUSED}
    both_read = sum(app_says(r, v) != REFUSED for r, v in set(seen))
    assert len(set(seen)) >= 700 and both_read >= 400, (len(set(seen)), both_read)


# The 21 words that are never a unit, typed here a third time. A review on 2026-12-08 made a
# typo in one side's list (GREATER, LIMITS, OVER) and the generated cases above did not
# reach it, because their tails name only some of the words. Each word is compared here
# after two kinds of range, alone and after a unit, in three spellings.
NEVER_A_UNIT = ["OR", "AND", "TO", "X", "IF", "THAN", "ABOVE", "BELOW", "HIGHER", "LOWER", "MORE", "LESS", "UPPER", "LIMIT", "LIMITS", "NORMAL", "RANGE",
                "OVER", "UNDER", "GREATER", "NOT"]
NEAR_A_WORD = ["ORS", "ANDS", "TOO", "XX", "IFF", "THEN", "ABOVES", "BELO", "HIGH", "LOW", "MOR", "LES", "UPPERS", "LIMITED", "LIMITSS", "NORMALS", "RANGES",
               "OVERT", "UNDERS", "GREAT", "NOTE"]


def test_each_word_that_is_never_a_unit_is_refused_by_both_sides() -> None:
    assert len(NEVER_A_UNIT) == len(set(NEVER_A_UNIT)) == 21
    for word in NEVER_A_UNIT:
        for spelled in (word, word.lower(), word.capitalize() + "."):
            for range_text in (f"65 - 99 {spelled} mg", f"< 20 {spelled} mg", f"65 - 99 mg/dL {spelled}", f">= 40 % {spelled}"):
                # NORMAL as the last word is the expected word of the range, which both sides read.
                wanted = "in_range" if range_text.upper().endswith(" NORMAL") else REFUSED
                assert (app_says(range_text, "70"), key_says(range_text, "70")) == (wanted, wanted), range_text
    # A word that only looks like one of them is a unit to both sides, so the lists are whole words.
    for word in NEAR_A_WORD:
        assert (app_says(f"65 - 99 {word}", "70"), key_says(f"65 - 99 {word}", "70")) == ("in_range", "in_range"), word


CHARACTERS = "0123456789<>=+-.,:[]() eEORorNGATIVmgdL/%\t"


def test_generated_short_text_agrees() -> None:
    text = st.text(alphabet=CHARACTERS, max_size=10)
    seen = run_generated(st.tuples(st.one_of(st.none(), text, st.sampled_from(RANGES)), st.one_of(text, st.sampled_from(RESULTS))), 2000)
    assert len(seen) == 2000
    assert len(set(seen)) >= 1800, len(set(seen))


# The generators above reach a span of counts only through a stray "-", and none of those spans crosses a bound, so on
# 2026-12-12 an app that placed a span by its low end alone passed them. Here each end of a span is a count drawn around a
# bound of the range: past it, on it, just inside it, or past the other bound. The range takes its bound in or leaves it
# out, so an end on a bound is tried both ways.
SPAN_RANGE_FORMS = ["between", "at_most", "under", "at_least", "over", "bracket", "unjudged"]
SPAN_UNITS = ["", " /HPF", " /LPF", " cells/uL"]
AROUND_A_BOUND = [-3, -1, 0, 0, 1, 3]
SPAN_ORDERS = ["rising", "rising", "rising", "equal", "reversed"]


def count_spelling(mantissa: int, places: int, padded: bool) -> str:
    """A count as a lab prints it: digits, with a point and `places` digits after it, and one more zero when padded."""
    plain = format(Decimal(mantissa).scaleb(-places), "f")
    return plain + "0" if padded and "." in plain else plain


@st.composite
def span_cases(draw: st.DrawFn) -> Case:
    places = draw(st.sampled_from([0, 0, 1, 2]))
    low = draw(st.integers(3, 300))
    high = low + draw(st.sampled_from([1, 5, 20, 200]))
    lo, hi = count_spelling(low, places, False), count_spelling(high, places, False)
    unit = draw(st.sampled_from(SPAN_UNITS))
    form = draw(st.sampled_from(SPAN_RANGE_FORMS))
    range_text: Optional[str]
    if form == "between":
        range_text = f"{lo}{draw(gap)}-{draw(gap)}{hi}{unit}"
    elif form == "at_most":
        range_text = f"<{draw(gap)}OR{draw(gap)}={draw(gap)}{hi}{unit}"
    elif form == "under":
        range_text = f"<{draw(gap)}{hi}{unit}"
    elif form == "at_least":
        range_text = f">{draw(gap)}OR{draw(gap)}={draw(gap)}{lo}{unit}"
    elif form == "over":
        range_text = f">{draw(gap)}{lo}{unit}"
    elif form == "bracket":
        range_text = f"{draw(st.sampled_from('[('))}{lo},{hi}{draw(st.sampled_from('])'))}"
    else:
        range_text = draw(st.sampled_from([None, "NEGATIVE", "NONE SEEN", "<1:40"]))

    anchors = draw(st.sampled_from([(low, low), (high, high), (low, high), (low, high)]))
    ends = sorted(anchor + draw(st.sampled_from(AROUND_A_BOUND)) for anchor in anchors)
    order = draw(st.sampled_from(SPAN_ORDERS))
    if order == "equal":
        ends = [ends[0], ends[0]]
    elif order == "reversed":
        ends = [ends[1], ends[0]]
    first, second = (count_spelling(end, places, draw(st.booleans())) for end in ends)
    return range_text, f"{first}{draw(gap)}-{draw(gap)}{second}"


def test_generated_spans_of_counts_agree() -> None:
    seen = run_generated(span_cases(), 1000)
    assert len(seen) == 1000
    assert len(set(seen)) >= 850, len(set(seen))
    answers = {key_says(r, v) for r, v in seen}
    assert answers == {"in_range", "above", "below", "no_range", "indeterminate", REFUSED}
    # The cases a reader of one end alone gets wrong: a span whose low end is in range and whose high end is past
    # the high bound, and one whose high end is in range and whose low end is past the low bound.
    low_end_alone = sum(key_says(r, v) not in (REFUSED, key_says(r, v.split("-")[0])) for r, v in seen)
    high_end_alone = sum(key_says(r, v) not in (REFUSED, key_says(r, v.split("-")[1])) for r, v in seen)
    assert low_end_alone >= 75 and high_end_alone >= 75, (low_end_alone, high_end_alone)


# ---------------------------------------------------------------------------
# Where the two are known to differ
# ---------------------------------------------------------------------------

# (range, result, the app's answer, the answer key's answer, why)
KNOWN_DIFFERENCES: list[tuple[Optional[str], str, str, str, str]] = [
    ("65 - 99", "64.99999999999999999", "below", "in_range", "the answer key reads the result as a float, which rounds it to 65.0"),
    ("<= 65", "65.00000000000000001", "above", "in_range", "the same rounding, from the other side"),
    ("> 0", "1e-400", "in_range", "below", "a float rounds 1e-400 to zero"),
    ("> 0", "1000000000000.00001", REFUSED, "in_range", "both sides refuse a number above 1e12 (R5); a float rounds this one down to 1e12 itself"),
    ("3 - 5 \u03bcg/L", "4", "in_range", REFUSED, "the unit starts with Greek mu (U+03BC); the answer key takes only A to Z, %, / and the micro sign (U+00B5) there"),
    ("< 5 mg \u00b5x", "4", "in_range", REFUSED, "the second unit word starts with the micro sign; the answer key takes only A to Z there"),
    ("< 5 \u043c\u0433/\u043b", "4", "in_range", REFUSED, "the unit is in Cyrillic letters"),
]


DIFFERENCE_IDS = ["digits-past-15-below", "digits-past-15-above", "underflow", "digits-past-15-at-1e12", "greek-mu-unit", "micro-sign-second-word", "cyrillic-unit"]


@pytest.mark.parametrize(("range_text", "result_text", "app_answer", "key_answer", "why"), KNOWN_DIFFERENCES, ids=DIFFERENCE_IDS)
def test_the_known_differences_stay_as_listed(range_text: Optional[str], result_text: str, app_answer: str, key_answer: str, why: str) -> None:
    """If one of these starts to agree, a side changed: remove the row and widen the generators."""
    assert (app_says(range_text, result_text), key_says(range_text, result_text)) == (app_answer, key_answer), why


def test_a_number_above_1e12_is_refused_by_both_sides() -> None:
    # Until the rule change of 2026-12-07 this was a known difference: the app judged 1e400 as
    # a number and the answer key refused it, because a float reads 1e400 as infinity.
    for range_text in (None, ">= 40", "65 - 99", "NEGATIVE"):
        assert (app_says(range_text, "1e400"), key_says(range_text, "1e400")) == (REFUSED, REFUSED)
        assert (app_says(range_text, "1000000000001"), key_says(range_text, "1000000000001")) == (REFUSED, REFUSED)
    assert (app_says("65 - 99", "1e12"), key_says("65 - 99", "1e12")) == ("above", "above")
    assert (app_says("< 1e13", "5"), key_says("< 1e13", "5")) == (REFUSED, REFUSED)


# (range text, whether the answer key reads it). The app reads every row. The answer key
# matches a cutoff without regard to case, which lets Greek mu and the Kelvin sign through
# after "<" and not after a two-sided range.
UNIT_ROWS: list[tuple[str, bool]] = [
    ("< 5 mg/dL", True),
    ("3 - 5 mg/dL", True),
    ("< 5 % by wt", True),
    ("3 - 5 /HPF", True),
    ("3 - 5 mL/min/1.73m2", True),
    ("< 5 \u00b5g/L", True),
    ("3 - 5 \u00b5g/L", True),
    ("< 5 \u03bcg/L", True),
    ("3 - 5 \u03bcg/L", False),
    ("< 5 \u212a/uL", True),
    ("3 - 5 \u212a/uL", False),
]


def test_the_app_reads_every_unit_the_answer_key_reads() -> None:
    assert [(text, app_says(text, "4"), key_says(text, "4") != REFUSED) for text, _ in UNIT_ROWS] == [(text, "in_range", key_reads) for text, key_reads in UNIT_ROWS]
    assert [key_says(text, "4") for text, key_reads in UNIT_ROWS if key_reads] == ["in_range"] * 9


# ---------------------------------------------------------------------------
# A bug on one side is visible
# ---------------------------------------------------------------------------


def _less_than_reads_as_or_equal_in_the_app(monkeypatch: pytest.MonkeyPatch) -> None:
    original = flagging._cutoff
    monkeypatch.setattr(flagging, "_cutoff", lambda scan, sign: original(scan, "<=" if sign == "<" else sign))


def _unsure_reads_as_in_range_in_the_app(monkeypatch: pytest.MonkeyPatch) -> None:
    original = flagging.judge
    monkeypatch.setattr(flagging, "judge", lambda reading, reference: "in_range" if (got := original(reading, reference)) == "indeterminate" else got)
    monkeypatch.setattr("app.logic.judge", flagging.judge)


def _answer_key_problems() -> list[str]:
    """What the answer-key check of tests/api/test_api.py reports for the five seeded members."""
    store = seeded_store()
    client = TestClient(create_app(store, faults=frozenset()))
    return [p for member_id in store.ids() for p in results_match_answer_key(client, store.get(member_id))]  # type: ignore[arg-type]


def test_with_no_bug_the_answer_key_check_is_clean() -> None:
    assert _answer_key_problems() == []


def test_a_bug_in_the_apps_range_reader_fails_the_answer_key_check(monkeypatch: pytest.MonkeyPatch) -> None:
    _less_than_reads_as_or_equal_in_the_app(monkeypatch)
    problems = _answer_key_problems()
    assert "ldl_c/at_high_edge 73b106c6-0618-4224-ba3d-2c9af27f71db: flag in_range != expected above (shown '100')" in problems
    assert ("<20", "20", "in_range", "above") in disagreements(GRID)


def test_a_bug_in_the_apps_classifier_fails_the_answer_key_check(monkeypatch: pytest.MonkeyPatch) -> None:
    _unsure_reads_as_in_range_in_the_app(monkeypatch)
    problems = _answer_key_problems()
    assert "glucose/below_on_two_sided b555a37a-27cd-4777-98d2-2445c86f23ab: flag in_range != expected indeterminate (shown '<66.3')" in problems
    assert ("65 - 99", ">20", "in_range", "indeterminate") in disagreements(GRID)


PLANT_IN_APP = "import app.flagging as f; original = f._cutoff; f._cutoff = lambda scan, sign: original(scan, '<=' if sign == '<' else sign)"
EXISTING_TESTS = ["tests/api/test_api.py::test_clean_app_passes_every_check", "tests/api/test_flag_table.py"]


def _run_existing_tests(setup: str) -> tuple[int, set[str]]:
    """Run two test files that were here before the app had its own reader, in a new process."""
    code = f"{setup}; import sys, pytest; sys.exit(pytest.main({EXISTING_TESTS!r} + ['-q', '-rf', '-p', 'no:cacheprovider', '-o', 'addopts=--strict-markers']))"
    with tempfile.TemporaryDirectory(prefix="flag-differential-evidence-") as evidence:
        env = {k: v for k, v in os.environ.items() if k not in ("LRD_FAULTS", "LRD_ENV", "COV_CORE_SOURCE", "COV_CORE_CONFIG", "COV_CORE_DATAFILE")}
        done = subprocess.run([sys.executable, "-c", code], cwd=REPO, env={**env, "LRD_EVIDENCE_DIR": evidence}, capture_output=True, text=True, timeout=600)
    return done.returncode, set(re.findall(r"^FAILED (\S+)", done.stdout, flags=re.MULTILINE))


def test_existing_tests_fail_when_the_apps_range_reader_has_a_bug() -> None:
    clean_code, clean_failures = _run_existing_tests("pass")
    assert (clean_code, clean_failures) == (0, set())
    code, failed = _run_existing_tests(PLANT_IN_APP)
    assert code == 1
    assert "tests/api/test_api.py::test_clean_app_passes_every_check[results_match_answer_key]" in failed
    assert "tests/api/test_flag_table.py::test_a_hand_typed_result_gets_the_flag_a_reader_expects[5.7" in failed


STRICT_UPPER_CUTOFFS = ["< 1.0", "< 100", "< 150", "< 5.7", "< 90", "<20"]  # every range text in the catalog that reads "<" and not "<="
UP_TO_100_OPEN = Bounds(numeric=True, low=-math.inf, high=100.0, low_closed=True, high_closed=False)
UP_TO_100_CLOSED = Bounds(numeric=True, low=-math.inf, high=100.0, low_closed=True, high_closed=True)


def _committed_answer_table() -> str:
    return answer_table.TABLE_PATH.read_text(encoding="utf-8")


def _the_oracles_rewrite_the_answer_table(monkeypatch: pytest.MonkeyPatch) -> None:
    """What `python -m generator.oracle_calls` would write now, read by the seeding in place of the committed file."""
    rewritten = oracle_calls.table()
    monkeypatch.setattr(answer_table, "_table", lambda: rewritten)


def _less_than_reads_as_or_equal_in_the_answer_key(monkeypatch: pytest.MonkeyPatch) -> None:
    original = key_ranges._from_operator
    monkeypatch.setattr(key_ranges, "_from_operator", lambda op, value, unit: original("<=" if op == "<" else op, value, unit))


def _less_than_reads_as_or_equal_in_the_generator(monkeypatch: pytest.MonkeyPatch) -> None:
    original = generator_ranges._read_numbers
    monkeypatch.setattr(generator_ranges, "_read_numbers", lambda words, text: original(re.sub(r"^<(?!=)", "<=", words), text))


def test_with_no_bug_the_committed_answer_table_is_what_the_oracles_write() -> None:
    assert oracle_calls.written(oracle_calls.table()) == _committed_answer_table()
    assert catalog_range_disagreements() == {}


def test_a_bug_in_the_answer_keys_range_parser_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    """Where "<" read as "<=" in oracles/ranges.py shows: as a disagreement with the app, as a disagreement with the
    generator's reader, as a committed answer table that no longer equals a rebuild and, once the table is rewritten,
    as a failed answer-key check on the seeded members."""
    _less_than_reads_as_or_equal_in_the_answer_key(monkeypatch)
    # The comparison names the case, and says which side gave which answer.
    assert ("<20", "20", "above", "in_range") in disagreements(GRID)
    # The agreement check of tests/generator/test_range_text.py names each range text the two readers now read apart.
    apart = catalog_range_disagreements()
    assert sorted(apart) == STRICT_UPPER_CUTOFFS
    assert apart["< 100"] == (UP_TO_100_OPEN, UP_TO_100_CLOSED)
    # The seeding reads the committed table, which the oracles wrote without the bug, so no expectation has moved yet;
    # what fails is tests/generator/test_answer_table.py, where the table no longer equals a rebuild.
    assert answer_table.expected("ldl_c", "male", "100").value == "above"
    assert oracle_calls.table()["expected"]["ldl_c|male|100"] == "in_range"
    assert oracle_calls.written(oracle_calls.table()) != _committed_answer_table()
    # Rewritten by the parser with the bug in it, the table moves the seeded members' answer key. The app does not
    # follow, so the check that compares the two fails.
    _the_oracles_rewrite_the_answer_table(monkeypatch)
    assert "ldl_c/at_high_edge 73b106c6-0618-4224-ba3d-2c9af27f71db: flag above != expected in_range (shown '100')" in _answer_key_problems()


def test_a_bug_in_the_generators_range_reader_stops_the_seeding_and_moves_no_expectation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Where "<" read as "<=" in generator/range_text.py shows: as a seeding that refuses the text it newly seeds and as a
    disagreement with the answer key's reader, and never as a moved expectation, because that reader judges nothing."""
    _less_than_reads_as_or_equal_in_the_generator(monkeypatch)
    apart = catalog_range_disagreements()
    assert sorted(apart) == STRICT_UPPER_CUTOFFS
    assert apart["< 100"] == (UP_TO_100_CLOSED, UP_TO_100_OPEN)
    # The reader now takes "<20" for a closed cutoff, so the scenarios seed "<=20" where they seeded "<20". The oracles
    # never judged that text, and the seeding refuses it instead of taking the scenario's word for what it is.
    with pytest.raises(answer_table.NotInTable) as refused:
        _answer_key_problems()
    assert refused.value.args == ("expected has no entry 'anti_ccp|male|<=20'; rewrite answer_table.json with python -m generator.oracle_calls",)
    # Once the oracles judge the new texts, each expectation is still theirs: 100 against "< 100" stays above, and
    # "<=100", which the scenario built as an in-range result, is expected to be the indeterminate the oracles call it.
    _the_oracles_rewrite_the_answer_table(monkeypatch)
    expected = {(e.biomarker, e.scenario, e.display): e.expected for e in seeded_store().get("28738582-0942-4c06-bc69-f26585750621").expectations}  # type: ignore[union-attr]
    assert expected[("ldl_c", "at_high_edge", "100")] == "above"
    assert expected[("ldl_c", "censored_le_at_cutoff", "<=100")] == "indeterminate"
    assert ("ldl_c", "censored_at_cutoff", "<100") not in expected
    assert _answer_key_problems() == []


def test_a_bug_in_the_answer_keys_classifier_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    original = key_results.classify
    unsure, in_range = key_results.Classification.INDETERMINATE, key_results.Classification.IN_RANGE
    monkeypatch.setattr(key_results, "classify", lambda result, rng: in_range if (got := original(result, rng)) is unsure else got)
    # The committed table no longer equals a rebuild, and rewritten it moves the seeded members' answer key.
    assert answer_table.expected("glucose", "male", "<66.3").value == "indeterminate"
    assert oracle_calls.table()["expected"]["glucose|male|<66.3"] == "in_range"
    _the_oracles_rewrite_the_answer_table(monkeypatch)
    assert ("glucose/below_on_two_sided b555a37a-27cd-4777-98d2-2445c86f23ab: flag indeterminate != expected in_range (shown '<66.3')"
            in _answer_key_problems())
    found = disagreements(GRID)
    assert ("65 - 99", ">20", "indeterminate", "in_range") in found
    # Every case the app calls indeterminate is reported, and nothing else is.
    assert {(app_answer, key_answer) for _, _, app_answer, key_answer in found} == {("indeterminate", "in_range")}
    assert len(found) == 2590  # 1559 before the rule change of 2026-12-07; the count above says which cases joined and left
