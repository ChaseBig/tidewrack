"""Column profiles, and the distribution rules that compare a candidate with the version before it.

    python -m dataplatform.profile --table silver_results      # the profile promotion stores

A contract column may declare `distribution:` with how to read it (`as: number`, `category` or
`lab_text`), an optional `by` column to group on, and limits. `profile()` measures each declared
column for the whole table and for each group; promotion stores that with the version, and
`drift()` compares a candidate's profile with the live version's. `paired_drift()` compares the
rows themselves, on the keys both versions hold. No answer key is involved, so the same rules run
on real data.

Statistics, each named for what it is:

- Share deltas: the change in the share of rows that are null, censored (`<5`, `>=200`) or
  non-numeric text.
- Population stability index, PSI = sum((c - b) * ln(c / b)) over categories, where b and c are
  the baseline's and candidate's share of each (Siddiqi, Credit Risk Scorecards, 2006). Each share
  is (count + 0.5) / (rows + 0.5 * categories), so an empty category stays finite. The contracts
  set the limit at 0.1, the lower of that book's two bands.
- Mean shift: the change in the mean in Welch's standard errors,
  sqrt(sd_baseline^2 / n_baseline + sd_candidate^2 / n_candidate).
- Paired shift: over the keys both versions hold and the source did not restate, how many values
  moved by more than `max_paired_shift`, |candidate - baseline| / baseline, within a group. Such a
  result is the same blood read from the same message, so a value that moved is one the pipeline
  now reads differently. A group is refused when more than one of its values moved and more than
  `max_paired_moved_share` of them did.

PSI is taken over categories only. Over numbers it needs bins, and on values that repeat, as a
lab's rounded values do, a bin edge lands on a cluster of equal values: the statistic then steps
from zero to above any limit when a small shift carries the cluster across the edge, and misses a
larger shift that does not.

Sampling noise: a share or PSI limit is a floor. A rule fires only when the statistic is above its
limit and also above what sampling alone reaches at these row counts, NOISE_Z standard errors for
a share and the matching chi-square quantile for PSI, which is distributed as
(1/n_baseline + 1/n_candidate) * chi-square(categories - 1) when nothing changed (Yurdakul,
Statistical Properties of Population Stability Index, 2018). A group of 60 rows therefore needs a
larger shift than the whole table does. A statistic over fewer than MIN_ROWS rows on either side
is not judged, and a group on one side only is reported when its share of the rows is beyond the
same floor. docs/data-platform.md gives the measured limits and false alarms. NOISE_Z and MIN_ROWS
decide what the share, PSI and mean rules excuse, so promotion records them beside the contract's limits.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass
from typing import Any, Iterator, Optional, Union

import duckdb

from dataplatform.contract import Contract, Distribution, load_contracts
from dataplatform.pipeline import build
from dataplatform.result_text import CENSORED_TEXT, NUMBER_TEXT
from dataplatform.sql import identifier

Rows = list[dict[str, Any]]
WHOLE_TABLE = "*"
NOISE_Z = 4.0
# The fewest rows, or values for a mean, on each side for a statistic to be judged. Below it the normal and
# chi-square approximations behind the noise floors do not hold: a group of 20 lab values drawn from a few
# clusters, a critical value among them, moves its mean further than 4 standard errors by chance.
MIN_ROWS = 30
# The pipeline's own reading of a result text, so a profile and silver cannot disagree on what a number is.
NUMBER = rf"^{NUMBER_TEXT}$"
CENSORED = rf"^[<>]{CENSORED_TEXT}$"


@dataclass(frozen=True)
class Categories:
    """How many rows hold each value. `rows` includes the nulls."""

    rows: int
    nulls: int
    counts: dict[str, int]

    def share(self, category: str) -> float:
        return self.counts.get(category, 0) / self.rows if self.rows else 0.0


@dataclass(frozen=True)
class Numbers:
    """Count, mean and spread of the non-null values. `rows` includes the nulls."""

    rows: int
    n: int
    mean: Optional[float]
    sd: Optional[float]

    @property
    def nulls(self) -> int:
        return self.rows - self.n


Facet = Union[Categories, Numbers]
# column -> group -> facet name -> facet. The group WHOLE_TABLE is always present.
ColumnProfile = dict[str, dict[str, Facet]]


@dataclass(frozen=True)
class TableProfile:
    rows: int
    columns: dict[str, ColumnProfile]

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)

    @staticmethod
    def from_json(text: str) -> TableProfile:
        data = json.loads(text)
        return TableProfile(int(data["rows"]), {
            column: {group: {name: _facet(facet) for name, facet in facets.items()} for group, facets in groups.items()}
            for column, groups in data["columns"].items()
        })


def _facet(data: dict[str, Any]) -> Facet:
    if "counts" in data:
        return Categories(data["rows"], data["nulls"], dict(data["counts"]))
    return Numbers(data["rows"], data["n"], data["mean"], data["sd"])


def _cells(table: str, value: str, by: Optional[str]) -> str:
    """One row per (group, value): every row under WHOLE_TABLE, and again under its `by` value."""
    whole = f"SELECT '{WHOLE_TABLE}' AS grp, {value} AS x FROM {table}"
    if by is None:
        return whole
    return f"{whole} UNION ALL SELECT CAST({identifier(by)} AS VARCHAR), {value} FROM {table} WHERE {identifier(by)} IS NOT NULL"


def _categories(con: duckdb.DuckDBPyConnection, cells: str) -> dict[str, Categories]:
    counts: dict[str, dict[Optional[str], int]] = {}
    for group, category, n in con.execute(f"SELECT grp, CAST(x AS VARCHAR), count(*) FROM ({cells}) GROUP BY ALL").fetchall():
        counts.setdefault(group, {})[category] = n
    return {
        group: Categories(sum(found.values()), found.get(None, 0), {c: n for c, n in sorted(found.items(), key=str) if c is not None})
        for group, found in counts.items()
    }


def _numbers(con: duckdb.DuckDBPyConnection, cells: str) -> dict[str, Numbers]:
    found = con.execute(f"SELECT grp, count(*), count(x), avg(x), stddev_samp(x) FROM ({cells}) GROUP BY grp").fetchall()
    return {group: Numbers(rows, n, mean, sd) for group, rows, n, mean, sd in found}


def _column(con: duckdb.DuckDBPyConnection, table: str, name: str, rule: Distribution) -> ColumnProfile:
    q = identifier(name)
    if rule.kind == "category":
        facets: dict[str, dict[str, Facet]] = {"value": dict(_categories(con, _cells(table, q, rule.by)))}
    elif rule.kind == "number":
        facets = {"value": dict(_numbers(con, _cells(table, q, rule.by)))}
    else:
        number = f"regexp_full_match({q}, '{NUMBER}')"
        shape = f"CASE WHEN {number} THEN 'number' WHEN regexp_full_match({q}, '{CENSORED}') THEN 'censored' WHEN {q} IS NOT NULL THEN 'non_numeric' END"
        decimals = f"CASE WHEN {number} THEN length(regexp_extract({q}, '\\.([0-9]+)$', 1)) END"
        value = f"CASE WHEN {number} THEN CAST({q} AS DOUBLE) END"
        facets = {
            "shape": dict(_categories(con, _cells(table, shape, rule.by))),
            "decimals": dict(_categories(con, _cells(table, decimals, rule.by))),
            "value": dict(_numbers(con, _cells(table, value, rule.by))),
        }
    groups: ColumnProfile = {}
    for facet, by_group in facets.items():
        for group, found in by_group.items():
            groups.setdefault(group, {})[facet] = found
    return groups


def profile(con: duckdb.DuckDBPyConnection, contract: Contract) -> TableProfile:
    """The table's row count and the profile of every column that declares `distribution`."""
    (rows,) = con.execute(f"SELECT count(*) FROM {contract.table}").fetchall()[0]
    columns = {col.name: _column(con, contract.table, col.name, col.distribution) for col in contract.columns if col.distribution is not None}
    return TableProfile(rows, columns)


