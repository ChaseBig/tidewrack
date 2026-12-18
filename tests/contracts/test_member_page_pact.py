"""Consumer-driven contract: the member page (consumer) against the lab-results API (provider).

The consumer half writes a Pact file from the requests the page makes and the fields it
reads; the provider half replays that file against a running server built by `create_app`.
A provider change that removes or retypes a field the page reads fails verification, while
a field the page does not read can change freely. That is the difference from Schemathesis,
which checks the provider only against its own spec.

The page is JavaScript, so the consumer side here is a Python stand-in that makes the same
calls. `test_every_field_the_page_reads_is_in_the_pact` ties the two: each `body.x` or
`r.x` the page's script reads must be a field this pact pins.
"""

from __future__ import annotations

import json
import re
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx2
import pytest
import uvicorn
from fastapi.testclient import TestClient
from pact import Pact, Verifier, match

from app.main import DEFAULT_NOW, WEB_PAGE, create_app
from app.scheduling import LABS, FakeLabPartner, Lab
from app.store import Store, seeded_store
from tests.api.checks import next_weekday

CONSUMER, PROVIDER = "member-page", "lab-results-api"
STORE = seeded_store()
MEMBER = next(i for i in STORE.ids() if STORE.get(i).label == "reviewed")  # type: ignore[union-attr]
LINCOLN: Lab = LABS[0]
DAY = next_weekday(DEFAULT_NOW.date())
SLOT = FakeLabPartner().open_slots(LINCOLN.id, DAY)[0].astimezone(LINCOLN.tz).isoformat()
H = {"X-Member-Id": MEMBER}

