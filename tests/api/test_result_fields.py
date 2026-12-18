"""Every results field has a source, null fields follow the result's
state, and a hidden result stays hidden on every route that returns results.

A defect escaped because `lab_out_of_range` read a mistyped feed key and went null on every result.
The response still validated, and no check compared pass-through fields with the feed.
"""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from typing import Any, Callable

import pytest
from fastapi.testclient import TestClient

from app.main import ResultOut, create_app
from app.store import MemberRecord, Store, seeded_store
from app import local_auth
from tests.api import checks
from tests.api.checks import ABNORMAL, NULL_WHILE_PENDING, RESULT_FIELD_SOURCES, results_match_answer_key


@pytest.fixture(scope="module")
def store() -> Store:
    return seeded_store()


@pytest.fixture(scope="module")
def client(store: Store) -> TestClient:
    return TestClient(create_app(store, faults=frozenset()))


def records(store: Store) -> list[MemberRecord]:
    return [store.get(i) for i in store.ids()]  # type: ignore[misc]


def test_the_field_map_names_every_field_the_results_model_declares() -> None:
    assert set(RESULT_FIELD_SOURCES) == set(ResultOut.model_fields)


def test_an_unmapped_response_field_fails_the_check(client: TestClient, store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    trimmed = {k: v for k, v in RESULT_FIELD_SOURCES.items() if k != "date_of_service"}
    monkeypatch.setattr(checks, "RESULT_FIELD_SOURCES", trimmed)
    problems = results_match_answer_key(client, records(store)[0])
    assert problems and all("'date_of_service' has no source" in p for p in problems), problems[:3]


@pytest.mark.parametrize("field,key", [(f, s.split(":", 1)[1]) for f, s in RESULT_FIELD_SOURCES.items() if s.startswith("feed:") and f != "id"])
def test_a_pass_through_field_that_differs_from_the_feed_fails(client: TestClient, store: Store, field: str, key: str) -> None:
    """The check is handed a feed in which one finished result's source key differs from what the app serves."""
    record = records(store)[0]
    payload = copy.deepcopy(record.payload)
    target = next(r for req in payload for v in req["visits"] for r in v["biomarkerResults"] if r.get("testResult") is not None)
    original = target[key]
    target[key] = (not original) if isinstance(original, bool) else f"{original}-changed"
    problems = results_match_answer_key(client, replace(record, payload=payload))
    assert len(problems) == 1 and f"{field} " in problems[0] and key in problems[0], problems


def test_a_finished_result_with_a_null_lab_call_fails(client: TestClient, store: Store) -> None:
    # The feed has the lab's call, the response says null.
    record = records(store)[0]
    payload = copy.deepcopy(record.payload)
    target = next(r for req in payload for v in req["visits"] for r in v["biomarkerResults"] if r.get("testResult") is not None)
    target["testResultOutOfRange"] = None
    problems = results_match_answer_key(client, replace(record, payload=payload))
    assert any("lab_out_of_range" in p for p in problems), problems


@pytest.mark.parametrize(
    ("flag", "reason", "feed_range", "problem"),
    [
        ("no_range", "no_range", None, None),
        ("indeterminate", "no_range", "", None),
        ("indeterminate", "no_range", "  ", None),
        ("indeterminate", "not_placed", "9 - 46", None),
        ("indeterminate", "mark_conflict", "9 - 46", None),
        ("in_range", None, "9 - 46", None),
        (None, None, "9 - 46", None),
        ("indeterminate", None, "9 - 46", "unjudged_reason is None on a result flagged 'indeterminate'"),
        ("no_range", None, None, "unjudged_reason is None on a result flagged 'no_range'"),
        ("indeterminate", "other", "9 - 46", "unjudged_reason is 'other' on a result flagged 'indeterminate'"),
        ("in_range", "not_placed", "9 - 46", "unjudged_reason is 'not_placed' on a result flagged 'in_range'; it must be null"),
        (None, "no_range", None, "unjudged_reason is 'no_range' on a result flagged None; it must be null"),
        ("indeterminate", "no_range", "9 - 46", "unjudged_reason is 'no_range', the lab feed's questReferenceRange is '9 - 46'"),
        ("indeterminate", "not_placed", None, "unjudged_reason is 'not_placed', the lab feed's questReferenceRange is None"),
        ("indeterminate", "mark_conflict", "", "unjudged_reason is 'mark_conflict', the lab feed's questReferenceRange is ''"),
        ("no_range", "not_placed", None, "unjudged_reason is 'not_placed', the lab feed's questReferenceRange is None"),
        # Review r49, finding 1: a range text that only says there is no range is graded as no range sent.
        ("indeterminate", "no_range", "None given", None),
        ("indeterminate", "no_range", " n/a ", None),
        ("indeterminate", "no_range", "NOT ESTABLISHED", None),
        ("indeterminate", "no_range", chr(0x200B), None),
        ("indeterminate", "not_placed", "Not Estab.", "unjudged_reason is 'not_placed', the lab feed's questReferenceRange is 'Not Estab.'"),
        ("indeterminate", "mark_conflict", "--", "unjudged_reason is 'mark_conflict', the lab feed's questReferenceRange is '--'"),
        ("indeterminate", "no_range", "See note", "unjudged_reason is 'no_range', the lab feed's questReferenceRange is 'See note'"),
        ("indeterminate", "not_placed", "See note", None),
    ],
)
def test_the_reason_a_result_is_unjudged_is_graded_against_its_flag_and_the_feeds_range(flag: Any, reason: Any, feed_range: Any, problem: Any) -> None:
    # The page and the AI summary pick their sentence for the lab's call from this field.
    got = {"flag": flag, "unjudged_reason": reason}
    assert checks._unjudged_reason_problems("ALT/x", got, {"questReferenceRange": feed_range}) == ([] if problem is None else [f"ALT/x: {problem}"])
    assert checks._unjudged_reason_problems("ALT/x", {"flag": flag}, {"questReferenceRange": feed_range}) == []


def test_the_check_and_the_app_read_the_same_range_texts_as_no_range_sent() -> None:
    # The app's list is in app/flagging.py and the check's own is in tests/api/checks.py. They are
    # written apart, so this compares the two readings on every listed text, on texts near them,
    # and with each kind of padding on both ends.
    from app.flagging import NO_RANGE_TEXTS, says_no_range

    assert {t.upper() for t in checks.NO_RANGE_TEXTS} == set(NO_RANGE_TEXTS)
    assert set(NO_RANGE_TEXTS) == {"NONE GIVEN", "NONE", "NOT ESTAB.", "NOT ESTABLISHED", "N/A", "NA", "-", "--", "."}
    invisible = [chr(code) for code in (0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF)]
    padding = ["", " ", "\t", "\n", chr(0xA0), chr(0x3000), *invisible, " " + invisible[0] + " "]
    listed = [text for t in checks.NO_RANGE_TEXTS for text in (t, t.upper(), t.title())]
    near = ["See note", "None  given", "None given.", "n/a.", "---", "Not Estab", "9 - 46", "N" + invisible[0] + "A", chr(0x17F) + "ee", "NONE SEEN", "0"]
    for said, wanted in [("", True), *[(t, True) for t in listed], *[(t, False) for t in near]]:
        for before in padding:
            for after in padding:
                text = before + said + after
                assert says_no_range(text) is wanted, ascii(text)
                assert checks.no_range_sent(text) is wanted, ascii(text)
    assert says_no_range(None) and checks.no_range_sent(None)


def test_every_seeded_unjudged_row_carries_its_reason_and_the_check_reads_it(client: TestClient, store: Store) -> None:
    seen: set[Any] = set()
    for record in records(store):
        assert results_match_answer_key(client, record) == []
        rows = client.get(f"/members/{record.id}/results", headers={"X-Member-Id": record.id}).json()
        seen |= {(row["flag"], row["unjudged_reason"]) for row in rows}
    assert seen >= {("no_range", "no_range"), ("indeterminate", "not_placed"), ("in_range", None), (None, None)}
    assert all((flag in ("no_range", "indeterminate")) == (reason is not None) for flag, reason in seen)


def test_a_row_that_names_the_wrong_reason_fails_the_check(store: Store) -> None:
    from fastapi.responses import JSONResponse
    from starlette.middleware.base import BaseHTTPMiddleware

    app = create_app(store, faults=frozenset())

    async def wrong_reason(request: Any, call_next: Any) -> Any:
        response = await call_next(request)
        if not request.url.path.endswith("/results"):
            return response
        rows = json.loads(b"".join([chunk async for chunk in response.body_iterator]))
        return JSONResponse([{**r, "unjudged_reason": "not_placed" if r["unjudged_reason"] == "no_range" else r["unjudged_reason"]} for r in rows])

    app.add_middleware(BaseHTTPMiddleware, dispatch=wrong_reason)
    record = next(r for r in records(store) if r.label == "reviewed")
    problems = results_match_answer_key(TestClient(app), record)
    assert problems and all("unjudged_reason is 'not_placed', the lab feed's questReferenceRange is None" in p for p in problems), problems


@pytest.mark.parametrize(("member", "has_held"), [("reviewed", False), ("blocked", False), ("awaiting", True), ("drawn_after_midnight", True), ("drawn_before_midnight", True)])
def test_null_fields_are_null_exactly_while_pending(client: TestClient, store: Store, member: str, has_held: bool) -> None:
    record = next(r for r in records(store) if r.label == member)
    body = client.get(f"/members/{record.id}/results", headers={"X-Member-Id": record.id}).json()
    held = {e.result_id for e in record.expectations if e.held}
    pending = [row for row in body if record.result(row["id"]).get("testResult") is None]
    finished = [row for row in body if record.result(row["id"]).get("testResult") is not None and row["id"] not in held]
    assert pending and finished, "every seeded member has pending and finished results"
    assert bool(held) == has_held, "the members labelled reviewed and blocked are seeded with nothing held; the others have held results"
    # A held result is finished, and its value fields are null like a pending one's.
    for row in pending + [row for row in body if row["id"] in held]:
        assert all(row[f] is None for f in NULL_WHILE_PENDING), row
    for row in finished:
        assert all(row[f] is not None for f in NULL_WHILE_PENDING), row


# --- a hidden result stays hidden on every route that returns results ---------------------


def _member_ids(c: TestClient, record: MemberRecord, path: str) -> set[str]:
    body = c.get(f"/members/{record.id}{path}", headers={"X-Member-Id": record.id})
    assert body.status_code == 200, body.text
    if path == "/results":
        return {row["id"] for row in body.json()}
    return {b["id"] for q in body.json() for v in q["visits"] for b in v["biomarkerResults"]}


def _mirror(c: TestClient, record: MemberRecord, path: str) -> Any:
    resp = c.get(path, headers={"Authorization": f"Bearer {local_auth.mint(record.id)}"})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _mirror_requisition_ids(c: TestClient, record: MemberRecord) -> set[str]:
    return {b["id"] for q in _mirror(c, record, "/api/v1/requisitions") for v in q["visits"] for b in v["biomarkerResults"]}


def _report_visible_ids(c: TestClient, record: MemberRecord) -> set[str]:
    body = _mirror(c, record, "/api/v1/results-report")
    return {d["id"] for e in body["data"]["biomarkerResultsRecord"] for d in e["biomarkerResults"] if d["visible"]}


ROUTES: dict[str, Callable[[TestClient, MemberRecord], set[str]]] = {
    "/members/{id}/results": lambda c, r: _member_ids(c, r, "/results"),
    "/members/{id}/requisitions": lambda c, r: _member_ids(c, r, "/requisitions"),
    "/api/v1/requisitions": _mirror_requisition_ids,
    "/api/v1/results-report (visible: true)": _report_visible_ids,
}


def _hidden_setup() -> tuple[TestClient, MemberRecord, dict[str, Any]]:
    store = seeded_store()
    record = next(r for r in records(store) if r.label == "reviewed")
    abnormal = {e.result_id for e in record.expectations if e.expected in ABNORMAL}
    names = [(r["biomarkerName"], r.get("testResult")) for r in record.results]
    # An abnormal result the summary would name, whose name and value no other result shares.
    hidden = next(r for r in record.results if r["id"] in abnormal and names.count((r["biomarkerName"], r.get("testResult"))) == 1)
    return TestClient(create_app(store, faults=frozenset())), record, hidden


@pytest.mark.parametrize("route", list(ROUTES))
def test_a_hidden_result_is_left_out_of_every_route(route: str) -> None:
    client, record, hidden = _hidden_setup()
    before = ROUTES[route](client, record)
    assert hidden["id"] in before, "before hiding, the route must return the result"
    record.hidden_result_ids.add(hidden["id"])
    # Only the hidden result goes; everything else the route returned is still there.
    assert ROUTES[route](client, record) == before - {hidden["id"]}


def test_the_results_report_leaves_a_hidden_result_out_with_its_value() -> None:
    # The report kept the hidden draw marked visible: false, but its entry's
    # currentResult, outOfRangeType and hasNewResults were still built from that draw's value.
    client, record, hidden = _hidden_setup()
    record.hidden_result_ids.add(hidden["id"])
    body = _mirror(client, record, "/api/v1/results-report")
    entries = body["data"]["biomarkerResultsRecord"]
    assert hidden["id"] not in {e["currentResult"]["id"] for e in entries}
    assert hidden["id"] not in {d["id"] for e in entries for d in e["biomarkerResults"]}
    assert all(d["visible"] for e in entries for d in e["biomarkerResults"])


def _named_with_value(summary: str, result: dict[str, Any]) -> bool:
    return any(result["biomarkerName"] in s and result["testResult"] in s for s in summary.split(". "))


def test_a_hidden_result_is_left_out_of_the_ai_summary() -> None:
    client, record, hidden = _hidden_setup()
    h = {"X-Member-Id": record.id}
    assert _named_with_value(client.get(f"/members/{record.id}/ai-summary", headers=h).json()["summary"], hidden)
    record.hidden_result_ids.add(hidden["id"])
    assert not _named_with_value(client.get(f"/members/{record.id}/ai-summary", headers=h).json()["summary"], hidden)
