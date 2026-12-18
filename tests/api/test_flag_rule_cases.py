"""The flag rule on the inputs a review on 2026-12-07 found it judged wrongly.

These cases came from that review. On that date the rule called "TNP" (test not
performed) unexpected, called "NON REACTIVE" a mismatch against "NON-REACTIVE", gave
"POSITIVE" no flag against "<1.0 NEGATIVE", read "OR HIGHER" after a range as a unit, and
judged a titer or a dipstick grade against a numeric range as a number. The rule was
changed on both sides after the review, and each group below states one part of it:

- R1, NO_RESULT_CODES: a code that says there is no result is indeterminate against any range.
- R2, SAME_WORD: two words that differ only in case, spaces, hyphens and one trailing
  period are one word, and the spellings of "nothing found" answer each other.
- R3, WORD_AGAINST_A_CUTOFF: against a numeric range that carries an expected word, a
  word that says something was found is a mismatch, a "nothing found" word is a match
  and any other word is indeterminate.
- R4, WORDS_AFTER_A_RANGE: words after a range that are not a unit, and a second expected
  word, make the range unreadable.
- R5, ANOTHER_KIND: a titer or a dipstick grade against a numeric range, and a plain
  number against a titer range, are indeterminate. A number above 1e12 is unreadable.
- R6, LAB_MARK: a number followed by a space and the lab's own abnormal mark (H, L, HH, LL,
  A or *) is read as the number, and the mark is kept. A later review on the same date sent
  "450 H", which was unreadable and so indeterminate while the lab itself had called the
  result high. When the mark and the flag the number gets disagree (H beside a number that
  is not above its range, L beside one that is not below, A or * beside one in range) the
  flag is indeterminate. A review on 2026-12-08 found "5.4 H" against "4 - 6" shown as in range.
- R7, WORD_AFTER_A_CENSORED_NUMBER: after a censored number, a word that says something
  was found is a mismatch when the range carries an expected word and indeterminate when
  it does not. A "nothing found" word and a lab mark are read. Any other word is refused.
  The same review found "<20 DETECTED" against "<20 NOT DETECTED" shown as in range.

Every row is asserted through app.flagging, through the answer key's own functions and
through app.logic.shown_flag, which is what the results page and the AI summary use.
"refused" in a row means app.flagging raises UnreadableText and the answer key raises its
parse error, and the page then shows the flag "indeterminate". The tests after the rows
send inputs through the lab feed and read the results page and the AI summary.

The last section is about a result that stays indeterminate while the lab's own call
(testResultOutOfRange) is true. The row keeps the flag "indeterminate" and carries the
lab's call in lab_out_of_range. The page and the AI summary then use one of three sentences.
With no range sent, they say the lab sent none. With a number that was compared while the lab's
mark beside it disagrees, they say the mark does not match the range and make no call of their
own. With a range printed and a result the app could not read or place, they say they cannot
confirm the lab's call from the range.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Optional

import pytest
from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families

import oracles.ranges as key_ranges
import oracles.results as key_results
from app.flagging import UnreadableText, flag, mark_disagrees, read_range, read_result
from app.logic import shown_flag, why_unjudged
from app.main import create_app
from app.store import seeded_store
from generator.feed import message
from tests.api.checks import _unjudged_reason_problems, flags_agree_with_lab_call

TOKEN = "feed-test-value"
REFUSED = "refused"

Row = tuple[Optional[str], str, str]

# (range as the lab prints it, result as the lab prints it, the flag)
NO_RESULT_CODES: list[Row] = [
    # The six rows the review sent.
    ("NEGATIVE", "TNP", "indeterminate"),
    ("NEGATIVE", "QNS", "indeterminate"),
    ("NEGATIVE", "SEE NOTE", "indeterminate"),
    ("NEGATIVE", "PENDING", "indeterminate"),
    ("NEGATIVE", "DNR", "indeterminate"),
    ("NEGATIVE", "CANCELLED", "indeterminate"),
    # The other codes, in other spellings and against other kinds of range.
    ("65 - 99", "TNP", "indeterminate"),
    (None, "QNS", "indeterminate"),
    ("", "pending.", "indeterminate"),
    ("<1.0 NEGATIVE", "see comment", "indeterminate"),
    ("NEGATIVE", "  Test Not Performed.  ", "indeterminate"),
    ("NEGATIVE", "NOT   PERFORMED", "indeterminate"),
    ("<1:40", "QUANTITY NOT SUFFICIENT", "indeterminate"),
    ("NEGATIVE", "Canceled", "indeterminate"),
    ("NORMAL", "SPECIMEN REJECTED", "indeterminate"),
    ("< 20", "HEMOLYZED", "indeterminate"),
    ("NONE SEEN", "Invalid", "indeterminate"),
    ("NEGATIVE", "see comment", "indeterminate"),
    ("NEGATIVE", "QUANTITY NOT SUFFICIENT", "indeterminate"),
    ("NEGATIVE", "Hemolyzed.", "indeterminate"),
    # A word that only starts like a code is still a result.
    ("NEGATIVE", "INVALID RESULT POSITIVE", "qualitative_mismatch"),
]
SAME_WORD: list[Row] = [
    # The nine rows the review sent.
    ("NON-REACTIVE", "NON REACTIVE", "qualitative_match"),
    ("NEGATIVE", "Non Reactive", "qualitative_match"),
    ("NEGATIVE", "ABSENT", "qualitative_match"),
    ("ABSENT", "NONE SEEN", "qualitative_match"),
    ("NORMAL", "NEGATIVE", "qualitative_mismatch"),
    ("NEGATIVE", "NORMAL", "qualitative_mismatch"),
    ("NEGATIVE", "NONE DETECTED", "qualitative_match"),
    ("NEGATIVE", "NEGATIVE.", "qualitative_match"),
    ("NEGATIVE", "TRACE", "qualitative_mismatch"),
    # More spellings, on the result and on the range.
    ("NONREACTIVE", "Non-Reactive.", "qualitative_match"),
    ("Non Reactive", "NONREACTIVE", "qualitative_match"),
    ("Negative.", "NEGATIVE", "qualitative_match"),
    ("NONE SEEN", "none-seen", "qualitative_match"),
    ("NOT DETECTED", "NOTDETECTED", "qualitative_match"),
    ("NEGATIVE", "NOT-DETECTED", "qualitative_match"),
    ("NORMAL", "Normal.", "qualitative_match"),
    ("ABSENT", "absent", "qualitative_match"),
    # Different words stay different.
    ("NORMAL", "ABNORMAL", "qualitative_mismatch"),
    ("NORMAL", "ABSENT", "qualitative_mismatch"),
    ("NEGATIVE", "POSITIVE.", "qualitative_mismatch"),
    ("NON-REACTIVE", "REACTIVE", "qualitative_mismatch"),
    ("NOT DETECTED", "DETECTED", "qualitative_mismatch"),
    ("NEGATIVE", "NEGATIVE..", "qualitative_mismatch"),
    # Words that are on neither list, so that adding one to a list by mistake fails here.
    ("NEGATIVE", "POS", "qualitative_mismatch"),
    ("NEGATIVE", "EQUIVOCAL", "qualitative_mismatch"),
    ("<1.0 NEGATIVE", "POS", "indeterminate"),
    ("<1.0 NEGATIVE", "NEG", "qualitative_match"),
]
WORD_AGAINST_A_CUTOFF: list[Row] = [
    # The four rows the review sent. The last was indeterminate until 2026-12-12: the replay fixture's urine glucose
    # grade against NEGATIVE (requisitions[6].visits[1].biomarkerResults[8]) is flagged out of range by the lab.
    ("<1.0 NEGATIVE", "POSITIVE", "qualitative_mismatch"),
    ("<1.0 NEGATIVE", "DETECTED", "qualitative_mismatch"),
    ("<1.0 NEGATIVE", "REACTIVE", "qualitative_mismatch"),
    ("NEGATIVE", "3+", "qualitative_mismatch"),
    # The other words that say something was found.
    ("<1.0 NEGATIVE", "PRESENT", "qualitative_mismatch"),
    ("<1.0 NEGATIVE", "Abnormal", "qualitative_mismatch"),
    ("<20 NOT DETECTED", "positive.", "qualitative_mismatch"),
    ("5 - 20 NEGATIVE", "DETECTED", "qualitative_mismatch"),
    ("<20 NORMAL", "POSITIVE", "qualitative_mismatch"),
    # A "nothing found" word against a range that carries one.
    ("<1.0 NEGATIVE", "NEGATIVE", "qualitative_match"),
    ("<1.0 NEGATIVE", "None Detected", "qualitative_match"),
    ("<1.0 NEGATIVE", "ABSENT", "qualitative_match"),
    ("<20 NOT DETECTED", "Non Reactive", "qualitative_match"),
    # Any other word, and any word when the range carries no "nothing found" word.
    ("<1.0 NEGATIVE", "EQUIVOCAL", "indeterminate"),
    ("<1.0 NEGATIVE", "RH(D) POSITIVE", "indeterminate"),
    ("<1.0 NEGATIVE", "TRACE", "indeterminate"),
    ("<1.0 NEGATIVE", "NORMAL", "indeterminate"),
    ("<1.0 NORMAL", "NEGATIVE", "indeterminate"),
    ("<1.0 NORMAL", "NORMAL", "indeterminate"),
    ("<1.0", "POSITIVE", "indeterminate"),
    ("<1:40", "POSITIVE", "indeterminate"),
    ("<1.0 NEGATIVE", "TNP", "indeterminate"),
]
WORDS_AFTER_A_RANGE: list[Row] = [
    # The six rows the review sent, two of them for a repeated expected word.
    ("65 - 99 OR HIGHER", "150", REFUSED),
    ("65 - 99 OR HIGHER", "70", REFUSED),
    ("< 20 or more", "70", REFUSED),
    ("> 3 x upper limit", "5", REFUSED),
    ("<1.0 NEGATIVE NEGATIVE", "5", REFUSED),
    ("<1.0 NEGATIVE NEGATIVE", "0.5", REFUSED),
    # More words that are not a unit, alone and after a unit.
    ("65 - 99 and above", "70", REFUSED),
    ("< 5 if fasting", "3", REFUSED),
    ("< 20 mg/dL or less", "5", REFUSED),
    ("> 40 mg/dL to 60", "50", REFUSED),
    ("65 - 99 normal range", "70", REFUSED),
    ("0 - 5 below.", "3", REFUSED),
    ("> 60 than lower", "70", REFUSED),
    ("<1.0 NEGATIVE NORMAL", "0.5", REFUSED),
    ("<1.0 NORMAL NEGATIVE", "NEGATIVE", REFUSED),
    ("<1.0 NEGATIVE NEGATIVE", "TNP", REFUSED),
    ("<1 normal NEGATIVE", "0.5", REFUSED),
    ("<1 negative negative", "0.5", REFUSED),
    # Each word of the list alone, so that no word is there only beside another.
    ("65 - 99 OR", "70", REFUSED),
    ("65 - 99 and", "70", REFUSED),
    ("65 - 99 TO", "70", REFUSED),
    ("65 - 99 x", "70", REFUSED),
    ("65 - 99 IF", "70", REFUSED),
    ("65 - 99 than", "70", REFUSED),
    ("65 - 99 ABOVE", "70", REFUSED),
    ("65 - 99 below", "70", REFUSED),
    ("65 - 99 HIGHER", "70", REFUSED),
    ("65 - 99 lower", "70", REFUSED),
    ("65 - 99 MORE", "70", REFUSED),
    ("65 - 99 less", "70", REFUSED),
    ("65 - 99 UPPER", "70", REFUSED),
    ("65 - 99 limit", "70", REFUSED),
    ("65 - 99 LIMITS", "70", REFUSED),
    ("65 - 99 normal values", "70", REFUSED),
    ("65 - 99 RANGE", "70", REFUSED),
    ("65 - 99 over", "70", REFUSED),
    ("65 - 99 UNDER", "70", REFUSED),
    ("65 - 99 greater", "70", REFUSED),
    ("65 - 99 NOT", "70", REFUSED),
    # A unit, and one expected word, are still read.
    ("65 - 99 mg/dL", "70", "in_range"),
    ("55 - 335 % by wt", "60", "in_range"),
    ("3 - 8 /HPF", "9", "above"),
    ("< 5 x10E3/uL", "4", "in_range"),
    ("3 - 5 mL/min/1.73m2", "4", "in_range"),
    ("> OR = 40 mg/dL", "39", "below"),
    ("<1.0 NEGATIVE", "0.5", "in_range"),
    ("<1.0 NEGATIVE", "5", "above"),
]
ANOTHER_KIND: list[Row] = [
    # The five rows the review sent, two of them for a number no lab reports.
    ("65 - 99", "1:80", "indeterminate"),
    ("0 - 2", "3+", "indeterminate"),
    ("<2", "1+", "indeterminate"),
    (">= 40", "1e400", REFUSED),
    ("65 - 99", "1e400", REFUSED),
    # More titers and grades against a range of another kind.
    ("< 100", "1:80", "indeterminate"),
    ("65 - 99", "<1:40", "indeterminate"),
    ("[5,17]", "1:10", "indeterminate"),
    ("0 - 2", "4+", "indeterminate"),
    ("0 - 2", "2 +", "indeterminate"),
    ("0 - 1", "2+", "indeterminate"),
    ("<1:40", "3+", "indeterminate"),
    ("0 - 5", "TRACE", "indeterminate"),
    ("<1:40", "30", "indeterminate"),
    ("<1:40", "<20", "indeterminate"),
    # More numbers above 1e12, as a result and as the end of a range.
    ("65 - 99", "1e13", REFUSED),
    ("65 - 99", "-1e13", REFUSED),
    ("65 - 99", "1000000000001", REFUSED),
    ("65 - 99", ">1e13", REFUSED),
    (None, "1e400", REFUSED),
    ("< 1e401", "5", REFUSED),
    ("0 - 1e13", "5", REFUSED),
    # An exponent of a million or more made the app raise decimal.Overflow until 2026-12-08.
    ("65 - 99", "1e1000000", REFUSED),
    ("0 - 1e1000000", "5", REFUSED),
    ("65 - 99", "-1e1000000", REFUSED),
    ("< 1e1000000", "<1e1000000", REFUSED),
    ("65 - 99", "1e1000000 H", REFUSED),
    # What is still judged: 1e12 itself, a count that ends in "+", and a titer against a titer.
    ("65 - 99", "1e12", "above"),
    ("65 - 99", "-1e12", "below"),
    ("0 - 100", "300+", "above"),
    ("0 - 2", "5+", "above"),
    ("0 - 2", "3.0+", "above"),
    ("55 - 300", "300+", "indeterminate"),
    ("<1:40", "1:80", "above"),
    ("<1:40", "1:20", "in_range"),
    ("NEGATIVE", "1:80", "indeterminate"),
    (None, "1:80", "no_range"),
    (None, "3+", "no_range"),
]
LAB_MARK: list[Row] = [
    # The row the later review sent.
    ("9 - 46", "450 H", "above"),
    # Every mark, in either case, judged as the number alone would be.
    ("4 - 6", "5.4 H", "indeterminate"),
    ("3.5 - 5.3", "3.1 L", "below"),
    ("9 - 46", "450 HH", "above"),
    ("3.5 - 5.3", "2.0 LL", "below"),
    ("< 5.7", "7.2 A", "above"),
    ("9 - 46", "450 *", "above"),
    ("9 - 46", "450 h", "above"),
    ("9 - 46", "450   Hh", "above"),
    ("9 - 46", "-3 l", "below"),
    ("9 - 46", "20 a", "indeterminate"),
    (None, "450 H", "no_range"),
    ("NEGATIVE", "450 H", "indeterminate"),
    ("<1:40", "450 H", "indeterminate"),
    ("9 - 46", "<5 H", "indeterminate"),
    # The mark against the flag the number gets, one row for each way they can meet.
    ("> 10", "12 HH", "indeterminate"),
    ("9 - 46", "5 H", "indeterminate"),
    ("9 - 46", "5 hh", "indeterminate"),
    ("9 - 46", "450 L", "indeterminate"),
    ("9 - 46", "20 L", "indeterminate"),
    ("9 - 46", "450 LL", "indeterminate"),
    ("9 - 46", "20 ll", "indeterminate"),
    ("0 - 5", "3 A", "indeterminate"),
    ("0 - 5", "3 *", "indeterminate"),
    ("9 - 46", "5 A", "below"),
    ("9 - 46", "5 *", "below"),
    ("9 - 46", "5 L", "below"),
    ("9 - 46", "5 LL", "below"),
    ("9 - 46", "46 H", "indeterminate"),
    ("9 - 46", "46.1 H", "above"),
    ("9 - 46", "<5 L", "below"),
    ("9 - 46", "<5 *", "below"),
    ("9 - 46", "<5 A", "below"),
    ("9 - 46", ">50 H", "above"),
    ("9 - 46", "<50 H", "indeterminate"),
    ("9 - 46", ">5 L", "indeterminate"),
    ("9 - 46", "<= 46 A", "indeterminate"),
    # A or * beside a censored number inside its range, and beside a number inside a cutoff
    # that carries a word. A review on 2026-12-08 dropped each comparison on both sides at once.
    ("< 10", "<5 A", "indeterminate"),
    ("< 10", "<5 *", "indeterminate"),
    ("> 2", ">5 a", "indeterminate"),
    ("<1.0 NEGATIVE", "0.5 A", "indeterminate"),
    ("<1.0 NEGATIVE", "0.5 *", "indeterminate"),
    ("<1.0 NEGATIVE", "<0.5 A", "indeterminate"),
    ("<1.0 NEGATIVE", "0.5 H", "indeterminate"),
    ("<1.0 NEGATIVE", "5 A", "above"),
    (None, "20 A", "no_range"),
    # What is still not a result this rule reads.
    ("9 - 46", "450H", REFUSED),
    ("9 - 46", "450 HHH", REFUSED),
    ("9 - 46", "450 H L", REFUSED),
    ("9 - 46", "450 N", REFUSED),
    ("9 - 46", "450 C", REFUSED),
    ("9 - 46", "450 HL", REFUSED),
    ("9 - 46", "450 AA", REFUSED),
    ("9 - 46", "450 **", REFUSED),
    ("9 - 46", "450 H.", REFUSED),
    ("9 - 46", "450 mg/dL", REFUSED),
    ("9 - 46", "1:80 H", REFUSED),
    ("9 - 46", "3+ H", REFUSED),
    ("9 - 46", "<5 **", REFUSED),
    ("9 - 46", "<5 C", REFUSED),
    ("9 - 46", "1e13 H", REFUSED),
]
WORD_AFTER_A_CENSORED_NUMBER: list[Row] = [
    # The two rows the review of 2026-12-08 sent. Both were in_range.
    ("<20 NOT DETECTED", "<20 DETECTED", "qualitative_mismatch"),
    ("<1.0 NEGATIVE", "<1.0 POSITIVE", "qualitative_mismatch"),
    # The other words that say something was found, against each kind of range.
    ("<1.0 NEGATIVE", "<1.0 reactive", "qualitative_mismatch"),
    ("<1.0 NEGATIVE", ">5 PRESENT", "qualitative_mismatch"),
    ("<20 NORMAL", "<20 Abnormal", "qualitative_mismatch"),
    ("NEGATIVE", "<20 DETECTED", "qualitative_mismatch"),
    ("< 20", "<20 DETECTED", "indeterminate"),
    ("9 - 46", "<5 POSITIVE", "indeterminate"),
    ("<1:40", "<20 DETECTED", "indeterminate"),
    (None, "<20 DETECTED", "no_range"),
    # A "nothing found" word after the number is read, and the number is judged as before.
    ("<1.0 NEGATIVE", "<1.0 NEG", "in_range"),
    ("<20 NOT DETECTED", "<20 not detected", "in_range"),
    ("<20", "<20 NEGATIVE", "in_range"),
    ("9 - 46", "<5 None Detected", "below"),
    ("9 - 46", "<5 ABSENT", "below"),
    ("NEGATIVE", "<20 NEG", "indeterminate"),
    # Every spelling of a "nothing found" word, with a hyphen or one trailing period too.
    # Until the second review of 2026-12-08 a hyphen or a period made these unreadable.
    ("<0.90 NON-REACTIVE", "<0.90 NON-REACTIVE", "in_range"),
    ("<0.90 NON-REACTIVE", "<0.90 Non Reactive", "in_range"),
    ("<0.90 NONREACTIVE", "<0.90 nonreactive.", "in_range"),
    ("<1.0 NEGATIVE", "<1.0 NEGATIVE.", "in_range"),
    ("<1.0 NEGATIVE", "<1.0 NEG.", "in_range"),
    ("<1.0 NONE SEEN", "<1.0 NONE SEEN", "in_range"),
    ("<1.0 NONE SEEN", "<1.0 none-seen", "in_range"),
    ("<20 NOT DETECTED", "<20 NOT-DETECTED", "in_range"),
    ("<20 NOT DETECTED", "<20 None Detected.", "in_range"),
    ("<1.0 ABSENT", "<1.0 ABSENT", "in_range"),
    ("<1.0 NEGATIVE", ">5 NON-REACTIVE", "above"),
    ("<1.0 NEGATIVE", "<1.0 POSITIVE.", "qualitative_mismatch"),
    ("<1.0 NEGATIVE", "<1.0 Re-active", "qualitative_mismatch"),
    # Any other word is refused. It may be a unit, and the reader cannot tell.
    ("9 - 46", "<5 A b", REFUSED),
    ("9 - 46", "<5 mg", REFUSED),
    ("9 - 46", "<5 U", REFUSED),
    ("<1.0 NEGATIVE", "<1.0 EQUIVOCAL", REFUSED),
    ("<1.0 NEGATIVE", "<1.0 POS", REFUSED),
    ("<1.0 NEGATIVE", "<1.0 NORMAL", REFUSED),
    ("<1.0 NEGATIVE", "<1.0 TNP", REFUSED),
    ("<1.0 NEGATIVE", "<1.0 NOT", REFUSED),
    ("<1.0 NEGATIVE", "<1.0 DETECTED X", REFUSED),
    ("<1.0 NEGATIVE", "<1.0 POSITIVE..", REFUSED),
    ("<1.0 NEGATIVE", "<1.0 -NEG", REFUSED),
    ("<1.0 NEGATIVE", "<1.0 NEG/", REFUSED),
    ("<1.0 NEGATIVE", "<1.0 A.", REFUSED),
    ("<1.0 NEGATIVE", "<1.0 H-", REFUSED),
    ("<1.0 NEGATIVE", "<1.0 .", REFUSED),
]
GROUPS: dict[str, list[Row]] = {
    "R1": NO_RESULT_CODES,
    "R2": SAME_WORD,
    "R3": WORD_AGAINST_A_CUTOFF,
    "R4": WORDS_AFTER_A_RANGE,
    "R5": ANOTHER_KIND,
    "R6": LAB_MARK,
    "R7": WORD_AFTER_A_CENSORED_NUMBER,
}
ROWS: list[tuple[str, Optional[str], str, str]] = [(rule, *row) for rule, rows in GROUPS.items() for row in rows]
ROW_IDS = [f"{rule}: {r} | {v}" for rule, r, v, _ in ROWS]


def app_says(range_text: Optional[str], result_text: str) -> str:
    try:
        return flag(result_text, range_text)
    except UnreadableText:
        return REFUSED


def key_says(range_text: Optional[str], result_text: str) -> str:
    try:
        return key_results.classify(key_results.parse_result(result_text), key_ranges.parse_range(range_text)).value
    except (key_ranges.RangeParseError, key_results.ResultParseError):
        return REFUSED


def page_says(range_text: Optional[str], result_text: str, faults: frozenset[str] = frozenset()) -> Optional[str]:
    return shown_flag({"id": "r", "testResult": result_text, "questReferenceRange": range_text}, faults)


@pytest.mark.parametrize(("rule", "range_text", "result_text", "wanted"), ROWS, ids=ROW_IDS)
def test_the_app_gives_the_flag_the_rule_states(rule: str, range_text: Optional[str], result_text: str, wanted: str) -> None:
    assert app_says(range_text, result_text) == wanted, rule


@pytest.mark.parametrize(("rule", "range_text", "result_text", "wanted"), ROWS, ids=ROW_IDS)
def test_the_answer_key_gives_the_flag_the_rule_states(rule: str, range_text: Optional[str], result_text: str, wanted: str) -> None:
    assert key_says(range_text, result_text) == wanted, rule


@pytest.mark.parametrize(("rule", "range_text", "result_text", "wanted"), ROWS, ids=ROW_IDS)
def test_the_page_shows_the_flag_and_shows_indeterminate_for_a_refusal(rule: str, range_text: Optional[str], result_text: str, wanted: str) -> None:
    assert page_says(range_text, result_text) == ("indeterminate" if wanted == REFUSED else wanted), rule


def test_every_row_the_review_sent_is_here_and_every_rule_has_five_more() -> None:
    sent = {
        "R1": [("NEGATIVE", v) for v in ("TNP", "QNS", "SEE NOTE", "PENDING", "DNR", "CANCELLED")],
        "R2": [("NON-REACTIVE", "NON REACTIVE"), ("NEGATIVE", "Non Reactive"), ("NEGATIVE", "ABSENT"), ("ABSENT", "NONE SEEN"), ("NORMAL", "NEGATIVE"),
               ("NEGATIVE", "NORMAL"), ("NEGATIVE", "NONE DETECTED"), ("NEGATIVE", "NEGATIVE."), ("NEGATIVE", "TRACE")],
        "R3": [("<1.0 NEGATIVE", "POSITIVE"), ("<1.0 NEGATIVE", "DETECTED"), ("<1.0 NEGATIVE", "REACTIVE"), ("NEGATIVE", "3+")],
        "R4": [("65 - 99 OR HIGHER", "150"), ("65 - 99 OR HIGHER", "70"), ("< 20 or more", "70"), ("> 3 x upper limit", "5"),
               ("<1.0 NEGATIVE NEGATIVE", "5"), ("<1.0 NEGATIVE NEGATIVE", "0.5")],
        "R5": [("65 - 99", "1:80"), ("0 - 2", "3+"), ("<2", "1+"), (">= 40", "1e400"), ("65 - 99", "1e400")],
        "R6": [("9 - 46", "450 H")],
        "R7": [("<20 NOT DETECTED", "<20 DETECTED"), ("<1.0 NEGATIVE", "<1.0 POSITIVE")],
    }
    assert sum(len(rows) for rows in sent.values()) == 33
    for rule, rows in GROUPS.items():
        pairs = [(r, v) for r, v, _ in rows]
        assert len(pairs) == len(set(pairs)), rule
        assert pairs[: len(sent[rule])] == sent[rule], rule
        assert len(pairs) - len(sent[rule]) >= 5, rule
    assert len(ROWS) == 260
    assert {wanted for _, _, _, wanted in ROWS} == {"indeterminate", "qualitative_match", "qualitative_mismatch", "in_range", "above", "below", "no_range", REFUSED}


NEVER_A_FLAG_FROM_THE_FAULT: list[tuple[Optional[str], str]] = [
    ("4 - 6", "5.4 H"),
    ("9 - 46", "<5 H"),
    ("< 20", "<20 DETECTED"),
    ("65 - 99", "1e1000000"),
    ("65 - 99", "TNP"),
    ("65 - 99", "1:80"),
    ("65 - 99", "<1:40"),
    ("0 - 2", "3+"),
    ("<1:40", "<20"),
    ("65 - 99", ">1e13"),
    ("65 - 99 OR HIGHER", "<70"),
]


@pytest.mark.parametrize(("range_text", "result_text"), NEVER_A_FLAG_FROM_THE_FAULT, ids=[f"{r} | {v}" for r, v in NEVER_A_FLAG_FROM_THE_FAULT])
def test_the_naive_censor_fault_does_not_judge_what_the_rule_leaves_unjudged(range_text: Optional[str], result_text: str) -> None:
    assert page_says(range_text, result_text) == "indeterminate"
    assert page_says(range_text, result_text, frozenset({"naive_censor"})) == "indeterminate"


def test_the_naive_censor_fault_still_drops_the_sign_of_a_censored_number() -> None:
    assert page_says("<20", "<20") == "in_range"
    assert page_says("<20", "<20", frozenset({"naive_censor"})) == "above"
    assert page_says("55 - 300", "300+") == "indeterminate"
    assert page_says("55 - 300", "300+", frozenset({"naive_censor"})) == "in_range"


# ---------------------------------------------------------------------------
# Through the lab feed, the results page and the AI summary
# ---------------------------------------------------------------------------


def _findings(summary: str) -> int:
    """How many results the summary calls above range, below range or unexpected."""
    return summary.count(" is above range at ") + summary.count(" is below range at ") + summary.count(", which is not the expected result.")


# What the summary says about the finished results it makes no call on. It must be true for each
# kind it counts: no range, text the app could not read or place, and a lab mark that does not
# match a number the app did compare (review r45, finding 3).
COUNT_TAIL = "no call in this summary: each has no reference range, could not be read or placed against its range, or carries a lab mark that does not match its reference range."


def _unjudged(summary: str) -> int:
    found = re.search(r"(\d+) finished results have " + re.escape(COUNT_TAIL), summary)
    assert found is not None, summary
    return int(found.group(1))


def _seen_by_the_member(**change: Any) -> tuple[dict[str, Any], str, str]:
    row, before, summary, _, _ = _through_the_feed(**change)
    return row, before, summary


def _through_the_feed(**change: Any) -> tuple[dict[str, Any], str, str, TestClient, Any]:
    """Send one changed result through the lab feed. Returns its row on the results page, the
    AI summary before and after the change, the client and the member's record."""
    store = seeded_store()
    record = next(store.get(i) for i in store.ids() if store.get(i).label == "reviewed")  # type: ignore[union-attr]
    assert record is not None
    finished = next(r for r in record.results if r.get("testResult") is not None and r["id"] not in record.hidden_result_ids)
    assert (finished["biomarkerName"], finished["measurementUnits"]) == ("ALT", "U/L")
    client = TestClient(create_app(store, feed_token=TOKEN))
    headers = {"X-Member-Id": record.id}
    before = client.get(f"/members/{record.id}/ai-summary", headers=headers)
    assert before.status_code == 200
    # Counted by hand for this male member. Out of range and shown: 41 before the catalog stated more critical objects, less
    # ferritin ">1140" (now held on the Male row), plus potassium 5.41, 3.43, 3.01 and 6.49, platelets 408, 137.2, >1200, 20
    # and <=20, glucose 40.01, <41 and 249.99, hemoglobin A1c 9 and 12.5, and ferritin 1000: 55. Hepatitis C RNA POSITIVE and
    # the HIV screen's EQUIVOCAL are withheld as unexpected answers, so this member, seeded with nothing withheld, has neither.
    # Unjudged: 22 before, plus potassium >5.19 and <3.57 and platelets >392 and <142.8: 26.
    assert (_findings(before.json()["summary"]), _unjudged(before.json()["summary"])) == (55, 26)
    body = message(record.id, str(record.payload[0]["id"]), finished, message_id="rule-case-1", version=2, **change)
    delivered = client.post("/feed/lab-results", content=body, headers={"X-Feed-Token": TOKEN, "Content-Type": "application/json"})
    assert delivered.status_code == 202 and delivered.json()["outcome"] == "applied", delivered.text
    rows = client.get(f"/members/{record.id}/results", headers=headers)
    summary = client.get(f"/members/{record.id}/ai-summary", headers=headers)
    assert rows.status_code == 200 and summary.status_code == 200
    row = next(r for r in rows.json() if r["id"] == finished["id"])
    assert row["display"] == change["testResult"] and row["reference_range"] == change.get("questReferenceRange", "9 - 46")
    return row, before.json()["summary"], summary.json()["summary"], client, record


