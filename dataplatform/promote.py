"""Tiered promotion of table versions, and one-command rollback.

    python -m dataplatform.promote promote gold_member_summary --signoff member-insights
    python -m dataplatform.promote promote silver_results gold_biomarker_summary --signoff data-platform --signoff clinical-analytics
    python -m dataplatform.promote promote silver_results --day 2      # the next day's delivery of the synthetic feed
    python -m dataplatform.promote rollback gold_member_summary
    python -m dataplatform.promote status

The warehouse keeps every promoted version as `<table>__v<N>` and a view `<table>` that points at
the current one. Promotion builds one candidate, evaluates every table named, and promotes all of
them in one transaction or none of them. Tables promoted together share a build id. Rollback moves
the views of every live table of that build back to the version before, in one transaction, and
`status` warns when a live table was built from another version of a table it reads than the live
one.

No tier lets a table that is known to be wrong go live. The tiers differ in what a person must
declare. What each requires (the contract's `tier`):

- exploratory: a tier no lower than the live version's, or a declared change; the table's contract
  checks and monitors, the same for every table it reads (found by lineage); an event registry
  that breaks no published major version and valid stored events, when it reads events; and a
  match with the answer-key oracle where the oracle has an expectation for the table.
- internal: also the PHI policy, an empty quarantine or a declared one, and against the live
  version the same promotion terms (key, revision columns, row-count limit, distribution limits)
  and a clean keyed diff, distribution rules and row-count change, or a declared change. A first
  version has no live version to compare with, so it needs the owner's sign-off.
- member-facing: also the owner's sign-off on every version, and an oracle expectation must exist.

The feed grows, so the keyed diff does not count a key the live version lacks: the row rules in the
contract judge a new row, and the row-count limit bounds how many arrive. Nor does it count a row
the source restated, which the contract's `revision` columns show. What it does count is a key the
live version has and the candidate lost, and a value that changed while its revision stood still.

A change is declared with a `Data-Change: <table>.<column> <reason>` trailer. Promotion reads the
trailers on the commits after the newest version ever promoted, live or rolled back, so a rollback
spends the trailers that version used. The version record holds the commit each version was built
from, and promotion exits 2 when HEAD does not descend from it. The command line takes no
allowance and no commit range. Each promoted version records its tier and promotion terms, what
was checked, who signed, which allowances it used with the requirement each one waived and its
reason, and the table's profile.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import uuid
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import duckdb

from dataplatform.checks import stored_event_problems
from dataplatform.contract import TIERS, Contract, load_contracts
from dataplatform.contract_checks import Check, generate
from dataplatform.diff import KEYED_DIFF, Allowances, TableDiff, changes, diff_table, trailers_since, undeclared
from dataplatform.evolution import registry_problems
from dataplatform.faults import check_faults, statement_faults
from dataplatform.feed import DAYS, Feed, build_feed
from dataplatform.lineage import derive, table_lineage, upstream_tables
from dataplatform.oracle import compare, expected_tables
from dataplatform.pipeline import build, json_rows, rows
from dataplatform.policy import EVENTS_TABLE, Finding, evaluate
from dataplatform.profile import TableProfile, drift_by_column, paired_drift, profile
from dataplatform.profile import settings as profile_settings
from dataplatform.sql import literal
from dataplatform.tracking import load_registry

ROOT = Path(__file__).resolve().parents[1]
WAREHOUSE = ROOT / ".dataplatform" / "warehouse.duckdb"
EXPLORATORY = ("tier", "contract", "monitors", "upstream_contract", "upstream_monitors", "event_registry", "oracle")
INTERNAL = (*EXPLORATORY, "phi_policy", "terms", "data_diff", "distribution", "volume_change", "first_version")
REQUIREMENTS: dict[str, tuple[str, ...]] = {"exploratory": EXPLORATORY, "internal": INTERNAL, "member-facing": (*INTERNAL, "signoff")}
VERSION_COLUMNS = ("table_name", "version", "tier", "terms", "build_id", "created_at", "git_commit", "reads", "checks", "signoff", "allowed", "profile")
Terms = dict[str, Any]


def promotion_terms(contract: Contract) -> Terms:
    """The lines of a contract that decide what promotion excuses against the live version, by name.

    `key` matches rows for the keyed diff, `revision` names the rows the source restated, which
    neither the diff nor the paired rule counts, `volume.max_change` bounds the row count, each
    column's `distribution` sets how far its profile may move, and the `profile.` settings set the
    share and PSI rules' noise floor and the fewest rows a share, PSI or mean is judged on.
    """
    terms: Terms = {"key": list(contract.key), "revision": list(contract.revision), "volume.max_change": contract.max_row_change}
    for col in contract.columns:
        if col.distribution is not None:
            terms |= {f"{col.name}.distribution.{limit}": value for limit, value in asdict(col.distribution).items()}
    if contract.profiled:
        terms |= {f"profile.{name}": value for name, value in profile_settings().items()}
    return terms


@dataclass
class Decision:
    table: str
    tier: str
    terms: Terms  # the contract's promotion terms the decision was made under
    results: dict[str, list[str]] = field(default_factory=dict)  # requirement to problems; empty list is a pass
    allowed: Allowances = field(default_factory=dict)            # the allowances this decision used, by the requirement each waived
    reads: list[str] = field(default_factory=list)               # the tables it is built from, found by lineage
    version: Optional[int] = None
    build_id: Optional[str] = None

    @property
    def ok(self) -> bool:
        return all(not p for p in self.results.values())

    @property
    def refused_by(self) -> list[str]:
        return [need for need, problems in self.results.items() if problems]


@dataclass(frozen=True)
class Live:
    """The version of a table that is live now, and the newest version ever promoted, which a rollback may have left behind it."""

    version: int
    tier: str           # the tier it was promoted under
    terms: Terms        # the contract's promotion terms it was promoted under
    rows: list[dict[str, Any]]
    profile: TableProfile
    newest: int         # the newest version ever promoted, live or rolled back
    newest_commit: str  # the commit `newest` was built from; the trailers up to it are spent


@dataclass(frozen=True)
class Candidate:
    """One build, and what is needed to judge any table in it."""

    con: duckdb.DuckDBPyConnection
    faults: frozenset[str]
    feed: Feed
    checks: list[Check]
    findings: list[Finding]

    def upstream(self, table: str) -> list[str]:
        return upstream_tables(table, table_lineage(statement_faults(self.faults)))


@dataclass(frozen=True)
class Case:
    """One table of one candidate, judged against its live version under what people have declared."""

    contract: Contract
    candidate: Candidate
    live: Optional[Live]
    signoffs: frozenset[str]
    declared: Allowances  # the trailers on the commits since the newest version, live or rolled back, was built
    decision: Decision

    @property
    def table(self) -> str:
        return self.contract.table

    @property
    def upstream(self) -> list[str]:
        return self.candidate.upstream(self.table)

    def _waived(self, requirement: str, name: str) -> bool:
        """Whether a trailer waives `requirement` for `name`. One that does is recorded on the decision as used."""
        reason = self.declared.get(requirement, {}).get(name)
        if reason is not None:
            self.decision.allowed.setdefault(requirement, {})[name] = reason
        return reason is not None

    def waive(self, requirement: str, found: dict[str, str]) -> list[str]:
        """Record every change in `found` a trailer declares for `requirement` as used, and return the rest as problems."""
        return undeclared({name: what for name, what in found.items() if not self._waived(requirement, name)}, {}, requirement)

    def failed(self, tables: list[str], kind: str) -> list[str]:
        """Problems of every generated check of `kind` on `tables`. A non-empty quarantine a trailer declares is accepted and recorded."""
        problems: list[str] = []
        for check in self.candidate.checks:
            if check.table in tables and check.kind == kind and (found := check.run(self.candidate.con)):
                if check.waiver is None or not self._waived("quarantine", check.waiver):
                    problems += found
        return problems


# A requirement returns its problems, or None when it does not apply to the table.
Requirement = Callable[[Case], Optional[list[str]]]


def _event_registry(case: Case) -> Optional[list[str]]:
    """A registry that breaks a published major version, and every stored event its schemas refuse."""
    if EVENTS_TABLE not in (case.table, *case.upstream):
        return None
    registry = load_registry(faults=case.candidate.faults)
    return registry_problems(registry) + stored_event_problems(case.candidate.con, registry)


def _oracle(case: Case) -> Optional[list[str]]:
    expected = expected_tables(case.candidate.feed.truth)
    if case.table in expected:
        return compare(case.table, case.contract.key, rows(case.candidate.con, case.table), expected[case.table])
    return [f"{case.table} has no oracle; a member-facing table needs one"] if case.contract.tier == "member-facing" else None


def phi_problems(findings: list[Finding], tables: list[str]) -> list[str]:
    """The findings about exactly these tables."""
    return [str(f) for f in findings if f.table in tables]


def unexplained(diff: TableDiff, revision: tuple[str, ...]) -> TableDiff:
    """What of a diff against the live version the feed itself does not explain.

    A feed that grows adds keys on every load, and its source restates a row by moving the row's
    `revision` columns. The row rules and the row-count limit judge both. What stays is a removed
    key, a changed column set, and a value that changed while the revision stood still.
    """
    restated = {key for column in revision for key, _, _ in diff.changed.get(column, [])}
    stood_still = {column: [change for change in found if change[0] not in restated] for column, found in diff.changed.items() if column not in revision}
    return replace(diff, added=[], changed={column: found for column, found in stood_still.items() if found})


def _tier(case: Case) -> Optional[list[str]]:
    """A contract whose tier is lower than the live version's needs a declared change: it drops what the higher tier requires."""
    if case.live is None:
        return None
    if TIERS.index(case.contract.tier) >= TIERS.index(case.live.tier):
        return []
    dropped = [need for need in REQUIREMENTS[case.live.tier] if need not in REQUIREMENTS[case.contract.tier]]
    return case.waive("tier", {
        f"{case.table}.tier": f"{case.table}: tier is {case.contract.tier} where v{case.live.version} was promoted as {case.live.tier}, which drops {', '.join(dropped)}",
    })


