"""Measure what the distribution rules see and what they miss, with no answer key.

    python -m dataplatform.drift_limits               # the tables docs/data-platform.md quotes
    python -m dataplatform.drift_limits --halves 20   # a quicker run

Three measurements on day one of the synthetic feed:

- False alarms. The results are split at random into two halves that share no result. One half's
  profile is the baseline and the other half is judged against it, so the two are independent
  samples, which is what the rules' noise term assumes. The generator draws every value from a
  fixed catalogue, so this measures sampling noise only: the day-to-day variation of a real lab's
  feed is not measured here.
- Shifts a lab feed makes that leave every row valid (SHIFTS), applied to more and more rows until
  a rule goes red.
- Every plain number of one biomarker scaled up or down, for each biomarker, and then for each
  biomarker the second lab sends, the second lab's numbers only: the smallest shift that turns a
  rule red. The profile rules are all that judge a result the live version does not hold yet; the
  paired rule judges the results it does.
"""

from __future__ import annotations

import argparse
import copy
import random
import re
import sys
from dataclasses import dataclass, replace
from typing import Any, Callable, Optional

from dataplatform.contract import load_contracts
from dataplatform.feed import Feed, build_feed
from dataplatform.lab_catalog import BY_CODE, SECOND_LAB
from dataplatform.pipeline import build, json_rows
from dataplatform.profile import TableProfile, drift, paired_drift, profile
from dataplatform.result_text import is_number, with_the_digits_of

Rows = list[dict[str, Any]]
PROFILED = ("bronze_results", "silver_results")
PAIRED = "silver_results"
LARGEST_RISE = 400   # percent
LARGEST_FALL = 99    # percent; a fall of 100% would print every value as zero
# The share of clean loads the rules may refuse: the conventional 5% significance level. The run exits 1 above it.
FALSE_ALARM_BUDGET = 0.05


def _is_number(row: dict[str, Any]) -> bool:
    return is_number(row["result_text"])


def _censored_low(row: dict[str, Any]) -> bool:
    return row["result_text"] is not None and re.match(r"^<[0-9]", row["result_text"]) is not None


def _trailing_zero(row: dict[str, Any]) -> bool:
    return _is_number(row) and re.search(r"\.[0-9]*0$", row["result_text"]) is not None


def _in_si_units(row: dict[str, Any]) -> bool:
    """A delivery in the SI unit the catalogue names for its assay. Potassium in mmol/L is in its own unit, not an SI delivery."""
    assay = BY_CODE.get(row["biomarker_code"])
    return assay is not None and assay.si is not None and row["unit"] == assay.si[0]


def _drop_flag(row: dict[str, Any]) -> None:
    row["lab_out_of_range"] = None


def _drop_censor_mark(row: dict[str, Any]) -> None:
    row["result_text"] = row["result_text"][1:]


def _add_flag_suffix(row: dict[str, Any]) -> None:
    row["result_text"] += " H"


def _drop_trailing_zero(row: dict[str, Any]) -> None:
    row["result_text"] = row["result_text"][:-1].rstrip(".")


def _label_si_as_conventional(row: dict[str, Any]) -> None:
    row["unit"] = "mg/dL"


@dataclass(frozen=True)
class Shift:
    """A change a lab feed makes that leaves every row valid: `apply` to some of the rows `eligible` selects."""

    what: str
    eligible: Callable[[dict[str, Any]], bool]
    apply: Callable[[dict[str, Any]], None]


SHIFTS: dict[str, Shift] = {
    "flag_nulled": Shift("the lab's out-of-range flag is null", lambda row: row["lab_out_of_range"] is not None, _drop_flag),
    "censor_mark_lost": Shift("a censored value loses its <", _censored_low, _drop_censor_mark),
    "flag_suffix": Shift("a number gains a flag suffix, 17.5 H", _is_number, _add_flag_suffix),
    "trailing_zero_lost": Shift("a number loses its trailing zero, 17.50 to 17.5", _trailing_zero, _drop_trailing_zero),
    "si_labelled_conventional": Shift("a mmol/L value is labelled mg/dL", _in_si_units, _label_si_as_conventional),
}


def shifted(feed: Feed, shift: Shift, doses: Optional[int] = None) -> Feed:
    """The feed with `shift` applied to its first `doses` eligible result rows (all of them by default)."""
    bronze = copy.deepcopy(feed.bronze)
    eligible = [row for row in bronze["bronze_results"] if shift.eligible(row)]
    for row in eligible[:doses]:
        shift.apply(row)
    return replace(feed, bronze=bronze)