UNJUDGED_THROUGH_THE_FEED: list[tuple[str, str, str]] = [
    ("R1", "TNP", "NEGATIVE"),
    ("R4", "150", "65 - 99 OR HIGHER"),
    ("R5", "1:80", "9 - 46"),
    ("R5", "1e400", ">= 40"),
]


@pytest.mark.parametrize(("rule", "result_text", "range_text"), UNJUDGED_THROUGH_THE_FEED, ids=[f"{rule}: {r} | {v}" for rule, v, r in UNJUDGED_THROUGH_THE_FEED])
def test_a_result_the_rule_cannot_judge_is_indeterminate_on_the_page_and_only_counted_in_the_summary(rule: str, result_text: str, range_text: str) -> None:
    row, before, summary = _seen_by_the_member(testResult=result_text, questReferenceRange=range_text)
    assert row["flag"] == "indeterminate", rule
    # The summary counts the result among those it makes no call on, and that count is the
    # only thing that changes. It does not call the result above range, below range or unexpected.
    assert summary == before.replace("26 finished results have", "27 finished results have")
    assert (_findings(summary), _unjudged(summary)) == (55, 27)
    assert f"ALT is {result_text}" not in summary
    assert f"ALT is above range at {result_text} " not in summary and f"ALT is below range at {result_text} " not in summary