def moved_terms(was: Terms, now: Terms) -> list[str]:
    """Each term that differs, as `name was -> now`, in name order. A term one side lacks reads null there."""
    return [f"{name} {json.dumps(was.get(name))} -> {json.dumps(now.get(name))}" for name in sorted(set(was) | set(now)) if was.get(name) != now.get(name)]


def _terms(case: Case) -> Optional[list[str]]:
    """Promotion terms that differ from the live version's need a declared change, in either direction.

    Promotion reads the contract from the working tree, so a commit that adds a revision column or
    widens a limit would otherwise excuse its own change in the promotion it is judged by.
    """
    if case.live is None:
        return None
    moved = moved_terms(case.live.terms, case.decision.terms)
    if not moved:
        return []
    return case.waive("terms", {
        f"{case.table}.contract": f"{case.table}: since v{case.live.version}, {'; '.join(moved)}; these decide what the keyed diff, the distribution rules and the row-count limit excuse",
    })


def _data_diff(case: Case) -> Optional[list[str]]:
    if not case.contract.key:
        return None
    if case.live is None:
        return []
    diff = diff_table(case.table, case.contract.key, case.live.rows, json_rows(case.candidate.con, case.table))
    return case.waive(KEYED_DIFF, changes([unexplained(diff, case.contract.revision)]))