def settings() -> dict[str, float]:
    """The settings the share, PSI and mean rules read, by name: like a contract's limits, they decide what those rules excuse. The paired rule reads neither."""
    return {"noise_z": NOISE_Z, "min_rows": MIN_ROWS}


def _chi_square_quantile(degrees: int, z: float) -> float:
    """The chi-square value a standard normal `z` maps to (Wilson and Hilferty, 1931)."""
    spread = 2.0 / (9.0 * degrees)
    return float(degrees * (1.0 - spread + z * math.sqrt(spread)) ** 3)


def psi(baseline: tuple[int, ...], candidate: tuple[int, ...]) -> float:
    """Population stability index of two sets of category counts, with half a row added to every category."""
    bins = len(baseline)
    b_rows, c_rows = sum(baseline) + 0.5 * bins, sum(candidate) + 0.5 * bins
    return sum(((c + 0.5) / c_rows - (b + 0.5) / b_rows) * math.log(((c + 0.5) / c_rows) / ((b + 0.5) / b_rows)) for b, c in zip(baseline, candidate, strict=True))


def _sampling(baseline_rows: int, candidate_rows: int) -> float:
    return 1.0 / baseline_rows + 1.0 / candidate_rows


@dataclass(frozen=True)
class Moved:
    """One statistic over its limit. `limit` is the limit in force at these row counts."""

    statistic: str
    baseline: float
    candidate: float
    limit: float

    def __str__(self) -> str:
        return f"{self.statistic} went from {self.baseline:.4g} to {self.candidate:.4g} (limit {self.limit:.4g} at these row counts)"


