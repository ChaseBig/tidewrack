"""/metrics: the series the error-rate analysis reads, labeled by route template only."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families

from app.main import create_app
from app.metrics import KNOWN_METHODS, OTHER_METHOD, UNMATCHED, method_label
from app.store import Store, seeded_store


@pytest.fixture()
def store() -> Store:
    return seeded_store()


def scrape(client: TestClient) -> list[tuple[str, dict[str, str], float]]:
    resp = client.get("/metrics")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain")
    return [(s.name, s.labels, s.value) for fam in text_string_to_metric_families(resp.text) for s in fam.samples]


def test_no_member_id_appears_in_any_label(store: Store) -> None:
    client = TestClient(create_app(store))
    for member_id in store.ids():
        mine = {"X-Member-Id": member_id}
        for path in ("results", "action-plan", "wearables/hrv_sdnn", "appointments"):
            client.get(f"/members/{member_id}/{path}", headers=mine)
        client.get(f"/members/{member_id}/results", headers={"X-Member-Id": "someone-else"})  # 404
        client.get(f"/no-such-route/{member_id}")  # matches no route
    samples = scrape(client)
    values = {v for _, labels, _ in samples for v in labels.values()}
    leaked = {m for m in store.ids() for v in values if m in v}
    assert not leaked, f"member ids in metric labels: {sorted(m[:8] for m in leaked)}"
    routes = {labels["route"] for name, labels, _ in samples if name == "http_requests_total"}
    assert "/members/{member_id}/results" in routes
    assert UNMATCHED in routes
    assert all(r == UNMATCHED or r.startswith("/") for r in routes)


def test_requests_are_counted_by_route_and_status(store: Store) -> None:
    client = TestClient(create_app(store))
    member_id = store.ids()[0]
    client.get(f"/members/{member_id}/results", headers={"X-Member-Id": member_id})
    client.get(f"/members/{member_id}/results", headers={"X-Member-Id": member_id})
    client.get(f"/members/{member_id}/results", headers={"X-Member-Id": "someone-else"})
    client.get("/openapi.json")  # a plain Starlette route, found by its endpoint
    counts = {
        (labels["route"], labels["status"]): value
        for name, labels, value in scrape(client)
        if name == "http_requests_total" and labels["method"] == "GET"
    }
    assert counts[("/members/{member_id}/results", "200")] == 2
    assert counts[("/members/{member_id}/results", "404")] == 1
    assert counts[("/openapi.json", "200")] == 1
    latency = [s for s in scrape(client) if s[0] == "http_request_duration_seconds_count" and s[1]["route"] == "/members/{member_id}/results"]
    assert latency and latency[0][2] == 3


def test_build_info_reports_the_version(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LRD_VERSION", "good")
    client = TestClient(create_app(store))
    info = [labels for name, labels, value in scrape(client) if name == "lab_results_build_info" and value == 1]
    assert info == [{"version": "good"}]


def test_metrics_route_is_not_in_the_api_spec(store: Store) -> None:
    assert "/metrics" not in create_app(store).openapi()["paths"]


def test_a_member_id_sent_as_the_method_never_reaches_metrics(store: Store) -> None:
    """A UUID is a valid HTTP method token. Sent as the method, it must not appear on /metrics."""
    member_id = store.ids()[0]
    client = TestClient(create_app(store, feed_token="t"), raise_server_exceptions=False)
    answer = client.request(member_id, f"/members/{member_id}/results", headers={"X-Member-Id": member_id})
    assert answer.status_code == 405
    # httpx sends the method in capitals; a UUID in capitals is the same member id.
    assert member_id not in client.get("/metrics").text.lower()
    methods = {labels["method"] for name, labels, _ in scrape(client) if name == "http_requests_total"}
    assert methods <= KNOWN_METHODS | {OTHER_METHOD}
    assert OTHER_METHOD in methods


def test_fifty_junk_methods_add_at_most_one_series(store: Store) -> None:
    client = TestClient(create_app(store), raise_server_exceptions=False)
    member_id = store.ids()[0]
    scrape(client)  # the /metrics request itself is counted from the second scrape on

    def series() -> dict[str, set[tuple[tuple[str, str], ...]]]:
        found: dict[str, set[tuple[tuple[str, str], ...]]] = {}
        for name, labels, _ in scrape(client):
            if name in ("http_requests_total", "http_request_duration_seconds_count"):
                found.setdefault(name, set()).add(tuple(sorted(labels.items())))
        return found

    before = series()
    for n in range(50):
        client.request(f"JUNK{n}", f"/members/{member_id}/results", headers={"X-Member-Id": member_id})
    after = series()
    for name in ("http_requests_total", "http_request_duration_seconds_count"):
        added = after[name] - before.get(name, set())
        assert len(added) <= 1, f"{name}: {len(added)} new series from 50 junk methods"
    assert not any(f"JUNK{n}" in str(after) for n in range(50))


@pytest.mark.parametrize(
    ("method", "label"),
    [(m, m) for m in sorted(KNOWN_METHODS)] + [("get", OTHER_METHOD), ("Post", OTHER_METHOD), ("PROPFIND", OTHER_METHOD), ("", OTHER_METHOD)],
)
def test_method_label_is_case_sensitive_and_fixed(method: str, label: str) -> None:
    assert method_label({"type": "http", "method": method}) == label


def test_an_unknown_method_is_counted_under_the_literal_label_other() -> None:
    # The label value is part of the dashboards' contract, so it is pinned as text.
    assert OTHER_METHOD == "other"
    assert method_label({"type": "http", "method": "PROPFIND"}) == "other"
