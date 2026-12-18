"""The answer key's calls on the results the generator seeds, as the oracles made them and wrote them down.

Three calls are the oracles' to make: the classification of every finished result a scenario seeds,
the number and comparator a critical_bound text carries, and whether a finished result lands in a
critical tier and is held for a clinician. The app seeds its store with generated members when
app.main is imported, so if the generator made these calls there, importing the app would load the
oracles (ADR 0003). `python -m generator.oracle_calls` makes every call the seeded scenarios need and
writes answer_table.json; this module only reads that file. tests/generator/test_answer_table.py
rebuilds the table from the oracles and fails when the committed file differs, so it cannot go stale.

The generator's own range reader chooses which texts are seeded and never what is expected of one:
a text the oracles did not judge has no entry, and the lookup refuses it.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any, Optional

from contracts.classification import Classification

TABLE_PATH = Path(__file__).with_name("answer_table.json")
REBUILD = "python -m generator.oracle_calls"


class NotInTable(KeyError):
    """A call the table does not hold: the catalog or a scenario changed since the table was written."""


@dataclass(frozen=True)
class BoundReading:
    """A critical_bound text as the answer key reads it: "<40" is 40 with "<", "DETECTED" has no number."""

    value: Optional[float]
    comparator: Optional[str]
    expected: Classification


def held_key(biomarker: str, sex: str, text: str, unit: Optional[str]) -> str:
    return "|".join((biomarker, sex, text, unit or ""))


def text_key(biomarker: str, sex: str, text: str) -> str:
    return "|".join((biomarker, sex, text))


@cache
def _table() -> dict[str, Any]:
    try:
        loaded: dict[str, Any] = json.loads(TABLE_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise NotInTable(f"{TABLE_PATH.name} is missing; write it with {REBUILD}") from None
    return loaded


def _lookup(section: str, key: str) -> Any:
    try:
        return _table()[section][key]
    except KeyError:
        raise NotInTable(f"{section} has no entry {key!r}; rewrite {TABLE_PATH.name} with {REBUILD}") from None


def expected(biomarker: str, sex: str, text: str) -> Classification:
    """The oracles' classification of a seeded result text against the range of the member's own details row."""
    return Classification(_lookup("expected", text_key(biomarker, sex, text)))


def bound_reading(biomarker: str, sex: str, text: str) -> BoundReading:
    entry = _lookup("critical_bound", text_key(biomarker, sex, text))
    return BoundReading(entry["value"], entry["comparator"], expected(biomarker, sex, text))


def held(biomarker: str, sex: str, text: str, unit: Optional[str]) -> bool:
    found: bool = _lookup("held", held_key(biomarker, sex, text, unit))
    return found
