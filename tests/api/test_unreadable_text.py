"""A result or range the app's reader cannot read must not take the member's other results down.

Lab feeds carry text such as "Not Estab.", "N/A", "5.4 mg/dL" and "1,200". The feed accepts it
(the text is under the length limit), and app/flagging.py refuses to read it. Before
2026-12-07 that refusal reached the results route as an exception, so one such row made
the member's whole results page and the AI summary answer 500.

The rule these tests pin: that one result is flagged indeterminate, its value and range are
shown as the lab sent them, every other result of the member is returned as before, and
the AI summary counts the result among those it makes no call on and says nothing else
about it. The feed still applies the message, because hiding a result from a member is
worse than showing it without a flag.

This file imports nothing from `oracles/`. Each expected value was typed by hand.
"""

from __future__ import annotations

import re
from typing import Any, Optional

import pytest
from fastapi.testclient import TestClient

from app.flagging import UnreadableText, flag, read_range, read_result
from app.logic import result_flag, shown_flag
from app.main import create_app
from app.store import MemberRecord, seeded_store
from generator.feed import message

TOKEN = "feed-test-value"

# The eight inputs a review on 2026-12-07 sent through the feed. Each one answered 500 then.
THROUGH_THE_FEED: list[dict[str, str]] = [
    {"testResult": "5.4 mg/dL"},  # R6: this row was "5.4 H", which is read as 5.4 since the same date
    {"testResult": "1,200"},
    {"testResult": "\u22125"},  # a minus sign that is not the ASCII hyphen
    {"testResult": "5.4", "questReferenceRange": "Not Estab."},
    {"testResult": "5.4", "questReferenceRange": "N/A"},
    {"testResult": "5.4", "questReferenceRange": "65 \u2013 99"},  # an en dash
    {"testResult": "5.4", "questReferenceRange": "\u226499"},  # a "less than or equal" sign
    {"testResult": "5.4", "questReferenceRange": "1,000 - 2,000"},
]

# (result, range) forms the reader refuses, from the same review's list.
REFUSED_FORMS: list[tuple[str, Optional[str]]] = [
    ("5.4 HI", "4 - 6"),  # R6: this row was "5.4 H", which is read as 5.4 since the same date; "HI" is not one of the lab's marks
    ("5.4 mg/dL", "4 - 6"),
    ("1,200", "1,000 - 2,000"),
    ("1200", "1,000 - 2,000"),
    ("\u22125", "-10 - 10"),
    ("\u22125", None),
    ("70", "65 \u2013 99"),
    ("70", "65 \u2212 99"),
    ("70", "65 to 99"),
    ("70", "65-99mg/dL"),
    ("70", "\u226499"),
    ("70", "\u226565"),
    ("5", "< = 10"),
    ("5", "N/A"),
    ("5", "Not Estab."),
    ("5", "Not Established"),
    ("5", "See note"),
    ("5", "[2, 10] mg/dL"),
    ("5", "5"),
    ("5", "-"),
    ("5", "2 - 10 (calc) mg/dL"),  # was "2 - 10 (calc)", which both readers read since 2026-12-12; the mark only ends a range
    ("5", "99 - 65"),
]


def _setup() -> tuple[TestClient, MemberRecord, dict[str, Any]]:
    store = seeded_store()
    record = next(store.get(i) for i in store.ids() if store.get(i).label == "reviewed")  # type: ignore[union-attr]
    assert record is not None
    finished = next(r for r in record.results if r.get("testResult") is not None and r["id"] not in record.hidden_result_ids)
    return TestClient(create_app(store, feed_token=TOKEN)), record, finished


def _rows(client: TestClient, record: MemberRecord) -> list[dict[str, Any]]:
    resp = client.get(f"/members/{record.id}/results", headers={"X-Member-Id": record.id})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _summary(client: TestClient, record: MemberRecord) -> str:
    resp = client.get(f"/members/{record.id}/ai-summary", headers={"X-Member-Id": record.id})
    assert resp.status_code == 200, resp.text
    return resp.json()["summary"]