def _distribution(case: Case) -> Optional[list[str]]:
    if not case.contract.profiled:
        return None
    if case.live is None:
        return []
    moved = drift_by_column(case.contract, case.live.profile, profile(case.candidate.con, case.contract))
    for column, problems in paired_drift(case.contract, case.live.rows, json_rows(case.candidate.con, case.table)).items():
        moved.setdefault(column, []).extend(problems)
    return case.waive("distribution", {
        f"{case.table}.{column}": problems[0] + (f" (and {len(problems) - 1} more)" if len(problems) > 1 else "")
        for column, problems in moved.items()
    })


def _volume_change(case: Case) -> Optional[list[str]]:
    limit = case.contract.max_row_change
    if limit is None:
        return None
    if case.live is None:
        return []
    (now,) = case.candidate.con.execute(f"SELECT count(*) FROM {case.table}").fetchall()[0]
    was = case.live.profile.rows
    change = (now - was) / was if was else float(now > 0)
    if abs(change) <= limit:
        return []
    return case.waive("volume_change", {f"{case.table}.rows": f"{case.table}: {now} rows where v{case.live.version} has {was}, a change of {change:+.1%} against a limit of {limit:.0%}"})


def _first_version(case: Case) -> list[str]:
    if case.live is not None or case.contract.owner in case.signoffs:
        return []
    return [f"no live version to compare with; a first version needs sign-off by the owner, {case.contract.owner}"]


