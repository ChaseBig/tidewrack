"""The answer key's calls the generator needs, made with the oracles, and the table they are written to.

`python -m generator.oracle_calls` writes generator/answer_table.json, for each sex: the
classification of every finished result a scenario seeds, the number and comparator of every
critical_bound text in the catalog, and the held call on every finished result of a biomarker with
a critical object. generator.answer_table reads the file, so the generator seeds members without
loading the oracles. trend() takes values from its caller, which no table can list, and calls this
module directly.

The oracles are called through their modules (`results.classify`, not an imported `classify`), so a
test that plants a bug in one of them sees the table move.
"""

from __future__ import annotations

import json
import sys
from typing import Any, Optional

from contracts.classification import Classification
from contracts.member_app import Critical
from generator.answer_table import TABLE_PATH, BoundReading, held_key, text_key
from generator.catalog import CATALOG, Biomarker, Sex
from generator.member_app import critical_fields, test_result_text
from generator.scenarios import NotApplicable, Scenario, build_case
from oracles import ranges, results
from oracles.critical import CriticalRule, placement
from oracles.results import Censor

_COMPARATORS = {Censor.BELOW: "<", Censor.BELOW_OR_EQUAL: "<=", Censor.ABOVE: ">", Censor.ABOVE_OR_EQUAL: ">="}


def classification(text: str, b: Biomarker, sex: Sex) -> Classification:
    return results.classify(results.parse_result(text), ranges.parse_range(b.range_text_for(sex)))


def bound_reading(b: Biomarker, sex: Sex, text: str) -> BoundReading:
    read = results.parse_result(text)
    return BoundReading(read.value, _COMPARATORS.get(read.censor), classification(text, b, sex))


def held(b: Biomarker, sex: Sex, text: str, unit: Optional[str]) -> bool:
    """A finished result the oracle places in a critical tier of the member's own details row is held for a clinician."""
    critical = b.critical_for(sex)
    if critical is None:
        return False
    stated = Critical(id="answer-key", sexSpecificId="answer-key", **critical_fields(critical))
    rule = CriticalRule.from_critical(b.quest_code, b.name, b.unit, stated, b.range_text_for(sex), b.accepted_answers)
    return placement(text, unit, rule) is not None


def _seeded_texts(b: Biomarker, sex: Sex, readings: dict[str, BoundReading]) -> set[tuple[str, Optional[str]]]:
    """(text, unit) of every finished result the scenarios seed for this biomarker and sex."""
    seeded = {(text, b.unit if reading.value is not None else None) for text, reading in readings.items()}
    for scenario in Scenario:
        if scenario is Scenario.CRITICAL_BOUND:
            continue
        try:
            case = build_case(b, scenario, sex)
        except NotApplicable:
            continue
        text = test_result_text(case)
        if text is not None:
            seeded.add((text, case.unit if case.value is not None else None))
    return seeded


def table() -> dict[str, Any]:
    readings: dict[str, Any] = {}
    expected: dict[str, str] = {}
    holds: dict[str, bool] = {}
    for key in sorted(CATALOG):
        b = CATALOG[key]
        for sex in Sex:
            read = {text: bound_reading(b, sex, text) for text in b.critical_bound_texts}
            readings |= {text_key(key, sex.value, text): {"value": r.value, "comparator": r.comparator} for text, r in read.items()}
            seeded = sorted(_seeded_texts(b, sex, read), key=str)
            expected |= {text_key(key, sex.value, text): classification(text, b, sex).value for text, _ in seeded}
            if b.critical_for(sex) is not None:
                holds |= {held_key(key, sex.value, text, unit): held(b, sex, text, unit) for text, unit in seeded}
    return {"critical_bound": readings, "expected": expected, "held": holds}


def written(content: dict[str, Any]) -> str:
    return json.dumps(content, indent=1, sort_keys=True) + "\n"


def main() -> int:
    TABLE_PATH.write_text(written(table()), encoding="utf-8")
    print(f"wrote {TABLE_PATH}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
