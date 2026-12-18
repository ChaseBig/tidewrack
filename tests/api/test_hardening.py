"""API edge cases from the exploratory session on 2026-11-27.

Before the fixes: a booking start in year 1 or 9999 crashed the route with a plain-text 500;
health data went out with no Cache-Control; a 20 MB body was parsed and answered; and an
off-grid time next to a member's visit got "you already have a visit at that time".
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.main import MAX_BODY_BYTES, create_app
from app.scheduling import FakeLabPartner
from app.store import seeded_store
from tests.api.test_scheduling import book, first_open


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app(seeded_store(), faults=frozenset(), partner=FakeLabPartner()))


@pytest.fixture
def member() -> str:
    return seeded_store().ids()[0]


@pytest.mark.parametrize("start", ["0001-01-01T00:00:00+00:00", "9999-12-31T23:59:00-06:00", "1999-12-31T08:00:00-06:00", "2101-01-01T08:00:00-06:00"])
def test_a_start_far_outside_any_window_is_a_422_json_error(client: TestClient, member: str, start: str) -> None:
    resp = book(client, member, start)
    assert resp.status_code == 422, resp.text
    assert resp.headers["content-type"].startswith("application/json")
    assert "between the years 2000 and 2100" in resp.text


@pytest.mark.parametrize("path", ["results", "action-plan", "ai-summary", "requisitions", "appointments", "wearables/hrv_sdnn"])
def test_member_health_data_is_never_cached(client: TestClient, member: str, path: str) -> None:
    resp = client.get(f"/members/{member}/{path}", headers={"X-Member-Id": member})
    assert resp.status_code == 200, resp.text
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["x-content-type-options"] == "nosniff"


def test_an_oversized_body_is_refused_before_it_is_read(client: TestClient, member: str) -> None:
    big = b'{"lab_id": "lab-lincoln", "start": "' + b"x" * (MAX_BODY_BYTES + 1) + b'"}'
    resp = client.post(f"/members/{member}/appointments", content=big, headers={"X-Member-Id": member, "Content-Type": "application/json"})
    assert resp.status_code == 413, resp.text
    assert client.get(f"/members/{member}/appointments", headers={"X-Member-Id": member}).json() == []


def test_an_off_grid_time_beside_a_booked_visit_is_400_not_a_clash(client: TestClient, member: str) -> None:
    start = first_open(client, member)
    assert book(client, member, start).status_code == 201
    off_grid = (datetime.fromisoformat(start) + timedelta(minutes=3)).isoformat()
    resp = book(client, member, off_grid)
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "not a bookable slot for this lab"
