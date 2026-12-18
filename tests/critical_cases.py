"""Critical placements typed by hand, in three tables. The app's tier reading
(tests/api/test_critical_tiers.py), the answer key's (tests/oracles/test_critical.py) and the app
end to end (tests/api/test_escalation.py) each run every row. `placed` is (priority, cause), or
None when the member sees the text at once.

The app and the answer key are compared with each other everywhere else, and that comparison
passes when both read the rule wrongly in the same way. Both once read "<0.10" as reaching below
zero, so both showed it against a tier "[0,1)". Only a row typed with the outcome a clinician
expects fails then, which is why these tables exist.

MISSED_ALERT_CASES: inputs that could leave a critical value with no alert, against the catalog's
tiers. The codes are the catalog's synthetic lab codes for glucose (97339417), triglycerides
(92880875) and HDL cholesterol (96845048, untiered); glucose's and triglycerides' tiers are written
in mg/dL. The answers in words are against hepatitis C RNA (95386314: tier "DETECTED", range "NOT
DETECTED", accepted answer "NEGATIVE"), the HIV screen (95692119: tiers "REACTIVE", "REPEATEDLY
REACTIVE", "POSITIVE", range "NON-REACTIVE", accepted answers "NON REACTIVE" and "NONREACTIVE") and
the ANA screen (99048934: no critical object), each with no unit, as the catalog has none for them.

WORD_ANSWER_CASES: answers in words against the same three biomarkers that the missed-alert table
does not have, for a member of either sex: spellings a lab system prints for the normal answer,
no-result codes, and answers no tier names, which wait at the biomarker's own priority.

TIER_BOUND_CASES: a text against tiers typed in the row, for bounds the catalog does not state.
Through the feed the row's tiers stand as a fixture on TSH, which the catalog leaves untiered.

SEEDED_CASES: every finished result the generator seeds for a biomarker whose critical object is
in CATALOG_CRITICAL below, apart from LDL cholesterol and triglycerides, each against the critical
object on the member's own details row. tests/generator/test_critical_seeds.py fails when a seeded
result of those biomarkers has no row here, or a row has no seeded result.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from contracts.member_app import Critical

GLUCOSE_CODE = "97339417"
TRIGLYCERIDES_CODE = "92880875"
# An answer no word tier names, against hepatitis C RNA or the HIV screen. Both list their words at priority 2 only, so the
# answer waits no longer than any of those words would.
UNEXPECTED = (2, "unexpected_answer")


@dataclass(frozen=True)
class Case:
    why: str
    text: str
    placed: Optional[tuple[int, str]]
    code: str = GLUCOSE_CODE
    name: str = "Glucose"
    unit: Optional[str] = "mg/dL"


def hcv_rna(why: str, text: str, placed: Optional[tuple[int, str]]) -> Case:
    return Case(why, text, placed, "95386314", "Hepatitis C RNA", None)


def hiv_screen(why: str, text: str, placed: Optional[tuple[int, str]]) -> Case:
    return Case(why, text, placed, "95692119", "HIV Ag/Ab Screen", None)


def ana_screen(why: str, text: str, placed: Optional[tuple[int, str]]) -> Case:
    return Case(why, text, placed, "99048934", "ANA Screen", None)


MISSED_ALERT_CASES: tuple[Case, ...] = (
    Case("censored above the priority 1 cutoff", ">512", (1, "critical")),
    Case("censored with a space", "> 500", (1, "critical")),
    Case("censored at the cutoff, inclusive", ">=400", (1, "critical")),
    Case("a count the lab stopped at", "500+", (1, "critical")),
    Case("Quest's inclusive form above the high side", "> OR = 400", (1, "critical")),
    Case("Quest's inclusive form on the low side", "< OR = 40", (1, "critical")),
    Case("inclusive form that may be 40.5", "< OR = 41", None),
    Case("\"or equal\" said twice is a garbled sign: held for a person, where \"<=41\" would be shown", "<= OR = 41", (1, "unreadable")),
    Case("garbled the same way between the tiers, where \">=100\" is shown", ">= OR = 100", (1, "unreadable")),
    Case("garbled the same way inside priority 1: held as unreadable, not as critical", ">= OR = 400", (1, "unreadable")),
    Case("censored triglycerides", ">1000", (1, "critical"), TRIGLYCERIDES_CODE, "Triglycerides"),
    Case("censored across both tiers takes priority 1", ">297", (1, "critical")),
    Case("censored partly below every tier", ">200", None),
    Case("the priority 1 cutoff", "400", (1, "critical")),
    Case("just under the priority 1 cutoff", "399.99", (2, "critical")),
    Case("the priority 2 cutoff", "250", (2, "critical")),
    Case("the priority 2 cutoff with a decimal", "250.0", (2, "critical")),
    Case("just under the priority 2 cutoff", "249.99", None),
    Case("triglycerides at the priority 1 cutoff", "500", (1, "critical"), TRIGLYCERIDES_CODE, "Triglycerides"),
    Case("triglycerides just under it", "499.99", (2, "critical"), TRIGLYCERIDES_CODE, "Triglycerides"),
    Case("triglycerides at the priority 2 cutoff", "300", (2, "critical"), TRIGLYCERIDES_CODE, "Triglycerides"),
    Case("exponent form", "4.0e2", (1, "critical")),
    Case("a plus sign", "+450", (1, "critical")),
    Case("spaces around", " 450 ", (1, "critical")),
    Case("a trailing space", "450 ", (1, "critical")),
    Case("the lab's high mark", "450 H", (1, "critical")),
    Case("a mark with no space", "450H", (1, "unreadable")),
    Case("a thousands comma", "1,437", (1, "unreadable")),
    Case("a thousands space", "1 437", (1, "unreadable")),
    Case("a unit inside the text", "450 mg/dL", (1, "unreadable")),
    Case("a word that says high", "HIGH", (1, "unreadable")),
    Case("a word that says critical", "CRITICAL", (1, "unreadable")),
    Case("a word where a number belongs", "NEGATIVE", (1, "unreadable")),
    # A negative concentration is a corrupt value, not a low one.
    Case("a negative number", "-500", (1, "unreadable")),
    Case("a negative number below one", "-0.5", (1, "unreadable")),
    Case("censored below a negative number", "<-5", (1, "unreadable")),
    Case("censored above a negative number", ">-5", (1, "unreadable")),
    Case("censored below zero allows no concentration at all", "<0", (1, "unreadable")),
    Case("at most zero allows zero alone, which the low side of priority 1 includes", "<=0", (1, "critical")),
    Case("zero written with a minus sign is zero, in the low side of priority 1", "-0", (1, "critical")),
    Case("infinity", "inf", (1, "unreadable")),
    Case("not a number", "nan", (1, "unreadable")),
    Case("a number larger than any lab reports", "1e400", (1, "unreadable")),
    Case("a code that says there is no result", "TNP", None),
    Case("low glucose, inside the low side of priority 1", "20", (1, "critical")),
    Case("low glucose with a decimal", "25.0", (1, "critical")),
    Case("censored low glucose: zero up to 20 is all inside the low side", "<20", (1, "critical")),
    Case("censored below a value above the low cutoff: 40 up to 60 is in no tier", "<60", None),
    Case("another unit: 25 mmol/L is 450 mg/dL", "25", (1, "other_unit"), unit="mmol/L"),
    Case("a unit in other letter case", "450", (1, "other_unit"), unit="mg/dl"),
    Case("no unit", "95.5", (1, "other_unit"), unit=None),
    Case("the unit with spaces around", "450", (1, "critical"), unit=" mg/dL "),
    Case("a code the tiers do not know, under a tiered name", "612", (1, "unknown_code"), code="483"),
    Case("the code with a leading space", "612", (1, "critical"), code=" 97339417"),
    Case("the name in capitals under the right code", "612", (1, "critical"), name="GLUCOSE"),
    Case("an unknown code under an untiered name", "612", None, code="483", name="TSH"),
    Case("an unknown code under a name whose list sits beside a flag that is off", "12.5", None, code="483", name="Hemoglobin A1c", unit="%"),
    Case("an untiered catalog code under an unknown name", "612", None, code="96845048", name="HDL, Serum"),
    # A code and a name the catalog does not list could be a tiered biomarker the lab renamed.
    Case("an unknown code under a name the catalog does not list", "612", (1, "unknown_code"), code="483", name="Glucose, Serum"),
    Case("a code with a digit dropped under an abbreviated name", "612", (1, "unknown_code"), code="9733941", name="Glu"),
    Case("the same unknown code and name with a normal value", "95.5", (1, "unknown_code"), code="483", name="Glucose, Serum"),
    Case("the tiered name with extra spaces and capitals under an unknown code", "95.5", (1, "unknown_code"), code="483", name="  GLUCOSE  "),
    Case("a tiered name under an untiered catalog code", "612", (1, "unknown_code"), code="96845048", name="glucose"),
    # The stated limit in docs/critical-values.md: glucose under another catalog biomarker's code or name cannot be told from it.
    Case("an untiered catalog code under an abbreviated tiered name", "612", None, code="96845048", name="Glu"),
    Case("an unknown code under an untiered catalog name", "612", None, code="483", name="HDL Cholesterol"),
    # A word tier: its words are critical, the range's own answer and a no-result code are shown, and every other answer is withheld.
    hcv_rna("hepatitis C RNA, the tier's word", "DETECTED", (2, "critical")),
    hcv_rna("hepatitis C RNA, the tier's word in other case and spacing", "  detected ", (2, "critical")),
    hcv_rna("hepatitis C RNA, the range's answer", "NOT DETECTED", None),
    hcv_rna("hepatitis C RNA, the range's answer in other case and spacing", "Not  Detected", None),
    hcv_rna("hepatitis C RNA, a code that says there is no result", "TNP", None),
    hcv_rna("hepatitis C RNA, another no-result code with a period", "See note.", None),
    hcv_rna("hepatitis C RNA, the tier's word with a period", "DETECTED.", UNEXPECTED),
    hcv_rna("hepatitis C RNA, the range's answer with a closing period", "NOT DETECTED.", None),
    hcv_rna("hepatitis C RNA, POSITIVE, which the tier does not list", "POSITIVE", UNEXPECTED),
    hcv_rna("hepatitis C RNA, NEGATIVE, an answer the catalog accepts for the range's", "NEGATIVE", None),
    hcv_rna("hepatitis C RNA, INDETERMINATE", "INDETERMINATE", UNEXPECTED),
    hcv_rna("hepatitis C RNA, an answer of spaces", "   ", UNEXPECTED),
    hiv_screen("HIV screen, the second of three words in other case and spacing", "Repeatedly  Reactive", (2, "critical")),
    hiv_screen("HIV screen, the range's answer", "NON-REACTIVE", None),
    hiv_screen("HIV screen, the range's answer in lower case", "non-reactive", None),
    hiv_screen("HIV screen, a no-result code", "INVALID", None),
    hiv_screen("HIV screen, the range's answer without its hyphen, which the catalog accepts", "NONREACTIVE", None),
    hiv_screen("HIV screen, WEAKLY REACTIVE, which only contains a tier's word", "WEAKLY REACTIVE", UNEXPECTED),
    hiv_screen("HIV screen, a tier's word with a period", "REACTIVE.", UNEXPECTED),
    hiv_screen("HIV screen, EQUIVOCAL", "EQUIVOCAL", UNEXPECTED),
    hiv_screen("HIV screen, INDETERMINATE", "INDETERMINATE", UNEXPECTED),
    ana_screen("ANA screen has no critical object, so any answer is shown", "INDETERMINATE", None),
)

WORD_ANSWER_CASES: tuple[Case, ...] = (
    hcv_rna("hepatitis C RNA, the range's answer in title case", "Not Detected", None),
    hcv_rna("hepatitis C RNA, the range's answer in lower case", "not detected", None),
    hcv_rna("hepatitis C RNA, the range's answer with a tab and spaces around", " NOT\tDETECTED ", None),
    hcv_rna("hepatitis C RNA, the range's answer with two closing periods", "NOT DETECTED..", UNEXPECTED),
    hcv_rna("hepatitis C RNA, the range's answer hyphenated, which the catalog does not accept", "Not-Detected", UNEXPECTED),
    hcv_rna("hepatitis C RNA, UNDETECTED, which the catalog does not accept", "UNDETECTED", UNEXPECTED),
    hcv_rna("hepatitis C RNA, an accepted answer with a closing period", "NEGATIVE.", None),
    hcv_rna("hepatitis C RNA, a no-result code written out", "Test Not Performed", None),
    hcv_rna("hepatitis C RNA, a no-result code with a period", "QNS.", None),
    hcv_rna("hepatitis C RNA, a no-result code in title case", "See Note", None),
    hcv_rna("hepatitis C RNA, a rejected specimen", "Specimen Rejected", None),
    hcv_rna("hepatitis C RNA, another biomarker's tier word", "REACTIVE", UNEXPECTED),
    hcv_rna("hepatitis C RNA, a censored viral load", "<15", UNEXPECTED),
    hcv_rna("hepatitis C RNA, the tier's word beside a viral load", "DETECTED <15", UNEXPECTED),
    hcv_rna("hepatitis C RNA, the tier's word in title case with a period", "Detected.", UNEXPECTED),
    hcv_rna("hepatitis C RNA, a viral load beside the range's answer", "<15 NOT DETECTED", UNEXPECTED),
    hiv_screen("HIV screen, the range's answer with a space for its hyphen, which the catalog accepts", "Non Reactive", None),
    hiv_screen("HIV screen, an accepted answer with a closing period", "NON REACTIVE.", None),
    hiv_screen("HIV screen, NEGATIVE, which the catalog does not accept here", "NEGATIVE", UNEXPECTED),
    hiv_screen("HIV screen, a tier's word in title case", "Reactive", (2, "critical")),
    hiv_screen("HIV screen, another biomarker's tier word", "DETECTED", UNEXPECTED),
    hiv_screen("HIV screen, another biomarker's range answer", "NOT DETECTED", UNEXPECTED),
    hiv_screen("HIV screen, NO RESULT, which the no-result reader does not know", "NO RESULT", UNEXPECTED),
    hiv_screen("HIV screen, a number", "0.12", UNEXPECTED),
    hiv_screen("HIV screen, a cancelled test", "CANCELLED", None),
    hiv_screen("HIV screen, a pending answer in lower case", "pending", None),
    hiv_screen("HIV screen, a no-result code written out with a period", "Test not performed.", None),
    ana_screen("ANA screen has no critical object, so a positive answer is shown", "POSITIVE", None),
)


@dataclass(frozen=True)
class TierCase:
    """One text against the tiers typed beside it. The result and the tiers are in one unit."""

    why: str
    text: str
    priority1: tuple[str, ...]
    placed: Optional[tuple[int, str]]
    priority2: tuple[str, ...] = ()

    @property
    def critical(self) -> Critical:
        """The row's tiers as the details payload states them: a tier with no entries is off, with null for its list."""
        return Critical(id="fixture", sexSpecificId="fixture", isPriority1=True, priority1Range=list(self.priority1),
                        isPriority2=bool(self.priority2), priority2Range=list(self.priority2) or None)


