"""No tier promotes a table known to be wrong; each tier asks a person for more; one command puts the last version back."""

from __future__ import annotations

import json
import shutil
import subprocess
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, Optional

import duckdb
import pytest

from dataplatform import profile as profile_module
from dataplatform import promote as promote_module
from dataplatform import promotion_matrix
from dataplatform.contract import Contract, load_contracts
from dataplatform.diff import TableDiff
from dataplatform.drift_limits import SHIFTS, scaled, shifted
from dataplatform.feed import Feed, build_feed
from dataplatform.lab_catalog import SECOND_LAB
from dataplatform.policy import Finding
from dataplatform.promote import (
    REQUIREMENTS,
    live_builds,
    main,
    mixed_builds,
    phi_problems,
    promote,
    promote_set,
    promotion_terms,
    rollback,
    status,
    unexplained,
)
from dataplatform.promotion_matrix import PROMOTED, Cell
from dataplatform.result_text import is_number
from tests.dataplatform.support import only_delivery, with_bronze, with_results

MEMBERS = frozenset({"member-insights"})
CLINICAL = frozenset({"clinical-analytics"})
PLATFORM = frozenset({"data-platform"})
LAB = frozenset({"lab-integrations"})


@pytest.fixture()
def wh(tmp_path: Path) -> Path:
    return tmp_path / "wh.duckdb"


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args], cwd=repo, check=True, capture_output=True, text=True)
    return done.stdout.strip()


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """A checkout of its own with one commit, so a test can build a version from it and then declare a change with another."""
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q")
    _git(path, "commit", "-q", "--allow-empty", "-m", "the code the first version is built from")
    return path


def _declare(repo: Path, *trailers: str) -> None:
    """A commit whose message carries one Data-Change trailer per value given."""
    _git(repo, "commit", "-q", "--allow-empty", "-m", "a change, declared\n\n" + "\n".join(f"Data-Change: {trailer}" for trailer in trailers))


def _query(wh: Path, sql: str) -> list[tuple[Any, ...]]:
    con = duckdb.connect(str(wh), read_only=True)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def test_tiers_ask_for_more_as_they_go_up() -> None:
    assert set(REQUIREMENTS["exploratory"]) < set(REQUIREMENTS["internal"]) < set(REQUIREMENTS["member-facing"])
    assert {c.tier for c in load_contracts().values()} == set(REQUIREMENTS)
    assert set(REQUIREMENTS["internal"]) - set(REQUIREMENTS["exploratory"]) == {"phi_policy", "terms", "data_diff", "distribution", "volume_change", "first_version"}
    assert set(REQUIREMENTS["member-facing"]) - set(REQUIREMENTS["internal"]) == {"signoff"}


def test_an_exploratory_table_needs_no_sign_off_and_no_baseline(wh: Path) -> None:
    d = promote("gold_ai_summary_daily", wh)
    assert d.ok and d.version == 1
    assert list(d.results) == ["contract", "monitors", "upstream_contract", "upstream_monitors", "event_registry", "oracle"]
    assert status(wh) == {"gold_ai_summary_daily": [1]}
    assert _query(wh, "SELECT count(*) FROM gold_ai_summary_daily") == [(2,)]


def test_an_exploratory_table_is_refused_when_a_table_it_reads_is_wrong(wh: Path, feed: Feed) -> None:
    """A stored event with a surface the registry does not know: nothing about the daily count changes, and it still may not ship.

    The event is one the collector stored once. A retried event edited in one copy is one id under two bodies, which silver
    keeps both of, so the daily count would change.
    """
    def corrupt(events: list[dict[str, Any]]) -> None:
        copies = Counter(e["event_id"] for e in events)
        opened = next(e for e in events if e["event"] == "ai_summary_opened" and copies[e["event_id"]] == 1)
        opened["properties"] = opened["properties"].replace(json.loads(opened["properties"])["surface"], "smart_tv")
    d = promote("gold_ai_summary_daily", wh, feed=with_bronze(feed, "bronze_events", corrupt))
    assert d.refused_by == ["upstream_contract", "event_registry"]
    assert d.results["upstream_contract"] == ["silver_events.surface: 1 row(s) outside ['web', 'ios', 'android']"]
    assert d.results["oracle"] == []
    assert status(wh) == {}


def test_a_first_version_of_an_internal_table_needs_the_owners_sign_off(wh: Path) -> None:
    d = promote("gold_biomarker_summary", wh)
    assert d.refused_by == ["first_version"]
    assert d.results["first_version"] == ["no live version to compare with; a first version needs sign-off by the owner, clinical-analytics"]
    assert promote("gold_biomarker_summary", wh, signoffs=MEMBERS).refused_by == ["first_version"]
    assert status(wh) == {}
    assert promote("gold_biomarker_summary", wh, signoffs=CLINICAL).version == 1
    second = promote("gold_biomarker_summary", wh)
    assert second.ok and second.version == 2 and second.results["first_version"] == []


def test_a_member_facing_table_needs_its_owners_sign_off(wh: Path) -> None:
    d = promote("gold_member_summary", wh)
    assert not d.ok and d.results["signoff"] == ["needs sign-off by the owner, member-insights; got none"]
    assert promote("gold_member_summary", wh, signoffs=frozenset({"growth-analytics"})).results["signoff"] == [
        "needs sign-off by the owner, member-insights; got growth-analytics"
    ]
    assert status(wh) == {}
    d = promote("gold_member_summary", wh, signoffs=MEMBERS)
    assert d.ok and d.version == 1
    # A first version has no live tier or terms to compare with; this table reads no events and declares no distribution or volume change.
    assert list(d.results) == [need for need in REQUIREMENTS["member-facing"] if need not in ("tier", "terms", "event_registry", "distribution", "volume_change")]
    assert promote("gold_member_summary", wh).refused_by == ["signoff"]


def test_a_member_facing_table_that_fans_out_fails_its_reconciliation_the_oracle_and_the_diff(wh: Path) -> None:
    assert promote("gold_member_summary", wh, signoffs=MEMBERS).ok
    d = promote("gold_member_summary", wh, signoffs=MEMBERS, faults=frozenset({"join_fans_out"}))
    assert d.refused_by == ["contract", "oracle", "data_diff"]
    (reconciliation,) = d.results["contract"]
    assert reconciliation.startswith("gold_member_summary: 3 row(s) break counts_are_the_members_results against their rows in silver_results ")
    assert status(wh) == {"gold_member_summary": [1]}


def test_a_phi_leak_fails_contract_policy_and_oracle(wh: Path) -> None:
    d = promote("gold_member_summary", wh, signoffs=MEMBERS, faults=frozenset({"phi_leak_gold"}))
    assert d.refused_by == ["contract", "oracle", "phi_policy"]


def test_a_stale_feed_stops_a_member_facing_table_through_the_tables_it_reads(wh: Path) -> None:
    d = promote("gold_member_summary", wh, signoffs=MEMBERS, faults=frozenset({"stale_feed"}))
    assert d.refused_by == ["upstream_monitors"]
    assert [p.split(":")[0] for p in d.results["upstream_monitors"]] == ["bronze_results", "silver_results"]


def test_a_phi_finding_is_matched_to_its_table_and_never_to_a_longer_name() -> None:
    findings = [Finding("rule", "gold_member_summary_v2", "gold_member_summary_v2.email is direct"), Finding("rule", "gold_member_summary", "gold_member_summary.email is direct")]
    assert phi_problems(findings, ["gold_member_summary"]) == ["rule: gold_member_summary.email is direct"]
    assert phi_problems(findings, ["gold_member"]) == []


