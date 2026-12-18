"""Column lineage, derived by running the pipeline, and alert routing to owners.

    python -m dataplatform.lineage --column bronze_results.unit   # what reads this column, and who owns it
    python -m dataplatform.lineage --table silver_results         # who to page when a check on this table fails

Nobody writes the lineage down. For each bronze, vault and silver column, `derive()` sets the column
to NULL, rebuilds everything downstream, and records which vault, silver and gold columns changed. A
column that feeds a join or a filter shows up as well as one whose value is copied, which is
what an alert needs: everyone whose numbers would move. Only the statements that read the nulled
table, directly or through another statement, are rebuilt; DuckDB's own parser lists the tables
each statement reads. A statement it cannot list, or one that reads a name that is neither an input
nor another statement (a view hides what it reads), is rebuilt every time.

Limit: a column whose change leaves every downstream value the same (a tie-breaker that never
decides anything in this data) does not appear.
"""

from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from dataclasses import dataclass
from functools import cached_property, lru_cache
from typing import Any

import duckdb

from dataplatform.contract import Contract, load_contracts
from dataplatform.faults import check_faults
from dataplatform.feed import build_feed
from dataplatform.pipeline import BRONZE, GOLD, SILVER, VAULT, build_layer, gold_sql, load_bronze, silver_sql, staged_sql


def _profile(con: duckdb.DuckDBPyConnection, tables: tuple[str, ...]) -> dict[str, Any]:
    """Per table, the row count; per table.column, a sum of value hashes. Order-free, so reordered rows compare equal."""
    out: dict[str, Any] = {}
    for table in tables:
        names = [d[0] for d in con.execute(f"DESCRIBE {table}").fetchall()]
        sums = ", ".join(f'sum(CAST(hash("{n}") AS HUGEINT))' for n in names)
        row = con.execute(f"SELECT count(*), {sums} FROM {table}").fetchone() or ()
        out[table] = row[0]
        for name, value in zip(names, row[1:], strict=True):
            out[f"{table}.{name}"] = value
    return out


def _changed(before: dict[str, Any], after: dict[str, Any], tables: tuple[str, ...]) -> set[str]:
    changed: set[str] = set()
    for table in tables:
        columns = [k for k in before if k.startswith(f"{table}.")]
        if before[table] != after.get(table):
            changed.update(columns)
            continue
        changed.update(c for c in columns if before[c] != after.get(c))
    return changed


def statement_reads(sql: str) -> frozenset[str] | None:
    """The tables a statement reads, as DuckDB's own parser lists them, in lower case; None when it cannot list them.

    DuckDB resolves names without regard to case, so `Silver_Results` is `silver_results`. Listing also
    binds functions, so an unknown macro or a missing file fails here just as a syntax error does.
    """
    try:
        return frozenset(name.lower() for name in duckdb.get_table_names(sql))
    except duckdb.Error:
        return None


@dataclass(frozen=True)
class Rebuild:
    """Statements run in order after an input changes. `staged` ones make temporary tables, as `build_silver` does.

    `sources` are the tables that exist before the statements run.
    """

    staged: dict[str, str]
    tables: dict[str, str]
    sources: frozenset[str]

    def run(self, con: duckdb.DuckDBPyConnection) -> None:
        build_layer(con, self.staged, temporary=True)
        build_layer(con, self.tables)

    @cached_property
    def _reads(self) -> dict[str, frozenset[str] | None]:
        """Per statement, in lower case, the tables it reads; None when they cannot be known.

        A name that is neither a source nor a statement here (a view, say) hides what it reads, so the
        statement is treated as one the parser cannot read.
        """
        known = {name.lower() for name in (*self.sources, *self.staged, *self.tables)}
        reads: dict[str, frozenset[str] | None] = {}
        for name, sql in {**self.staged, **self.tables}.items():
            inputs = statement_reads(sql)
            reads[name.lower()] = inputs if inputs is not None and inputs <= known else None
        return reads

    def reached_from(self, table: str) -> Rebuild:
        """Only the statements whose table can change when `table` does: those that read it, or read one that does.

        A statement whose reads cannot be known is kept, so what it reads is never guessed.
        """
        reached = {table.lower()}
        grown = True
        while grown:
            grown = False
            for name, inputs in self._reads.items():
                if name not in reached and (inputs is None or inputs & reached):
                    reached.add(name)
                    grown = True
        return Rebuild(
            {n: s for n, s in self.staged.items() if n.lower() in reached},
            {n: s for n, s in self.tables.items() if n.lower() in reached},
            self.sources,
        )


def _null_each_column(
    con: duckdb.DuckDBPyConnection,
    table: str,
    columns: list[tuple[str, str]],
    rebuild: Rebuild,
    candidates: tuple[str, ...],
    baseline: dict[str, Any],
) -> dict[str, frozenset[str]]:
    """Set each (name, type) column of `table` to NULL in turn, rebuild, and record which `candidates` columns changed.

    Every table `rebuild` does not make must already hold its baseline rows, so the table and what
    `rebuild` makes are put back to theirs before returning.
    """
    if not columns:
        return {}
    profiled = tuple(t for t in candidates if t in rebuild.tables)
    edges: dict[str, frozenset[str]] = {}
    for name, kind in columns:
        con.execute(f"CREATE OR REPLACE TABLE {table} AS SELECT * REPLACE (CAST(NULL AS {kind}) AS {name}) FROM pristine_{table}")
        rebuild.run(con)
        edges[f"{table}.{name}"] = frozenset(_changed(baseline, _profile(con, profiled), profiled))
    con.execute(f"CREATE OR REPLACE TABLE {table} AS SELECT * FROM pristine_{table}")
    rebuild.run(con)
    return edges


