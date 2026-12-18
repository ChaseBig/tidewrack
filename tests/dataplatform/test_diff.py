"""The data diff: a code change that moves a metric fails unless a commit declares it."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from dataplatform import diff
from dataplatform.contract import load_contracts
from dataplatform.contract_checks import generate, run_all
from dataplatform.diff import (
    FEED,
    ColumnSummary,
    diff_all,
    diff_table,
    diffed_tables,
    parse_trailers,
    render,
    snapshot,
    snapshot_at,
    summarize,
    trailers,
    trailers_since,
    violations,
)
from dataplatform.drift_limits import scaled
from dataplatform.feed import Feed
from dataplatform.pipeline import build, rows

DIFFED = [
    "silver_members", "silver_requisitions", "silver_results", "silver_results_history", "quarantine_results", "silver_events",
    "gold_biomarker_summary", "gold_member_summary", "gold_booking_funnel", "gold_ai_summary_daily",
]


@pytest.fixture(scope="module")
def clean() -> dict[str, Any]:
    return snapshot()


def test_the_diff_covers_every_silver_and_gold_table_that_holds_no_raw_identifier(clean: dict[str, Any]) -> None:
    assert diffed_tables() == DIFFED
    assert set(clean) == {*DIFFED, FEED}
    assert "vault_member_identity" not in clean  # it holds the member id and email


def test_the_same_code_gives_a_clean_diff(clean: dict[str, Any]) -> None:
    diffs = diff_all(clean, snapshot())
    assert [d.table for d in diffs] == sorted(DIFFED)
    assert all(d.clean and not d.summaries for d in diffs)
    assert violations(diffs, {}) == []
    assert snapshot()[FEED] == clean[FEED] != snapshot(frozenset({"stale_feed"}))[FEED]


def test_a_silent_metric_shift_fails_the_diff_and_two_generated_checks(clean: dict[str, Any]) -> None:
    """unit_factor_wrong changes one constant, and the mean moves by 0.06 mg/dL.

    Half the glucose results come from the second lab, so the factor moves the median as well as the mean.
    The 49 values it moves sum to 7596.36 mg/dL, so the mean of 107 moves by 7596.36 * 0.016 / 18 / 107 = 0.0631.
    Four of the moved values sat on the top of the range, 99 mg/dL, and now lie outside it. Two generated
    checks see the change with no answer key: the value is no longer the lab's number times the catalog's
    factor, and those four no longer agree with the lab's flag.
    """
    con = build(frozenset({"unit_factor_wrong"}))
    assert sorted(run_all(con, generate(load_contracts()))) == [
        "silver_results::consistent_with_value_is_the_lab_number_in_the_catalog_unit", "silver_results::rule_lab_flag_agrees_with_its_range",
    ]
    diffs = diff_all(clean, snapshot(frozenset({"unit_factor_wrong"})))
    changed = {(d.table, c) for d in diffs for c in d.changed}
    assert changed == {
        ("gold_biomarker_summary", "mean_of_numeric"), ("gold_biomarker_summary", "median_of_numeric"), ("silver_results", "value"), ("silver_results", "range_call"),
    }
    (key, before, after), = next(d for d in diffs if d.table == "gold_biomarker_summary").changed["mean_of_numeric"]
    assert key == ("glucose",) and after > before
    problems = violations(diffs, {})
    assert problems[:2] == [
        "gold_biomarker_summary.mean_of_numeric: 1 value(s) changed (first: ('glucose',) 148.916262 -> 148.979367), and no Data-Change: gold_biomarker_summary.mean_of_numeric trailer",
        "gold_biomarker_summary.median_of_numeric: 1 value(s) changed (first: ('glucose',) 82.08 -> 82.15296), and no Data-Change: gold_biomarker_summary.median_of_numeric trailer",
    ]
    # 107 glucose results are numbers and the second lab sends every other one in mmol/L: 48 of the eight full orders' 96 plain
    # numbers and one trend draw, so 49 values move, 5.61 mmol/L by 5.61 * 0.016.
    assert len(problems) == 4 and problems[2].startswith("silver_results.value: 49 value(s) changed (first: (") and problems[2].endswith(
        " 100.98 -> 101.06976), and no Data-Change: silver_results.value trailer"
    )
    assert problems[3].startswith("silver_results.range_call: 4 value(s) changed (first: (") and problems[3].endswith(
        " 'inside' -> 'outside'), and no Data-Change: silver_results.range_call trailer"
    )
    declared = {
        "gold_biomarker_summary.mean_of_numeric": "new factor", "gold_biomarker_summary.median_of_numeric": "new factor",
        "silver_results.value": "new factor", "silver_results.range_call": "new factor",
    }
    assert violations(diffs, declared) == []
    assert violations(diffs, {"gold_biomarker_summary.results": "wrong column"}) == problems
    silver = next(d for d in diffs if d.table == "silver_results")
    assert silver.summaries == {
        # The 49 moved values sum to 7596.36, so the mean of all 1833 rows moves by 7596.36 * 0.016 / 18 / 1833 = 0.006692.
        "value": (ColumnSummary(1833, 824, 124, 102.466921, 29.4, 1000.01), ColumnSummary(1833, 824, 126, 102.473613, 29.4, 1000.01)),
    }


def test_added_removed_rows_and_columns_need_their_own_trailer() -> None:
    base = [{"stage": "a", "members": 1}, {"stage": "b", "members": 2}]
    head = [{"stage": "a", "members": 1, "email": "x"}, {"stage": "c", "members": 3}]
    d = diff_table("gold_booking_funnel", ("stage",), base, head)
    assert (d.added, d.removed, d.columns_added, d.columns_removed, d.changed) == ([("c",)], [("b",)], ["email"], [], {})
    assert not d.clean
    assert violations([d], {}) == [
        "gold_booking_funnel: 1 row(s) added and 1 row(s) removed, and no Data-Change: gold_booking_funnel.rows trailer",
        "gold_booking_funnel: column email added, and no Data-Change: gold_booking_funnel.email trailer",
    ]
    assert violations([d], {"gold_booking_funnel.rows": "r", "gold_booking_funnel.email": "e"}) == []
    dropped = diff_table("gold_booking_funnel", ("stage",), head, base)
    assert dropped.columns_removed == ["email"]
    assert "column email dropped" in violations([dropped], {"gold_booking_funnel.rows": "r"})[0]


def test_floats_within_a_billionth_are_equal() -> None:
    d = diff_table("t", ("k",), [{"k": 1, "v": 1.0}], [{"k": 1, "v": 1.0 + 1e-12}])
    assert d.clean
    assert not diff_table("t", ("k",), [{"k": 1, "v": 1.0}], [{"k": 1, "v": 1.001}]).clean
    assert not diff_table("t", ("k",), [{"k": 1, "v": 1}], [{"k": 1, "v": "1"}]).clean


def test_trailer_parsing() -> None:
    text = "gold_member_summary.rows two new members\n\nnot a trailer\ngold_biomarker_summary.mean_of_numeric  factor fix \n"
    assert parse_trailers(text) == {"data_diff": {"gold_member_summary.rows": "two new members", "gold_biomarker_summary.mean_of_numeric": "factor fix"}}


def test_a_trailer_waives_the_keyed_diff_unless_it_names_other_requirements() -> None:
    text = (
        "silver_results.value [distribution] the lab recalibrated glucose\n"
        "silver_results.value code and data moved together\n"
        "bronze_results.rows [volume_change, data_diff] a second lab joined\n"
        "quarantine_results.rows [ quarantine ] the lab confirmed its first value stands\n"
    )
    assert parse_trailers(text) == {
        "distribution": {"silver_results.value": "the lab recalibrated glucose"},
        "data_diff": {"silver_results.value": "code and data moved together", "bronze_results.rows": "a second lab joined"},
        "volume_change": {"bronze_results.rows": "a second lab joined"},
        "quarantine": {"quarantine_results.rows": "the lab confirmed its first value stands"},
    }
    with pytest.raises(ValueError, match=r"Data-Change: silver_results.value names \[oracle\]; a trailer can waive data_diff, distribution, volume_change, quarantine, tier, terms$"):
        parse_trailers("silver_results.value [oracle] because I say so")
    with pytest.raises(ValueError, match="Data-Change: silver_results.value gives no reason"):
        parse_trailers("silver_results.value [distribution]")


@pytest.mark.parametrize("line", ["gold_member_summary.rows", "gold_member_summary.rows   "])
def test_a_trailer_with_no_reason_is_refused_by_name(line: str) -> None:
    with pytest.raises(ValueError, match="Data-Change: gold_member_summary.rows gives no reason; write what changed and why after the name"):
        parse_trailers(f"gold_biomarker_summary.mean_of_numeric factor fix\n{line}\n")


def test_a_table_with_no_key_cannot_be_diffed() -> None:
    with pytest.raises(ValueError, match="bronze_results has no key in its contract"):
        diff_table("bronze_results", (), [], [])


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args], cwd=repo, check=True, capture_output=True, text=True)
    return done.stdout.strip()


def test_trailers_are_read_from_the_commits_since_base(tmp_path: Path) -> None:
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "f").write_text("1")
    _git(repo, "add", "f")
    _git(repo, "commit", "-qm", "base\n\nData-Change: gold_x.y ignored, it is on the base")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "f").write_text("2")
    _git(repo, "commit", "-qam", "change\n\nData-Change: gold_biomarker_summary.mean_of_numeric glucose factor\nOther: x")
    assert trailers(base, cwd=repo) == {"data_diff": {"gold_biomarker_summary.mean_of_numeric": "glucose factor"}}
    assert trailers_since(base, cwd=repo) == trailers(base, cwd=repo)
    assert snapshot_at(base, cwd=repo) is None  # no data layer on that commit
    with pytest.raises(RuntimeError, match="git log"):
        trailers("nope", cwd=repo)
    rewritten_away = _git(repo, "rev-parse", "HEAD")
    _git(repo, "commit", "-q", "--amend", "-m", "the change, rewritten")
    with pytest.raises(RuntimeError, match=f"commit {rewritten_away} is not an ancestor of HEAD"):
        trailers_since(rewritten_away, cwd=repo)
    with pytest.raises(RuntimeError, match="unknown ref"):
        snapshot_at("nope", cwd=repo)


def test_the_base_build_runs_that_commits_own_code(clean: dict[str, Any]) -> None:
    base = snapshot_at("HEAD")
    assert base is not None
    assert all(d.clean for d in diff_all(base, clean))


def test_the_cli_fails_on_an_undeclared_shift_and_writes_reports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean: dict[str, Any]) -> None:
    monkeypatch.setattr(diff, "snapshot_at", lambda ref: clean)
    monkeypatch.setattr(diff, "trailers", lambda ref: {})
    md, js = tmp_path / "d.md", tmp_path / "d.json"
    assert diff.main(["--base", "x", "--head-fault", "unit_factor_wrong", "--markdown", str(md), "--json", str(js)]) == 1
    assert "**FAIL**" in md.read_text() and "('glucose',)" in md.read_text()
    assert json.loads(js.read_text())["ok"] is False
    assert "| silver_results.value | 1833 values, 824 null, 124 distinct, mean 102.467, p50 29.4, p99 1000.01 | 1833 values, 824 null, 126 distinct, mean 102.474, p50 29.4, p99 1000.01 |" in md.read_text()
    assert json.loads(js.read_text())["tables"]["silver_results"]["summaries"]["value"][1]["distinct"] == 126
    monkeypatch.setattr(diff, "trailers", lambda ref: {"data_diff": {
        "gold_biomarker_summary.mean_of_numeric": "factor fix", "gold_biomarker_summary.median_of_numeric": "factor fix",
        "silver_results.value": "factor fix", "silver_results.range_call": "factor fix",
    }})
    assert diff.main(["--base", "x", "--head-fault", "unit_factor_wrong"]) == 0
    assert diff.main(["--base", "x"]) == 0
    monkeypatch.setattr(diff, "snapshot_at", lambda ref: None)
    assert diff.main(["--base", "x"]) == 0


def test_the_cli_reports_git_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(ref: str) -> None:
        raise RuntimeError("no such ref")

    monkeypatch.setattr(diff, "snapshot_at", boom)
    assert diff.main(["--base", "x"]) == 2


def test_the_cli_reports_a_trailer_with_no_reason(monkeypatch: pytest.MonkeyPatch, clean: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> None:
    def empty(ref: str) -> dict[str, str]:
        return parse_trailers("gold_member_summary.rows")

    monkeypatch.setattr(diff, "snapshot_at", lambda ref: clean)
    monkeypatch.setattr(diff, "trailers", empty)
    assert diff.main(["--base", "x"]) == 2
    assert "Data-Change: gold_member_summary.rows gives no reason" in capsys.readouterr().err


def test_dump_writes_gold(tmp_path: Path) -> None:
    out = tmp_path / "g.json"
    assert diff.main(["--dump", str(out)]) == 0
    assert set(json.loads(out.read_text())) == {*DIFFED, FEED}


def test_a_change_that_moves_only_silver_fails_the_diff(clean: dict[str, Any]) -> None:
    """A member's display text that loses its trailing zero moves no gold number. The gold tables alone would pass it."""
    head = json.loads(json.dumps(clean))
    row = next(r for r in head["silver_results"] if r["result_text"] == "0.80")
    row["result_text"] = "0.8"
    diffs = diff_all(clean, head)
    assert [d.table for d in diffs if not d.clean] == ["silver_results"]
    assert violations(diffs, {}) == [
        f"silver_results.result_text: 1 value(s) changed (first: ('{row['result_id']}',) '0.80' -> '0.8'), and no Data-Change: silver_results.result_text trailer"
    ]


