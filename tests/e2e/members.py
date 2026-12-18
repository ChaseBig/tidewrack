"""The seeded members as the browser tests find them: an id by label, the member page opened and loaded, and days freed."""

from __future__ import annotations

import httpx2
from playwright.sync_api import Page, expect

from app.store import members_by_label, seeded_store


def member_ids() -> dict[str, str]:
    """Member id by label. The server seeds the same store, so the ids match."""
    return members_by_label(seeded_store())


def member_id(label: str) -> str:
    ids = member_ids()
    if label not in ids:
        raise AssertionError(f"no seeded member labelled {label!r}")
    return ids[label]


def open_member(page: Page, base_url: str, label: str, day: str = "") -> str:
    """Open the page for the member with `label`, with `day` in the date picker if given, and wait until it has loaded. Returns the id."""
    mid = member_id(label)
    page.goto(f"{base_url}/?member={mid}" + (f"&date={day}" if day else ""))
    expect(page.locator("body")).to_have_attribute("data-loaded", mid)
    return mid


def cancel_visits_on(base_url: str, member_ids: list[str], days: tuple[str, ...]) -> None:
    """Cancel every visit the members hold on `days`, so a test that books on them starts from none."""
    with httpx2.Client(base_url=base_url, timeout=10) as client:
        for member in member_ids:
            headers = {"X-Member-Id": member}
            for visit in client.get(f"/members/{member}/appointments", headers=headers).json():
                if visit["start"][:10] in days:
                    gone = client.delete(f"/members/{member}/appointments/{visit['id']}", headers=headers)
                    assert gone.status_code == 204, gone.text
