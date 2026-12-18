"""The generator's own reading of a reference range text, and of an interval written in brackets.

The app serves the catalog and the details rows the generator builds, so what builds them may not be
the answer key's code (ADR 0003): this module shares nothing with oracles/ranges.py. It reads the
forms the generator's catalog writes and the forms in the provider's saved results:

- a span, "65 - 99", "0.40-4.50", "-3.7 - + 3.7 SD" (Quest prints the sign apart from its digits)
- a cutoff, "< 100", "<= 5", "< OR = 12 /HPF", "> OR = 40 mg/dL", "<OR=22 mcg/L"
- a cutoff with the answer it stands for, "<0.5 NEGATIVE"
- an answer in words, "NEGATIVE", "NONE SEEN", "Non-Reactive", "YELLOW", "A"
- an interval, "[,40]", "(1000,]", "[0,20)"
- any of these with Quest's " (calc)" after it, which marks a calculated result

Anything else is refused, as are words after a range that describe it instead of naming a unit
("65 - 99 OR HIGHER"), two answers after a cutoff and a bound above 1e12. A titer range ("<1:40")
is refused too: neither the catalog nor the provider's results print one. tests/generator/test_range_text.py
compares this reading with the answer key's on every text both sources hold.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Optional

from generator.answer_key import stored_text


class RangeTextError(ValueError):
    """The text is in no form this module reads."""


@dataclass(frozen=True)
class Bounds:
    """A range read from its text. An open end is infinite; `answer` is set only for a range in words."""

    numeric: bool = False
    low: float = -math.inf
    high: float = math.inf
    low_closed: bool = True
    high_closed: bool = True
    answer: Optional[str] = None


NO_RANGE = Bounds()
LARGEST_BOUND = 1e12

# The answers a words-only range can expect, keyed by spelling without case, spaces, hyphens or a final period.
_ANSWERS = frozenset({"NEGATIVE", "NONESEEN", "NOTDETECTED", "NONREACTIVE", "ABSENT", "NORMAL", "YELLOW", "CLEAR", "A"})
# The answers Quest prints after a cutoff it stands for: "<0.5 NEGATIVE".
_CUTOFF_ANSWERS = ("NEGATIVE", "NONE SEEN", "NOT DETECTED", "NON-REACTIVE", "NONREACTIVE", "ABSENT", "NORMAL")
# Words that say how a range reads ("65 - 99 OR HIGHER") and so are never part of a unit.
_DESCRIBING_WORDS = frozenset({
    "OR", "AND", "TO", "X", "IF", "THAN", "ABOVE", "BELOW", "HIGHER", "LOWER", "MORE", "LESS",
    "UPPER", "LIMIT", "LIMITS", "NORMAL", "RANGE", "OVER", "UNDER", "GREATER", "NOT",
})
_CALCULATED = " (CALC)"

_SIGNED = r"[-+]? ?(?:\d+\.?\d*|\.\d+)"
_SPAN = re.compile(rf"(?P<low>{_SIGNED}) *- *(?P<high>{_SIGNED})(?: (?P<unit>.+))?")
_CUTOFF = re.compile(rf"(?P<sign>[<>]=?|=[<>])(?: *(?P<or_equal>OR *=))? *(?P<bound>{_SIGNED})(?: (?P<unit>.+))?", re.IGNORECASE)
_INTERVAL = re.compile(rf"(?P<open>[\[(]) *(?P<low>{_SIGNED})? *, *(?P<high>{_SIGNED})? *(?P<close>[\])])")


def _spelling(words: str) -> str:
    return words.upper().replace(" ", "").replace("-", "").removesuffix(".")


def _bound(digits: str, text: str) -> float:
    value = float(digits.replace(" ", ""))
    if abs(value) > LARGEST_BOUND:
        raise RangeTextError(f"a bound above {LARGEST_BOUND:g} is no lab range: {text!r}")
    return value


def _check_unit(unit: Optional[str], text: str) -> None:
    """A unit starts with a letter, "%", "/" or "µ", every later word with a letter, and no word describes the range."""
    if unit is None:
        return
    first, *rest = unit.split(" ")
    if not (first[0].isalpha() or first[0] in "%/µ") or not all(word[0].isalpha() for word in rest):
        raise RangeTextError(f"the text after the range is not a unit: {text!r}")
    if any(word.upper().rstrip(".,;:") in _DESCRIBING_WORDS for word in unit.split(" ")):
        raise RangeTextError(f"words after the range describe it and are not a unit: {text!r}")


def _checked(bounds: Bounds, text: str) -> Bounds:
    if bounds.low > bounds.high or (bounds.low == bounds.high and not (bounds.low_closed and bounds.high_closed)):
        raise RangeTextError(f"the range holds no value: {text!r}")
    return bounds


def read_interval(text: str) -> Bounds:
    """An interval: "[,40]", "(1000,]", "[0,20)". A missing end is open whatever its bracket."""
    found = _INTERVAL.fullmatch(" ".join(text.split()))
    if found is None:
        raise RangeTextError(f"not an interval: {text!r}")
    if found["low"] is None and found["high"] is None:
        raise RangeTextError(f"an interval with no ends: {text!r}")
    low = -math.inf if found["low"] is None else _bound(found["low"], text)
    high = math.inf if found["high"] is None else _bound(found["high"], text)
    closed_low = found["open"] == "[" and found["low"] is not None
    closed_high = found["close"] == "]" and found["high"] is not None
    return _checked(Bounds(True, low, high, closed_low, closed_high), text)


def _read_numbers(words: str, text: str) -> Bounds:
    if span := _SPAN.fullmatch(words):
        _check_unit(span["unit"], text)
        return _checked(Bounds(True, _bound(span["low"], text), _bound(span["high"], text)), text)
    if cutoff := _CUTOFF.fullmatch(words):
        _check_unit(cutoff["unit"], text)
        sign = cutoff["sign"]
        closed = "=" in sign or cutoff["or_equal"] is not None
        bound = _bound(cutoff["bound"], text)
        return Bounds(True, high=bound, high_closed=closed) if "<" in sign else Bounds(True, low=bound, low_closed=closed)
    raise RangeTextError(f"no range form reads {text!r}")


def _without_cutoff_answer(words: str, text: str) -> str:
    """The cutoff without the answer printed after it: "<0.5" from "<0.5 NEGATIVE". Two answers are refused."""
    for answer in _CUTOFF_ANSWERS:
        if words.upper().endswith(" " + answer):
            head = words[: -len(answer) - 1].rstrip()
            if any(head.upper().endswith(" " + other) for other in _CUTOFF_ANSWERS):
                raise RangeTextError(f"two answers after the range: {text!r}")
            return head
    return words


def read_range(text: Optional[str]) -> Bounds:
    """A reference range text as the lab prints it. None or blank text is no range."""
    words = " ".join((text or "").split())
    if words.upper().endswith(_CALCULATED):
        words = words[: -len(_CALCULATED)]
    if not words:
        return NO_RANGE
    if _spelling(words) in _ANSWERS:
        return Bounds(answer=words.upper())
    numbers = _without_cutoff_answer(words, text or "")
    if numbers.startswith(("[", "(")):
        return read_interval(numbers)
    return _read_numbers(numbers, text or "")


def detail_bounds(text: str) -> tuple[Optional[str], Optional[str]]:
    """The low and high strings a details row carries for a range text: the answer for a range in words."""
    bounds = read_range(text)
    if bounds.answer is not None:
        return bounds.answer, None
    if not bounds.numeric:
        return None, None
    low = None if math.isinf(bounds.low) else stored_text(bounds.low)
    high = None if math.isinf(bounds.high) else stored_text(bounds.high)
    return low, high
