"""What the member's page says when the lab's own call and the app's flag disagree.

The lab feed carries the lab's call for each result (out of range or not). The app flags a
result with its own rule. Two cases must never read as plain reassurance or as a bare "Can't
tell": a result the app cannot judge that the lab called out of range, and a result the rule
places inside its range that the lab called out of range. The second test covers the page's
other two sentences for the lab's call: a result the lab sent with no range, and a word the
printed range expects, each with the lab's call set to out of range. The third test sends
results the app flags indeterminate and reads which of three sentences the page picks: no range
was sent, the lab's mark does not match the range, or a range is printed and the app could not
read the result. The messages go to the
running server the way the lab feed would send them, and each test ends by sending the seeded
text as the newest version, so every other browser test still sees the seeded result.
"""

from __future__ import annotations

import json

import httpx2
import pytest
from playwright.sync_api import Page, expect

from app.store import Store, seeded_store
from generator.feed import message
from tests.e2e.test_member_page import FLAG_TEXT, member_id, open_member

LAB_MARKED = "The lab marked this result out of range. This page cannot confirm that from the range printed here."
LAB_MARKED_IN_RANGE = ("The lab marked this result out of range, although the number is inside the range printed here. "
                       "Ask your clinician about it.")
LAB_MARKED_NO_RANGE = "The lab marked this result out of range. The lab gave no range to compare it with."
LAB_MARK_CONFLICT = ("The lab marked this result out of range. The mark beside the number does not match the range printed here, "
                     "so this page makes no call of its own.")
SUMMARY_CANNOT_CONFIRM = "This summary cannot confirm that from the reference range, so ask your clinician about it."
SUMMARY_NO_RANGE = "The lab sent no reference range for it, so ask your clinician about it."
SUMMARY_MARK_CONFLICT = "The mark beside the number does not match the reference range, so this summary makes no call of its own. Ask your clinician about it."
LAB_MARKED_EXPECTED = ("The lab marked this result out of range, although it is the result the range printed here expects. "
                       "Ask your clinician about it.")


@pytest.fixture(scope="module")
def store() -> Store:
    return seeded_store()


def test_the_page_says_what_the_lab_said_when_the_app_cannot_judge_or_disagrees(page: Page, base_url: str, store: Store,
                                                                               feed_token: str) -> None:
    mid = member_id(store, "awaiting")
    record = store.get(mid)
    assert record is not None
    shown = [e for e in record.expectations if e.display and not e.pending and e.result_id not in record.hidden_result_ids]
    # The first shown result belongs to tests/e2e/test_feed.py. This test takes a later one the rule places in range.
    exp = next(e for e in shown[1:] if e.expected == "in_range")
    feed = record.result(exp.result_id)
    requisition = str(record.payload[0]["id"])
    history = f"{base_url}/members/{mid}/results/{exp.result_id}/history"
    base = httpx2.get(history, headers={"X-Member-Id": mid}).json()["current"]["version"]
    headers = {"X-Feed-Token": feed_token, "Content-Type": "application/json"}
    original = {"testResult": exp.display, "measurementUnits": exp.unit, "questReferenceRange": exp.reference_range,
                "testResultOutOfRange": False}

    def send(step: str, version: int, **changes: object) -> None:
        body = message(mid, requisition, feed, message_id=f"e2e-call-{exp.result_id[:8]}-{base}-{step}", version=version, **changes)
        resp = httpx2.post(f"{base_url}/feed/lab-results", content=body, headers=headers)
        assert resp.status_code == 202 and json.loads(resp.text)["outcome"] == "applied", resp.text

    cell = page.locator(f'tr[data-result="{exp.result_id}"]').locator("td").nth(3)
    try:
        open_member(page, base_url, mid)
        expect(cell).to_have_text(FLAG_TEXT["in_range"])
        expect(cell).to_have_class("flag-in_range")

        send("unreadable", base + 1, testResult="1,200", testResultOutOfRange=True)
        open_member(page, base_url, mid)
        expect(cell).to_have_text(LAB_MARKED)
        expect(cell).to_have_class("flag-indeterminate")

        send("unreadable-no-call", base + 2, testResult="1,200", testResultOutOfRange=False)
        open_member(page, base_url, mid)
        expect(cell).to_have_text(FLAG_TEXT["indeterminate"])

        send("in-range-lab-call", base + 3, **{**original, "testResultOutOfRange": True})
        open_member(page, base_url, mid)
        expect(cell).to_have_text(LAB_MARKED_IN_RANGE)
        expect(cell).to_have_class("flag-lab_marked")  # a class with no style rule, so never the colour of a result in range
        assert cell.evaluate("e => getComputedStyle(e).color") == page.locator("body").evaluate("e => getComputedStyle(e).color")
    finally:
        send("restore", base + 4, **original)
    open_member(page, base_url, mid)
    expect(cell).to_have_text(FLAG_TEXT["in_range"])
    expect(cell).to_have_class("flag-in_range")