def test_a_table_the_base_does_not_have_needs_a_rows_trailer(clean: dict[str, Any]) -> None:
    base = {table: found for table, found in clean.items() if table != "quarantine_results" and table != "silver_events"}
    assert violations(diff_all(base, clean), {}) == ["silver_events: 723 row(s) added, and no Data-Change: silver_events.rows trailer"]
    assert violations(diff_all(base, clean), {"silver_events.rows": "the diff now covers silver"}) == []


def test_the_keyed_diff_sees_a_tenth_of_a_percent_that_no_profile_rule_can(feed: Feed, clean: dict[str, Any]) -> None:
    """29 printed ALT values change, 5 of them resent copies, so 24 results move by one last digit each."""
    con = build(feed=scaled(feed, "ALT", 1.001))
    try:
        shifted = json.loads(json.dumps(rows(con, "silver_results"), default=str))
    finally:
        con.close()
    d = diff_table("silver_results", ("result_id",), clean["silver_results"], shifted)
    assert {column: len(moved) for column, moved in d.changed.items()} == {"result_text": 24, "value": 24}
    assert all(abs(after / before - 1.001) < 0.002 for _, before, after in d.changed["value"])


def test_a_column_summary_counts_values_and_places_numbers() -> None:
    table = [{"k": "a", "n": 1, "t": "x"}, {"k": "b", "n": 3, "t": None}, {"k": "c", "n": None, "t": "x"}, {"k": "d", "n": 100, "t": "y"}]
    assert summarize(table) == {
        "k": ColumnSummary(4, 0, 4),
        "n": ColumnSummary(4, 1, 3, mean=34.666667, p50=3.0, p99=100.0),
        "t": ColumnSummary(4, 1, 2),
    }
    assert summarize([]) == {}
    assert summarize([{"flag": True}, {"flag": False}]) == {"flag": ColumnSummary(2, 0, 2)}


