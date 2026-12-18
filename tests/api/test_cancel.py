"""Cancelling a visit: DELETE /members/{id}/appointments/{appointment_id}.

Each test builds its own app and partner. "Now" is 8:00 AM Central on Wednesday 2026-11-11.
The partner is seeded with seed=1, and every expected time below was read from it by hand.
"""

from __future__ import annotations

from datetime import datetime, timezone

import httpx2
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.scheduling import FakeLabPartner
from app.store import Store, seeded_store

DAY = "2026-11-24"


@pytest.fixture(scope="module")
def store() -> Store:
    return seeded_store()


@pytest.fixture
def partner() -> FakeLabPartner:
    return FakeLabPartner(seed=1)


@pytest.fixture
def client(store: Store, partner: FakeLabPartner) -> TestClient:
    return TestClient(create_app(store, faults=frozenset(), partner=partner))


def ids(store: Store) -> tuple[str, str]:
    first, second = store.ids()[:2]
    return first, second


def headers(member: str) -> dict[str, str]:
    return {"X-Member-Id": member}


def open_times(client: TestClient, member: str, day: str = DAY) -> list[str]:
    resp = client.get(f"/members/{member}/slots", params={"lab_id": "lab-lincoln", "date": day}, headers=headers(member))
    assert resp.status_code == 200
    return [s["start"] for s in resp.json()["slots"]]


def book(client: TestClient, member: str, start: str) -> dict[str, str]:
    resp = client.post(f"/members/{member}/appointments", json={"lab_id": "lab-lincoln", "start": start}, headers=headers(member))
    assert resp.status_code == 201, resp.text
    body: dict[str, str] = resp.json()
    return body


def cancel(client: TestClient, member: str, appointment_id: str, as_member: str = "") -> httpx2.Response:
    return client.delete(f"/members/{member}/appointments/{appointment_id}", headers=headers(as_member or member))


def listed(client: TestClient, member: str) -> list[str]:
    return [a["id"] for a in client.get(f"/members/{member}/appointments", headers=headers(member)).json()]


def test_cancel_removes_the_visit_and_frees_the_slot(client: TestClient, store: Store, partner: FakeLabPartner) -> None:
    member, _ = ids(store)
    first = open_times(client, member)[0]
    assert first == "2026-11-24T07:00:00-06:00"
    kept = book(client, member, "2026-11-24T07:10:00-06:00")
    gone = book(client, member, first)
    assert (kept["id"], gone["id"]) == ("appt-0001", "appt-0002")
    assert "2026-11-24T07:00:00-06:00" not in open_times(client, member)

    resp = cancel(client, member, "appt-0002")
    assert resp.status_code == 204 and resp.content == b""
    assert listed(client, member) == ["appt-0001"]
    assert open_times(client, member)[0] == "2026-11-24T07:00:00-06:00"
    assert partner.holder_of("lab-lincoln", datetime(2026, 11, 24, 13, 0, tzinfo=timezone.utc)) is None
    assert partner.holder_of("lab-lincoln", datetime(2026, 11, 24, 13, 10, tzinfo=timezone.utc)) == member


def test_cancelling_twice_is_not_found_the_second_time(client: TestClient, store: Store) -> None:
    member, _ = ids(store)
    appt = book(client, member, "2026-11-24T07:00:00-06:00")
    assert cancel(client, member, appt["id"]).status_code == 204
    again = cancel(client, member, appt["id"])
    assert again.status_code == 404 and again.json() == {"detail": "visit not found"}
    assert listed(client, member) == []


def test_a_new_booking_after_a_cancel_gets_a_new_id(client: TestClient, store: Store) -> None:
    member, _ = ids(store)
    appt = book(client, member, "2026-11-24T07:00:00-06:00")
    assert cancel(client, member, appt["id"]).status_code == 204
    again = book(client, member, "2026-11-24T07:00:00-06:00")
    assert again["id"] == "appt-0002"
    assert again["confirmation"] == "conf-lab-lincoln-202611241300"
    assert listed(client, member) == ["appt-0002"]


