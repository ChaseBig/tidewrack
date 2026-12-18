"""Diff the data a code change produces: silver and gold tables at the base commit against the working tree.

    python -m dataplatform.diff --base origin/main --markdown data-diff.md --json data-diff.json

What it compares, exactly: the base commit's code builds its tables in a throwaway git worktree,
the working tree's code builds its own, and the two are compared table by table. Rows are matched
on the key in each table's contract. The report gives row counts, added and removed keys, every
changed value, and for each column that moved its count, nulls, distinct values, mean, median and
99th percentile on both sides. The tables are every silver and gold table whose contract declares
no direct or identifier column, so no raw identifier is printed.

What it cannot see: a change in incoming data. Both sides build from the same day of the synthetic
feed, so this is a check on code. Promotion judges a candidate built from newer data
(dataplatform/promote.py). Each side builds the feed with its own code, and the report says when
the two feeds differ, since a difference below may then come from the generator and not the SQL.

A change is allowed only when a commit between base and HEAD declares it with a trailer and a reason:

    Data-Change: gold_biomarker_summary.mean_of_numeric glucose now uses the lab's own factor
    Data-Change: gold_member_summary.rows new members from the second lab
    Data-Change: silver_results.value [distribution] the lab recalibrated its glucose assay

`<table>.<column>` allows changed values in that column (and an added or dropped column);
`<table>.rows` allows added or removed keys, and a table the base does not have. Anything else
fails the run. The author writes the trailer, so a reviewer is what checks the reason.

A trailer waives the keyed diff and nothing else. Promotion has five more requirements a trailer
can waive, and it must name them in brackets: `[distribution]`, `[volume_change]`, `[quarantine]`,
`[tier]` (a contract whose tier is lower than the live version's), `[terms]` (a contract whose
key, revision columns, row-count limit or distribution limits differ from the live version's), or
several, `[data_diff, distribution]`. This command reads the keyed-diff trailers only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

from dataplatform.contract import load_contracts
from dataplatform.feed import build_feed
from dataplatform.pipeline import GOLD, SILVER, build, json_rows
from dataplatform.policy import RAW

ROOT = Path(__file__).resolve().parents[1]
FEED = "_feed"  # the snapshot entry that holds the feed's fingerprint; no table starts with an underscore
# The requirements of promotion a Data-Change trailer can waive. A trailer that names none waives the first.
KEYED_DIFF = "data_diff"
WAIVABLE = (KEYED_DIFF, "distribution", "volume_change", "quarantine", "tier", "terms")
Allowances = dict[str, dict[str, str]]  # requirement to `table.column` (or `table.rows`) to the reason its trailer gives
TRAILER = re.compile(r"^\s*([a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*)(?:\s+\[([^\]]*)\])?(?:\s+(.*))?$")
SHOWN = 5


def diffed_tables() -> list[str]:
    """Silver and gold tables that hold no direct or identifier column, so their values may be printed."""
    contracts = load_contracts()
    return [t for t in (*SILVER, *GOLD) if not any(col.phi in RAW for col in contracts[t].columns)]


def snapshot(faults: frozenset[str] = frozenset()) -> dict[str, Any]:
    """Every diffed table as JSON-ready rows, and a fingerprint of the feed they were built from. Dates become ISO text."""
    feed = build_feed(faults)
    con = build(faults, feed=feed)
    try:
        out: dict[str, Any] = {t: json_rows(con, t) for t in diffed_tables()}
    finally:
        con.close()
    out[FEED] = hashlib.sha256(json.dumps(feed.bronze, sort_keys=True).encode()).hexdigest()
    return out


@dataclass(frozen=True)
class ColumnSummary:
    """One column of one side: how many values, and for numbers where they sit."""

    count: int
    nulls: int
    distinct: int
    mean: Optional[float] = None
    p50: Optional[float] = None
    p99: Optional[float] = None


def _percentile(ordered: list[float], share: float) -> float:
    """The smallest value with at least `share` of the values at or below it."""
    return ordered[max(math.ceil(share * len(ordered)) - 1, 0)]


def summarize(table_rows: list[dict[str, Any]]) -> dict[str, ColumnSummary]:
    out: dict[str, ColumnSummary] = {}
    for column in sorted({c for r in table_rows for c in r}):
        values = [r.get(column) for r in table_rows]
        present = [v for v in values if v is not None]
        numbers = sorted(float(v) for v in present if isinstance(v, (int, float)) and not isinstance(v, bool))
        stats = (round(sum(numbers) / len(numbers), 6), _percentile(numbers, 0.5), _percentile(numbers, 0.99)) if numbers and len(numbers) == len(present) else (None, None, None)
        out[column] = ColumnSummary(len(values), len(values) - len(present), len({json.dumps(v, sort_keys=True) for v in present}), *stats)
    return out


@dataclass
class TableDiff:
    table: str
    base_rows: int
    head_rows: int
    added: list[tuple[Any, ...]] = field(default_factory=list)
    removed: list[tuple[Any, ...]] = field(default_factory=list)
    columns_added: list[str] = field(default_factory=list)
    columns_removed: list[str] = field(default_factory=list)
    changed: dict[str, list[tuple[tuple[Any, ...], Any, Any]]] = field(default_factory=dict)
    summaries: dict[str, tuple[Optional[ColumnSummary], Optional[ColumnSummary]]] = field(default_factory=dict)  # column to (base, head), for the columns whose summary moved

    @property
    def clean(self) -> bool:
        return not (self.added or self.removed or self.columns_added or self.columns_removed or self.changed)


def _equal(a: Any, b: Any) -> bool:
    if isinstance(a, float) and isinstance(b, (int, float)) or isinstance(b, float) and isinstance(a, (int, float)):
        return math.isclose(float(a), float(b), rel_tol=0, abs_tol=1e-9)
    return bool(a == b)


def diff_table(table: str, key: tuple[str, ...], base: list[dict[str, Any]], head: list[dict[str, Any]]) -> TableDiff:
    """Rows matched on `key`, the contract's key. A table with no key has no rows to match and is refused."""
    if not key:
        raise ValueError(f"{table} has no key in its contract, so its rows cannot be matched between two builds")
    old = {tuple(r.get(k) for k in key): r for r in base}
    new = {tuple(r.get(k) for k in key): r for r in head}
    d = TableDiff(table, len(base), len(head))
    d.added = sorted(set(new) - set(old), key=str)
    d.removed = sorted(set(old) - set(new), key=str)
    old_cols = {c for r in base for c in r}
    new_cols = {c for r in head for c in r}
    d.columns_added = sorted(new_cols - old_cols) if base else []
    d.columns_removed = sorted(old_cols - new_cols) if head else []
    for k in sorted(set(old) & set(new), key=str):
        for column in sorted((old_cols & new_cols) - set(key)):
            a, b = old[k].get(column), new[k].get(column)
            if not _equal(a, b):
                d.changed.setdefault(column, []).append((k, a, b))
    before, after = summarize(base), summarize(head)
    d.summaries = {c: (before.get(c), after.get(c)) for c in sorted(set(before) | set(after)) if before.get(c) != after.get(c)}
    return d