def test_another_spelling_of_the_expected_word_is_a_match_and_the_summary_says_nothing_about_it() -> None:
    row, before, summary = _seen_by_the_member(testResult="NON REACTIVE", questReferenceRange="NON-REACTIVE")
    assert row["flag"] == "qualitative_match"
    assert summary == before
    assert "NON REACTIVE" not in summary


def test_a_positive_word_against_a_cutoff_is_unexpected_on_the_page_and_in_the_summary() -> None:
    row, before, summary = _seen_by_the_member(testResult="POSITIVE", questReferenceRange="<1.0 NEGATIVE", testResultOutOfRange=True)
    assert row["flag"] == "qualitative_mismatch"
    assert "ALT is POSITIVE, which is not the expected result. The expected result is <1.0 NEGATIVE." in summary
    assert (_findings(summary), _unjudged(summary)) == (56, 26)


# ---------------------------------------------------------------------------
# A result the app cannot judge while the lab's own call is "out of range"
# ---------------------------------------------------------------------------

LAB_MARKED = "The lab marked your ALT result out of range. This summary cannot confirm that from the reference range, so ask your clinician about it."
MARK_CONFLICT = ("The lab marked your ALT result out of range. The mark beside the number does not match the reference range, "
                 "so this summary makes no call of its own. Ask your clinician about it.")
