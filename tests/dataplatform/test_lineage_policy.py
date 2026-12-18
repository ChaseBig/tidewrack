"""Lineage derived from the pipeline, alert routing, and the PHI policy rules."""

from __future__ import annotations

import copy
from dataclasses import replace

import pytest

from dataplatform import lineage, policy
from dataplatform.contract import load_contracts
from dataplatform.feed import Feed
from dataplatform.lineage import derive, downstream_columns, downstream_tables, route, table_lineage, upstream_tables
from dataplatform.pipeline import build
from dataplatform.policy import CHECKS, RULES, evaluate, raw_phi_columns
from dataplatform.tracking import load_registry, member_key


@pytest.fixture(scope="module")
def edges() -> dict[str, frozenset[str]]:
    return derive()


def test_lineage_follows_values_joins_and_filters(edges: dict[str, frozenset[str]]) -> None:
    assert downstream_columns("bronze_results.unit", edges) == [
        "gold_biomarker_summary.mean_of_numeric", "gold_biomarker_summary.median_of_numeric",
        # The second lab prints its range in its own unit, so the unit converts the bounds as it converts the value, and where a value lies against its range does not move.
        "silver_results.lab_unit", "silver_results.range_high", "silver_results.range_low", "silver_results.unit", "silver_results.value", "silver_results_history.unit",
    ]
    assert downstream_columns("bronze_results.raw", edges) == []
    assert downstream_columns("bronze_members.email", edges) == ["vault_member_identity.email"]
    assert [downstream_columns(f"vault_member_identity.{column}", edges) for column in ("member_key", "member_id", "patient_identifier", "email")] == [[], [], [], []]
    assert downstream_columns("bronze_results.source", edges) == []
    # A join key moves every column of the table it joins.
    assert "gold_member_summary.results" in edges["silver_requisitions.requisition_id"]
    assert downstream_columns("silver_events.occurred_at", edges) == ["gold_ai_summary_daily.day", "gold_ai_summary_daily.opens", "gold_booking_funnel.data_through"]
    with pytest.raises(KeyError, match="no lineage"):
        downstream_columns("gold_member_summary.results", edges)


def test_a_partial_run_agrees_with_the_full_one(edges: dict[str, frozenset[str]]) -> None:
    only = frozenset({"bronze_results.unit", "silver_events.event"})
    assert derive(frozenset(), only) == {k: edges[k] for k in only}


def test_routing_pages_the_owner_and_notifies_downstream(edges: dict[str, frozenset[str]]) -> None:
    contracts = load_contracts()
    r = route("bronze_results", edges, contracts)
    assert r.owner == "lab-integrations"
    assert r.notify == (
        ("gold_biomarker_summary", "clinical-analytics"), ("gold_member_summary", "member-insights"), ("quarantine_results", "lab-integrations"),
        ("silver_results", "data-platform"), ("silver_results_history", "data-platform"),
    )
    assert downstream_tables("silver_events", edges) == ["gold_ai_summary_daily", "gold_booking_funnel"]
    assert route("gold_member_summary", edges, contracts).notify == ()
    tables = table_lineage()
    assert tables["bronze_events"] == {"silver_events", "gold_booking_funnel", "gold_ai_summary_daily"}
    assert tables["bronze_results"] == {"silver_results", "silver_results_history", "quarantine_results", "gold_biomarker_summary", "gold_member_summary"}
    assert tables["quarantine_results"] == set()
    assert upstream_tables("gold_member_summary", tables) == ["bronze_biomarkers", "bronze_members", "bronze_requisitions", "bronze_results", "silver_members", "silver_requisitions", "silver_results"]
    with pytest.raises(KeyError, match="no contract"):
        route("nope", edges, contracts)


def test_the_lineage_cli(capsys: pytest.CaptureFixture[str]) -> None:
    assert lineage.main(["--column", "bronze_results.unit"]) == 0
    out = capsys.readouterr().out
    assert "feeds 8 column(s) in 3 table(s)" in out and "clinical-analytics" in out
    assert lineage.main(["--table", "silver_events"]) == 0
    out = capsys.readouterr().out
    assert "page product-analytics" in out and "notify growth-analytics" in out
    assert lineage.main(["--column", "nope.x"]) == 2


def test_the_clean_build_passes_every_rule() -> None:
    assert evaluate(build()) == []
    assert len(RULES) == 9
    assert list(CHECKS) == list(RULES)  # one function per rule, in the order the rules are stated
    assert "bronze_members.email" in raw_phi_columns(load_contracts())


def test_a_phi_column_leaking_to_gold_breaks_three_rules() -> None:
    faults = frozenset({"phi_leak_gold"})
    found = {f.rule for f in evaluate(build(faults), faults)}
    assert found == {"gold_columns_are_classified", "no_raw_phi_values_in_gold", "no_gold_column_reads_direct_phi", "nothing_reads_the_vault"}


def test_silver_members_holds_the_key_and_no_identifier_and_the_vault_holds_the_crosswalk(feed: Feed) -> None:
    con = build(feed=feed)
    try:
        assert [name for name, *_ in con.execute("DESCRIBE silver_members").fetchall()] == ["member_key", "sex"]
        assert [name for name, *_ in con.execute("DESCRIBE vault_member_identity").fetchall()] == ["member_key", "member_id", "patient_identifier", "email"]
        first = feed.truth.members[0].patient_id
        assert con.execute("SELECT member_id FROM vault_member_identity WHERE member_key = ?", [member_key(first)]).fetchall() == [(first,)]
    finally:
        con.close()
    contracts = load_contracts()
    assert contracts["vault_member_identity"].layer == "vault"
    assert [c.table for c in contracts.values() if c.layer != "bronze" and any(col.phi in ("direct", "identifier") for col in c.columns)] == ["vault_member_identity"]