def _share_moved(statistic: str, baseline: tuple[int, int], candidate: tuple[int, int], limit: Optional[float]) -> Iterator[Moved]:
    """`baseline` and `candidate` are (rows with the property, rows)."""
    (b_hits, b_rows), (c_hits, c_rows) = baseline, candidate
    if limit is None or not b_rows or not c_rows:
        return
    b_share, c_share = b_hits / b_rows, c_hits / c_rows
    pooled = (b_hits + c_hits) / (b_rows + c_rows)
    in_force = max(limit, NOISE_Z * math.sqrt(pooled * (1.0 - pooled) * _sampling(b_rows, c_rows)))
    if abs(c_share - b_share) > in_force:
        yield Moved(statistic, b_share, c_share, in_force)


def _psi_moved(statistic: str, baseline: tuple[int, ...], candidate: tuple[int, ...], limit: Optional[float]) -> Iterator[Moved]:
    if limit is None or len(baseline) < 2 or not sum(baseline) or not sum(candidate):
        return
    in_force = max(limit, _chi_square_quantile(len(baseline) - 1, NOISE_Z) * _sampling(sum(baseline), sum(candidate)))
    found = psi(baseline, candidate)
    if found > in_force:
        yield Moved(statistic, 0.0, found, in_force)


def _mean_moved(baseline: Numbers, candidate: Numbers, limit: Optional[float]) -> Iterator[Moved]:
    if limit is None or baseline.mean is None or candidate.mean is None or min(baseline.n, candidate.n) < MIN_ROWS:
        return
    # Welch's standard error, from both sides' spread: a baseline whose values happen to sit close together must not shrink the limit to nothing.
    standard_error = math.sqrt((baseline.sd or 0.0) ** 2 / baseline.n + (candidate.sd or 0.0) ** 2 / candidate.n)
    if not standard_error:
        return
    if abs(candidate.mean - baseline.mean) > limit * standard_error:
        yield Moved("mean", baseline.mean, candidate.mean, limit * standard_error)


def _facet_moved(name: str, baseline: Facet, candidate: Facet, rule: Distribution) -> Iterator[Moved]:
    if min(baseline.rows, candidate.rows) < MIN_ROWS:
        return
    if name == rule.null_facet:
        yield from _share_moved("null share", (baseline.nulls, baseline.rows), (candidate.nulls, candidate.rows), rule.max_null_share_delta)
    if isinstance(baseline, Categories) and isinstance(candidate, Categories):
        if name == "shape":
            for shape, limit in (("censored", rule.max_censored_share_delta), ("non_numeric", rule.max_non_numeric_share_delta)):
                yield from _share_moved(f"{shape} share", (baseline.counts.get(shape, 0), baseline.rows), (candidate.counts.get(shape, 0), candidate.rows), limit)
        categories = sorted(set(baseline.counts) | set(candidate.counts))
        label = "PSI" if name == "value" else f"PSI of {name}"
        yield from _psi_moved(label, tuple(baseline.counts.get(c, 0) for c in categories), tuple(candidate.counts.get(c, 0) for c in categories), rule.max_psi)
    elif isinstance(baseline, Numbers) and isinstance(candidate, Numbers):
        yield from _mean_moved(baseline, candidate, rule.max_mean_shift_se)


def _group_rows(profile: ColumnProfile, group: str) -> int:
    return next(iter(profile[group].values())).rows if group in profile else 0


def _groups_moved(where: str, baseline: ColumnProfile, candidate: ColumnProfile) -> list[str]:
    """A group on one side only, when its share of the rows is beyond what sampling alone empties or fills.

    Eight blood-group results can all fall outside one day's load; sixty ALT results cannot.
    """
    b_rows, c_rows = _group_rows(baseline, WHOLE_TABLE), _group_rows(candidate, WHOLE_TABLE)
    problems = []
    for group in sorted(set(baseline) ^ set(candidate)):
        share = (_group_rows(baseline, group), b_rows), (_group_rows(candidate, group), c_rows)
        if any(_share_moved("share of rows", *share, 0.0)):
            what = "has no baseline to compare with" if group in candidate else "is in the baseline and has no rows now"
            problems.append(f"{where}: group {group} {what}")
    return problems


