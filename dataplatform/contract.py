"""The data contract language: what a YAML file in dataplatform/contracts/ may say about a table.

A contract names the table's layer, tier and owner, its key, and for each column the type,
nullability, PHI class and value constraints. Beside the key it may declare further column sets
that must be unique (`unique`) and row-level expectations as SQL boolean expressions (`rules`).
A column may point at the column of another table that must hold its value (`references`), and a
table may state what must be true of each row and the row it joins to in another table
(`consistent_with`), or of each row and all the rows it joins to, counted (`reconciles_with`). A bronze table names the column that keeps each delivery as it was received
(`raw_record`); every other column is a field read out of that record. A table whose build sets
rows aside names the table they go to (`quarantine`). A table whose source restates rows names the
columns that move when it does (`revision`): the message a result was read from, or the newest
arrival an aggregate covers. A table may bound how long a row may wait in a state, such as a
result still pending after its draw (`overdue`). A column may declare `distribution`: how to
profile it and how far its profile may move from the live version's (dataplatform/profile.py).
dataplatform/contract_checks.py turns every line into a check; nothing here runs SQL.

`parse` refuses any key it does not know, so a misspelt constraint fails the build and is never
silently ignored.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

import yaml

CONTRACTS = Path(__file__).resolve().parent / "contracts"
TIERS = ("exploratory", "internal", "member-facing")
LAYERS = ("bronze", "vault", "silver", "gold")
PHI_CLASSES = ("none", "hashed", "identifier", "direct")
TABLE_KEYS = {
    "table", "layer", "tier", "owner", "description", "key", "row_label", "raw_record", "columns",
    "unique", "rules", "consistent_with", "reconciles_with", "quarantine", "revision", "volume", "freshness", "overdue",
}
COLUMN_KEYS = {"type", "nullable", "phi", "description", "allowed", "pattern", "min", "max", "references", "distribution"}
# How a column is profiled, and the limits each reading supports.
DISTRIBUTION_LIMITS: dict[str, frozenset[str]] = {
    "number": frozenset({"max_null_share_delta", "max_mean_shift_se", "max_paired_shift", "max_paired_moved_share"}),
    "category": frozenset({"max_null_share_delta", "max_psi"}),
    "lab_text": frozenset({"max_null_share_delta", "max_censored_share_delta", "max_non_numeric_share_delta", "max_psi", "max_mean_shift_se"}),
}
FRESHNESS_KEYS = {"column", "max_age_hours", "min_fresh_rows", "max_future_skew_minutes"}
OVERDUE_KEYS = {"where", "column", "max_age_hours"}
CONSISTENCY_KEYS = {"table", "join", "expect"}  # not `on`: YAML reads a bare `on` as true


@dataclass(frozen=True)
class Reference:
    """The column of another table that must hold every non-null value of this one."""

    table: str
    column: str


@dataclass(frozen=True)
class Distribution:
    """How to profile a column (`kind`), what to group it by, and how far each statistic may move."""

    kind: str
    by: Optional[str] = None
    max_null_share_delta: Optional[float] = None
    max_censored_share_delta: Optional[float] = None
    max_non_numeric_share_delta: Optional[float] = None
    max_psi: Optional[float] = None
    max_mean_shift_se: Optional[float] = None
    max_paired_shift: Optional[float] = None  # needs a key: it is taken over the keys two versions share
    max_paired_moved_share: Optional[float] = None  # the share of a group's paired values that may move beyond max_paired_shift

    @property
    def null_facet(self) -> str:
        """The facet of the profile that counts this column's nulls."""
        return "shape" if self.kind == "lab_text" else "value"


@dataclass(frozen=True)
class Column:
    name: str
    type: str
    nullable: bool
    phi: str
    description: str = ""
    allowed: Optional[tuple[Any, ...]] = None
    pattern: Optional[str] = None
    min: Optional[float] = None
    max: Optional[float] = None
    references: Optional[Reference] = None
    distribution: Optional[Distribution] = None