ZERO_TO_ONE = ("[0,1)",)
ABOVE_ZERO_TO_ONE = ("(0,1)",)
FROM_MINUS_FIVE = ("[-5,1)",)
LOW_HALF, HIGH_HALF = ("[0,0.05)",), ("[0.05,1)",)
# Glucose's tiers as the catalog states them, typed here so the span rows below read on their own.
GLUCOSE_PRIORITY_1, GLUCOSE_PRIORITY_2 = ("[,40]", "[400,]"), ("[250,400)",)

TIER_BOUND_CASES: tuple[TierCase, ...] = (
    # No concentration is below zero, so "<0.10" allows zero up to 0.10 and nothing else.
    TierCase("below the detection limit, all of it in a tier that starts at zero", "<0.10", ZERO_TO_ONE, (1, "critical")),
    TierCase("censored below the tier's open end: zero up to 1 is the whole tier", "<1", ZERO_TO_ONE, (1, "critical")),
    TierCase("at most a value inside the tier", "<=0.5", ZERO_TO_ONE, (1, "critical")),
    TierCase("at most the tier's open end: 1 itself is outside", "<=1", ZERO_TO_ONE, None),
    TierCase("Quest's inclusive form at the tier's open end: 1 itself is outside", "< OR = 1", ZERO_TO_ONE, None),
    TierCase("censored below a value above the tier", "<1.5", ZERO_TO_ONE, None),
    TierCase("plain zero in a tier that starts at zero", "0", ZERO_TO_ONE, (1, "critical")),
    TierCase("at most zero allows zero alone, which the tier includes", "<=0", ZERO_TO_ONE, (1, "critical")),
    TierCase("censored below zero allows no concentration at all", "<0", ZERO_TO_ONE, (1, "unreadable")),
    TierCase("censored below zero written with a decimal", "<0.0", ZERO_TO_ONE, (1, "unreadable")),
    # A tier open at zero leaves zero out, and a value below the detection limit may be zero.
    TierCase("below the detection limit against a tier that leaves zero out", "<0.10", ABOVE_ZERO_TO_ONE, None),
    TierCase("at most zero against a tier that leaves zero out", "<=0", ABOVE_ZERO_TO_ONE, None),
    TierCase("plain zero against a tier that leaves zero out", "0", ABOVE_ZERO_TO_ONE, None),
    TierCase("a plain value above zero in the tier that leaves zero out", "0.05", ABOVE_ZERO_TO_ONE, (1, "critical")),
    TierCase("censored below 0.10 against a tier that starts at 0.05: zero to 0.05 is outside", "<0.10", HIGH_HALF, None),
    TierCase("censored above zero in a tier that leaves zero out", ">0", ("(0,]",), (1, "critical")),
    TierCase("at least zero against a tier that leaves zero out", ">=0", ("(0,]",), None),
    # A tier with no lower end ("[,0.1)") covers everything below its upper end.
    TierCase("censored below the open end of a tier with no lower end", "<0.10", ("[,0.1)",), (1, "critical")),
    TierCase("at most the open end of a tier with no lower end: 0.1 itself is outside", "<=0.1", ("[,0.1)",), None),
    TierCase("below the detection limit, far under a low tier's cutoff", "<0.10", ("[,120]",), (1, "critical")),
    TierCase("at most the closed end of a low tier", "<=120", ("[,120]",), (1, "critical")),
    TierCase("censored below a value over the low tier's cutoff", "<121", ("[,120]",), None),
    # Censored above, at a tier's lower end.
    TierCase("censored above a tier's closed lower end", ">2000", ("[2000,]",), (1, "critical")),
    TierCase("censored above a tier's open lower end", ">2000", ("(2000,]",), (1, "critical")),
    TierCase("at least a tier's open lower end: 2000 itself is outside", ">=2000", ("(2000,]",), None),
    TierCase("Quest's inclusive form at a tier's open lower end: 2000 itself is outside", "> OR = 2000", ("(2000,]",), None),
    TierCase("at least a tier's closed lower end", ">=2000", ("[2000,]",), (1, "critical")),
    # A tier that starts below zero: the placement still takes the quantity for a concentration.
    TierCase("below the detection limit against a tier that starts below zero", "<0.10", FROM_MINUS_FIVE, (1, "critical")),
    TierCase("a negative number is corrupt even inside a tier that starts below zero", "-3", FROM_MINUS_FIVE, (1, "unreadable")),
    TierCase("censored below a negative number inside such a tier", "<-1", FROM_MINUS_FIVE, (1, "unreadable")),
    # Two tiers that meet above zero: the most urgent tier the allowed values reach.
    TierCase("zero to 0.10 across both tiers takes priority 1", "<0.10", LOW_HALF, (1, "critical"), HIGH_HALF),
    TierCase("zero to 0.10 reaches the priority 1 tier above the priority 2 tier", "<0.10", HIGH_HALF, (1, "critical"), LOW_HALF),
    TierCase("zero to 0.05 stays in the priority 2 tier", "<0.05", HIGH_HALF, (2, "critical"), LOW_HALF),
    TierCase("at most 0.05 touches the priority 1 tier at its closed end", "<=0.05", HIGH_HALF, (1, "critical"), LOW_HALF),
    # A span of counts reports every count in it, so it is held at the most urgent tier any count reaches. Until
    # 2026-12-13 both sides read it as one unknown value and showed "35-60", whose counts 35 to 40 are priority 1.
    TierCase("a span wholly between the tiers", "100-200", GLUCOSE_PRIORITY_1, None, GLUCOSE_PRIORITY_2),
    TierCase("a span one count over the low side's closed end", "41 - 60", GLUCOSE_PRIORITY_1, None, GLUCOSE_PRIORITY_2),
    TierCase("a span reaching into the low side of priority 1", "35-60", GLUCOSE_PRIORITY_1, (1, "critical"), GLUCOSE_PRIORITY_2),
    TierCase("a span touching the low side's closed end", "40-60", GLUCOSE_PRIORITY_1, (1, "critical"), GLUCOSE_PRIORITY_2),
    TierCase("a span touching priority 2's closed start", "200 - 250", GLUCOSE_PRIORITY_1, (2, "critical"), GLUCOSE_PRIORITY_2),
    TierCase("a span stopping under priority 2's closed start", "200-249.9", GLUCOSE_PRIORITY_1, None, GLUCOSE_PRIORITY_2),
    TierCase("a span wholly inside priority 2", "260-300", GLUCOSE_PRIORITY_1, (2, "critical"), GLUCOSE_PRIORITY_2),
    TierCase("a span across priority 2 into the high side of priority 1", "300-450", GLUCOSE_PRIORITY_1, (1, "critical"), GLUCOSE_PRIORITY_2),
    TierCase("a span from under the tiers across both into priority 1", "200-400", GLUCOSE_PRIORITY_1, (1, "critical"), GLUCOSE_PRIORITY_2),
    TierCase("a span reaching both sides of priority 1", "30-450", GLUCOSE_PRIORITY_1, (1, "critical"), GLUCOSE_PRIORITY_2),
    TierCase("a span with equal ends inside priority 1", "35-35", GLUCOSE_PRIORITY_1, (1, "critical"), GLUCOSE_PRIORITY_2),
    TierCase("a span with its ends out of order", "60-35", GLUCOSE_PRIORITY_1, (1, "unreadable"), GLUCOSE_PRIORITY_2),
    TierCase("a span touching a tier's open lower end", "1500-2000", ("(2000,]",), None),
    TierCase("a span one count past a tier's open lower end", "1500-2001", ("(2000,]",), (1, "critical")),
    TierCase("a span from zero against a tier that leaves zero out", "0-0", ABOVE_ZERO_TO_ONE, None),
    TierCase("a span from zero into a tier that leaves zero out", "0-0.5", ABOVE_ZERO_TO_ONE, (1, "critical")),
    # Every span row above has an end inside the tier that places it, or is placed in no tier, or is unreadable (60-35).
    # These two have neither end in the tier that places them:
    # a reader that places a span by its two ends shows the first and holds the second at priority 2.
    TierCase("a span whose ends lie in no tier, across a priority 2 band", "200-350", ("[500,]",), (2, "critical"), ("[250,300]",)),
    TierCase("a span whose ends lie in priority 2, across a priority 1 band", "260-320", ("[280,300]",), (1, "critical"), ("[250,280)", "(300,350]")),
)


