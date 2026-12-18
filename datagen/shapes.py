"""The shapes a lab value takes as text, and whether a value lies outside a reference range.

A result field carries numbers ("27.5"), censored numbers ("<20", ">=40"), and words
("NEGATIVE"); a range field carries intervals ("9 - 46"), censored numbers ("< 100",
"> OR = 40 mg/dL") and words ("NEGATIVE"). Inference records which shapes a field's sample
values take and how often, so generation draws values of the same shapes without reusing a
sample value. Only a word is kept, and only one seen in two or more sample values. A word is
classed and compared single-spaced: "NOT  DETECTED" is the word "NOT DETECTED", as a lab
system that pads a field still means the same answer.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any, Collection, Literal, Mapping, Optional, TypedDict

NUMBER, CENSORED, INTERVAL, WORD, TEXT = "number", "censored", "interval", "word", "text"
NUMERIC_SHAPES = (NUMBER, CENSORED, INTERVAL)
# Where a numeric value lies against a numeric range (side_of).
SIDES = ("below", "inside", "above")
# The three fields of an out_of_range rule: the flag is True exactly when the value lies outside the range.
RULE_PARTS = ("value", "range", "flag")

_NUM = r"\d+(?:\.\d+)?"
_NUMBER = re.compile(rf"^-?{_NUM}$")
_CENSORED = re.compile(rf"^(?P<op>(?:< OR =|> OR =|<=|>=|<|>)\s*)(?P<num>{_NUM})(?P<unit>\s+[A-Za-z%/][^\s]*)?$")
_INTERVAL = re.compile(rf"^(?P<low>{_NUM})(?P<sep>\s*-\s*)(?P<high>{_NUM})$")
_WORD = re.compile(r"^[A-Za-z]+(?:[ -][A-Za-z]+)*$")


@dataclass(frozen=True)
class Interval:
    """The values a range or a censored result allows. An infinite end is open."""

    low: float
    high: float
    low_closed: bool
    high_closed: bool

    def contains_all(self, other: Interval) -> bool:
        """Every value of ``other`` lies inside this interval."""
        low_ok = other.low > self.low or (other.low == self.low and (self.low_closed or not other.low_closed))
        high_ok = other.high < self.high or (other.high == self.high and (self.high_closed or not other.high_closed))
        return low_ok and high_ok

    def contains_none(self, other: Interval) -> bool:
        """No value of ``other`` lies inside this interval."""
        below = other.high < self.low or (other.high == self.low and not (other.high_closed and self.low_closed))
        above = other.low > self.high or (other.low == self.high and not (other.low_closed and self.high_closed))
        return below or above


def is_number(text: str) -> bool:
    """A plain decimal number such as "27.5" or "-2", with no operator and no unit."""
    return bool(_NUMBER.match(text))


def single_spaced(text: str) -> str:
    """The text with each run of whitespace made one space and none at either end."""
    return " ".join(text.split())


def is_word(text: Any) -> bool:
    """Letters in words separated by spaces or hyphens, read single-spaced: "NEGATIVE", "NONE  SEEN", "NON-REACTIVE"."""
    return isinstance(text, str) and bool(_WORD.match(single_spaced(text)))


def shape_of(text: str, words: Collection[str] = ()) -> str:
    """The shape of one value. A word counts as a word only when its single-spaced form is in ``words``."""
    if is_number(text):
        return NUMBER
    if _CENSORED.match(text):
        return CENSORED
    if _INTERVAL.match(text):
        return INTERVAL
    return WORD if single_spaced(text) in words else TEXT


def split_censored(text: str) -> Optional[tuple[str, str, str]]:
    """(operator as written, number, unit as written) of a censored number: "> OR = 40 mg/dL" -> ("> OR = ", "40", " mg/dL")."""
    censored = _CENSORED.match(text)
    return (censored["op"], censored["num"], censored["unit"] or "") if censored else None


def decimals(number: str) -> int:
    """How many digits a number written as text has after its decimal point: "5.40" -> 2, "94" -> 0."""
    return len(number.split(".")[1]) if "." in number else 0


def _censored(operator: str, bound: float) -> Interval:
    op = operator.replace(" OR =", "=").replace(" ", "")
    if op.startswith("<"):
        return Interval(-math.inf, bound, False, op == "<=")
    return Interval(bound, math.inf, op == ">=", False)


def parse_range(text: Any) -> Optional[Interval]:
    """A numeric reference range as an interval: "9 - 46", "<20", "<= 5", "> OR = 40 mg/dL". None for anything else."""
    if not isinstance(text, str):
        return None
    interval = _INTERVAL.match(text)
    if interval:
        low, high = float(interval["low"]), float(interval["high"])
        return Interval(low, high, True, True) if low <= high else None
    censored = split_censored(text)
    return _censored(censored[0], float(censored[1])) if censored else None


def parse_value(text: Any) -> Optional[Interval]:
    """The values a result allows: one point for "27.5", a half line for "<20". None for a word or a range."""
    if not isinstance(text, str):
        return None
    if is_number(text):
        return Interval(float(text), float(text), True, True)
    censored = split_censored(text)
    if censored and not censored[2]:
        return _censored(censored[0], float(censored[1]))
    return None


def out_of_range(value: Any, range_text: Any) -> Optional[bool]:
    """True when the value lies outside the range, False inside, None when the call cannot be made.

    A word against a word range ("POSITIVE" against "NEGATIVE") is outside unless the two are
    the same word. A censored value that straddles a bound, and anything that does not parse,
    give None.
    """
    if is_word(value) and is_word(range_text):
        return single_spaced(value) != single_spaced(range_text)
    allowed, bounds = parse_value(value), parse_range(range_text)
    if allowed is None or bounds is None:
        return None
    if bounds.contains_all(allowed):
        return False
    if bounds.contains_none(allowed):
        return True
    return None


def side_of(value: Any, range_text: Any) -> Optional[str]:
    """Where a numeric value lies against a numeric range: "below", "inside" or "above" (SIDES). None for a word, for text that
    does not parse, and for a censored value that straddles a bound."""
    allowed, bounds = parse_value(value), parse_range(range_text)
    if allowed is None or bounds is None:
        return None
    if bounds.contains_all(allowed):
        return "inside"
    if not bounds.contains_none(allowed):
        return None
    return "below" if allowed.high <= bounds.low else "above"


def fits(text: Any, kind: Mapping[str, str]) -> bool:
    """The text is of the kind an exception names (datagen/infer._kind): the same shape, and the same single-spaced text where the kind names one."""
    if not isinstance(text, str):
        return False
    said = single_spaced(text)
    return (WORD if is_word(text) else shape_of(text)) == kind["shape"] and kind.get("text", said) == said


def fits_exception(exception: Mapping[str, Any], value: Any, range_text: Any) -> bool:
    """The value and range are of the exception's kinds (fits) and the value lies on the exception's side of the range (side_of),
    or on no side where the exception names none."""
    return exception.get("side") == side_of(value, range_text) and fits(value, exception["value"]) and fits(range_text, exception["range"])


def exception_for(row: Mapping[str, Any], rule: Mapping[str, Any], flag: bool) -> Optional[Mapping[str, Any]]:
    """The rule's exception that carries ``flag`` and that the row's value and range fit (fits_exception), or None."""
    value, range_text = row.get(rule["value"]), row.get(rule["range"])
    return next((e for e in rule.get("exceptions", ()) if e["flag"] is flag and fits_exception(e, value, range_text)), None)


def _repeated(values: Collection[str]) -> list[str]:
    """The values seen two or more times, sorted. A value seen once could be anything, including personal."""
    return sorted(value for value, n in Counter(values).items() if n >= 2)


def repeated_words(values: Collection[str]) -> set[str]:
    """The words seen in two or more of the values (_repeated), single-spaced, so two spellings that differ in spacing count as one."""
    return {word for word in _repeated([single_spaced(value) for value in values if is_word(value)])}


class BoundPlace(TypedDict):
    """Where a censored value sits against its range (against_bound), as the schema stores it."""

    operator: str
    unit: str
    decimals: int
    bound: Literal["low", "high"]
    ratio: float


def against_bound(value: str, range_text: Any) -> Optional[BoundPlace]:
    """Where a censored value sits against the nearest finite bound of its range.

    ">45.08" against "9 - 46" -> {"operator": ">", "unit": "", "decimals": 2, "bound": "high",
    "ratio": 0.98}. None when the value is not censored, the range does not parse, or the
    number or the bound is not above 0.
    """
    censored, bounds = split_censored(value), parse_range(range_text)
    if censored is None or bounds is None:
        return None
    operator, number, unit = censored
    both: tuple[tuple[Literal["low", "high"], float], ...] = (("low", bounds.low), ("high", bounds.high))
    side, bound = min((end for end in both if math.isfinite(end[1])), key=lambda end: abs(float(number) - end[1]))
    if bound <= 0 or float(number) <= 0:
        return None
    return BoundPlace(operator=operator, unit=unit, decimals=decimals(number), bound=side, ratio=round(float(number) / bound, 4))


def _numbers(texts: list[str]) -> dict[str, Any]:
    values = [float(t) for t in texts]
    return {"min": min(values), "max": max(values), "decimals": sorted({decimals(t) for t in texts})}


def shape_specs(values: list[str]) -> dict[str, dict[str, Any]]:
    """Per shape the values take: its share of them and what generation needs to draw one."""
    words = repeated_words(values)
    by_shape: dict[str, list[str]] = defaultdict(list)
    for value in values:
        by_shape[shape_of(value, words)].append(value)
    shapes: dict[str, dict[str, Any]] = {}
    for shape, members in sorted(by_shape.items()):
        spec: dict[str, Any] = {"rate": round(len(members) / len(values), 3)}
        if shape == NUMBER:
            spec.update(_numbers(members))
        elif shape == CENSORED:
            ops, nums, units = zip(*(part for part in map(split_censored, members) if part), strict=True)
            spec.update(_numbers(list(nums)))
            spec["operators"] = sorted(set(ops))
            spec["units"] = _repeated(units) or [""]
        elif shape == INTERVAL:
            parts = [m for m in (_INTERVAL.match(v) for v in members) if m]
            spec.update(_numbers([p[side] for p in parts for side in ("low", "high")]))
            spec["separators"] = sorted({p["sep"] for p in parts})
        elif shape == WORD:
            spec["words"] = sorted(words)
        else:
            spec["min_length"], spec["max_length"] = min(map(len, members)), max(map(len, members))
        shapes[shape] = spec
    return shapes


def infer_shapes(values: list[str]) -> Optional[dict[str, dict[str, Any]]]:
    """The shapes of a text field's values, or None when no value is numeric: such a field is free text, not a lab value."""
    shapes = shape_specs(values)
    return shapes if any(shape in shapes for shape in NUMERIC_SHAPES) else None
