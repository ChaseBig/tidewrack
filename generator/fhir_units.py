"""The UCUM code for each unit string the member app's results carry, for the FHIR R4 export (generator.fhir).

The member app sends ``measurementUnits`` as the lab prints it: "mcg/dL", "mIU/L", "Thousand/uL", "mg/dL (calc)",
"% by wt". FHIR puts a unit in Quantity.unit as text and, when ``system`` is UCUM, in Quantity.code as a UCUM
expression, which a receiver parses and converts. "mIU/L" printed under the UCUM system is an error a validator
reports, and "mcg" is not a UCUM prefix. So the export writes ``code`` and ``system`` only where this map names a
code, and ``unit`` alone otherwise.

The map is closed: it lists every unit string the synthetic catalog and the saved member-app responses in
tests/target/replay_ranges_on_details/ carry (tests/generator/test_fhir_units.py fails on one it does not list), and a unit it does not
list gets text only, never a guessed code. Every code it names is in quality/fhir_r4/ucum-codes.txt, the list the
validator holds each written code against, with the UCUM atoms each is built from.

A code is written only where it means what the lab meant. Where the string is a valid UCUM expression that means
something else, the code is left out: "U" in UCUM is the enzyme unit (one micromole per minute), and an antibody or
tumour-marker assay's "U/mL" is an arbitrary unit of that assay.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class UnitCode:
    """The UCUM code for one printed unit, or None with the reason there is none."""

    code: Optional[str]
    reason: str


def _same(code: str) -> UnitCode:
    return UnitCode(code, "the printed unit is the UCUM code")


def _as(code: str, reason: str) -> UnitCode:
    return UnitCode(code, reason)


def _none(reason: str) -> UnitCode:
    return UnitCode(None, reason)


_CALC = "Quest's '(calc)' marks a calculated result and is not part of the unit"
_MCG = "'mcg' is not a UCUM prefix; UCUM writes micro as 'u'"
_IU = "UCUM writes the international unit as '[IU]'; 'IU' without brackets is not a UCUM atom"
_ARBITRARY = "UCUM 'U' is the enzyme unit (umol/min); an immunoassay's U is an arbitrary unit of that assay, so no code says it"

UCUM_BY_UNIT: dict[str, UnitCode] = {
    "%": _same("%"),
    "% (calc)": _as("%", _CALC),
    "% by wt": _as("%", "the code is the percentage; 'by wt' says it is a mass fraction and stays in the unit text"),
    "% of total Hgb": _as("%", "the code is the percentage; 'of total Hgb' says of what and stays in the unit text"),
    "(calc)": _none("Quest's calculated-result mark alone, with no unit"),
    "/HPF": _as("/[HPF]", "UCUM's atom for a high-power field is '[HPF]'"),
    "/LPF": _as("/[LPF]", "UCUM's atom for a low-power field is '[LPF]'"),
    "Angstrom": _as("Ao", "UCUM's code for the angstrom is 'Ao'"),
    "IU/mL": _as("[IU]/mL", _IU),
    "Million/uL": _as("10*6/uL", "UCUM writes a million as the factor '10*6'"),
    "Pattern": _none("not a unit: the result is a pattern letter"),
    "SD": _none("not a unit: the result is a count of standard deviations"),
    "Thousand/uL": _as("10*3/uL", "UCUM writes a thousand as the factor '10*3'"),
    "U": _none(_ARBITRARY),
    "U/L": _as("U/L", "enzyme activity, which is what UCUM 'U' means"),
    "U/mL": _none(_ARBITRARY),
    "calc": _none("Quest's calculated-result mark alone, with no unit"),
    "cells/uL": _as("{cells}/uL", "UCUM has no atom for a cell; a count is written with the annotation '{cells}'"),
    "fL": _same("fL"),
    "g/dL": _same("g/dL"),
    "g/dL (calc)": _as("g/dL", _CALC),
    "kU/L": _none("allergen-specific IgE kU/L is an arbitrary unit referred to a WHO standard; UCUM 'kU/L' is kilo enzyme units"),
    "mIU/L": _as("m[IU]/L", _IU),
    "mIU/mL": _as("m[IU]/mL", _IU),
    "mL/min/1.73m2": _as("mL/min/{1.73_m2}", "per 1.73 m2 of body surface is a normalisation, written as an annotation"),
    "mcg/L": _as("ug/L", _MCG),
    "mcg/dL": _as("ug/dL", _MCG),
    "mcg/dL (calc)": _as("ug/dL", f"{_MCG}; {_CALC}"),
    "mg/L": _same("mg/L"),
    "mg/dL": _same("mg/dL"),
    "mg/dL (calc)": _as("mg/dL", _CALC),
    "mm/h": _same("mm/h"),
    "mmol/L": _same("mmol/L"),
    "ng/dL": _same("ng/dL"),
    "ng/mL": _same("ng/mL"),
    "ng/mL RBC": _as("ng/mL", "'RBC' names the specimen, which LOINC carries; it stays in the unit text"),
    "nmol/L": _same("nmol/L"),
    "pg": _same("pg"),
    "pg/mL": _same("pg/mL"),
    "uIU/mL": _as("u[IU]/mL", _IU),
    "ug/mL": _same("ug/mL"),
    "umol/L": _same("umol/L"),
}


def ucum_code(unit: str) -> Optional[str]:
    """The UCUM code for a printed unit, or None when the map names none or does not list the unit."""
    found = UCUM_BY_UNIT.get(unit)
    return None if found is None else found.code