def _reopened(feed: Feed) -> Feed:
    """The same feed after the lab re-opens its first order: one status moves from REVIEWED to RESULTED."""
    def reopen(requisitions: list[dict[str, Any]]) -> None:
        assert requisitions[0]["status"] == "REVIEWED"
        requisitions[0]["status"] = "RESULTED"
    return with_bronze(feed, "bronze_requisitions", reopen)


def test_an_internal_metric_shift_needs_a_declared_change(wh: Path, feed: Feed, repo: Path) -> None:
    assert promote("silver_requisitions", wh, signoffs=PLATFORM, repo=repo).ok
    first = feed.bronze["bronze_requisitions"][0]["requisition_id"]
    d = promote("silver_requisitions", wh, feed=_reopened(feed), repo=repo)
    assert d.refused_by == ["data_diff"]
    assert d.results["data_diff"] == [
        f"silver_requisitions.status: 1 value(s) changed (first: ('{first}',) 'REVIEWED' -> 'RESULTED'), and no Data-Change: silver_requisitions.status trailer"
    ]
    _declare(repo, "silver_requisitions.status the lab re-opened one order", "silver_requisitions.type not needed")
    d = promote("silver_requisitions", wh, feed=_reopened(feed), repo=repo)
    assert d.ok and d.version == 2
    assert d.allowed == {"data_diff": {"silver_requisitions.status": "the lab re-opened one order"}}
    assert _query(wh, "SELECT version, allowed, git_commit FROM _versions ORDER BY version") == [
        (1, "{}", _git(repo, "rev-parse", "HEAD~1")),
        (2, '{"data_diff": {"silver_requisitions.status": "the lab re-opened one order"}}', _git(repo, "rev-parse", "HEAD")),
    ]


def test_a_trailer_from_before_the_live_version_declares_nothing(wh: Path, feed: Feed, repo: Path) -> None:
    """A trailer excuses the change it was written for. One on a commit the live version already includes is not read again."""
    _declare(repo, "silver_requisitions.status an earlier re-opening, long since live")
    assert promote("silver_requisitions", wh, signoffs=PLATFORM, repo=repo).ok
    d = promote("silver_requisitions", wh, feed=_reopened(feed), repo=repo)
    assert d.refused_by == ["data_diff"] and d.allowed == {}
    assert status(wh) == {"silver_requisitions": [1]}


def test_promotion_stops_when_head_does_not_descend_from_the_live_versions_commit(wh: Path, repo: Path) -> None:
    assert promote("silver_requisitions", wh, signoffs=PLATFORM, repo=repo).ok
    built_from = _git(repo, "rev-parse", "HEAD")
    _git(repo, "commit", "-q", "--amend", "--allow-empty", "-m", "history rewritten under the live version")
    with pytest.raises(RuntimeError, match=f"silver_requisitions v1: commit {built_from} is not an ancestor of HEAD"):
        promote("silver_requisitions", wh, repo=repo)
    assert status(wh) == {"silver_requisitions": [1]}


def test_an_allowance_cannot_override_the_oracle(wh: Path, repo: Path) -> None:
    assert promote("gold_biomarker_summary", wh, signoffs=CLINICAL, repo=repo).ok
    _declare(repo, "gold_biomarker_summary.mean_of_numeric because I say so", "gold_biomarker_summary.median_of_numeric because I say so")
    d = promote("gold_biomarker_summary", wh, signoffs=CLINICAL, faults=frozenset({"unit_factor_wrong"}), repo=repo)
    assert d.refused_by == ["upstream_contract", "oracle"] and d.results["data_diff"] == []
    assert status(wh) == {"gold_biomarker_summary": [1]}


@pytest.mark.parametrize("reason", ["", "   "])
def test_an_allowance_with_no_reason_is_refused_by_name(wh: Path, reason: str, repo: Path) -> None:
    assert promote("gold_biomarker_summary", wh, signoffs=CLINICAL, repo=repo).ok
    _declare(repo, f"gold_biomarker_summary.mean_of_numeric{reason}")
    with pytest.raises(ValueError, match="Data-Change: gold_biomarker_summary.mean_of_numeric gives no reason"):
        promote("gold_biomarker_summary", wh, signoffs=CLINICAL, repo=repo)
    assert status(wh) == {"gold_biomarker_summary": [1]}


def test_rollback_restores_the_previous_version_with_one_command(wh: Path, feed: Feed, repo: Path) -> None:
    assert promote("silver_requisitions", wh, signoffs=PLATFORM, repo=repo).ok
    _declare(repo, "silver_requisitions.status the lab re-opened one order")
    assert promote("silver_requisitions", wh, feed=_reopened(feed), repo=repo).ok
    reopened = "SELECT count(*) FROM silver_requisitions WHERE status = 'RESULTED'"
    assert _query(wh, reopened) == [(1,)]
    assert rollback("silver_requisitions", wh) == {"silver_requisitions": 1}
    assert _query(wh, reopened) == [(0,)]
    assert status(wh) == {"silver_requisitions": [1]}
    with pytest.raises(ValueError, match="nothing to roll back to"):
        rollback("silver_requisitions", wh)
    assert promote("silver_requisitions", wh, repo=repo).version == 3
    assert status(wh) == {"silver_requisitions": [1, 3]}


def test_a_rollback_spends_the_trailers_the_rolled_back_version_used(wh: Path, feed: Feed, repo: Path) -> None:
    """Rolling v2 back says v2 was wrong. The trailer that let it through does not let the same build through again."""
    assert promote("silver_requisitions", wh, signoffs=PLATFORM, repo=repo).ok
    assert promote("silver_requisitions", wh, feed=_reopened(feed), repo=repo).refused_by == ["data_diff"]
    _declare(repo, "silver_requisitions.status the lab re-opened one order")
    assert promote("silver_requisitions", wh, feed=_reopened(feed), repo=repo).version == 2
    assert rollback("silver_requisitions", wh) == {"silver_requisitions": 1}
    _git(repo, "commit", "-q", "--allow-empty", "-m", "an unrelated fix, declaring nothing")
    d = promote("silver_requisitions", wh, feed=_reopened(feed), repo=repo)
    assert d.refused_by == ["data_diff"] and d.allowed == {}
    assert status(wh) == {"silver_requisitions": [1]}
    _declare(repo, "silver_requisitions.status the lab re-opened the order again, and this time it stands")
    d = promote("silver_requisitions", wh, feed=_reopened(feed), repo=repo)
    assert d.version == 3 and d.allowed == {"data_diff": {"silver_requisitions.status": "the lab re-opened the order again, and this time it stands"}}


def test_after_a_rollback_promotion_stops_when_head_does_not_descend_from_the_rolled_back_versions_commit(wh: Path, feed: Feed, repo: Path) -> None:
    assert promote("silver_requisitions", wh, signoffs=PLATFORM, repo=repo).ok
    _declare(repo, "silver_requisitions.status the lab re-opened one order")
    assert promote("silver_requisitions", wh, feed=_reopened(feed), repo=repo).version == 2
    rolled_back = _git(repo, "rev-parse", "HEAD")
    assert rollback("silver_requisitions", wh) == {"silver_requisitions": 1}
    _git(repo, "reset", "-q", "--hard", "HEAD~1")
    with pytest.raises(RuntimeError, match=f"silver_requisitions v2: commit {rolled_back} is not an ancestor of HEAD"):
        promote("silver_requisitions", wh, feed=_reopened(feed), repo=repo)


