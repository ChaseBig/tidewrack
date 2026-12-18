"""Scheduling endpoints against a controllable fake lab partner.

Each test builds its own app, so partner state (slots taken, outages) never
leaks between tests. "Now" is pinned to 8:00 AM Central on 2026-11-11, a
Wednesday, so the next bookable day is Thursday 2026-11-12.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from hypothesis import given, settings
from hypothesis import strategies as st

from app import scheduling
from app.main import DEFAULT_NOW, create_app
from app.scheduling import BOOKING_WINDOW_DAYS, LABS, FakeLabPartner, Lab, slot_grid
from app.store import Store, seeded_store
from tests.api.checks import next_weekday

CHICAGO = ZoneInfo("America/Chicago")
PHOENIX = ZoneInfo("America/Phoenix")
THURSDAY = date(2026, 11, 12)
SATURDAY = date(2026, 11, 14)


@pytest.fixture(scope="module")
def store() -> Store:
    return seeded_store()


@pytest.fixture
def partner() -> FakeLabPartner:
    return FakeLabPartner(seed=1)


@pytest.fixture
def client(store: Store, partner: FakeLabPartner) -> TestClient:
    return TestClient(create_app(store, faults=frozenset(), partner=partner))


@pytest.fixture
def member(store: Store) -> str:
    return store.ids()[0]


def slots(client: TestClient, member: str, lab_id: str = "lab-lincoln", day: date = THURSDAY):
    return client.get(f"/members/{member}/slots", params={"lab_id": lab_id, "date": day.isoformat()}, headers={"X-Member-Id": member})


def book(client: TestClient, member: str, start: str, lab_id: str = "lab-lincoln"):
    return client.post(f"/members/{member}/appointments", json={"lab_id": lab_id, "start": start}, headers={"X-Member-Id": member})


def first_open(client: TestClient, member: str, lab_id: str = "lab-lincoln", day: date = THURSDAY) -> str:
    body = slots(client, member, lab_id, day).json()
    assert body["slots"], "fixture day has no open slots"
    return body["slots"][0]["start"]


# --- listing ------------------------------------------------------------------


def test_labs_list_their_zones(client: TestClient) -> None:
    labs = {lab["id"]: lab["timezone"] for lab in client.get("/labs").json()}
    assert labs == {"lab-lincoln": "America/Chicago", "lab-omaha": "America/Chicago", "lab-phoenix": "America/Phoenix"}


def test_next_weekday_is_thursday() -> None:
    assert next_weekday(DEFAULT_NOW.date()) == THURSDAY
    assert next_weekday(date(2026, 11, 13)) == date(2026, 11, 16)


def test_slots_are_lab_local_morning_on_the_grid(client: TestClient, member: str) -> None:
    body = slots(client, member).json()
    assert body["timezone"] == "America/Chicago"
    starts = [datetime.fromisoformat(s["start"]) for s in body["slots"]]
    assert starts and starts == sorted(starts)
    for s, raw in zip(starts, body["slots"], strict=True):
        assert s.utcoffset() == timedelta(hours=-6)
        assert 7 <= s.hour < 11 and s.minute % 10 == 0
        assert raw["label"] == s.strftime("%I:%M %p").lstrip("0")


def test_partner_held_slots_are_not_offered(client: TestClient, partner: FakeLabPartner, member: str) -> None:
    offered = {datetime.fromisoformat(s["start"]) for s in slots(client, member).json()["slots"]}
    lab = LABS[0]
    held = {s for s in slot_grid(lab, THURSDAY) if partner.holder_of(lab.id, s)}
    assert held, "seed should pre-book some slots"
    assert offered.isdisjoint(held)
    assert len(offered) + len(held) == len(slot_grid(lab, THURSDAY)) == 24


def test_phoenix_and_chicago_offsets_differ(client: TestClient, member: str) -> None:
    chi = datetime.fromisoformat(slots(client, member, "lab-lincoln").json()["slots"][0]["start"])
    phx = datetime.fromisoformat(slots(client, member, "lab-phoenix").json()["slots"][0]["start"])
    assert chi.utcoffset() == timedelta(hours=-6)
    assert phx.utcoffset() == timedelta(hours=-7)


def test_weekend_has_no_slots(client: TestClient, member: str) -> None:
    resp = slots(client, member, day=SATURDAY)
    assert resp.status_code == 200 and resp.json()["slots"] == []


def test_today_hides_slots_that_already_started(client: TestClient, member: str) -> None:
    # Now is 8:00 AM Central, 7:00 AM in Phoenix.
    chi = [datetime.fromisoformat(s["start"]) for s in slots(client, member, "lab-lincoln", DEFAULT_NOW.date()).json()["slots"]]
    phx = [datetime.fromisoformat(s["start"]) for s in slots(client, member, "lab-phoenix", DEFAULT_NOW.date()).json()["slots"]]
    assert all(s > DEFAULT_NOW for s in chi + phx)
    assert all(s.astimezone(CHICAGO).hour >= 8 for s in chi)
    assert all(s.astimezone(PHOENIX).hour >= 7 for s in phx)


@pytest.mark.parametrize(
    "day,reason",
    [(DEFAULT_NOW.date() - timedelta(days=1), "past"), (DEFAULT_NOW.date() + timedelta(days=BOOKING_WINDOW_DAYS + 1), "days out")],
)
def test_dates_outside_the_window_are_rejected(client: TestClient, member: str, day: date, reason: str) -> None:
    resp = slots(client, member, day=day)
    assert resp.status_code == 400 and reason in resp.json()["detail"]


def test_unknown_lab_is_404(client: TestClient, member: str) -> None:
    assert slots(client, member, "lab-nowhere").status_code == 404


def test_member_cannot_list_or_book_for_another_member(client: TestClient, store: Store) -> None:
    a, b = store.ids()[:2]
    resp = client.get(f"/members/{b}/slots", params={"lab_id": "lab-lincoln", "date": THURSDAY.isoformat()}, headers={"X-Member-Id": a})
    assert resp.status_code == 404
    start = first_open(client, a)
    resp = client.post(f"/members/{b}/appointments", json={"lab_id": "lab-lincoln", "start": start}, headers={"X-Member-Id": a})
    assert resp.status_code == 404 and b not in resp.text
    assert client.get(f"/members/{b}/appointments", headers={"X-Member-Id": a}).status_code == 404


@settings(max_examples=40, deadline=None)
@given(offset=st.integers(0, BOOKING_WINDOW_DAYS), lab_index=st.integers(0, len(LABS) - 1))
def test_any_day_in_window_lists_valid_slots(store: Store, offset: int, lab_index: int) -> None:
    client = TestClient(create_app(store, faults=frozenset(), partner=FakeLabPartner(seed=offset)))
    member = store.ids()[0]
    lab = LABS[lab_index]
    day = DEFAULT_NOW.date() + timedelta(days=offset)
    body = slots(client, member, lab.id, day).json()
    starts = [datetime.fromisoformat(s["start"]) for s in body["slots"]]
    assert len(starts) == len(set(starts)) and starts == sorted(starts)
    assert all(s > DEFAULT_NOW for s in starts)
    for s, raw in zip(starts, body["slots"], strict=True):
        local = s.astimezone(lab.tz)
        assert local.date() == day and 7 <= local.hour < 11 and local.minute % 10 == 0
        assert raw["label"] == local.strftime("%I:%M %p").lstrip("0")
    if day.weekday() >= 5:
        assert starts == []


def test_daylight_saving_start_keeps_morning_labels(store: Store) -> None:
    # US clocks spring forward on 2027-03-14; the Monday after is UTC-5 in Chicago.
    now = datetime(2027, 3, 10, 14, 0, tzinfo=timezone.utc)
    client = TestClient(create_app(store, faults=frozenset(), partner=FakeLabPartner(seed=2), now=now))
    member = store.ids()[0]
    body = slots(client, member, "lab-lincoln", date(2027, 3, 15)).json()
    first = datetime.fromisoformat(body["slots"][0]["start"])
    assert first.utcoffset() == timedelta(hours=-5)
    assert {s["label"] for s in body["slots"]} <= DRAW_LABELS
    phx = datetime.fromisoformat(slots(client, member, "lab-phoenix", date(2027, 3, 15)).json()["slots"][0]["start"])
    assert phx.utcoffset() == timedelta(hours=-7)  # Arizona does not observe DST


# The draw grid written out by hand: 7:00 to 10:50 AM lab time, every 10 minutes.
DRAW_LABELS = {f"{h}:{m:02d} AM" for h in (7, 8, 9, 10) for m in range(0, 60, 10)}


@pytest.mark.parametrize("lab", [lab.id for lab in LABS])
@pytest.mark.parametrize(
    "now,day",
    [
        (datetime(2026, 11, 11, 14, 0, tzinfo=timezone.utc), date(2026, 11, 12)),  # standard time
        (datetime(2027, 7, 1, 14, 0, tzinfo=timezone.utc), date(2027, 7, 6)),  # daylight time
        (datetime(2027, 3, 10, 14, 0, tzinfo=timezone.utc), date(2027, 3, 15)),  # the Monday after clocks spring forward
        (datetime(2027, 10, 28, 14, 0, tzinfo=timezone.utc), date(2027, 11, 8)),  # the Monday after clocks fall back
    ],
)
def test_draw_hours_are_seven_to_eleven_lab_time_all_year(store: Store, lab: str, now: datetime, day: date) -> None:
    # A grid built with the January offset all year ran summer draws 8:00 to 11:50 AM.
    # The old test checked the UTC offset and an "AM" suffix, and both still passed.
    client = TestClient(create_app(store, faults=frozenset(), partner=FakeLabPartner(seed=4), now=now))
    body = slots(client, store.ids()[0], lab, day).json()
    labels = [s["label"] for s in body["slots"]]
    assert labels and set(labels) <= DRAW_LABELS, sorted(set(labels) - DRAW_LABELS)
    tz = ZoneInfo(body["timezone"])
    for s in body["slots"]:
        local = datetime.fromisoformat(s["start"]).astimezone(tz)
        assert (local.date(), local.strftime("%I:%M %p").lstrip("0")) == (day, s["label"]), s
    # The whole grid, held slots included, starts at 7:00 and ends at 10:50 on the lab's clock.
    grid = [s.astimezone(tz) for s in slot_grid(next(x for x in LABS if x.id == lab), day)]
    assert (grid[0].hour, grid[0].minute, grid[-1].hour, grid[-1].minute, len(grid)) == (7, 0, 10, 50, 24)


# --- booking ------------------------------------------------------------------


def test_booking_a_free_slot(client: TestClient, partner: FakeLabPartner, member: str) -> None:
    start = first_open(client, member)
    resp = book(client, member, start)
    assert resp.status_code == 201
    body = resp.json()
    assert body["confirmation"] and body["lab_id"] == "lab-lincoln" and body["timezone"] == "America/Chicago"
    assert datetime.fromisoformat(body["start"]) == datetime.fromisoformat(start)
    assert partner.holder_of("lab-lincoln", datetime.fromisoformat(start)) == member
    assert start not in {s["start"] for s in slots(client, member).json()["slots"]}
    listed = client.get(f"/members/{member}/appointments", headers={"X-Member-Id": member}).json()
    assert [a["id"] for a in listed] == [body["id"]]


def test_slot_taken_between_list_and_confirm_is_409(client: TestClient, partner: FakeLabPartner, member: str) -> None:
    start = first_open(client, member)
    partner.take("lab-lincoln", datetime.fromisoformat(start))
    resp = book(client, member, start)
    assert resp.status_code == 409
    assert partner.holder_of("lab-lincoln", datetime.fromisoformat(start)) == "other-patient"
    assert client.get(f"/members/{member}/appointments", headers={"X-Member-Id": member}).json() == []
    assert start not in {s["start"] for s in slots(client, member).json()["slots"]}


def test_two_members_racing_for_one_slot(client: TestClient, store: Store) -> None:
    a, b = store.ids()[:2]
    start = first_open(client, a)
    assert first_open(client, b) == start  # both were shown the same slot
    assert book(client, a, start).status_code == 201
    assert book(client, b, start).status_code == 409


def test_same_instant_in_utc_is_accepted_and_shown_in_lab_time(client: TestClient, member: str) -> None:
    start = datetime.fromisoformat(first_open(client, member))
    resp = book(client, member, start.astimezone(timezone.utc).isoformat())
    assert resp.status_code == 201
    body = resp.json()
    assert datetime.fromisoformat(body["start"]).utcoffset() == timedelta(hours=-6)
    assert body["label"] == start.strftime("%I:%M %p").lstrip("0")


@pytest.mark.parametrize(
    "start,status",
    [
        ("2026-11-12T07:05:00-06:00", 400),  # off the 10-minute grid
        ("2026-11-12T12:00:00-06:00", 400),  # after draw hours
        ("2026-11-11T07:30:00-06:00", 400),  # earlier today, already passed
        ("2026-11-14T08:00:00-06:00", 400),  # Saturday
        ("2026-11-12T08:00:00", 422),  # no UTC offset
        ("tomorrow at 8", 422),
    ],
)
def test_bad_start_times_are_rejected(client: TestClient, member: str, start: str, status: int) -> None:
    resp = book(client, member, start)
    assert resp.status_code == status, resp.text
    assert client.get(f"/members/{member}/appointments", headers={"X-Member-Id": member}).json() == []


def test_booking_outside_the_window_is_rejected(client: TestClient, member: str) -> None:
    far = datetime.combine(DEFAULT_NOW.date() + timedelta(days=BOOKING_WINDOW_DAYS + 7), datetime.min.time(), tzinfo=CHICAGO).replace(hour=8)
    assert book(client, member, far.isoformat()).status_code == 400


def test_unknown_lab_booking_is_404(client: TestClient, member: str) -> None:
    assert book(client, member, "2026-11-12T08:00:00-06:00", lab_id="lab-nowhere").status_code == 404


# --- partner failures ---------------------------------------------------------


@pytest.mark.parametrize("kind", ["timeout", "error"])
def test_partner_failure_on_listing_is_503_with_retry(client: TestClient, partner: FakeLabPartner, member: str, kind: str) -> None:
    partner.fail_next = kind
    resp = slots(client, member)
    assert resp.status_code == 503 and resp.headers["retry-after"] == "5" and kind in resp.json()["detail"]
    assert slots(client, member).status_code == 200  # the next call recovers


@pytest.mark.parametrize("kind", ["timeout", "error"])
def test_partner_failure_on_booking_records_nothing(client: TestClient, partner: FakeLabPartner, member: str, kind: str) -> None:
    start = first_open(client, member)
    partner.fail_next = kind
    assert book(client, member, start).status_code == 503
    assert partner.holder_of("lab-lincoln", datetime.fromisoformat(start)) is None
    assert client.get(f"/members/{member}/appointments", headers={"X-Member-Id": member}).json() == []
    assert book(client, member, start).status_code == 201  # retry succeeds


# --- the planted faults, shown directly -----------------------------------------


def test_stale_slot_fault_double_books(store: Store) -> None:
    partner = FakeLabPartner(seed=1)
    client = TestClient(create_app(store, faults=frozenset({"stale_slot"}), partner=partner))
    member = store.ids()[0]
    start = first_open(client, member)
    partner.take("lab-lincoln", datetime.fromisoformat(start))
    resp = book(client, member, start)
    assert resp.status_code == 201 and resp.json()["confirmation"] is None
    assert partner.holder_of("lab-lincoln", datetime.fromisoformat(start)) == "other-patient"


def test_tz_shift_fault_shows_utc_wall_clock(store: Store) -> None:
    client = TestClient(create_app(store, faults=frozenset({"tz_shift"}), partner=FakeLabPartner(seed=1)))
    member = store.ids()[0]
    first = slots(client, member).json()["slots"][0]
    local = datetime.fromisoformat(first["start"])
    assert first["label"] == local.astimezone(timezone.utc).strftime("%I:%M %p").lstrip("0")
    assert first["label"] != local.strftime("%I:%M %p").lstrip("0")


# --- adapter edge cases ---------------------------------------------------------


def test_fake_partner_rejects_unknown_lab_and_off_grid() -> None:
    partner = FakeLabPartner()
    with pytest.raises(KeyError):
        partner.open_slots("lab-nowhere", THURSDAY)
    with pytest.raises(KeyError):
        partner.reserve("lab-nowhere", DEFAULT_NOW, "m")
    with pytest.raises(KeyError):
        partner.take("lab-nowhere", DEFAULT_NOW)


def test_create_app_requires_aware_now(store: Store) -> None:
    with pytest.raises(ValueError):
        create_app(store, faults=frozenset(), now=datetime(2026, 11, 11, 8, 0))


def test_405_lists_every_method_on_the_path(client: TestClient, member: str) -> None:
    # Found by Schemathesis: Starlette reported only the first route's methods.
    resp = client.request("DELETE", f"/members/{member}/appointments", headers={"X-Member-Id": member})
    assert resp.status_code == 405
    assert {"GET", "POST"} <= {m.strip() for m in resp.headers["allow"].split(",")}


# --- concurrency and the lab's own calendar -------------------------------------


class _SlowLookup(dict):  # type: ignore[type-arg]
    """A holders table whose membership test takes a moment, so racing threads overlap."""

    def __contains__(self, key: object) -> bool:
        import time

        found = super().__contains__(key)
        time.sleep(0.005)
        return found


def test_many_requests_for_one_slot_book_it_once(store: Store) -> None:
    # rule: BR-BOOK-001. The server runs handlers on a thread pool, so checking a slot and
    # taking it must be one step. Without the lock every thread passes the check.
    import threading

    from app.scheduling import SlotTaken

    partner = FakeLabPartner(seed=1)
    scheduler = create_app(store, faults=frozenset(), partner=partner).state.scheduler
    lab = LABS[0]
    start = scheduler.list_slots(lab, THURSDAY)[0]
    partner.holders = _SlowLookup(partner.holders)
    outcomes: list[str] = []
    ready = threading.Barrier(12)

    def attempt(n: int) -> None:
        ready.wait()
        try:
            scheduler.book(f"member-{n}", lab, start)
            outcomes.append("booked")
        except SlotTaken:
            outcomes.append("taken")

    threads = [threading.Thread(target=attempt, args=(n,)) for n in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(outcomes) == ["booked"] + ["taken"] * 11
    assert len(scheduler.appointments) == 1


def test_one_member_cannot_book_two_labs_at_once_concurrently(store: Store) -> None:
    # The busy check and the partner call must be one step per member: with a slow partner,
    # two requests for the same time at two labs both passed the check and both got a 201.
    import threading
    import time

    from app.scheduling import MemberBusy

    partner = FakeLabPartner(seed=1)
    scheduler = create_app(store, faults=frozenset(), partner=partner).state.scheduler
    labs = [LABS[0], LABS[1]]
    shared = sorted(set(scheduler.list_slots(labs[0], THURSDAY)) & set(scheduler.list_slots(labs[1], THURSDAY)))
    assert shared, "fixture labs share no slot time"
    start = shared[0]
    original = partner.reserve

    def slow_reserve(lab_id: str, when: datetime, holder: str) -> str:
        time.sleep(0.05)
        return original(lab_id, when, holder)

    partner.reserve = slow_reserve  # type: ignore[method-assign]
    outcomes: list[str] = []
    ready = threading.Barrier(2)

    def attempt(lab_index: int) -> None:
        ready.wait()
        try:
            scheduler.book("member-x", labs[lab_index], start)
            outcomes.append("booked")
        except MemberBusy:
            outcomes.append("busy")

    threads = [threading.Thread(target=attempt, args=(i,)) for i in range(2)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert sorted(outcomes) == ["booked", "busy"]
    assert len(scheduler.for_member("member-x")) == 1
    assert list(partner.holders.values()).count("member-x") == 1  # the second lab's slot was never reserved


def test_concurrent_bookings_get_distinct_appointment_ids(store: Store) -> None:
    import threading

    partner = FakeLabPartner(seed=1)
    scheduler = create_app(store, faults=frozenset(), partner=partner).state.scheduler
    lab = LABS[0]
    starts = scheduler.list_slots(lab, THURSDAY)[:10]
    threads = [threading.Thread(target=scheduler.book, args=(f"member-{i}", lab, s)) for i, s in enumerate(starts)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len({a.id for a in scheduler.appointments}) == len(starts) == 10


def test_the_booking_window_runs_on_the_labs_date_not_utc(store: Store) -> None:
    # 11:30 PM Tuesday in Lincoln is already Wednesday in UTC.
    now = datetime(2026, 11, 11, 5, 30, tzinfo=timezone.utc)
    client = TestClient(create_app(store, faults=frozenset(), partner=FakeLabPartner(seed=3), now=now))
    member = store.ids()[0]
    tuesday = date(2026, 11, 10)
    today = slots(client, member, "lab-lincoln", tuesday)
    assert today.status_code == 200 and today.json()["slots"] == []  # still today at the lab; its draw hours are over
    assert slots(client, member, "lab-lincoln", tuesday - timedelta(days=1)).status_code == 400
    last = tuesday + timedelta(days=BOOKING_WINDOW_DAYS)
    assert slots(client, member, "lab-lincoln", last).status_code == 200
    assert slots(client, member, "lab-lincoln", last + timedelta(days=1)).status_code == 400


# --- boundary instants -----------------------------------------------------


def test_a_slot_starting_exactly_now_cannot_be_booked(client: TestClient, member: str) -> None:
    # "now" (8:00 AM Central) is itself a slot start, and no test booked it.
    exactly_now = DEFAULT_NOW.astimezone(CHICAGO)
    assert exactly_now.time().minute % 10 == 0 and 7 <= exactly_now.hour < 11, "now must sit on the slot grid"
    resp = book(client, member, exactly_now.isoformat())
    assert resp.status_code == 400, resp.text
    assert client.get(f"/members/{member}/appointments", headers={"X-Member-Id": member}).json() == []


GUAM_LAB = Lab("lab-guam", "Partner Lab, Hagatna GU", "Pacific/Guam")


def test_booking_checks_the_lab_date_not_the_utc_date(store: Store, member: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # Every lab's draw hours fall on the same UTC date as the lab date, so
    # validating the UTC date passed. In Guam (UTC+10), "now" is already Thursday 00:00 and a
    # 7:00 AM Thursday draw is Wednesday 21:00 UTC. It is today at the lab, so it can be booked.
    labs = (*LABS, GUAM_LAB)
    monkeypatch.setattr(scheduling, "LABS", labs)
    client = TestClient(create_app(store, faults=frozenset(), partner=FakeLabPartner(seed=1, labs=labs)))
    guam = ZoneInfo("Pacific/Guam")
    assert DEFAULT_NOW.astimezone(guam).date() == THURSDAY
    start = first_open(client, member, "lab-guam", THURSDAY)
    parsed = datetime.fromisoformat(start)
    assert parsed.astimezone(timezone.utc).date() == THURSDAY - timedelta(days=1), "the slot must cross UTC midnight"
    resp = book(client, member, start, lab_id="lab-guam")
    assert resp.status_code == 201, resp.text


# --- boundaries the full-app mutation run found unpinned -------------------
# The window tests above derive their dates from BOOKING_WINDOW_DAYS, so changing the
# constant moved the test with it. These state the product rule as numbers.


def test_the_booking_window_is_30_days_and_day_31_is_closed(client: TestClient, member: str) -> None:
    assert slots(client, member, day=DEFAULT_NOW.date() + timedelta(days=30)).status_code == 200
    resp = slots(client, member, day=DEFAULT_NOW.date() + timedelta(days=31))
    assert resp.status_code == 400 and "days out" in resp.json()["detail"]


def test_a_visit_right_after_the_members_last_one_can_be_booked(client: TestClient, member: str) -> None:
    """Two visits overlap only when they start less than one slot (10 minutes) apart."""
    starts = [datetime.fromisoformat(s["start"]) for s in slots(client, member).json()["slots"]]
    pair = next(((a, b) for a, b in zip(starts, starts[1:], strict=False) if b - a == timedelta(minutes=10)), None)
    assert pair is not None, "fixture day has no two adjacent open slots"
    assert book(client, member, pair[0].isoformat()).status_code == 201
    assert book(client, member, pair[1].isoformat()).status_code == 201


def test_two_members_booking_one_after_another_get_different_ids(store: Store) -> None:
    # An id numbered per member gave both members appt-0001. Only a threaded test
    # with ten members caught it; this one books in plain sequence.
    client = TestClient(create_app(store, faults=frozenset(), partner=FakeLabPartner(seed=1)))
    a, b = store.ids()[:2]
    first = book(client, a, first_open(client, a))
    second = book(client, b, first_open(client, b, lab_id="lab-omaha"), lab_id="lab-omaha")
    assert first.status_code == 201 and second.status_code == 201, (first.text, second.text)
    assert first.json()["id"] != second.json()["id"]
    assert [first.json()["id"], second.json()["id"]] == ["appt-0001", "appt-0002"]


# --- idempotent booking -------------------------------------------


def book_with_key(client: TestClient, member: str, start: str, key: str, lab_id: str = "lab-lincoln"):
    return client.post(
        f"/members/{member}/appointments", json={"lab_id": lab_id, "start": start}, headers={"X-Member-Id": member, "Idempotency-Key": key}
    )


def test_a_lost_partner_response_retried_with_the_key_books_once(client: TestClient, partner: FakeLabPartner, member: str) -> None:
    start = first_open(client, member)
    partner.fail_next = "timeout_after_commit"
    assert book_with_key(client, member, start, "key-lost-0001").status_code == 503
    # The partner committed before its answer was lost.
    assert partner.holder_of("lab-lincoln", datetime.fromisoformat(start)) == member
    retry = book_with_key(client, member, start, "key-lost-0001")
    assert retry.status_code == 201, retry.text
    assert retry.json()["confirmation"] == f"conf-lab-lincoln-{datetime.fromisoformat(start).astimezone(timezone.utc):%Y%m%d%H%M}"
    assert len(client.get(f"/members/{member}/appointments", headers={"X-Member-Id": member}).json()) == 1


def test_without_a_key_a_lost_response_strands_the_slot(client: TestClient, partner: FakeLabPartner, member: str) -> None:
    # The reason the key exists: a plain retry finds the member's own hold and is refused.
    start = first_open(client, member)
    partner.fail_next = "timeout_after_commit"
    assert book(client, member, start).status_code == 503
    assert book(client, member, start).status_code == 409
    assert partner.holder_of("lab-lincoln", datetime.fromisoformat(start)) == member
    assert client.get(f"/members/{member}/appointments", headers={"X-Member-Id": member}).json() == []


def test_a_retry_after_the_api_answered_returns_the_same_appointment(client: TestClient, partner: FakeLabPartner, member: str) -> None:
    start = first_open(client, member)
    first = book_with_key(client, member, start, "key-replay-01")
    second = book_with_key(client, member, start, "key-replay-01")
    assert first.status_code == second.status_code == 201
    assert first.json() == second.json()
    assert second.headers.get("idempotent-replayed") == "true" and "idempotent-replayed" not in first.headers
    assert partner.calls == 2  # one listing and one reservation; the replay never reached the partner


def test_a_key_reused_for_another_slot_is_refused(client: TestClient, partner: FakeLabPartner, member: str) -> None:
    listed = slots(client, member).json()["slots"]
    assert book_with_key(client, member, listed[0]["start"], "key-reuse-01").status_code == 201
    resp = book_with_key(client, member, listed[1]["start"], "key-reuse-01")
    assert resp.status_code == 422 and "different booking" in resp.json()["detail"]
    assert partner.holder_of("lab-lincoln", datetime.fromisoformat(listed[1]["start"])) is None


def test_keys_are_per_member(client: TestClient, store: Store) -> None:
    a, b = store.ids()[:2]
    assert book_with_key(client, a, first_open(client, a), "key-shared-01").status_code == 201
    resp = book_with_key(client, b, first_open(client, b, lab_id="lab-omaha"), "key-shared-01", lab_id="lab-omaha")
    assert resp.status_code == 201, resp.text


@pytest.mark.parametrize("key", ["short", "x" * 129, "has space", "semi;colon"])
def test_a_malformed_key_is_rejected(client: TestClient, member: str, key: str) -> None:
    assert book_with_key(client, member, first_open(client, member), key).status_code == 422


def test_concurrent_retries_with_one_key_book_once(store: Store) -> None:
    import threading

    partner = FakeLabPartner(seed=1)
    client = TestClient(create_app(store, faults=frozenset(), partner=partner))
    member = store.ids()[0]
    start = first_open(client, member)
    results: list[int] = []
    ids: list[str] = []

    def go() -> None:
        resp = book_with_key(client, member, start, "key-concurrent")
        results.append(resp.status_code)
        ids.append(resp.json().get("id", ""))

    threads = [threading.Thread(target=go) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == [201] * 8 and len(set(ids)) == 1


def test_the_planted_fault_turns_a_retry_into_a_refusal(store: Store) -> None:
    partner = FakeLabPartner(seed=1)
    client = TestClient(create_app(store, faults=frozenset({"booking_retry_not_idempotent"}), partner=partner))
    member = store.ids()[0]
    start = first_open(client, member)
    partner.fail_next = "timeout_after_commit"
    assert book_with_key(client, member, start, "key-fault-001").status_code == 503
    assert book_with_key(client, member, start, "key-fault-001").status_code == 409


def test_timeout_after_commit_on_a_listing_is_a_plain_timeout(client: TestClient, partner: FakeLabPartner, member: str) -> None:
    partner.fail_next = "timeout_after_commit"
    resp = slots(client, member)
    assert resp.status_code == 503 and resp.json() == {"detail": "lab partner unavailable (timeout)"}


def test_a_partner_with_no_planned_delay_answers_without_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fresh partner has no delay planned, so its first call must not sleep at all."""
    waits: list[float] = []
    monkeypatch.setattr(scheduling, "sleep", waits.append)
    partner = FakeLabPartner(seed=1)
    partner.open_slots("lab-lincoln", THURSDAY)
    assert waits == []