def test_a_silver_table_that_declares_an_identifier_breaks_the_policy() -> None:
    contracts = load_contracts()
    members = contracts["silver_members"]
    with_email = replace(members, columns=(*members.columns, replace(members.columns[1], name="sex", phi="direct")))
    found = [str(f) for f in evaluate(build(), contracts={**contracts, "silver_members": with_email})]
    assert found == ["silver_declares_no_raw_phi: silver_members.sex is direct"]


def test_a_gold_table_that_reads_the_vault_is_named_column_by_column() -> None:
    """The planted leak joins the vault on member_key and copies the email, so the table moves with both."""
    faults = frozenset({"phi_leak_gold"})
    found = [f for f in evaluate(build(faults), faults) if f.rule == "nothing_reads_the_vault"]
    assert {f.table for f in found} == {"gold_member_summary"}
    assert "nothing_reads_the_vault: gold_member_summary.email changes with vault_member_identity.email" in [str(f) for f in found]
    assert "nothing_reads_the_vault: gold_member_summary.results changes with vault_member_identity.member_key" in [str(f) for f in found]
    assert not [f for f in found if "vault_member_identity.patient_identifier" in f.detail or "vault_member_identity.member_id" in f.detail]


def test_contract_level_rules() -> None:
    con = build()
    contracts = load_contracts()
    member = contracts["gold_member_summary"]
    as_identifier = replace(member, columns=tuple(replace(c, phi="identifier") if c.name == "sex" else c for c in member.columns))
    daily = contracts["gold_ai_summary_daily"]
    as_hashed = replace(daily, columns=tuple(replace(c, phi="hashed") if c.name == "opens" else c for c in daily.columns))
    found = [str(f) for f in evaluate(con, contracts={**contracts, "gold_member_summary": as_identifier, "gold_ai_summary_daily": as_hashed})]
    assert "gold_declares_no_raw_phi: gold_member_summary.sex is identifier" in found
    assert "exploratory_tables_hold_no_phi: gold_ai_summary_daily.opens is hashed" in found
    assert "hashed_columns_hold_hashes: gold_ai_summary_daily.opens: 2 value(s) are not hashes" in found


def test_an_exploratory_table_that_reads_phi_is_flagged() -> None:
    contracts = load_contracts()
    exploratory_members = replace(contracts["gold_member_summary"], tier="exploratory")
    found = {f.rule for f in evaluate(build(), contracts={**contracts, "gold_member_summary": exploratory_members})}
    assert found == {"exploratory_tables_hold_no_phi"}


def test_events_may_not_name_or_carry_phi() -> None:
    registry = load_registry()
    schemas = copy.deepcopy(registry.schemas)
    schemas["result_viewed"]["1.0"]["properties"]["email"] = {"type": "string"}
    found = [str(f) for f in evaluate(build(), registry=replace(registry, schemas=schemas))]
    assert found == ["events_carry_no_phi: result_viewed 1.0 declares email"]
    con = build()
    email = con.execute("SELECT email FROM bronze_members LIMIT 1").fetchone()
    assert email is not None
    con.execute("UPDATE bronze_events SET properties = '{\"note\": \"' || ? || '\"}' WHERE rowid = (SELECT min(rowid) FROM bronze_events)", [email[0]])
    assert [str(f) for f in evaluate(con)] == ["events_carry_no_phi: 1 stored event(s) hold a raw PHI value"]


def test_the_policy_cli(capsys: pytest.CaptureFixture[str]) -> None:
    assert policy.main() == 0
    assert "9 rules, 0 finding(s)" in capsys.readouterr().out


def test_a_row_count_change_marks_every_column_of_the_table() -> None:
    """Dropping or adding rows can leave a column's hash sum the same (a zero or a NULL row), so the count alone must mark it."""
    before = {"t": 3, "t.a": 10, "t.b": 20, "u": 1, "u.c": 5}
    after = {"t": 4, "t.a": 10, "t.b": 20, "u": 1, "u.c": 5}
    assert lineage._changed(before, after, ("t", "u")) == {"t.a", "t.b"}
    assert lineage._changed(before, dict(before), ("t", "u")) == set()


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE gold_member_summary SET member_key = md5(member_key)",
        "UPDATE gold_member_summary SET member_key = left(member_key, 32)",
        "UPDATE gold_member_summary SET member_key = upper(member_key)",
        "UPDATE gold_member_summary SET member_key = member_key || 'a'",
    ],
    ids=["md5", "truncated", "upper-case hex", "65 characters"],
)
def test_a_hashed_column_must_contain_full_lower_case_sha256(sql: str) -> None:
    con = build()
    try:
        assert not [f for f in evaluate(con) if f.rule == "hashed_columns_hold_hashes"]
        con.execute(sql)
        found = [str(f) for f in evaluate(con) if f.rule == "hashed_columns_hold_hashes"]
    finally:
        con.close()
    assert any(f.startswith("hashed_columns_hold_hashes: gold_member_summary.member_key:") for f in found), found
