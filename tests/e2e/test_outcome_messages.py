"""A new confirm or cancel clears the last outcome while it is in flight.

Before the fix the page kept "Cancelled the visit on ..." or "Booked for ..." from the previous
request while the next one was out, so for as long as the lab took to answer the member read an
outcome that was not this request's. The lab partner is made to wait 3 s; the message must be
empty within 1 s of the click, long before the answer.

Uses the member "reviewed" on 2026-12-01, as tests/e2e/test_cancel_visit.py does.
"""

from __future__ import annotations

import httpx2
from playwright.sync_api import Page, expect

from tests.e2e.members import member_id, open_member

DAY = "2026-12-01"
LAB_WAIT_S = 3
IN_FLIGHT_MS = 1000


def _as_member(base_url: str, mid: str) -> httpx2.Client:
    return httpx2.Client(base_url=base_url, timeout=10, headers={"X-Member-Id": mid})


def _clear_day(client: httpx2.Client, mid: str) -> None:
    for appt in client.get(f"/members/{mid}/appointments").json():
        if appt["start"].startswith(DAY):
            client.delete(f"/members/{mid}/appointments/{appt['id']}").raise_for_status()


def _slow_lab(page: Page, base_url: str) -> None:
    assert page.request.post(f"{base_url}/_test/partner/delay-next", data={"seconds": LAB_WAIT_S}).status == 204


def test_a_new_cancel_clears_the_last_cancel_outcome_while_it_is_out(page: Page, base_url: str) -> None:
    mid = member_id("reviewed")
    with _as_member(base_url, mid) as client:
        _clear_day(client, mid)
        first, second = client.get(f"/members/{mid}/slots", params={"lab_id": "lab-lincoln", "date": DAY}).json()["slots"][:2]
        labels = [client.post(f"/members/{mid}/appointments", json={"lab_id": "lab-lincoln", "start": slot["start"]}).json()["label"]
                  for slot in (first, second)]
    open_member(page, base_url, "reviewed")
    texts = [f"{DAY} at {label}, Partner Lab, Lincoln NE" for label in labels]
    message = page.get_by_test_id("visits-msg")
    page.get_by_role("button", name=f"Cancel visit on {texts[0]}").click()
    expect(message).to_have_text(f"Cancelled the visit on {texts[0]}.")
    _slow_lab(page, base_url)
    page.get_by_role("button", name=f"Cancel visit on {texts[1]}").click()
    expect(message).to_have_text("", timeout=IN_FLIGHT_MS)
    expect(message).to_have_text(f"Cancelled the visit on {texts[1]}.", timeout=(LAB_WAIT_S + 7) * 1000)


def test_a_new_booking_clears_the_last_booking_outcome_while_it_is_out(page: Page, base_url: str) -> None:
    mid = member_id("reviewed")
    with _as_member(base_url, mid) as client:
        _clear_day(client, mid)
    open_member(page, base_url, "reviewed", DAY)
    message = page.get_by_test_id("booking-msg")
    page.get_by_role("button", name="Find times").click()
    page.get_by_test_id("slot").first.click()
    page.get_by_role("button", name="Confirm visit").click()
    expect(message).to_contain_text("Booked for ")
    expect(page.get_by_test_id("booking-detail")).to_contain_text(f"Visit on {DAY} at Partner Lab, Lincoln NE")
    page.get_by_test_id("slot").nth(1).click()
    _slow_lab(page, base_url)
    page.get_by_role("button", name="Confirm visit").click()
    expect(message).to_have_text("", timeout=IN_FLIGHT_MS)
    expect(page.get_by_test_id("booking-detail")).to_have_text("", timeout=IN_FLIGHT_MS)
    expect(message).to_contain_text("Booked for ", timeout=(LAB_WAIT_S + 7) * 1000)