def _signoff(case: Case) -> list[str]:
    if case.contract.owner in case.signoffs:
        return []
    return [f"needs sign-off by the owner, {case.contract.owner}; got {', '.join(sorted(case.signoffs)) or 'none'}"]


RULES: dict[str, Requirement] = {
    "tier": _tier,
    "terms": _terms,
    "contract": lambda case: case.failed([case.table], "contract"),
    "monitors": lambda case: case.failed([case.table], "monitor"),
    "upstream_contract": lambda case: case.failed(case.upstream, "contract"),
    "upstream_monitors": lambda case: case.failed(case.upstream, "monitor"),
    "event_registry": _event_registry,
    "oracle": _oracle,
    "phi_policy": lambda case: phi_problems(case.candidate.findings, [case.table, *case.upstream]),
    "data_diff": _data_diff,
    "distribution": _distribution,
    "volume_change": _volume_change,
    "first_version": _first_version,
    "signoff": _signoff,
}


def declared_since(table: str, live: Optional[Live], repo: Path) -> Allowances:
    """The changes commits in `repo` declare since the newest version of the table was built, live or rolled back.

    A rollback says that version was wrong, so the trailers that let it through excuse nothing
    again. With no live version there is nothing to declare a change against. Raises RuntimeError
    when HEAD does not descend from the commit the newest version records.
    """
    if live is None:
        return {}
    try:
        return trailers_since(live.newest_commit, repo)
    except RuntimeError as exc:
        raise RuntimeError(f"{table} v{live.newest}: {exc}") from exc


def evaluate_candidate(contract: Contract, candidate: Candidate, live: Optional[Live], signoffs: frozenset[str], declared: Allowances) -> Decision:
    """Every requirement of the table's tier that applies to it, with the problems each found."""
    case = Case(contract, candidate, live, signoffs, declared, Decision(contract.table, contract.tier, promotion_terms(contract)))
    case.decision.reads = case.upstream
    for need in REQUIREMENTS[contract.tier]:
        problems = RULES[need](case)
        if problems is not None:
            case.decision.results[need] = problems
    return case.decision


def _head(repo: Path) -> str:
    done = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=False)
    return done.stdout.strip() or "unknown"


def _open(warehouse: Path) -> duckdb.DuckDBPyConnection:
    """The warehouse with its two ledgers. Raises ValueError when the file was written with another ledger layout."""
    warehouse.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(warehouse))
    con.execute(
        "CREATE TABLE IF NOT EXISTS _versions (table_name VARCHAR, version INTEGER, tier VARCHAR, terms VARCHAR, build_id VARCHAR, created_at TIMESTAMP, "
        "git_commit VARCHAR, reads VARCHAR, checks VARCHAR, signoff VARCHAR, allowed VARCHAR, profile VARCHAR)"
    )
    con.execute("CREATE TABLE IF NOT EXISTS _actions (seq INTEGER, table_name VARCHAR, action VARCHAR, version INTEGER, acted_at TIMESTAMP)")
    found = tuple(name for name, *_ in con.execute("DESCRIBE _versions").fetchall())
    if found != VERSION_COLUMNS:
        con.close()
        raise ValueError(f"{warehouse} records versions as ({', '.join(found)}); this code writes ({', '.join(VERSION_COLUMNS)}). Delete the file and promote again.")
    return con


