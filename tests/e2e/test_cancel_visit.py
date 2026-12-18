"""The Cancel button on a booked visit: what the member sees when it works, and when the lab does not answer.

Uses the member "reviewed" on 2026-12-01, a day no other browser test books.
"""

from __future__ import annotations

import httpx2
from playwright.sync_api import Page, expect

from tests.e2e.members import member_id, open_member

DAY = "2026-12-01"


def _book_first(base_url: str, mid: str) -> str:
    headers = {"X-Member-Id": mid}
    with httpx2.Client(base_url=base_url, timeout=10) as client:
        for appt in client.get(f"/members/{mid}/appointments", headers=headers).json():
            if appt["start"].startswith(DAY):
                client.delete(f"/members/{mid}/appointments/{appt['id']}", headers=headers).raise_for_status()
        start = client.get(f"/members/{mid}/slots", params={"lab_id": "lab-lincoln", "date": DAY}, headers=headers).json()["slots"][0]["start"]
        booked = client.post(f"/members/{mid}/appointments", json={"lab_id": "lab-lincoln", "start": start}, headers=headers)
        booked.raise_for_status()
        label: str = booked.json()["label"]
        return label


def test_cancel_removes_the_visit_and_says_so(page: Page, base_url: str) -> None:
    label = _book_first(base_url, member_id("reviewed"))
    open_member(page, base_url, "reviewed")
    text = f"{DAY} at {label}, Partner Lab, Lincoln NE"
    visit = page.get_by_test_id("visit").filter(has_text=text)
    expect(visit).to_have_count(1)
    visit.get_by_role("button", name=f"Cancel visit on {text}").click()
    expect(page.get_by_test_id("visits-msg")).to_have_text(f"Cancelled the visit on {text}.")
    expect(page.get_by_test_id("visit").filter(has_text=text)).to_have_count(0)


def test_a_cancel_the_lab_does_not_answer_leaves_the_visit_booked(page: Page, base_url: str) -> None:
    label = _book_first(base_url, member_id("reviewed"))
    open_member(page, base_url, "reviewed")
    text = f"{DAY} at {label}, Partner Lab, Lincoln NE"
    armed = page.request.post(f"{base_url}/_test/partner/fail-next", data={"kind": "timeout"})
    assert armed.status == 204
    page.get_by_role("button", name=f"Cancel visit on {text}").click()
    expect(page.get_by_test_id("visits-msg")).to_have_text("The lab is not responding, so the visit is still booked. Try again in a moment.")
    expect(page.get_by_test_id("visit").filter(has_text=text)).to_have_count(1)
