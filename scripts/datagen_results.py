"""How generated lab results compare with the samples': read with the answer key's own parser (oracles/), apart from datagen's.

Used by scripts/datagen_demo.py. Each comparison gives one phrase when it is off
(ResultReport.off), and each has a control (result_faults) that changes a copy of the
generated results so that the comparison must report it.
"""

from __future__ import annotations

import copy
import math
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any, Callable, Optional

from datagen.shapes import repeated_words, shape_of
from oracles.ranges import Range, RangeKind, RangeParseError, parse_range
from oracles.results import Censor, Classification, Measure, ResultParseError, classify, parse_result

# A share (a result shape's, results out of range, censored values straddling a bound) further
# than this many standard errors from the samples' share fails the run.
TOLERANCE_SE = 4
# The margin datagen states for a drawn number (datagen.generate.SPREAD_MARGIN), written again
# here so that a generator which loosens its own fails this check instead of moving it.
SPREAD_MARGIN = 0.1
# Written by hand for this feed: the fields a lab catalog gives a result. Kept apart from
# datagen's inference so the check does not share a wrong rule with what it checks.
CATALOG_KEYS = ("biomarkerName", "questBiomarkerId", "measurementUnits", "questReferenceRange")
# How the demo names a shape where it first prints it.
SHAPE_LABELS = {"censored": "censored (as >2.65)"}
OUT_OF_RANGE = {
    Classification.IN_RANGE: False,
    Classification.ABOVE: True,
    Classification.BELOW: True,
    Classification.QUALITATIVE_MATCH: False,
    Classification.QUALITATIVE_MISMATCH: True,
}



@dataclass(frozen=True)
class ControlOutcome:
    """A control's outcome."""

    name: str
    caught: bool
    detail: str
    # What the checks printed for the planted copy, for the one control the demo shows in full by default.
    reported: tuple[str, ...] = ()


@dataclass(frozen=True)
class Biomarkers:
    """How the generated results' biomarkers compare with the samples' (catalog_report)."""

    results: int
    unknown: int
    units_off: tuple[int, int]
    words_beside_numeric: tuple[int, int]
    censored: tuple[int, int]
    straddling: tuple[int, int]
    other_sex: tuple[int, int]
    mixed_visits: tuple[int, int]
    visits: tuple[int, int]
    outside_spread: int
    under_quarter: tuple[int, int]

    @property
    def straddle_shares(self) -> tuple[float, float]:
        """The share of censored results that straddle a bound: generated, samples."""
        return self.straddling[0] / max(self.censored[0], 1), self.straddling[1] / max(self.censored[1], 1)

    @property
    def straddle_tolerance(self) -> float:
        """How far the generated share may sit from the samples': TOLERANCE_SE standard errors at the generated count."""
        _, sample_share = self.straddle_shares
        return TOLERANCE_SE * math.sqrt(sample_share * (1 - sample_share) / max(self.censored[0], 1))

    @property
    def off(self) -> list[str]:
        """What is off the samples, one phrase each; empty when nothing is."""
        generated, samples = self.straddle_shares
        found = []
        if self.unknown:
            found.append("combinations the samples do not show")
        if self.units_off[0] and not self.units_off[1]:
            found.append("units against their range")
        if self.words_beside_numeric[0] and not self.words_beside_numeric[1]:
            found.append("words beside a numeric range")
        if self.censored[0] == 0 or abs(generated - samples) > self.straddle_tolerance:
            found.append("censored values straddling a bound")
        if self.other_sex[0] or self.mixed_visits[0]:
            found.append("ranges of the other sex")
        if self.outside_spread:
            found.append("numbers outside their biomarker's spread")
        if self.under_quarter[0] and not self.under_quarter[1]:
            found.append("numbers under a quarter of a one-sided bound")
        return found


def visits(documents: list[Any]) -> list[tuple[Any, list[dict[str, Any]]]]:
    """Each visit's result objects, at the place the requisitions shape puts them, with the sex of the patient its requisition names."""
    found: list[tuple[Any, list[dict[str, Any]]]] = []
    for document in documents:
        for req in document if isinstance(document, list) else []:
            if not isinstance(req, dict):
                continue
            patient = req.get("patient")
            sex = patient.get("biologicalSex") if isinstance(patient, dict) else None
            for visit in req.get("visits") or []:
                if isinstance(visit, dict):
                    found.append((sex, [row for row in visit.get("biomarkerResults") or [] if isinstance(row, dict)]))
    return found


