"""The booking window as /labs reports it, and slots on both sides of a DST change.

The suite's fixed "now" (2026-11-11) has no DST change inside its 30-day window, so these
tests move "now" to put one inside it: Central time falls back on 2026-11-01 and springs
forward on 2027-03-14. Phoenix keeps one offset all year.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.scheduling import BOOKING_WINDOW_DAYS, FakeLabPartner
from app.store import seeded_store

CHICAGO = ZoneInfo("America/Chicago")
PHOENIX = ZoneInfo("America/Phoenix")


def _client(now: datetime) -> tuple[TestClient, str]:
    store = seeded_store()
    return TestClient(create_app(store, faults=frozenset(), partner=FakeLabPartner(seed=1), now=now)), store.ids()[0]


def _windows(client: TestClient) -> dict[str, tuple[str, str]]:
    return {lab["id"]: (lab["first_bookable"], lab["last_bookable"]) for lab in client.get("/labs").json()}


def _slots(client: TestClient, member: str, lab_id: str, day: date) -> list[dict[str, str]]:
    response = client.get(f"/members/{member}/slots", params={"lab_id": lab_id, "date": day.isoformat()}, headers={"X-Member-Id": member})
    assert response.status_code == 200, response.text
    slots: list[dict[str, str]] = response.json()["slots"]
    assert slots, f"no open slots at {lab_id} on {day}"
    return slots


def test_labs_report_the_window_in_each_labs_own_calendar() -> None:
    # 03:30 UTC on Nov 12 is still Nov 11 in Chicago and Phoenix.
    client, _ = _client(datetime(2026, 11, 12, 3, 30, tzinfo=timezone.utc))
    first, last = date(2026, 11, 11), date(2026, 11, 11) + timedelta(days=BOOKING_WINDOW_DAYS)
    assert _windows(client) == {lab: (first.isoformat(), last.isoformat()) for lab in ("lab-lincoln", "lab-omaha", "lab-phoenix")}


def test_the_reported_window_is_the_one_slots_enforces() -> None:
    client, member = _client(datetime(2026, 11, 12, 3, 30, tzinfo=timezone.utc))
    for lab_id, (first, last) in _windows(client).items():
        inside = [date.fromisoformat(first), date.fromisoformat(last)]
        outside = [date.fromisoformat(first) - timedelta(days=1), date.fromisoformat(last) + timedelta(days=1)]
        for day in inside:
            got = client.get(f"/members/{member}/slots", params={"lab_id": lab_id, "date": day.isoformat()}, headers={"X-Member-Id": member})
            assert got.status_code == 200, (lab_id, day, got.text)
        for day in outside:
            got = client.get(f"/members/{member}/slots", params={"lab_id": lab_id, "date": day.isoformat()}, headers={"X-Member-Id": member})
            assert got.status_code == 400, (lab_id, day, got.text)


@pytest.mark.parametrize(
    ("now", "before", "after"),
    [
        # Fall back: CDT (-05:00) before Nov 1, CST (-06:00) after.
        (datetime(2026, 10, 28, 13, 0, tzinfo=timezone.utc), date(2026, 10, 30), date(2026, 11, 2)),
        # Spring forward: CST (-06:00) before Mar 14, CDT (-05:00) after.
        (datetime(2027, 3, 10, 14, 0, tzinfo=timezone.utc), date(2027, 3, 12), date(2027, 3, 15)),
    ],
    ids=["fall-back", "spring-forward"],
)
def test_slots_keep_lab_wall_clock_across_a_dst_change(now: datetime, before: date, after: date) -> None:
    client, member = _client(now)
    for lab_id, zone in (("lab-lincoln", CHICAGO), ("lab-phoenix", PHOENIX)):
        for day in (before, after):
            slots = _slots(client, member, lab_id, day)
            for slot in slots:
                start = datetime.fromisoformat(slot["start"])
                local = start.astimezone(zone)
                assert start.utcoffset() == local.utcoffset(), (lab_id, day, slot)
                assert local.date() == day and 7 <= local.hour < 11, (lab_id, day, slot)
                hour = local.hour % 12 or 12
                assert slot["label"] == f"{hour}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'}", (lab_id, day, slot)
    # The same 7:00 AM draw is a different UTC instant on each side in Chicago and the same offset in Phoenix.
    chicago = {day: datetime.fromisoformat(_slots(client, member, "lab-lincoln", day)[0]["start"]).utcoffset() for day in (before, after)}
    phoenix = {day: datetime.fromisoformat(_slots(client, member, "lab-phoenix", day)[0]["start"]).utcoffset() for day in (before, after)}
    assert chicago[before] != chicago[after]
    assert phoenix[before] == phoenix[after] == timedelta(hours=-7)


def test_a_booking_after_the_change_keeps_its_wall_clock() -> None:
    client, member = _client(datetime(2026, 10, 28, 13, 0, tzinfo=timezone.utc))
    slot = _slots(client, member, "lab-lincoln", date(2026, 11, 2))[0]
    booked = client.post(
        f"/members/{member}/appointments",
        json={"lab_id": "lab-lincoln", "start": slot["start"]},
        headers={"X-Member-Id": member, "Idempotency-Key": "dst-booking-0001"},
    )
    assert booked.status_code == 201, booked.text
    body = booked.json()
    assert body["label"] == slot["label"]
    assert datetime.fromisoformat(body["start"]).utcoffset() == timedelta(hours=-6)
    listed = client.get(f"/members/{member}/appointments", headers={"X-Member-Id": member}).json()
    assert [a["label"] for a in listed] == [slot["label"]]


def test_labs_in_different_zones_report_different_windows() -> None:
    # 06:30 UTC on Nov 12 is Nov 12 in Chicago and still Nov 11 in Phoenix.
    # With every lab on the same date, a /labs that gave every lab the first lab's window passed.
    client, _ = _client(datetime(2026, 11, 12, 6, 30, tzinfo=timezone.utc))
    windows = _windows(client)
    span = timedelta(days=BOOKING_WINDOW_DAYS)
    assert windows["lab-lincoln"] == ("2026-11-12", (date(2026, 11, 12) + span).isoformat())
    assert windows["lab-phoenix"] == ("2026-11-11", (date(2026, 11, 11) + span).isoformat())
