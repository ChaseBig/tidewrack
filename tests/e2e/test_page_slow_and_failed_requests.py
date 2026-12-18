"""Page behavior under slow, failed and out-of-order requests, found in an exploratory session.

Before the fixes: switching A, B, then back to A while /results was slow showed A's rows twice;
a failed /labs or /demo/members left the page blank with no message; the page never listed
booked visits although its network-failure message said to reload and check; the results
table could not be scrolled from the keyboard at 320 px; a date from another lab's window sat
in the field with no hint; the slot list was not announced; a 200 with no slots field threw;
and the URL kept the first member after a switch.
"""

from __future__ import annotations

import json

from axe_playwright_python.sync_playwright import Axe
from playwright.sync_api import Page, Route, expect

from app.store import seeded_store
from tests.e2e.test_explored import _member_id, _open

DELAY_RESULTS = (
    "const f = window.fetch; window.fetch = (u, o) => String(u).endsWith('/results')"
    " ? new Promise(r => setTimeout(() => r(f(u, o)), 1200)) : f(u, o);"
)


DELAY_BOOKING = (
    "const g = window.fetch; window.fetch = (u, o) => (o && o.method === 'POST' && String(u).includes('/appointments'))"
    " ? new Promise(r => setTimeout(() => r(g(u, o)), 800)) : g(u, o);"
)


def _visible_count(label: str) -> int:
    store = seeded_store()
    record = next(store.get(i) for i in store.ids() if store.get(i).label == label)  # type: ignore[union-attr]
    assert record is not None
    return len(record.results) - len(record.hidden_result_ids)


def _switch(page: Page, label: str) -> None:
    page.get_by_role("combobox", name="Synthetic member").select_option(label=label)


def test_switching_away_and_back_during_a_slow_load_shows_each_result_once(page: Page, base_url: str) -> None:
    page.add_init_script(DELAY_RESULTS)
    reviewed = _member_id("reviewed")
    page.goto(f"{base_url}/?member={reviewed}")
    expect(page.get_by_role("combobox", name="Synthetic member")).to_have_value(reviewed)
    _switch(page, "blocked")
    _switch(page, "reviewed")
    expect(page.locator("body")).to_have_attribute("data-loaded", reviewed)
    expect(page.get_by_test_id("result-row")).to_have_count(_visible_count("reviewed"))
    page.wait_for_timeout(1500)  # the first load's late answer arrives here and must be dropped
    expect(page.get_by_test_id("result-row")).to_have_count(_visible_count("reviewed"))


def test_a_failed_lab_list_still_loads_the_member_and_says_booking_is_off(page: Page, base_url: str) -> None:
    page.route("**/labs", lambda route: route.fulfill(status=500, json={"detail": "internal error"}))
    reviewed = _open(page, base_url, "reviewed")
    expect(page.get_by_test_id("result-row")).to_have_count(_visible_count("reviewed"))
    expect(page.get_by_role("button", name="Find times")).to_be_disabled()
    expect(page.get_by_test_id("booking-msg")).to_have_text("Labs could not load, so booking is off. Reload to try again.")
    _switch(page, "blocked")
    expect(page.get_by_test_id("booking-msg")).to_have_text("Labs could not load, so booking is off. Reload to try again.")
    assert reviewed


def test_an_empty_lab_list_says_no_labs(page: Page, base_url: str) -> None:
    page.route("**/labs", lambda route: route.fulfill(status=200, json=[]))
    _open(page, base_url, "reviewed")
    expect(page.get_by_role("button", name="Find times")).to_be_disabled()
    expect(page.get_by_test_id("booking-msg")).to_have_text("No labs are available to book right now.")


def test_a_failed_member_list_shows_a_message(page: Page, base_url: str) -> None:
    page.route("**/demo/members", lambda route: route.fulfill(status=500, json={"detail": "internal error"}))
    page.goto(f"{base_url}/")
    expect(page.get_by_test_id("page-msg")).to_have_text("The page could not load. Reload to try again.")


