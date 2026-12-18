"""Every table a planted data fault moves, and the requirement that refuses to promote it.

    python -m dataplatform.promotion_matrix

For each fault in the platform's own code (dataplatform.faults.CODE_FAULTS), the tables whose rows
differ from the clean build, or for a fault that changes the event registry and no row, every
table that reads events, are promoted into an empty warehouse with every owner's sign-off given, which is the most a person
can declare. A cell reads "refused by <requirements>" or "promoted". The control is the clean
build, which must promote every table, so a gate that refuses everything cannot pass for one that
works. Exit 1 when a cell reads "promoted" or the control is refused.
"""

from __future__ import annotations

import sys
import tempfile
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from dataplatform.contract import load_contracts
from dataplatform.faults import CODE_FAULTS
from dataplatform.lineage import table_lineage, upstream_tables
from dataplatform.pipeline import BRONZE, GOLD, SILVER, VAULT, build, rows
from dataplatform.policy import EVENTS_TABLE
from dataplatform.promote import Decision, promote_set
from dataplatform.tracking import load_registry

TABLES = (*BRONZE, *VAULT, *SILVER, *GOLD)
PROMOTED = "promoted"


@dataclass(frozen=True)
class Cell:
    fault: str
    table: str
    outcome: str  # PROMOTED, or "refused by <requirements>"


def _outcome(decision: Decision) -> str:
    return PROMOTED if decision.ok else f"refused by {', '.join(decision.refused_by)}"


def _table_rows(faults: frozenset[str]) -> dict[str, list[dict[str, Any]]]:
    """Every table's rows in a build with `faults` planted."""
    con = build(faults)
    try:
        return {table: rows(con, table) for table in TABLES}
    finally:
        con.close()


@lru_cache(maxsize=1)
def _clean_rows() -> dict[str, list[dict[str, Any]]]:
    """The clean build's rows, built once: every fault is compared with the same build."""
    return _table_rows(frozenset())


def moved_tables(fault: str) -> list[str]:
    """The tables whose rows the fault changes."""
    faulty = _table_rows(frozenset({fault}))
    return [table for table in TABLES if _clean_rows()[table] != faulty[table]]


def event_tables() -> list[str]:
    """The events table and every table built from it, found by lineage."""
    lineage = table_lineage()
    return [t for t in TABLES if t == EVENTS_TABLE or EVENTS_TABLE in upstream_tables(t, lineage)]


def judged_tables(fault: str) -> list[str]:
    """The tables a fault moves; for one that changes the event registry and moves no row, every table that reads events."""
    moved = moved_tables(fault)
    if moved or load_registry(faults=frozenset({fault})) == load_registry():
        return moved
    return event_tables()


def _decide(tables: list[str], faults: frozenset[str]) -> list[Decision]:
    """Promote the tables together into an empty warehouse with every owner signing."""
    owners = frozenset(c.owner for c in load_contracts().values())
    with tempfile.TemporaryDirectory(prefix="promotion-matrix-") as tmp:
        return promote_set(tables, Path(tmp) / "empty.duckdb", owners, faults=faults)


def control() -> list[Cell]:
    """The clean build, every table: each cell must read PROMOTED."""
    return [Cell("(none)", d.table, _outcome(d)) for d in _decide(list(TABLES), frozenset())]


def fault_cells(fault: str) -> list[Cell]:
    """One fault's cells: every table it judges, promoted together; none when it judges no table."""
    judged = judged_tables(fault)
    return [Cell(fault, d.table, _outcome(d)) for d in _decide(judged, frozenset({fault}))] if judged else []


def matrix() -> list[Cell]:
    return [cell for fault in sorted(CODE_FAULTS) for cell in fault_cells(fault)]


def main() -> int:
    clean, faulty = control(), matrix()
    refused_clean = [c for c in clean if c.outcome != PROMOTED]
    promoted_faulty = [c for c in faulty if c.outcome == PROMOTED]
    print(f"Control, the clean build: {len(clean) - len(refused_clean)} of {len(clean)} tables promote.")
    for cell in refused_clean:
        print(f"  {cell.table}: {cell.outcome}   <-- the clean build must promote")
    print(f"\n{'Planted data fault':<26} {'Table it moves':<26} Outcome")
    for cell in faulty:
        print(f"{cell.fault:<26} {cell.table:<26} {cell.outcome}{'   <-- must be refused' if cell.outcome == PROMOTED else ''}")
    moves_nothing = sorted(set(CODE_FAULTS) - {c.fault for c in faulty})
    print(f"\nMoves no table and no event schema, so there is nothing to promote: {', '.join(moves_nothing) or 'none'}")
    print(f"{len(faulty) - len(promoted_faulty)} of {len(faulty)} refused, {len(promoted_faulty)} promoted")
    return 1 if refused_clean or promoted_faulty else 0


if __name__ == "__main__":
    sys.exit(main())