def result_rows(documents: list[Any]) -> list[dict[str, Any]]:
    """Every result object, at the place the requisitions shape puts it."""
    return [row for _, rows in visits(documents) for row in rows]


def result_texts(rows: list[dict[str, Any]]) -> list[str]:
    return [r["testResult"] for r in rows if isinstance(r.get("testResult"), str)]


def sample_words(samples: list[Any]) -> set[str]:
    """The words the samples' results show, by datagen's own rule for a result word (shapes.repeated_words)."""
    return repeated_words(result_texts(result_rows(samples)))


def shape_shares(rows: list[dict[str, Any]], words: set[str]) -> tuple[int, dict[str, float]]:
    """How many rows carry a testResult text, and each shape's share of them."""
    texts = result_texts(rows)
    counts = Counter(shape_of(t, words) for t in texts)
    return len(texts), {shape: n / len(texts) for shape, n in counts.items()}


def shapes_off(samples: list[Any], documents: list[Any]) -> tuple[list[str], str]:
    """The shapes whose generated share is off the samples' share, and one line comparing every shape."""
    words = sample_words(samples)
    _, expected = shape_shares(result_rows(samples), words)
    count, got = shape_shares(result_rows(documents), words)
    shapes = sorted(set(expected) | set(got))
    off = []
    for shape in shapes:
        share, sample_share = got.get(shape, 0.0), expected.get(shape, 0.0)
        if count == 0 or abs(share - sample_share) > TOLERANCE_SE * math.sqrt(sample_share * (1 - sample_share) / count):
            off.append(shape)
    compared = ", ".join(f"{SHAPE_LABELS.get(s, s)} {got.get(s, 0.0):.1%} ({expected.get(s, 0.0):.1%})" for s in shapes)
    return off, f"results: {count} values (samples' share): {compared or 'none'}; {len(off)} shapes off by over {TOLERANCE_SE} standard errors (SE)"


def placement(row: dict[str, Any]) -> Optional[Classification]:
    """Where the answer key's reader puts the row's value against its range; None when either does not parse."""
    value = row.get("testResult")
    if not isinstance(value, str):
        return None
    try:
        return classify(parse_result(value), parse_range(row.get("questReferenceRange")))
    except (ResultParseError, RangeParseError, TypeError):
        return None


def flag_disagreements(rows: list[dict[str, Any]]) -> int:
    """Rows whose out-of-range flag disagrees with where the answer key's reader puts the value against the range."""
    disagreeing = 0
    for row in rows:
        flag = row.get("testResultOutOfRange")
        placed = placement(row) if isinstance(flag, bool) else None
        if placed in OUT_OF_RANGE and OUT_OF_RANGE[placed] != flag:
            disagreeing += 1
    return disagreeing


def _range_of(row: dict[str, Any]) -> Optional[Range]:
    try:
        return parse_range(row.get("questReferenceRange"))
    except (RangeParseError, TypeError):
        return None


def _numeric_range(row: dict[str, Any]) -> bool:
    bounds = _range_of(row)
    return bounds is not None and bounds.kind is RangeKind.NUMERIC


def _censored(row: dict[str, Any]) -> bool:
    text = row.get("testResult")
    try:
        return isinstance(text, str) and parse_result(text).censor is not Censor.NONE
    except ResultParseError:
        return False


def _unit_off(row: dict[str, Any]) -> bool:
    """The row's unit and the unit its range names are both given and differ."""
    bounds, unit = _range_of(row), row.get("measurementUnits")
    return bounds is not None and bool(bounds.unit) and isinstance(unit, str) and str(bounds.unit).casefold() != unit.casefold()


def _word_beside_numeric(row: dict[str, Any], words: set[str]) -> bool:
    return row.get("testResult") in words and _numeric_range(row)


def _censored_calls(rows: list[dict[str, Any]]) -> tuple[int, int]:
    """(censored results against a numeric range, those the reader cannot place inside or outside it)."""
    censored = [row for row in rows if _censored(row) and _numeric_range(row)]
    return len(censored), sum(1 for row in censored if placement(row) is Classification.INDETERMINATE)