FINISHED_ROW = {
    "id": match.str("r-1"), "name": match.str("ALT"), "display": match.str("17.50"),
    "unit": match.str("U/L"), "reference_range": match.str("<=46"), "flag": match.regex("in_range", regex=r"^[a-z_]+$"),
    "date_of_service": match.regex("2026-07-15T14:05:00Z", regex=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$"),
    # Pinned since 2026-12-07: the page reads the lab's own call to word a result it cannot judge.
    "lab_out_of_range": match.bool(False),
    # Pinned since 2026-12-09: the page picks its sentence for the lab's call from this field. It
    # is null on a judged row such as this one.
    "unjudged_reason": None,
    # Pinned with critical-value escalation: the page shows a placeholder when it is true. Every
    # row whose value is in no critical tier is false; tests/e2e/test_member_page.py and test_critical_hold.py
    # check the page for a held row.
    "held": match.bool(False),
}
PENDING_ROW = {"id": match.str("r-2"), "name": match.str("Ferritin"), "display": None, "flag": None}
# Pinned since a review on 2026-12-09 (r49, finding 3): the page compares unjudged_reason with
# these strings, so the pact names each value on a row of its own. Before that it pinned only the
# null on a judged row, and a provider that renamed "mark_conflict" still passed verification.
REASONS = ("no_range", "mark_conflict", "not_placed")


def _unjudged_row(reason: str) -> dict[str, Any]:
    return {"id": match.str(f"r-{reason}"), "flag": match.regex("indeterminate", regex=r"^(no_range|indeterminate)$"),
            "lab_out_of_range": match.bool(False), "unjudged_reason": match.regex(reason, regex=f"^{reason}$")}


UNJUDGED_ROWS = [_unjudged_row(reason) for reason in REASONS]
APPOINTMENT = {"id": match.str("appt-0001"), "lab_id": match.str("lab-lincoln"), "label": match.regex("7:00 AM", regex=r"^\d{1,2}:\d\d [AP]M$"), "confirmation": match.str("conf-x")}

# What each field the page reads is called in the pact, by the response the page reads it from.
PINNED = {"results": set(FINISHED_ROW), "plan": {"status", "reason"}, "labs": {"id", "name", "timezone", "first_bookable", "last_bookable"}, "appointment": set(APPOINTMENT),
          "slots": {"slots", "label", "start"}, "summary": {"summary", "model"}}


def _consumer(pact_dir: Path) -> None:
    pact = Pact(CONSUMER, PROVIDER).with_specification("V4")
    (pact.upon_receiving("the lab list").with_request("GET", "/labs")
     .will_respond_with(200).with_body(match.each_like({"id": match.str("lab-lincoln"), "name": match.str("Partner Lab"), "timezone": match.str("America/Chicago"),
                                                          "first_bookable": match.regex("2026-11-11", regex=r"^\d{4}-\d{2}-\d{2}$"),
                                                          "last_bookable": match.regex("2026-12-11", regex=r"^\d{4}-\d{2}-\d{2}$")}), content_type="application/json"))
    (pact.upon_receiving("a member's results, finished and pending").with_request("GET", f"/members/{MEMBER}/results").with_headers(H)
     .will_respond_with(200).with_body(match.array_containing([FINISHED_ROW, PENDING_ROW, *UNJUDGED_ROWS]), content_type="application/json"))
    (pact.upon_receiving("a member's plan").with_request("GET", f"/members/{MEMBER}/action-plan").with_headers(H)
     .will_respond_with(200).with_body({"status": match.regex("ready", regex=r"^(no_tests|awaiting_results|awaiting_clinician_review|blocked|ready)$"),
                                        "reason": None}, content_type="application/json"))
    (pact.upon_receiving("a member's AI summary").with_request("GET", f"/members/{MEMBER}/ai-summary").with_headers(H)
     .will_respond_with(200).with_body({"summary": match.str("Your results..."), "model": match.str("template-v1")}, content_type="application/json"))
    (pact.upon_receiving("open times at a lab").with_request("GET", f"/members/{MEMBER}/slots").with_query_parameters({"lab_id": LINCOLN.id, "date": DAY.isoformat()})
     .with_headers(H).will_respond_with(200)
     .with_body({"slots": match.each_like({"start": match.str(SLOT), "label": match.str("7:00 AM")})}, content_type="application/json"))
    (pact.upon_receiving("a booking with an idempotency key").with_request("POST", f"/members/{MEMBER}/appointments")
     .with_headers({**H, "Idempotency-Key": "pact-booking-0001"}).with_body({"lab_id": LINCOLN.id, "start": SLOT}, content_type="application/json")
     .will_respond_with(201).with_body(APPOINTMENT, content_type="application/json"))
    with pact.serve() as srv:
        base = str(srv.url).rstrip("/")
        assert {"id", "name"} <= set(httpx2.get(f"{base}/labs").json()[0])
        rows = httpx2.get(f"{base}/members/{MEMBER}/results", headers=H).json()
        assert any(r["display"] is None for r in rows) and any(r["display"] for r in rows)
        assert {r.get("unjudged_reason") for r in rows} == {None, *REASONS}
        assert httpx2.get(f"{base}/members/{MEMBER}/action-plan", headers=H).json()["status"]
        assert httpx2.get(f"{base}/members/{MEMBER}/ai-summary", headers=H).json()["summary"]
        assert httpx2.get(f"{base}/members/{MEMBER}/slots", params={"lab_id": LINCOLN.id, "date": DAY.isoformat()}, headers=H).json()["slots"]
        booked = httpx2.post(f"{base}/members/{MEMBER}/appointments", json={"lab_id": LINCOLN.id, "start": SLOT},
                             headers={**H, "Idempotency-Key": "pact-booking-0001"})
        assert booked.status_code == 201 and booked.json()["label"]
    pact.write_file(pact_dir, overwrite=True)


@pytest.fixture(scope="module")
def pact_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("pacts")
    _consumer(out)
    return out


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _serve(app: Any) -> Iterator[str]:
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("provider did not start")
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def _verify(pact_dir: Path, app: Any) -> None:
    for url in _serve(app):
        Verifier(PROVIDER, host="127.0.0.1").add_transport(url=url).add_source(str(pact_dir)).verify()


def provider_store() -> Store:
    """The provider state the pact is verified against: the seeded store, with one of the
    member's finished results sent as "5.4 H" against "4 - 6". The seeded member has rows with
    the reasons no_range and not_placed and none with mark_conflict, and the pact names all three."""
    store = seeded_store()
    record = store.get(MEMBER)
    assert record is not None
    target = next(r for r in record.results if r.get("testResult") is not None and r["id"] not in record.hidden_result_ids)
    target["testResult"], target["questReferenceRange"], target["testResultOutOfRange"] = "5.4 H", "4 - 6", False
    return store


def test_the_consumer_writes_a_pact(pact_dir: Path) -> None:
    files = list(pact_dir.glob("*.json"))
    assert [f.name for f in files] == [f"{CONSUMER}-{PROVIDER}.json"]
    assert len(json.loads(files[0].read_text())["interactions"]) == 6


def test_the_provider_honours_the_page_pact(pact_dir: Path) -> None:
    _verify(pact_dir, create_app(provider_store(), faults=frozenset()))


def test_a_provider_that_drops_a_field_the_page_reads_fails_verification(pact_dir: Path) -> None:
    from fastapi.responses import JSONResponse
    from starlette.middleware.base import BaseHTTPMiddleware

    app = create_app(provider_store(), faults=frozenset())

    async def drop_unit(request: Any, call_next: Any) -> Any:
        response = await call_next(request)
        if not request.url.path.endswith("/results"):
            return response
        body = b"".join([chunk async for chunk in response.body_iterator])
        rows = json.loads(body)
        return JSONResponse([{k: v for k, v in r.items() if k != "unit"} for r in rows])

    app.add_middleware(BaseHTTPMiddleware, dispatch=drop_unit)
    with pytest.raises(AssertionError, match="(?i)verif|fail|mismatch"):
        try:
            _verify(pact_dir, app)
        except Exception as exc:  # the verifier raises its own error type; normalize it for the match
            raise AssertionError(str(exc)) from exc


def test_a_provider_that_adds_a_field_still_passes(pact_dir: Path) -> None:
    from fastapi.responses import JSONResponse
    from starlette.middleware.base import BaseHTTPMiddleware

    app = create_app(provider_store(), faults=frozenset())

    async def add_field(request: Any, call_next: Any) -> Any:
        response = await call_next(request)
        if not request.url.path.endswith("/results"):
            return response
        body = b"".join([chunk async for chunk in response.body_iterator])
        return JSONResponse([{**r, "new_field": 1} for r in json.loads(body)])

    app.add_middleware(BaseHTTPMiddleware, dispatch=add_field)
    _verify(pact_dir, app)


@pytest.mark.parametrize("reason", REASONS)
def test_a_provider_that_renames_a_reason_the_page_compares_fails_verification(pact_dir: Path, reason: str) -> None:
    from fastapi.responses import JSONResponse
    from starlette.middleware.base import BaseHTTPMiddleware

    app = create_app(provider_store(), faults=frozenset())

    async def rename(request: Any, call_next: Any) -> Any:
        response = await call_next(request)
        if not request.url.path.endswith("/results"):
            return response
        rows = json.loads(b"".join([chunk async for chunk in response.body_iterator]))
        return JSONResponse([{**r, "unjudged_reason": reason.replace("_", "") if r["unjudged_reason"] == reason else r["unjudged_reason"]} for r in rows])

    app.add_middleware(BaseHTTPMiddleware, dispatch=rename)
    with pytest.raises(AssertionError, match="(?i)verif|fail|mismatch"):
        try:
            _verify(pact_dir, app)
        except Exception as exc:  # the verifier raises its own error type; normalize it for the match
            raise AssertionError(str(exc)) from exc


def test_the_provider_state_has_a_row_for_every_reason_and_no_other_value() -> None:
    client = TestClient(create_app(provider_store(), faults=frozenset()))
    rows = client.get(f"/members/{MEMBER}/results", headers=H).json()
    assert {r["unjudged_reason"] for r in rows} == {None, *REASONS}
    spec = client.get("/openapi.json").json()["components"]["schemas"]["ResultOut"]["properties"]["unjudged_reason"]
    declared = {value for option in spec["anyOf"] for value in option.get("enum", [None] if option.get("type") == "null" else [])}
    assert declared == {None, *REASONS}, spec


def test_every_reason_the_page_compares_is_a_value_the_pact_names() -> None:
    script = WEB_PAGE.read_text(encoding="utf-8")
    compared = set(re.findall(r'r\.unjudged_reason === "([^"]*)"', script))
    assert compared == {"no_range", "mark_conflict"}
    assert compared <= set(REASONS)
    assert len(re.findall(r"unjudged_reason", script.split("function flagText")[1].split("function flagClass")[0])) == len(compared)


_READS = re.compile(r"\b(?:body|r)\.([a-z_]+)\b")


def test_every_field_the_page_reads_is_in_the_pact() -> None:
    script = WEB_PAGE.read_text(encoding="utf-8")
    reads = set(_READS.findall(script)) - {"detail", "length", "slots"}
    # Fields read from wearables, plan reviewed_at and the demo picker are outside this pact.
    unpinned = {"display_value", "unit", "days_since_last_reading", "label", "summary", "model"}
    pinned = set().union(*PINNED.values())
    missing = sorted(reads - pinned - (unpinned - pinned))
    assert missing == [], f"the page reads {missing}; add them to the pact"