@dataclass(frozen=True)
class Scaling:
    """Which plain numbers a scaling multiplies: every one of a biomarker, or only those one lab sent."""

    biomarker: str
    source: Optional[str] = None

    @property
    def label(self) -> str:
        return self.biomarker if self.source is None else f"{self.biomarker}, {self.source} only"

    def selects(self, row: dict[str, Any]) -> bool:
        return row["biomarker_name"] == self.biomarker and self.source in (None, row["source"]) and _is_number(row)


def scaled(feed: Feed, biomarker_name: str, factor: float, source: Optional[str] = None) -> Feed:
    """The feed with every plain number of one biomarker, or of one lab's rows of it, multiplied by `factor`, printed with the digits the lab used."""
    scaling = Scaling(biomarker_name, source)
    bronze = copy.deepcopy(feed.bronze)
    for row in bronze["bronze_results"]:
        if scaling.selects(row):
            row["result_text"] = with_the_digits_of(row["result_text"], float(row["result_text"]) * factor)
    return replace(feed, bronze=bronze)


def halves(feed: Feed, seed: int) -> tuple[Feed, Feed]:
    """The feed split into two at random by result id. Every delivery of a result stays with it."""
    bronze = feed.bronze["bronze_results"]
    ids = sorted({row["result_id"] for row in bronze})
    first = set(random.Random(seed).sample(ids, len(ids) // 2))

    def keeping(inside: bool) -> Feed:
        kept = [copy.deepcopy(row) for row in bronze if (row["result_id"] in first) == inside]
        return replace(feed, bronze={**feed.bronze, "bronze_results": kept})

    return keeping(True), keeping(False)


@dataclass(frozen=True)
class Baseline:
    """What a candidate is judged against: the profiles promotion stores, and the silver rows the paired rule reads."""

    profiles: dict[str, TableProfile]
    paired_rows: Rows


@dataclass(frozen=True)
class Reading:
    """The rules a candidate breaks: the profile rules, and the paired rule over the results both builds hold."""

    profile: list[str]
    paired: list[str]


def baseline_of(feed: Feed) -> Baseline:
    contracts = load_contracts()
    con = build(feed=feed)
    try:
        return Baseline({table: profile(con, contracts[table]) for table in PROFILED}, json_rows(con, PAIRED))
    finally:
        con.close()


def judged(feed: Feed, baseline: Baseline) -> Reading:
    """Every rule `feed` breaks against `baseline`, bronze first."""
    contracts = load_contracts()
    con = build(feed=feed)
    try:
        moved = [problem for table in PROFILED for problem in drift(contracts[table], baseline.profiles[table], profile(con, contracts[table]))]
        paired = paired_drift(contracts[PAIRED], baseline.paired_rows, json_rows(con, PAIRED))
    finally:
        con.close()
    return Reading(moved, [problem for problems in paired.values() for problem in problems])


def drifted(feed: Feed, baseline: Baseline) -> list[str]:
    """Every profile rule `feed` breaks against `baseline`."""
    return judged(feed, baseline).profile


def smallest_red(low: int, high: int, red: Callable[[int], list[str]]) -> Optional[tuple[int, str]]:
    """The smallest dose in [low, high] that turns a rule red, with that rule; None when `high` stays green.

    Assumes a larger dose never turns red back to green, which holds for the shifts here.
    """
    found = red(high)
    if not found:
        return None
    best = (high, found[0])
    while low < high:
        middle = (low + high) // 2
        found = red(middle)
        if found:
            best, high = (middle, found[0]), middle
        else:
            low = middle + 1
    return best


def shift_limit(feed: Feed, baseline: Baseline, shift: Shift) -> Optional[tuple[int, str]]:
    """The fewest rows `shift` must touch for a profile rule to go red, with that rule; None when every eligible row stays green."""
    eligible = sum(shift.eligible(row) for row in feed.bronze["bronze_results"])
    return smallest_red(1, eligible, lambda doses: drifted(shifted(feed, shift, doses), baseline))


@dataclass(frozen=True)
class ScaleLimits:
    """For one scaling, the smallest scaling in percent each kind of rule sees, falling and rising. None when no shift in range is seen."""

    label: str
    numbers: int
    profile_fall: Optional[int]
    profile_rise: Optional[int]
    paired_fall: Optional[int]
    paired_rise: Optional[int]


def scale_limits(feed: Feed, baseline: Baseline, scaling: Scaling, numbers: int) -> ScaleLimits:
    """The smallest scaling of the numbers `scaling` selects that turns a profile rule, and the paired rule, red in each direction."""
    seen: dict[int, Reading] = {}

    def reading(signed_percent: int) -> Reading:
        if signed_percent not in seen:
            seen[signed_percent] = judged(scaled(feed, scaling.biomarker, 1 + signed_percent / 100, scaling.source), baseline)
        return seen[signed_percent]

    def limit(sign: int, largest: int, kind: Callable[[Reading], list[str]]) -> Optional[int]:
        found = smallest_red(1, largest, lambda percent: kind(reading(sign * percent)))
        return found[0] if found else None

    return ScaleLimits(
        scaling.label, numbers,
        limit(-1, LARGEST_FALL, lambda r: r.profile), limit(1, LARGEST_RISE, lambda r: r.profile),
        limit(-1, LARGEST_FALL, lambda r: r.paired), limit(1, LARGEST_RISE, lambda r: r.paired),
    )


def numbers_by_biomarker(feed: Feed) -> dict[str, int]:
    """Biomarker name to how many of its result rows hold a plain number, for every biomarker with one."""
    counts: dict[str, int] = {}
    for row in feed.bronze["bronze_results"]:
        if _is_number(row):
            counts[row["biomarker_name"]] = counts.get(row["biomarker_name"], 0) + 1
    return dict(sorted(counts.items()))


def scalings(feed: Feed, biomarkers: list[str]) -> dict[Scaling, int]:
    """Each of `biomarkers`, then each of them the second lab sends a number for, from that lab only, to how many bronze rows it scales.

    One lab's half of a biomarker is the shift a whole-biomarker scaling cannot show: one analyser or one site reading wrong.
    """
    candidates = [Scaling(name) for name in biomarkers] + [Scaling(name, SECOND_LAB) for name in biomarkers]
    counts = {scaling: sum(map(scaling.selects, feed.bronze["bronze_results"])) for scaling in candidates}
    return {scaling: count for scaling, count in counts.items() if count}


def false_alarms(feed: Feed, seeds: range) -> int:
    """How many of the splits into halves turn a profile rule red when one half is judged against the other."""
    alarms = 0
    for seed in seeds:
        first, second = halves(feed, seed)
        alarms += bool(drifted(second, baseline_of(first)))
    return alarms


def _percent(found: Optional[int], sign: str, largest: int) -> str:
    return f"{sign}{found}%" if found is not None else f"not by {sign}{largest}%"


def scale_table(limits: list[ScaleLimits]) -> str:
    """The limits as the markdown table docs/data-platform.md quotes."""
    lines = [
        "| Biomarker | Bronze rows with a plain number | Profile rules see it from | | Paired rule sees it from | |",
        "|---|---|---|---|---|---|",
    ]
    for found in limits:
        lines.append(
            f"| {found.label} | {found.numbers} | {_percent(found.profile_fall, '-', LARGEST_FALL)} | {_percent(found.profile_rise, '+', LARGEST_RISE)} "
            f"| {_percent(found.paired_fall, '-', LARGEST_FALL)} | {_percent(found.paired_rise, '+', LARGEST_RISE)} |"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Measure the distribution rules' false alarms and detection limits.")
    parser.add_argument("--halves", type=int, default=200, help="random splits of the clean results into two halves to compare")
    parser.add_argument("--biomarker", action="append", default=[], help="scale only this biomarker, by name (repeatable; default every one)")
    args = parser.parse_args(argv)
    feed = build_feed()
    alarms = false_alarms(feed, range(args.halves))
    print(f"False alarms: {alarms} of {args.halves} random splits of the results into two halves (budget {FALSE_ALARM_BUDGET:.0%})\n")
    baseline = baseline_of(feed)
    print(f"{'Change':<48} {'Rows it could touch':>18}  Smallest dose a rule sees")
    for shift in SHIFTS.values():
        eligible = sum(shift.eligible(row) for row in feed.bronze["bronze_results"])
        limit = shift_limit(feed, baseline, shift)
        print(f"{shift.what:<48} {eligible:>18}  {f'{limit[0]} rows: {limit[1]}' if limit else 'not seen at any dose'}")
    counts = numbers_by_biomarker(feed)
    unknown = sorted(set(args.biomarker) - set(counts))
    if unknown:
        print(f"no plain numbers for {', '.join(unknown)}; biomarkers with numbers: {', '.join(counts)}", file=sys.stderr)
        return 2
    print("\nEvery plain number of one biomarker scaled, falling and rising, then the second lab's numbers alone:\n")
    print(scale_table([scale_limits(feed, baseline, scaling, rows) for scaling, rows in scalings(feed, args.biomarker or list(counts)).items()]))
    return 1 if alarms > FALSE_ALARM_BUDGET * args.halves else 0


if __name__ == "__main__":
    sys.exit(main())
