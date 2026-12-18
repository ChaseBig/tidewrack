"""The dbt and Lakeflow files are generated from the contracts, carry every contract line, and the copies in the repo are the current ones."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Callable

import duckdb
import pytest
import yaml

from dataplatform import emit
from dataplatform.contract import COLUMN_KEYS, FRESHNESS_KEYS, OVERDUE_KEYS, TABLE_KEYS, Freshness, load_contracts, parse
from dataplatform.emit import (
    EMITTED,
    MODELS,
    dbt_schema,
    emitted,
    lakeflow_expectations,
    main,
    row_expectations,
    source_freshness,
    spark_literal,
    stale_files,
)
from dataplatform.emitted.expectations import EXPECTATIONS
from tests.dataplatform.support import scratch_copy


def test_every_emitted_file_in_the_repo_is_what_the_contracts_generate() -> None:
    assert stale_files(EMITTED, emitted(load_contracts())) == [], "run `make data-emit`"


def test_each_vault_silver_and_gold_table_has_a_model_that_reads_the_built_table() -> None:
    contracts = load_contracts()
    models = {path.stem for path in emitted(contracts) if path.parent == MODELS and path.suffix == ".sql"}
    assert models == {table for table, c in contracts.items() if c.layer != "bronze"}
    assert emitted(contracts)[MODELS / "silver_results.sql"].splitlines()[1] == "select * from {{ var('built_schema', 'main') }}.silver_results"


ORDERS = {
    "table": "bronze_orders", "layer": "bronze", "tier": "internal", "owner": "lab-integrations", "description": "Orders as delivered.",
    "key": ["order_id"], "row_label": ["placed_at"], "raw_record": "raw",
    "columns": {
        "order_id": {"type": "VARCHAR", "nullable": False, "phi": "none"},
        "placed_at": {"type": "VARCHAR", "nullable": False, "phi": "none"},
        "raw": {"type": "VARCHAR", "nullable": False, "phi": "identifier"},
    },
    "volume": {"min_rows": 1, "max_rows": 10, "max_change": 0.2},
    "freshness": {"column": "placed_at", "max_age_hours": 24, "min_fresh_rows": 5, "max_future_skew_minutes": 7},
}
LINES = {
    "table": "silver_lines", "layer": "silver", "tier": "member-facing", "owner": "data-platform", "description": "One row per order line.",
    "key": ["order_id", "line"], "quarantine": "silver_set_aside", "revision": ["message_id"],
    "unique": {"sku_once": ["order_id", "sku"]},
    "rules": {"paid_in_full": "paid = price"},
    "consistent_with": {"same_order": {"table": "bronze_orders", "join": ["order_id"], "expect": "this.order_id = other.order_id"}},
    "reconciles_with": {"one_line_each": {"table": "bronze_orders", "join": ["order_id"], "expect": "count(other.order_id) = 1"}},
    "columns": {
        "order_id": {"type": "VARCHAR", "nullable": False, "phi": "none", "references": "bronze_orders.order_id"},
        "line": {"type": "INTEGER", "nullable": False, "phi": "none", "min": 1, "max": 99},
        "message_id": {"type": "VARCHAR", "nullable": False, "phi": "none"},
        "sku": {"type": "VARCHAR", "nullable": True, "phi": "none", "pattern": "^S[0-9]+\\.[0-9]$", "description": "Stock code."},
        "state": {"type": "VARCHAR", "nullable": True, "phi": "none", "allowed": ["open", "it's shut"]},
        "price": {"type": "DOUBLE", "nullable": True, "phi": "none", "min": 0, "distribution": {"as": "number", "by": "state", "max_mean_shift_se": 4}},
        "paid": {"type": "DOUBLE", "nullable": True, "phi": "none"},
    },
    "volume": {"min_rows": 1, "max_rows": 10},
    "freshness": {"column": "message_id", "max_age_hours": 1.5, "min_fresh_rows": 3, "max_future_skew_minutes": 5},
    "overdue": {"where": "paid IS NULL", "column": "message_id", "max_age_hours": 48},
}
SET_ASIDE = {
    "table": "silver_set_aside", "layer": "silver", "tier": "internal", "owner": "data-platform", "key": ["order_id"],
    "columns": {"order_id": {"type": "VARCHAR", "nullable": False, "phi": "none"}}, "volume": {"min_rows": 0, "max_rows": 10},
}
SMALL = {spec["table"]: parse(spec) for spec in (ORDERS, LINES, SET_ASIDE)}


def _emitted_tables() -> dict[str, dict[str, Any]]:
    schema = yaml.safe_load(dbt_schema(SMALL))
    return {table["name"]: table for table in (*schema["sources"][0]["tables"], *schema["models"])}


def _tests(node: dict[str, Any]) -> dict[str, Any]:
    """A table's or column's dbt tests: a test given its own name by that name, any other by its type, to its arguments."""
    found: dict[str, Any] = {}
    for test in node.get("data_tests", []):
        if isinstance(test, str):
            found[test] = {}
        else:
            ((kind, spec),) = test.items()
            found[spec.get("name", kind)] = spec["arguments"]
    return found


def _named(table: dict[str, Any], kind: str) -> dict[str, Any]:
    """The table's tests of one type that carry their own name, by that name without the table's prefix, to their arguments."""
    found = {}
    for test in table.get("data_tests", []):
        if isinstance(test, dict) and kind in test and "name" in test[kind]:
            found[test[kind]["name"].removeprefix(f"{table['name']}_")] = test[kind]["arguments"]
    return found


def _column(table: dict[str, Any], name: str) -> dict[str, Any]:
    return next(column for column in table["columns"] if column["name"] == name)


# For each key of the contract language, where the emitted dbt file carries it, read back from a table that uses it.
TABLE_FORM: dict[str, Callable[[dict[str, Any]], Any]] = {
    "table": lambda t: t["name"],
    "layer": lambda t: t["config"]["meta"]["layer"],
    "tier": lambda t: t["config"]["meta"]["tier"],
    "owner": lambda t: t["config"]["meta"]["owner"],
    "description": lambda t: t["description"],
    "key": lambda t: _named(t, "dbt_utils.unique_combination_of_columns")["unique_key"]["combination_of_columns"],
    "row_label": lambda t: t["config"]["meta"]["row_label"],
    "raw_record": lambda t: _tests(t)["source_fields"]["raw_record"],
    "columns": lambda t: _tests(t)["dbt_expectations.expect_table_columns_to_match_set"]["column_list"],
    "unique": lambda t: {name: args["combination_of_columns"] for name, args in _named(t, "dbt_utils.unique_combination_of_columns").items() if name != "unique_key"},
    "rules": lambda t: {name: args["expression"] for name, args in _named(t, "dbt_utils.expression_is_true").items()},
    "consistent_with": lambda t: _named(t, "consistent_with"),
    "reconciles_with": lambda t: _named(t, "reconciles_with"),
    "quarantine": lambda t: _tests(t)["quarantine_empty"]["quarantine"],
    "revision": lambda t: t["config"]["meta"]["revision"],
    "volume": lambda t: {**_tests(t)["dbt_expectations.expect_table_row_count_to_be_between"], "max_row_change": t["config"]["meta"].get("max_row_change")},
    "freshness": lambda t: _tests(t)["fresh_rows"],
    "overdue": lambda t: _tests(t)["overdue"],
}
COLUMN_FORM: dict[str, Callable[[dict[str, Any]], Any]] = {
    "type": lambda c: (c["data_type"], _tests(c)["dbt_expectations.expect_column_values_to_be_of_type"]["column_type"]),
    "nullable": lambda c: "not_null" not in _tests(c),
    "phi": lambda c: c["config"]["meta"]["phi"],
    "description": lambda c: c.get("description"),
    "allowed": lambda c: _tests(c)["accepted_values"]["values"],
    "pattern": lambda c: _tests(c)["dbt_expectations.expect_column_values_to_match_regex"]["regex"],
    "min": lambda c: _tests(c)["dbt_utils.accepted_range"]["min_value"],
    "max": lambda c: _tests(c)["dbt_utils.accepted_range"]["max_value"],
    "references": lambda c: _tests(c)["relationships"],
    "distribution": lambda c: c["config"]["meta"]["distribution"],
}


def test_the_two_contracts_below_use_every_key_of_the_contract_language() -> None:
    assert set(ORDERS) | set(LINES) == TABLE_KEYS
    assert {key for spec in (ORDERS, LINES) for column in spec["columns"].values() for key in column} == COLUMN_KEYS
    assert set(ORDERS["freshness"]) == set(LINES["freshness"]) == FRESHNESS_KEYS
    assert set(LINES["overdue"]) == OVERDUE_KEYS


def test_every_key_of_the_contract_language_has_an_emitted_form() -> None:
    """A key added to the language fails here until the emitter carries it as a test or under meta."""
    assert set(TABLE_FORM) == TABLE_KEYS
    assert set(COLUMN_FORM) == COLUMN_KEYS


@pytest.mark.parametrize("key", sorted(TABLE_KEYS))
def test_each_table_key_is_carried_by_the_emitted_table(key: str) -> None:
    tables = _emitted_tables()
    expected = {
        "table": ("bronze_orders", "bronze_orders"),
        "layer": ("bronze_orders", "bronze"),
        "tier": ("silver_lines", "member-facing"),
        "owner": ("bronze_orders", "lab-integrations"),
        "description": ("silver_lines", "One row per order line."),
        "key": ("silver_lines", ["order_id", "line"]),
        "row_label": ("bronze_orders", ["placed_at"]),
        "raw_record": ("bronze_orders", "raw"),
        "columns": ("silver_lines", ["order_id", "line", "message_id", "sku", "state", "price", "paid"]),
        "unique": ("silver_lines", {"unique_sku_once": ["order_id", "sku"]}),
        "rules": ("silver_lines", {"paid_in_full": "coalesce((paid = price), false)"}),
        "consistent_with": ("silver_lines", {"same_order": {"to": "source('bronze', 'bronze_orders')", "join": ["order_id"], "expect": "this.order_id = other.order_id"}}),
        "reconciles_with": ("silver_lines", {"one_line_each": {"to": "source('bronze', 'bronze_orders')", "join": ["order_id"], "expect": "count(other.order_id) = 1"}}),
        "quarantine": ("silver_lines", "ref('silver_set_aside')"),
        "revision": ("silver_lines", ["message_id"]),
        "volume": ("bronze_orders", {"min_value": 1, "max_value": 10, "max_row_change": 0.2}),
        "freshness": ("silver_lines", {"column": "message_id", "max_age_hours": 1.5, "min_fresh_rows": 3, "max_future_skew_minutes": 5.0}),
        "overdue": ("silver_lines", {"rows_where": "paid IS NULL", "column": "message_id", "max_age_hours": 48.0}),
    }[key]
    table, value = expected
    assert TABLE_FORM[key](tables[table]) == value


@pytest.mark.parametrize("key", sorted(COLUMN_KEYS))
def test_each_column_key_is_carried_by_the_emitted_column(key: str) -> None:
    lines = _emitted_tables()["silver_lines"]
    column, value = {
        "type": ("line", ("INTEGER", "INTEGER")),
        "nullable": ("sku", True),
        "phi": ("price", "none"),
        "description": ("sku", "Stock code."),
        "allowed": ("state", ["open", "it's shut"]),
        "pattern": ("sku", "^S[0-9]+\\.[0-9]$"),
        "min": ("line", 1),
        "max": ("line", 99),
        "references": ("order_id", {"to": "source('bronze', 'bronze_orders')", "field": "order_id"}),
        "distribution": ("price", {"kind": "number", "by": "state", "max_mean_shift_se": 4.0}),
    }[key]
    assert COLUMN_FORM[key](_column(lines, column)) == value
    assert COLUMN_FORM["nullable"](_column(lines, "line")) is False


def test_a_model_has_its_contract_enforced_and_a_source_has_dbts_own_freshness() -> None:
    tables = _emitted_tables()
    assert tables["silver_lines"]["config"]["contract"] == {"enforced": True}
    assert "contract" not in tables["bronze_orders"]["config"]
    assert {k: tables["bronze_orders"]["config"][k] for k in ("loaded_at_field", "freshness")} == {
        "loaded_at_field": "CAST(placed_at AS TIMESTAMP)", "freshness": {"error_after": {"count": 24, "period": "hour"}},
    }
    assert set(_tests(tables["bronze_orders"])["source_fields"]["fields"]) == {"order_id", "placed_at"}
    assert "unique" in _tests(_column(tables["bronze_orders"], "order_id"))  # a one-column key is dbt's own unique test


@pytest.mark.parametrize("hours,after", [(24, {"count": 24, "period": "hour"}), (1.5, {"count": 90, "period": "minute"})])
def test_source_freshness_keeps_a_fractional_limit_in_minutes(hours: float, after: dict[str, Any]) -> None:
    assert source_freshness(Freshness("at", hours, 1, 5))["freshness"] == {"error_after": after}


def test_source_freshness_refuses_a_limit_that_is_not_a_whole_number_of_minutes() -> None:
    with pytest.raises(ValueError, match="freshness of at: 0.01 hours is not a whole number of minutes"):
        source_freshness(Freshness("at", 0.01, 1, 5))


def test_row_level_expectations_are_named_as_the_generated_checks_are_and_written_for_spark() -> None:
    assert row_expectations(SMALL["silver_lines"]) == {
        "order_id_not_null": "order_id IS NOT NULL",
        "line_not_null": "line IS NOT NULL",
        "line_min": "line IS NULL OR line >= 1",
        "line_max": "line IS NULL OR line <= 99",
        "message_id_not_null": "message_id IS NOT NULL",
        "sku_pattern": "sku IS NULL OR sku RLIKE '^S[0-9]+\\\\.[0-9]$'",
        "state_allowed_values": "state IS NULL OR state IN ('open', 'it''s shut')",
        "price_min": "price IS NULL OR price >= 0",
        "rule_paid_in_full": "coalesce((paid = price), false)",
    }
    namespace: dict[str, Any] = {}
    exec(lakeflow_expectations(SMALL), namespace)  # the emitted module is plain Python
    assert namespace["EXPECTATIONS"] == {table: row_expectations(contract) for table, contract in SMALL.items()}


def test_a_spark_literal_doubles_each_backslash_because_spark_reads_it_as_an_escape() -> None:
    assert spark_literal("^[0-9]+\\.[0-9]+$") == "'^[0-9]+\\\\.[0-9]+$'"
    assert spark_literal("it's") == "'it''s'"
    assert spark_literal(4) == "4"


def _in_duckdb(constraint: str) -> str:
    """A Spark constraint as DuckDB reads it: `RLIKE` is regexp_matches, and a doubled backslash is one, since DuckDB does not unescape literals."""
    return re.sub(r"(\w+) RLIKE ('(?:[^']|'')*')", lambda m: f"regexp_matches({m.group(1)}, {m.group(2).replace(chr(92) * 2, chr(92))})", constraint)


def _broken(con: duckdb.DuckDBPyConnection, table: str) -> list[str]:
    return [name for name, constraint in EXPECTATIONS[table].items() if con.execute(f"SELECT count(*) FROM {table} WHERE NOT ({_in_duckdb(constraint)})").fetchall() != [(0,)]]


def test_every_emitted_expectation_holds_on_the_clean_build_and_fails_on_a_broken_row(con: duckdb.DuckDBPyConnection, tmp_path: Path) -> None:
    assert set(EXPECTATIONS) == set(load_contracts())
    assert {table: _broken(con, table) for table in EXPECTATIONS if _broken(con, table)} == {}
    copy = scratch_copy(con, tmp_path)
    copy.execute("UPDATE silver_results SET member_key = 'abc', value = NULL, result_status = 'amended' WHERE result_id = (SELECT min(result_id) FROM silver_results WHERE result_kind = 'numeric')")
    assert _broken(copy, "silver_results") == ["member_key_pattern", "result_status_allowed_values", "rule_value_exactly_when_numeric"]
    copy.execute("UPDATE silver_events SET version = '1x0' WHERE event_id = (SELECT min(event_id) FROM silver_events)")
    assert _broken(copy, "silver_events") == ["version_pattern"]


def test_a_rule_whose_value_is_null_fails_in_dbt_and_lakeflow_as_it_does_here(con: duckdb.DuckDBPyConnection, tmp_path: Path) -> None:
    copy = scratch_copy(con, tmp_path)
    copy.execute("UPDATE silver_results SET pending = NULL WHERE result_id = (SELECT min(result_id) FROM silver_results)")
    assert "rule_pending_is_a_kind" in _broken(copy, "silver_results")


def test_the_cli_writes_every_file_and_check_fails_on_a_stale_or_left_over_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--check"]) == 0
    monkeypatch.setattr(emit, "EMITTED", tmp_path)
    assert main(["--check"]) == 1
    assert main([]) == 0
    assert "wrote dataplatform/emitted/dbt/models/schema.yml" in capsys.readouterr().out
    assert main(["--check"]) == 0
    (tmp_path / "dbt" / "models" / "schema.yml").write_text("version: 2\n")
    (tmp_path / "dbt" / "models" / "silver_retired.sql").write_text("select 1\n")
    assert main(["--check"]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "dataplatform/emitted/dbt/models/schema.yml differs from the contracts or no contract generates it; run `make data-emit`",
        "dataplatform/emitted/dbt/models/silver_retired.sql differs from the contracts or no contract generates it; run `make data-emit`",
    ]
    assert main([]) == 0
    assert not (tmp_path / "dbt" / "models" / "silver_retired.sql").exists()