@dataclass(frozen=True)
class UniqueSet:
    """Columns that together identify one row, beside the table's key."""

    name: str
    columns: tuple[str, ...]


@dataclass(frozen=True)
class Rule:
    """A SQL boolean expression every row must satisfy. NULL counts as a failure."""

    name: str
    expect: str


@dataclass(frozen=True)
class Consistency:
    """What must hold between a row (`this`) and the row of `table` (`other`) it joins to on `on`."""

    name: str
    table: str
    on: tuple[str, ...]
    expect: str


@dataclass(frozen=True)
class Reconciliation(Consistency):
    """What must hold between a row (`this`) and every row of `table` (`other`) that joins to it, taken together.

    `expect` aggregates over `other`: `this.results = count(other.result_id)`. A row that joins to nothing is judged against no rows.
    """


@dataclass(frozen=True)
class Freshness:
    """At least `min_fresh_rows` rows are no older than `max_age_hours`, and none is stamped further ahead than the skew.

    A count, because the table keeps its history: the share of fresh rows falls with every load, and one fresh row says nothing.
    """

    column: str
    max_age_hours: float
    min_fresh_rows: int
    max_future_skew_minutes: float


@dataclass(frozen=True)
class Overdue:
    """No row for which `where` holds has a `column` more than `max_age_hours` before the time the build runs.

    Freshness asks whether new rows arrive; this asks whether a row that waits on its source is still waiting past the
    time the source takes, as a result still pending days after its draw does when its final was lost.
    """

    where: str
    column: str
    max_age_hours: float


@dataclass(frozen=True)
class Contract:
    table: str
    layer: str
    tier: str
    owner: str
    description: str
    key: tuple[str, ...]
    columns: tuple[Column, ...]
    min_rows: int
    max_rows: int
    max_row_change: Optional[float] = None  # how far the row count may move from the live version's, as a share of it
    freshness: Optional[Freshness] = None
    overdue: Optional[Overdue] = None
    row_label: tuple[str, ...] = ()
    raw_record: Optional[str] = None
    unique: tuple[UniqueSet, ...] = ()
    rules: tuple[Rule, ...] = ()
    consistent_with: tuple[Consistency, ...] = ()
    reconciles_with: tuple[Reconciliation, ...] = ()
    quarantine: Optional[str] = None
    revision: tuple[str, ...] = ()  # the columns that move when the source restates a row

    def column(self, name: str) -> Column:
        return next(c for c in self.columns if c.name == name)

    @property
    def profiled(self) -> bool:
        """Whether any column declares `distribution`, so that the profile rules judge this table."""
        return any(c.distribution is not None for c in self.columns)

    @property
    def names_a_row(self) -> tuple[str, ...]:
        """The columns a failure message prints to say which row failed."""
        return self.row_label or self.key

    @property
    def source_fields(self) -> dict[str, str]:
        """Field to type for every column read out of the delivered record."""
        return {c.name: c.type for c in self.columns if c.name != self.raw_record}


def _column(source: str, name: str, spec: dict[str, Any]) -> Column:
    extra = set(spec) - COLUMN_KEYS
    if extra:
        raise ValueError(f"{source}: column {name} has unknown key(s) {', '.join(sorted(extra))}")
    if spec.get("phi") not in PHI_CLASSES:
        raise ValueError(f"{source}: column {name} needs phi, one of {PHI_CLASSES}")
    for needed in ("type", "nullable"):
        if needed not in spec:
            raise ValueError(f"{source}: column {name} needs {needed}")
    allowed = spec.get("allowed")
    return Column(
        name, spec["type"], bool(spec["nullable"]), spec["phi"], spec.get("description", ""),
        tuple(allowed) if allowed else None, spec.get("pattern"), spec.get("min"), spec.get("max"),
        _reference(source, name, spec.get("references")),
        _distribution(source, name, spec.get("distribution")),
    )