def diff_all(base: dict[str, Any], head: dict[str, Any]) -> list[TableDiff]:
    """One diff per table either side holds, keyed by the working tree's contracts."""
    contracts = load_contracts()
    tables = sorted((set(base) | set(head)) - {FEED})
    return [diff_table(t, contracts[t].key, base.get(t, []), head.get(t, [])) for t in tables]


def parse_trailers(text: str) -> Allowances:
    """The allowances Data-Change trailer values declare, by the requirement each waives.

    Raises ValueError for a trailer with no reason, or one that names a requirement no trailer can waive.
    """
    out: Allowances = {}
    for line in text.splitlines():
        m = TRAILER.match(line)
        if not m:
            continue
        name, waives, reason = m.group(1), [w.strip() for w in (m.group(2) or KEYED_DIFF).split(",")], (m.group(3) or "").strip()
        unknown = sorted(set(waives) - set(WAIVABLE))
        if unknown:
            raise ValueError(f"Data-Change: {name} names [{', '.join(unknown)}]; a trailer can waive {', '.join(WAIVABLE)}")
        if not reason:
            raise ValueError(f"Data-Change: {name} gives no reason; write what changed and why after the name")
        for requirement in waives:
            out.setdefault(requirement, {})[name] = reason
    return out


def changes(diffs: list[TableDiff]) -> dict[str, str]:
    """Every change found, by the `table.column` or `table.rows` name a Data-Change trailer must give to allow it."""
    found: dict[str, str] = {}
    for d in diffs:
        rows = [f"{len(keys)} row(s) {what}" for keys, what in ((d.added, "added"), (d.removed, "removed")) if keys]
        if rows:
            found[f"{d.table}.rows"] = f"{d.table}: {' and '.join(rows)}"
        for column in d.columns_added + d.columns_removed:
            found[f"{d.table}.{column}"] = f"{d.table}: column {column} {'added' if column in d.columns_added else 'dropped'}"
        for column, moved in d.changed.items():
            k, a, b = moved[0]
            found[f"{d.table}.{column}"] = f"{d.table}.{column}: {len(moved)} value(s) changed (first: {k} {a!r} -> {b!r})"
    return found


