"""Security headers on the member page, the fixed 500 body, and the typed requisitions schema."""

from __future__ import annotations

import base64
import hashlib
import re

import pytest
from fastapi.testclient import TestClient

from app.main import WEB_PAGE, create_app, page_security_headers
from app.store import seeded_store


@pytest.fixture(scope="module")
def client() -> TestClient:
    return TestClient(create_app(seeded_store(), faults=frozenset()), raise_server_exceptions=False)


def _directives(policy: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for part in policy.split(";"):
        name, *values = part.split()
        out[name] = values
    return out


def _sha(body: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(body.encode("utf-8")).digest()).decode("ascii") + "'"


def test_the_page_csp_allows_only_its_own_inline_script_and_style(client: TestClient) -> None:
    response = client.get("/")
    assert response.status_code == 200
    csp = _directives(response.headers["Content-Security-Policy"])
    html = WEB_PAGE.read_text(encoding="utf-8")
    scripts = re.findall(r"<script>(.*?)</script>", html, re.DOTALL)
    styles = re.findall(r"<style>(.*?)</style>", html, re.DOTALL)
    assert len(scripts) == 1 and len(styles) == 1
    assert csp["default-src"] == ["'none'"]
    assert csp["script-src"] == [_sha(scripts[0])]
    assert csp["style-src"] == [_sha(styles[0])]
    assert csp["connect-src"] == ["'self'"]
    assert csp["frame-ancestors"] == ["'none'"]
    assert csp["base-uri"] == ["'none'"] and csp["form-action"] == ["'none'"]
    assert "'unsafe-inline'" not in response.headers["Content-Security-Policy"]
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["Cache-Control"] == "no-store"


def test_a_changed_script_gets_a_different_hash() -> None:
    html = WEB_PAGE.read_text(encoding="utf-8")
    changed = html.replace("<script>", "<script>window.x = 1;", 1)
    assert page_security_headers(html)["Content-Security-Policy"] != page_security_headers(changed)["Content-Security-Policy"]


def test_a_page_with_no_inline_script_is_refused() -> None:
    with pytest.raises(ValueError):
        page_security_headers("<html><body>no script</body></html>")


def test_a_page_with_no_style_gets_style_src_none() -> None:
    csp = _directives(page_security_headers("<script>1</script>")["Content-Security-Policy"])
    assert csp["style-src"] == ["'none'"]


def test_an_unhandled_error_returns_a_fixed_json_body() -> None:
    api = create_app(seeded_store(), faults=frozenset())

    @api.get("/boom-for-test")
    def boom() -> None:
        raise RuntimeError("member 11 has ldl 190")

    response = TestClient(api, raise_server_exceptions=False).get("/boom-for-test")
    assert response.status_code == 500
    assert response.json() == {"detail": "internal error"}
    assert "ldl" not in response.text


def test_openapi_documents_500_and_types_requisitions(client: TestClient) -> None:
    spec = client.get("/openapi.json").json()
    for path, ops in spec["paths"].items():
        for method, op in ops.items():
            assert "500" in op["responses"], (method, path)
    ok = spec["paths"]["/members/{member_id}/requisitions"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert ok["type"] == "array"
    assert ok["items"]["$ref"].endswith("/Requisition")
    labs = spec["components"]["schemas"]["LabOut"]
    assert {"first_bookable", "last_bookable"} <= set(labs["required"])
    assert "405" in spec["info"]["description"]


def test_requisitions_body_is_unchanged_by_the_response_model(client: TestClient) -> None:
    store = seeded_store()
    member = store.ids()[0]
    api = TestClient(create_app(store, faults=frozenset()))
    got = api.get(f"/members/{member}/requisitions", headers={"X-Member-Id": member}).json()
    record = store.get(member)
    assert record is not None
    # The payload as stored, with the results the answer key holds for a clinician left out of each visit, and with the
    # review fields a requisition has while any of its results is held (docs/critical-values.md).
    held = {e.result_id for e in record.expectations if e.held}
    assert len(held) == 37  # a male member: 18 at priority 1 and 19 at priority 2 (tests/api/critical_checks.SEEDED_HELD_MALE)
    assert [req["status"] for req in record.payload] == ["REVIEWED"]
    not_reviewed = {"status": "RESULTED", "reviewed": False, "allResultsAvailable": False, "dateTimeReviewed": None, "reviewingPhysician": None}
    assert got == [{**req, **not_reviewed, "visits": [{**v, "biomarkerResults": [r for r in v["biomarkerResults"] if r["id"] not in held]} for v in req["visits"]]}
                   for req in record.payload]


def _reviewed():  # type: ignore[no-untyped-def]
    store = seeded_store()
    record = next(store.get(i) for i in store.ids() if store.get(i).label == "reviewed")  # type: ignore[union-attr]
    assert record is not None and record.hidden_result_ids
    return store, record


def test_the_member_app_mirror_never_carries_the_hidden_result() -> None:
    from app import local_auth

    store, record = _reviewed()
    (hidden_id,) = record.hidden_result_ids
    hidden_value = record.result(hidden_id)["testResult"]
    api = TestClient(create_app(store, faults=frozenset()))
    auth = {"Authorization": f"Bearer {local_auth.mint(record.id)}"}
    for path in ("/api/v1/requisitions", "/api/v1/results-report"):
        response = api.get(path, headers=auth)
        assert response.status_code == 200, (path, response.text)
        assert hidden_id not in response.text, path
    report = api.get("/api/v1/results-report", headers=auth).json()
    hidden_name = record.result(hidden_id)["biomarkerName"]
    for entry in report["data"]["biomarkerResultsRecord"]:
        assert entry["currentResult"]["id"] != hidden_id
        if entry["biomarker"]["name"] == hidden_name:
            assert entry["currentResult"]["displayResult"] != hidden_value or entry["currentResult"]["id"] != hidden_id
    shown = {e["currentResult"]["id"] for e in report["data"]["biomarkerResultsRecord"]}
    finished = {e.result_id for e in record.expectations if not e.pending and not e.held}
    assert shown == finished - record.hidden_result_ids


@pytest.mark.parametrize("path", ["/api/v1/requisitions", "/api/v1/results-report", "/api/v1/biomarkers", "/api/v1/biomarker-details"])
def test_mirror_routes_are_never_cached(path: str) -> None:
    from app import local_auth

    store, record = _reviewed()
    response = TestClient(create_app(store, faults=frozenset())).get(path, headers={"Authorization": f"Bearer {local_auth.mint(record.id)}"})
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["X-Content-Type-Options"] == "nosniff"


def test_a_500_and_a_413_carry_the_health_data_headers() -> None:
    api = create_app(seeded_store(), faults=frozenset())

    @api.get("/members/{member_id}/boom-for-test")
    def boom(member_id: str) -> None:
        raise RuntimeError("boom")

    client = TestClient(api, raise_server_exceptions=False)
    failed = client.get("/members/x/boom-for-test")
    assert failed.status_code == 500
    member = seeded_store().ids()[0]
    big = client.post(f"/members/{member}/appointments", content=b"x" * (65 * 1024),
                      headers={"X-Member-Id": member, "Content-Type": "application/json"})
    assert big.status_code == 413
    for response in (failed, big):
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers["X-Content-Type-Options"] == "nosniff"


def test_openapi_declares_413_and_the_booking_headers(client: TestClient) -> None:
    spec = client.get("/openapi.json").json()
    book = spec["paths"]["/members/{member_id}/appointments"]["post"]["responses"]
    assert "413" in book
    assert "Idempotent-Replayed" in book["201"]["headers"]
    assert "Retry-After" in book["503"]["headers"]
    assert book["404"]["content"]["application/json"]["schema"]["$ref"].endswith("/ErrorOut")