NO_RANGE_MARKED = "The lab marked your ALT result out of range. The lab sent no reference range for it, so ask your clinician about it."
LAB_SENTENCES = {LAB_MARKED, MARK_CONFLICT, NO_RANGE_MARKED}
# The row's unjudged_reason that goes with each sentence. The page reads the same field.
REASON_FOR = {LAB_MARKED: "not_placed", MARK_CONFLICT: "mark_conflict", NO_RANGE_MARKED: "no_range"}


def test_the_input_the_review_sent_is_now_above_range_on_the_page_and_in_the_summary() -> None:
    row, before, summary, client, record = _through_the_feed(testResult="450 H", testResultOutOfRange=True)
    assert (row["flag"], row["lab_out_of_range"], row["display"]) == ("above", True, "450 H")
    assert "ALT is above range at 450 H U/L (reference 9 - 46)." in summary
    assert (_findings(summary), _unjudged(summary)) == (56, 26)
    assert LAB_MARKED not in summary
    assert flags_agree_with_lab_call(client, record) == []


# (result, range, the sentence the summary adds). Every row is flagged indeterminate.
UNJUDGED_AND_MARKED_BY_THE_LAB: list[tuple[str, Optional[str], str]] = [
    # The number was compared with the range and only the lab's mark beside it disagrees. The
    # sentence claims nothing about what the range can confirm (review r45, finding 2).
    ("5.4 H", "4 - 6", MARK_CONFLICT),  # the review of 2026-12-08: the lab's mark against a number inside the range
    ("20 A", "9 - 46", MARK_CONFLICT),
    ("20 *", "9 - 46", MARK_CONFLICT),
    ("450 L", "9 - 46", MARK_CONFLICT),  # 450 is outside 9 - 46, so the range does confirm "out of range"
    ("450 LL", "9 - 46", MARK_CONFLICT),
    ("2 H", "4 - 6", MARK_CONFLICT),
    ("46 H", "9 - 46", MARK_CONFLICT),
    # A range is printed and the app could not read the result or the range, or could not place one against the other.
    ("1e1000000", "9 - 46", LAB_MARKED),  # the review of 2026-12-08: this text made the page answer 500
    ("5", "0 - 1e1000000", LAB_MARKED),
    ("<20 DETECTED", "< 20", LAB_MARKED),
    ("450 mg/dL", "9 - 46", LAB_MARKED),
    ("1,200", "9 - 46", LAB_MARKED),
    ("450", "9 - 46 OR HIGHER", LAB_MARKED),
    ("450", "9 -", LAB_MARKED),
    ("1:80", "9 - 46", LAB_MARKED),
    ("3+", "0 - 2", LAB_MARKED),
    ("<50", "9 - 46", LAB_MARKED),
    (">45.08", "9 - 46", LAB_MARKED),
    ("POSITIVE", "9 - 46", LAB_MARKED),
    ("TNP", "9 - 46", LAB_MARKED),
    ("<5 H", "4 - 6", LAB_MARKED),  # a mark beside a censored number the range cannot place
    # No range was sent, and the result is a no-result code or text the reader refuses, so the flag
    # is indeterminate and not no_range. The sentence may not mention a range (review r45, finding 1).
    ("TNP", None, NO_RANGE_MARKED),
    ("1,200", None, NO_RANGE_MARKED),
    ("450 mg/dL", None, NO_RANGE_MARKED),
    ("QNS", "", NO_RANGE_MARKED),
]