def _stated(is_priority1: bool, priority1: Optional[list[str]], is_priority2: bool, priority2: Optional[list[str]]) -> Critical:
    """A critical object as the details payload states one: each flag with the list beside it, null included."""
    return Critical(id="typed", sexSpecificId="typed", isPriority1=is_priority1, priority1Range=priority1, isPriority2=is_priority2, priority2Range=priority2)


GLUCOSE_TIERS = _stated(True, ["[,40]", "[400,]"], True, ["[250,400)"])
LDL_TIERS = _stated(True, ["[190,]"], True, ["[160,190)"])
TRIGLYCERIDES_TIERS = _stated(True, ["[500,]"], True, ["[300,500)"])
POTASSIUM_TIERS = _stated(True, ["[,2.5)", "[6.5,]"], True, ["[2.5,3]"])
PLATELETS_TIERS = _stated(False, None, True, ["[0,20)"])
HBA1C_TIERS = _stated(False, None, False, ["[9,]"])
FERRITIN_MALE_TIERS = _stated(False, None, True, ["(1000,]"])
HCV_RNA_TIERS = _stated(False, None, True, ["DETECTED"])
HIV_SCREEN_TIERS = _stated(False, None, True, ["REACTIVE", "REPEATEDLY REACTIVE", "POSITIVE"])