def test_a_member_cannot_cancel_another_members_visit(client: TestClient, store: Store) -> None:
    owner, intruder = ids(store)
    appt = book(client, owner, "2026-11-24T07:00:00-06:00")
    # Through the intruder's own path, and through the owner's path with the intruder's header.
    assert cancel(client, intruder, appt["id"]).json() == {"detail": "visit not found"}
    assert cancel(client, owner, appt["id"], as_member=intruder).status_code == 404
    assert listed(client, owner) == ["appt-0001"]


def test_partner_down_keeps_the_visit_booked(client: TestClient, store: Store, partner: FakeLabPartner) -> None:
    member, _ = ids(store)
    appt = book(client, member, "2026-11-24T07:00:00-06:00")
    partner.fail_next = "timeout"
    resp = cancel(client, member, appt["id"])
    assert resp.status_code == 503 and resp.headers["retry-after"] == "5"
    assert resp.json() == {"detail": "lab partner unavailable (timeout)"}
    assert listed(client, member) == ["appt-0001"]
    assert partner.holder_of("lab-lincoln", datetime(2026, 11, 24, 13, 0, tzinfo=timezone.utc)) == member
    assert cancel(client, member, appt["id"]).status_code == 204


def test_a_visit_that_has_started_cannot_be_cancelled(store: Store, partner: FakeLabPartner) -> None:
    member, _ = ids(store)
    early = TestClient(create_app(store, faults=frozenset(), partner=partner))
    appt = book(early, member, "2026-11-24T07:00:00-06:00")
    scheduler = early.app.state.scheduler  # type: ignore[attr-defined]
    scheduler.now = datetime(2026, 11, 24, 13, 0, tzinfo=timezone.utc)  # 7:00 AM in Lincoln, the visit's start
    resp = cancel(early, member, appt["id"])
    assert resp.status_code == 400 and resp.json() == {"detail": "the visit has already started"}
    assert listed(early, member) == ["appt-0001"]


def test_an_unknown_or_malformed_id_is_refused(client: TestClient, store: Store) -> None:
    member, _ = ids(store)
    assert cancel(client, member, "appt-9999").status_code == 404
    assert cancel(client, member, "appt_1").status_code == 422


def test_a_visit_the_partner_never_held_is_cancelled_without_asking_it(store: Store) -> None:
    """With stale_slot planted the booking has no confirmation; the cancel must not release anyone's slot."""
    partner = FakeLabPartner(seed=1)
    client = TestClient(create_app(store, faults=frozenset({"stale_slot"}), partner=partner))
    member, _ = ids(store)
    open_times(client, member)
    appt = book(client, member, "2026-11-24T07:00:00-06:00")
    assert appt["confirmation"] is None
    partner.take("lab-lincoln", datetime(2026, 11, 24, 13, 0, tzinfo=timezone.utc))
    calls = partner.calls
    assert cancel(client, member, appt["id"]).status_code == 204
    assert partner.calls == calls
    assert partner.holder_of("lab-lincoln", datetime(2026, 11, 24, 13, 0, tzinfo=timezone.utc)) == "other-patient"


CANCELLED_KEY = "this Idempotency-Key belongs to a visit that was cancelled; book again with a new key"


def keyed(client: TestClient, member: str, start: str, key: str) -> httpx2.Response:
    return client.post(f"/members/{member}/appointments", json={"lab_id": "lab-lincoln", "start": start},
                       headers={**headers(member), "Idempotency-Key": key})


def test_a_retry_with_the_key_of_a_cancelled_visit_books_nothing(client: TestClient, store: Store, partner: FakeLabPartner) -> None:
    """A books with a key, A cancels, B books the slot, A retries the first request with the same key."""
    a, b = ids(store)
    slot = "2026-11-24T07:00:00-06:00"
    first = keyed(client, a, slot, "key-0001")
    assert first.status_code == 201 and first.json()["id"] == "appt-0001"
    assert cancel(client, a, "appt-0001").status_code == 204
    assert book(client, b, slot)["id"] == "appt-0002"

    retry = keyed(client, a, slot, "key-0001")
    assert retry.status_code == 409, retry.text
    assert retry.json() == {"detail": CANCELLED_KEY}
    assert "idempotent-replayed" not in retry.headers
    assert listed(client, a) == []
    assert listed(client, b) == ["appt-0002"]
    assert partner.holder_of("lab-lincoln", datetime(2026, 11, 24, 13, 0, tzinfo=timezone.utc)) == b
    # Nothing was booked: the next booking gets the next id, appt-0003.
    assert book(client, a, "2026-11-24T07:10:00-06:00")["id"] == "appt-0003"