def test_after_a_rollback_a_rebased_copy_of_the_rolled_back_commit_does_not_declare_the_change_again(wh: Path, feed: Feed, repo: Path) -> None:
    """The copy has a new id, so the commits after the rolled-back one would include it and its spent trailer."""
    assert promote("silver_requisitions", wh, signoffs=PLATFORM, repo=repo).ok
    _git(repo, "checkout", "-q", "-b", "fix")
    _declare(repo, "silver_requisitions.status the lab re-opened one order")
    assert promote("silver_requisitions", wh, feed=_reopened(feed), repo=repo).version == 2
    rolled_back = _git(repo, "rev-parse", "HEAD")
    assert rollback("silver_requisitions", wh) == {"silver_requisitions": 1}
    _git(repo, "checkout", "-q", "-")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "an unrelated fix, declaring nothing")
    _git(repo, "checkout", "-q", "fix")
    _git(repo, "rebase", "-q", "--keep-empty", "@{-1}")
    assert _git(repo, "log", "-1", "--format=%(trailers:key=Data-Change,valueonly)") == "silver_requisitions.status the lab re-opened one order"
    with pytest.raises(RuntimeError, match=f"silver_requisitions v2: commit {rolled_back} is not an ancestor of HEAD"):
        promote("silver_requisitions", wh, feed=_reopened(feed), repo=repo)
    assert status(wh) == {"silver_requisitions": [1]}


def test_rollback_moves_every_live_table_of_the_build_in_one_transaction(wh: Path) -> None:
    pair = ["silver_results", "gold_biomarker_summary"]
    assert all(d.ok for d in promote_set(pair, wh, signoffs=PLATFORM | CLINICAL))
    assert all(d.ok for d in promote_set(pair, wh, signoffs=PLATFORM | CLINICAL))
    assert rollback("silver_results", wh) == {"silver_results": 1, "gold_biomarker_summary": 1}
    assert status(wh) == {"gold_biomarker_summary": [1], "silver_results": [1]}
    assert mixed_builds(wh) == []


def test_status_warns_when_a_live_table_was_built_from_another_version_of_a_table_it_reads(wh: Path) -> None:
    together = promote_set(["silver_results", "gold_biomarker_summary"], wh, signoffs=PLATFORM | CLINICAL)
    assert mixed_builds(wh) == []
    alone = promote("gold_biomarker_summary", wh)
    assert mixed_builds(wh) == [
        f"gold_biomarker_summary v2 (build {alone.build_id}) was built from another silver_results than the live v1 (build {together[0].build_id})",
    ]
    assert _query(wh, "SELECT reads FROM _versions WHERE version = 2") == [('["bronze_biomarkers", "bronze_requisitions", "bronze_results", "silver_results"]',)]


def test_a_build_does_not_roll_back_while_one_of_its_tables_has_no_version_before(wh: Path) -> None:
    assert promote("silver_results", wh, signoffs=PLATFORM).ok
    assert all(d.ok for d in promote_set(["silver_results", "gold_biomarker_summary"], wh, signoffs=CLINICAL))
    with pytest.raises(ValueError, match="gold_biomarker_summary has 1 published version\\(s\\); nothing to roll back to, and build [0-9a-f]{12} moves gold_biomarker_summary, silver_results together"):
        rollback("gold_biomarker_summary", wh)
    assert status(wh) == {"gold_biomarker_summary": [1], "silver_results": [1, 2]}


