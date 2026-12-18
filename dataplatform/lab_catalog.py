"""The biomarker catalogue the data platform loads into bronze.

The generator's catalogue (generator/catalog.py) gives each biomarker its lab code, unit and
reference range per sex. To judge one delivered row with nothing to compare it with, the platform
needs to know more about each assay, and this module states it by hand:

- `words`: every text the lab reports for it that is not a number. `NEGATIVE` is a result of an
  antibody screen and a fault in a glucose result.
- `censored`: the values the assay reports at the ends of its measuring range, as the lab writes
  them. `<0.2` is a result of this hs-CRP assay and `<2` is not.
- `measures`: the span a plain number can lie in, in the catalogue unit. These are plausibility
  limits: a decimal point lost on a mid-range glucose lands outside them, one lost on a low value
  may not.
- `si`: the SI unit a second lab reports in, and the catalogue units per SI unit. That lab prints
  its values and its ranges in that unit, to SI_DECIMALS places.

It also adds the word panel, seven assays the generator's catalogue does not model: blood group,
Rh type, urine colour, appearance, protein and casts, and an antibody index. Their results are
words, grades, ratios and a censored value with a label. The record shape the member app returns
to a signed-in member carries results like these as plain text, so they are the ordinary case of
a lab feed and not its edge. Every value here is a synthetic fixture and none is clinical guidance.
"""

from __future__ import annotations

import json
import uuid
import zlib
from dataclasses import dataclass
from typing import Any, Optional

from dataplatform.result_text import NUMBER_PATTERN
from generator.catalog import CATALOG, Biomarker
from generator.member_app import details
from oracles.results import Classification

_PANEL_NAMESPACE = uuid.UUID("0b6f3a52-91c4-4d7e-a2f8-5c1e7d9b4a60")
EVERY_SEX = "All"


@dataclass(frozen=True)
class Assay:
    """One biomarker as bronze_biomarkers holds it."""

    key: str
    name: str
    code: str
    biomarker_id: str
    unit: Optional[str]
    words: tuple[str, ...] = ()
    censored: tuple[str, ...] = ()
    measures: Optional[tuple[float, float]] = None
    si: Optional[tuple[str, float]] = None


@dataclass(frozen=True)
class PanelAssay:
    """A word-panel assay: its catalogue facts, and what the synthetic lab reports for it, one report per member in turn."""

    key: str
    name: str
    range_text: Optional[str]                  # the lab's reference range, the same for every sex
    reports: tuple[tuple[str, Classification], ...]  # (result text, what a correct reader concludes from it)
    words: tuple[str, ...] = ()
    censored: tuple[str, ...] = ()
    range_bounds: tuple[Optional[str], Optional[str]] = (None, None)  # questRefRangeLow and High as the details payload would carry them

    @property
    def code(self) -> str:
        """A synthetic eight-digit lab code, built the way the generator builds its own."""
        return f"9{zlib.crc32(self.key.encode()) % 10**7:07d}"

    @property
    def biomarker_id(self) -> str:
        return str(uuid.uuid5(_PANEL_NAMESPACE, self.key))

    @property
    def detail_id(self) -> str:
        return str(uuid.uuid5(_PANEL_NAMESPACE, f"{self.key}:{EVERY_SEX}"))


