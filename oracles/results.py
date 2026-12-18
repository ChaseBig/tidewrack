"""Parse displayed lab results and classify them against a reference range.

The hard case is censoring. A result shown as "<20" means the true value is
somewhere below 20, often below the lab's detection limit. Comparing the
stored number 20 against a range of "below 20" wrongly says out of range.
This module treats a censored result as an interval and only calls it in or
out of range when the whole interval lands on one side.

A span of counts ("6-10" cells per high-power field) is placed by another rule, the
one app/flagging.py uses: any count above the range makes it above, else any count
below makes it below, else it is in range. Until 2026-12-12 this module placed a span
as it places a censored value, so "4-6" against "< OR = 5" was indeterminate. A span
is not one unknown value: one that reaches past a bound reports counts past it.

A number with the lab's own abnormal mark after a space ("450 H", "3.1 L", "450 HH",
"7.2 A", "450 *") is read as the number, and the mark is kept as what the lab called
the result. Where the lab's call and the number's place against the range disagree,
the classification is indeterminate ("5.4 H" against "4 - 6"). After a censored number
a label is read for what it says: "<20 DETECTED" against "<20 NOT DETECTED" is a
mismatch, "<1.0 NEG" is judged by its number, and a label this module does not know
is refused. A review on 2026-12-08 found both cases classified as in range.

Since a review on 2026-12-07 four more results are left unjudged. A code that says
there is no result ("TNP") is indeterminate against any range. A titer or a
dipstick grade ("3+") against an amount range, and an amount against a titer
range, are indeterminate. A number above 1e12 is refused. Against a cutoff that
carries a label ("<1.0 NEGATIVE"), a word that says something was found is a
mismatch and a word this module does not know is indeterminate.

Since a review on 2026-12-12 the urine microscopy and dipstick results in the provider's
member data are judged, as the lab's own flag on them reads. A word that says nothing was
found ("NONE SEEN") against a cutoff with no lower end that takes in zero ("< OR = 5 /HPF")
is a count of zero, so in range. A dipstick grade ("3+") against a word that says nothing
was found ("NEGATIVE") is a mismatch. A class written with a slash ("0/1", an allergy class)
is read as text.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from enum import Enum
from typing import Optional, cast

from contracts.classification import Classification
from oracles.ranges import LARGEST_REPORTED, OR_EQUAL, Range, RangeKind, or_equal, parse_range, spelling_of


class Censor(str, Enum):
    NONE = "none"
    BELOW = "below"          # "<20": true value < 20
    BELOW_OR_EQUAL = "le"    # "<=20"
    ABOVE = "above"          # ">300": true value > 300
    ABOVE_OR_EQUAL = "ge"    # ">=300" or "300+"


class Measure(str, Enum):
    """What a result's number counts."""

    AMOUNT = "amount"      # "15", "<20", "300+"
    DILUTION = "dilution"  # "1:80"
    GRADE = "grade"        # "3+" on a dipstick


class LabCall(str, Enum):
    """What the lab's own mark beside a number says."""

    HIGH = "high"          # H, HH
    LOW = "low"            # L, LL
    ABNORMAL = "abnormal"  # A, *


@dataclass(frozen=True)
class Result:
    """A parsed result: either a number (maybe censored) or qualitative text."""

    value: Optional[float] = None
    censor: Censor = Censor.NONE
    text: Optional[str] = None
    measure: Measure = Measure.AMOUNT
    lab_called: Optional[LabCall] = None  # the lab's own mark beside the number, if it printed one
    # "<20 DETECTED": the label after a censored number says something was found. Left out of the oracle mutation
    # run for one mutant: a default of None behaves the same as False, because the one reader tests it for truth, and
    # mutmut cannot leave out a single mutant. A default of True is caught by tests/oracles/test_results.py.
    label_says_found: bool = False  # pragma: no mutate
    span_top: Optional[float] = None  # "6-10": the top of a span of counts the lab reported; `value` is its bottom

    def __post_init__(self) -> None:
        if (self.value is None) == (self.text is None):
            raise ValueError("a result is either numeric (value) or qualitative (text), not both or neither")
        if self.value is not None and not math.isfinite(self.value):
            raise ValueError("result value must be finite")
        if self.span_top is not None and (self.value is None or self.censor is not Censor.NONE or not self.value <= self.span_top):
            raise ValueError(f"a span runs from a plain number up to its top, got {self.value} to {self.span_top}")

    @property
    def interval(self) -> tuple[float, float, bool, bool]:
        """(low, high, low_inclusive, high_inclusive) of possible true values."""
        if self.value is None:
            raise TypeError("qualitative results have no numeric interval")
        v = self.value
        if self.span_top is not None:
            return v, self.span_top, True, True
        if self.censor is Censor.NONE:
            return v, v, True, True
        if self.censor is Censor.BELOW:
            return -math.inf, v, False, False
        if self.censor is Censor.BELOW_OR_EQUAL:
            return -math.inf, v, False, True
        if self.censor is Censor.ABOVE:
            return v, math.inf, False, False
        return v, math.inf, True, False


