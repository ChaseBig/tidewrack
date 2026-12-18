"""What a member sees, checked in Chromium against the generator's answer key.

These assert on what the page shows, never on what the API returned, so a
client-side mistake (like guessing a status from an empty response) fails too.
"""

from __future__ import annotations

import re

import pytest
from axe_playwright_python.sync_playwright import Axe
from playwright.sync_api import Page, expect

from app.store import Store, seeded_store
from tests.api.checks import member_visible

FLAG_TEXT = {
    "above": "Above range",
    "below": "Below range",
    "in_range": "In range",
    "qualitative_match": "Expected",
    "qualitative_mismatch": "Unexpected",
    "no_range": "No range",
    "indeterminate": "Can't tell from this result",
    None: "Pending",
}
# What the page shows for a result held for a clinician (app/web/index.html), in the value and status cells.
HELD_TEXT = "Being reviewed by a clinician"
HELD_STATUS = "A clinician is reviewing this result before it is shown here."


@pytest.fixture(scope="module")
def store() -> Store:
    return seeded_store()  # same seeds as the server, so ids and answers match


def member_id(store: Store, label: str) -> str:
    return next(i for i in store.ids() if store.get(i).label == label)  # type: ignore[union-attr]


def open_member(page: Page, base_url: str, mid: str, day: str = "") -> None:
    errors: list[str] = []
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(f"{base_url}/?member={mid}" + (f"&date={day}" if day else ""))
    expect(page.locator("body")).to_have_attribute("data-loaded", mid)
    assert errors == [], errors


def test_server_ids_match_the_test_store(page: Page, base_url: str, store: Store) -> None:
    resp = page.request.get(f"{base_url}/demo/members")
    assert sorted(m["id"] for m in resp.json()) == store.ids()


@pytest.mark.parametrize("label", ["reviewed", "blocked", "awaiting"])
def test_every_result_shows_the_expected_status(page: Page, base_url: str, store: Store, label: str) -> None:
    mid = member_id(store, label)
    open_member(page, base_url, mid)
    record = store.get(mid)
    assert record is not None
    for hidden in record.hidden_result_ids:
        expect(page.locator(f'tr[data-result="{hidden}"]')).to_have_count(0)
    for exp in member_visible(record):
        row = page.locator(f'tr[data-result="{exp.result_id}"]')
        if exp.held:
            expect(row.locator("td").nth(1)).to_have_text(HELD_TEXT, timeout=2000)
            expect(row.locator("td").nth(2)).to_have_text("")
            expect(row.locator("td").nth(3)).to_have_text(HELD_STATUS)
            continue
        # Only the status cell was read, so ">300" shown as "300" passed in the browser.
        shown = "Pending" if exp.display is None else f"{exp.display}{' ' + exp.unit if exp.unit else ''}"
        expect(row.locator("td").nth(1)).to_have_text(shown, timeout=2000)
        expect(row.locator("td").nth(2)).to_have_text(exp.reference_range or "None given")
        expect(row.locator("td").nth(3)).to_have_text(FLAG_TEXT[exp.expected])


def test_results_columns_are_labelled_for_what_they_hold(page: Page, base_url: str, store: Store) -> None:
    # The first make break-it run on a page edit renamed the "Drawn" header and no test noticed.
    # The order here is the cell order the status test above reads: value, range, flag, the draw date, then the lab's own call.
    open_member(page, base_url, member_id(store, "reviewed"))
    expect(page.locator("#results-section thead th")).to_have_text(["Biomarker", "Result", "Reference", "Status", "Drawn", "Lab's mark"])


def test_blocked_member_is_told_what_to_finish(page: Page, base_url: str, store: Store) -> None:
    open_member(page, base_url, member_id(store, "blocked"))
    expect(page.get_by_test_id("plan-status")).to_have_text("Your plan is waiting on you.")
    expect(page.get_by_test_id("plan-reason")).to_contain_text("medical history")