def _findings(summary: str) -> int:
    """How many results the summary calls above range, below range or unexpected."""
    return summary.count(" is above range at ") + summary.count(" is below range at ") + summary.count(", which is not the expected result.")


def _unjudged(summary: str) -> int:
    found = re.search(r"(\d+) finished results have no call in this summary: each has no reference range, could not be read or placed "
                      r"against its range, or carries a lab mark that does not match its reference range\.", summary)
    assert found is not None, summary
    return int(found.group(1))


@pytest.mark.parametrize("change", THROUGH_THE_FEED, ids=[ascii(c) for c in THROUGH_THE_FEED])
def test_one_unreadable_result_is_indeterminate_and_the_rest_of_the_page_loads(change: dict[str, str]) -> None:
    client, record, finished = _setup()
    rows_before = _rows(client, record)
    summary_before = _summary(client, record)
    assert next(r for r in rows_before if r["id"] == finished["id"])["flag"] == "in_range"

    body = message(record.id, str(record.payload[0]["id"]), finished, message_id="unreadable-1", version=2, **change)
    delivered = client.post("/feed/lab-results", content=body, headers={"X-Feed-Token": TOKEN, "Content-Type": "application/json"})
    assert delivered.status_code == 202 and delivered.json()["outcome"] == "applied", delivered.text

    rows = _rows(client, record)
    row = next(r for r in rows if r["id"] == finished["id"])
    assert row["flag"] == "indeterminate"
    assert row["display"] == change["testResult"]
    assert row["reference_range"] == change.get("questReferenceRange", finished["questReferenceRange"])
    assert len(rows) == len(rows_before) == 183  # 221 seeded for a male member, less the 37 left out of one with nothing held, less the one the results record hides
    assert [r for r in rows if r["id"] != finished["id"]] == [r for r in rows_before if r["id"] != finished["id"]]

    summary = _summary(client, record)
    # The counts for this member before the change, derived by hand in tests/api/test_flag_rule_cases.py: 55 and 26.
    assert _findings(summary) == _findings(summary_before) == 55
    assert _unjudged(summary) == _unjudged(summary_before) + 1 == 27
    assert summary == summary_before.replace("26 finished results have", "27 finished results have")


@pytest.mark.parametrize(("result_text", "range_text"), REFUSED_FORMS, ids=[ascii(f) for f in REFUSED_FORMS])
def test_a_form_the_reader_refuses_is_flagged_indeterminate(result_text: str, range_text: Optional[str]) -> None:
    # The reader still refuses the text. It does not guess a number out of it.
    with pytest.raises(UnreadableText):
        flag(result_text, range_text)
    row = {"id": "r", "testResult": result_text, "questReferenceRange": range_text}
    assert shown_flag(row, frozenset()) == "indeterminate"
    assert shown_flag(row, frozenset({"naive_censor"})) == "indeterminate"


def test_a_readable_result_next_to_an_unreadable_one_keeps_its_own_flag() -> None:
    assert shown_flag({"id": "a", "testResult": "100", "questReferenceRange": "65 - 99"}, frozenset()) == "above"
    assert shown_flag({"id": "b", "testResult": "100", "questReferenceRange": "Not Estab."}, frozenset()) == "indeterminate"
    assert shown_flag({"id": "c", "testResult": "100", "questReferenceRange": None}, frozenset()) == "no_range"
    assert shown_flag({"id": "d", "testResult": None, "questReferenceRange": "Not Estab."}, frozenset()) is None


def test_the_rule_function_still_refuses_what_the_page_flags_indeterminate() -> None:
    # result_flag is the function the differential test compares with the answer key, and
    # a refusal is one of the answers compared there.
    row = {"id": "r", "testResult": "5.4 mg", "questReferenceRange": "4 - 6"}  # R6: was "5.4 H", which is read as 5.4 now
    with pytest.raises(UnreadableText, match="text runs on after the number"):
        result_flag(row, frozenset())
    assert shown_flag(row, frozenset()) == "indeterminate"
    readable = {"id": "r", "testResult": "<20", "questReferenceRange": "<20"}
    assert shown_flag(readable, frozenset()) == result_flag(readable, frozenset()) == "in_range"
    on = frozenset({"naive_censor"})
    assert shown_flag(readable, on) == result_flag(readable, on) == "above"