def test_a_retry_with_the_key_of_a_cancelled_visit_does_not_rebook_a_free_slot(client: TestClient, store: Store, partner: FakeLabPartner) -> None:
    a, _ = ids(store)
    slot = "2026-11-24T07:00:00-06:00"
    assert keyed(client, a, slot, "key-0001").status_code == 201
    assert cancel(client, a, "appt-0001").status_code == 204
    calls = partner.calls
    retry = keyed(client, a, slot, "key-0001")
    assert retry.status_code == 409 and retry.json() == {"detail": CANCELLED_KEY}
    assert partner.calls == calls
    assert listed(client, a) == []
    assert partner.holder_of("lab-lincoln", datetime(2026, 11, 24, 13, 0, tzinfo=timezone.utc)) is None
    # A new key books the slot again.
    again = keyed(client, a, slot, "key-0002")
    assert again.status_code == 201 and again.json()["id"] == "appt-0002"


def test_the_schema_documents_the_cancel_route(client: TestClient) -> None:
    spec = client.get("/openapi.json").json()
    route = spec["paths"]["/members/{member_id}/appointments/{appointment_id}"]
    assert set(route) == {"delete"}
    assert {"204", "400", "404", "422", "500", "503"} <= set(route["delete"]["responses"])


def test_the_schema_describes_the_cancel_routes_404_and_400(client: TestClient) -> None:
    """A client reads these two descriptions to tell "gone or not yours" from "too late to cancel"."""
    responses = client.get("/openapi.json").json()["paths"]["/members/{member_id}/appointments/{appointment_id}"]["delete"]["responses"]
    assert responses["404"]["description"] == "Member or visit not found, not yours, or already cancelled"
    assert responses["400"]["description"] == "The visit has already started"


def test_the_schema_bounds_the_appointment_id_at_1_to_64_characters(client: TestClient) -> None:
    route = client.get("/openapi.json").json()["paths"]["/members/{member_id}/appointments/{appointment_id}"]["delete"]
    schema = next(p for p in route["parameters"] if p["name"] == "appointment_id")["schema"]
    assert (schema["minLength"], schema["maxLength"]) == (1, 64)


def test_an_appointment_id_of_1_or_64_characters_is_looked_up_and_65_is_refused(client: TestClient, store: Store) -> None:
    """At each bound the id passes validation and is simply not found; one character past the top it is a 422.
    One character under the bottom is an empty path segment, which routes nowhere, so the schema test above covers it."""
    member, _ = ids(store)
    assert cancel(client, member, "a").json() == {"detail": "visit not found"}
    assert cancel(client, member, "a" * 64).json() == {"detail": "visit not found"}
    assert cancel(client, member, "a" * 65).status_code == 422


def test_the_schema_documents_the_409_for_a_cancelled_visits_key(client: TestClient) -> None:
    book_route = client.get("/openapi.json").json()["paths"]["/members/{member_id}/appointments"]["post"]
    assert "cancelled" in book_route["responses"]["409"]["description"]
    key = next(p for p in book_route["parameters"] if p["name"] == "idempotency-key")
    assert "409" in key["description"]


def test_release_leaves_a_slot_held_by_someone_else() -> None:
    """FakeLabPartner.release frees only the caller's own hold; another holder keeps the slot."""
    partner = FakeLabPartner(seed=1)
    slot = datetime(2026, 11, 24, 13, 0, tzinfo=timezone.utc)
    partner.take("lab-lincoln", slot, holder="member-b")
    partner.release("lab-lincoln", slot, "member-a")
    assert partner.holder_of("lab-lincoln", slot) == "member-b"
    partner.release("lab-lincoln", slot, "member-b")
    assert partner.holder_of("lab-lincoln", slot) is None
