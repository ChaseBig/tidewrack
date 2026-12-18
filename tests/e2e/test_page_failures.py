"""Failed, slow and repeated requests, found in an exploratory session on 2026-11-27.

Before the fixes: when a request for the newly chosen member failed or hung, that section kept
showing the previous member's results, plan, summary or device data under the new name; a slot
list that arrived after the lab or date changed was shown for, and booked at, the new choice;
and a double click on Confirm sent two bookings and reported the second one's refusal.
"""

from __future__ import annotations

import re

from playwright.sync_api import Page, Request, Route, expect

from app.store import seeded_store
from tests.e2e.test_explored import _member_id, _open

DELAY_SLOTS = (
    "const f = window.fetch; window.fetch = (u, o) => String(u).includes('/slots?')"
    " ? new Promise(r => setTimeout(() => r(f(u, o)), 1500)) : f(u, o);"
)


def _switch(page: Page, label: str) -> None:
    page.get_by_role("combobox", name="Synthetic member").select_option(label=label)


def test_failed_loads_never_leave_the_previous_members_data(page: Page, base_url: str) -> None:
    _open(page, base_url, "blocked")
    expect(page.get_by_test_id("result-row").first).to_be_visible()
    reviewed = _member_id("reviewed")
    page.route(f"**/members/{reviewed}/results", lambda route: route.abort())
    page.route(f"**/members/{reviewed}/action-plan", lambda route: route.fulfill(status=500, json={"detail": "boom"}))
    page.route(f"**/members/{reviewed}/ai-summary", lambda route: route.abort())
    page.route(f"**/members/{reviewed}/wearables/*", lambda route: route.fulfill(status=500, json={"detail": "boom"}))
    _switch(page, "reviewed")
    expect(page.locator("body")).to_have_attribute("data-loaded", reviewed)
    expect(page.get_by_test_id("result-row")).to_have_count(0)
    expect(page.get_by_test_id("results-msg")).to_have_text("Results could not load. Try again later.")
    expect(page.get_by_test_id("plan-status")).to_have_text("Plan unavailable. Try again later.")
    expect(page.get_by_test_id("plan-reason")).to_have_text("")
    expect(page.get_by_test_id("ai-summary")).to_have_text("Summary unavailable. Try again later.")
    expect(page.locator(".tile")).to_have_count(0)
    expect(page.get_by_test_id("wear-msg")).to_have_text("Some device data could not load (3 of 3). Try again later.")


def test_a_hanging_load_shows_loading_and_never_the_previous_member(page: Page, base_url: str) -> None:
    _open(page, base_url, "blocked")
    expect(page.get_by_test_id("result-row").first).to_be_visible()
    reviewed = _member_id("reviewed")
    held: list[Route] = []
    page.route(f"**/members/{reviewed}/results", lambda route: held.append(route))  # never answered
    _switch(page, "reviewed")
    expect(page.get_by_test_id("result-row")).to_have_count(0)
    expect(page.get_by_test_id("results-msg")).to_have_text("Loading…")
    expect(page.locator("#results-section")).to_have_attribute("aria-busy", "true")
    page.wait_for_timeout(1000)
    expect(page.get_by_test_id("result-row")).to_have_count(0)


def test_a_204_plan_is_shown_as_unavailable_not_guessed(page: Page, base_url: str) -> None:
    reviewed = _member_id("reviewed")
    page.route(f"**/members/{reviewed}/action-plan", lambda route: route.fulfill(status=204, body=""))
    _open(page, base_url, "reviewed")
    expect(page.get_by_test_id("plan-status")).to_have_text("Plan unavailable. Try again later.")


def test_changing_the_date_while_times_load_drops_the_late_list(page: Page, base_url: str) -> None:
    page.add_init_script(DELAY_SLOTS)
    _open(page, base_url, "awaiting", date="2026-11-17")
    page.get_by_role("button", name="Find times").click()
    page.get_by_label("Date").fill("2026-11-18")
    page.wait_for_timeout(2500)  # let the list for 11-17 arrive
    expect(page.get_by_test_id("slot")).to_have_count(0)
    expect(page.get_by_role("button", name="Confirm visit")).to_be_disabled()
    expect(page.get_by_test_id("slots-for")).to_have_text("")


