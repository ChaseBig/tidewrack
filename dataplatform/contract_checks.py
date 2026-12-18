"""The one generator that turns the data contracts into checks and monitors.

Each table has a YAML contract in dataplatform/contracts/ (the language is dataplatform/contract.py).
`generate(contracts)` returns every check those lines imply. No table has a hand-written check;
adding a line to a contract adds a check.

    python -m dataplatform.contract_checks --warehouse warehouse.duckdb   # run them all
    python -m dataplatform.contract_checks --kind monitor --now 2026-08-22T06:00:00+00:00

Freshness is measured from `--now`, which defaults to the fixed time the synthetic feed is stamped
against (dataplatform.feed.AS_OF), because the feed's timestamps do not move with the wall clock.
Against a live feed the caller passes the current time.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Optional

import duckdb

from dataplatform.contract import (
    Column,
    Consistency,
    Contract,
    Freshness,
    Overdue,
    Reconciliation,
    Reference,
    Rule,
    UniqueSet,
    load_contracts,
)
from dataplatform.feed import AS_OF
from dataplatform.pipeline import build
from dataplatform.sql import identifier, literal

Run = Callable[[duckdb.DuckDBPyConnection], list[str]]


@dataclass(frozen=True)
class Check:
    """One generated check. `run` returns problems; empty means it passed."""

    table: str
    name: str
    kind: str  # "contract" or "monitor"
    owner: str
    run: Run
    waiver: Optional[str] = None  # the Data-Change name that declares a failure of this check accepted

    @property
    def id(self) -> str:
        return f"{self.table}::{self.name}"


def _scalar(con: duckdb.DuckDBPyConnection, sql: str, *params: Any) -> Any:
    row = con.execute(sql, list(params)).fetchone()
    return None if row is None else row[0]


def _shape(c: Contract) -> Run:
    def run(con: duckdb.DuckDBPyConnection) -> list[str]:
        actual = {r[0]: r[1] for r in con.execute(f"DESCRIBE {c.table}").fetchall()}
        declared = {col.name: col.type for col in c.columns}
        problems = [f"{c.table}: column {n} missing" for n in declared if n not in actual]
        problems += [f"{c.table}: column {n} is not in the contract" for n in actual if n not in declared]
        problems += [f"{c.table}.{n}: type {actual[n]}, contract says {t}" for n, t in declared.items() if n in actual and actual[n] != t]
        return problems
    return run


def _column_check(c: Contract, col: Column, what: str, where: str) -> Run:
    def run(con: duckdb.DuckDBPyConnection) -> list[str]:
        try:
            bad = _scalar(con, f"SELECT count(*) FROM {c.table} WHERE {where}")
        except duckdb.Error as exc:
            return [f"{c.table}.{col.name}: cannot check {what}: {str(exc).splitlines()[0]}"]
        return [f"{c.table}.{col.name}: {bad} row(s) {what}"] if bad else []
    return run


def _first_row(con: duckdb.DuckDBPyConnection, c: Contract, source: str, also: tuple[str, ...] = ()) -> str:
    """`column=value` for the first row of `source` in key order, so a failure names a row."""
    names = tuple(dict.fromkeys(c.names_a_row + also))
    if not names:
        return ""
    columns = ", ".join(identifier(n) for n in names)
    row = con.execute(f"SELECT {columns} FROM {source} ORDER BY {columns} LIMIT 1").fetchone() or ()
    return "; first: " + ", ".join(f"{n}={v}" for n, v in zip(names, row, strict=True))


def _unique(c: Contract, columns: tuple[str, ...]) -> Run:
    cols = ", ".join(identifier(k) for k in columns)

    def run(con: duckdb.DuckDBPyConnection) -> list[str]:
        dupes = _scalar(con, f"SELECT count(*) FROM (SELECT {cols} FROM {c.table} GROUP BY ALL HAVING count(*) > 1)")
        return [f"{c.table}: {dupes} key value(s) of ({', '.join(columns)}) appear more than once"] if dupes else []
    return run


def _no_rows(c: Contract, what: str, source: str, describe: Callable[[int], str], also: tuple[str, ...] = ()) -> Run:
    """A check that passes when `source`, a subquery over the table's rows, is empty, and names its first row when it is not."""
    def run(con: duckdb.DuckDBPyConnection) -> list[str]:
        try:
            rows = _scalar(con, f"SELECT count(*) FROM {source}")
            return [describe(rows) + _first_row(con, c, source, also)] if rows else []
        except duckdb.Error as exc:
            return [f"{c.table}: cannot check {what}: {str(exc).splitlines()[0]}"]
    return run


def _unique_set(c: Contract, unique: UniqueSet) -> Run:
    cols = ", ".join(identifier(k) for k in unique.columns)
    repeated = f"(SELECT * FROM {c.table} QUALIFY count(*) OVER (PARTITION BY {cols}) > 1)"
    return _no_rows(c, unique.name, repeated, lambda n: f"{c.table}: {n} row(s) share a {unique.name} ({', '.join(unique.columns)}) with another row")