def _combination(row: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(row.get(k) for k in CATALOG_KEYS)


def _sexes_by_combination(samples: list[Any]) -> dict[tuple[Any, ...], set[Any]]:
    """The patient sexes each biomarker combination is seen with in the samples."""
    sexes: dict[tuple[Any, ...], set[Any]] = defaultdict(set)
    for sex, rows in visits(samples):
        for row in rows:
            sexes[_combination(row)].add(sex)
    return sexes


def _sex_mismatches(documents: list[Any], sexes: dict[tuple[Any, ...], set[Any]]) -> tuple[int, int, int]:
    """(results whose combination the samples show only beside the other sex, visits holding combinations each sex alone shows, visits)."""
    other = mixed = 0
    for sex, rows in visits(documents):
        known = [sexes[combination] for combination in map(_combination, rows) if combination in sexes]
        other += sum(1 for seen in known if sex not in seen)
        mixed += len({next(iter(seen)) for seen in known if len(seen) == 1}) > 1
    return other, mixed, len(visits(documents))


def _number_of(row: dict[str, Any]) -> Optional[tuple[bool, float]]:
    """(censored or not, the number) of a result the answer key's reader reads as an amount; None for a word, a pending result or text it cannot read."""
    text = row.get("testResult")
    try:
        result = parse_result(text) if isinstance(text, str) else None
    except ResultParseError:
        return None
    if result is None or result.value is None or result.measure is not Measure.AMOUNT:
        return None
    return result.censor is not Censor.NONE, result.value


def _spreads(rows: list[dict[str, Any]]) -> dict[tuple[Any, bool], tuple[float, float]]:
    """(biomarker, censored or not) -> the lowest and the highest number the rows show."""
    numbers: dict[tuple[Any, bool], list[float]] = defaultdict(list)
    for row in rows:
        found = _number_of(row)
        if found is not None:
            numbers[(row.get("biomarkerName"), found[0])].append(found[1])
    return {kind: (min(values), max(values)) for kind, values in numbers.items()}


def _outside_spread(rows: list[dict[str, Any]], spreads: dict[tuple[Any, bool], tuple[float, float]]) -> int:
    """Numbers more than SPREAD_MARGIN of the end's size outside the spread their biomarker's samples show.

    Plain and censored numbers are compared apart; a kind no sample shows counts as outside.
    """
    outside = 0
    for row in rows:
        found = _number_of(row)
        if found is None:
            continue
        spread = spreads.get((row.get("biomarkerName"), found[0]))
        low, high = spread if spread else (math.inf, -math.inf)
        outside += not _widened(low, -1) <= found[1] <= _widened(high, 1)
    return outside


def _widened(end: float, direction: int) -> float:
    """The end moved outward by SPREAD_MARGIN of its size, rounded to nine places: 5.1 widens to 5.61, which floating point
    makes 5.609999999999999, and datagen's generator writes 5.61 at that end. An infinite end stays as it is."""
    return end if math.isinf(end) else round(end + direction * SPREAD_MARGIN * abs(end), 9)


def _under_quarter(rows: list[dict[str, Any]]) -> int:
    """Plain numbers under a quarter of the bound of a range with no lower end, such as an HbA1c of 1.2 against "< 5.7"."""
    under = 0
    for row in rows:
        found, bounds = _number_of(row), _range_of(row)
        if found is not None and not found[0] and bounds is not None and bounds.kind is RangeKind.NUMERIC and bounds.low == -math.inf:
            under += found[1] < bounds.high / 4
    return under


def catalog_report(samples: list[Any], documents: list[Any]) -> Biomarkers:
    """The generated results' biomarkers against the samples', each count as (generated, samples)."""
    sample_rows, rows = result_rows(samples), result_rows(documents)
    words = sample_words(samples)
    known = {_combination(r) for r in sample_rows}
    pairs = [_censored_calls(rows), _censored_calls(sample_rows)]
    sexes = _sexes_by_combination(samples)
    by_sex = [_sex_mismatches(documents, sexes), _sex_mismatches(samples, sexes)]
    return Biomarkers(
        results=len(rows),
        unknown=sum(1 for r in rows if _combination(r) not in known),
        units_off=(sum(map(_unit_off, rows)), sum(map(_unit_off, sample_rows))),
        words_beside_numeric=(sum(_word_beside_numeric(r, words) for r in rows), sum(_word_beside_numeric(r, words) for r in sample_rows)),
        censored=(pairs[0][0], pairs[1][0]),
        straddling=(pairs[0][1], pairs[1][1]),
        other_sex=(by_sex[0][0], by_sex[1][0]),
        mixed_visits=(by_sex[0][1], by_sex[1][1]),
        visits=(by_sex[0][2], by_sex[1][2]),
        outside_spread=_outside_spread(rows, _spreads(sample_rows)),
        under_quarter=(_under_quarter(rows), _under_quarter(sample_rows)),
    )


def say_biomarkers(report: Biomarkers, say: Callable[[str], None]) -> None:
    generated, samples = report.straddle_shares
    say(f"biomarkers: of {report.results} results, {report.unknown} name a biomarker, code, unit and range together that no sample shows")
    say(
        f"biomarkers: {report.units_off[0]} units differ from the unit their range names (samples {report.units_off[1]}); "
        f"{report.words_beside_numeric[0]} words stand beside a numeric range (samples {report.words_beside_numeric[1]})"
    )
    say(
        f"biomarkers: {generated:.1%} of {report.censored[0]} censored results could lie inside or outside their numeric range (samples {samples:.1%}), "
        f"allowed {report.straddle_tolerance:.1%} ({TOLERANCE_SE} SE) either way"
    )
    say(
        f"biomarkers: {report.other_sex[0]} results carry a range only the other sex's samples show (samples {report.other_sex[1]}); "
        f"{report.mixed_visits[0]} of {report.visits[0]} visits mix both sexes' ranges (samples {report.mixed_visits[1]} of {report.visits[1]})"
    )
    say(
        f"biomarkers: {report.outside_spread} numbers over a tenth past their biomarker's sample low or high; {report.under_quarter[0]} "
        f"under a quarter of an upper-only range's bound, as 1.2 for < 5.7 (samples {report.under_quarter[1]})"
    )


def flagged_share(rows: list[dict[str, Any]]) -> tuple[int, float]:
    """How many rows carry an out-of-range flag, and the share of them flagged out of range."""
    flags = [row["testResultOutOfRange"] for row in rows if isinstance(row.get("testResultOutOfRange"), bool)]
    return len(flags), sum(flags) / max(len(flags), 1)


@dataclass(frozen=True)
class ResultReport:
    """Every comparison of the generated results with the samples' (result_report)."""

    shapes_off: list[str]
    shapes_line: str
    flags_off: int
    flagged: int
    flagged_shares: tuple[float, float]
    biomarkers: Biomarkers

    @property
    def flagged_tolerance(self) -> float:
        """How far the generated share out of range may sit from the samples': TOLERANCE_SE standard errors at the generated count."""
        sample_share = self.flagged_shares[1]
        return TOLERANCE_SE * math.sqrt(sample_share * (1 - sample_share) / max(self.flagged, 1))

    @property
    def off(self) -> list[str]:
        """Each comparison that is off, one phrase each; empty when none is."""
        found = []
        if self.shapes_off:
            found.append("result shapes")
        if self.flags_off:
            found.append("flags against their range")
        generated, samples = self.flagged_shares
        if self.flagged == 0 or abs(generated - samples) > self.flagged_tolerance:
            found.append("out-of-range share")
        return found + self.biomarkers.off


def result_report(samples: list[Any], documents: list[Any]) -> ResultReport:
    """The generated documents' results compared with the samples'."""
    rows = result_rows(documents)
    off, line = shapes_off(samples, documents)
    flagged, share = flagged_share(rows)
    return ResultReport(off, line, flag_disagreements(rows), flagged, (share, flagged_share(result_rows(samples))[1]), catalog_report(samples, documents))


def say_results(report: ResultReport, say: Callable[[str], None]) -> None:
    generated, samples = report.flagged_shares
    say(report.shapes_line)
    say(
        f"results: {report.flags_off} flags disagree with the answer key's reading of value and range; {generated:.1%} of {report.flagged} flagged out of range "
        f"(samples {samples:.1%}), allowed {report.flagged_tolerance:.1%} ({TOLERANCE_SE} SE) either way"
    )
    say_biomarkers(report.biomarkers, say)


# ALT's two ranges in the seeded members, the male one and the female one, each to the other.
OTHER_SEX_ALT_RANGE = {"9 - 46": "6 - 29", "6 - 29": "9 - 46"}


@dataclass(frozen=True)
class ResultFault:
    """A control for one comparison: a change to the result rows of a copy of a generated document, and the phrase that comparison must then report."""

    name: str
    change: Callable[[list[dict[str, Any]]], None]
    phrase: str


def _first(rows: list[dict[str, Any]], wanted: Callable[[dict[str, Any]], bool], what: str) -> dict[str, Any]:
    found = next((row for row in rows if wanted(row)), None)
    if found is None:
        raise LookupError(f"no generated result is {what}")
    return found


def _has_value(row: dict[str, Any]) -> bool:
    return isinstance(row.get("testResult"), str)


def _names_a_unit(row: dict[str, Any]) -> bool:
    bounds = _range_of(row)
    return bounds is not None and bool(bounds.unit)


def _plain(row: dict[str, Any]) -> bool:
    found = _number_of(row)
    return found is not None and not found[0]


def _plain_hba1c(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return _first(rows, lambda row: row.get("biomarkerName") == "Hemoglobin A1c" and _plain(row), "a plain HbA1c number")


def _flip_one_flag(rows: list[dict[str, Any]]) -> None:
    row = _first(rows, lambda row: placement(row) in OUT_OF_RANGE, "placed inside or outside its range")
    row["testResultOutOfRange"] = not row["testResultOutOfRange"]


def _numbers_above_their_range(rows: list[dict[str, Any]]) -> None:
    for row in rows:
        bounds = _range_of(row)
        if _plain(row) and bounds is not None and bounds.kind is RangeKind.NUMERIC and math.isfinite(bounds.high):
            row["testResult"], row["testResultOutOfRange"] = f"{bounds.high * 1.5:g}", True


def _censored_straddling(rows: list[dict[str, Any]]) -> None:
    for row in rows:
        if _censored(row):
            row["testResult"] = ">0.01"


def _unit_against_its_range(rows: list[dict[str, Any]]) -> None:
    _first(rows, _names_a_unit, "against a range naming a unit").update(measurementUnits="ng/dL")


def _word_for_a_plain_number(rows: list[dict[str, Any]]) -> None:
    _first(rows, _plain, "a plain number").update(testResult="NEGATIVE")


def _hba1c_far_above_its_spread(rows: list[dict[str, Any]]) -> None:
    _plain_hba1c(rows).update(testResult="19.90", testResultOutOfRange=True)


def _hba1c_under_a_quarter_of_its_bound(rows: list[dict[str, Any]]) -> None:
    _plain_hba1c(rows).update(testResult="1.00", testResultOutOfRange=False)


def _another_biomarkers_unit(rows: list[dict[str, Any]]) -> None:
    """Name, code and range stay as a sample shows them; only the unit is changed, to one other biomarkers carry."""
    row = _first(rows, lambda row: row.get("measurementUnits") not in (None, "mg/dL") and not _names_a_unit(row), "a result with a unit other than mg/dL")
    row["measurementUnits"] = "mg/dL"


def _swap_alt_ranges(rows: list[dict[str, Any]]) -> None:
    for row in rows:
        if row.get("questReferenceRange") in OTHER_SEX_ALT_RANGE:
            row["questReferenceRange"] = OTHER_SEX_ALT_RANGE[row["questReferenceRange"]]


def result_faults() -> list[ResultFault]:
    """One control per comparison in ResultReport.off."""
    return [
        ResultFault("a result text no sample shows", lambda rows: _first(rows, _has_value, "a value").update(testResult="TRACE"), "result shapes"),
        ResultFault("one flag against its range", _flip_one_flag, "flags against their range"),
        ResultFault("every plain number moved above its range", _numbers_above_their_range, "out-of-range share"),
        ResultFault("a unit no sample shows with its biomarker", _another_biomarkers_unit, "combinations the samples do not show"),
        ResultFault("a unit against its range's unit", _unit_against_its_range, "units against their range"),
        ResultFault("a word beside a numeric range", _word_for_a_plain_number, "words beside a numeric range"),
        ResultFault("every censored value straddling its bound", _censored_straddling, "censored values straddling a bound"),
        ResultFault("ALT ranges of the other sex", _swap_alt_ranges, "ranges of the other sex"),
        ResultFault("an HbA1c of 19.90", _hba1c_far_above_its_spread, "numbers outside their biomarker's spread"),
        ResultFault("an HbA1c of 1.00", _hba1c_under_a_quarter_of_its_bound, "numbers under a quarter of a one-sided bound"),
    ]


def run_result_controls(samples: list[Any], document: Any) -> list[ControlOutcome]:
    """Change a copy of the generated document for each comparison's control, and judge what the comparisons report.

    A control is caught when its comparison is off for the changed copy and not for the
    document as generated, so a comparison already off cannot count as catching it.
    """
    before = result_report(samples, [document]).off
    controls: list[ControlOutcome] = []
    for fault in result_faults():
        changed = copy.deepcopy(document)
        try:
            fault.change(result_rows([changed]))
        except LookupError as exc:
            controls.append(ControlOutcome(fault.name, False, f"could not be planted: {exc}"))
            continue
        after = result_report(samples, [changed]).off
        caught = fault.phrase in after and fault.phrase not in before
        detail = f"result check '{fault.phrase}' off" if caught else f"wanted '{fault.phrase}' off; got {', '.join(after) or 'nothing off'}"
        controls.append(ControlOutcome(fault.name, caught, detail))
    return controls