def stack(con: duckdb.DuckDBPyConnection, table: str) -> list[int]:
    """Published versions, oldest first; the last one is live. Replays promotes and rollbacks."""
    out: list[int] = []
    for action, version in con.execute("SELECT action, version FROM _actions WHERE table_name = ? ORDER BY seq", [table]).fetchall():
        if action == "promote":
            out.append(version)
        elif out:
            out.pop()
    return out


def _point(con: duckdb.DuckDBPyConnection, table: str, version: int) -> None:
    con.execute(f"CREATE OR REPLACE VIEW {table} AS SELECT * FROM {table}__v{version}")


def _record(con: duckdb.DuckDBPyConnection, table: str, action: str, version: int) -> None:
    (seq,) = con.execute("SELECT coalesce(max(seq), 0) + 1 FROM _actions").fetchall()[0]
    con.execute("INSERT INTO _actions VALUES (?, ?, ?, ?, ?)", [seq, table, action, version, datetime.now(timezone.utc).replace(tzinfo=None)])


def _live(warehouse: Path, table: str) -> Optional[Live]:
    if not warehouse.exists():
        return None
    con = _open(warehouse)
    try:
        published = stack(con, table)
        if not published:
            return None
        ((tier, terms, stored),) = con.execute("SELECT tier, terms, profile FROM _versions WHERE table_name = ? AND version = ?", [table, published[-1]]).fetchall()
        ((newest, newest_commit),) = con.execute("SELECT version, git_commit FROM _versions WHERE table_name = ? ORDER BY version DESC LIMIT 1", [table]).fetchall()
        return Live(published[-1], tier, json.loads(terms), json_rows(con, f"{table}__v{published[-1]}"), TableProfile.from_json(stored), newest, newest_commit)
    finally:
        con.close()


@dataclass(frozen=True)
class Build:
    """One candidate that passed: the id its tables share, and the commit whose code built it."""

    id: str
    commit: str


def _publish_table(con: duckdb.DuckDBPyConnection, d: Decision, signoffs: frozenset[str], build: Build, stored_profile: str) -> int:
    """Copy one table in from the attached candidate, record it and move its view. Returns the new version."""
    (version,) = con.execute("SELECT coalesce(max(version), 0) + 1 FROM _versions WHERE table_name = ?", [d.table]).fetchall()[0]
    con.execute(f"CREATE TABLE {d.table}__v{version} AS SELECT * FROM candidate.{d.table}")
    con.execute(
        "INSERT INTO _versions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [d.table, version, d.tier, json.dumps(d.terms, sort_keys=True), build.id, datetime.now(timezone.utc).replace(tzinfo=None), build.commit, json.dumps(d.reads), json.dumps(d.results),
         ", ".join(sorted(signoffs)) or None, json.dumps(d.allowed, sort_keys=True), stored_profile],
    )
    _record(con, d.table, "promote", version)
    _point(con, d.table, version)
    return int(version)


def _publish(warehouse: Path, candidate_file: Path, decisions: list[Decision], signoffs: frozenset[str], profiles: dict[str, str], commit: str) -> None:
    """Promote every decided table in one transaction, under one build id and the commit it was built from. A failure leaves the warehouse as it was."""
    build = Build(uuid.uuid4().hex[:12], commit)
    con = _open(warehouse)
    try:
        con.execute(f"ATTACH {literal(str(candidate_file))} AS candidate (READ_ONLY)")
        con.execute("BEGIN")
        try:
            versions = [_publish_table(con, d, signoffs, build, profiles[d.table]) for d in decisions]
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
    finally:
        con.close()
    for d, version in zip(decisions, versions, strict=True):
        d.version, d.build_id = version, build.id