def _distribution(source: str, name: str, spec: Optional[dict[str, Any]]) -> Optional[Distribution]:
    if spec is None:
        return None
    kind = spec.get("as")
    if kind not in DISTRIBUTION_LIMITS:
        raise ValueError(f"{source}: column {name} distribution needs `as`, one of {', '.join(sorted(DISTRIBUTION_LIMITS))}")
    limits = {key: value for key, value in spec.items() if key not in ("as", "by")}
    unknown = sorted(set(limits) - DISTRIBUTION_LIMITS[kind])
    if unknown:
        raise ValueError(f"{source}: column {name} distribution as {kind} has no limit {', '.join(unknown)}")
    if not limits:
        raise ValueError(f"{source}: column {name} distribution declares no limit")
    if ("max_paired_shift" in limits) != ("max_paired_moved_share" in limits):
        raise ValueError(f"{source}: column {name} distribution sets one of max_paired_shift and max_paired_moved_share; the paired rule needs both")
    return Distribution(kind, spec.get("by"), **{key: float(value) for key, value in limits.items()})


def _reference(source: str, name: str, target: Optional[str]) -> Optional[Reference]:
    if target is None:
        return None
    table, dot, column = str(target).partition(".")
    if not (table and dot and column):
        raise ValueError(f"{source}: column {name} references {target!r}; write it as table.column")
    return Reference(table, column)


def _cross_table(source: str, kind: str, name: str, spec: dict[str, Any], names: set[str]) -> tuple[str, str, tuple[str, ...], str]:
    """The fields of one `consistent_with` or `reconciles_with` entry, in the order both dataclasses take them."""
    if set(spec) != CONSISTENCY_KEYS:
        raise ValueError(f"{source}: {kind} {name} needs exactly {', '.join(sorted(CONSISTENCY_KEYS))}")
    return name, spec["table"], _declared(source, f"{kind} {name}", tuple(spec["join"]), names), str(spec["expect"])


def _declared(source: str, what: str, columns: tuple[str, ...], names: set[str]) -> tuple[str, ...]:
    unknown = [c for c in columns if c not in names]
    if unknown:
        raise ValueError(f"{source}: {what} names column(s) the contract does not declare: {', '.join(unknown)}")
    return columns


def parse(data: dict[str, Any], source: str = "contract") -> Contract:
    """A contract from its YAML mapping. Raises ValueError on anything it does not know or lacks."""
    unknown = set(data) - TABLE_KEYS
    if unknown:
        raise ValueError(f"{source}: unknown key(s) {', '.join(sorted(unknown))}")
    if data.get("tier") not in TIERS:
        raise ValueError(f"{source}: tier must be one of {TIERS}")
    if data.get("layer") not in LAYERS:
        raise ValueError(f"{source}: layer must be one of {LAYERS}")
    if not data.get("owner"):
        raise ValueError(f"{source}: every table needs an owner")
    columns = tuple(_column(source, name, spec) for name, spec in (data.get("columns") or {}).items())
    if not columns:
        raise ValueError(f"{source}: no columns")
    names = {c.name for c in columns}
    for col in columns:
        if col.distribution and col.distribution.by:
            _declared(source, f"distribution of {col.name}: by", (col.distribution.by,), names)
        if col.distribution and col.distribution.max_paired_shift is not None and not data.get("key"):
            raise ValueError(f"{source}: column {col.name} sets max_paired_shift, which needs the table to declare a key")
    raw_record = data.get("raw_record")
    if (data["layer"] == "bronze") != (raw_record is not None):
        raise ValueError(f"{source}: a bronze table, and only a bronze table, names its raw_record column")
    if raw_record is not None:
        _declared(source, "raw_record", (raw_record,), names)
    volume = data.get("volume") or {}
    if not {"min_rows", "max_rows"} <= set(volume) <= {"min_rows", "max_rows", "max_change"}:
        raise ValueError(f"{source}: volume needs min_rows and max_rows, and may give max_change")
    return Contract(
        table=data.get("table", ""),
        layer=data["layer"],
        tier=data["tier"],
        owner=data["owner"],
        description=data.get("description", ""),
        key=_declared(source, "key", tuple(data.get("key") or ()), names),
        columns=columns,
        min_rows=int(volume["min_rows"]),
        max_rows=int(volume["max_rows"]),
        max_row_change=volume.get("max_change"),
        freshness=_freshness(source, data.get("freshness"), names),
        overdue=_overdue(source, data.get("overdue"), names),
        row_label=_declared(source, "row_label", tuple(data.get("row_label") or ()), names),
        raw_record=raw_record,
        unique=tuple(UniqueSet(name, _declared(source, f"unique {name}", tuple(cols), names)) for name, cols in (data.get("unique") or {}).items()),
        rules=tuple(Rule(name, str(expect)) for name, expect in (data.get("rules") or {}).items()),
        consistent_with=tuple(Consistency(*_cross_table(source, "consistent_with", name, spec, names)) for name, spec in (data.get("consistent_with") or {}).items()),
        reconciles_with=tuple(Reconciliation(*_cross_table(source, "reconciles_with", name, spec, names)) for name, spec in (data.get("reconciles_with") or {}).items()),
        quarantine=data.get("quarantine"),
        revision=_declared(source, "revision", tuple(data.get("revision") or ()), names),
    )