@pytest.mark.parametrize(("result_text", "range_text", "sentence"), UNJUDGED_AND_MARKED_BY_THE_LAB, ids=[f"{r} | {v}" for v, r, _ in UNJUDGED_AND_MARKED_BY_THE_LAB])
def test_an_unjudged_result_the_lab_marked_out_of_range_says_so_on_the_row_and_in_the_summary(result_text: str, range_text: Optional[str], sentence: str) -> None:
    row, before, summary, client, record = _through_the_feed(testResult=result_text, questReferenceRange=range_text, testResultOutOfRange=True)
    # The flag stays one of the seven the API lists, and the row carries the lab's call.
    assert (row["flag"], row["lab_out_of_range"]) == ("indeterminate", True)
    assert row["unjudged_reason"] == REASON_FOR[sentence]
    # The summary names the result once, in the sentence below, and changes nowhere else. It
    # gives no direction and repeats neither the result text nor the range.
    assert sentence in summary
    assert summary.replace(sentence + " ", "", 1) == before
    assert not any(other in summary for other in LAB_SENTENCES - {sentence})
    assert (_findings(summary), _unjudged(summary)) == (55, 26)
    assert not re.search(r"\b(?:above|below|high|higher|low|lower|elevated)\b|\d", sentence)
    # What the app wrote, read from the summary: only a result with a printed range the app could
    # not read or place is said to be beyond confirming, and no result is said to be "not compared".
    assert ("cannot confirm" in summary) is (sentence == LAB_MARKED)
    assert ("no reference range for it" in summary) is (sentence == NO_RANGE_MARKED)
    assert "compare" not in summary
    # The check catalog accepts this state, because the row passes the lab's call on.
    assert flags_agree_with_lab_call(client, record) == []


@pytest.mark.parametrize(("result_text", "range_text"), [("5.4 H", "4 - 6"), ("20 A", "9 - 46"), ("450 L", "9 - 46")])
def test_a_result_whose_lab_mark_disagrees_with_the_number_is_counted_in_a_sentence_that_is_true_for_it(result_text: str, range_text: str) -> None:
    # Review r45, finding 3: with the lab's call false these were counted under "could not be
    # compared with one", and the rule had compared each of them.
    row, before, summary = _seen_by_the_member(testResult=result_text, questReferenceRange=range_text, testResultOutOfRange=False)
    assert (row["flag"], row["lab_out_of_range"], row["unjudged_reason"]) == ("indeterminate", False, "mark_conflict")
    assert f"27 finished results have {COUNT_TAIL} Ask your clinician about them." in summary
    assert summary == before.replace("26 finished results have", "27 finished results have")
    assert "compare" not in summary and "The lab marked" not in summary


ZERO_WIDTH_SPACE = chr(0x200B)
ZERO_WIDTH_NO_BREAK_SPACE = chr(0xFEFF)
# Review r49, finding 1. What a lab prints in the range field to say it gives no range, in the
# spellings the rule lists and with spaces or zero-width characters around them. Until that review
# each of these got the sentence about "the range printed here" beside a Reference cell that read "None given".
PLACEHOLDER_RANGES = ["None given", "NONE GIVEN", "none", "None", "Not Estab.", "NOT ESTAB.", "Not Established", "NOT ESTABLISHED", "N/A", "n/a",
                      "NA", "na", "-", "--", ".", "  None given ", "\tN/A\n", ZERO_WIDTH_SPACE, ZERO_WIDTH_SPACE + "N/A" + ZERO_WIDTH_NO_BREAK_SPACE,
                      " " + ZERO_WIDTH_SPACE + " "]