def _rule(c: Contract, rule: Rule) -> Run:
    broken = f"(SELECT * FROM {c.table} WHERE ({rule.expect}) IS NOT TRUE)"
    return _no_rows(c, rule.name, broken, lambda n: f"{c.table}: {n} row(s) break {rule.name} ({rule.expect})")


def _references(c: Contract, col: Column, target: Reference) -> Run:
    q = identifier(col.name)
    orphans = f"(SELECT * FROM {c.table} this WHERE {q} IS NOT NULL AND NOT EXISTS (SELECT 1 FROM {target.table} other WHERE other.{identifier(target.column)} = this.{q}))"
    return _no_rows(c, f"{col.name} references", orphans, lambda n: f"{c.table}.{col.name}: {n} row(s) hold a value {target.table}.{target.column} does not", (col.name,))


def _consistent_with(c: Contract, rule: Consistency) -> Run:
    join = " AND ".join(f"other.{identifier(k)} = this.{identifier(k)}" for k in rule.on)
    broken = f"(SELECT this.* FROM {c.table} this JOIN {rule.table} other ON {join} WHERE ({rule.expect}) IS NOT TRUE)"
    return _no_rows(c, rule.name, broken, lambda n: f"{c.table}: {n} row(s) break {rule.name} against {rule.table} ({rule.expect})", rule.on)


def _reconciles_with(c: Contract, rule: Reconciliation) -> Run:
    join = " AND ".join(f"other.{identifier(k)} = this.{identifier(k)}" for k in rule.on)
    broken = f"(SELECT this.* FROM {c.table} this LEFT JOIN {rule.table} other ON {join} GROUP BY ALL HAVING ({rule.expect}) IS NOT TRUE)"
    return _no_rows(c, rule.name, broken, lambda n: f"{c.table}: {n} row(s) break {rule.name} against their rows in {rule.table} ({rule.expect})", rule.on)


def _source_fields(c: Contract) -> Run:
    """Every delivered record carries exactly the fields the contract declares, null or not."""
    raw = identifier(c.raw_record or "")
    declared = ", ".join(f"({literal(name)})" for name in sorted(c.source_fields))
    missing = f"SELECT d.field, count(*) FROM {c.table}, (VALUES {declared}) d(field) WHERE NOT list_contains(json_keys({raw}), d.field) GROUP BY d.field ORDER BY d.field"
    unknown = f"SELECT field, count(*) FROM (SELECT unnest(json_keys({raw})) AS field FROM {c.table}) WHERE field NOT IN (SELECT field FROM (VALUES {declared}) d(field)) GROUP BY field ORDER BY field"

    def records(con: duckdb.DuckDBPyConnection, field: str, carried: bool) -> str:
        return _first_row(con, c, f"(SELECT * FROM {c.table} WHERE {'' if carried else 'NOT '}list_contains(json_keys({raw}), {literal(field)}))")

    def run(con: duckdb.DuckDBPyConnection) -> list[str]:
        problems = [f"{c.table}: {n} record(s) lack the field {field}{records(con, field, False)}" for field, n in con.execute(missing).fetchall()]
        problems += [f"{c.table}: {n} record(s) carry the field {field}, which the contract does not declare{records(con, field, True)}" for field, n in con.execute(unknown).fetchall()]
        return problems
    return run


def _quarantine_empty(c: Contract, quarantine: Contract) -> Run:
    return _no_rows(quarantine, "quarantine", quarantine.table, lambda n: f"{c.table}: {n} row(s) set aside in {quarantine.table}")


def _volume(c: Contract) -> Run:
    def run(con: duckdb.DuckDBPyConnection) -> list[str]:
        n = _scalar(con, f"SELECT count(*) FROM {c.table}")
        return [] if c.min_rows <= n <= c.max_rows else [f"{c.table}: {n} rows, expected {c.min_rows} to {c.max_rows}"]
    return run


def _stamp(column: str) -> str:
    """The column as a timestamp, whether it is one or the ISO text a feed delivers."""
    return f"CAST(replace(CAST({identifier(column)} AS VARCHAR), 'Z', '') AS TIMESTAMP)"


def _freshness(c: Contract, rule: Freshness, now: datetime) -> Run:
    """Counts the rows inside the age limit. The newest row alone says nothing: one fresh row would hide a feed that stopped."""
    stamp = _stamp(rule.column)
    oldest_fresh, newest_allowed = now - timedelta(hours=rule.max_age_hours), now + timedelta(minutes=rule.max_future_skew_minutes)
    ages = f"SELECT count(*), count(*) FILTER (WHERE {stamp} >= ?), count(*) FILTER (WHERE {stamp} > ?), max({stamp}) FROM {c.table}"

    def run(con: duckdb.DuckDBPyConnection) -> list[str]:
        rows, fresh, ahead, newest = con.execute(ages, [oldest_fresh.replace(tzinfo=None), newest_allowed.replace(tzinfo=None)]).fetchall()[0]
        if not rows:
            return [f"{c.table}: no rows, so no freshness"]
        problems = []
        if fresh < rule.min_fresh_rows:
            problems.append(f"{c.table}: {fresh} of {rows} rows have {rule.column} within {rule.max_age_hours:g} hours of {now:%Y-%m-%d %H:%M}; the contract needs {rule.min_fresh_rows}")
        if ahead:
            problems.append(f"{c.table}: {ahead} row(s) have {rule.column} more than {rule.max_future_skew_minutes:g} minutes after {now:%Y-%m-%d %H:%M}; the newest is {newest}")
        return problems
    return run