def _freshness(source: str, spec: Optional[dict[str, Any]], names: set[str]) -> Optional[Freshness]:
    if spec is None:
        return None
    if set(spec) != FRESHNESS_KEYS:
        raise ValueError(f"{source}: freshness needs exactly {', '.join(sorted(FRESHNESS_KEYS))}")
    _declared(source, "freshness column", (str(spec["column"]),), names)
    return Freshness(spec["column"], float(spec["max_age_hours"]), int(spec["min_fresh_rows"]), float(spec["max_future_skew_minutes"]))


def _overdue(source: str, spec: Optional[dict[str, Any]], names: set[str]) -> Optional[Overdue]:
    if spec is None:
        return None
    if set(spec) != OVERDUE_KEYS:
        raise ValueError(f"{source}: overdue needs exactly {', '.join(sorted(OVERDUE_KEYS))}")
    _declared(source, "overdue column", (str(spec["column"]),), names)
    return Overdue(str(spec["where"]), str(spec["column"]), float(spec["max_age_hours"]))


def _check_links(contracts: dict[str, Contract]) -> None:
    """Every table and column a contract points at exists. Raises ValueError naming the first that does not."""
    def has(table: str, columns: tuple[str, ...]) -> bool:
        return table in contracts and {c.name for c in contracts[table].columns} >= set(columns)

    for c in contracts.values():
        for col in c.columns:
            if col.references and not has(col.references.table, (col.references.column,)):
                raise ValueError(f"{c.table}.{col.name} references {col.references.table}.{col.references.column}, which no contract declares")
        for kind, rules in (("consistent_with", c.consistent_with), ("reconciles_with", c.reconciles_with)):
            for rule in rules:
                if not has(rule.table, rule.on):
                    raise ValueError(f"{c.table}: {kind} {rule.name} joins {rule.table} on ({', '.join(rule.on)}), which its contract does not declare")
        if c.quarantine is not None and c.quarantine not in contracts:
            raise ValueError(f"{c.table}: quarantine table {c.quarantine} has no contract")


def load_contracts(root: Path = CONTRACTS) -> dict[str, Contract]:
    """Every contract under `root`, by table. Raises ValueError for a file that does not parse or a link that points nowhere."""
    return dict(_loaded(root))


@lru_cache(maxsize=None)
def _loaded(root: Path) -> dict[str, Contract]:
    """Read once per directory: the files do not change while a process runs, and every check starts by loading them."""
    out: dict[str, Contract] = {}
    for path in sorted(root.glob("*.yaml")):
        contract = parse(yaml.safe_load(path.read_text(encoding="utf-8")), path.name)
        if contract.table != path.stem:
            raise ValueError(f"{path.name}: table is {contract.table!r}; the file name must match")
        out[contract.table] = contract
    _check_links(out)
    return out