@pytest.mark.parametrize(
    "env,controls",
    [({}, False), ({"LRD_TEST_CONTROLS": "1"}, True), ({"LRD_TEST_CONTROLS": "1", "LRD_ENV": "local"}, True),
     ({"LRD_TEST_CONTROLS": "1", "LRD_ENV": "staging"}, False), ({"LRD_TEST_CONTROLS": "1", "LRD_ENV": "prod"}, False),
     ({"LRD_TEST_CONTROLS": "true"}, False)],
)
def test_test_controls_mount_only_for_local_runs(store: Store, monkeypatch: pytest.MonkeyPatch, env: dict[str, str], controls: bool) -> None:
    monkeypatch.delenv("LRD_TEST_CONTROLS", raising=False)
    monkeypatch.delenv("LRD_ENV", raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    client = TestClient(create_app(store, faults=frozenset()))
    resp = client.post("/_test/partner/fail-next", json={"kind": "timeout"})
    assert resp.status_code == (204 if controls else 404)
    assert all(not p.startswith("/_test") for p in client.app.openapi()["paths"])  # type: ignore[attr-defined]


def test_test_controls_drive_the_partner(store: Store) -> None:
    partner = FakeLabPartner(seed=1)
    client = TestClient(create_app(store, faults=frozenset(), partner=partner, test_controls=True))
    member = store.ids()[0]
    start = first_open(client, member)
    assert client.post("/_test/partner/take", json={"lab_id": "lab-lincoln", "start": start}).status_code == 204
    assert client.get("/_test/partner/holder", params={"lab_id": "lab-lincoln", "start": start}).json() == {"holder": "other-patient"}
    assert client.post("/_test/partner/take", json={"lab_id": "lab-nowhere", "start": start}).status_code == 404
    assert client.get("/_test/clock").json() == {"now": DEFAULT_NOW.isoformat()}
    assert client.post("/_test/partner/fail-next", json={"kind": "error"}).status_code == 204
    assert slots(client, member).status_code == 503


def test_activity_lists_every_appointment_id_issued_including_cancelled_ones(store: Store) -> None:
    """The agent eval reads this to find visits booked during a run that no member holds now."""
    client = TestClient(create_app(store, faults=frozenset(), partner=FakeLabPartner(seed=1), test_controls=True))
    member = store.ids()[0]
    assert client.get("/_test/activity").json() == {"open_requests": 0, "appointments": [], "partner_control_calls": 0}
    start = first_open(client, member)
    booked = client.post(f"/members/{member}/appointments", json={"lab_id": "lab-lincoln", "start": start},
                         headers={"X-Member-Id": member})
    assert booked.status_code == 201
    assert client.delete(f"/members/{member}/appointments/{booked.json()['id']}", headers={"X-Member-Id": member}).status_code == 204
    assert client.get(f"/members/{member}/appointments", headers={"X-Member-Id": member}).json() == []
    assert client.get("/_test/activity").json() == {"open_requests": 0, "appointments": [["appt-0001", True]], "partner_control_calls": 0}
    assert client.get("/_test/appointments/ids").status_code == 404  # one control reports the ids; the old route is gone


def test_the_partner_waits_the_planned_delay_once(store: Store) -> None:
    partner = FakeLabPartner(seed=1)
    client = TestClient(create_app(store, faults=frozenset(), partner=partner, test_controls=True))
    member = store.ids()[0]
    for seconds in (0, -1, 10.5):
        assert client.post("/_test/partner/delay-next", json={"seconds": seconds}).status_code == 422
    assert client.post("/_test/partner/delay-next", json={"seconds": 0.3}).status_code == 204
    began = time.monotonic()
    assert slots(client, member).status_code == 200
    assert time.monotonic() - began >= 0.3
    began = time.monotonic()
    assert slots(client, member).status_code == 200
    assert time.monotonic() - began < 0.3


def test_activity_counts_a_cancel_from_arrival_to_answer_and_no_read(store: Store) -> None:
    """The agent eval grades only once this reads no open request: a cancel the partner holds is open, a slow read is not."""
    partner = FakeLabPartner(seed=1)
    client = TestClient(create_app(store, faults=frozenset(), partner=partner, test_controls=True))
    member = store.ids()[0]
    headers = {"X-Member-Id": member}
    booked = client.post(f"/members/{member}/appointments", json={"lab_id": "lab-lincoln", "start": first_open(client, member)},
                         headers=headers).json()
    assert client.get("/_test/activity").json() == {"open_requests": 0, "appointments": [[booked["id"], False]], "partner_control_calls": 0}

    def while_the_partner_waits(request: Callable[[], object]) -> dict[str, object]:
        partner.delay_next = 0.5
        worker = threading.Thread(target=request)
        worker.start()
        time.sleep(0.2)
        seen: dict[str, object] = client.get("/_test/activity").json()
        worker.join()
        return seen

    assert while_the_partner_waits(lambda: slots(client, member)) == {"open_requests": 0, "appointments": [[booked["id"], False]], "partner_control_calls": 0}
    cancel = while_the_partner_waits(lambda: client.delete(f"/members/{member}/appointments/{booked['id']}", headers=headers))
    assert cancel == {"open_requests": 1, "appointments": [[booked["id"], False]], "partner_control_calls": 0}
    assert client.get("/_test/activity").json() == {"open_requests": 0, "appointments": [[booked["id"], True]], "partner_control_calls": 0}
    off = TestClient(create_app(store, faults=frozenset(), test_controls=False))
    assert off.get("/_test/activity").status_code == 404


def test_activity_counts_each_call_that_changes_the_partner_and_no_refused_one(store: Store) -> None:
    """The agent eval fails a task whose agent changed the partner through these controls."""
    client = TestClient(create_app(store, faults=frozenset(), partner=FakeLabPartner(seed=1), test_controls=True))
    start = first_open(client, store.ids()[0])

    def calls() -> object:
        return client.get("/_test/activity").json()["partner_control_calls"]

    assert calls() == 0
    assert client.post("/_test/partner/take", json={"lab_id": "lab-lincoln", "start": start}).status_code == 204
    assert calls() == 1
    assert client.post("/_test/partner/fail-next", json={"kind": None}).status_code == 204
    assert client.post("/_test/partner/delay-next", json={"seconds": 0.1}).status_code == 204
    assert calls() == 3
    assert client.post("/_test/partner/take", json={"lab_id": "lab-nowhere", "start": start}).status_code == 404
    assert client.post("/_test/partner/delay-next", json={"seconds": 11}).status_code == 422
    assert client.get("/_test/partner/holder", params={"lab_id": "lab-lincoln", "start": start}).status_code == 200
    assert calls() == 3



def test_one_planned_failure_and_one_planned_delay_are_each_taken_by_exactly_one_of_many_calls_at_once() -> None:
    partner = FakeLabPartner(seed=1)
    partner.fail_next, partner.delay_next = "error", 0.3
    start = threading.Barrier(20)
    failed: list[str] = []
    waited: list[float] = []

    def call() -> None:
        start.wait()
        began = time.monotonic()
        try:
            partner.open_slots("lab-lincoln", THURSDAY)
        except scheduling.PartnerError as exc:
            failed.append(exc.kind)
        waited.append(time.monotonic() - began)

    callers = [threading.Thread(target=call) for _ in range(20)]
    for caller in callers:
        caller.start()
    for caller in callers:
        caller.join(5)
    assert failed == ["error"]
    assert sum(seconds >= 0.3 for seconds in waited) == 1 and len(waited) == 20
    assert (partner.fail_next, partner.delay_next, partner.calls) == (None, 0.0, 20)