C = Classification
PANEL: tuple[PanelAssay, ...] = (
    PanelAssay("abo_group", "ABO Group", None, (("A", C.NO_RANGE), ("O", C.NO_RANGE), ("B", C.NO_RANGE), ("AB", C.NO_RANGE)), words=("A", "B", "AB", "O")),
    PanelAssay("rh_type", "Rh Type", None, (("RH(D) POSITIVE", C.NO_RANGE), ("RH(D) NEGATIVE", C.NO_RANGE)), words=("RH(D) POSITIVE", "RH(D) NEGATIVE")),
    PanelAssay("urine_color", "Color, Urine", "YELLOW", (("YELLOW", C.QUALITATIVE_MATCH), ("DARK YELLOW", C.QUALITATIVE_MISMATCH), ("AMBER", C.QUALITATIVE_MISMATCH)),
               words=("YELLOW", "DARK YELLOW", "AMBER", "RED"), range_bounds=("YELLOW", None)),
    PanelAssay("urine_appearance", "Appearance, Urine", "CLEAR", (("CLEAR", C.QUALITATIVE_MATCH), ("CLOUDY", C.QUALITATIVE_MISMATCH)),
               words=("CLEAR", "CLOUDY", "TURBID"), range_bounds=("CLEAR", None)),
    PanelAssay("urine_protein", "Protein, Urine", "NEGATIVE", (("NEGATIVE", C.QUALITATIVE_MATCH), ("TRACE", C.QUALITATIVE_MISMATCH), ("3+", C.QUALITATIVE_MISMATCH)),
               words=("NEGATIVE", "TRACE", "1+", "2+", "3+"), range_bounds=("NEGATIVE", None)),
    PanelAssay("urine_casts", "Hyaline Casts, Urine", "NONE SEEN", (("NONE SEEN", C.QUALITATIVE_MATCH), ("0/1", C.QUALITATIVE_MISMATCH)),
               words=("NONE SEEN", "0/1"), range_bounds=("NONE SEEN", None)),
    PanelAssay("antibody_index", "Antibody Index", "< 1.0", (("<1.0 NEG", C.IN_RANGE),), censored=("<1.0 NEG",), range_bounds=(None, "1")),
)

# What each assay of the generator's catalogue reports besides a plain number, and the span a plain number lies in.
# The texts each catalogue entry seeds beside its critical object (`critical_bound_texts`) are listed as the lab writes them,
# letter case and doubled spaces included: the member app carries those spellings, and the critical rule is tested on them.
WORDS: dict[str, tuple[str, ...]] = {
    "ana_screen": ("NEGATIVE", "POSITIVE"),
    "hcv_rna": ("NOT DETECTED", "NOT  DETECTED", "NEGATIVE", "DETECTED", "Detected", "POSITIVE"),
    "hiv_screen": ("NON-REACTIVE", "REACTIVE", "REPEATEDLY REACTIVE", "Repeatedly Reactive", "REPEATEDLY  REACTIVE", "EQUIVOCAL", "POSITIVE"),
    "urine_bacteria": ("NONE SEEN", "FEW", "MODERATE", "MANY", "POSITIVE"),
}
CENSORED: dict[str, tuple[str, ...]] = {
    "alt": ("<6.12", "<9.18", ">28.42", ">45.08", ">87", ">138"),
    "anti_ccp": ("<16", "<20", ">19.6", ">60"),
    "apob": ("<90", ">88.2", ">270"),
    "creatinine": ("<0.51", "<0.61", ">0.94", ">1.26", ">2.88", ">3.87"),
    "ferritin": ("<16.32", "<38.76", ">227.36", ">372.4", ">696", ">1000", ">1140"),
    "glucose": ("<40", "<41", "<66.3", ">97.02", ">297"),
    "hba1c": ("<5.7", ">5.59", ">17.1"),
    "hdl_c": (">=40", ">=50"),
    "hs_crp": ("<0.2", "<1", ">0.98", ">3"),
    "ldl_c": ("<100", ">98", ">300"),
    "platelets": ("<5", "<=20", "<142.8", ">392", ">1200"),
    "potassium": ("<2.5", "<3.57", ">5.19", ">15.9"),
    "testosterone": ("<2.04", "<255", ">44.1", ">135", ">1078", ">3300"),
    "triglycerides": ("<150", ">147", ">450"),
    "tsh": ("<0.41", ">4.41", ">13.5"),
    "urine_wbc": ("<=5", ">4.9", ">15"),
    "vitamin_d": ("<30.6", ">98", ">300"),
}
MEASURES: dict[str, tuple[float, float]] = {
    "alt": (3, 1000),
    "anti_ccp": (16, 250),
    "apob": (20, 250),
    "creatinine": (0.1, 25),
    "eosinophils_pct": (0, 100),
    "ferritin": (1, 5000),
    "glucose": (20, 600),
    "hba1c": (3, 20),
    "hdl_c": (5, 200),
    "hs_crp": (0.2, 20),
    "ldl_c": (5, 500),
    # A count of 0 is a result the lab reports, and the critical bound texts send one. The mid-range count of 270 with its
    # decimal point lost reads 2700, above this span.
    "platelets": (0, 1500),
    # The mid-range 4.4 with its decimal point lost reads 44 or 0.44, outside this span on either side.
    "potassium": (1, 10),
    "testosterone": (1, 3500),
    "triglycerides": (10, 2000),
    "tsh": (0.01, 100),
    "urine_wbc": (0, 100),
    "vitamin_d": (4, 150),
}
# The `source` of a bronze result: the lab that reports every assay, and a second lab that reports the assays of SI_UNITS.
FIRST_LAB, SECOND_LAB = "lab_a", "lab_b"
# A second lab reports these in SI units. Factor: catalogue units per SI unit.
SI_UNITS: dict[str, tuple[str, float]] = {"glucose": ("mmol/L", 18.0), "ldl_c": ("mmol/L", 38.67)}
# The second lab prints a value and its range in the SI unit to two decimals. At one, a glucose of 64.7 mg/dL and the low
# bound of 65 - 99 both print as 3.6, and the lab's flag would contradict the range it printed beside it.
SI_DECIMALS = 2