def undeclared(found: dict[str, str], allow: dict[str, str], waives: str = KEYED_DIFF) -> list[str]:
    """The changes in `found`, by Data-Change name, that no allowance for the requirement `waives` covers."""
    trailer = "" if waives == KEYED_DIFF else f" [{waives}]"
    return [f"{what}, and no Data-Change: {name}{trailer} trailer" for name, what in found.items() if name not in allow]


def violations(diffs: list[TableDiff], allow: dict[str, str]) -> list[str]:
    """The changes no Data-Change trailer allows."""
    return undeclared(changes(diffs), allow)


def _git(*args: str, cwd: Path = ROOT) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)


def trailers(base: str, cwd: Path = ROOT) -> Allowances:
    """Data-Change trailers on the commits in base..HEAD. Raises RuntimeError when git cannot say."""
    log = _git("log", "--format=%(trailers:key=Data-Change,valueonly)", f"{base}..HEAD", cwd=cwd)
    if log.returncode != 0:
        raise RuntimeError(f"git log {base}..HEAD failed: {log.stderr.strip()}")
    return parse_trailers(log.stdout)


def trailers_since(commit: str, cwd: Path = ROOT) -> Allowances:
    """Data-Change trailers on the commits after `commit`. Raises RuntimeError when HEAD does not descend from it."""
    if _git("merge-base", "--is-ancestor", commit, "HEAD", cwd=cwd).returncode != 0:
        raise RuntimeError(f"commit {commit} is not an ancestor of HEAD, so the commits since it cannot be read for Data-Change trailers")
    return trailers(commit, cwd)


def snapshot_at(ref: str, cwd: Path = ROOT) -> Optional[dict[str, Any]]:
    """The tables at `ref`, built by that commit's own code. None when the commit has no data layer."""
    sha = _git("rev-parse", "--verify", f"{ref}^{{commit}}", cwd=cwd)
    if sha.returncode != 0:
        raise RuntimeError(f"unknown ref {ref!r}: {sha.stderr.strip()}")
    if _git("cat-file", "-e", f"{sha.stdout.strip()}:dataplatform/diff.py", cwd=cwd).returncode != 0:
        return None
    with tempfile.TemporaryDirectory(prefix="data-diff-") as tmp:
        work = Path(tmp) / "base"
        add = _git("worktree", "add", "--detach", str(work), sha.stdout.strip(), cwd=cwd)
        if add.returncode != 0:
            raise RuntimeError(f"git worktree add failed: {add.stderr.strip()}")
        try:
            out = Path(tmp) / "tables.json"
            run = subprocess.run([sys.executable, "-m", "dataplatform.diff", "--dump", str(out)], cwd=work, capture_output=True, text=True, check=False)
            if run.returncode != 0:
                raise RuntimeError(f"building the tables at {ref} failed: {(run.stderr or run.stdout).strip().splitlines()[-1:]}")
            data: dict[str, Any] = json.loads(out.read_text(encoding="utf-8"))
            return data
        finally:
            _git("worktree", "remove", "--force", str(work), cwd=cwd)


