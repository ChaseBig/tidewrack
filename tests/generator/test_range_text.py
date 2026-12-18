"""The generator's range reader agrees with the answer key's on every range text it can meet.

The app serves the details rows the generator builds, so generator/range_text.py reads their range
text with its own code and the answer key keeps oracles/ranges.py (ADR 0003). Reading a text twice
costs nothing only if both readings agree: these tests compare them on every details row the
generator makes, every interval its catalog states, and every range text in the provider's redacted
member data, then pin the reader's own answers by hand.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Optional, Union

import pytest

from generator.answer_key import stored_text
from generator.catalog import CATALOG, Sex
from generator.member_app import details
from generator.range_text import Bounds, RangeTextError, detail_bounds, read_interval, read_range
from oracles.ranges import Range, RangeKind, parse_interval, parse_range

REPLAY = Path(__file__).resolve().parents[1] / "target" / "replay_ranges_on_details"
Refused = str
Reading = Union[tuple[Optional[str], Optional[str]], Refused]


def _oracle_detail_bounds(text: Optional[str]) -> Reading:
    """The details bounds as the answer key reads the text, which the generator's own reader is compared with."""
    try:
        rng = parse_range(text)
    except ValueError:
        return "refused"
    if rng.kind is RangeKind.QUALITATIVE:
        return rng.expected_text, None
    if rng.kind is RangeKind.NONE:
        return None, None
    return (None if math.isinf(rng.low) else stored_text(rng.low)), (None if math.isinf(rng.high) else stored_text(rng.high))


def _generator_detail_bounds(text: Optional[str]) -> Reading:
    try:
        return detail_bounds(text or "")
    except RangeTextError:
        return "refused"


def _as_bounds(rng: Range) -> Bounds:
    """The oracle's range in the generator's terms; an answer after a cutoff ("<0.5 NEGATIVE") is not one the generator keeps."""
    numeric = rng.kind in (RangeKind.NUMERIC, RangeKind.TITER)
    answer = rng.expected_text if rng.kind is RangeKind.QUALITATIVE else None
    return Bounds(numeric, rng.low, rng.high, rng.low_inclusive, rng.high_inclusive, answer)


def _function_results() -> list[dict[str, Any]]:
    requisitions = json.loads((REPLAY / "requisitions.json").read_text(encoding="utf-8"))
    return [r for q in requisitions for v in q["visits"] for r in v["biomarkerResults"]]


def _function_texts_by_details_row() -> dict[str, set[str]]:
    """Each details row, by id, with the range texts printed on the results that reach it through the catalog."""
    codes = {b["questBiomarkerCode"]: b["id"] for b in json.loads((REPLAY / "biomarkers.json").read_text(encoding="utf-8"))}
    rows: dict[str, list[str]] = {}
    for row in json.loads((REPLAY / "biomarker-details.json").read_text(encoding="utf-8")):
        rows.setdefault(row["biomarkerId"], []).append(row["id"])
    texts: dict[str, set[str]] = {}
    for result in _function_results():
        for row_id in rows.get(codes.get(result["questBiomarkerId"], ""), []):
            if result["questReferenceRange"] is not None:
                texts.setdefault(row_id, set()).add(result["questReferenceRange"])
    return texts


def test_every_details_row_the_generator_makes_carries_the_answer_keys_bounds() -> None:
    by_id = {b.catalog_id: b for b in CATALOG.values()}
    rows = details()
    sexes = {"Male": Sex.MALE, "Female": Sex.FEMALE, "All": Sex.MALE}
    found = {row["id"]: (row["questRefRangeLow"], row["questRefRangeHigh"]) for row in rows}
    wanted = {row["id"]: _oracle_detail_bounds(by_id[row["biomarkerId"]].range_text_for(sexes[row["sex"]])) for row in rows}
    assert found == wanted
    assert len(rows) == 27  # 22 biomarkers, five of them with a row per sex


def catalog_range_texts() -> set[str]:
    return {b.range_text_for(sex) for b in CATALOG.values() for sex in Sex}


def catalog_range_disagreements() -> dict[str, tuple[Bounds, Bounds]]:
    """(the generator's reading, the answer key's) of every range text in the catalog the two read differently."""
    readings = {text: (read_range(text), _as_bounds(parse_range(text))) for text in catalog_range_texts()}
    return {text: (ours, keys) for text, (ours, keys) in readings.items() if ours != keys}


def test_every_range_text_in_the_catalog_reads_the_same_both_ways() -> None:
    assert catalog_range_disagreements() == {}
    assert len(catalog_range_texts()) == 27