class ResultParseError(ValueError):
    """Raised when a displayed result matches no known format."""


_NUM = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
_CENSORED = re.compile(rf"^(?P<op><=|>=|<|>)\s*{OR_EQUAL}(?P<v>{_NUM})(?:\s+(?P<label>[A-Za-z][A-Za-z -]*\.?|\*))?$")
_PLUS = re.compile(rf"^(?P<v>{_NUM})\s*\+$")
_GRADE = re.compile(r"^(?P<v>[1-4])\s*\+$")
_NO_RESULT = re.compile(
    r"(?:TNP|QNS|DNR|SEE NOTE|SEE COMMENT|PENDING|CANCELLED|CANCELED|NOT PERFORMED|TEST NOT PERFORMED"
    r"|QUANTITY NOT SUFFICIENT|SPECIMEN REJECTED|HEMOLYZED|INVALID)(?: ?\.)?"
)
_PLAIN = re.compile(rf"^(?P<v>{_NUM})$")
# "450 H": a number, a space and the lab's own abnormal mark.
_MARKED = re.compile(rf"^(?P<v>{_NUM}) (?P<mark>[Hh][Hh]|[Ll][Ll]|[HhLlAa]|\*)$")
_LAB_CALLS = {"H": LabCall.HIGH, "HH": LabCall.HIGH, "L": LabCall.LOW, "LL": LabCall.LOW, "A": LabCall.ABNORMAL, "*": LabCall.ABNORMAL}
_TITER = re.compile(r"^(?P<op><=|>=|<|>)?\s*1\s*:\s*(?P<d>\d+)$")
# "0-2" or "6-10": a span of counts, as urine microscopy reports cells per high-power field against "< OR = 5 /HPF".
# unverified: that the provider's saved results hold this form; the member data seen lists "0/1", not "0-2".
_SPAN = re.compile(r"^(?P<lo>\d+(?:\.\d+)?) ?- ?(?P<hi>\d+(?:\.\d+)?)$")
_WORDS = re.compile(r"[A-Za-z][A-Za-z0-9 ()/+\-:.]*")
# An allergy class such as "0/1", which is a name on the class scale and not a ratio.
_CLASS = re.compile(r"[0-9]+/[0-9]+")
_OPS = {"<": Censor.BELOW, "<=": Censor.BELOW_OR_EQUAL, ">": Censor.ABOVE, ">=": Censor.ABOVE_OR_EQUAL}


