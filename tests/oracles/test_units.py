"""oracles.units: a number stated in another unit is the row's value converted, to the digits it was written with."""

from __future__ import annotations

import pytest

from dataplatform.feed import SI_UNITS
from oracles.units import MG_DL_PER_MMOL_L, same_amount


@pytest.mark.parametrize(("biomarker", "value", "unit", "stated", "stated_unit", "same"), [
    ("Glucose", 412.0, "mg/dL", "22.9", "mmol/L", True),  # 412 / 18 = 22.889
    ("Glucose", 412.0, "mg/dL", "23", "mmol/L", True),  # to the unit: within 0.5
    ("Glucose", 412.0, "mg/dL", "22.8", "mmol/L", False),  # 0.089 off, more than 0.05
    ("Glucose", 5.5, "mmol/L", "99", "mg/dL", True),  # 5.5 * 18
    ("LDL Cholesterol", 175.0, "mg/dL", "4.53", "mmol/L", True),  # 175 / 38.67 = 4.5255
    ("Ferritin", 25.0, "ng/mL", "56", "pmol/L", True),  # 25 * 2.247 = 56.175
    ("Ferritin", 25.0, "ng/mL", "56.2", "pmol/L", True),
    ("Ferritin", 25.0, "ng/mL", "55", "pmol/L", False),  # 1.175 off, more than 0.5
    ("Ferritin", 56.175, "pmol/L", "25", "ng/mL", True),  # 56.175 / 2.247
    ("Ferritin", 25.0, "ng/mL", "25", "mg/dL", False),  # no conversion listed
    ("Glucose", 412.0, "mg/dL", "412", "mg/dL", False),  # the same unit is not a conversion
])
def test_a_stated_number_is_the_value_converted_to_the_digits_written(biomarker: str, value: float, unit: str, stated: str,
                                                                       stated_unit: str, same: bool) -> None:
    assert same_amount(biomarker, value, unit, stated, stated_unit) is same


def test_the_data_platforms_si_feed_uses_the_same_factors() -> None:
    assert (SI_UNITS["glucose"], SI_UNITS["ldl_c"]) == (("mmol/L", MG_DL_PER_MMOL_L["Glucose"]), ("mmol/L", MG_DL_PER_MMOL_L["LDL Cholesterol"]))