def test_only_unreadable_text_is_turned_into_a_flag() -> None:
    # A result that is not text is a bug in the caller, and it must stay loud.
    with pytest.raises(TypeError, match="testResult must be text"):
        shown_flag({"id": "r", "testResult": 5, "questReferenceRange": "1 - 9"}, frozenset())
    with pytest.raises(TypeError, match="a range is text or None"):
        shown_flag({"id": "r", "testResult": "5", "questReferenceRange": 5}, frozenset())


# A range that repeats its expected word a thousand times raised RecursionError before
# 2026-12-07, because read_range called itself once per trailing word. Until the rule
# change of the same date (R4) such a range was then read as if it had one word. Which word
# a lab means by two of them is a guess, so the range is refused and the page says indeterminate.
def test_one_trailing_expected_word_is_read() -> None:
    reference = read_range("<1 NEGATIVE")
    assert (reference.kind, reference.words) == ("numeric", "NEGATIVE")
    assert flag("5", "<1 NEGATIVE") == "above"
    assert flag("0.5", "<1 NEGATIVE") == "in_range"
    assert flag("NEGATIVE", "<1 NEGATIVE") == "qualitative_match"
    assert shown_flag({"id": "r", "testResult": "5", "questReferenceRange": "<1 NEGATIVE"}, frozenset()) == "above"


@pytest.mark.parametrize("words", [2, 21, 1000, 5000])
def test_more_than_one_trailing_expected_word_is_refused_at_any_length(words: int) -> None:
    range_text = "<1" + " NEGATIVE" * words
    with pytest.raises(UnreadableText, match="a range carries one expected word at most"):
        read_range(range_text)
    for result_text in ("5", "0.5", "NEGATIVE"):
        with pytest.raises(UnreadableText, match="a range carries one expected word at most"):
            flag(result_text, range_text)
        assert shown_flag({"id": "r", "testResult": result_text, "questReferenceRange": range_text}, frozenset()) == "indeterminate"


@pytest.mark.parametrize("words", [2, 1000, 5000])
def test_expected_words_with_no_number_before_them_are_refused_at_any_length(words: int) -> None:
    with pytest.raises(UnreadableText, match="an expected word may only follow a numeric range"):
        read_range("NEGATIVE" + " NEGATIVE" * (words - 1))
    with pytest.raises(UnreadableText, match="an expected word may only follow a numeric range"):
        read_range("1:40" + " NORMAL" * words)
    row = {"id": "r", "testResult": "5", "questReferenceRange": "NEGATIVE" + " NEGATIVE" * (words - 1)}
    assert shown_flag(row, frozenset()) == "indeterminate"


# R4: before the rule change of 2026-12-07 the last of two expected words was the one a range
# carried, so "<1 NORMAL NEGATIVE" matched NEGATIVE and "<1 NEGATIVE NORMAL" did not.
@pytest.mark.parametrize("range_text", ["<1 NEGATIVE NORMAL", "<1 NORMAL negative", "[5,17] NONE SEEN Not Detected"])
def test_two_different_expected_words_after_a_range_are_refused(range_text: str) -> None:
    with pytest.raises(UnreadableText, match="a range carries one expected word at most"):
        read_range(range_text)
    assert shown_flag({"id": "r", "testResult": "NEGATIVE", "questReferenceRange": range_text}, frozenset()) == "indeterminate"
    assert shown_flag({"id": "r", "testResult": "0.5", "questReferenceRange": range_text}, frozenset()) == "indeterminate"


# Two planted bugs a review on 2026-12-07 found no test for. Each test fails when the
# check it names is loosened from "ASCII digit" or "decimal digit" to str.isdigit().
def test_a_superscript_digit_in_a_word_result_is_refused() -> None:
    with pytest.raises(UnreadableText):
        read_result("A\u00b2")


def test_a_superscript_digit_after_a_number_is_refused() -> None:
    with pytest.raises(UnreadableText, match="text runs on"):
        read_result("5\u00b2")