def test_a_booked_visit_is_listed_and_survives_a_switch_mid_booking(page: Page, base_url: str) -> None:
    _open(page, base_url, "awaiting", date="2026-12-07")
    page.get_by_role("button", name="Find times").click()
    slot = page.get_by_test_id("slot").last
    label = slot.inner_text()
    slot.click()
    page.get_by_role("button", name="Confirm visit").click()
    expect(page.get_by_test_id("booking-msg")).to_contain_text(f"Booked for {label}")
    expect(page.get_by_test_id("visit").filter(has_text=f"2026-12-07 at {label}")).to_have_count(1)

    # A booking that finishes after the member switched shows in that member's list on return.
    page.add_init_script(DELAY_BOOKING)
    _open(page, base_url, "awaiting", date="2026-12-08")
    page.get_by_role("button", name="Find times").click()
    slot = page.get_by_test_id("slot").last
    label2 = slot.inner_text()
    slot.click()
    page.get_by_role("button", name="Confirm visit").click()
    _switch(page, "blocked")
    expect(page.locator("body")).to_have_attribute("data-loaded", _member_id("blocked"))
    page.wait_for_timeout(1200)
    _switch(page, "awaiting")
    expect(page.locator("body")).to_have_attribute("data-loaded", _member_id("awaiting"))
    expect(page.get_by_test_id("visit").filter(has_text=f"2026-12-08 at {label2}")).to_have_count(1)


def test_the_network_failure_message_points_at_the_visit_list(page: Page, base_url: str) -> None:
    _open(page, base_url, "blocked", date="2026-12-09")
    page.get_by_role("button", name="Find times").click()
    page.get_by_test_id("slot").first.click()
    page.route("**/appointments", lambda route: route.abort() if route.request.method == "POST" else route.continue_())
    page.get_by_role("button", name="Confirm visit").click()
    expect(page.get_by_test_id("booking-msg")).to_contain_text("Check Your booked visits below")
    expect(page.get_by_role("heading", name="Your booked visits")).to_be_visible()


def test_the_results_table_scrolls_from_the_keyboard_at_320_px(page: Page, base_url: str) -> None:
    page.set_viewport_size({"width": 320, "height": 800})
    _open(page, base_url, "reviewed")
    region = page.locator(".table-wrap")
    assert region.get_attribute("tabindex") == "0"
    assert region.evaluate("e => e.scrollWidth > e.clientWidth"), "the table fits, so there is nothing to scroll"
    region.focus()
    expect(region).to_be_focused()
    # Arrow-key scrolling can be smooth, so wait for it rather than reading scrollLeft once.
    for _ in range(4):
        page.keyboard.press("ArrowRight")
    page.wait_for_function("e => e.scrollLeft > 0", arg=region.element_handle(), timeout=5000)
    violations = Axe().run(page).response["violations"]
    serious = [v["id"] for v in violations if v["impact"] in ("serious", "critical")]
    assert serious == []


def test_a_date_outside_the_new_labs_window_is_flagged_on_lab_change(page: Page, base_url: str) -> None:
    def labs(route: Route) -> None:
        body = route.fetch().json()
        body[-1] = {**body[-1], "first_bookable": "2026-11-20", "last_bookable": "2026-11-25"}
        route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

    page.route("**/labs", labs)
    _open(page, base_url, "reviewed", date="2026-12-01")
    last = page.locator("#lab option").last
    page.locator("#lab").select_option(last.get_attribute("value"))
    expect(page.get_by_test_id("booking-msg")).to_contain_text("books 2026-11-20 to 2026-11-25")


def test_the_slot_heading_is_a_live_region(page: Page, base_url: str) -> None:
    _open(page, base_url, "reviewed")
    expect(page.get_by_test_id("slots-for")).to_have_attribute("aria-live", "polite")


def test_a_200_with_no_slots_field_is_a_plain_failure(page: Page, base_url: str) -> None:
    page.route("**/slots?*", lambda route: route.fulfill(status=200, json={"lab_id": "x"}))
    _open(page, base_url, "reviewed", date="2026-11-12")
    page.get_by_role("button", name="Find times").click()
    expect(page.get_by_test_id("booking-msg")).to_have_text("Can't show times.")
    expect(page.get_by_test_id("slots-for")).to_have_text("")


def test_switching_member_updates_the_link(page: Page, base_url: str) -> None:
    _open(page, base_url, "reviewed")
    _switch(page, "blocked")
    expect(page.locator("body")).to_have_attribute("data-loaded", _member_id("blocked"))
    assert f"member={_member_id('blocked')}" in page.url
    page.reload()
    expect(page.locator("body")).to_have_attribute("data-loaded", _member_id("blocked"))


WINDOWS = {"lab-lincoln": ("2026-11-11", "2026-12-11"), "lab-omaha": ("2026-11-12", "2026-12-12"), "lab-phoenix": ("2026-11-10", "2026-12-10")}