def test_a_tier_lowered_since_the_live_version_needs_a_declared_change(wh: Path, repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert promote("gold_member_summary", wh, signoffs=MEMBERS, repo=repo).ok
    contracts = load_contracts()
    lowered = {**contracts, "gold_member_summary": replace(contracts["gold_member_summary"], tier="exploratory")}
    monkeypatch.setattr(promote_module, "load_contracts", lambda: lowered)
    d = promote("gold_member_summary", wh, repo=repo)
    assert d.refused_by == ["tier"]
    assert d.results["tier"] == [
        "gold_member_summary: tier is exploratory where v1 was promoted as member-facing, which drops phi_policy, terms, data_diff, distribution, "
        "volume_change, first_version, signoff, and no Data-Change: gold_member_summary.tier [tier] trailer"
    ]
    _declare(repo, "gold_member_summary.tier [tier] the summary moves to a sandbox for an experiment")
    d = promote("gold_member_summary", wh, repo=repo)
    assert d.ok and d.allowed == {"tier": {"gold_member_summary.tier": "the summary moves to a sandbox for an experiment"}}
    assert _query(wh, "SELECT version, tier FROM _versions ORDER BY version") == [(1, "member-facing"), (2, "exploratory")]
    monkeypatch.setattr(promote_module, "load_contracts", lambda: contracts)
    assert promote("gold_member_summary", wh, signoffs=MEMBERS, repo=repo).results["tier"] == []  # raising a tier needs nothing declared


def _glucose_recalibrated(feed: Feed, factor: float) -> Feed:
    """Every glucose final the lab sent once and in mg/dL read `factor` times higher, and flagged against the lab's 65 - 99 again, so every row is valid."""
    def recalibrate(results: list[dict[str, Any]]) -> None:
        sent = Counter(r["result_id"] for r in results)
        for r in results:
            if r["biomarker_name"] == "Glucose" and r["unit"] == "mg/dL" and r["result_status"] == "final" and sent[r["result_id"]] == 1 and is_number(r["result_text"]):
                value = round(float(r["result_text"]) * factor, 1)
                r["result_text"], r["lab_out_of_range"] = f"{value:g}", not 65 <= value <= 99
    return with_results(feed, recalibrate)


def _with_contract(monkeypatch: pytest.MonkeyPatch, table: str, edit: Callable[[Contract], Contract]) -> None:
    """Promotion reads `table`'s contract as `edit` leaves it, as it would after a commit that edits the YAML."""
    contracts = load_contracts()
    edited = {**contracts, table: edit(contracts[table])}
    monkeypatch.setattr(promote_module, "load_contracts", lambda: edited)


def _limit(column: str, limit: str, value: Optional[float]) -> Callable[[Contract], Contract]:
    """An edit that sets one distribution limit of one column."""
    def edit(contract: Contract) -> Contract:
        rule = replace(contract.column(column).distribution, **{limit: value})
        return replace(contract, columns=tuple(replace(c, distribution=rule) if c.name == column else c for c in contract.columns))
    return edit


TERMS_DECIDE = "these decide what the keyed diff, the distribution rules and the row-count limit excuse"


def test_a_revision_column_added_since_the_live_version_needs_a_declared_change(wh: Path, feed: Feed, repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Naming result_text a revision column would let the commit that names it excuse 20 glucose values read 8% high as restated rows."""
    monkeypatch.setitem(promote_module.RULES, "oracle", lambda case: None)  # a lab recalibrating is what no answer key knows of
    assert promote("silver_results", wh, signoffs=PLATFORM, repo=repo).ok
    recalibrated = _glucose_recalibrated(feed, 1.08)
    assert promote("silver_results", wh, feed=recalibrated, repo=repo).refused_by == ["data_diff", "distribution"]
    _with_contract(monkeypatch, "silver_results", lambda c: replace(c, revision=("message_id", "result_text")))
    d = promote("silver_results", wh, feed=recalibrated, repo=repo)
    assert d.refused_by == ["terms"]
    assert d.results["terms"] == [
        f'silver_results: since v1, revision ["message_id"] -> ["message_id", "result_text"]; {TERMS_DECIDE}, and no Data-Change: silver_results.contract [terms] trailer'
    ]
    assert status(wh) == {"silver_results": [1]}
    _declare(repo, "silver_results.contract [terms] a new result text from the lab restates its row")
    d = promote("silver_results", wh, feed=recalibrated, repo=repo)
    assert d.ok and d.allowed == {"terms": {"silver_results.contract": "a new result text from the lab restates its row"}}
    assert _query(wh, "SELECT version, json_extract_string(terms, '$.revision'), allowed FROM _versions ORDER BY version") == [
        (1, '["message_id"]', "{}"),
        (2, '["message_id","result_text"]', '{"terms": {"silver_results.contract": "a new result text from the lab restates its row"}}'),
    ]


@pytest.mark.parametrize("edit,moved", [
    (lambda c: replace(c, max_row_change=1.0), "volume.max_change 0.2 -> 1.0"),
    (lambda c: replace(c, key=("result_id", "biomarker")), 'key ["result_id"] -> ["result_id", "biomarker"]'),
    (_limit("value", "max_paired_shift", 0.5), "value.distribution.max_paired_shift 0.05 -> 0.5"),
    (_limit("value", "max_paired_shift", 0.03), "value.distribution.max_paired_shift 0.05 -> 0.03"),
    (_limit("out_of_range", "max_psi", None), "out_of_range.distribution.max_psi 0.1 -> null"),
    (_limit("value", "max_paired_moved_share", 0.5), "value.distribution.max_paired_moved_share 0.1 -> 0.5"),
    (lambda c: replace(c, columns=tuple(replace(col, distribution=None) if col.name == "out_of_range" else col for col in c.columns)),
     'out_of_range.distribution.by "biomarker" -> null; out_of_range.distribution.kind "category" -> null; '
     "out_of_range.distribution.max_null_share_delta 0.05 -> null; out_of_range.distribution.max_psi 0.1 -> null"),
], ids=["row-count limit raised", "key widened", "paired limit raised", "paired limit lowered", "a limit removed", "paired share raised",
        "a column's distribution removed"])
def test_a_promotion_term_changed_since_the_live_version_in_either_direction_needs_a_declared_change(
    wh: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, edit: Callable[[Contract], Contract], moved: str,
) -> None:
    assert promote("silver_results", wh, signoffs=PLATFORM, repo=repo).ok
    _with_contract(monkeypatch, "silver_results", edit)
    d = promote("silver_results", wh, repo=repo)
    assert d.refused_by == ["terms"]
    assert d.results["terms"] == [f"silver_results: since v1, {moved}; {TERMS_DECIDE}, and no Data-Change: silver_results.contract [terms] trailer"]


@pytest.mark.parametrize("setting,value,moved", [
    ("NOISE_Z", 3.0, "profile.noise_z 4.0 -> 3.0"),
    ("MIN_ROWS", 20, "profile.min_rows 30 -> 20"),
], ids=["noise floor lowered", "fewest rows judged lowered"])
def test_a_profile_setting_changed_since_the_live_version_needs_a_declared_change(
    wh: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, setting: str, value: float, moved: str,
) -> None:
    """A commit that edits the module is the change; the setting as the process holds it is what promotion reads."""
    assert promote("silver_results", wh, signoffs=PLATFORM, repo=repo).ok
    monkeypatch.setattr(profile_module, setting, value)
    d = promote("silver_results", wh, repo=repo)
    assert d.refused_by == ["terms"]
    assert d.results["terms"] == [f"silver_results: since v1, {moved}; {TERMS_DECIDE}, and no Data-Change: silver_results.contract [terms] trailer"]


def test_only_a_table_the_profile_rules_judge_holds_the_profile_settings_as_terms() -> None:
    contracts = load_contracts()
    assert promotion_terms(contracts["gold_member_summary"]) == {"key": ["member_key"], "revision": ["data_through"], "volume.max_change": None}
    for table in ("bronze_results", "silver_results"):
        assert {name: value for name, value in promotion_terms(contracts[table]).items() if name.startswith("profile.")} == {
            "profile.noise_z": 4.0, "profile.min_rows": 30,
        }, table


def test_a_raised_paired_share_that_would_pass_the_second_labs_glucose_read_low_needs_a_declared_change_and_the_version_records_it(
    wh: Path, feed: Feed, repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At a half, the paired rule passes the second lab's glucose read 8% low, which a tenth refuses."""
    monkeypatch.setitem(promote_module.RULES, "oracle", lambda case: None)  # a lab recalibrating is what no answer key knows of
    assert promote("silver_results", wh, signoffs=PLATFORM, repo=repo).ok
    reason = "the second lab recalibrated its glucose assay"
    _declare(repo, *(f"silver_results.{column} [data_diff] {reason}" for column in ("result_text", "value", "out_of_range", "range_call")))
    low = _second_lab_glucose_recalibrated(feed, 0.92)
    assert promote("silver_results", wh, feed=low, repo=repo).refused_by == ["distribution"]
    _with_contract(monkeypatch, "silver_results", _limit("value", "max_paired_moved_share", 0.5))
    d = promote("silver_results", wh, feed=low, repo=repo)
    assert d.refused_by == ["terms"]
    assert d.results["terms"] == [
        f"silver_results: since v1, value.distribution.max_paired_moved_share 0.1 -> 0.5; {TERMS_DECIDE}, and no Data-Change: silver_results.contract [terms] trailer"
    ]
    _declare(repo, "silver_results.contract [terms] the second lab's analyser runs are a third of each biomarker")
    d = promote("silver_results", wh, feed=low, repo=repo)
    assert d.ok and d.allowed["terms"] == {"silver_results.contract": "the second lab's analyser runs are a third of each biomarker"}
    assert _query(wh, "SELECT version, json_extract_string(terms, '$.\"value.distribution.max_paired_moved_share\"') FROM _versions ORDER BY version") == [
        (1, "0.1"), (2, "0.5"),
    ]


def test_tables_promoted_together_share_a_build_id_and_tables_promoted_apart_do_not(wh: Path) -> None:
    together = promote_set(["silver_results", "gold_biomarker_summary"], wh, signoffs=PLATFORM | CLINICAL)
    assert [d.version for d in together] == [1, 1]
    apart = promote("gold_member_summary", wh, signoffs=MEMBERS)
    builds = live_builds(wh)
    assert builds["silver_results"] == builds["gold_biomarker_summary"] == together[0].build_id
    assert builds["gold_member_summary"] == apart.build_id != together[0].build_id
    assert _query(wh, "SELECT table_name, signoff FROM _versions ORDER BY 1") == [
        ("gold_biomarker_summary", "clinical-analytics, data-platform"), ("gold_member_summary", "member-insights"), ("silver_results", "clinical-analytics, data-platform"),
    ]


def test_a_set_promotes_all_of_its_tables_or_none(wh: Path) -> None:
    daily, members = promote_set(["gold_ai_summary_daily", "gold_member_summary"], wh)
    assert daily.ok and daily.version is None
    assert members.refused_by == ["first_version", "signoff"]
    assert not wh.exists()


def test_a_failure_while_publishing_leaves_the_warehouse_as_it_was(wh: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert promote("gold_ai_summary_daily", wh).version == 1
    before = _query(wh, "SELECT table_name FROM duckdb_tables() ORDER BY 1")
    point = promote_module._point

    def fail_on_the_second_table(con: duckdb.DuckDBPyConnection, table: str, version: int) -> None:
        if table == "gold_booking_funnel":
            raise RuntimeError("the warehouse went away")
        point(con, table, version)

    monkeypatch.setattr(promote_module, "_point", fail_on_the_second_table)
    with pytest.raises(RuntimeError, match="the warehouse went away"):
        promote_set(["gold_ai_summary_daily", "gold_booking_funnel"], wh, signoffs=frozenset({"growth-analytics"}))
    assert _query(wh, "SELECT table_name FROM duckdb_tables() ORDER BY 1") == before
    assert _query(wh, "SELECT table_name, version FROM _versions") == [("gold_ai_summary_daily", 1)]
    assert _query(wh, "SELECT table_name, action, version FROM _actions") == [("gold_ai_summary_daily", "promote", 1)]
    assert status(wh) == {"gold_ai_summary_daily": [1]}


def test_a_failure_while_rolling_back_leaves_the_live_version_where_it_was(wh: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert promote("gold_ai_summary_daily", wh).version == 1
    assert promote("gold_ai_summary_daily", wh).version == 2

    def fail(con: duckdb.DuckDBPyConnection, table: str, version: int) -> None:
        raise RuntimeError("the warehouse went away")

    monkeypatch.setattr(promote_module, "_point", fail)
    with pytest.raises(RuntimeError, match="the warehouse went away"):
        rollback("gold_ai_summary_daily", wh)
    assert status(wh) == {"gold_ai_summary_daily": [1, 2]}
    assert _query(wh, "SELECT action, version FROM _actions ORDER BY seq") == [("promote", 1), ("promote", 2)]


def _conflicted(feed: Feed) -> Feed:
    """A second message for a current version with another value: nothing in bronze is malformed, and silver sets it aside."""
    seed = only_delivery(feed, feed.truth.members[0].results[0]["id"])
    return with_results(feed, lambda results: results.append({**seed, "message_id": "lab-00001-v1-again", "result_text": "7.77"}))


def test_gold_needs_an_empty_quarantine_or_a_declared_one(wh: Path, feed: Feed, repo: Path) -> None:
    assert promote("gold_biomarker_summary", wh, signoffs=CLINICAL, repo=repo).ok
    d = promote("gold_biomarker_summary", wh, feed=_conflicted(feed), repo=repo)
    assert d.refused_by == ["upstream_contract"]
    (problem,) = d.results["upstream_contract"]
    assert problem.startswith("silver_results: 1 row(s) set aside in quarantine_results; first: message_id=lab-00001-v1-again")
    _declare(repo, "quarantine_results.rows [quarantine] the lab confirmed its first value stands")
    d = promote("gold_biomarker_summary", wh, feed=_conflicted(feed), repo=repo)
    assert d.ok and d.allowed == {"quarantine": {"quarantine_results.rows": "the lab confirmed its first value stands"}}
    assert _query(wh, "SELECT allowed FROM _versions WHERE version = 2") == [('{"quarantine": {"quarantine_results.rows": "the lab confirmed its first value stands"}}',)]


def test_a_trailer_that_does_not_name_the_quarantine_does_not_waive_it(wh: Path, feed: Feed, repo: Path) -> None:
    assert promote("gold_biomarker_summary", wh, signoffs=CLINICAL, repo=repo).ok
    _declare(repo, "quarantine_results.rows the lab confirmed its first value stands")
    d = promote("gold_biomarker_summary", wh, feed=_conflicted(feed), repo=repo)
    assert d.refused_by == ["upstream_contract"] and d.allowed == {}


def test_a_first_version_has_no_live_version_to_declare_a_change_against(wh: Path, feed: Feed, repo: Path) -> None:
    _declare(repo, "quarantine_results.rows [quarantine] the lab confirmed its first value stands")
    d = promote("gold_biomarker_summary", wh, signoffs=CLINICAL, feed=_conflicted(feed), repo=repo)
    assert d.refused_by == ["upstream_contract"] and d.allowed == {}
    assert status(wh) == {}


def test_a_shift_in_the_incoming_data_is_refused_against_the_live_profile(wh: Path, feed: Feed, repo: Path) -> None:
    assert promote("bronze_results", wh, signoffs=LAB, repo=repo).ok
    # 95 of 2286 rows gain a suffix: the share of text that is no number goes from 212 / 2286 to 307 / 2286. At these row counts
    # sampling alone moves it by up to 4 * sqrt(0.11352 * 0.88648 * 2 / 2286) = 0.03753, and it moved 0.04156. Sixteen of the 95
    # are among glucose's 204 rows, which held no such text before; that group's share and shape move too.
    suffixed = shifted(feed, SHIFTS["flag_suffix"], 95)
    d = promote("bronze_results", wh, feed=suffixed, repo=repo)
    assert d.refused_by == ["distribution"]
    assert d.results["distribution"] == [
        "bronze_results.result_text: non_numeric share went from 0.09274 to 0.1343 (limit 0.03753 at these row counts) (and 2 more), "
        "and no Data-Change: bronze_results.result_text [distribution] trailer"
    ]
    assert "data_diff" not in d.results  # bronze_results has no key to match rows on
    _declare(repo, "bronze_results.result_text the lab now appends its flag")
    assert promote("bronze_results", wh, feed=suffixed, repo=repo).refused_by == ["distribution"]  # that trailer waives the keyed diff only
    _declare(repo, "bronze_results.result_text [distribution] the lab now appends its flag; silver strips it")
    assert promote("bronze_results", wh, feed=suffixed, repo=repo).allowed == {
        "distribution": {"bronze_results.result_text": "the lab now appends its flag; silver strips it"},
    }


def test_glucose_twenty_percent_high_is_refused_by_the_paired_rule_after_the_keyed_diff_is_declared(wh: Path, feed: Feed, repo: Path) -> None:
    """A trailer that explains a changed value to the keyed diff does not explain a fifth more glucose in the same blood."""
    assert promote("silver_results", wh, signoffs=PLATFORM, repo=repo).ok
    precision = "glucose is now reported to the lab's full precision"
    _declare(repo, *(f"silver_results.{column} {precision}" for column in ("result_text", "value", "range_call")))
    d = promote("silver_results", wh, feed=scaled(feed, "Glucose", 1.2), repo=repo)
    # The flag rule sees the 18 values pushed across the lab's range, the oracle sees every one, and the paired rule sees the shift.
    # Glucose has a value in 107 results: 13 per full order (19 less one pending and five censored) and the three trend draws.
    assert d.refused_by == ["contract", "oracle", "distribution"]
    assert d.results["distribution"] == [
        "silver_results.value where biomarker = glucose: 107 of the 107 values both versions hold moved by more than 5%, by +20.0% at the median; "
        "the rule allows one, or 10% of them, and no Data-Change: silver_results.value [distribution] trailer"
    ]
    assert d.allowed == {"data_diff": {f"silver_results.{column}": precision for column in ("range_call", "result_text", "value")}}


def _second_lab_glucose_recalibrated(feed: Feed, factor: float) -> Feed:
    """The second lab's glucose read `factor` times higher, each of its flags set again against the range it printed, 3.61 - 5.50 mmol/L, so every row is valid."""
    def reflag(results: list[dict[str, Any]]) -> None:
        for r in results:
            if r["biomarker_name"] == "Glucose" and r["source"] == SECOND_LAB and is_number(r["result_text"]):
                assert r["reference_range"] == "3.61 - 5.50"
                r["lab_out_of_range"] = not 3.61 <= float(r["result_text"]) <= 5.50
    return with_results(scaled(feed, "Glucose", factor, SECOND_LAB), reflag)


def test_glucose_from_the_second_lab_ten_percent_high_is_refused_by_the_paired_rule_after_the_keyed_diff_is_declared(
    wh: Path, feed: Feed, repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One lab of two reading high moves 49 of the 107 glucose values both versions hold: 48 of the eight full orders and one trend draw. Their median does not move; their count does."""
    monkeypatch.setitem(promote_module.RULES, "oracle", lambda case: None)  # a lab recalibrating is what no answer key knows of
    assert promote("silver_results", wh, signoffs=PLATFORM, repo=repo).ok
    reason = "the second lab recalibrated its glucose assay"
    _declare(repo, *(f"silver_results.{column} [data_diff] {reason}" for column in ("result_text", "value", "out_of_range", "range_call")))
    d = promote("silver_results", wh, feed=_second_lab_glucose_recalibrated(feed, 1.1), repo=repo)
    assert d.refused_by == ["distribution"]
    assert d.results["distribution"] == [
        "silver_results.value where biomarker = glucose: 49 of the 107 values both versions hold moved by more than 5%, by +10.0% at the median; "
        "the rule allows one, or 10% of them, and no Data-Change: silver_results.value [distribution] trailer"
    ]
    assert d.allowed == {"data_diff": {f"silver_results.{column}": reason for column in ("out_of_range", "range_call", "result_text", "value")}}


def test_a_feed_that_loses_most_of_its_rows_is_refused_against_the_live_row_count(wh: Path, feed: Feed) -> None:
    assert promote("bronze_results", wh, signoffs=LAB).ok
    lost = with_results(feed, lambda results: results.__delitem__(slice(647, None)))
    d = promote("bronze_results", wh, feed=lost)
    assert d.results["volume_change"] == [
        "bronze_results: 647 rows where v1 has 2286, a change of -71.7% against a limit of 20%, and no Data-Change: bronze_results.rows [volume_change] trailer"
    ]
    assert d.results["monitors"] == []  # 647 rows is inside the contract's fixed band, and more than 150 of them are fresh


def test_a_warehouse_with_another_ledger_layout_is_refused_by_name(wh: Path) -> None:
    con = duckdb.connect(str(wh))
    con.execute("CREATE TABLE _versions (table_name VARCHAR, version INTEGER)")
    con.close()
    with pytest.raises(ValueError, match=r"records versions as \(table_name, version\); this code writes \(table_name, version, tier, terms, build_id, "):
        status(wh)


def test_unknown_table_is_refused(wh: Path) -> None:
    with pytest.raises(KeyError, match="no contract"):
        promote("gold_nope", wh)


def test_the_cli(wh: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, feed: Feed, repo: Path) -> None:
    monkeypatch.setattr(promote_module, "ROOT", repo)
    w = ["--warehouse", str(wh)]
    assert main([*w, "promote", "gold_member_summary"]) == 1
    out = capsys.readouterr().out
    assert "FAIL  gold_member_summary  signoff: needs sign-off by the owner, member-insights; got none" in out
    assert "not promoted: gold_member_summary refused by first_version, signoff" in out
    assert main([*w, "promote", "gold_member_summary", "gold_biomarker_summary", "--signoff", "member-insights", "--signoff", "clinical-analytics"]) == 0
    out = capsys.readouterr().out
    assert "promoted gold_member_summary to v1 (member-facing, build " in out and "promoted gold_biomarker_summary to v1 (internal, build " in out
    assert main([*w, "promote", "gold_member_summary", "--signoff", "member-insights", "--fault", "join_fans_out"]) == 1
    assert "(and " in capsys.readouterr().out
    assert main([*w, "rollback", "gold_member_summary"]) == 2
    assert main([*w, "promote", "gold_member_summary", "--signoff", "member-insights"]) == 0
    assert main([*w, "rollback", "gold_member_summary"]) == 0
    assert "now points at v1" in capsys.readouterr().out
    assert main([*w, "status"]) == 0
    out = capsys.readouterr().out
    assert "gold_member_summary        live v1  build " in out and "published [1]" in out
    assert main([*w, "promote", "gold_nope"]) == 2
    assert main([*w, "promote", "gold_member_summary", "--signoff", "member-insights", "--day", "2"]) == 0
    assert "promoted gold_member_summary to v3 (member-facing, build " in capsys.readouterr().out
    assert _query(wh, "SELECT count(*) FROM gold_member_summary") == [(12,)]  # the member who joined on day two


def test_the_cli_reads_a_declared_change_from_the_commits_since_the_live_version(
    wh: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, feed: Feed, repo: Path,
) -> None:
    monkeypatch.setattr(promote_module, "ROOT", repo)
    w = ["--warehouse", str(wh)]
    assert main([*w, "promote", "gold_biomarker_summary", "--signoff", "clinical-analytics"]) == 0
    monkeypatch.setattr(promote_module, "build_feed", lambda faults, day: _conflicted(feed))
    assert main([*w, "promote", "gold_biomarker_summary"]) == 1
    _declare(repo, "quarantine_results.rows [quarantine] the lab confirmed its first value stands")
    capsys.readouterr()
    assert main([*w, "promote", "gold_biomarker_summary"]) == 0
    assert "allowed  gold_biomarker_summary  quarantine  quarantine_results.rows: the lab confirmed its first value stands" in capsys.readouterr().out
    built_from = _git(repo, "rev-parse", "HEAD")
    _git(repo, "commit", "-q", "--amend", "--allow-empty", "-m", "history rewritten under the live version")
    assert main([*w, "promote", "gold_biomarker_summary"]) == 2
    assert f"gold_biomarker_summary v2: commit {built_from} is not an ancestor of HEAD" in capsys.readouterr().err


@pytest.mark.parametrize("option", [["--allow", "gold_biomarker_summary.mean_of_numeric because I say so"], ["--ref", "HEAD~20"]], ids=["--allow", "--ref"])
def test_the_command_line_takes_no_allowance_and_no_commit_range(wh: Path, capsys: pytest.CaptureFixture[str], option: list[str]) -> None:
    with pytest.raises(SystemExit) as refused:
        main(["--warehouse", str(wh), "promote", "gold_biomarker_summary", *option])
    assert refused.value.code == 2
    assert f"unrecognized arguments: {option[0]}" in capsys.readouterr().err
    assert not wh.exists()


@pytest.mark.parametrize("signoff", ["m", "member", "insights", "member-insight", "member-insights ", "Member-Insights", "member-insights-team", ""])
def test_only_the_owners_exact_name_is_a_sign_off(wh: Path, signoff: str) -> None:
    d = promote("gold_member_summary", wh, signoffs=frozenset({signoff}))
    assert not d.ok and len(d.results["signoff"]) == 1
    assert status(wh) == {}


# Every table each planted fault moves, and the requirements that must refuse it with every owner signing.
REFUSED: dict[tuple[str, str], str] = {
    ("censored_cast_to_bound", "silver_results"): "contract, oracle",
    # Moves no row: the registry breaks a published major version, so every table that reads events is refused.
    ("event_breaking_change", "bronze_events"): "event_registry",
    ("event_breaking_change", "silver_events"): "event_registry",
    ("event_breaking_change", "gold_booking_funnel"): "event_registry",
    ("event_breaking_change", "gold_ai_summary_daily"): "event_registry",
    ("join_fans_out", "gold_member_summary"): "contract, oracle",
    ("number_read_as_float", "silver_results"): "contract, oracle",
    ("number_read_as_float", "gold_biomarker_summary"): "upstream_contract, oracle",
    ("phi_leak_gold", "gold_member_summary"): "contract, oracle, phi_policy",
    ("silver_last_arrival_wins", "silver_results"): "contract, oracle",
    ("silver_last_arrival_wins", "silver_results_history"): "contract",
    ("silver_last_arrival_wins", "gold_biomarker_summary"): "upstream_contract, oracle",
    ("silver_last_arrival_wins", "gold_member_summary"): "upstream_contract, oracle",
    # A superseded partial kept as current is pending, but no partial precedes a draw old enough to be overdue: the full orders
    # were drawn at most 112 hours before the build, and no draw of the trend members has a lab number that is a multiple of 13.
    ("silver_no_dedup", "silver_results"): "contract, oracle",
    ("silver_no_dedup", "gold_biomarker_summary"): "upstream_contract, oracle",
    ("silver_no_dedup", "gold_member_summary"): "upstream_contract, oracle",
    ("stale_feed", "bronze_results"): "monitors",
    ("stale_feed", "silver_results"): "monitors, upstream_monitors",
    ("stale_feed", "silver_results_history"): "upstream_monitors",
    ("stale_feed", "gold_biomarker_summary"): "upstream_monitors",
    ("stale_feed", "gold_member_summary"): "upstream_monitors",
    ("tracker_skips_validation", "bronze_events"): "event_registry",
    ("tracker_skips_validation", "silver_events"): "contract, event_registry",
    ("tracker_skips_validation", "gold_booking_funnel"): "upstream_contract, event_registry, oracle",
    ("unit_factor_wrong", "silver_results"): "contract, oracle",
    ("unit_factor_wrong", "gold_biomarker_summary"): "upstream_contract, oracle",
}


@pytest.fixture(scope="module")
def cells() -> dict[tuple[str, str], str]:
    return {(c.fault, c.table): c.outcome for c in promotion_matrix.matrix()}


@pytest.mark.parametrize("fault,table", sorted(REFUSED))
def test_a_table_a_fault_moves_is_refused_on_an_empty_warehouse_with_every_owner_signing(fault: str, table: str, cells: dict[tuple[str, str], str]) -> None:
    assert cells[(fault, table)] == f"refused by {REFUSED[(fault, table)]}"


def test_the_matrix_has_a_cell_for_every_table_a_fault_moves_and_no_other(cells: dict[tuple[str, str], str]) -> None:
    assert set(cells) == set(REFUSED)
    assert promotion_matrix.moved_tables("event_breaking_change") == []
    assert promotion_matrix.judged_tables("event_breaking_change") == ["bronze_events", "silver_events", "gold_booking_funnel", "gold_ai_summary_daily"]
    assert promotion_matrix.moved_tables("join_fans_out") == ["gold_member_summary"]


def test_the_clean_build_promotes_every_table_so_the_gate_does_not_refuse_everything() -> None:
    control = promotion_matrix.control()
    assert [c.table for c in control] == list(promotion_matrix.TABLES)
    assert {c.outcome for c in control} == {PROMOTED}


def test_the_matrix_command_exits_1_on_a_promoted_cell_or_a_refused_control(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    clean = [Cell("(none)", "gold_member_summary", PROMOTED)]
    refused = [Cell("join_fans_out", "gold_member_summary", "refused by oracle")]
    monkeypatch.setattr(promotion_matrix, "control", lambda: clean)
    monkeypatch.setattr(promotion_matrix, "matrix", lambda: refused)
    assert promotion_matrix.main() == 0
    out = capsys.readouterr().out
    assert "Control, the clean build: 1 of 1 tables promote." in out and "1 of 1 refused, 0 promoted" in out
    assert (
        "Moves no table and no event schema, so there is nothing to promote: censored_cast_to_bound, event_breaking_change, number_read_as_float, phi_leak_gold, "
        "silver_last_arrival_wins, silver_no_dedup, stale_feed, tracker_skips_validation, unit_factor_wrong"
    ) in out
    monkeypatch.setattr(promotion_matrix, "matrix", lambda: [*refused, Cell("unit_factor_wrong", "silver_results", PROMOTED)])
    assert promotion_matrix.main() == 1
    assert "silver_results             promoted   <-- must be refused" in capsys.readouterr().out
    monkeypatch.setattr(promotion_matrix, "matrix", lambda: refused)
    monkeypatch.setattr(promotion_matrix, "control", lambda: [Cell("(none)", "gold_member_summary", "refused by oracle")])
    assert promotion_matrix.main() == 1
    assert "gold_member_summary: refused by oracle   <-- the clean build must promote" in capsys.readouterr().out


def _changed(column: str, *keys: str) -> dict[str, list[tuple[tuple[Any, ...], Any, Any]]]:
    return {column: [((key,), "before", "after") for key in keys]}


def test_the_keyed_diff_at_promotion_leaves_out_what_a_growing_feed_explains() -> None:
    """New keys and restated rows are the feed's doing. A lost key, and a value that changed under an unmoved revision, are not."""
    found = TableDiff("silver_results", 3, 4, added=[("new",)], removed=[("lost",)],
                      changed={**_changed("message_id", "restated"), **_changed("result_text", "restated", "rewritten"), **_changed("unit", "restated")})
    kept = unexplained(found, revision=("message_id",))
    assert (kept.added, kept.removed, kept.changed) == ([], [("lost",)], _changed("result_text", "rewritten"))
    assert unexplained(found, revision=()).changed == {
        **_changed("message_id", "restated"), **_changed("result_text", "restated", "rewritten"), **_changed("unit", "restated"),
    }


ALL_OWNERS = frozenset(c.owner for c in load_contracts().values())
RESULT_TABLES = ["bronze_results", "silver_results"]


@pytest.fixture(scope="module")
def day_one(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A warehouse in which day one of the feed is live for every table."""
    path = tmp_path_factory.mktemp("day-one") / "wh.duckdb"
    assert all(d.ok for d in promote_set(list(promotion_matrix.TABLES), path, ALL_OWNERS))
    return path


@pytest.fixture()
def live(day_one: Path, tmp_path: Path) -> Path:
    """A copy of the day-one warehouse a test may promote into."""
    return Path(shutil.copy(day_one, tmp_path / "wh.duckdb"))


def test_a_clean_next_day_load_promotes_every_table_with_no_trailer(live: Path) -> None:
    decisions = promote_set(list(promotion_matrix.TABLES), live, MEMBERS, feed=build_feed(day=2))
    assert [(d.table, d.refused_by, d.version, d.allowed) for d in decisions] == [(table, [], 2, {}) for table in promotion_matrix.TABLES]
    assert _query(live, "SELECT count(*) FROM silver_results__v1") == [(1833,)]
    assert _query(live, "SELECT count(*) FROM silver_results") == [(2062,)]  # 228 results of the member who joined, and one more glucose draw
    restated = "SELECT v1.result_status, v2.result_status, count(*) FROM silver_results__v1 v1 JOIN silver_results v2 USING (result_id) WHERE v2.message_id <> v1.message_id GROUP BY ALL ORDER BY ALL"
    assert _query(live, restated) == [("final", "corrected", 2), ("partial", "final", 44)]


def test_a_trailer_nobody_needed_is_not_recorded_as_used(live: Path, repo: Path, tmp_path: Path) -> None:
    wh = tmp_path / "own.duckdb"
    assert all(d.ok for d in promote_set(RESULT_TABLES, wh, ALL_OWNERS, repo=repo))
    _declare(repo, "silver_results.rows new results arrived", "silver_results.result_text [data_diff, distribution] not needed")
    decisions = promote_set(RESULT_TABLES, wh, feed=build_feed(day=2), repo=repo)
    assert [(d.ok, d.allowed) for d in decisions] == [(True, {}), (True, {})]


def test_a_key_the_live_version_has_and_the_candidate_lost_needs_declaring(live: Path) -> None:
    grown = build_feed(day=2)
    lost = grown.truth.members[4].results[0]["id"]
    d = promote("silver_results", live, feed=with_results(grown, lambda results: results.__setitem__(slice(None), [r for r in results if r["result_id"] != lost])))
    assert d.results["data_diff"] == ["silver_results: 1 row(s) removed, and no Data-Change: silver_results.rows trailer"]
    assert d.results["volume_change"] == []  # 2061 rows against 1833 is inside the limit, so the row count alone would pass it


def test_a_value_that_changes_under_the_same_message_needs_declaring_on_a_feed_that_grows(live: Path) -> None:
    """The planted factor moves 49 glucose values of day one, 4 of them across the top of their range. Their messages did not change, so the lab did not restate them.

    The second lab sends every other result in mmol/L: 48 of the 96 plain glucose numbers of the eight full orders (12 each), and
    one draw of the glucose trend. The four it printed as 5.50 read 99.088 against a range that ends at 99.
    """
    d = promote("silver_results", live, feed=build_feed(day=2), faults=frozenset({"unit_factor_wrong"}))
    assert "data_diff" in d.refused_by
    assert [problem.split(" (first: ")[0] for problem in d.results["data_diff"]] == ["silver_results.value: 49 value(s) changed", "silver_results.range_call: 4 value(s) changed"]


def _on_day_two_only(grown: Feed, day_one: Feed, edit: Callable[[dict[str, Any]], None]) -> Feed:
    """The day-two feed with `edit` applied to each result record that arrived on day two and to no record of day one."""
    known = {(r["message_id"], r["ingested_at"]) for r in day_one.bronze["bronze_results"]}

    def edit_new(results: list[dict[str, Any]]) -> None:
        for r in results:
            if (r["message_id"], r["ingested_at"]) not in known:
                edit(r)
    return with_results(grown, edit_new)


def _positive_reads_negative(r: dict[str, Any]) -> None:
    if r["result_text"] == "POSITIVE":
        r["result_text"] = "NEGATIVE"


def _bound_times_ten(r: dict[str, Any]) -> None:
    if (text := r["result_text"]) and text[0] in "<>" and text[-1].isdigit():
        mark = text.rstrip("0123456789.")
        r["result_text"] = f"{mark}{float(text[len(mark):]) * 10:g}"


def _glucose_and_a1c_times_ten(r: dict[str, Any]) -> None:
    if r["biomarker_name"] in ("Glucose", "Hemoglobin A1c") and (r["result_text"] or "<")[0].isdigit():
        r["result_text"] = f"{float(r['result_text']) * 10:g}"


def _drawn_a_day_early(r: dict[str, Any]) -> None:
    r["drawn_at"] = r["drawn_at"].replace("2026-08-18T", "2026-08-17T").replace("2026-08-13T", "2026-08-12T")


def _flag_inverted(r: dict[str, Any]) -> None:
    if r["lab_out_of_range"] is not None:
        r["lab_out_of_range"] = not r["lab_out_of_range"]


FLAG_RULE, CENSORED_RULE, MEASURES_RULE = "lab_flag_agrees_with_its_range", "censored_value_is_one_the_assay_reports", "number_is_one_the_assay_measures"
WORD_RULE, VISIT_RULE = "qualitative_text_is_one_the_assay_reports", "drawn_on_the_day_of_the_visit"
BEFORE_THE_VISIT_RULE = "drawn_no_earlier_than_the_visit"
WITHIN_THE_VISIT_RULE = "drawn_within_two_hours_of_the_visit"
# A fault in the records that arrive on day two, the rules that must refuse silver_results with the rows each counts,
# and what refuses bronze_results. Every key of these rows is new, so the keyed diff has nothing to compare them with.
NEW_ROW_FAULTS: dict[str, tuple[Callable[[dict[str, Any]], None], dict[str, int], list[str]]] = {
    # The member who joined has four: an ANA screen, urine bacteria, hepatitis C RNA and an HIV screen. Each NEGATIVE is the answer
    # its range names, NEGATIVE, NONE SEEN, NOT DETECTED or NON-REACTIVE, while the flag still calls it abnormal. Urine bacteria
    # and the HIV screen never report NEGATIVE.
    "a POSITIVE reads NEGATIVE": (_positive_reads_negative, {FLAG_RULE: 4, WORD_RULE: 2}, []),
    # The joined member's 57 censored results. Six move to where the lab's flag no longer agrees: glucose <40 and <41, platelets
    # <=20 and >392, potassium <2.5 and >5.19.
    "a censored bound is ten times too large": (_bound_times_ten, {CENSORED_RULE: 57, FLAG_RULE: 20}, []),
    # Bronze takes no mean of its result text, which mixes mg/dL and mmol/L; silver's row rules see every one. Of the critical
    # bound texts, glucose 249.99, 250 and 399.99 and A1c 9 and 12.5 land above what the assay measures; glucose 40 and 40.01
    # read 400 and 400.1, inside 20 - 600, and every one was already outside its range, so the flag agrees.
    "a glucose or A1c value is ten times too large": (_glucose_and_a1c_times_ten, {MEASURES_RULE: 23, FLAG_RULE: 13}, []),
    # 228 results of the member who joined and the one new glucose draw: a day off their visit, and a day before it.
    "the draw time is a day early": (_drawn_a_day_early, {VISIT_RULE: 229, BEFORE_THE_VISIT_RULE: 229, WITHIN_THE_VISIT_RULE: 229}, []),
    # 206 finished results of the member who joined (228 less 22 pending), the glucose draw, 44 late finals and 2 corrections.
    "the lab's flag is inverted": (_flag_inverted, {FLAG_RULE: 253}, []),
}


@pytest.mark.parametrize("name", NEW_ROW_FAULTS)
def test_a_fault_in_the_rows_that_arrive_on_day_two_is_refused_by_a_row_rule_with_no_answer_key(name: str, live: Path, feed: Feed, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(promote_module.RULES, "oracle", lambda case: None)
    edit, rules, bronze_refused_by = NEW_ROW_FAULTS[name]
    bronze, silver = promote_set(RESULT_TABLES, live, feed=_on_day_two_only(build_feed(day=2), feed, edit))
    broken = {problem.split(" break ")[1].split(" ")[0]: int(problem.split(" ")[1]) for problem in silver.results["contract"]}
    assert broken == rules
    assert bronze.refused_by == bronze_refused_by
    assert [need for need in silver.refused_by if need != "distribution"] == ["contract"]
    assert status(live)["silver_results"] == [1]


def test_with_no_answer_key_and_no_live_version_a_fan_out_and_a_wrong_factor_are_refused(wh: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(promote_module.RULES, "oracle", lambda case: None)
    fanned = promote("gold_member_summary", wh, signoffs=MEMBERS, faults=frozenset({"join_fans_out"}))
    assert fanned.refused_by == ["contract"]
    factor = promote("silver_results", wh, signoffs=PLATFORM, faults=frozenset({"unit_factor_wrong"}))
    assert factor.refused_by == ["contract"]
    assert [problem.split(" break ")[1].split(" ")[0] for problem in factor.results["contract"]] == ["lab_flag_agrees_with_its_range", "value_is_the_lab_number_in_the_catalog_unit"]
    assert status(wh) == {}