def parse_result(display: str) -> Result:
    """Parse what the member sees: "15", "450 H", "<20", "> OR = 400", "<1.0 NEG", ">300", "300+", "6-10", "1:80",
    "NEGATIVE". "> OR = 400" is read as the range form is, as ">= 400", and ">= OR = 400" is refused as it is there."""
    if not isinstance(display, str):
        raise TypeError(f"result must be a str, got {type(display).__name__}")
    s = re.sub(r"\s+", " ", display.strip())
    if not s:
        raise ResultParseError("empty result")
    if m := _PLAIN.match(s):
        return Result(value=_reported(m["v"], display))
    if m := _MARKED.match(s):
        return Result(value=_reported(m["v"], display), lab_called=_LAB_CALLS[m["mark"].upper()])
    if m := _CENSORED.match(s):
        censor = _OPS[or_equal(m["op"], m["or_equal"], display, ResultParseError)]
        value, label = _reported(m["v"], display), m["label"]
        if label is None:
            return Result(value=value, censor=censor)
        if label.upper() in _LAB_CALLS:
            return Result(value=value, censor=censor, lab_called=_LAB_CALLS[label.upper()])
        if spelling_of(label) in _FOUND_LABELS:
            return Result(value=value, censor=censor, label_says_found=True)
        if spelling_of(label) in _NEGATIVE_LABELS:
            return Result(value=value, censor=censor)
        raise ResultParseError(f"a label after a censored number that says neither found nor not found: {display!r}")
    if m := _GRADE.match(s):
        # "3+" is a step on a dipstick scale. "300+" below is a count the lab stopped at.
        return Result(value=float(m["v"]), censor=Censor.ABOVE_OR_EQUAL, measure=Measure.GRADE)
    if m := _PLUS.match(s):
        return Result(value=_reported(m["v"], display), censor=Censor.ABOVE_OR_EQUAL)
    if m := _SPAN.match(s):
        low, high = _reported(m["lo"], display), _reported(m["hi"], display)
        if low > high:
            raise ResultParseError(f"a span whose bottom is above its top: {display!r}")
        return Result(value=low, span_top=high)
    if m := _TITER.match(s):
        # A titer "1:80" is compared by its dilution, the same way parse_range reads "<1:40".
        return Result(value=_reported(m["d"], display), censor=_OPS[m["op"]] if m["op"] else Censor.NONE, measure=Measure.DILUTION)
    if _WORDS.fullmatch(s) or _CLASS.fullmatch(s):
        return Result(text=s.upper())
    raise ResultParseError(f"unrecognized result format: {display!r}")


def _reported(number: str, display: str) -> float:
    value = float(number)
    if abs(value) > LARGEST_REPORTED:
        raise ResultParseError(f"no lab reports a number above {LARGEST_REPORTED:g}: {display!r}")
    return value


def is_no_result_code(text: str) -> bool:
    """True for what a lab prints in place of a result: "TNP", "QNS", "See note.", "CANCELLED"."""
    return _NO_RESULT.fullmatch(text.upper()) is not None


def side_of(low: float, high: float, lo_inc: bool, hi_inc: bool, rng: Range) -> Classification:
    """Where an interval of possible values sits relative to a numeric range: wholly below it, wholly above it, wholly
    inside it, or across one of its bounds (INDETERMINATE)."""
    # Entirely below the range's low bound?
    if high < rng.low or (high == rng.low and not (hi_inc and rng.low_inclusive)):
        return Classification.BELOW
    # Entirely above the range's high bound?
    if low > rng.high or (low == rng.high and not (lo_inc and rng.high_inclusive)):
        return Classification.ABOVE
    # Entirely inside?
    low_ok = low > rng.low or (low == rng.low and (rng.low_inclusive or not lo_inc))
    high_ok = high < rng.high or (high == rng.high and (rng.high_inclusive or not hi_inc))
    if low_ok and high_ok:
        return Classification.IN_RANGE
    return Classification.INDETERMINATE


# Both sets are in the spelling spelling_of gives: capitals, no spaces, no hyphens.
_NEGATIVE_LABELS = {"NEG", "NEGATIVE", "NONESEEN", "NOTDETECTED", "NONEDETECTED", "NONREACTIVE", "ABSENT"}
_FOUND_LABELS = {"POSITIVE", "DETECTED", "REACTIVE", "PRESENT", "ABNORMAL"}