def _distinct_windows(route: Route) -> None:
    body = route.fetch().json()
    for lab in body:
        lab["first_bookable"], lab["last_bookable"] = WINDOWS[lab["id"]]
    route.fulfill(status=200, content_type="application/json", body=json.dumps(body))


def test_the_date_picker_follows_each_labs_own_window(page: Page, base_url: str) -> None:
    # With every lab on the same window, a picker that always used the first
    # lab, or never reapplied the window on a lab change, passed.
    page.route("**/labs", _distinct_windows)
    _open(page, base_url, "reviewed")
    day, picker = page.locator("#day"), page.locator("#lab")
    for lab_id in ("lab-phoenix", "lab-omaha", "lab-lincoln", "lab-phoenix"):
        picker.select_option(lab_id)
        first, last = WINDOWS[lab_id]
        expect(day).to_have_attribute("min", first)
        expect(day).to_have_attribute("max", last)


def test_a_booking_uses_the_listed_lab_and_date_even_if_the_controls_change_silently(page: Page, base_url: str) -> None:
    # A page that read lab and date from the controls at confirm time passed.
    _open(page, base_url, "blocked", date="2026-12-10")
    page.get_by_role("button", name="Find times").click()
    slot = page.get_by_test_id("slot").first
    start = slot.get_attribute("data-start")
    # Change the controls without the events a member's input fires, before and after picking.
    silent = "() => { document.getElementById('day').value = '2026-12-11'; document.getElementById('lab').selectedIndex = 2; }"
    page.evaluate(silent)
    slot.click()
    page.evaluate(silent)
    with page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/appointments")) as posted:
        page.get_by_role("button", name="Confirm visit").click()
    body = json.loads(posted.value.post_data or "{}")
    assert body == {"lab_id": "lab-lincoln", "start": start}
    expect(page.get_by_test_id("booking-detail")).to_contain_text("2026-12-10 at Partner Lab, Lincoln NE")


def test_a_late_summary_for_the_previous_member_never_shows(page: Page, base_url: str) -> None:
    # A summary for member A that arrived after the switch to B was drawn.
    held: list[Route] = []
    reviewed, blocked = _member_id("reviewed"), _member_id("blocked")
    _open(page, base_url, "awaiting")
    page.route(f"**/members/{reviewed}/ai-summary", lambda route: held.append(route))
    _switch(page, "reviewed")
    for _ in range(50):
        if held:
            break
        page.wait_for_timeout(100)
    assert held, "the summary request for reviewed was not made"
    _switch(page, "blocked")
    expect(page.locator("body")).to_have_attribute("data-loaded", blocked)
    shown = page.get_by_test_id("ai-summary").inner_text()
    held[0].continue_()
    page.wait_for_timeout(800)
    expect(page.get_by_test_id("ai-summary")).to_have_text(shown)


def test_a_visit_reload_after_booking_never_lists_under_the_next_member(page: Page, base_url: str) -> None:
    """The reload after a booking carries no load generation, so only its member check can drop a late answer."""
    booker, other = _member_id("awaiting"), _member_id("blocked")
    # Once a booking is posted, delay the booker's visit-list answers so the switch below lands first.
    page.add_init_script(
        "const h = window.fetch; let posted = false; window.fetch = (u, o) => {"
        " const url = String(u);"
        " if (o && o.method === 'POST' && url.includes('/appointments')) { posted = true; return h(u, o); }"
        f" return posted && url.endsWith('/members/{booker}/appointments')"
        " ? new Promise(r => setTimeout(() => r(h(u, o)), 1500)) : h(u, o); };"
    )
    _open(page, base_url, "awaiting", date="2026-12-11")
    page.get_by_role("button", name="Find times").click()
    slot = page.get_by_test_id("slot").last
    label = slot.inner_text()
    slot.click()
    with page.expect_response(lambda r: r.request.method == "POST" and "/appointments" in r.url) as posted:
        page.get_by_role("button", name="Confirm visit").click()
    assert posted.value.status == 201
    _switch(page, "blocked")
    expect(page.locator("body")).to_have_attribute("data-loaded", other)
    page.wait_for_timeout(2000)  # past the held answer
    theirs = page.request.get(f"{base_url}/members/{other}/appointments", headers={"X-Member-Id": other}).json()
    expect(page.get_by_test_id("visit")).to_have_count(len(theirs))
    if not any(str(a["start"]).startswith("2026-12-11") and a["label"] == label for a in theirs):
        expect(page.get_by_test_id("visit").filter(has_text=f"2026-12-11 at {label}")).to_have_count(0)
