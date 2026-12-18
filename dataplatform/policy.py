"""PHI policy as code. Each rule is a function over the contracts, the built tables, the event
registry and the lineage; a finding names the rule and the column.

    python -m dataplatform.policy          # build, then evaluate every rule

PHI classes come from the contracts: `direct` (name, email, phone, lab patient id), `identifier`
(the internal member id), `hashed` (the salted member key) and `none`.

Past bronze, identifiers live in one place: the vault layer, which holds each member's
identifiers beside the member key. That table is the crosswalk that turns a hashed key back into
a person, so two rules keep it apart: no silver table may declare an identifier, and by lineage
nothing in silver or gold may read a vault column.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Callable

import duckdb

from dataplatform.contract import Contract, load_contracts
from dataplatform.faults import statement_faults
from dataplatform.lineage import derive
from dataplatform.pipeline import build
from dataplatform.sql import identifier
from dataplatform.tracking import Registry, load_registry

RULES: dict[str, str] = {
    "gold_declares_no_raw_phi": "A gold table may not declare a direct or identifier column.",
    "silver_declares_no_raw_phi": "A silver table may not declare a direct or identifier column; past bronze, identifiers live in the vault layer only.",
    "nothing_reads_the_vault": "By lineage, no silver or gold column changes when a vault column changes, so the key that re-identifies a member reaches no table an analyst reads.",
    "gold_columns_are_classified": "Every column a gold table holds is in its contract, so it has a PHI class.",
    "hashed_columns_hold_hashes": "A column classified hashed holds 64-character hex values only.",
    "no_raw_phi_values_in_gold": "No value of a direct or identifier column in bronze appears in a gold table.",
    "no_gold_column_reads_direct_phi": "By lineage, no gold column changes when a direct PHI column changes.",
    "exploratory_tables_hold_no_phi": "An exploratory table declares no PHI and, by lineage, reads no direct or identifier column.",
    "events_carry_no_phi": "No event schema names a PHI field, and no stored event property holds a raw PHI value.",
}
RAW = ("direct", "identifier")
# Where events land. A finding about an event schema or a stored event is a finding about this table.
EVENTS_TABLE = "bronze_events"
PHI_FIELD_NAMES = frozenset({"email", "phone", "first_name", "last_name", "name", "dob", "date_of_birth", "address", "ssn", "patient_identifier", "member_id"})


@dataclass(frozen=True)
class Finding:
    rule: str
    table: str  # the table the finding is about
    detail: str

    def __str__(self) -> str:
        return f"{self.rule}: {self.detail}"


def raw_phi_columns(contracts: dict[str, Contract]) -> list[str]:
    return sorted(f"{c.table}.{col.name}" for c in contracts.values() if c.layer == "bronze" for col in c.columns if col.phi in RAW)


def vault_columns(contracts: dict[str, Contract]) -> list[str]:
    return sorted(f"{c.table}.{col.name}" for c in contracts.values() if c.layer == "vault" for col in c.columns)


def _raw_values(con: duckdb.DuckDBPyConnection, contracts: dict[str, Contract]) -> set[str]:
    values: set[str] = set()
    for ref in raw_phi_columns(contracts):
        table, column = ref.split(".")
        values.update(str(v) for (v,) in con.execute(f"SELECT DISTINCT CAST({identifier(column)} AS VARCHAR) FROM {table} WHERE {identifier(column)} IS NOT NULL").fetchall())
    return {v for v in values if len(v) >= 5}


@dataclass(frozen=True)
class Scope:
    """What the rules read: the built tables, the contracts, the event registry, the raw PHI values in bronze and the lineage of the PHI and vault columns."""

    con: duckdb.DuckDBPyConnection
    contracts: dict[str, Contract]
    registry: Registry
    raw_values: set[str]
    lineage: dict[str, frozenset[str]]

    def tables(self, layer: str) -> list[Contract]:
        return [c for c in self.contracts.values() if c.layer == layer]

    def readers(self, column: str) -> list[str]:
        """Every column that changes when `column` changes, by lineage."""
        return sorted(self.lineage.get(column, ()))


def _declares_no_raw_phi(layer: str) -> Callable[[Scope], list[Finding]]:
    rule = f"{layer}_declares_no_raw_phi"
    return lambda scope: [Finding(rule, c.table, f"{c.table}.{col.name} is {col.phi}") for c in scope.tables(layer) for col in c.columns if col.phi in RAW]


def _nothing_reads_the_vault(scope: Scope) -> list[Finding]:
    return [Finding("nothing_reads_the_vault", out.split(".")[0], f"{out} changes with {ref}") for ref in vault_columns(scope.contracts) for out in scope.readers(ref)]


def _gold_columns_are_classified(scope: Scope) -> list[Finding]:
    found = []
    for c in scope.tables("gold"):
        declared = {col.name for col in c.columns}
        found += [Finding("gold_columns_are_classified", c.table, f"{c.table}.{name} is not in the contract") for (name, *_) in scope.con.execute(f"DESCRIBE {c.table}").fetchall() if name not in declared]
    return found


def _hashed_columns_hold_hashes(scope: Scope) -> list[Finding]:
    found = []
    for c in scope.contracts.values():
        for col in c.columns:
            if col.phi != "hashed":
                continue
            (bad,) = scope.con.execute(f"SELECT count(*) FROM {c.table} WHERE {identifier(col.name)} IS NOT NULL AND NOT regexp_full_match(CAST({identifier(col.name)} AS VARCHAR), '^[0-9a-f]{{64}}$')").fetchone() or (0,)
            if bad:
                found.append(Finding("hashed_columns_hold_hashes", c.table, f"{c.table}.{col.name}: {bad} value(s) are not hashes"))
    return found


def _no_raw_phi_values_in_gold(scope: Scope) -> list[Finding]:
    found = []
    for c in scope.tables("gold"):
        relation = scope.con.execute(f"SELECT * FROM {c.table}")
        names, data = [d[0] for d in relation.description], relation.fetchall()
        for i, name in enumerate(names):
            leaked = {str(r[i]) for r in data if r[i] is not None and str(r[i]) in scope.raw_values}
            if leaked:
                found.append(Finding("no_raw_phi_values_in_gold", c.table, f"{c.table}.{name} holds {len(leaked)} raw PHI value(s)"))
    return found


def _no_gold_column_reads_direct_phi(scope: Scope) -> list[Finding]:
    direct = [ref for ref in raw_phi_columns(scope.contracts) if scope.contracts[ref.split(".")[0]].column(ref.split(".")[1]).phi == "direct"]
    return [Finding("no_gold_column_reads_direct_phi", out.split(".")[0], f"{out} changes with {ref}") for ref in direct for out in scope.readers(ref) if out.startswith("gold_")]


def _exploratory_tables_hold_no_phi(scope: Scope) -> list[Finding]:
    found = []
    for c in (c for c in scope.contracts.values() if c.tier == "exploratory"):
        found += [Finding("exploratory_tables_hold_no_phi", c.table, f"{c.table}.{col.name} is {col.phi}") for col in c.columns if col.phi != "none"]
        for ref in raw_phi_columns(scope.contracts):
            reads = [out for out in scope.readers(ref) if out.startswith(f"{c.table}.")]
            if reads:
                found.append(Finding("exploratory_tables_hold_no_phi", c.table, f"{c.table} reads {ref} ({', '.join(reads)})"))
    return found


def _events_carry_no_phi(scope: Scope) -> list[Finding]:
    phi_names = PHI_FIELD_NAMES | {col.name for c in scope.contracts.values() for col in c.columns if col.phi in RAW}
    found = [
        Finding("events_carry_no_phi", EVENTS_TABLE, f"{event} {version} declares {', '.join(named)}")
        for event in sorted(scope.registry.schemas)
        for version, schema in sorted(scope.registry.schemas[event].items())
        if (named := sorted(set(schema.get("properties", {})) & phi_names))
    ]
    stored = [p for (p,) in scope.con.execute(f"SELECT properties FROM {EVENTS_TABLE}").fetchall()]
    leaked = sum(1 for p in stored if any(v in p for v in scope.raw_values))
    if leaked:
        found.append(Finding("events_carry_no_phi", EVENTS_TABLE, f"{leaked} stored event(s) hold a raw PHI value"))
    return found


# One function per rule in RULES, in the same order.
CHECKS: dict[str, Callable[[Scope], list[Finding]]] = {
    "gold_declares_no_raw_phi": _declares_no_raw_phi("gold"),
    "silver_declares_no_raw_phi": _declares_no_raw_phi("silver"),
    "nothing_reads_the_vault": _nothing_reads_the_vault,
    "gold_columns_are_classified": _gold_columns_are_classified,
    "hashed_columns_hold_hashes": _hashed_columns_hold_hashes,
    "no_raw_phi_values_in_gold": _no_raw_phi_values_in_gold,
    "no_gold_column_reads_direct_phi": _no_gold_column_reads_direct_phi,
    "exploratory_tables_hold_no_phi": _exploratory_tables_hold_no_phi,
    "events_carry_no_phi": _events_carry_no_phi,
}


def evaluate(
    con: duckdb.DuckDBPyConnection,
    faults: frozenset[str] = frozenset(),
    contracts: dict[str, Contract] | None = None,
    registry: Registry | None = None,
    lineage: dict[str, frozenset[str]] | None = None,
) -> list[Finding]:
    """Every finding of every rule, rule by rule.

    `lineage` is `derive(statement_faults(faults))` when the caller already holds it; the rules read
    only its PHI and vault columns, so without it only those columns are derived.
    """
    contracts = contracts or load_contracts()
    if lineage is None:
        lineage = derive(statement_faults(faults), frozenset(raw_phi_columns(contracts) + vault_columns(contracts)))
    scope = Scope(con, contracts, registry or load_registry(faults=faults), _raw_values(con, contracts), lineage)
    return [finding for check in CHECKS.values() for finding in check(scope)]


def main() -> int:
    findings = evaluate(build())
    for f in findings:
        print(f)
    print(f"{len(RULES)} rules, {len(findings)} finding(s)")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