def classify(result: Result, rng: Range) -> Classification:
    """Classify a result. Never returns IN_RANGE when there is no range to judge by."""
    if result.text is not None and is_no_result_code(result.text):
        return Classification.INDETERMINATE
    if rng.kind is RangeKind.NONE:
        return Classification.NO_RANGE
    if result.label_says_found:
        # "<20 DETECTED": the label says something was found. Only a range that names what
        # the lab expects can call that a mismatch.
        return Classification.QUALITATIVE_MISMATCH if rng.expected_text else Classification.INDETERMINATE
    if rng.kind is RangeKind.QUALITATIVE:
        if result.text is None:
            return Classification.QUALITATIVE_MISMATCH if _a_grade_where_nothing_is_expected(result, rng) else Classification.INDETERMINATE
        # Range refuses a qualitative range without its expected word, so there is one here.
        said, expected = spelling_of(result.text), spelling_of(cast(str, rng.expected_text))
        if said == expected or (said in _NEGATIVE_LABELS and expected in _NEGATIVE_LABELS):
            return Classification.QUALITATIVE_MATCH
        return Classification.QUALITATIVE_MISMATCH
    if result.text is not None:
        # Qualitative text against a numeric range. Only a cutoff that carries a label
        # ("<1.0 NEGATIVE") says what a word means.
        if not rng.expected_text:
            return Classification.IN_RANGE if _nothing_found_where_zero_is_in_range(result, rng) else Classification.INDETERMINATE
        said = spelling_of(result.text)
        if said in _FOUND_LABELS:
            return Classification.QUALITATIVE_MISMATCH
        if said in _NEGATIVE_LABELS and spelling_of(rng.expected_text) in _NEGATIVE_LABELS:
            return Classification.QUALITATIVE_MATCH
        return Classification.INDETERMINATE
    if result.measure is not (Measure.DILUTION if rng.kind is RangeKind.TITER else Measure.AMOUNT):
        return Classification.INDETERMINATE
    if result.span_top is not None:
        return _span_of_counts_side(cast(float, result.value), result.span_top, rng)
    low, high, lo_inc, hi_inc = result.interval
    placed = side_of(low, high, lo_inc, hi_inc, rng)
    return placed if _agrees_with_the_lab(placed, result.lab_called) else Classification.INDETERMINATE


def place(test_result: Optional[str], reference_range: Optional[str]) -> Optional[Classification]:
    """Where a result as the lab printed it sits against the range as printed; None while the result is pending. A result
    or a range this module cannot read cannot be placed, which is what INDETERMINATE says."""
    if test_result is None:
        return None
    try:
        return classify(parse_result(test_result), parse_range(reference_range))
    except ValueError:  # ResultParseError and RangeParseError are ValueErrors, and so is a range whose bounds are out of order
        return Classification.INDETERMINATE


def _a_grade_where_nothing_is_expected(result: Result, rng: Range) -> bool:
    """"3+" against "NEGATIVE": any step on the dipstick says something was found."""
    return result.measure is Measure.GRADE and spelling_of(cast(str, rng.expected_text)) in _NEGATIVE_LABELS


def _nothing_found_where_zero_is_in_range(result: Result, rng: Range) -> bool:
    """"NONE SEEN" against "< OR = 5 /HPF": a count of zero, under a cutoff with no lower end that takes zero in."""
    return (
        spelling_of(cast(str, result.text)) in _NEGATIVE_LABELS
        and rng.kind is RangeKind.NUMERIC
        and rng.low == -math.inf
        and rng.contains(0.0)
    )


def _span_of_counts_side(bottom: float, top: float, rng: Range) -> Classification:
    """"6-10" against "< OR = 5": above when its top count is above the range, else below when its bottom count is below
    it. A span past both bounds is above, because a counted finding is judged by its upper limit."""
    if side_of(top, top, True, True, rng) is Classification.ABOVE:
        return Classification.ABOVE
    if side_of(bottom, bottom, True, True, rng) is Classification.BELOW:
        return Classification.BELOW
    return Classification.IN_RANGE


def _agrees_with_the_lab(placed: Classification, lab_called: Optional[LabCall]) -> bool:
    """False when the lab's own mark says something the number's place against the range does not.

    The lab called it high and the number is not above the range, or low and not below, or
    abnormal and inside the range. The range printed may then not be the one the lab used.
    """
    if lab_called is LabCall.HIGH:
        return placed is Classification.ABOVE
    if lab_called is LabCall.LOW:
        return placed is Classification.BELOW
    if lab_called is LabCall.ABNORMAL:
        return placed is not Classification.IN_RANGE
    return True