def _cell(summary: Optional[ColumnSummary]) -> str:
    if summary is None:
        return "absent"
    numbers = f", mean {summary.mean:g}, p50 {summary.p50:g}, p99 {summary.p99:g}" if summary.mean is not None else ""
    return f"{summary.count} values, {summary.nulls} null, {summary.distinct} distinct{numbers}"


def render(diffs: list[TableDiff], problems: list[str], allow: dict[str, str], base: str, same_feed: Optional[bool]) -> str:
    lines = [f"# Data diff against {base}", ""]
    if same_feed is None:
        lines += [f"{base} records no feed fingerprint, so this report cannot say whether the two sides built from the same feed.", ""]
    elif not same_feed:
        lines += ["The two sides built from different feeds: the generator or the feed code changed. A difference below may come from the data and not the SQL.", ""]
    lines += ["| Table | Rows (base to head) | Added | Removed | Changed columns |", "|---|---|---|---|---|"]
    for d in diffs:
        changed = ", ".join(f"{c} ({len(v)})" for c, v in d.changed.items()) or "none"
        lines.append(f"| {d.table} | {d.base_rows} to {d.head_rows} | {len(d.added)} | {len(d.removed)} | {changed} |")
    for d in diffs:
        for column, moved in d.changed.items():
            lines += ["", f"`{d.table}.{column}`" + (f" allowed: {allow[f'{d.table}.{column}']}" if f"{d.table}.{column}" in allow else "")]
            lines += [f"- {k}: {a!r} -> {b!r}" for k, a, b in moved[:SHOWN]]
    moved_columns = [(d.table, column, before, after) for d in diffs for column, (before, after) in d.summaries.items()]
    if moved_columns:
        lines += ["", "| Column whose summary moved | Base | Head |", "|---|---|---|"]
        lines += [f"| {table}.{column} | {_cell(before)} | {_cell(after)} |" for table, column, before, after in moved_columns]
    lines += ["", "**FAIL**" if problems else "**PASS**"] + [f"- {p}" for p in problems]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Diff silver and gold tables between a base commit and the working tree.")
    parser.add_argument("--base", default="origin/main")
    parser.add_argument("--head-fault", action="append", default=[], help="build HEAD with a planted data fault (demo)")
    parser.add_argument("--markdown", type=Path)
    parser.add_argument("--json", type=Path)
    parser.add_argument("--dump", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.dump:
        args.dump.write_text(json.dumps(snapshot()), encoding="utf-8")
        return 0
    try:
        base = snapshot_at(args.base)
        allow = trailers(args.base).get(KEYED_DIFF, {})
    except (RuntimeError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 2
    if base is None:
        print(f"{args.base} has no data layer; nothing to compare")
        return 0
    head = snapshot(frozenset(args.head_fault))
    diffs = diff_all(base, head)
    problems = violations(diffs, allow)
    text = render(diffs, problems, allow, args.base, base[FEED] == head[FEED] if FEED in base else None)
    print(text)
    if args.markdown:
        args.markdown.write_text(text, encoding="utf-8")
    if args.json:
        payload = {"base": args.base, "ok": not problems, "violations": problems, "tables": {
            d.table: {"clean": d.clean, "changed": sorted(d.changed), "summaries": {c: [b and asdict(b), h and asdict(h)] for c, (b, h) in d.summaries.items()}}
            for d in diffs
        }}
        args.json.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
