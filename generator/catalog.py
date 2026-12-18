"""A small synthetic biomarker catalog.

Reference ranges here are illustrative test fixtures, written in the formats the
lab's range text uses. They are not clinical guidance. Each biomarker has a
synthetic lab code (``quest_code``), which is how the member app keys results.
The LOINC code is kept only for the FHIR R4 export in generator.fhir.

A biomarker's critical object is stated as the member app's details payload states one: per
priority a flag and a list, where the list holds bracketed intervals ("[,40]", "(1000,]",
"[0,20)") or answers in words ("DETECTED"), and can be null or left behind beside a flag that
is off. The shapes in this catalog are the shapes that payload uses. Every cutoff is a
placeholder a medical team would set, and none is the provider's.
"""

from __future__ import annotations

import math
import uuid
import zlib
from dataclasses import dataclass, field
from enum import Enum
from typing import Mapping, Optional

from generator.range_text import RangeTextError, read_interval, read_range

_CATALOG_NAMESPACE = uuid.UUID("6f1c2b0e-5d4a-4c3b-9a8e-7f6d5c4b3a21")


class Sex(str, Enum):
    MALE = "male"
    FEMALE = "female"


@dataclass(frozen=True)
class Tier:
    """One priority of a critical object: its flag and the list beside it. `entries` None is the payload's null."""

    enabled: bool
    entries: Optional[tuple[str, ...]] = None


OFF = Tier(False)


def on(*entries: str) -> Tier:
    """A tier whose flag is on, with its intervals or words."""
    return Tier(True, entries)


def off_beside(*entries: str) -> Tier:
    """A tier whose flag is off while its list is still there: the list states nothing."""
    return Tier(False, entries)


@dataclass(frozen=True)
class CriticalTiers:
    """The critical object of one details row."""

    priority1: Tier = OFF
    priority2: Tier = OFF

    @property
    def tiers(self) -> tuple[Tier, Tier]:
        return self.priority1, self.priority2


def is_interval(entry: str) -> bool:
    """True for a tier entry written as an interval; any other entry is an answer in words."""
    return entry.lstrip().startswith(("[", "("))


@dataclass(frozen=True)
class Biomarker:
    key: str
    name: str
    loinc: str
    unit: Optional[str]
    range_text: str
    sex_ranges: Mapping[Sex, str] = field(default_factory=dict)
    optimal_interval: Optional[str] = None
    detection_limit: Optional[float] = None
    critical: Optional[CriticalTiers] = None  # on every details row, unless sex_critical names the row's sex
    sex_critical: Mapping[Sex, CriticalTiers] = field(default_factory=dict)
    # Result texts seeded for every member under the critical_bound scenario: values on both sides of each bound above.
    critical_bound_texts: tuple[str, ...] = ()
    # Other spellings of the range's own answer that the medical team accepts as that answer, for a biomarker whose results
    # are words: shown like the range's answer, where any other answer no word tier names goes to a clinician.
    accepted_answers: tuple[str, ...] = ()
    category: str = "general"
    # The categories after the first that the biomarker is listed under. The member API lists a biomarker under every
    # category it belongs to.
    # Which biomarker belongs where here is this catalog's own choice.
    other_categories: tuple[str, ...] = ()

    @property
    def categories(self) -> tuple[str, ...]:
        """Every category the biomarker is listed under, its own first."""
        return (self.category, *self.other_categories)

    def __post_init__(self) -> None:
        if not self.key.isidentifier():
            raise ValueError(f"biomarker key must be an identifier: {self.key!r}")
        if not self.loinc or "-" not in self.loinc:
            raise ValueError(f"LOINC code looks malformed for {self.key}: {self.loinc!r}")
        for text in (self.range_text, *self.sex_ranges.values()):
            read_range(text)  # fail fast on a bad fixture
        if self.sex_critical and not self.sex_ranges:
            raise ValueError(f"{self.key}: a critical object for one sex needs sex-specific details rows, and this biomarker has one row for every sex")
        for critical in (self.critical, *self.sex_critical.values()):
            if critical is not None:
                self._check_critical(critical)
        if self.critical_bound_texts and self.critical is None and not self.sex_critical:
            raise ValueError(f"{self.key}: critical bound texts need a critical object to stand beside")
        if len(set(self.critical_bound_texts)) != len(self.critical_bound_texts):
            raise ValueError(f"{self.key}: a critical bound text is listed twice")
        if self.accepted_answers and self.is_numeric:
            raise ValueError(f"{self.key}: accepted answers are spellings of an answer in words, and this biomarker's results are numbers")

    def _check_critical(self, critical: CriticalTiers) -> None:
        """Refuse a critical object the payload could not state for this biomarker."""
        for number, tier in enumerate(critical.tiers, start=1):
            if tier.enabled and not tier.entries:
                raise ValueError(f"{self.key}: priority {number} is on with no entries")
            for entry in tier.entries or ():
                self._check_entry(number, entry)

    def _check_entry(self, number: int, entry: str) -> None:
        if not is_interval(entry):
            if self.is_numeric:
                raise ValueError(f"{self.key}: priority {number} entry {entry!r} is a word, and this biomarker's results are numbers")
            return
        if not self.is_numeric:
            raise ValueError(f"{self.key}: priority {number} entry {entry!r} is an interval, and this biomarker's results are words")
        try:
            read_interval(entry)
        except RangeTextError as exc:  # text that is no interval, or bounds that hold no value
            raise ValueError(f"{self.key}: priority {number} entry {entry!r} is not an interval: {exc}") from exc

    def range_text_for(self, sex: Sex) -> str:
        return self.sex_ranges.get(sex, self.range_text)

    def critical_for(self, sex: Sex) -> Optional[CriticalTiers]:
        """The critical object on the details row a member of this sex is read against, or None."""
        return self.sex_critical.get(sex, self.critical)

    def critical_high_for(self, sex: Sex) -> Optional[float]:
        """The closed lower end of the priority 1 entry with no upper end ("[400,]" gives 400), or None without one."""
        critical = self.critical_for(sex)
        if critical is None or not critical.priority1.enabled:
            return None
        for entry in critical.priority1.entries or ():
            interval = read_interval(entry)
            if math.isinf(interval.high) and interval.low_closed:
                return interval.low
        return None

    @property
    def is_numeric(self) -> bool:
        return read_range(self.range_text).numeric

    @property
    def quest_code(self) -> str:
        """A synthetic eight-digit lab code, stable per key. Starts with 9 so it reads as made up."""
        return f"9{zlib.crc32(self.key.encode()) % 10**7:07d}"

    @property
    def catalog_id(self) -> str:
        return str(uuid.uuid5(_CATALOG_NAMESPACE, self.key))

    def optimal_bounds(self) -> tuple[Optional[str], Optional[str]]:
        """The optimal range as the low and high strings the details payload carries."""
        if self.optimal_interval is None:
            return None, None
        rng = read_interval(self.optimal_interval)
        low = None if math.isinf(rng.low) else f"{rng.low:g}"
        high = None if math.isinf(rng.high) else f"{rng.high:g}"
        return low, high


