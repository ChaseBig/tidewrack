"""The app's critical placement (app/critical_tiers.py) and the answer key's (oracles/critical.py), compared text by text.

The two are written apart: the app merges decimal spans and compares cuts, the answer key takes float tiers away from
the values a text allows. tests/critical_cases.py types the expected placement of each hand-picked row; this file
feeds both sides every span of counts, censored value and plain number built from counts on and beside each tier
bound, against the tier sets the catalog states and two closed bands it does not (BANDS), and fails on any text where
the two disagree.
"""

from __future__ import annotations

from decimal import Decimal
from itertools import combinations_with_replacement, pairwise
from typing import Optional

import pytest

from app.critical_tiers import Tiers, place
from contracts.member_app import Critical
from oracles.critical import CriticalRule, placement
from tests.critical_cases import CATALOG_CRITICAL

UNIT = "mg/dL"
# A bound itself, and a hundredth and a whole count either side of it.
STEPS = (Decimal("-1"), Decimal("-0.01"), Decimal(0), Decimal("0.01"), Decimal(1))


def _enabled(critical: Critical) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The entries of priority 1 and of priority 2; a tier whose flag is off has none, as the details payload means."""
    return (tuple(critical.priority1Range or ()) if critical.isPriority1 else (), tuple(critical.priority2Range or ()) if critical.isPriority2 else ())


def _intervals(critical: Critical) -> list[str]:
    """The interval entries of the tiers whose flag is on."""
    priority1, priority2 = _enabled(critical)
    return [entry for entry in priority1 + priority2 if entry.startswith(("[", "("))]


# The catalog's tier sets that hold an interval, each once.
NUMERIC = {key: critical for key, critical in CATALOG_CRITICAL.items() if _intervals(critical)}
# Two shapes the details payload allows and the catalog does not use: a priority 2 band with readable untiered values
# on both sides, and a priority 1 band with priority 2 on both sides. Only on these can a span whose ends lie outside
# every tier, or both in priority 2, cross a more urgent tier, so only here do its inner counts decide its tier.
BANDS = {
    ("priority_2_band", "All"): Critical(id="band", sexSpecificId="band", isPriority1=True, priority1Range=["[500,]"], isPriority2=True, priority2Range=["[250,300]"]),
    ("priority_1_band", "All"): Critical(id="band", sexSpecificId="band", isPriority1=True, priority1Range=["[280,300]"], isPriority2=True, priority2Range=["[250,280)", "(300,350]"]),
}
COMPARED = NUMERIC | BANDS


def app_places(text: str, critical: Critical) -> Optional[tuple[int, str]]:
    placed = place(text, UNIT, Tiers.read(*_enabled(critical)), UNIT)
    return None if placed is None else (placed.tier, placed.cause)


def key_places(text: str, critical: Critical) -> Optional[tuple[int, str]]:
    placed = placement(text, UNIT, CriticalRule.from_critical("1", "X", UNIT, critical, None))
    return None if placed is None else (placed.tier, placed.cause)


def counts_around_the_bounds(critical: Critical) -> list[str]:
    """Every count on or beside a bound of the tiers or zero, where every concentration starts; from zero up, lowest first."""
    bounds = {Decimal(number) for entry in _intervals(critical) for number in entry.strip("[]()").split(",") if number}
    return [str(count) for count in sorted({bound + step for bound in bounds | {Decimal(0)} for step in STEPS}) if count >= 0]


def spans_in_order(critical: Critical) -> list[str]:
    """Every span of counts whose two ends are counts around the bounds, the lower end first; equal ends included."""
    return [f"{low}-{high}" for low, high in combinations_with_replacement(counts_around_the_bounds(critical), 2)]


def texts_around_the_bounds(critical: Critical) -> list[str]:
    """The spans in order, each pair of neighbouring counts as a reversed span, and each count plain and censored."""
    counts = counts_around_the_bounds(critical)
    reversed_spans = [f"{high} - {low}" for low, high in pairwise(counts)]
    single = [f"{sign}{count}" for count in counts for sign in ("", "<", "<=", ">", ">=", "> OR = ", "< OR = ", ">= OR = ", "<= OR = ")]
    return spans_in_order(critical) + reversed_spans + single


def test_the_catalog_numeric_tier_sets_are_the_ones_compared() -> None:
    assert sorted(NUMERIC) == [("ferritin", "Male"), ("glucose", "All"), ("ldl_c", "All"), ("platelets", "All"), ("potassium", "All"), ("triglycerides", "All")]


@pytest.mark.parametrize("key", sorted(COMPARED), ids=lambda key: key[0])
def test_both_sides_place_every_text_around_the_tier_bounds_alike(key: tuple[str, str]) -> None:
    critical = COMPARED[key]
    texts = texts_around_the_bounds(critical)
    assert [(text, app, answer_key) for text in texts if (app := app_places(text, critical)) != (answer_key := key_places(text, critical))] == []


def test_the_texts_compared_include_spans_with_one_end_in_a_tier_and_the_other_in_none() -> None:
    """The spans the rule of 2026-12-13 moved: read as one unknown value they were shown, read by count they are held."""
    glucose = NUMERIC[("glucose", "All")]
    one_end_held = [span for span in spans_in_order(glucose) if len({app_places(end, glucose) is None for end in span.split("-")}) == 2]
    assert {"39-41", "40-41", "249.99-250", "249-251", "249-400"} <= set(one_end_held)
    assert all(app_places(span, glucose) is not None for span in one_end_held)
    assert len(one_end_held) >= 50, len(one_end_held)
