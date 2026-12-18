from __future__ import annotations

from collections.abc import Iterator

import duckdb
import pytest

from dataplatform.feed import Feed, build_feed
from dataplatform.pipeline import build


@pytest.fixture(scope="session")
def feed() -> Feed:
    return build_feed()


@pytest.fixture(scope="session")
def con(feed: Feed) -> Iterator[duckdb.DuckDBPyConnection]:
    connection = build(feed=feed)
    yield connection
    connection.close()
