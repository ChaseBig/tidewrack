"""The Drawn column shows the day the lab recorded, whatever time zone the reader is in.

A page that built a Date from the feed's timestamp and printed it in the browser's zone
passed every test here while the suite ran in one zone with every draw at 14:05 UTC. The
two members below were drawn at 00:10 and 23:50 UTC, and each test opens its own browser
context in a named zone, so that page now shows 2026-07-14 or 2026-07-16 somewhere.
"""

from __future__ import annotations

from typing import Iterator

import pytest
from playwright.sync_api import Browser, Page, expect

# Every seeded member was drawn on this UTC day (app/store.py). Typed here, not read from the API.
DRAWN = "2026-07-15"
# UTC+14, UTC-11 and the zone most of this repo's commits were made in.
ZONES = ["Pacific/Kiritimati", "Pacific/Pago_Pago", "America/Chicago"]
MEMBERS = ["drawn_after_midnight", "drawn_before_midnight", "reviewed"]


@pytest.fixture
def page_in_zone(browser: Browser, request: pytest.FixtureRequest) -> Iterator[Page]:
    context = browser.new_context(timezone_id=request.param)
    try:
        page = context.new_page()
        assert page.evaluate("Intl.DateTimeFormat().resolvedOptions().timeZone") == request.param
        yield page
    finally:
        context.close()


@pytest.mark.parametrize("page_in_zone", ZONES, indirect=True)
@pytest.mark.parametrize("label", MEMBERS)
def test_drawn_shows_the_labs_day_in_any_reader_time_zone(page_in_zone: Page, base_url: str, label: str) -> None:
    page = page_in_zone
    members = {m["label"]: m["id"] for m in page.request.get(f"{base_url}/demo/members").json()}
    member_id = members[label]
    page.goto(f"{base_url}/?member={member_id}")
    expect(page.locator("body")).to_have_attribute("data-loaded", member_id)
    rows = page.get_by_test_id("result-row")
    count = rows.count()
    assert count > 0, "the member has no result rows to read a date from"
    shown = {rows.nth(i).locator("td").nth(4).inner_text() for i in range(count)}
    assert shown == {DRAWN}
