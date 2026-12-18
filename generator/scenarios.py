"""Named edge-case scenarios with expectations declared up front.

Each scenario produces a displayed result plus the classification the scenario
is built to reach. That classification is computed here with plain arithmetic on
the range's bounds and never by calling `classify`, and the bounds come from the
generator's own reader, generator/range_text.py, where `classify` reads them with
oracles/ranges.py. So a scenario and the oracles reach a classification by two
paths that share no parsing, and tests/generator/test_answer_table.py fails on any
case where they differ.

What a scenario declares judges nothing. A seeded member's answer key is the
oracles' call on the text, which generator.member_app reads from
generator/answer_table.json: a bug in this module or in the generator's reader can
change which text is seeded and cannot change what is expected of it.

One scenario is built another way. `critical_bound` seeds the texts a catalog entry
lists beside its critical object, one result per text, and its expected classification
comes from `classify`, since a text typed in the catalog has no arithmetic behind it. What
those results are for is their critical placement, and tests/critical_cases.py types
that by hand for each of them. The oracles' reading of each such text is written in
generator/answer_table.json and read from there, so building a case loads no oracle code: the
app seeds its members through this module when it is imported (ADR 0003).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from typing import Optional

from contracts.classification import Classification
from generator.answer_table import bound_reading
from generator.catalog import Biomarker, Sex
from generator.range_text import read_range


class Scenario(str, Enum):
    NORMAL = "normal"
    AT_LOW_EDGE = "at_low_edge"
    AT_HIGH_EDGE = "at_high_edge"
    JUST_ABOVE = "just_above"
    JUST_BELOW = "just_below"
    CENSORED_AT_CUTOFF = "censored_at_cutoff"
    BELOW_DETECTION = "below_detection"
    ABOVE_REPORTABLE = "above_reportable"
    CRITICAL_HIGH = "critical_high"
    NO_RANGE = "no_range"
    QUALITATIVE_NEGATIVE = "qualitative_negative"
    QUALITATIVE_POSITIVE = "qualitative_positive"
    MISSING_UNIT = "missing_unit"
    PENDING = "pending"
    CENSORED_LE_AT_CUTOFF = "censored_le_at_cutoff"
    CENSORED_GE_AT_LOW_EDGE = "censored_ge_at_low_edge"
    ABOVE_NEAR_UPPER = "above_near_upper"
    BELOW_ON_TWO_SIDED = "below_on_two_sided"
    REPORTED_PRECISION = "reported_precision"
    CRITICAL_BOUND = "critical_bound"


class NotApplicable(ValueError):
    """The scenario cannot be built for this biomarker (for example, no upper bound)."""


@dataclass(frozen=True)
class Case:
    scenario: Scenario
    biomarker: str
    display: Optional[str]          # what the member sees; None when pending
    value: Optional[float]          # numeric value, None for qualitative or pending
    comparator: Optional[str]       # FHIR Quantity.comparator: "<", "<=", ">", ">="
    unit: Optional[str]
    expected: Optional[Classification]  # None only for pending
    critical: bool = False
    pending: bool = False
    lab_text: Optional[str] = None  # the lab's own text when it carries digits the float drops ("5.40")


def _fmt(v: float) -> str:
    return f"{v:.2f}".rstrip("0").rstrip(".")


def cases(b: Biomarker, scenario: Scenario, sex: Sex) -> list[Case]:
    """Every result a scenario seeds for one biomarker: none where it does not apply, one per text for critical_bound, else one."""
    if scenario is Scenario.CRITICAL_BOUND:
        return [_critical_bound_case(b, text, sex) for text in b.critical_bound_texts]
    try:
        return [build_case(b, scenario, sex)]
    except NotApplicable:
        return []


def _critical_bound_case(b: Biomarker, text: str, sex: Sex) -> Case:
    """One text from the catalog entry, sent as the lab would send it: a number keeps the unit, a word has none."""
    read = bound_reading(b.key, sex.value, text)
    unit = b.unit if read.value is not None else None
    return Case(Scenario.CRITICAL_BOUND, b.key, text, read.value, read.comparator, unit, read.expected, lab_text=text)


def build_case(b: Biomarker, scenario: Scenario, sex: Sex) -> Case:
    """Build one scenario for one biomarker, or raise NotApplicable. critical_bound seeds several results: see cases()."""
    rng = read_range(b.range_text_for(sex))
    lo, hi = rng.low, rng.high
    finite_lo, finite_hi = math.isfinite(lo), math.isfinite(hi)
    numeric = b.is_numeric
    C = Classification

    def num(value: float, expected: Classification, critical: bool = False) -> Case:
        return Case(scenario, b.key, _fmt(value), value, None, b.unit, expected, critical)

    if scenario is Scenario.PENDING:
        return Case(scenario, b.key, None, None, None, b.unit, None, pending=True)

    if scenario is Scenario.NO_RANGE:
        if b.range_text_for(sex).strip():
            raise NotApplicable(f"{b.key} has a range")
        return Case(scenario, b.key, "12.5", 12.5, None, b.unit, C.NO_RANGE)

    if scenario in (Scenario.QUALITATIVE_NEGATIVE, Scenario.QUALITATIVE_POSITIVE):
        if numeric or not rng.answer:
            raise NotApplicable(f"{b.key} is not qualitative")
        if scenario is Scenario.QUALITATIVE_NEGATIVE:
            return Case(scenario, b.key, rng.answer, None, None, None, C.QUALITATIVE_MATCH)
        return Case(scenario, b.key, "POSITIVE", None, None, None, C.QUALITATIVE_MISMATCH)

    if not numeric:
        raise NotApplicable(f"{b.key} is not numeric")

    if scenario is Scenario.NORMAL:
        if finite_lo and finite_hi:
            return num((lo + hi) / 2, C.IN_RANGE)
        if finite_hi:
            return num(hi * 0.8, C.IN_RANGE)
        if finite_lo:
            return num(lo * 1.25, C.IN_RANGE)
        raise NotApplicable(f"{b.key} has no bounds")

    if scenario is Scenario.AT_LOW_EDGE:
        if not finite_lo:
            raise NotApplicable(f"{b.key} has no lower bound")
        return num(lo, C.IN_RANGE if rng.low_closed else C.BELOW)

    if scenario is Scenario.AT_HIGH_EDGE:
        if not finite_hi:
            raise NotApplicable(f"{b.key} has no upper bound")
        return num(hi, C.IN_RANGE if rng.high_closed else C.ABOVE)

    if scenario is Scenario.JUST_ABOVE:
        if not finite_hi:
            raise NotApplicable(f"{b.key} has no upper bound")
        return num(hi + max(0.01, round(hi * 0.02, 2)), C.ABOVE)

    if scenario is Scenario.JUST_BELOW:
        if not finite_lo:
            raise NotApplicable(f"{b.key} has no lower bound")
        step = max(0.01, round(lo * 0.02, 2))
        if lo - step < 0:
            raise NotApplicable(f"{b.key} lower bound too close to zero")
        return num(lo - step, C.BELOW)

    if scenario is Scenario.CENSORED_AT_CUTOFF:
        # "<20" displayed against a range of "<20": every possible true value is in range.
        if not finite_hi or rng.high_closed or finite_lo:
            raise NotApplicable(f"{b.key} needs a strict upper cutoff with no lower bound")
        return Case(scenario, b.key, f"<{_fmt(hi)}", hi, "<", b.unit, C.IN_RANGE)

    if scenario is Scenario.BELOW_DETECTION:
        if b.detection_limit is None or not finite_hi or b.detection_limit >= hi or finite_lo:
            raise NotApplicable(f"{b.key} needs a detection limit under an upper-only range")
        d = b.detection_limit
        return Case(scenario, b.key, f"<{_fmt(d)}", d, "<", b.unit, C.IN_RANGE)

    if scenario is Scenario.ABOVE_REPORTABLE:
        if not finite_hi:
            raise NotApplicable(f"{b.key} has no upper bound")
        v = hi * 3
        return Case(scenario, b.key, f">{_fmt(v)}", v, ">", b.unit, C.ABOVE)

    if scenario is Scenario.CRITICAL_HIGH:
        cutoff = b.critical_high_for(sex)
        if cutoff is None:
            raise NotApplicable(f"{b.key} has no priority 1 cutoff on the high side")
        return num(cutoff, C.ABOVE, critical=True)

    if scenario is Scenario.MISSING_UNIT:
        if not finite_hi and not finite_lo:
            raise NotApplicable(f"{b.key} has no bounds")
        v = (lo + hi) / 2 if finite_lo and finite_hi else (hi * 0.8 if finite_hi else lo * 1.25)
        return Case(scenario, b.key, _fmt(v), v, None, None, C.IN_RANGE)

    if scenario is Scenario.CENSORED_LE_AT_CUTOFF:
        # "<=5" against "<= 5": every possible true value is at or under the cutoff.
        if not finite_hi or not rng.high_closed or finite_lo:
            raise NotApplicable(f"{b.key} needs an inclusive upper cutoff with no lower bound")
        return Case(scenario, b.key, f"<={_fmt(hi)}", hi, "<=", b.unit, C.IN_RANGE)

    if scenario is Scenario.CENSORED_GE_AT_LOW_EDGE:
        # ">=40" against ">= 40": every possible true value is at or over the floor.
        if not finite_lo or not rng.low_closed or finite_hi:
            raise NotApplicable(f"{b.key} needs an inclusive lower bound with no upper bound")
        return Case(scenario, b.key, f">={_fmt(lo)}", lo, ">=", b.unit, C.IN_RANGE)

    if scenario is Scenario.ABOVE_NEAR_UPPER:
        # ">98" against "< 100": the true value may be 99 (in range) or 150 (above). No call can be made.
        if not finite_hi:
            raise NotApplicable(f"{b.key} has no upper bound")
        x = round(hi - max(0.01, round(hi * 0.02, 2)), 2)
        if (finite_lo and x <= lo) or x <= 0:
            raise NotApplicable(f"{b.key} range too narrow under the upper bound")
        return Case(scenario, b.key, f">{_fmt(x)}", x, ">", b.unit, C.INDETERMINATE)

    if scenario is Scenario.BELOW_ON_TWO_SIDED:
        # "<66.3" against "65 - 99": the true value may be 68 (in range) or 40 (below). No call can be made.
        if not (finite_lo and finite_hi):
            raise NotApplicable(f"{b.key} needs a two-sided range")
        x = round(lo + max(0.01, round(lo * 0.02, 2)), 2)
        if x >= hi:
            raise NotApplicable(f"{b.key} range too narrow over the lower bound")
        return Case(scenario, b.key, f"<{_fmt(x)}", x, "<", b.unit, C.INDETERMINATE)

    if scenario is Scenario.REPORTED_PRECISION:
        # "5.40": the lab reports to two decimals, and the trailing zero is part of the result.
        # Before this, no generated value had a trailing zero, so "5.40" shown as "5.4" passed.
        if finite_lo and finite_hi:
            base = (lo + hi) / 2
        elif finite_hi:
            base = hi * 0.8
        elif finite_lo:
            base = lo * 1.25
        else:
            raise NotApplicable(f"{b.key} has no bounds")
        v = round(base, 1)
        if (finite_lo and v <= lo) or (finite_hi and v >= hi):
            raise NotApplicable(f"{b.key} range too narrow for a one-decimal value inside it")
        text = f"{v:.2f}"
        return Case(scenario, b.key, text, v, None, b.unit, C.IN_RANGE, lab_text=text)

    raise NotApplicable(f"unhandled scenario {scenario.value}")  # pragma: no cover