# Critical objects in the shapes the member app's details payload has. The commonest there is priority 1
# off beside one priority 2 word; a priority 1 list has one entry, or a low side with a high side.
_HIGH_LDL = CriticalTiers(on("[190,]"), on("[160,190)"))
_HIGH_TRIGLYCERIDES = CriticalTiers(on("[500,]"), on("[300,500)"))
_LOW_AND_HIGH_GLUCOSE = CriticalTiers(on("[,40]", "[400,]"), on("[250,400)"))
# The low side is open at 2.5, and priority 2 starts there, closed at both ends.
_LOW_AND_HIGH_POTASSIUM = CriticalTiers(on("[,2.5)", "[6.5,]"), on("[2.5,3]"))
# A two-ended entry that starts at zero, so a result censored below the detection limit ("<5") lies wholly in it.
_LOW_PLATELETS = CriticalTiers(priority2=on("[0,20)"))
# The flag went off and the list stayed. Nothing is critical.
_STALE_HBA1C = CriticalTiers(priority2=off_beside("[9,]"))
# On the Male row only, open at its lower end. The member app's payload shows critical objects on Male rows and
# shows one sex only, so the Female row having none is this fixture's choice: it makes reading the wrong row visible.
_HIGH_FERRITIN_MALE = CriticalTiers(priority2=on("(1000,]"))
_ONE_WORD = CriticalTiers(priority2=on("DETECTED"))
_THREE_WORDS = CriticalTiers(priority2=on("REACTIVE", "REPEATEDLY REACTIVE", "POSITIVE"))