# Two more of the page's sentences for the lab's call. The answer key picks a seeded
# result it flags `no_range` (the lab sent no range) and one it flags `qualitative_match` (a word
# the printed range expects). Each is sent again with only the lab's call changed to out of
# range, then sent again as the feed row the store was seeded with.
@pytest.mark.parametrize(
    ("expected", "sentence", "css"),
    [("no_range", LAB_MARKED_NO_RANGE, "flag-no_range"), ("qualitative_match", LAB_MARKED_EXPECTED, "flag-lab_marked")],
    ids=["no_range", "qualitative_match"],
)
def test_the_page_says_what_the_lab_said_for_a_result_with_no_range_or_an_expected_word(
        page: Page, base_url: str, store: Store, feed_token: str, expected: str, sentence: str, css: str) -> None:
    mid = member_id(store, "awaiting")
    record = store.get(mid)
    assert record is not None
    shown = [e for e in record.expectations if e.display and not e.pending and e.result_id not in record.hidden_result_ids]
    exp = next(e for e in shown[1:] if e.expected == expected)
    feed = record.result(exp.result_id)
    assert feed["testResultOutOfRange"] is not True  # the seeded row carries no lab call to begin with
    requisition = str(record.payload[0]["id"])
    history = f"{base_url}/members/{mid}/results/{exp.result_id}/history"
    base = httpx2.get(history, headers={"X-Member-Id": mid}).json()["current"]["version"]
    headers = {"X-Feed-Token": feed_token, "Content-Type": "application/json"}

    def send(step: str, version: int, **changes: object) -> None:
        body = message(mid, requisition, feed, message_id=f"e2e-call-{exp.result_id[:8]}-{base}-{step}", version=version, **changes)
        resp = httpx2.post(f"{base_url}/feed/lab-results", content=body, headers=headers)
        assert resp.status_code == 202 and json.loads(resp.text)["outcome"] == "applied", resp.text

    cell = page.locator(f'tr[data-result="{exp.result_id}"]').locator("td").nth(3)
    try:
        open_member(page, base_url, mid)
        expect(cell).to_have_text(FLAG_TEXT[expected])
        expect(cell).to_have_class(f"flag-{expected}")

        send("lab-call", base + 1, testResultOutOfRange=True)
        open_member(page, base_url, mid)
        expect(cell).to_have_text(sentence)
        expect(cell).to_have_class(css)
        if expected == "qualitative_match":
            # The class has no style rule, so the cell never takes the colour of an expected result.
            assert cell.evaluate("e => getComputedStyle(e).color") == page.locator("body").evaluate("e => getComputedStyle(e).color")
    finally:
        send("restore", base + 2)
    open_member(page, base_url, mid)
    expect(cell).to_have_text(FLAG_TEXT[expected])
    expect(cell).to_have_class(f"flag-{expected}")


# Review r45, findings 1 and 2. Each row is flagged indeterminate and the lab's call is out of
# range. Before the fix all five showed "This page cannot confirm that from the range printed
# here", beside "None given" for the first two and beside a range that 450 is outside of for the third.
@pytest.mark.parametrize(
    ("result_text", "range_text", "reference_cell", "sentence", "summary_tail"),
    [
        ("TNP", None, "None given", LAB_MARKED_NO_RANGE, SUMMARY_NO_RANGE),
        ("1,200", None, "None given", LAB_MARKED_NO_RANGE, SUMMARY_NO_RANGE),
        ("450 L", "9 - 46", "9 - 46", LAB_MARK_CONFLICT, SUMMARY_MARK_CONFLICT),
        ("5.4 H", "4 - 6", "4 - 6", LAB_MARK_CONFLICT, SUMMARY_MARK_CONFLICT),
        ("1,200", "9 - 46", "9 - 46", LAB_MARKED, SUMMARY_CANNOT_CONFIRM),
        # Review r49, finding 1: the lab's own range text says there is no range. Before the fix the
        # cell beside "None given" read "This page cannot confirm that from the range printed here."
        ("450", "None given", "None given", LAB_MARKED_NO_RANGE, SUMMARY_NO_RANGE),
    ],
    ids=["no-result-code-no-range", "unreadable-no-range", "mark-against-a-number-outside-the-range", "mark-against-a-number-inside-the-range", "unreadable-with-a-range",
         "range-text-says-none-given"],
)
def test_the_page_picks_the_lab_call_sentence_that_is_true_for_the_range_it_prints(
        page: Page, base_url: str, store: Store, feed_token: str, result_text: str, range_text: object, reference_cell: str,
        sentence: str, summary_tail: str) -> None:
    mid = member_id(store, "awaiting")
    record = store.get(mid)
    assert record is not None
    shown = [e for e in record.expectations if e.display and not e.pending and e.result_id not in record.hidden_result_ids]
    exp = next(e for e in shown[1:] if e.expected == "in_range")
    feed = record.result(exp.result_id)
    requisition = str(record.payload[0]["id"])
    history = f"{base_url}/members/{mid}/results/{exp.result_id}/history"
    base = httpx2.get(history, headers={"X-Member-Id": mid}).json()["current"]["version"]
    headers = {"X-Feed-Token": feed_token, "Content-Type": "application/json"}
    original = {"testResult": exp.display, "measurementUnits": exp.unit, "questReferenceRange": exp.reference_range,
                "testResultOutOfRange": False}

    def send(step: str, version: int, **changes: object) -> None:
        body = message(mid, requisition, feed, message_id=f"e2e-true-{exp.result_id[:8]}-{base}-{step}", version=version, **changes)
        resp = httpx2.post(f"{base_url}/feed/lab-results", content=body, headers=headers)
        assert resp.status_code == 202 and json.loads(resp.text)["outcome"] == "applied", resp.text

    cells = page.locator(f'tr[data-result="{exp.result_id}"]').locator("td")
    try:
        send("lab-call", base + 1, testResult=result_text, questReferenceRange=range_text, testResultOutOfRange=True)
        open_member(page, base_url, mid)
        expect(cells.nth(2)).to_have_text(reference_cell)
        expect(cells.nth(3)).to_have_text(sentence)
        expect(cells.nth(3)).to_have_class("flag-indeterminate")
        summary = page.locator('[data-testid="ai-summary"]')
        expect(summary).to_contain_text(f"The lab marked your {feed['biomarkerName']} result out of range. {summary_tail}")
        for other in {SUMMARY_CANNOT_CONFIRM, SUMMARY_NO_RANGE, SUMMARY_MARK_CONFLICT} - {summary_tail}:
            expect(summary).not_to_contain_text(other)
    finally:
        send("restore", base + 2, **original)
    open_member(page, base_url, mid)
    expect(cells.nth(3)).to_have_text(FLAG_TEXT["in_range"])


