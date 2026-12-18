"""Parse lab reference ranges into a single typed form.

Lab feeds express the same range many ways: "3 - 90", "3-90", "<20", "< 20",
"<= 5", "> OR = 40 mg/dL", "NEGATIVE", "NONE SEEN", "<1.0 NEGATIVE", "<1:40",
and interval notation such as "(,20)", "[5,17]" or "[200,]". Every test that
judges a result goes through this module, so it is tested on its own.

Quest's "OR =" is read after a bare "<" or ">" only. After an operator with its
own "=" ("<= OR = 5", "=> OR = 5") the text says "or equal" twice; no range or
result in the sample data this repo was built from has such a form, and it is
refused as garbled.

Three things are refused since a review on 2026-12-07: words after a range that
are not a unit ("65 - 99 OR HIGHER"), a second expected word after a cutoff
("<1.0 NEGATIVE NEGATIVE") and a bound above 1e12. An expected word is taken in
any spelling that differs only in case, spaces, hyphens and one trailing period.

Since a review on 2026-12-12, three Quest forms that the provider's member app returns are
read: Quest's "(calc)" after the range of a calculated result ("2.0 - 5.0 (calc)"), a
sign printed apart from its digits ("-3.7 - + 3.7 SD") and the expected answers
YELLOW, CLEAR and A (urine color, urine appearance and LDL pattern).
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from enum import Enum
from typing import Optional


class RangeKind(str, Enum):
    NUMERIC = "numeric"
    QUALITATIVE = "qualitative"
    TITER = "titer"
    NONE = "none"


@dataclass(frozen=True)
class Range:
    """A reference range. Numeric bounds use -inf/+inf for open ends."""

    kind: RangeKind
    low: float = -math.inf
    high: float = math.inf
    low_inclusive: bool = True
    high_inclusive: bool = True
    unit: Optional[str] = None
    expected_text: Optional[str] = None

    def __post_init__(self) -> None:
        if self.kind in (RangeKind.NUMERIC, RangeKind.TITER):
            if math.isnan(self.low) or math.isnan(self.high):
                raise ValueError("range bounds must not be NaN")
            if self.low > self.high:
                raise ValueError(f"low bound {self.low} is above high bound {self.high}")
            if self.low == self.high and not (self.low_inclusive and self.high_inclusive):
                raise ValueError("a single-point range must be closed on both ends")
        if self.kind is RangeKind.QUALITATIVE and not self.expected_text:
            raise ValueError("a qualitative range needs expected_text")

    def contains(self, value: float) -> bool:
        if self.kind not in (RangeKind.NUMERIC, RangeKind.TITER):
            raise TypeError(f"contains() needs a numeric range, not {self.kind.value}")
        above_low = value > self.low or (self.low_inclusive and value == self.low)
        below_high = value < self.high or (self.high_inclusive and value == self.high)
        return above_low and below_high


class RangeParseError(ValueError):
    """Raised when a range string matches no known format."""


# Quest prints the sign of a Z-score bound apart from its digits: "-3.7 - + 3.7 SD".
_NUM = r"(?:[-+] ?)?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
_UNIT = r"(?:\s+(?P<unit>[A-Za-z%/µ][^\s]*(?:\s+[A-Za-z][^\s]*)*))?"
_QUALITATIVE_WORDS = (
    "NEGATIVE",
    "NONE SEEN",
    "NOT DETECTED",
    "NON-REACTIVE",
    "NONREACTIVE",
    "ABSENT",
    "NORMAL",
)

# YELLOW, CLEAR and A are the answers Quest expects for urine color, urine appearance and LDL pattern.
_EXPECTED_SPELLINGS = {"NEGATIVE", "NONESEEN", "NOTDETECTED", "NONREACTIVE", "ABSENT", "NORMAL", "YELLOW", "CLEAR", "A"}
_ENDS_WITH_EXPECTED_WORD = re.compile(r" (?:NEGATIVE|NONE SEEN|NOT DETECTED|NON-REACTIVE|NONREACTIVE|ABSENT|NORMAL)$")
# Words that describe a range and are never a unit: "65 - 99 OR HIGHER", "> 3 x upper limit".
_NOT_A_UNIT = re.compile(
    r"(?:^| )(?:OR|AND|TO|X|IF|THAN|ABOVE|BELOW|HIGHER|LOWER|MORE|LESS|UPPER|LIMIT|LIMITS|NORMAL|RANGE|OVER|UNDER|GREATER|NOT)[.,;:]*(?= |$)"
)
LARGEST_REPORTED = 1e12  # no lab reports a number above this

_BETWEEN = re.compile(rf"^(?P<lo>{_NUM})\s*-\s*(?P<hi>{_NUM}){_UNIT}$")
# Quest prints an inclusive bound as "< OR = 5" and "> OR = 40"; `or_equal` folds the words into the operator, and
# refuses them after an operator that has its own "=".
OR_EQUAL = r"(?P<or_equal>(?i:OR)\s*=\s*)?"
_COMPARE = re.compile(
    rf"^(?P<op><=|>=|<|>|=<|=>)\s*{OR_EQUAL}(?P<v>{_NUM}){_UNIT}$", re.IGNORECASE
)
_TITER = re.compile(r"^(?P<op><=|<|>=|>)?\s*1\s*:\s*(?P<d>\d+)$")
_INTERVAL = re.compile(rf"^(?P<lb>[\[(])\s*(?P<lo>{_NUM})?\s*,\s*(?P<hi>{_NUM})?\s*(?P<rb>[\])])$")
# Quest's mark on the range of a calculated result. The range reads the same without it.
_CALCULATED = re.compile(r" \(calc\)$", re.IGNORECASE)


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip())


def spelling_of(words: str) -> str:
    """Capitals, with spaces and hyphens removed and one trailing period dropped.

    "Non Reactive", "NON-REACTIVE" and "Nonreactive." are one word, "NONREACTIVE".
    """
    return re.sub(r"\.\Z", "", re.sub(r"[ -]", "", words.upper()))


def or_equal(operator: str, spelled: Optional[str], source: str, refusal: type[ValueError]) -> str:
    """The operator with the "OR =" printed after it folded in (OR_EQUAL's group): "<" and "OR =" make "<=".

    Raises `refusal`, the caller's own parse error, when the operator has its own "=". "<= OR = 5" says "or equal"
    twice, no range or result in the sample data this repo was built from has such a form, and an operator that
    arrived garbled is not a reading to judge a result by.
    """
    if not spelled:
        return operator
    if "=" in operator:
        raise refusal(f'"OR =" after {operator!r}, which has its own "=": {source!r}')
    return operator + "="


def _bound(text: str, source: str) -> float:
    value = float(text.replace(" ", ""))
    if abs(value) > LARGEST_REPORTED:
        raise RangeParseError(f"a bound above {LARGEST_REPORTED:g} is not a lab range: {source!r}")
    return value


def _unit(unit: Optional[str], source: str) -> Optional[str]:
    """The unit as matched, unless one of its words describes the range."""
    if unit is not None and _NOT_A_UNIT.search(unit.upper()):
        raise RangeParseError(f"words after the range are not a unit: {source!r}")
    return unit


def _from_operator(op: str, value: float, unit: Optional[str]) -> Range:
    op = op.replace("=<", "<=").replace("=>", ">=")
    if op == "<":
        return Range(RangeKind.NUMERIC, high=value, high_inclusive=False, unit=unit)
    if op == "<=":
        return Range(RangeKind.NUMERIC, high=value, high_inclusive=True, unit=unit)
    if op == ">":
        return Range(RangeKind.NUMERIC, low=value, low_inclusive=False, unit=unit)
    if op == ">=":
        return Range(RangeKind.NUMERIC, low=value, low_inclusive=True, unit=unit)
    raise RangeParseError(f"unknown operator {op!r}")


def parse_interval(text: str) -> Range:
    """Parse interval notation: "(,20)", "[5,17]", "[200,]", "(.25,]", "[0,1)".

    A missing bound is open-ended regardless of its bracket.
    """
    if not isinstance(text, str):
        raise TypeError(f"interval must be a str, got {type(text).__name__}")
    return _read_interval(text, text)


def _read_interval(text: str, source: str) -> Range:
    """The interval `text` states, where `text` is `source` or the part of it before an expected word, as in
    `_read_range`. The refusals raised here quote `source`."""
    m = _INTERVAL.match(_clean(text))
    if not m:
        raise RangeParseError(f"not interval notation: {source!r}")
    lo = _bound(m["lo"], source) if m["lo"] is not None else -math.inf
    hi = _bound(m["hi"], source) if m["hi"] is not None else math.inf
    if m["lo"] is None and m["hi"] is None:
        raise RangeParseError(f"interval has no bounds: {source!r}")
    return Range(
        RangeKind.NUMERIC,
        low=lo,
        high=hi,
        low_inclusive=m["lb"] == "[" and m["lo"] is not None,
        high_inclusive=m["rb"] == "]" and m["hi"] is not None,
    )


def parse_range(text: Optional[str]) -> Range:
    """Parse a free-text reference range. Empty or missing input means no range."""
    if text is None:
        return Range(RangeKind.NONE)
    if not isinstance(text, str):
        raise TypeError(f"range must be a str or None, got {type(text).__name__}")
    return _read_range(text, text)


def _read_range(text: str, source: str) -> Range:
    """The range `text` states. `text` is `source`, the text the lab sent, or the part of it before an expected word
    ("<1.0" of "<1.0 NEGATIVE"). The refusals raised here quote `source`."""
    s = _CALCULATED.sub("", _clean(text))
    if not s:
        return Range(RangeKind.NONE)

    upper = s.upper()
    if spelling_of(upper) in _EXPECTED_SPELLINGS:
        return Range(RangeKind.QUALITATIVE, expected_text=upper)

    # "<1.0 NEGATIVE": a numeric cutoff with its qualitative label. One label at most:
    # "<1.0 NEGATIVE NEGATIVE" and "<1.0 NEGATIVE NORMAL" do not say which word is meant.
    for word in _QUALITATIVE_WORDS:
        if upper.endswith(" " + word):
            head = s[: -len(word)].strip()
            if _ENDS_WITH_EXPECTED_WORD.search(head.upper()):
                raise RangeParseError(f"more than one expected word after the range: {source!r}")
            numeric = _read_range(head, source)
            if numeric.kind is RangeKind.NUMERIC:
                return Range(
                    RangeKind.NUMERIC,
                    low=numeric.low,
                    high=numeric.high,
                    low_inclusive=numeric.low_inclusive,
                    high_inclusive=numeric.high_inclusive,
                    unit=numeric.unit,
                    expected_text=word,
                )

    if s[0] in "[(":
        return _read_interval(s, source)

    if m := _TITER.match(s):
        dilution = _bound(m["d"], source)
        op = m["op"] or "<="
        r = _from_operator(op, dilution, None)
        return Range(
            RangeKind.TITER,
            low=r.low,
            high=r.high,
            low_inclusive=r.low_inclusive,
            high_inclusive=r.high_inclusive,
        )

    if m := _BETWEEN.match(s):
        lo, hi = _bound(m["lo"], source), _bound(m["hi"], source)
        return Range(RangeKind.NUMERIC, low=lo, high=hi, unit=_unit(m["unit"], source))

    if m := _COMPARE.match(s):
        return _from_operator(or_equal(m["op"], m["or_equal"], source, RangeParseError), _bound(m["v"], source), _unit(m["unit"], source))

    raise RangeParseError(f"unrecognized range format: {source!r}")