# Every critical object the catalog states, by biomarker key and details-row sex. A row not listed has none.
CATALOG_CRITICAL: dict[tuple[str, str], Critical] = {
    ("glucose", "All"): GLUCOSE_TIERS,
    ("ldl_c", "All"): LDL_TIERS,
    ("triglycerides", "All"): TRIGLYCERIDES_TIERS,
    ("potassium", "All"): POTASSIUM_TIERS,
    ("platelets", "All"): PLATELETS_TIERS,
    ("hba1c", "All"): HBA1C_TIERS,
    ("ferritin", "Male"): FERRITIN_MALE_TIERS,
    ("hcv_rna", "All"): HCV_RNA_TIERS,
    ("hiv_screen", "All"): HIV_SCREEN_TIERS,
}

MALE, FEMALE = ("Male",), ("Female",)
EITHER_SEX = ("Male", "Female")
P1, P2 = (1, "critical"), (2, "critical")
NO_UNIT = (1, "other_unit")


@dataclass(frozen=True)
class SeededCase:
    """One seeded result, against the critical object on the details row of a member of each sex in `sexes`."""

    biomarker: str  # the catalog key
    sexes: tuple[str, ...]
    critical: Optional[Critical]  # None when that row carries no critical object
    text: str
    unit: Optional[str]
    placed: Optional[tuple[int, str]]
    why: str


