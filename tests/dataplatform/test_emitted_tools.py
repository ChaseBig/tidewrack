"""The emitted files run in the tools they are written for: dbt over a built warehouse, and the Lakeflow constraints in Spark SQL.

Neither tool is a dependency of this repo. Point DBT at a dbt executable and SPARK_PYTHON at a Python
with pyspark and duckdb (the install lines are in the Makefile's data-dbt and data-lakeflow targets);
each test skips, saying which, when its tool is absent.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from dataplatform import dbt_run
from dataplatform.pipeline import build

ROOT = Path(__file__).resolve().parents[2]
DBT = shutil.which(os.environ.get("DBT", "dbt"))
SPARK_PYTHON = os.environ.get("SPARK_PYTHON")
needs_dbt = pytest.mark.skipif(DBT is None, reason="dbt is not installed; set DBT to a dbt executable (make data-dbt prints the install line)")
needs_spark = pytest.mark.skipif(SPARK_PYTHON is None, reason="no Python with pyspark; set SPARK_PYTHON (make data-lakeflow has the install line)")


@needs_dbt
def test_dbt_builds_every_model_and_passes_every_test_on_the_clean_build() -> None:
    assert DBT is not None
    assert dbt_run.run_dbt(DBT, frozenset()) == 0
    assert dbt_run.failed_nodes() == []


# A planted fault, and the dbt nodes that must fail: the restatements of the generated checks it turns red, and no others.
DBT_FAILS: dict[str, list[str]] = {
    "censored_cast_to_bound": ["silver_results_value_exactly_when_numeric"],
    "join_fans_out": ["gold_member_summary_counts_are_the_members_results"],
    "unit_factor_wrong": ["silver_results_lab_flag_agrees_with_its_range", "silver_results_value_is_the_lab_number_in_the_catalog_unit"],
    "stale_feed": ["fresh_rows_silver_results_ingested_at__24_0__5_0__150", "source_fresh_rows_bronze_bronze_results_ingested_at__24_0__5_0__150"],
    # The leaked column is not in the model's contract, so dbt refuses to build the view and its tests do not run.
    "phi_leak_gold": ["gold_member_summary"],
    "tracker_skips_validation": ["accepted_values_silver_events_surface__web__ios__android"],
    "range_of_the_other_sex": ["silver_results_lab_flag_agrees_with_its_range", "silver_results_range_is_the_catalogs_for_this_sex"],
    # A member viewed one of the results set aside, so the view names a result silver does not hold.
    "message_id_replayed_with_another_body": [
        "quarantine_empty_silver_results_ref_quarantine_results_", "relationships_silver_events_result_id__result_id__ref_silver_results_",
        "silver_requisitions_every_ordered_result_arrived",
    ],
    "name_of_another_biomarker": ["bronze_results_name_is_the_catalogs_for_its_code"],
}


@needs_dbt
@pytest.mark.parametrize("fault", sorted(DBT_FAILS))
def test_a_planted_fault_fails_the_dbt_tests_that_restate_the_checks_it_turns_red(fault: str) -> None:
    assert DBT is not None
    assert dbt_run.run_dbt(DBT, frozenset({fault})) == 1
    assert dbt_run.failed_nodes() == DBT_FAILS[fault]


def _lakeflow(warehouse: Path, *expect_broken: str) -> subprocess.CompletedProcess[str]:
    assert SPARK_PYTHON is not None
    command = [SPARK_PYTHON, "-m", "dataplatform.lakeflow_run", str(warehouse), *(f"--expect-broken={name}" for name in expect_broken)]
    return subprocess.run(command, cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT)}, capture_output=True, text=True, check=False)


@needs_spark
@pytest.mark.parametrize("fault,broken", [
    ((), ()),
    (("unit_factor_wrong",), ("silver_results.rule_lab_flag_agrees_with_its_range",)),
    (("tracker_skips_validation",), ("silver_events.surface_allowed_values",)),
    (("ios_clock_an_hour_ahead",), ("silver_events.rule_sent_before_it_was_received",)),
], ids=["clean", "unit_factor_wrong", "tracker_skips_validation", "ios_clock_an_hour_ahead"])
def test_spark_sql_refuses_exactly_the_row_expectations_a_fault_breaks(fault: tuple[str, ...], broken: tuple[str, ...], tmp_path: Path) -> None:
    warehouse = tmp_path / "warehouse.duckdb"
    build(frozenset(fault), database=str(warehouse)).close()
    done = _lakeflow(warehouse, *broken)
    assert done.returncode == 0, done.stdout + done.stderr


@needs_spark
def test_spark_refuses_a_version_that_is_not_two_numbers_around_a_dot(tmp_path: Path) -> None:
    """Spark unescapes `\\.` in a literal to `.`, which matches any character; the emitted pattern doubles the backslash."""
    warehouse = tmp_path / "warehouse.duckdb"
    con = build(database=str(warehouse))
    con.execute("UPDATE silver_events SET version = '1x0' WHERE event_id = (SELECT min(event_id) FROM silver_events)")
    con.close()
    done = _lakeflow(warehouse, "silver_events.version_pattern")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "refused  silver_events.version_pattern: 1 row(s)" in done.stdout