@pytest.mark.parametrize("lab_call", [True, False], ids=["lab call true", "lab call false"])
@pytest.mark.parametrize("result_text", ["450", "TNP"])
@pytest.mark.parametrize("range_text", PLACEHOLDER_RANGES, ids=[ascii(t) for t in PLACEHOLDER_RANGES])
def test_a_range_text_that_says_there_is_no_range_counts_as_no_range_sent(range_text: str, result_text: str, lab_call: bool) -> None:
    row, before, summary, client, record = _through_the_feed(testResult=result_text, questReferenceRange=range_text, testResultOutOfRange=lab_call)
    # The flag stays indeterminate: the answer key refuses this range text as the app's reader does.
    assert (row["flag"], row["lab_out_of_range"], row["reference_range"]) == ("indeterminate", lab_call, range_text)
    assert row["unjudged_reason"] == "no_range"
    if lab_call:
        assert NO_RANGE_MARKED in summary
        assert summary.replace(NO_RANGE_MARKED + " ", "", 1) == before
        assert "cannot confirm" not in summary and MARK_CONFLICT not in summary
        assert (_findings(summary), _unjudged(summary)) == (55, 26)
    else:
        assert "The lab marked" not in summary
        assert summary == before.replace("26 finished results have", "27 finished results have")
    # The catalog check grades the reason against the feed's range text with the same list.
    assert _unjudged_reason_problems("ALT", row, {"questReferenceRange": range_text}) == []
    assert flags_agree_with_lab_call(client, record) == []


@pytest.mark.parametrize("range_text", ["See note", "None given.", "N/A mg/dL", "---", "Not Estab", "NONE SEEN OR RARE"])
def test_a_range_text_that_is_not_on_the_list_is_still_a_printed_range(range_text: str) -> None:
    row, before, summary = _seen_by_the_member(testResult="450", questReferenceRange=range_text, testResultOutOfRange=True)
    assert (row["flag"], row["unjudged_reason"]) == ("indeterminate", "not_placed")
    assert LAB_MARKED in summary and NO_RANGE_MARKED not in summary


def test_under_the_naive_censor_fault_the_row_and_the_summary_name_the_same_reason() -> None:
    # Review r49, finding 5 (mutants A9 and M2). Clean, "<50" straddles the upper bound of 9 - 46 and
    # was never placed. With the fault the bare 50 is above the range and the low mark beside it
    # disagrees. The row and the summary each work the reason out, and both must do it with the fault.
    for faults, reason, sentence in ((frozenset[str](), "not_placed", LAB_MARKED), (frozenset({"naive_censor"}), "mark_conflict", MARK_CONFLICT)):
        store = seeded_store()
        record = next(store.get(i) for i in store.ids() if store.get(i).label == "reviewed")  # type: ignore[union-attr]
        assert record is not None
        finished = next(r for r in record.results if r.get("testResult") is not None and r["id"] not in record.hidden_result_ids)
        assert finished["biomarkerName"] == "ALT"
        finished["testResult"], finished["questReferenceRange"], finished["testResultOutOfRange"] = "<50 L", "9 - 46", True
        client = TestClient(create_app(store, faults=faults))
        headers = {"X-Member-Id": record.id}
        row = next(r for r in client.get(f"/members/{record.id}/results", headers=headers).json() if r["id"] == finished["id"])
        summary = client.get(f"/members/{record.id}/ai-summary", headers=headers).json()["summary"]
        assert (row["flag"], row["lab_out_of_range"], row["unjudged_reason"]) == ("indeterminate", True, reason), sorted(faults)
        assert [s for s in sorted(LAB_SENTENCES) if s in summary] == [sentence], sorted(faults)
        assert REASON_FOR[sentence] == row["unjudged_reason"]
        # The same with the lab's call false: the row keeps the reason and the summary only counts the result.
        finished["testResultOutOfRange"] = False
        row = next(r for r in client.get(f"/members/{record.id}/results", headers=headers).json() if r["id"] == finished["id"])
        summary = client.get(f"/members/{record.id}/ai-summary", headers=headers).json()["summary"]
        assert (row["flag"], row["lab_out_of_range"], row["unjudged_reason"]) == ("indeterminate", False, reason), sorted(faults)
        assert "The lab marked your ALT result" not in summary


# (result, range, flag, reason). The reason is None for every flag but no_range and indeterminate.
WHY_UNJUDGED: list[tuple[Optional[str], Optional[str], Optional[str], Optional[str]]] = [
    ("450", None, "no_range", "no_range"),
    ("450 H", "", "no_range", "no_range"),
    ("450", "   ", "no_range", "no_range"),
    ("TNP", None, "indeterminate", "no_range"),
    ("1,200", " ", "indeterminate", "no_range"),
    ("1e1000000", None, "indeterminate", "no_range"),
    ("5.4 H", "4 - 6", "indeterminate", "mark_conflict"),
    ("450 L", "9 - 46", "indeterminate", "mark_conflict"),
    ("20 ll", "9 - 46", "indeterminate", "mark_conflict"),
    ("3 *", "0 - 5", "indeterminate", "mark_conflict"),
    ("<5 A", "< 10", "indeterminate", "mark_conflict"),  # a censored number that lies wholly inside the range
    ("0.5 H", "<1.0 NEGATIVE", "indeterminate", "mark_conflict"),
    ("<5 H", "4 - 6", "indeterminate", "not_placed"),  # the censored number straddles a bound, so it was not placed
    ("<50 H", "9 - 46", "indeterminate", "not_placed"),
    ("450 H", "NEGATIVE", "indeterminate", "not_placed"),
    ("450 H", "<1:40", "indeterminate", "not_placed"),
    ("TNP", "9 - 46", "indeterminate", "not_placed"),
    ("1,200", "9 - 46", "indeterminate", "not_placed"),
    ("450", "9 - 46 OR HIGHER", "indeterminate", "not_placed"),
    ("5", "0 - 1e1000000", "indeterminate", "not_placed"),
    ("1e1000000 H", "9 - 46", "indeterminate", "not_placed"),
    ("1:80", "9 - 46", "indeterminate", "not_placed"),
    ("<20 DETECTED", "< 20", "indeterminate", "not_placed"),
    # Review r49, finding 1: a range text that only says there is no range counts as no range sent.
    ("450", "None given", "indeterminate", "no_range"),
    ("TNP", "N/A", "indeterminate", "no_range"),
    ("450 H", "Not Estab.", "indeterminate", "no_range"),
    ("1,200", ".", "indeterminate", "no_range"),
    ("450", ZERO_WIDTH_SPACE, "indeterminate", "no_range"),
    # Text near one of those that says more, or says it another way, is still a printed range the app could not read.
    ("450", "See note", "indeterminate", "not_placed"),
    ("450", "None given.", "indeterminate", "not_placed"),
    ("450", "N/A mg/dL", "indeterminate", "not_placed"),
    ("450", "---", "indeterminate", "not_placed"),
    ("450", "None" + ZERO_WIDTH_SPACE + "given", "indeterminate", "not_placed"),
    ("450", "Not Estab", "indeterminate", "not_placed"),
    ("450 H", "9 - 46", "above", None),
    ("20", "9 - 46", "in_range", None),
    ("POSITIVE", "NEGATIVE", "qualitative_mismatch", None),
    (None, "9 - 46", None, None),
    (None, None, None, None),
]


@pytest.mark.parametrize(("result_text", "range_text", "flag_wanted", "reason"), WHY_UNJUDGED, ids=[f"{r!r} | {v!r}" for v, r, _, _ in WHY_UNJUDGED])
def test_the_reason_a_result_is_unjudged_is_the_one_its_sentence_needs(result_text: Optional[str], range_text: Optional[str], flag_wanted: Optional[str], reason: Optional[str]) -> None:
    result = {"id": "r", "testResult": result_text, "questReferenceRange": range_text}
    shown = shown_flag(result, frozenset())
    assert shown == flag_wanted
    assert why_unjudged(result, shown, frozenset()) == reason


def test_the_reason_follows_the_flag_it_is_given_and_the_planted_fault() -> None:
    # A judged flag has no reason even when the text alone would give one, and a pending result has none.
    marked = {"id": "r", "testResult": "5.4 H", "questReferenceRange": "4 - 6"}
    assert why_unjudged(marked, "in_range", frozenset()) is None
    assert why_unjudged({"id": "r", "testResult": None, "questReferenceRange": None}, "indeterminate", frozenset()) is None
    # naive_censor compares the bare number. Clean, "<50" straddles the upper bound and was never
    # placed. With the fault the number 50 is above the range and the low mark beside it disagrees.
    censored = {"id": "r", "testResult": "<50 L", "questReferenceRange": "9 - 46"}
    on = frozenset({"naive_censor"})
    assert (shown_flag(censored, frozenset()), why_unjudged(censored, "indeterminate", frozenset())) == ("indeterminate", "not_placed")
    assert (shown_flag(censored, on), why_unjudged(censored, "indeterminate", on)) == ("indeterminate", "mark_conflict")