def test_every_interval_the_catalog_states_reads_the_same_both_ways() -> None:
    entries = {entry for b in CATALOG.values() for critical in (b.critical, *b.sex_critical.values()) if critical
               for tier in critical.tiers for entry in tier.entries or () if entry.startswith(("[", "("))}
    entries |= {b.optimal_interval for b in CATALOG.values() if b.optimal_interval}
    assert {e: read_interval(e) for e in entries} == {e: _as_bounds(parse_interval(e)) for e in entries}
    assert sorted(entries) == ["(,80)", "(1000,]", "[,2.5)", "[,40]", "[0,100)", "[0,20)", "[160,190)", "[190,]", "[2.5,3]",
                               "[250,400)", "[300,500)", "[40,80]", "[400,]", "[500,]", "[6.5,]", "[9,]"]


def test_every_range_text_in_functions_results_reads_the_same_both_ways() -> None:
    texts = {r["questReferenceRange"] for r in _function_results()}
    disagreements = {t: (_generator_detail_bounds(t), _oracle_detail_bounds(t)) for t in texts
                     if _generator_detail_bounds(t) != _oracle_detail_bounds(t)}
    assert disagreements == {}
    assert len(texts) == 178
    assert sorted(t for t in texts if _oracle_detail_bounds(t) == "refused") == ["See Note:"]


def test_every_function_details_row_a_result_reaches_reads_its_results_range_the_same_both_ways() -> None:
    reached = _function_texts_by_details_row()
    disagreements = {(row, t) for row, texts in reached.items() for t in texts if _generator_detail_bounds(t) != _oracle_detail_bounds(t)}
    assert disagreements == set()
    assert (len(reached), len({t for texts in reached.values() for t in texts})) == (176, 177)


@pytest.mark.parametrize(("text", "bounds"), [
    ("65 - 99", ("65", "99")),
    ("0.40-4.50", ("0.4", "4.5")),
    ("-3.7 - + 3.7 SD", ("-3.7", "3.7")),
    ("< 100", (None, "100")),
    ("<20", (None, "20")),
    ("<= 5", (None, "5")),
    ("< OR = 12 /HPF", (None, "12")),
    ("<OR=22 mcg/L", (None, "22")),
    ("> OR = 40 mg/dL", ("40", None)),
    ("> 412.2 Angstrom", ("412.2", None)),
    ("3.2 - 6.3 g/dL (calc)", ("3.2", "6.3")),
    ("< 8.4 % of total Hgb", (None, "8.4")),
    ("<0.5 NEGATIVE", (None, "0.5")),
    ("NONE SEEN", ("NONE SEEN", None)),
    ("Non-Reactive", ("NON-REACTIVE", None)),
    ("negative.", ("NEGATIVE.", None)),
    ("A", ("A", None)),
    ("", (None, None)),
    ("   ", (None, None)),
])
def test_the_details_bounds_of_a_range_text(text: str, bounds: tuple[Optional[str], Optional[str]]) -> None:
    assert detail_bounds(text) == bounds


@pytest.mark.parametrize(("text", "why"), [
    ("See Note:", "no range form reads"),
    ("65 - 99 OR HIGHER", "describe it and are not a unit"),
    ("<1.0 NEGATIVE NEGATIVE", "two answers after the range"),
    ("99 - 65", "the range holds no value"),
    ("< 2e13", "no range form reads"),
    ("0 - 2000000000000", r"a bound above 1e\+12"),
    ("<1:40", "no range form reads"),
    ("12 - 20 3x", "is not a unit"),
])
def test_a_text_in_no_form_it_reads_is_refused_with_its_cause(text: str, why: str) -> None:
    with pytest.raises(RangeTextError, match=why):
        read_range(text)


@pytest.mark.parametrize(("entry", "bounds"), [
    ("[,40]", Bounds(True, -math.inf, 40.0, False, True)),
    ("(1000,]", Bounds(True, 1000.0, math.inf, False, False)),
    ("[0,20)", Bounds(True, 0.0, 20.0, True, False)),
    ("[2.5,3]", Bounds(True, 2.5, 3.0, True, True)),
])
def test_an_interval_reads_each_bracket(entry: str, bounds: Bounds) -> None:
    assert read_interval(entry) == bounds


@pytest.mark.parametrize(("entry", "why"), [("(,)", "no ends"), ("[5,5)", "holds no value"), ("5,6", "not an interval"), ("[a,5]", "not an interval")])
def test_an_interval_that_holds_nothing_is_refused(entry: str, why: str) -> None:
    with pytest.raises(RangeTextError, match=why):
        read_interval(entry)
