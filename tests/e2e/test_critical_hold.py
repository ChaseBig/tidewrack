"""A critical result on the member's page: a placeholder row while a clinician reviews it, the value after release, and
an action plan that waits for the clinician in between.

The value goes to the running server through the lab feed as a correction of a glucose result
the rule places in range. The server runs with the default escalation policy, so the result is
held until a clinician releases it. The test ends by sending the seeded text back as the newest
version, which is in no critical tier, so every other browser test still sees the seeded results.
"""

from __future__ import annotations

import httpx2
import pytest
from axe_playwright_python.sync_playwright import Axe
from playwright.sync_api import Page, expect

from app.store import Store, seeded_store
from generator.feed import message
from tests.e2e.test_member_page import FLAG_TEXT, member_id, open_member

CRITICAL_TEXT = "612.25"
CLINICIAN = {"X-Clinician-Id": "clin-0001"}


@pytest.fixture(scope="module")
def store() -> Store:
    return seeded_store()


def test_a_held_critical_result_shows_a_placeholder_and_its_value_only_after_release(page: Page, base_url: str, store: Store, feed_token: str) -> None:
    mid = member_id(store, "blocked")
    record = store.get(mid)
    assert record is not None
    exp = next(e for e in record.expectations if e.biomarker == "glucose" and e.expected == "in_range" and e.result_id not in record.hidden_result_ids)
    feed = record.result(exp.result_id)
    requisition = next(str(q["id"]) for q in record.payload for v in q["visits"] for r in v["biomarkerResults"] if r["id"] == exp.result_id)
    base = httpx2.get(f"{base_url}/members/{mid}/results/{exp.result_id}/history", headers={"X-Member-Id": mid}).json()["current"]["version"]
    headers = {"X-Feed-Token": feed_token, "Content-Type": "application/json"}

    def send(step: str, version: int, **changes: object) -> None:
        body = message(mid, requisition, feed, message_id=f"e2e-critical-{exp.result_id[:8]}-{base}-{step}", version=version, **changes)
        resp = httpx2.post(f"{base_url}/feed/lab-results", content=body, headers=headers)
        assert resp.status_code == 202 and resp.json()["outcome"] == "applied", resp.text

    cells = page.locator(f'tr[data-result="{exp.result_id}"]').locator("td")
    try:
        send("critical", base + 1, testResult=CRITICAL_TEXT, testResultOutOfRange=True)
        open_member(page, base_url, mid)
        expect(cells.nth(1)).to_have_text("Being reviewed by a clinician")
        expect(cells.nth(2)).to_have_text("")
        expect(cells.nth(3)).to_have_text("A clinician is reviewing this result before it is shown here.")
        # The member labelled "blocked" is seeded with nothing held, so this result is the only one.
        expect(page.get_by_test_id("ai-summary")).to_contain_text("A result is being reviewed by a clinician before it is shown.")
        expect(page.get_by_test_id("plan-status")).to_have_text("Waiting for clinician review.")
        expect(page.get_by_test_id("plan-reason")).to_have_text("A clinician is reviewing your results.")
        assert CRITICAL_TEXT not in page.locator("body").inner_text()
        serious = [v for v in Axe().run(page).response["violations"] if v["impact"] in ("serious", "critical")]
        assert serious == [], [(v["id"], v["help"], len(v["nodes"])) for v in serious]

        listed = httpx2.get(f"{base_url}/clinician/escalations", headers=CLINICIAN).json()
        escalation = next(e for e in reversed(listed) if e["result_id"] == exp.result_id)
        shown = {"version": escalation["version"], "tier": escalation["tier"]}
        for action, body in (("acknowledge", shown), ("release", {"version": escalation["version"]})):
            response = httpx2.post(f"{base_url}/clinician/escalations/{escalation['id']}/{action}", json=body, headers=CLINICIAN)
            assert response.status_code == 200, (action, response.text)
        open_member(page, base_url, mid)
        expect(cells.nth(1)).to_have_text(f"{CRITICAL_TEXT} mg/dL")
        expect(cells.nth(3)).to_have_text(FLAG_TEXT["above"])
        expect(page.get_by_test_id("ai-summary")).not_to_contain_text("being reviewed by a clinician")
        expect(page.get_by_test_id("plan-status")).to_have_text("Your plan is waiting on you.")
    finally:
        send("restore", base + 2, testResult=exp.display, testResultOutOfRange=False)
    open_member(page, base_url, mid)
    expect(cells.nth(1)).to_have_text(f"{exp.display} mg/dL")
    expect(cells.nth(3)).to_have_text(FLAG_TEXT["in_range"])
