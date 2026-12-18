"""A corrected result reaches the member's page, and a late older version never does.

The feed messages go to the running server the way the lab feed would send them. The test
ends by sending the answer-key text as the newest version, so on a correct server every
other browser test still sees the seeded results.
"""

from __future__ import annotations

import json

import httpx2
import pytest
from playwright.sync_api import Page, expect

from app.store import Store, seeded_store
from generator.feed import message
from tests.e2e.test_member_page import member_id, open_member


@pytest.fixture(scope="module")
def store() -> Store:
    return seeded_store()


def test_a_late_older_correction_never_reaches_the_page(page: Page, base_url: str, store: Store, feed_token: str) -> None:
    mid = member_id(store, "awaiting")
    record = store.get(mid)
    assert record is not None
    exp = next(e for e in record.expectations if e.display and not e.pending and e.result_id not in record.hidden_result_ids)
    feed = record.result(exp.result_id)
    requisition = str(record.payload[0]["id"])
    h = {"X-Member-Id": mid}
    base = httpx2.get(f"{base_url}/members/{mid}/results/{exp.result_id}/history", headers=h).json()["current"]["version"]
    headers = {"X-Feed-Token": feed_token, "Content-Type": "application/json"}

    def send(mid_suffix: str, version: int, **changes: object) -> str:
        body = message(mid, requisition, feed, message_id=f"e2e-{exp.result_id[:8]}-{base}-{mid_suffix}", version=version, **changes)
        resp = httpx2.post(f"{base_url}/feed/lab-results", content=body, headers=headers)
        assert resp.status_code == 202, resp.text
        return str(json.loads(resp.text)["outcome"])

    row = page.locator(f'tr[data-result="{exp.result_id}"]').locator("td").nth(1)
    unit = f" {exp.unit}" if exp.unit else ""
    assert send("a", base + 1, testResult="333.5", testResultOutOfRange=True) == "applied"
    open_member(page, base_url, mid)
    expect(row).to_have_text(f"333.5{unit}")
    original = {"testResult": exp.display, "measurementUnits": exp.unit, "questReferenceRange": exp.reference_range,
                "testResultOutOfRange": exp.expected in {"above", "below", "qualitative_mismatch"}}
    send("c", base + 3, **original)
    send("b", base + 2, testResult="444.5", testResultOutOfRange=True)
    open_member(page, base_url, mid)
    expect(row).to_have_text(f"{exp.display}{unit}")
