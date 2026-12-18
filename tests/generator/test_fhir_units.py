"""The UCUM map (generator/fhir_units.py): closed over every unit the data carries, each code typed here by hand."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from generator.catalog import CATALOG
from generator.fhir_units import UCUM_BY_UNIT, ucum_code
from quality.fhir_validate import ucum_codes

REPLAY = Path(__file__).resolve().parents[1] / "target" / "replay_ranges_on_details" / "requisitions.json"

# Each printed unit and the code the export must write for it; None where it must write the unit text alone.
EXPECTED = {
    "%": "%", "% (calc)": "%", "% by wt": "%", "% of total Hgb": "%", "(calc)": None, "/HPF": "/[HPF]", "/LPF": "/[LPF]",
    "Angstrom": "Ao", "IU/mL": "[IU]/mL", "Million/uL": "10*6/uL", "Pattern": None, "SD": None, "Thousand/uL": "10*3/uL",
    "U": None, "U/L": "U/L", "U/mL": None, "calc": None, "cells/uL": "{cells}/uL", "fL": "fL", "g/dL": "g/dL",
    "g/dL (calc)": "g/dL", "kU/L": None, "mIU/L": "m[IU]/L", "mIU/mL": "m[IU]/mL", "mL/min/1.73m2": "mL/min/{1.73_m2}",
    "mcg/L": "ug/L", "mcg/dL": "ug/dL", "mcg/dL (calc)": "ug/dL", "mg/L": "mg/L", "mg/dL": "mg/dL", "mg/dL (calc)": "mg/dL",
    "mm/h": "mm/h", "mmol/L": "mmol/L", "ng/dL": "ng/dL", "ng/mL": "ng/mL", "ng/mL RBC": "ng/mL",
    "nmol/L": "nmol/L", "pg": "pg", "pg/mL": "pg/mL", "uIU/mL": "u[IU]/mL", "ug/mL": "ug/mL", "umol/L": "umol/L",
}


def _units_in_the_data() -> set[str]:
    saved = json.loads(REPLAY.read_text(encoding="utf-8"))
    served = {r["measurementUnits"] for req in saved for v in req["visits"] for r in v["biomarkerResults"]}
    return {u for u in served | {b.unit for b in CATALOG.values()} if u is not None}


def test_the_map_lists_every_unit_the_catalog_and_the_saved_responses_carry_and_no_other() -> None:
    assert set(UCUM_BY_UNIT) == _units_in_the_data()


@pytest.mark.parametrize(("unit", "code"), sorted(EXPECTED.items()))
def test_each_printed_unit_gets_the_hand_written_code(unit: str, code: str | None) -> None:
    assert ucum_code(unit) == code


def test_the_hand_written_table_covers_the_whole_map() -> None:
    assert set(EXPECTED) == set(UCUM_BY_UNIT)


def test_every_code_the_map_writes_is_on_the_checked_in_ucum_list_and_the_list_has_no_other() -> None:
    assert {u.code for u in UCUM_BY_UNIT.values() if u.code is not None} == ucum_codes()


def test_every_entry_says_why() -> None:
    assert all(u.reason.strip() for u in UCUM_BY_UNIT.values())


def test_a_unit_the_map_does_not_list_gets_no_code() -> None:
    assert ucum_code("furlongs/fortnight") is None
