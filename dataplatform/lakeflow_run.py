"""Run every emitted Lakeflow expectation as Spark SQL over the rows of a built warehouse.

    python -m dataplatform.pipeline --out warehouse.duckdb             # with this repo's environment
    python -m dataplatform.lakeflow_run warehouse.duckdb               # with one that has pyspark and duckdb
    python -m dataplatform.lakeflow_run warehouse.duckdb --expect-broken silver_results.rule_lab_flag_agrees_with_its_range

Lakeflow Declarative Pipelines evaluate an expectation as a Spark SQL boolean per row. This module
loads each table into a local Spark session with the types DuckDB built it with, and counts the
rows each constraint in dataplatform/emitted/expectations.py refuses, so the constraints meet the
Spark SQL parser and its string-literal rules, not DuckDB's. It imports nothing else from this repo,
so it runs where only pyspark and duckdb are installed. Exit 0 when exactly the expectations named
by --expect-broken refuse a row, 1 otherwise.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

import duckdb
from pyspark.sql import SparkSession
from pyspark.sql.types import (
    BooleanType,
    DataType,
    DateType,
    DoubleType,
    IntegerType,
    LongType,
    StringType,
    StructField,
    StructType,
    TimestampType,
)

from dataplatform.emitted.expectations import EXPECTATIONS

SPARK_TYPES: dict[str, DataType] = {
    "VARCHAR": StringType(), "BIGINT": LongType(), "INTEGER": IntegerType(), "DOUBLE": DoubleType(),
    "BOOLEAN": BooleanType(), "TIMESTAMP": TimestampType(), "DATE": DateType(),
}


def spark_session() -> SparkSession:
    """A local session whose Python workers run this interpreter, not whatever `python3` is first on PATH."""
    os.environ["PYSPARK_PYTHON"] = sys.executable
    return SparkSession.builder.master("local[1]").appName("lakeflow-expectations").config("spark.ui.enabled", "false").getOrCreate()


def load_table(spark: SparkSession, con: duckdb.DuckDBPyConnection, table: str) -> None:
    """The DuckDB table as a Spark temporary view of the same name, column for column. Raises KeyError for a type with no Spark mapping."""
    columns = con.execute(f'DESCRIBE "{table}"').fetchall()
    schema = StructType([StructField(name, SPARK_TYPES[kind], True) for name, kind, *_ in columns])
    rows: list[tuple[Any, ...]] = con.execute(f'SELECT * FROM "{table}"').fetchall()
    spark.createDataFrame(rows, schema).createOrReplaceTempView(table)


def refused(spark: SparkSession, table: str, constraint: str) -> int:
    """How many rows of `table` the constraint does not hold for. A NULL is a refusal, as an expectation's is."""
    (row,) = spark.sql(f"SELECT count(*) FROM {table} WHERE NOT coalesce(({constraint}), false)").collect()
    return int(row[0])


def broken(warehouse: Path) -> dict[str, int]:
    """`table.expectation` to the rows it refuses, for every expectation that refuses one."""
    spark = spark_session()
    con = duckdb.connect(str(warehouse), read_only=True)
    try:
        found = {}
        for table, expectations in EXPECTATIONS.items():
            load_table(spark, con, table)
            for name, constraint in expectations.items():
                if rows := refused(spark, table, constraint):
                    found[f"{table}.{name}"] = rows
        return found
    finally:
        con.close()
        spark.stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the emitted Lakeflow expectations as Spark SQL over a built warehouse.")
    parser.add_argument("warehouse", type=Path)
    parser.add_argument("--expect-broken", action="append", default=[], metavar="TABLE.EXPECTATION", help="an expectation that must refuse a row (repeatable)")
    args = parser.parse_args(argv)
    found = broken(args.warehouse)
    total = sum(len(e) for e in EXPECTATIONS.values())
    for name, rows in sorted(found.items()):
        print(f"refused  {name}: {rows} row(s)")
    print(f"{total - len(found)} of {total} expectations hold on every row")
    return 0 if sorted(found) == sorted(args.expect_broken) else 1


if __name__ == "__main__":
    sys.exit(main())
