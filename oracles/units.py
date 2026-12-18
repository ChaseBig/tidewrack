"""Unit conversions a member-facing answer may state beside a result, by biomarker name.

A chat that says "412 mg/dL (about 22.9 mmol/L)" has stated a number that is not in the record
and is still right. `same_amount` says whether a stated number is a row's value in another unit,
to the precision the number was written with.

The factors are the conventional mg/dL per mmol/L: glucose 18.0, cholesterol 38.67, triglycerides
88.57; and pmol/L per ng/mL for ferritin, 2.247. dataplatform/feed.py uses the same glucose and LDL
factors for its SI feed, and tests/oracles/test_units.py holds the two to each other.
"""

from __future__ import annotations

from collections.abc import Mapping

__all__ = ["MG_DL_PER_MMOL_L", "PMOL_L_PER_NG_ML", "same_amount"]

MG_DL_PER_MMOL_L: Mapping[str, float] = {
    "Glucose": 18.0,
    "LDL Cholesterol": 38.67,
    "HDL Cholesterol": 38.67,
    "Total Cholesterol": 38.67,
    "Triglycerides": 88.57,
}
# Ferritin's molar mass, about 445 kDa: 1 ng/mL is 1e-6 g/L, and 1e-6 / 445,000 g/mol is 2.247e-12 mol/L.
PMOL_L_PER_NG_ML = 2.247


def _written_precision(stated: str) -> float:
    """Half a unit of the last digit written: 0.05 for "22.9", 0.5 for "23"."""
    decimals = len(stated.partition(".")[2])
    return 0.5 * 10 ** -decimals


# Each convertible biomarker's two units, lower-cased, and how many of the second make one of the first.
_CONVERSIONS: Mapping[str, tuple[str, str, float]] = {
    **{name: ("mmol/l", "mg/dl", factor) for name, factor in MG_DL_PER_MMOL_L.items()},
    "Ferritin": ("ng/ml", "pmol/l", PMOL_L_PER_NG_ML),
}


def same_amount(biomarker: str, value: float, unit: str, stated: str, stated_unit: str) -> bool:
    """Whether `stated` in `stated_unit` is `value` in `unit` converted, as rounded to the digits written.

    Only the two units listed for a biomarker convert, and only for a biomarker listed. Raises ValueError when `stated`
    is not a number."""
    conversion = _CONVERSIONS.get(biomarker)
    if conversion is None:
        return False
    number = float(stated)
    first, second, per_first = conversion
    pair = (unit.lower(), stated_unit.lower())
    if pair == (first, second):
        converted = value * per_first
    elif pair == (second, first):
        converted = value / per_first
    else:
        return False
    return abs(converted - number) <= _written_precision(stated) + 1e-9