CATALOG: dict[str, Biomarker] = {
    b.key: b
    for b in (
        Biomarker("ldl_c", "LDL Cholesterol", "13457-7", "mg/dL", "< 100", optimal_interval="[0,100)", critical=_HIGH_LDL, category="heart"),
        Biomarker("hdl_c", "HDL Cholesterol", "2085-9", "mg/dL", "> OR = 40 mg/dL", sex_ranges={Sex.FEMALE: "> OR = 50 mg/dL"}, category="heart"),
        Biomarker("triglycerides", "Triglycerides", "2571-8", "mg/dL", "< 150", critical=_HIGH_TRIGLYCERIDES, category="heart"),
        Biomarker("apob", "Apolipoprotein B", "1884-6", "mg/dL", "< 90", optimal_interval="(,80)", category="heart"),
        Biomarker("hs_crp", "hs-CRP", "30522-7", "mg/L", "< 1.0", detection_limit=0.2, category="inflammation"),
        Biomarker("glucose", "Glucose", "2345-7", "mg/dL", "65 - 99", critical=_LOW_AND_HIGH_GLUCOSE,
                  critical_bound_texts=("40", "40.01", "<40", "<41", "249.99", "250", "399.99"), category="metabolic", other_categories=("heart", "kidney")),
        Biomarker("hba1c", "Hemoglobin A1c", "4548-4", "%", "< 5.7", critical=_STALE_HBA1C, critical_bound_texts=("9", "12.5"), category="metabolic",
                  other_categories=("heart",)),
        Biomarker("platelets", "Platelet Count", "777-3", "Thousand/uL", "140 - 400", critical=_LOW_PLATELETS,
                  critical_bound_texts=("0", "<5", "19", "20", "<=20"), category="blood"),
        Biomarker("potassium", "Potassium", "2823-3", "mmol/L", "3.5 - 5.3", critical=_LOW_AND_HIGH_POTASSIUM,
                  critical_bound_texts=("2.49", "2.5", "<2.5", "3", "3.01", "6.49"), category="metabolic",
                  other_categories=("kidney",)),
        Biomarker("tsh", "TSH", "3016-3", "mIU/L", "0.40-4.50", category="thyroid"),
        Biomarker("vitamin_d", "Vitamin D, 25-OH", "1989-3", "ng/mL", "30 - 100", optimal_interval="[40,80]", category="nutrients"),
        Biomarker("ferritin", "Ferritin", "2276-4", "ng/mL", "38 - 380", sex_ranges={Sex.FEMALE: "16 - 232"},
                  sex_critical={Sex.MALE: _HIGH_FERRITIN_MALE}, critical_bound_texts=("1000", "1000.01", ">1000"), category="nutrients"),
        Biomarker("alt", "ALT", "1742-6", "U/L", "9 - 46", sex_ranges={Sex.FEMALE: "6 - 29"}, category="liver"),
        Biomarker("creatinine", "Creatinine", "2160-0", "mg/dL", "0.60 - 1.29", sex_ranges={Sex.FEMALE: "0.50 - 0.96"}, category="kidney"),
        Biomarker("testosterone", "Testosterone, Total", "2986-8", "ng/dL", "250 - 1100", sex_ranges={Sex.FEMALE: "2 - 45"}, category="hormones"),
        Biomarker("ana_screen", "ANA Screen", "8061-4", None, "NEGATIVE", category="autoimmunity"),
        Biomarker("anti_ccp", "Cyclic Citrullinated Peptide Ab", "53027-9", "U", "<20", detection_limit=16, category="autoimmunity"),
        # The range scenarios seed "NOT DETECTED", which ends with the tier's word and is shown, and "POSITIVE", which no tier names
        # and no expected answer is, so it is held (unexpected_answer). The catalog accepts "NEGATIVE" for the range's answer, and
        # the bound texts seed it unflagged.
        Biomarker("hcv_rna", "Hepatitis C RNA", "11259-9", None, "NOT DETECTED", critical=_ONE_WORD,
                  critical_bound_texts=("DETECTED", "Detected", "NOT  DETECTED", "NEGATIVE"), accepted_answers=("NEGATIVE",), category="infection"),
        # The range's answer with a space, or nothing, where it prints a hyphen.
        Biomarker("hiv_screen", "HIV Ag/Ab Screen", "56888-1", None, "NON-REACTIVE", critical=_THREE_WORDS,
                  critical_bound_texts=("REACTIVE", "REPEATEDLY REACTIVE", "Repeatedly Reactive", "REPEATEDLY  REACTIVE", "EQUIVOCAL"),
                  accepted_answers=("NON REACTIVE", "NONREACTIVE"), category="infection"),
        Biomarker("urine_wbc", "WBC, Urine", "5821-4", "/HPF", "<= 5", category="urinalysis"),
        # Before this entry, no result text had a space, so a page that cut text at the first
        # space ("NONE SEEN" shown as "NONE") passed every suite.
        Biomarker("urine_bacteria", "Bacteria, Urine", "25145-4", None, "NONE SEEN", category="urinalysis"),
        Biomarker("eosinophils_pct", "Eosinophils %", "713-8", "%", "", category="blood"),
    )
}


def get(key: str) -> Biomarker:
    try:
        return CATALOG[key]
    except KeyError:
        raise KeyError(f"unknown biomarker {key!r}; known: {', '.join(sorted(CATALOG))}") from None