def _column_drift(where: str, rule: Distribution, baseline: ColumnProfile, candidate: ColumnProfile) -> list[str]:
    problems = _groups_moved(where, baseline, candidate)
    for group in sorted(set(baseline) & set(candidate)):
        place = where if group == WHOLE_TABLE else f"{where} where {rule.by} = {group}"
        for name in sorted(baseline[group]):
            problems += [f"{place}: {moved}" for moved in _facet_moved(name, baseline[group][name], candidate[group][name], rule)]
    return problems


def drift_by_column(contract: Contract, baseline: TableProfile, candidate: TableProfile) -> dict[str, list[str]]:
    """Column to the declared distribution rules the candidate breaks against the baseline. A column that holds is absent."""
    found: dict[str, list[str]] = {}
    for col in contract.columns:
        if col.distribution is None:
            continue
        where = f"{contract.table}.{col.name}"
        if col.name not in baseline.columns:
            found[col.name] = [f"{where}: the baseline holds no profile of this column"]
        elif problems := _column_drift(where, col.distribution, baseline.columns[col.name], candidate.columns[col.name]):
            found[col.name] = problems
    return found


def drift(contract: Contract, baseline: TableProfile, candidate: TableProfile) -> list[str]:
    """Every declared distribution rule the candidate breaks against the baseline."""
    return [problem for problems in drift_by_column(contract, baseline, candidate).values() for problem in problems]


def _is_measurement(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def paired_changes(contract: Contract, column: str, by: Optional[str], baseline: Rows, candidate: Rows) -> dict[str, list[float]]:
    """Group to (candidate - baseline) / baseline of `column` over the keys both versions hold.

    A key counts when its `revision` columns stood still, so a value the source restated is not
    read as drift, and when both sides hold a number and the baseline's is not zero.
    """
    def key(row: dict[str, Any]) -> tuple[Any, ...]:
        return tuple(row[k] for k in contract.key)

    before = {key(row): row for row in baseline}
    changes: dict[str, list[float]] = defaultdict(list)
    for row in candidate:
        was = before.get(key(row))
        if was is None or any(was[r] != row[r] for r in contract.revision):
            continue
        if _is_measurement(was[column]) and was[column] and _is_measurement(row[column]):
            changes[str(row[by]) if by else WHOLE_TABLE].append((row[column] - was[column]) / was[column])
    return changes


def moved_too_many(changes: list[float], limit: float, share: float) -> Optional[str]:
    """What moved, when more than one of `changes` and more than `share` of them are beyond `limit`; None otherwise."""
    moved = [change for change in changes if abs(change) > limit]
    if len(moved) <= max(1, share * len(changes)):
        return None
    return (f"{len(moved)} of the {len(changes)} values both versions hold moved by more than {limit:.0%}, by {statistics.median(moved):+.1%} "
            f"at the median; the rule allows one, or {share:.0%} of them")


def paired_drift(contract: Contract, baseline: Rows, candidate: Rows) -> dict[str, list[str]]:
    """Column to the groups in which too many of the values both versions hold moved beyond the column's `max_paired_shift`."""
    found: dict[str, list[str]] = {}
    for col in contract.columns:
        rule = col.distribution
        if rule is None or rule.max_paired_shift is None or rule.max_paired_moved_share is None:
            continue
        for group, changes in sorted(paired_changes(contract, col.name, rule.by, baseline, candidate).items()):
            if (what := moved_too_many(changes, rule.max_paired_shift, rule.max_paired_moved_share)) is not None:
                place = f"{contract.table}.{col.name}" + ("" if group == WHOLE_TABLE else f" where {rule.by} = {group}")
                found.setdefault(col.name, []).append(f"{place}: {what}")
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Print the profile promotion stores with a version of a table.")
    parser.add_argument("--table", required=True)
    args = parser.parse_args(argv)
    contracts = load_contracts()
    if args.table not in contracts:
        print(f"no contract for {args.table!r}", file=sys.stderr)
        return 2
    con = build()
    try:
        print(json.dumps(json.loads(profile(con, contracts[args.table]).to_json()), indent=2))
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
