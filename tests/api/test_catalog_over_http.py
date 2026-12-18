"""The whole check catalog over HTTP against a uvicorn server the tests do not own.

The server runs in its own process, so nothing in it is reachable from here except HTTP.
The answer key comes from the generator in this process, built from the same seeds. The
clean server must pass every check, and a server started with a planted fault must turn
the checks tests/api/test_fault_injection.CATCHES names for it red, and no others.
"""

from __future__ import annotations

import os
import secrets
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager

import httpx2
import pytest

from app.store import seeded_store
from tests.api.checks import ALL_CHECKS
from tests.api.target import HttpTarget
from tests.api.test_fault_injection import CATCHES


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextmanager
def server(faults: str = "") -> Iterator[HttpTarget]:
    port, token = _free_port(), secrets.token_urlsafe(24)
    env = {k: v for k, v in os.environ.items() if k not in ("LRD_FAULTS", "LRD_ENV")}
    env.update({"LRD_FEED_TOKEN": token, "LRD_TEST_CONTROLS": "1"})
    if faults:
        env.update({"LRD_ENV": "local", "LRD_FAULTS": faults})
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port), "--log-level", "warning"],
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    url = f"http://127.0.0.1:{port}"
    try:
        # A loaded machine can take far longer than 20 s to start uvicorn (it once failed
        # plants falsely), so the wait is long and the message names the environment.
        start_s = float(os.environ.get("LRTF_SERVER_START_S", "90"))
        deadline = time.monotonic() + start_s
        while True:
            if proc.poll() is not None:
                pytest.fail(f"server exited early: {proc.stdout.read().decode() if proc.stdout else ''}")
            try:
                if httpx2.get(f"{url}/labs", timeout=1).status_code == 200:
                    break
            except httpx2.HTTPError:
                pass
            if time.monotonic() > deadline:
                pytest.fail(f"environment: the app server did not start within {start_s:.0f} s (set LRTF_SERVER_START_S to wait longer)")
            time.sleep(0.2)
        with HttpTarget(url, token) as target:
            yield target
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def _red(target: HttpTarget) -> dict[str, list[str]]:
    store = seeded_store()
    red: dict[str, list[str]] = {}
    for name, check in ALL_CHECKS.items():
        problems = [p for mid in store.ids() for p in check(target, store.get(mid))]  # type: ignore[arg-type]
        if problems:
            red[name] = problems
    return red


def test_the_server_is_another_process_with_no_shared_state() -> None:
    with server() as target:
        assert not hasattr(target, "app")
        assert target.get("/labs").status_code == 200


def test_every_check_passes_over_http_against_a_clean_server() -> None:
    with server() as target:
        red = _red(target)
    assert red == {}, {k: v[:3] for k, v in red.items()}


@pytest.mark.parametrize("fault", ["booking_retry_not_idempotent", "ingest_last_write_wins", "display_reformatted"])
def test_a_planted_fault_turns_its_checks_red_over_http(fault: str) -> None:
    with server(fault) as target:
        red = _red(target)
    assert sorted(red) == sorted(CATCHES[fault]), {k: v[:3] for k, v in red.items()}