def _overdue(c: Contract, rule: Overdue, now: datetime) -> Run:
    oldest_allowed = (now - timedelta(hours=rule.max_age_hours)).replace(tzinfo=None)
    waiting = f"(SELECT * FROM {c.table} WHERE ({rule.where}) AND {_stamp(rule.column)} < TIMESTAMP {literal(f'{oldest_allowed:%Y-%m-%d %H:%M:%S}')})"
    return _no_rows(
        c, "overdue", waiting,
        lambda n: f"{c.table}: {n} row(s) where {rule.where} have {rule.column} more than {rule.max_age_hours:g} hours before {now:%Y-%m-%d %H:%M}",
        (rule.column,),
    )


def generate(contracts: dict[str, Contract], now: datetime = AS_OF) -> list[Check]:
    """Every check and monitor the contracts declare."""
    checks: list[Check] = []
    for c in contracts.values():
        def add(name: str, kind: str, run: Run, waiver: Optional[str] = None, _c: Contract = c) -> None:
            checks.append(Check(_c.table, name, kind, _c.owner, run, waiver))

        add("columns_and_types", "contract", _shape(c))
        if c.key:
            add("unique_key", "contract", _unique(c, c.key))
        for unique in c.unique:
            add(f"unique_{unique.name}", "contract", _unique_set(c, unique))
        for rule in c.rules:
            add(f"rule_{rule.name}", "contract", _rule(c, rule))
        for consistency in c.consistent_with:
            add(f"consistent_with_{consistency.name}", "contract", _consistent_with(c, consistency))
        for reconciliation in c.reconciles_with:
            add(f"reconciles_with_{reconciliation.name}", "contract", _reconciles_with(c, reconciliation))
        if c.raw_record:
            add("source_fields", "contract", _source_fields(c))
        if c.quarantine:
            add("quarantine_empty", "contract", _quarantine_empty(c, contracts[c.quarantine]), waiver=f"{c.quarantine}.rows")
        for col in c.columns:
            q = identifier(col.name)
            if not col.nullable:
                add(f"{col.name}_not_null", "contract", _column_check(c, col, "null", f"{q} IS NULL"))
            if col.allowed:
                values = ", ".join(literal(v) for v in col.allowed)
                add(f"{col.name}_allowed_values", "contract", _column_check(c, col, f"outside {list(col.allowed)}", f"{q} IS NOT NULL AND {q} NOT IN ({values})"))
            if col.pattern:
                add(f"{col.name}_pattern", "contract", _column_check(c, col, f"not matching {col.pattern}", f"{q} IS NOT NULL AND NOT regexp_full_match(CAST({q} AS VARCHAR), {literal(col.pattern)})"))
            if col.min is not None:
                add(f"{col.name}_min", "contract", _column_check(c, col, f"below {col.min}", f"{q} < {col.min}"))
            if col.max is not None:
                add(f"{col.name}_max", "contract", _column_check(c, col, f"above {col.max}", f"{q} > {col.max}"))
            if col.references:
                add(f"{col.name}_references", "contract", _references(c, col, col.references))
        add("volume", "monitor", _volume(c))
        if c.freshness:
            add("freshness", "monitor", _freshness(c, c.freshness, now))
        if c.overdue:
            add("overdue", "monitor", _overdue(c, c.overdue, now))
    return checks


def run_all(con: duckdb.DuckDBPyConnection, checks: list[Check], kind: Optional[str] = None) -> dict[str, list[str]]:
    """Problems by check id, for the checks that failed."""
    out: dict[str, list[str]] = {}
    for check in checks:
        if kind is None or check.kind == kind:
            problems = check.run(con)
            if problems:
                out[check.id] = problems
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run every check the data contracts generate.")
    parser.add_argument("--warehouse", type=Path, help="DuckDB file from `python -m dataplatform.pipeline` (default: build in memory)")
    parser.add_argument("--kind", choices=["contract", "monitor"], help="only this kind")
    parser.add_argument("--now", type=datetime.fromisoformat, default=AS_OF, help="the time freshness is measured from, ISO 8601 (default: the synthetic feed's fixed build time)")
    args = parser.parse_args(argv)
    con = duckdb.connect(str(args.warehouse), read_only=True) if args.warehouse else build()
    checks = generate(load_contracts(), now=args.now)
    failed = run_all(con, checks, args.kind)
    for check_id, problems in failed.items():
        print(f"FAIL {check_id}: {problems[0]}")
    print(f"{len([c for c in checks if args.kind in (None, c.kind)]) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
