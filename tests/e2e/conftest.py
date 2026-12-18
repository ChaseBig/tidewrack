"""Start the app in a subprocess for browser tests.

The server inherits LRD_ENV and LRD_FAULTS, so CI can plant a bug and require this suite
to go red. Every test here is marked e2e. Without the browser extras the
directory is not collected, so the plain unit run still works.
"""

from __future__ import annotations

import os
import secrets
import socket
import subprocess
import sys
import time
from typing import Iterator

import httpx2
import pytest

try:
    import pytest_playwright  # noqa: F401  # only the e2e extra installs it; the test extra has playwright alone
except ImportError:  # e2e extras not installed: pip install -e ".[e2e]" && playwright install chromium
    if os.environ.get("CI"):
        # A CI job that meant to run the browser suite must not pass with it silently left out.
        raise RuntimeError("tests/e2e needs Playwright; install the e2e extras or leave tests/e2e out of this job") from None
    collect_ignore_glob = ["test_*.py"]


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if "tests/e2e" in str(item.fspath):
            item.add_marker(pytest.mark.e2e)


# Every browser test runs with the reader far east of UTC. The seeded draws are at 14:05,
# 00:10 and 23:50 UTC, so a page that formats a date in the reader's zone shows the next
# day here. tests/e2e/test_drawn_date.py repeats the check west of UTC and in Chicago.
BROWSER_TIMEZONE = os.environ.get("LRTF_BROWSER_TZ", "Pacific/Auckland")


@pytest.fixture(scope="session")
def browser_context_args(browser_context_args: dict[str, object]) -> dict[str, object]:
    return {**browser_context_args, "timezone_id": BROWSER_TIMEZONE}


# The server's lab-feed token. Random per run unless the caller sets one.
FEED_TOKEN = os.environ.get("LRD_FEED_TOKEN") or secrets.token_urlsafe(24)


@pytest.fixture(scope="session")
def feed_token() -> str:
    return FEED_TOKEN


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="session")
def base_url() -> Iterator[str]:
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port), "--log-level", "warning"],
        # Test controls (app/test_controls.py) let a test plan the lab partner's next failure.
        env={**os.environ, "LRD_FEED_TOKEN": FEED_TOKEN, "LRD_TEST_CONTROLS": "1"},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    url = f"http://127.0.0.1:{port}"
    try:
        # A loaded machine can take far longer than 20 s to start uvicorn (it once failed
        # plants falsely), so the wait is long and the message names the environment.
        start_s = float(os.environ.get("LRTF_SERVER_START_S", "90"))
        deadline = time.monotonic() + start_s
        while True:
            if proc.poll() is not None:
                out = proc.stdout.read().decode() if proc.stdout else ""
                pytest.fail(f"server exited early:\n{out}")
            try:
                if httpx2.get(f"{url}/labs", timeout=1).status_code == 200:
                    break
            except httpx2.HTTPError:
                pass
            if time.monotonic() > deadline:
                pytest.fail(f"environment: the app server did not start within {start_s:.0f} s (set LRTF_SERVER_START_S to wait longer)")
            time.sleep(0.2)
        yield url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