def promote_set(
    tables: list[str],
    warehouse: Path = WAREHOUSE,
    signoffs: frozenset[str] = frozenset(),
    faults: frozenset[str] = frozenset(),
    feed: Optional[Feed] = None,
    repo: Path = ROOT,
) -> list[Decision]:
    """Judge every table against one candidate build, and promote them all when every one passes.

    `feed` is the delivery to build from; by default day one of the synthetic feed. `repo` is the
    checkout whose HEAD the versions record and whose commits declare changes. Raises KeyError for
    a table with no contract, ValueError for a trailer with no reason, and RuntimeError when HEAD
    does not descend from the commit the newest version of a table was built from.
    """
    contracts = load_contracts()
    for table in tables:
        if table not in contracts:
            raise KeyError(f"no contract for {table!r}")
    faults = check_faults(faults)
    feed = feed or build_feed(faults)
    live = {t: _live(warehouse, t) for t in tables}
    declared = {t: declared_since(t, live[t], repo) for t in tables}
    with tempfile.TemporaryDirectory(prefix="candidate-") as tmp:
        candidate_file = Path(tmp) / "candidate.duckdb"
        con = build(faults, feed=feed, database=str(candidate_file))
        try:
            # Judging a table reads the whole lineage of these statements, so the policy rules reuse it instead of deriving their columns again.
            findings = evaluate(con, faults, lineage=derive(statement_faults(faults)))
            candidate = Candidate(con, faults, feed, generate(contracts, now=feed.as_of), findings)
            decisions = [evaluate_candidate(contracts[t], candidate, live[t], signoffs, declared[t]) for t in tables]
            passed = all(d.ok for d in decisions)
            profiles = {t: profile(con, contracts[t]).to_json() for t in tables} if passed else {}
        finally:
            con.close()
        if passed:
            _publish(warehouse, candidate_file, decisions, signoffs, profiles, _head(repo))
    return decisions


def promote(
    table: str,
    warehouse: Path = WAREHOUSE,
    signoffs: frozenset[str] = frozenset(),
    faults: frozenset[str] = frozenset(),
    feed: Optional[Feed] = None,
    repo: Path = ROOT,
) -> Decision:
    (decision,) = promote_set([table], warehouse, signoffs, faults, feed, repo)
    return decision


@dataclass(frozen=True)
class LiveVersion:
    """The live version of a table, the build it came from, and the tables it was built from."""

    version: int
    build_id: str
    reads: tuple[str, ...]


def _live_version(con: duckdb.DuckDBPyConnection, table: str, version: int) -> LiveVersion:
    ((build_id, reads),) = con.execute("SELECT build_id, reads FROM _versions WHERE table_name = ? AND version = ?", [table, version]).fetchall()
    return LiveVersion(version, build_id, tuple(json.loads(reads)))


def _published(con: duckdb.DuckDBPyConnection) -> dict[str, list[int]]:
    tables = [t for (t,) in con.execute("SELECT DISTINCT table_name FROM _actions ORDER BY 1").fetchall()]
    return {t: stack(con, t) for t in tables}


def _live_versions(con: duckdb.DuckDBPyConnection) -> dict[str, LiveVersion]:
    """Every table with a live version, to that version."""
    return {t: _live_version(con, t, versions[-1]) for t, versions in _published(con).items() if versions}


def rollback(table: str, warehouse: Path = WAREHOUSE) -> dict[str, int]:
    """Point every table whose live version came from the same build as `table`'s back at its version before, in one transaction.

    Tables promoted together read each other, so one is never moved without the rest. Returns
    table to the version now live. Raises ValueError when one of them has no version before.
    """
    con = _open(warehouse)
    try:
        published = _published(con)
        live = _live_versions(con)
        if table not in live:
            raise ValueError(f"{table} has no published version; nothing to roll back to")
        build_id = live[table].build_id
        together = [t for t, version in live.items() if version.build_id == build_id]
        for t in together:
            if len(published[t]) < 2:
                raise ValueError(f"{t} has {len(published[t])} published version(s); nothing to roll back to, and build {build_id} moves {', '.join(together)} together")
        con.execute("BEGIN")
        try:
            for t in together:
                _record(con, t, "rollback", published[t][-1])
                _point(con, t, published[t][-2])
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
        return {t: published[t][-2] for t in together}
    finally:
        con.close()