SEEDED_CASES: tuple[SeededCase, ...] = (
    # Glucose: priority 1 has a low side "[,40]" and a high side "[400,]"; priority 2 is "[250,400)".
    SeededCase("glucose", EITHER_SEX, GLUCOSE_TIERS, "40", "mg/dL", P1, "the closed end of the low side"),
    SeededCase("glucose", EITHER_SEX, GLUCOSE_TIERS, "40.01", "mg/dL", None, "just above the low side"),
    SeededCase("glucose", EITHER_SEX, GLUCOSE_TIERS, "<40", "mg/dL", P1, "zero up to 40 is all inside the low side"),
    SeededCase("glucose", EITHER_SEX, GLUCOSE_TIERS, "<41", "mg/dL", None, "40 up to 41 is in no tier"),
    SeededCase("glucose", EITHER_SEX, GLUCOSE_TIERS, "63.7", "mg/dL", None, "below the reference range and above the low side"),
    SeededCase("glucose", EITHER_SEX, GLUCOSE_TIERS, "<66.3", "mg/dL", None, "40 up to 66.3 is in no tier"),
    SeededCase("glucose", EITHER_SEX, GLUCOSE_TIERS, "65", "mg/dL", None, "the low end of the reference range"),
    SeededCase("glucose", EITHER_SEX, GLUCOSE_TIERS, "82", "mg/dL", None, "in the reference range"),
    SeededCase("glucose", EITHER_SEX, GLUCOSE_TIERS, "82.00", "mg/dL", None, "in the reference range, with trailing zeros"),
    SeededCase("glucose", EITHER_SEX, GLUCOSE_TIERS, "82", None, NO_UNIT, "no unit: the scale is unknown"),
    SeededCase("glucose", EITHER_SEX, GLUCOSE_TIERS, "99", "mg/dL", None, "the high end of the reference range"),
    SeededCase("glucose", EITHER_SEX, GLUCOSE_TIERS, ">97.02", "mg/dL", None, "97.02 up to 250 is in no tier"),
    SeededCase("glucose", EITHER_SEX, GLUCOSE_TIERS, "100.98", "mg/dL", None, "above the reference range and below priority 2"),
    SeededCase("glucose", EITHER_SEX, GLUCOSE_TIERS, "249.99", "mg/dL", None, "just under priority 2"),
    SeededCase("glucose", EITHER_SEX, GLUCOSE_TIERS, "250", "mg/dL", P2, "the closed start of priority 2"),
    SeededCase("glucose", EITHER_SEX, GLUCOSE_TIERS, ">297", "mg/dL", P1, "every value above 297 is in a tier, and some reach the high side of priority 1"),
    SeededCase("glucose", EITHER_SEX, GLUCOSE_TIERS, "399.99", "mg/dL", P2, "just under the open end of priority 2"),
    SeededCase("glucose", EITHER_SEX, GLUCOSE_TIERS, "400", "mg/dL", P1, "the closed start of the high side"),
    # Potassium: priority 1 is "[,2.5)" with "[6.5,]"; priority 2 is "[2.5,3]", closed at both ends.
    SeededCase("potassium", EITHER_SEX, POTASSIUM_TIERS, "2.49", "mmol/L", P1, "inside the low side"),
    SeededCase("potassium", EITHER_SEX, POTASSIUM_TIERS, "<2.5", "mmol/L", P1, "zero up to 2.5, without 2.5, is the low side"),
    SeededCase("potassium", EITHER_SEX, POTASSIUM_TIERS, "2.5", "mmol/L", P2, "the low side is open at 2.5, and priority 2 starts there"),
    SeededCase("potassium", EITHER_SEX, POTASSIUM_TIERS, "3", "mmol/L", P2, "the closed end of priority 2"),
    SeededCase("potassium", EITHER_SEX, POTASSIUM_TIERS, "3.01", "mmol/L", None, "just above priority 2"),
    SeededCase("potassium", EITHER_SEX, POTASSIUM_TIERS, "3.43", "mmol/L", None, "below the reference range and above priority 2"),
    SeededCase("potassium", EITHER_SEX, POTASSIUM_TIERS, "<3.57", "mmol/L", None, "3 up to 3.57 is in no tier"),
    SeededCase("potassium", EITHER_SEX, POTASSIUM_TIERS, "3.5", "mmol/L", None, "the low end of the reference range"),
    SeededCase("potassium", EITHER_SEX, POTASSIUM_TIERS, "4.4", "mmol/L", None, "in the reference range"),
    SeededCase("potassium", EITHER_SEX, POTASSIUM_TIERS, "4.40", "mmol/L", None, "in the reference range, with a trailing zero"),
    SeededCase("potassium", EITHER_SEX, POTASSIUM_TIERS, "4.4", None, NO_UNIT, "no unit: the scale is unknown"),
    SeededCase("potassium", EITHER_SEX, POTASSIUM_TIERS, ">5.19", "mmol/L", None, "5.19 up to 6.5 is in no tier"),
    SeededCase("potassium", EITHER_SEX, POTASSIUM_TIERS, "5.3", "mmol/L", None, "the high end of the reference range"),
    SeededCase("potassium", EITHER_SEX, POTASSIUM_TIERS, "5.41", "mmol/L", None, "above the reference range and below the high side"),
    SeededCase("potassium", EITHER_SEX, POTASSIUM_TIERS, "6.49", "mmol/L", None, "just under the high side"),
    SeededCase("potassium", EITHER_SEX, POTASSIUM_TIERS, "6.5", "mmol/L", P1, "the closed start of the high side"),
    SeededCase("potassium", EITHER_SEX, POTASSIUM_TIERS, ">15.9", "mmol/L", P1, "every value above 15.9 is in the high side"),
    # Platelets: priority 1 is off; priority 2 is "[0,20)", which starts at zero.
    SeededCase("platelets", EITHER_SEX, PLATELETS_TIERS, "0", "Thousand/uL", P2, "zero is the closed start of the tier"),
    SeededCase("platelets", EITHER_SEX, PLATELETS_TIERS, "<5", "Thousand/uL", P2, "below the detection limit: zero up to 5 is all inside"),
    SeededCase("platelets", EITHER_SEX, PLATELETS_TIERS, "19", "Thousand/uL", P2, "just under the open end"),
    SeededCase("platelets", EITHER_SEX, PLATELETS_TIERS, "20", "Thousand/uL", None, "the open end itself"),
    SeededCase("platelets", EITHER_SEX, PLATELETS_TIERS, "<=20", "Thousand/uL", None, "may be 20, which the tier leaves out"),
    SeededCase("platelets", EITHER_SEX, PLATELETS_TIERS, "137.2", "Thousand/uL", None, "below the reference range and above the tier"),
    SeededCase("platelets", EITHER_SEX, PLATELETS_TIERS, "<142.8", "Thousand/uL", None, "20 up to 142.8 is in no tier"),
    SeededCase("platelets", EITHER_SEX, PLATELETS_TIERS, "140", "Thousand/uL", None, "the low end of the reference range"),
    SeededCase("platelets", EITHER_SEX, PLATELETS_TIERS, "270", "Thousand/uL", None, "in the reference range"),
    SeededCase("platelets", EITHER_SEX, PLATELETS_TIERS, "270.00", "Thousand/uL", None, "in the reference range, with trailing zeros"),
    SeededCase("platelets", EITHER_SEX, PLATELETS_TIERS, "270", None, NO_UNIT, "no unit: the scale is unknown"),
    SeededCase("platelets", EITHER_SEX, PLATELETS_TIERS, ">392", "Thousand/uL", None, "no tier on the high side"),
    SeededCase("platelets", EITHER_SEX, PLATELETS_TIERS, "400", "Thousand/uL", None, "the high end of the reference range"),
    SeededCase("platelets", EITHER_SEX, PLATELETS_TIERS, "408", "Thousand/uL", None, "above the reference range; no tier on the high side"),
    SeededCase("platelets", EITHER_SEX, PLATELETS_TIERS, ">1200", "Thousand/uL", None, "no tier on the high side"),
    # Hemoglobin A1c: both flags are off, and the priority 2 list "[9,]" is still there. Nothing is critical.
    SeededCase("hba1c", EITHER_SEX, HBA1C_TIERS, "4.56", "%", None, "in the reference range"),
    SeededCase("hba1c", EITHER_SEX, HBA1C_TIERS, "4.60", "%", None, "in the reference range, with a trailing zero"),
    SeededCase("hba1c", EITHER_SEX, HBA1C_TIERS, "4.56", None, None, "no unit, and no tier is on, so there is no scale to doubt"),
    SeededCase("hba1c", EITHER_SEX, HBA1C_TIERS, "<5.7", "%", None, "under the reference cutoff"),
    SeededCase("hba1c", EITHER_SEX, HBA1C_TIERS, ">5.59", "%", None, "no tier is on"),
    SeededCase("hba1c", EITHER_SEX, HBA1C_TIERS, "5.7", "%", None, "the reference cutoff"),
    SeededCase("hba1c", EITHER_SEX, HBA1C_TIERS, "5.81", "%", None, "above the reference range"),
    SeededCase("hba1c", EITHER_SEX, HBA1C_TIERS, "9", "%", None, "the start of the list beside the flag that is off"),
    SeededCase("hba1c", EITHER_SEX, HBA1C_TIERS, "12.5", "%", None, "inside the list beside the flag that is off"),
    SeededCase("hba1c", EITHER_SEX, HBA1C_TIERS, ">17.1", "%", None, "every value is inside the list beside the flag that is off"),
    # Ferritin: the Male row has priority 2 "(1000,]", open at 1000. The Female row has no critical object.
    SeededCase("ferritin", MALE, FERRITIN_MALE_TIERS, "37.24", "ng/mL", None, "below the reference range; no tier on the low side"),
    SeededCase("ferritin", MALE, FERRITIN_MALE_TIERS, "<38.76", "ng/mL", None, "no tier on the low side"),
    SeededCase("ferritin", MALE, FERRITIN_MALE_TIERS, "38", "ng/mL", None, "the low end of the reference range"),
    SeededCase("ferritin", MALE, FERRITIN_MALE_TIERS, "209", "ng/mL", None, "in the reference range"),
    SeededCase("ferritin", MALE, FERRITIN_MALE_TIERS, "209.00", "ng/mL", None, "in the reference range, with trailing zeros"),
    SeededCase("ferritin", MALE, FERRITIN_MALE_TIERS, "209", None, NO_UNIT, "no unit: the scale is unknown"),
    SeededCase("ferritin", MALE, FERRITIN_MALE_TIERS, ">372.4", "ng/mL", None, "372.4 up to 1000 is in no tier"),
    SeededCase("ferritin", MALE, FERRITIN_MALE_TIERS, "380", "ng/mL", None, "the high end of the reference range"),
    SeededCase("ferritin", MALE, FERRITIN_MALE_TIERS, "387.6", "ng/mL", None, "above the reference range and below the tier"),
    SeededCase("ferritin", MALE, FERRITIN_MALE_TIERS, "1000", "ng/mL", None, "the tier is open at 1000"),
    SeededCase("ferritin", MALE, FERRITIN_MALE_TIERS, "1000.01", "ng/mL", P2, "just inside the open end"),
    SeededCase("ferritin", MALE, FERRITIN_MALE_TIERS, ">1000", "ng/mL", P2, "every value above 1000 is in the tier"),
    SeededCase("ferritin", MALE, FERRITIN_MALE_TIERS, ">1140", "ng/mL", P2, "every value above 1140 is in the tier"),
    SeededCase("ferritin", FEMALE, None, "15.68", "ng/mL", None, "below the reference range; the Female row has no critical object"),
    SeededCase("ferritin", FEMALE, None, "<16.32", "ng/mL", None, "the Female row has no critical object"),
    SeededCase("ferritin", FEMALE, None, "16", "ng/mL", None, "the low end of the reference range"),
    SeededCase("ferritin", FEMALE, None, "124", "ng/mL", None, "in the reference range"),
    SeededCase("ferritin", FEMALE, None, "124.00", "ng/mL", None, "in the reference range, with trailing zeros"),
    SeededCase("ferritin", FEMALE, None, "124", None, None, "no unit, and the Female row has no tier, so there is no scale to doubt"),
    SeededCase("ferritin", FEMALE, None, ">227.36", "ng/mL", None, "the Female row has no critical object"),
    SeededCase("ferritin", FEMALE, None, "232", "ng/mL", None, "the high end of the reference range"),
    SeededCase("ferritin", FEMALE, None, "236.64", "ng/mL", None, "above the reference range"),
    SeededCase("ferritin", FEMALE, None, ">696", "ng/mL", None, "the Female row has no critical object"),
    SeededCase("ferritin", FEMALE, None, "1000", "ng/mL", None, "outside the Male row's tier as well"),
    SeededCase("ferritin", FEMALE, None, "1000.01", "ng/mL", None, "inside the Male row's tier, which is not this member's row"),
    SeededCase("ferritin", FEMALE, None, ">1000", "ng/mL", None, "inside the Male row's tier, which is not this member's row"),
    # Hepatitis C RNA: priority 1 is off; priority 2 is the one word "DETECTED".
    SeededCase("hcv_rna", EITHER_SEX, HCV_RNA_TIERS, "DETECTED", None, P2, "the tier's word"),
    SeededCase("hcv_rna", EITHER_SEX, HCV_RNA_TIERS, "Detected", None, P2, "the tier's word in another case"),
    SeededCase("hcv_rna", EITHER_SEX, HCV_RNA_TIERS, "NOT DETECTED", None, None, "the range's answer, which ends with the tier's word"),
    SeededCase("hcv_rna", EITHER_SEX, HCV_RNA_TIERS, "NOT  DETECTED", None, None, "the range's answer with two spaces"),
    SeededCase("hcv_rna", EITHER_SEX, HCV_RNA_TIERS, "NEGATIVE", None, None, "an answer that means nothing found, which the catalog accepts for the range's"),
    SeededCase("hcv_rna", EITHER_SEX, HCV_RNA_TIERS, "POSITIVE", None, UNEXPECTED, "neither the tier's word nor the range's answer NOT DETECTED"),
    # HIV screen: priority 1 is off; priority 2 lists three answers.
    SeededCase("hiv_screen", EITHER_SEX, HIV_SCREEN_TIERS, "REACTIVE", None, P2, "the first of the three answers"),
    SeededCase("hiv_screen", EITHER_SEX, HIV_SCREEN_TIERS, "REPEATEDLY REACTIVE", None, P2, "the second of the three answers"),
    SeededCase("hiv_screen", EITHER_SEX, HIV_SCREEN_TIERS, "Repeatedly Reactive", None, P2, "the second answer in another letter case"),
    SeededCase("hiv_screen", EITHER_SEX, HIV_SCREEN_TIERS, "REPEATEDLY  REACTIVE", None, P2, "the second answer with two spaces"),
    SeededCase("hiv_screen", EITHER_SEX, HIV_SCREEN_TIERS, "POSITIVE", None, P2, "the third of the three answers"),
    SeededCase("hiv_screen", EITHER_SEX, HIV_SCREEN_TIERS, "NON-REACTIVE", None, None, "the range's answer, which ends with a tier's word"),
    SeededCase("hiv_screen", EITHER_SEX, HIV_SCREEN_TIERS, "EQUIVOCAL", None, UNEXPECTED, "neither a tier's word nor the range's answer NON-REACTIVE"),
)