def test_changing_the_lab_while_times_load_drops_the_late_list(page: Page, base_url: str) -> None:
    page.add_init_script(DELAY_SLOTS)
    _open(page, base_url, "awaiting", date="2026-11-17")
    page.get_by_role("button", name="Find times").click()
    page.get_by_role("combobox", name="Lab").select_option(label="Partner Lab, Phoenix AZ")
    page.wait_for_timeout(2500)  # let the Lincoln list arrive
    expect(page.get_by_test_id("slot")).to_have_count(0)
    expect(page.get_by_role("button", name="Confirm visit")).to_be_disabled()


def test_the_slot_list_and_the_confirmation_name_the_date_lab_and_zone(page: Page, base_url: str) -> None:
    _open(page, base_url, "awaiting", date="2026-11-23")
    page.get_by_role("combobox", name="Lab").select_option(label="Partner Lab, Phoenix AZ")
    page.get_by_role("button", name="Find times").click()
    expect(page.get_by_test_id("slots-for")).to_have_text("Open times on 2026-11-23 at Partner Lab, Phoenix AZ, times in America/Phoenix")
    page.get_by_test_id("slot").first.click()
    page.get_by_role("button", name="Confirm visit").click()
    expect(page.get_by_test_id("booking-msg")).to_have_text(re.compile(r"^Booked for \d{1,2}:\d{2} [AP]M\. Confirmation conf-"))
    expect(page.get_by_test_id("booking-detail")).to_have_text("Visit on 2026-11-23 at Partner Lab, Phoenix AZ, times in America/Phoenix.")
    # Keyboard and screen-reader users land on the outcome, not on the page body.
    expect(page.get_by_test_id("booking-msg")).to_be_focused()


def test_a_double_click_on_confirm_books_once_and_says_booked(page: Page, base_url: str) -> None:
    _open(page, base_url, "reviewed", date="2026-11-24")
    posts: list[Request] = []
    page.on("request", lambda r: posts.append(r) if r.method == "POST" and "/appointments" in r.url else None)
    page.get_by_role("button", name="Find times").click()
    page.get_by_test_id("slot").first.click()
    page.get_by_role("button", name="Confirm visit").dblclick()
    expect(page.get_by_test_id("booking-msg")).to_have_text(re.compile(r"^Booked for "))
    page.wait_for_timeout(500)
    assert len(posts) == 1, [p.url for p in posts]


def test_a_booking_lost_in_transit_tells_the_member_to_check(page: Page, base_url: str) -> None:
    mid = _open(page, base_url, "blocked", date="2026-11-25")
    page.route(f"**/members/{mid}/appointments", lambda route: route.abort() if route.request.method == "POST" else route.continue_())
    page.get_by_role("button", name="Find times").click()
    page.get_by_test_id("slot").first.click()
    page.get_by_role("button", name="Confirm visit").click()
    expect(page.get_by_test_id("booking-msg")).to_have_text(
        "Can't reach the server, so this visit may or may not be booked. Check Your booked visits below before trying again."
    )


def test_results_show_the_draw_date_from_the_api(page: Page, base_url: str) -> None:
    mid = _open(page, base_url, "reviewed")
    api_rows = page.request.get(f"{base_url}/members/{mid}/results", headers={"X-Member-Id": mid}).json()
    assert api_rows
    for row in api_rows[:20]:
        cells = page.locator(f'tr[data-result="{row["id"]}"]').get_by_role("cell")
        expect(cells.nth(4)).to_have_text(row["date_of_service"][:10])


def test_an_unknown_member_link_says_so_and_shows_the_first_member(page: Page, base_url: str) -> None:
    first = sorted(seeded_store().ids())
    page.goto(f"{base_url}/?member=not-a-member&date=2026-13-45")
    expect(page.get_by_test_id("page-msg")).to_have_text("That member link is not valid, so the first member is shown.")
    loaded = page.locator("body")
    expect(loaded).to_have_attribute("data-loaded", re.compile(r".+"))
    assert loaded.get_attribute("data-loaded") in first
    expect(page.get_by_label("Date")).to_have_value("")
