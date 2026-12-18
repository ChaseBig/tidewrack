"""Booking-state and stale-response bugs found by hand on 2026-11-22.

Before the fixes: a Lincoln slot chosen before switching the lab to Phoenix was booked at
Phoenix an hour earlier; a slot chosen before changing the date was booked on the old date;
and a slow response for the previous member overwrote the page for the member now selected.
"""

from playwright.sync_api import Page, expect

from tests.e2e.test_explored import _member_id, _open


def _choose_first_slot(page: Page) -> None:
    page.get_by_role("button", name="Find times").click()
    first = page.get_by_test_id("slot").first
    first.click()
    expect(first).to_have_attribute("aria-pressed", "true")
    expect(page.get_by_role("button", name="Confirm visit")).to_be_enabled()


def test_changing_the_lab_drops_the_chosen_slot(page: Page, base_url: str) -> None:
    _open(page, base_url, "awaiting", date="2026-11-12")
    _choose_first_slot(page)
    page.get_by_role("combobox", name="Lab").select_option(label="Partner Lab, Phoenix AZ")
    # Never click Confirm here: before the fix it booked the Lincoln time at Phoenix.
    expect(page.get_by_role("button", name="Confirm visit")).to_be_disabled()
    expect(page.get_by_test_id("slot")).to_have_count(0)


def test_changing_the_date_drops_the_chosen_slot(page: Page, base_url: str) -> None:
    _open(page, base_url, "awaiting", date="2026-11-13")
    _choose_first_slot(page)
    page.get_by_label("Date").fill("2026-11-16")
    expect(page.get_by_role("button", name="Confirm visit")).to_be_disabled()
    expect(page.get_by_test_id("slot")).to_have_count(0)


def test_slow_response_for_the_previous_member_is_dropped(page: Page, base_url: str) -> None:
    slow = _member_id("blocked")
    # Every request for the blocked member answers 1.5 s late.
    page.add_init_script(
        "const f = window.fetch; window.fetch = (u, o) => String(u).includes('%s')"
        " ? new Promise(r => setTimeout(() => r(f(u, o)), 1500)) : f(u, o);" % slow
    )
    awaiting = _open(page, base_url, "awaiting")
    picker = page.get_by_role("combobox", name="Synthetic member")
    picker.select_option(label="blocked")
    picker.select_option(label="awaiting")
    page.wait_for_timeout(2500)  # let the blocked member's late responses land
    expect(page.locator("body")).to_have_attribute("data-loaded", awaiting)
    expect(page.get_by_test_id("plan-status")).to_have_text("Waiting for clinician review.")
    expect(page.get_by_test_id("plan-reason")).to_have_text("A clinician is reviewing your results.")