def test_the_report_says_when_the_two_sides_did_not_build_from_the_same_feed() -> None:
    same = render([], [], {}, "main", True)
    assert "feed" not in same and same.endswith("**PASS**\n")
    assert "The two sides built from different feeds: the generator or the feed code changed." in render([], [], {}, "main", False)
    assert "main records no feed fingerprint, so this report cannot say whether the two sides built from the same feed." in render([], [], {}, "main", None)


def test_the_cli_reports_a_changed_feed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean: dict[str, Any]) -> None:
    md = tmp_path / "d.md"
    monkeypatch.setattr(diff, "trailers", lambda ref: {})
    monkeypatch.setattr(diff, "snapshot_at", lambda ref: {**clean, FEED: "another feed"})
    assert diff.main(["--base", "x", "--markdown", str(md)]) == 0
    assert "The two sides built from different feeds" in md.read_text()
    monkeypatch.setattr(diff, "snapshot_at", lambda ref: {table: found for table, found in clean.items() if table != FEED})
    assert diff.main(["--base", "x", "--markdown", str(md)]) == 0
    assert "x records no feed fingerprint" in md.read_text()


@pytest.mark.parametrize(
    "head,expected",
    [
        ([{"stage": "a", "members": 1}], "gold_booking_funnel: 1 row(s) removed, and no Data-Change: gold_booking_funnel.rows trailer"),
        ([{"stage": "a", "members": 1}, {"stage": "b", "members": 2}, {"stage": "c", "members": 3}], "gold_booking_funnel: 1 row(s) added, and no Data-Change: gold_booking_funnel.rows trailer"),
    ],
    ids=["rows only removed", "rows only added"],
)
def test_rows_only_removed_or_only_added_each_need_a_trailer(head: list[dict[str, Any]], expected: str) -> None:
    base = [{"stage": "a", "members": 1}, {"stage": "b", "members": 2}]
    d = diff_table("gold_booking_funnel", ("stage",), base, head)
    assert violations([d], {}) == [expected]
    assert violations([d], {"gold_booking_funnel.rows": "declared"}) == []


def test_a_rows_trailer_does_not_allow_a_changed_column() -> None:
    # A .rows trailer that also let every column change through passed.
    base = [{"stage": "a", "members": 1}]
    head = [{"stage": "a", "members": 2}, {"stage": "b", "members": 3}]
    d = diff_table("gold_booking_funnel", ("stage",), base, head)
    problems = violations([d], {"gold_booking_funnel.rows": "new stage"})
    assert problems == ["gold_booking_funnel.members: 1 value(s) changed (first: ('a',) 1 -> 2), and no Data-Change: gold_booking_funnel.members trailer"]