# Review r49, finding 5 (mutant H4). The lab's mark beside the number disagrees with the range and
# the lab's own call is false. The row has the reason mark_conflict, and the page must not say the
# lab marked the result out of range, because the lab did not.
@pytest.mark.parametrize(("result_text", "range_text"), [("5.4 H", "4 - 6"), ("450 L", "9 - 46")], ids=["mark-inside-the-range", "mark-outside-the-range"])
def test_a_mark_in_conflict_the_lab_did_not_call_out_of_range_gets_no_lab_sentence(
        page: Page, base_url: str, store: Store, feed_token: str, result_text: str, range_text: str) -> None:
    mid = member_id(store, "awaiting")
    record = store.get(mid)
    assert record is not None
    shown = [e for e in record.expectations if e.display and not e.pending and e.result_id not in record.hidden_result_ids]
    exp = next(e for e in shown[1:] if e.expected == "in_range")
    feed = record.result(exp.result_id)
    requisition = str(record.payload[0]["id"])
    member_headers = {"X-Member-Id": mid}
    base = httpx2.get(f"{base_url}/members/{mid}/results/{exp.result_id}/history", headers=member_headers).json()["current"]["version"]
    headers = {"X-Feed-Token": feed_token, "Content-Type": "application/json"}
    original = {"testResult": exp.display, "measurementUnits": exp.unit, "questReferenceRange": exp.reference_range,
                "testResultOutOfRange": False}

    def send(step: str, version: int, **changes: object) -> None:
        body = message(mid, requisition, feed, message_id=f"e2e-nocall-{exp.result_id[:8]}-{base}-{step}", version=version, **changes)
        resp = httpx2.post(f"{base_url}/feed/lab-results", content=body, headers=headers)
        assert resp.status_code == 202 and json.loads(resp.text)["outcome"] == "applied", resp.text

    cells = page.locator(f'tr[data-result="{exp.result_id}"]').locator("td")
    try:
        send("no-lab-call", base + 1, testResult=result_text, questReferenceRange=range_text, testResultOutOfRange=False)
        served = next(r for r in httpx2.get(f"{base_url}/members/{mid}/results", headers=member_headers).json() if r["id"] == exp.result_id)
        assert (served["flag"], served["lab_out_of_range"], served["unjudged_reason"]) == ("indeterminate", False, "mark_conflict")
        open_member(page, base_url, mid)
        expect(cells.nth(2)).to_have_text(range_text)
        expect(cells.nth(3)).to_have_text(FLAG_TEXT["indeterminate"])
        expect(cells.nth(3)).to_have_class("flag-indeterminate")
        expect(cells.nth(3)).not_to_contain_text("The lab marked")
        expect(page.locator('[data-testid="ai-summary"]')).not_to_contain_text(f"The lab marked your {feed['biomarkerName']} result out of range.")
    finally:
        send("restore", base + 2, **original)
    open_member(page, base_url, mid)
    expect(cells.nth(3)).to_have_text(FLAG_TEXT["in_range"])