def test_reviewed_member_sees_a_ready_plan(page: Page, base_url: str, store: Store) -> None:
    open_member(page, base_url, member_id(store, "reviewed"))
    expect(page.get_by_test_id("plan-status")).to_have_text("Your plan is ready.")


@pytest.mark.parametrize("metric", ["hrv_sdnn", "resting_hr", "steps"])
def test_wearable_tiles_show_a_value(page: Page, base_url: str, store: Store, metric: str) -> None:
    open_member(page, base_url, member_id(store, "reviewed"))
    expect(page.get_by_test_id(f"value-{metric}")).to_have_text(re.compile(r"^\d+(\.\d)? \S+$"))
    # The fresh member's newest reading is today or, when that day's reading is randomly missing, yesterday.
    expect(page.get_by_test_id(f"age-{metric}")).to_have_text(re.compile(r"^(Synced today|Last synced 1 day ago)$"))


def test_stale_tile_says_how_old_it_is(page: Page, base_url: str, store: Store) -> None:
    open_member(page, base_url, member_id(store, "blocked"))
    expect(page.get_by_test_id("age-hrv_sdnn")).to_have_text("Last synced 9 days ago")
    expect(page.get_by_test_id("value-hrv_sdnn")).not_to_have_text("")


def test_ai_summary_warns_about_stale_data(page: Page, base_url: str, store: Store) -> None:
    open_member(page, base_url, member_id(store, "blocked"))
    expect(page.get_by_test_id("ai-summary")).to_contain_text("through Nov 2")
    expect(page.get_by_test_id("ai-summary")).to_contain_text("has not synced for 9 days")


@pytest.mark.parametrize("label", ["reviewed", "blocked"])
def test_ai_summary_states_the_hrv_average_in_the_data(page: Page, base_url: str, store: Store, label: str) -> None:
    mid = member_id(store, label)
    series = store.get(mid).wearables["hrv_sdnn"]  # type: ignore[union-attr]
    assert series.last_reading is not None
    average = series.window_average(series.last_reading, 7)
    assert average is not None
    open_member(page, base_url, mid)
    expect(page.get_by_test_id("ai-summary")).to_contain_text(f"averaged {average:.1f} ms")


def test_booking_a_visit(page: Page, base_url: str, store: Store) -> None:
    open_member(page, base_url, member_id(store, "awaiting"), day="2026-11-12")
    page.get_by_role("button", name="Find times").click()
    slots = page.get_by_test_id("slot")
    expect(slots.first).to_be_visible()
    labels = slots.all_inner_texts()
    assert labels and all(re.fullmatch(r"(7|8|9|10):[0-5]0 AM", t) for t in labels), labels
    first = labels[0]
    expect(page.get_by_role("button", name="Confirm visit")).to_be_disabled()
    slots.first.click()
    page.get_by_role("button", name="Confirm visit").click()
    expect(page.get_by_test_id("booking-msg")).to_have_text(re.compile(rf"^Booked for {re.escape(first)}\. Confirmation conf-"))
    expect(page.get_by_test_id("slot").first).not_to_have_text(first)


def test_every_booked_visit_is_listed(page: Page, base_url: str, store: Store) -> None:
    # Six visits for one member. A page that lists only the first few shows a member
    # fewer visits than the lab is expecting them for.
    mid = member_id(store, "reviewed")
    headers = {"X-Member-Id": mid}
    listed = page.request.get(f"{base_url}/members/{mid}/slots?lab_id=lab-phoenix&date=2026-12-04", headers=headers)
    assert listed.status == 200, listed.text()
    starts = [s["start"] for s in listed.json()["slots"]][:6]
    assert len(starts) == 6, starts
    for start in starts:
        made = page.request.post(
            f"{base_url}/members/{mid}/appointments", headers=headers, data={"lab_id": "lab-phoenix", "start": start}
        )
        assert made.status == 201, made.text()
    booked = page.request.get(f"{base_url}/members/{mid}/appointments", headers=headers).json()
    assert len(booked) >= 6, booked
    open_member(page, base_url, mid)
    visits = page.get_by_test_id("visit")
    expect(visits).to_have_count(len(booked))
    shown = visits.all_inner_texts()
    missing = [a["confirmation"] for a in booked if not any(a["confirmation"] in row for row in shown)]
    assert missing == [], (missing, shown)