def status(warehouse: Path = WAREHOUSE) -> dict[str, list[int]]:
    """Table to its published versions, oldest first; the last one is live."""
    con = _open(warehouse)
    try:
        return _published(con)
    finally:
        con.close()


def live_builds(warehouse: Path = WAREHOUSE) -> dict[str, str]:
    """Table to the build id of its live version. Tables promoted together share one."""
    con = _open(warehouse)
    try:
        return {t: version.build_id for t, version in _live_versions(con).items()}
    finally:
        con.close()


def mixed_builds(warehouse: Path = WAREHOUSE) -> list[str]:
    """Every live table built beside another version of a table it reads than the one live now.

    Each promotion builds every layer from bronze, so a table promoted alone was built from its own
    copy of what it reads, not from the live one, and a rollback can leave the two apart.
    """
    con = _open(warehouse)
    try:
        live = _live_versions(con)
    finally:
        con.close()
    return [
        f"{table} v{this.version} (build {this.build_id}) was built from another {source} than the live v{live[source].version} (build {live[source].build_id})"
        for table, this in live.items()
        for source in this.reads
        if source in live and live[source].build_id != this.build_id
    ]


def _print(d: Decision) -> None:
    for need, problems in d.results.items():
        more = f" (and {len(problems) - 1} more)" if len(problems) > 1 else ""
        print(f"{'FAIL' if problems else 'pass'}  {d.table}  {need}" + (f": {problems[0]}{more}" if problems else ""))
    for requirement, names in d.allowed.items():
        for name, reason in names.items():
            print(f"allowed  {d.table}  {requirement}  {name}: {reason}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Promote table versions, roll one back, or show what is live.")
    parser.add_argument("--warehouse", type=Path, default=WAREHOUSE)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("promote")
    p.add_argument("tables", nargs="+", metavar="table", help="tables to promote together, all or none")
    p.add_argument("--signoff", action="append", default=[], help="an owner approving (repeatable)")
    p.add_argument("--day", type=int, choices=DAYS, default=1, help="how many deliveries of the synthetic feed the candidate is built from")
    p.add_argument("--fault", action="append", default=[], help="build the candidate with a planted data fault (demo)")
    r = sub.add_parser("rollback")
    r.add_argument("table", help="any table of the build to roll back; every live table of that build moves")
    sub.add_parser("status")
    args = parser.parse_args(argv)
    try:
        if args.command == "promote":
            faults = check_faults(args.fault)
            decisions = promote_set(args.tables, args.warehouse, frozenset(args.signoff), faults, build_feed(faults, day=args.day), repo=ROOT)
            for d in decisions:
                _print(d)
            if all(d.ok for d in decisions):
                for d in decisions:
                    print(f"promoted {d.table} to v{d.version} ({d.tier}, build {d.build_id})")
                return 0
            print("not promoted: " + "; ".join(f"{d.table} refused by {', '.join(d.refused_by)}" for d in decisions if not d.ok))
            return 1
        if args.command == "rollback":
            for table, version in rollback(args.table, args.warehouse).items():
                print(f"{table} now points at v{version}")
            return 0
        builds = live_builds(args.warehouse)
        for table, versions in status(args.warehouse).items():
            print(f"{table:<26} live v{versions[-1] if versions else '-'}  build {builds.get(table, '-')}  published {versions}")
        for warning in mixed_builds(args.warehouse):
            print(f"warning: {warning}")
        return 0
    except (KeyError, ValueError, RuntimeError) as exc:
        print(exc.args[0] if exc.args else exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