def in_si_units(number: float, biomarker: str) -> str:
    """A number in the catalogue unit as the second lab prints it in its SI unit."""
    _, per_si_unit = SI_UNITS[biomarker]
    return f"{number / per_si_unit:.{SI_DECIMALS}f}"


def range_in_si_units(range_text: str, biomarker: str) -> str:
    """A range in the catalogue unit as the second lab prints it: `65 - 99` reads `3.61 - 5.50`, `< 100` reads `< 2.59`."""
    return NUMBER_PATTERN.sub(lambda found: in_si_units(float(found.group()), biomarker), range_text)


def _from_generator(b: Biomarker) -> Assay:
    return Assay(b.key, b.name, b.quest_code, b.catalog_id, b.unit, WORDS.get(b.key, ()), CENSORED.get(b.key, ()), MEASURES.get(b.key), SI_UNITS.get(b.key))


def _from_panel(p: PanelAssay) -> Assay:
    return Assay(p.key, p.name, p.code, p.biomarker_id, None, p.words, p.censored)


ASSAYS: dict[str, Assay] = {a.key: a for a in (*(_from_generator(b) for b in CATALOG.values()), *(_from_panel(p) for p in PANEL))}
BY_CODE: dict[str, Assay] = {a.code: a for a in ASSAYS.values()}


def bronze_biomarkers() -> list[dict[str, Any]]:
    """One record per assay. The word lists travel as JSON text, which every engine can search."""
    return [
        {
            "biomarker": a.key,
            "biomarker_id": a.biomarker_id,
            "biomarker_code": a.code,
            "name": a.name,
            "unit": a.unit,
            "si_unit": a.si[0] if a.si else None,
            "si_factor": a.si[1] if a.si else None,
            "qualitative_values": json.dumps(a.words),
            "censored_values": json.dumps(a.censored),
            "measuring_low": a.measures[0] if a.measures else None,
            "measuring_high": a.measures[1] if a.measures else None,
        }
        for a in sorted(ASSAYS.values(), key=lambda a: a.key)
    ]


def bronze_biomarker_details() -> list[dict[str, Any]]:
    """The lab's reference range per biomarker and sex, in the shape the member app's details payload gives it.

    `sex` is All, Male or Female. A range in words carries the expected word as its low bound, as that payload does.
    """
    rows = [
        {"detail_id": d["id"], "biomarker_id": d["biomarkerId"], "sex": d["sex"], "quest_ref_range_low": d["questRefRangeLow"], "quest_ref_range_high": d["questRefRangeHigh"]}
        for d in details()
    ]
    rows += [
        {"detail_id": p.detail_id, "biomarker_id": p.biomarker_id, "sex": EVERY_SEX, "quest_ref_range_low": p.range_bounds[0], "quest_ref_range_high": p.range_bounds[1]}
        for p in PANEL
    ]
    return rows