def test_weekend_shows_no_times(page: Page, base_url: str, store: Store) -> None:
    open_member(page, base_url, member_id(store, "awaiting"), day="2026-11-14")
    page.get_by_role("button", name="Find times").click()
    expect(page.get_by_test_id("booking-msg")).to_have_text("No open times that day.")


def test_past_date_explains_itself(page: Page, base_url: str, store: Store) -> None:
    open_member(page, base_url, member_id(store, "awaiting"), day="2026-11-01")
    page.get_by_role("button", name="Find times").click()
    expect(page.get_by_test_id("booking-msg")).to_have_text("Can't show times: date is in the past.")


@pytest.mark.parametrize("label", ["reviewed", "blocked"])
def test_no_serious_accessibility_violations(page: Page, base_url: str, store: Store, label: str) -> None:
    open_member(page, base_url, member_id(store, label))
    results = Axe().run(page)
    serious = [v for v in results.response["violations"] if v["impact"] in ("serious", "critical")]
    assert serious == [], [(v["id"], v["help"], len(v["nodes"])) for v in serious]


def test_a_time_taken_while_choosing_says_so(page: Page, base_url: str, store: Store) -> None:
    # The page refreshes the list after every booking attempt. That refresh used to wipe the
    # "just taken" message, so the member saw the list change with no reason given.
    mid, other = member_id(store, "awaiting"), member_id(store, "reviewed")
    open_member(page, base_url, mid, day="2026-11-13")
    page.locator("#lab").select_option("lab-phoenix")
    page.get_by_role("button", name="Find times").click()
    slot = page.get_by_test_id("slot").first
    expect(slot).to_be_visible()
    start = slot.get_attribute("data-start")
    slot.click()
    taken = page.request.post(
        f"{base_url}/members/{other}/appointments", headers={"X-Member-Id": other}, data={"lab_id": "lab-phoenix", "start": start}
    )
    assert taken.status == 201
    page.get_by_role("button", name="Confirm visit").click()
    expect(page.get_by_test_id("booking-msg")).to_have_text("That time was just taken. Pick another.")
    expect(page.get_by_test_id("slot").first).not_to_have_attribute("data-start", start or "")


def test_find_times_without_a_date_asks_for_one(page: Page, base_url: str, store: Store) -> None:
    open_member(page, base_url, member_id(store, "awaiting"))
    page.get_by_role("button", name="Find times").click()
    expect(page.get_by_test_id("booking-msg")).to_have_text("Pick a date first.")


def test_a_booking_whose_answer_was_lost_is_confirmed_once(page: Page, base_url: str, store: Store) -> None:
    # The lab books the slot and its answer is lost. The page retries with the
    # same Idempotency-Key, so the member sees one confirmed visit, not "that time was just taken".
    mid = member_id(store, "blocked")
    open_member(page, base_url, mid, day="2026-12-03")
    page.get_by_role("button", name="Find times").click()
    slots = page.get_by_test_id("slot")
    expect(slots.first).to_be_visible()
    first, start = slots.all_inner_texts()[0], slots.first.get_attribute("data-start")
    slots.first.click()
    armed = page.request.post(f"{base_url}/_test/partner/fail-next", data={"kind": "timeout_after_commit"})
    assert armed.status == 204, armed.text()
    page.get_by_role("button", name="Confirm visit").click()
    expect(page.get_by_test_id("booking-msg")).to_have_text(re.compile(rf"^Booked for {re.escape(first)}\. Confirmation conf-"))
    booked = page.request.get(f"{base_url}/members/{mid}/appointments", headers={"X-Member-Id": mid}).json()
    assert [a["start"] for a in booked].count(start) == 1, booked
