"""The page under its own CSP, and the date picker limited to the picked lab's booking window."""

from __future__ import annotations

from playwright.sync_api import Page, expect

from tests.e2e.test_explored import _open

WATCH_CSP = "window.__csp = []; document.addEventListener('securitypolicyviolation', (e) => window.__csp.push(e.violatedDirective));"


def test_the_page_runs_under_its_csp_with_no_violations(page: Page, base_url: str) -> None:
    page.add_init_script(WATCH_CSP)
    response = page.goto(f"{base_url}/")
    assert response is not None and "script-src 'sha256-" in response.headers["content-security-policy"]
    expect(page.locator("body")).to_have_attribute("data-loaded", page.get_by_role("combobox", name="Synthetic member").input_value())
    expect(page.get_by_test_id("result-row").first).to_be_visible()
    assert page.evaluate("window.__csp") == []


def test_an_injected_inline_script_does_not_run(page: Page, base_url: str) -> None:
    page.add_init_script(WATCH_CSP)
    _open(page, base_url, "reviewed")
    page.evaluate(
        "() => { const s = document.createElement('script'); s.textContent = 'window.__ran = true'; document.body.append(s); }"
    )
    assert page.evaluate("window.__ran === undefined")
    assert "script-src-elem" in page.evaluate("window.__csp") or "script-src" in page.evaluate("window.__csp")


def test_the_date_picker_offers_only_the_labs_window(page: Page, base_url: str) -> None:
    labs = {lab["id"]: lab for lab in page.request.get(f"{base_url}/labs").json()}
    _open(page, base_url, "reviewed")
    day = page.locator("#day")
    picker = page.locator("#lab")
    for lab_id, lab in labs.items():
        picker.select_option(lab_id)
        expect(day).to_have_attribute("min", lab["first_bookable"])
        expect(day).to_have_attribute("max", lab["last_bookable"])


def test_a_linked_date_outside_the_window_still_gets_the_api_message(page: Page, base_url: str) -> None:
    _open(page, base_url, "reviewed", date="2020-01-02")
    page.get_by_role("button", name="Find times").click()
    expect(page.get_by_test_id("booking-msg")).to_contain_text("past")


def test_the_page_never_shows_a_hidden_result(page: Page, base_url: str) -> None:
    from app.store import seeded_store

    store = seeded_store()
    reviewed = next(store.get(i) for i in store.ids() if store.get(i).label == "reviewed")  # type: ignore[union-attr]
    assert reviewed is not None and reviewed.hidden_result_ids
    _open(page, base_url, "reviewed")
    shown = page.get_by_test_id("result-row").evaluate_all("rows => rows.map(r => r.dataset.result)")
    visible = {r["id"] for r in reviewed.results} - reviewed.hidden_result_ids
    assert set(shown) == visible
    assert not reviewed.hidden_result_ids & set(shown)