def test_the_reason_is_worked_out_without_a_second_log_line_or_count(caplog: pytest.LogCaptureFixture) -> None:
    counted: list[int] = []
    refused = {"id": "r", "testResult": "450 mg/dL", "questReferenceRange": "9 - 46", "questBiomarkerId": "98750603"}
    with caplog.at_level(logging.WARNING, logger="app.logic"):
        shown = shown_flag(refused, frozenset(), lambda: counted.append(1))
        assert why_unjudged(refused, shown, frozenset()) == "not_placed"
    assert counted == [1] and len([r for r in caplog.records if r.name == "app.logic"]) == 1


def test_an_unjudged_result_the_lab_did_not_mark_is_only_counted() -> None:
    row, before, summary, client, record = _through_the_feed(testResult="450 mg/dL", testResultOutOfRange=False)
    assert (row["flag"], row["lab_out_of_range"]) == ("indeterminate", False)
    assert "The lab marked" not in summary
    assert summary == before.replace("26 finished results have", "27 finished results have")
    assert flags_agree_with_lab_call(client, record) == []


class _Rows:
    """A stand-in for the client that answers /results with the rows it was given."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.status_code = 200

    def get(self, path: str, headers: dict[str, str]) -> "_Rows":
        return self

    def json(self) -> list[dict[str, Any]]:
        return self.rows


@pytest.mark.parametrize(
    ("flag_shown", "call_shown", "lab_call", "problems"),
    [
        ("indeterminate", True, True, 0),  # the one state the check accepts since 2026-12-07
        ("indeterminate", None, True, 1),  # the row does not pass the lab's call on
        ("indeterminate", False, True, 1),
        ("in_range", True, True, 1),
        ("qualitative_match", True, True, 1),
        ("no_range", True, True, 0),  # accepted since 2026-12-08, like indeterminate
        ("no_range", None, True, 1),
        ("no_range", False, True, 1),
        ("no_range", False, False, 0),
        ("above", True, True, 0),
        ("above", False, False, 1),
        ("indeterminate", False, False, 0),
        ("in_range", False, False, 0),
    ],
)
def test_the_lab_call_check_accepts_indeterminate_only_when_the_row_passes_the_call_on(flag_shown: str, call_shown: Optional[bool], lab_call: bool, problems: int) -> None:
    store = seeded_store()
    record = next(store.get(i) for i in store.ids() if store.get(i).label == "reviewed")  # type: ignore[union-attr]
    assert record is not None
    finished = next(r for r in record.results if r.get("testResult") is not None)
    finished["testResultOutOfRange"] = lab_call
    row = {"id": finished["id"], "name": "ALT", "display": "450 mg/dL", "flag": flag_shown, "lab_out_of_range": call_shown}
    assert len(flags_agree_with_lab_call(_Rows([row]), record)) == problems  # type: ignore[arg-type]


def _refusals(client: TestClient) -> dict[str, float]:
    families = text_string_to_metric_families(client.get("/metrics").text)
    return {s.labels["surface"]: s.value for family in families for s in family.samples if s.name == "lab_results_unreadable_text_total"}


def test_text_the_reader_refuses_is_counted_and_logged_without_the_members_values(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="app.logic"):
        row, _, _, client, record = _through_the_feed(testResult="450 mg/dL", testResultOutOfRange=True)
        # _through_the_feed reads the summary before the change, then the page and the summary after it.
        assert _refusals(client) == {"results": 1.0, "ai_summary": 1.0}
        client.get(f"/members/{record.id}/results", headers={"X-Member-Id": record.id})
        assert _refusals(client) == {"results": 2.0, "ai_summary": 1.0}
        assert "# HELP lab_results_unreadable_text_total Rows served whose result or range text the reader refused, by surface\n" in client.get("/metrics").text
    lines = [r.getMessage() for r in caplog.records if r.name == "app.logic"]
    assert lines == ["lab text not read: text runs on after the number (lab code " + row["quest_code"] + ")"] * 3
    assert re.fullmatch(r"[0-9]{1,10}", row["quest_code"])
    for line in lines:
        assert "450" not in line and "mg/dL" not in line and "9 - 46" not in line and record.id not in line and row["id"] not in line


def test_a_result_the_rule_reads_and_leaves_unjudged_is_not_counted_as_refused() -> None:
    _, _, _, client, _ = _through_the_feed(testResult="1:80", testResultOutOfRange=True)
    assert _refusals(client) == {"results": 0.0, "ai_summary": 0.0}


def test_a_result_with_no_range_that_the_lab_marked_out_of_range_says_so_on_the_row_and_in_the_summary() -> None:
    row, before, summary, client, record = _through_the_feed(testResult="450", questReferenceRange=None, testResultOutOfRange=True)
    assert (row["flag"], row["lab_out_of_range"], row["reference_range"], row["unjudged_reason"]) == ("no_range", True, None, "no_range")
    assert NO_RANGE_MARKED in summary and LAB_MARKED not in summary
    assert summary.replace(NO_RANGE_MARKED + " ", "", 1) == before
    assert (_findings(summary), _unjudged(summary)) == (55, 26)
    assert not re.search(r"\b(?:above|below|high|higher|low|lower|elevated)\b|\d", NO_RANGE_MARKED)
    assert flags_agree_with_lab_call(client, record) == []


def test_a_result_with_no_range_that_the_lab_did_not_mark_is_only_counted() -> None:
    row, before, summary, client, record = _through_the_feed(testResult="450", questReferenceRange=None, testResultOutOfRange=False)
    assert (row["flag"], row["lab_out_of_range"], row["unjudged_reason"]) == ("no_range", False, "no_range")
    assert "The lab marked" not in summary
    assert summary == before.replace("26 finished results have", "27 finished results have")


@pytest.mark.parametrize("change", [{"testResult": "1e1000000"}, {"testResult": "5", "questReferenceRange": "0 - 1e1000000"}, {"testResult": "-1e1000000 H"}, {"testResult": "1e-1000000"}],
                         ids=["result", "range", "marked result", "tiny result"])
def test_a_number_with_a_seven_digit_exponent_does_not_take_the_page_down(change: dict[str, str]) -> None:
    # Until 2026-12-08 the first three answered 500 on the results page and the AI summary:
    # abs() of such a number raises decimal.Overflow, which is not a ValueError.
    row, before, summary, client, record = _through_the_feed(testResultOutOfRange=False, **change)
    rows = client.get(f"/members/{record.id}/results", headers={"X-Member-Id": record.id})
    assert rows.status_code == 200 and len(rows.json()) == 183  # 221 seeded for a male member, less the 37 left out of one with nothing held, less the one the results record hides
    assert client.get(f"/members/{record.id}/ai-summary", headers={"X-Member-Id": record.id}).status_code == 200
    assert row["flag"] == ("below" if change["testResult"] == "1e-1000000" else "indeterminate")


def test_arithmetic_the_reader_cannot_do_is_indeterminate_and_logged_with_a_fixed_sentence(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    # The second line of defence: if a number ever reaches arithmetic that overflows, the row
    # is indeterminate and the page loads. Nothing of the exception's own text is logged.
    import decimal

    import app.logic as logic

    def overflow(text: str) -> None:
        raise decimal.Overflow("secret-value-450")

    monkeypatch.setattr(logic, "read_result", overflow)
    counted: list[int] = []
    with caplog.at_level(logging.WARNING, logger="app.logic"):
        assert shown_flag({"id": "r", "testResult": "450", "questReferenceRange": "9 - 46", "questBiomarkerId": "98750603"}, frozenset(), lambda: counted.append(1)) == "indeterminate"
    assert counted == [1]
    assert [r.getMessage() for r in caplog.records if r.name == "app.logic"] == ["lab text not read: a number the reader cannot compute with (lab code 98750603)"]


@pytest.mark.parametrize(
    ("code", "printed"),
    [
        ("98750603", "lab code 98750603"),
        ("1", "lab code 1"),
        ("1234567890", "lab code 1234567890"),
        ("12345678901", "lab code not printable"),
        ("John-Smith", "lab code not printable"),
        ("DOB-1980-01-02", "lab code not printable"),
        ("7734d7c1-c7fd-4805-a", "lab code not printable"),
        ("ABC12", "lab code not printable"),
        ("\u0663\u0664", "lab code not printable"),
        ("X\nWARNING forged line member=123", "lab code not printable"),
        ("98750603\n", "lab code not printable"),
        ("9875 0603", "lab code not printable"),
        ("450 mg/dL", "lab code not printable"),
        ("", "lab code not printable"),
        (None, "lab code not printable"),
        (98750603, "lab code not printable"),
    ],
)
def test_the_log_line_prints_the_lab_code_only_when_it_is_short_and_plain(code: Any, printed: str, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="app.logic"):
        assert shown_flag({"id": "r", "testResult": "450 mg/dL", "questReferenceRange": "9 - 46", "questBiomarkerId": code}, frozenset()) == "indeterminate"
    lines = [r.getMessage() for r in caplog.records if r.name == "app.logic"]
    assert lines == [f"lab text not read: text runs on after the number ({printed})"]
    assert "\n" not in lines[0] and "forged" not in lines[0]


def test_a_lab_code_with_a_line_break_sent_through_the_feed_is_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="app.logic"):
        row, _, _, client, record = _through_the_feed(testResult="450 mg/dL", testResultOutOfRange=True, questBiomarkerId="X\nWARNING forged line member=123")
    assert row["flag"] == "indeterminate"
    lines = [r.getMessage() for r in caplog.records if r.name == "app.logic"]
    assert lines == ["lab text not read: text runs on after the number (lab code not printable)"] * 2


def test_the_page_words_the_labs_call_for_a_result_it_cannot_judge() -> None:
    # This reads the page source, so it fails if a branch or a sentence is taken out and it does not prove
    # what a browser renders. tests/e2e/test_lab_call_wording.py reads all five sentences in a browser.
    page = (Path(__file__).resolve().parents[2] / "app" / "web" / "index.html").read_text(encoding="utf-8")
    # Each branch on its own line with the sentence it returns, so that swapping two sentences fails.
    no_range = '  if (r.unjudged_reason === "no_range" && r.lab_out_of_range === true) return LAB_MARKED_NO_RANGE_TEXT;\n'
    mark = '  if (r.unjudged_reason === "mark_conflict" && r.lab_out_of_range === true) return LAB_MARK_CONFLICT_TEXT;\n'
    cannot_confirm = '  if (r.flag === "indeterminate" && r.lab_out_of_range === true) return LAB_MARKED_TEXT;\n'
    assert no_range in page and mark in page and cannot_confirm in page
    # The two narrower cases are asked first, so the "cannot confirm that from the range" sentence is
    # left for an indeterminate result that has a printed range and no mark in conflict.
    assert page.index(no_range) < page.index(mark) < page.index(cannot_confirm)
    assert 'r.flag === "no_range"' not in page
    assert ('const LAB_MARK_CONFLICT_TEXT = "The lab marked this result out of range. The mark beside the number does not match '
            'the range printed here, so this page makes no call of its own.";\n') in page
    assert '  if (r.flag === "in_range" && r.lab_out_of_range === true) return LAB_MARKED_IN_RANGE_TEXT;\n' in page
    assert '  if (r.flag === "qualitative_match" && r.lab_out_of_range === true) return LAB_MARKED_EXPECTED_TEXT;\n' in page
    assert 'const LAB_MARKED_TEXT = "The lab marked this result out of range. This page cannot confirm that from the range printed here.";\n' in page
    assert 'const LAB_MARKED_NO_RANGE_TEXT = "The lab marked this result out of range. The lab gave no range to compare it with.";\n' in page
    assert 'const LAB_MARKED_IN_RANGE_TEXT = "The lab marked this result out of range, although the number is inside the range printed here. Ask your clinician about it.";\n' in page
    assert 'const LAB_MARKED_EXPECTED_TEXT = "The lab marked this result out of range, although it is the result the range printed here expects. Ask your clinician about it.";\n' in page
    # A row the lab marked out of range is not painted in the colour of a result in range.
    assert '  if ((r.flag === "in_range" || r.flag === "qualitative_match") && r.lab_out_of_range === true) return "flag-lab_marked";\n' in page
    assert 'tr.append(el("td", flagText(r), { class: flagClass(r) }));' in page
    assert ".flag-lab_marked" not in page.split("</style>")[0]  # no rule of its own, so the cell takes the text colour
    assert "no_range: \"No range\"" in page
    assert "indeterminate: \"Can't tell from this result\"" in page


# ---------------------------------------------------------------------------
# A result the rule calls in range or expected while the lab's own call is "out of range"
# ---------------------------------------------------------------------------

IN_RANGE_MARKED = "The lab marked your ALT result out of range, although the number is inside the reference range printed with it. Ask your clinician about it."
EXPECTED_MARKED = "The lab marked your ALT result out of range, although it is the result the reference range printed with it expects. Ask your clinician about it."

JUDGED_FINE_AND_MARKED_BY_THE_LAB: list[tuple[str, str, str, str]] = [
    ("5.4", "4 - 6", "in_range", IN_RANGE_MARKED),  # the row the second review of 2026-12-08 sent
    ("<1.0 NEG", "<1.0 NEGATIVE", "in_range", IN_RANGE_MARKED),
    ("46", "9 - 46", "in_range", IN_RANGE_MARKED),
    ("NEGATIVE", "NEGATIVE", "qualitative_match", EXPECTED_MARKED),
    ("Non Reactive", "NON-REACTIVE", "qualitative_match", EXPECTED_MARKED),
    ("NEGATIVE", "<1.0 NEGATIVE", "qualitative_match", EXPECTED_MARKED),
]


@pytest.mark.parametrize(("result_text", "range_text", "flag_wanted", "sentence"), JUDGED_FINE_AND_MARKED_BY_THE_LAB, ids=[f"{r} | {v}" for v, r, _, _ in JUDGED_FINE_AND_MARKED_BY_THE_LAB])
def test_a_result_inside_its_range_that_the_lab_marked_out_of_range_is_not_plain_reassurance(result_text: str, range_text: str, flag_wanted: str, sentence: str) -> None:
    row, before, summary, client, record = _through_the_feed(testResult=result_text, questReferenceRange=range_text, testResultOutOfRange=True)
    # The flag is what the rule computes, and the row carries the lab's call beside it.
    assert (row["flag"], row["lab_out_of_range"]) == (flag_wanted, True)
    # The summary names the result once and changes nowhere else. It gives no direction and no value.
    assert sentence in summary
    assert summary.replace(sentence + " ", "", 1) == before
    assert (_findings(summary), _unjudged(summary)) == (55, 26)
    assert not re.search(r"\b(?:above|below|high|higher|low|lower|elevated|within)\b|\d", sentence)
    # The pair is still a data problem, and the check catalog still says so.
    problems = flags_agree_with_lab_call(client, record)
    assert len(problems) == 1 and problems[0].endswith(f"app flag {flag_wanted} but the lab's out-of-range call is True")


@pytest.mark.parametrize(("result_text", "range_text", "flag_wanted"), [("5.4", "4 - 6", "in_range"), ("NEGATIVE", "NEGATIVE", "qualitative_match")])
def test_a_result_inside_its_range_that_the_lab_did_not_mark_adds_nothing_to_the_summary(result_text: str, range_text: str, flag_wanted: str) -> None:
    row, before, summary, client, record = _through_the_feed(testResult=result_text, questReferenceRange=range_text, testResultOutOfRange=False)
    assert (row["flag"], row["lab_out_of_range"]) == (flag_wanted, False)
    assert summary == before and "The lab marked" not in summary
    assert flags_agree_with_lab_call(client, record) == []


@pytest.mark.parametrize(("result_text", "range_text"), [("5", "4 - 6"), ("7 H", "4 - 6"), ("3 L", "4 - 6")])
def test_a_result_the_lab_did_not_mark_or_whose_mark_agrees_with_the_number_is_no_mark_conflict(result_text: str, range_text: str) -> None:
    # Diff mutation found that no test called mark_disagrees on a result the number placed: the
    # app only asks it about indeterminate rows, so its own promise went untested.
    assert mark_disagrees(read_result(result_text), read_range(range_text)) is False
