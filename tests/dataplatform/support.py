"""Helpers the data-platform tests share: a feed with changed bronze rows, and the checks that need no answer key."""

from __future__ import annotations

import copy
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

import duckdb

from dataplatform.contract import load_contracts
from dataplatform.contract_checks import generate, run_all
from dataplatform.feed import Feed
from dataplatform.pipeline import build
from dataplatform.sql import literal

Rows = list[dict[str, Any]]


def with_bronze(feed: Feed, table: str, change: Callable[[Rows], None]) -> Feed:
    """A copy of the feed whose bronze `table` rows `change` has edited in place. The answer key is untouched."""
    bronze = copy.deepcopy(feed.bronze)
    change(bronze[table])
    return replace(feed, bronze=bronze)


def with_results(feed: Feed, change: Callable[[Rows], None]) -> Feed:
    return with_bronze(feed, "bronze_results", change)


def only_delivery(feed: Feed, result_id: str) -> dict[str, Any]:
    """The single bronze row of a result the feed delivered exactly once."""
    (row,) = [r for r in feed.bronze["bronze_results"] if r["result_id"] == result_id]
    return row


def failed_without_answer_key(feed: Feed) -> dict[str, list[str]]:
    """Problems by generated check id for a build from `feed`. No answer key is read."""
    con = build(feed=feed)
    try:
        return run_all(con, generate(load_contracts(), now=feed.as_of))
    finally:
        con.close()


def scratch_copy(con: duckdb.DuckDBPyConnection, directory: Path) -> duckdb.DuckDBPyConnection:
    """Every table of an in-memory build in a database file under `directory`, so a test can break one without touching the shared build."""
    path = directory / "copy.duckdb"
    con.execute(f"ATTACH {literal(str(path))} AS scratch")
    con.execute("COPY FROM DATABASE memory TO scratch")
    con.execute("DETACH scratch")
    return duckdb.connect(str(path))
