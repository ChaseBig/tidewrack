"""Pruned lineage: nulling a column rebuilds only the statements that read its table, and finds the same edges as rebuilding everything."""

from __future__ import annotations

import duckdb
import pytest

from dataplatform import lineage
from dataplatform.faults import SQL_PLANTS
from dataplatform.lineage import Rebuild, derive, statement_reads
from dataplatform.pipeline import BRONZE, SILVER, VAULT, gold_sql, silver_sql, staged_sql


def _from_bronze(faults: frozenset[str] = frozenset()) -> Rebuild:
    return Rebuild(staged_sql(faults), {**silver_sql(faults), **gold_sql(faults)}, frozenset(BRONZE))


def _names(rebuild: Rebuild) -> tuple[list[str], list[str]]:
    return list(rebuild.staged), list(rebuild.tables)


def test_the_parser_lists_what_a_statement_reads_and_none_when_it_cannot_parse_it() -> None:
    assert statement_reads(gold_sql()["gold_member_summary"]) == {"silver_members", "silver_requisitions", "silver_results"}
    # A name a WITH clause defines is not a table: the funnel's stages are its own rows.
    assert statement_reads(gold_sql()["gold_booking_funnel"]) == {"silver_events"}
    assert statement_reads("SELECT 1 FROM") is None
    # Listing binds functions, so an unknown function or a missing file leaves the reads unknown as well.
    assert statement_reads("SELECT * FROM my_table_macro(1)") is None
    assert statement_reads("SELECT my_macro(x) FROM t") is None
    assert statement_reads("SELECT * FROM read_json_objects('no_such_file.ndjson')") is None
    assert statement_reads('SELECT * FROM "Silver_Events"') == {"silver_events"}


def test_a_bronze_column_rebuilds_the_statements_that_read_its_table_and_every_statement_that_reads_those() -> None:
    assert _names(_from_bronze().reached_from("bronze_events")) == ([], ["silver_events", "gold_booking_funnel", "gold_ai_summary_daily"])
    assert _names(_from_bronze().reached_from("bronze_results")) == (
        ["result_messages"],
        ["silver_results", "silver_results_history", "quarantine_results", "gold_biomarker_summary", "gold_member_summary"],
    )
    assert _names(_from_bronze().reached_from("bronze_members")) == (
        ["result_messages"],
        ["vault_member_identity", "silver_members", "silver_results", "silver_results_history", "quarantine_results", "gold_biomarker_summary", "gold_member_summary"],
    )


def test_a_silver_column_rebuilds_the_gold_statements_that_read_it_under_the_planted_statements() -> None:
    gold = Rebuild({}, gold_sql(), frozenset(VAULT + SILVER))
    assert _names(gold.reached_from("vault_member_identity")) == ([], [])
    assert _names(gold.reached_from("silver_events")) == ([], ["gold_booking_funnel", "gold_ai_summary_daily"])
    leaking = Rebuild({}, gold_sql(frozenset({"phi_leak_gold"})), frozenset(VAULT + SILVER))
    assert _names(leaking.reached_from("vault_member_identity")) == ([], ["gold_member_summary"])


def test_a_statement_the_parser_cannot_read_is_rebuilt_for_every_table_and_so_is_what_reads_it() -> None:
    statements = Rebuild(
        {}, {"reads_t": "SELECT * FROM t", "unparsed": "SELECT 1 FROM", "reads_unparsed": "SELECT * FROM unparsed", "reads_u": "SELECT * FROM u"}, frozenset({"t", "u", "x"})
    )
    assert _names(statements.reached_from("x")) == ([], ["unparsed", "reads_unparsed"])
    assert _names(statements.reached_from("t")) == ([], ["reads_t", "unparsed", "reads_unparsed"])


def test_a_table_named_in_another_case_is_the_same_table() -> None:
    statements = Rebuild({"Staged_T": "SELECT * FROM T"}, {"Reads_Staged_T": "SELECT * FROM staged_t", "reads_u": "SELECT * FROM u"}, frozenset({"t", "u"}))
    assert _names(statements.reached_from("t")) == (["Staged_T"], ["Reads_Staged_T"])
    assert _names(statements.reached_from("T")) == (["Staged_T"], ["Reads_Staged_T"])
    assert _names(statements.reached_from("u")) == ([], ["reads_u"])


def test_a_statement_that_reads_a_view_is_rebuilt_for_every_table_because_the_view_hides_what_it_reads() -> None:
    statements = Rebuild({}, {"reads_t": "SELECT * FROM t", "reads_view": "SELECT * FROM v", "reads_u": "SELECT * FROM u"}, frozenset({"t", "u"}))
    assert _names(statements.reached_from("t")) == ([], ["reads_t", "reads_view"])
    assert _names(statements.reached_from("u")) == ([], ["reads_view", "reads_u"])


def test_nulling_an_event_column_rebuilds_the_event_tables_only_and_puts_them_back(monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[str] = []
    real = lineage.build_layer

    def recorded(con: duckdb.DuckDBPyConnection, statements: dict[str, str], temporary: bool = False) -> None:
        built.extend(statements)
        real(con, statements, temporary)

    monkeypatch.setattr(lineage, "build_layer", recorded)
    edges = derive.__wrapped__(frozenset(), frozenset({"bronze_events.event", "silver_events.event"}))
    gold_event_columns = {"gold_booking_funnel.members", "gold_booking_funnel.events", "gold_booking_funnel.data_through", "gold_ai_summary_daily.day", "gold_ai_summary_daily.opens"}
    assert edges == {"bronze_events.event": {"silver_events.event", *gold_event_columns}, "silver_events.event": gold_event_columns}
    baseline = [*staged_sql(), *silver_sql(), *gold_sql()]
    bronze_nulled_then_restored = ["silver_events", "gold_booking_funnel", "gold_ai_summary_daily"] * 2
    silver_nulled_then_restored = ["gold_booking_funnel", "gold_ai_summary_daily"] * 2
    assert built == baseline + bronze_nulled_then_restored + silver_nulled_then_restored


def test_nulling_a_column_puts_its_table_and_every_table_that_reads_it_back_to_their_rows() -> None:
    """The next table's reach leaves these tables out, so they must already hold their own rows when it is measured."""
    reads_t = Rebuild({}, {"u": "SELECT x FROM t"}, frozenset({"t"}))
    with duckdb.connect() as con:
        con.execute("CREATE TABLE pristine_t AS SELECT * FROM (VALUES (1), (2)) AS v(x)")
        con.execute("CREATE TABLE t AS SELECT * FROM pristine_t")
        reads_t.run(con)
        edges = lineage._null_each_column(con, "t", [("x", "INTEGER")], reads_t, ("u",), lineage._profile(con, ("u",)))
        assert edges == {"t.x": {"u.x"}}
        assert con.execute("SELECT x FROM t ORDER BY x").fetchall() == [(1,), (2,)]
        assert con.execute("SELECT x FROM u ORDER BY x").fetchall() == [(1,), (2,)]


@pytest.mark.parametrize("faults", [frozenset(), *(frozenset({fault}) for fault in sorted(SQL_PLANTS))], ids=lambda faults: next(iter(faults), "clean"))
def test_the_pruned_lineage_equals_rebuilding_every_statement(faults: frozenset[str]) -> None:
    pruned = derive(faults)
    # Every bronze, vault and silver column: 133, of which bronze_requisitions.visit_utc_offset_minutes, bronze_results.biomarker_name_as_sent,
    # silver_requisitions.visit_utc_offset_minutes and silver_results_history.superseded_by came with the lab integration's third round.
    assert len(pruned) == 133
    assert pruned == derive(faults, prune=False)