def _chosen(table: str, columns: list[tuple[str, str]], only: frozenset[str] | None) -> list[tuple[str, str]]:
    """The (name, type) columns of `table` that `only` names, or all of them without it."""
    return [(name, kind) for name, kind in columns if only is None or f"{table}.{name}" in only]


@lru_cache(maxsize=16)
def derive(faults: frozenset[str] = frozenset(), only: frozenset[str] | None = None, prune: bool = True) -> dict[str, frozenset[str]]:
    """upstream `table.column` to the silver and gold columns that change when it does.

    `only` limits the run to those upstream columns, which is faster when a check needs a few.
    `prune` rebuilds only the statements that read the nulled table, directly or through another
    statement; the rest cannot change. `prune=False` rebuilds every statement each time, and is
    kept as the reference the pruned run is proved equal to (tests/dataplatform/test_lineage_pruning.py).
    """
    check_faults(faults)
    feed = build_feed(faults)
    con = duckdb.connect()
    load_bronze(con, feed.bronze)
    for table in BRONZE:
        con.execute(f"CREATE TABLE pristine_{table} AS SELECT * FROM {table}")
    contracts = load_contracts()
    built_from_bronze = VAULT + SILVER
    from_bronze = Rebuild(staged_sql(faults), {**silver_sql(faults), **gold_sql(faults)}, frozenset(BRONZE))
    from_silver = Rebuild({}, gold_sql(faults), frozenset(built_from_bronze))
    from_bronze.run(con)
    for table in built_from_bronze:
        con.execute(f"CREATE TABLE pristine_{table} AS SELECT * FROM {table}")
    downstream = built_from_bronze + GOLD
    baseline = _profile(con, downstream)
    edges: dict[str, frozenset[str]] = {}
    for table in BRONZE:
        columns = _chosen(table, [(col.name, col.type) for col in contracts[table].columns], only)
        rebuild = from_bronze.reached_from(table) if prune else from_bronze
        edges |= _null_each_column(con, table, columns, rebuild, downstream, baseline)
    for table in built_from_bronze:
        columns = _chosen(table, [(name, kind) for name, kind, *_ in con.execute(f"DESCRIBE pristine_{table}").fetchall()], only)
        rebuild = from_silver.reached_from(table) if prune else from_silver
        edges |= _null_each_column(con, table, columns, rebuild, GOLD, baseline)
    con.close()
    return edges


def downstream_columns(column: str, edges: dict[str, frozenset[str]]) -> list[str]:
    if column not in edges:
        raise KeyError(f"no lineage for {column!r}; known upstream columns: {len(edges)} in bronze and silver")
    return sorted(edges[column])


def downstream_tables(table: str, edges: dict[str, frozenset[str]]) -> list[str]:
    reached = {c.split(".", 1)[0] for col, outs in edges.items() if col.split(".", 1)[0] == table for c in outs}
    reached.discard(table)
    return sorted(reached)


@lru_cache(maxsize=16)
def table_lineage(faults: frozenset[str] = frozenset()) -> dict[str, frozenset[str]]:
    """Bronze or silver table to the tables that change when any of its columns does."""
    edges = derive(faults)
    return {table: frozenset(downstream_tables(table, edges)) for table in (*BRONZE, *VAULT, *SILVER)}


def upstream_tables(table: str, tables: dict[str, frozenset[str]]) -> list[str]:
    """Bronze and silver tables that move this table, from `table_lineage()`."""
    return sorted(t for t, outs in tables.items() if table in outs)


@dataclass(frozen=True)
class Route:
    table: str
    owner: str
    notify: tuple[tuple[str, str], ...]  # (downstream table, its owner)


def route(table: str, edges: dict[str, frozenset[str]], contracts: dict[str, Contract]) -> Route:
    """Who owns a failing table, and the owners of every table whose numbers it moves."""
    if table not in contracts:
        raise KeyError(f"no contract for {table!r}")
    return Route(table, contracts[table].owner, tuple((t, contracts[t].owner) for t in downstream_tables(table, edges)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Show what reads a column, or who to route a failing table to.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--column", help="bronze or silver column, as table.column")
    group.add_argument("--table", help="table whose check failed")
    args = parser.parse_args(argv)
    edges = derive()
    contracts = load_contracts()
    try:
        if args.column:
            cols = downstream_columns(args.column, edges)
            by_table: dict[str, list[str]] = defaultdict(list)
            for c in cols:
                t, _, name = c.partition(".")
                by_table[t].append(name)
            print(f"{args.column} feeds {len(cols)} column(s) in {len(by_table)} table(s)")
            for t in sorted(by_table):
                print(f"  {t:<24} owner {contracts[t].owner:<20} {', '.join(by_table[t])}")
        else:
            r = route(args.table, edges, contracts)
            print(f"page {r.owner} (owns {r.table})")
            for t, owner in r.notify:
                print(f"  notify {owner:<20} downstream: {t}")
    except KeyError as exc:
        print(exc.args[0], file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
