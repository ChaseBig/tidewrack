"""A 422 body and a store error repeat nothing the caller sent.

The test generation run of 2026-12-08 found both. FastAPI's own 422 body carries the rejected
value in `input`, so a header, a path part or a booking body came back to the caller in the
error, against the rule SEC-PHI-001 of this repository (error bodies carry no free text taken
from the request). The app now answers with `type`, `loc` and `msg` only.

Every request below puts one marker text wherever a caller can put text. The marker is
synthetic and must not come back.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.main import SAFE_MESSAGE_TYPES, create_app, validation_detail
from app.store import MemberRecord, Store, seeded_store

MARKER = "marker-text-7f3a"
TOKEN = "feed-test-value"
JSON = {"Content-Type": "application/json"}


@pytest.fixture(scope="module")
def store() -> Store:
    return seeded_store()


@pytest.fixture(scope="module")
def client(store: Store) -> TestClient:
    return TestClient(create_app(store, feed_token=TOKEN))


@pytest.fixture(scope="module")
def mid(store: Store) -> str:
    return store.ids()[0]


def _requests(mid: str) -> dict[str, tuple[str, str, dict[str, Any], list[tuple[str, list[Any]]]]]:
    """name -> method, path, request arguments, and the (type, loc) pairs the 422 body must have."""
    own = {"X-Member-Id": mid}
    book = f"/members/{mid}/appointments"
    return {
        "identity header too long": ("GET", f"/members/{mid}/results", {"headers": {"X-Member-Id": MARKER * 6}},
                                     [("string_too_long", ["header", "x-member-id"])]),
        "identity header missing": ("GET", f"/members/{mid}/results", {}, [("missing", ["header", "x-member-id"])]),
        "member id with a character outside the pattern": ("GET", f"/members/{MARKER}_x/results", {"headers": own},
                                                           [("string_pattern_mismatch", ["path", "member_id"])]),
        "result id with a character outside the pattern": ("GET", f"/members/{mid}/results/{MARKER}_x/history", {"headers": own},
                                                           [("string_pattern_mismatch", ["path", "result_id"])]),
        "unknown wearable metric": ("GET", f"/members/{mid}/wearables/{MARKER}", {"headers": own}, [("literal_error", ["path", "metric"])]),
        "slots with a bad lab and a bad date": ("GET", f"/members/{mid}/slots", {"headers": own, "params": {"lab_id": MARKER.upper(), "date": MARKER}},
                                                [("string_pattern_mismatch", ["query", "lab_id"]), ("date_from_datetime_parsing", ["query", "date"])]),
        "booking with text in every field and an extra one": ("POST", book, {"headers": own, "json": {"lab_id": MARKER.upper(), "start": MARKER, MARKER: MARKER}},
                                                              [("string_pattern_mismatch", ["body", "lab_id"]), ("datetime_from_date_parsing", ["body", "start"])]),
        "booking body that is not JSON": ("POST", book, {"headers": {**own, **JSON}, "content": "{" + MARKER}, [("json_invalid", ["body", 1])]),
        "booking body that is a list": ("POST", book, {"headers": {**own, **JSON}, "content": json.dumps([MARKER, {MARKER: MARKER}])},
                                        [("model_attributes_type", ["body"])]),
        "booking fields of the wrong kind": ("POST", book, {"headers": {**own, **JSON}, "content": json.dumps({"lab_id": {MARKER: MARKER}, "start": [MARKER]})},
                                             [("string_type", ["body", "lab_id"]), ("datetime_type", ["body", "start"])]),
        "idempotency key too long": ("POST", book, {"headers": {**own, **JSON, "Idempotency-Key": MARKER * 30},
                                                    "content": json.dumps({"lab_id": "lab-lincoln", "start": "2026-07-20T09:00:00+00:00"})},
                                     [("string_too_long", ["header", "idempotency-key"])]),
        "booking with an empty lab": ("POST", book, {"headers": {**own, **JSON}, "content": json.dumps({"lab_id": "", "start": "2026-07-20T09:00:00"})},
                                      [("string_too_short", ["body", "lab_id"]), ("value_error", ["body", "start"])]),
        "feed token too long": ("POST", "/feed/lab-results", {"headers": {"X-Feed-Token": MARKER * 30, **JSON}, "content": "{}"},
                                [("string_too_long", ["header", "x-feed-token"])]),
    }


NAMES = list(_requests("m"))


@pytest.mark.parametrize("name", NAMES)
def test_a_422_body_says_where_and_what_and_repeats_nothing_the_caller_sent(client: TestClient, mid: str, name: str) -> None:
    method, path, arguments, wanted = _requests(mid)[name]
    response = client.request(method, path, **arguments)
    assert response.status_code == 422, response.text
    assert MARKER not in response.text and MARKER.upper() not in response.text
    detail = response.json()["detail"]
    assert all(sorted(entry) == ["loc", "msg", "type"] for entry in detail)  # no `input`, no `ctx`, no `url`
    assert [(entry["type"], entry["loc"]) for entry in detail] == wanted
    # Each of these types keeps Pydantic's own sentence, which says what is wrong and quotes only the schema.
    assert all(entry["type"] in SAFE_MESSAGE_TYPES and entry["msg"] and entry["msg"] != "invalid value" for entry in detail)


def test_every_type_that_keeps_its_sentence_has_a_request_above() -> None:
    seen = {kind for _, _, _, wanted in _requests("m").values() for kind, _ in wanted}
    assert seen == SAFE_MESSAGE_TYPES == {
        "missing", "string_type", "string_too_short", "string_too_long", "string_pattern_mismatch", "json_invalid", "model_attributes_type",
        "datetime_type", "datetime_from_date_parsing", "date_from_datetime_parsing", "literal_error", "value_error"}


def test_the_sentence_of_this_apps_own_validator_still_reaches_the_caller(client: TestClient, mid: str) -> None:
    body = json.dumps({"lab_id": "lab-lincoln", "start": "2026-07-20T09:00:00"})
    response = client.post(f"/members/{mid}/appointments", headers={"X-Member-Id": mid, **JSON}, content=body)
    assert response.status_code == 422
    assert response.json() == {"detail": [{"type": "value_error", "loc": ["body", "start"], "msg": "Value error, start must include a UTC offset"}]}


def test_an_error_type_that_could_quote_the_input_gets_a_fixed_sentence() -> None:
    quoted = {"type": "union_tag_invalid", "loc": ("body", "kind"), "msg": f"Input tag '{MARKER}' found using 'kind' does not match", "input": MARKER,
              "ctx": {"tag": MARKER}}
    assert validation_detail(quoted) == {"type": "union_tag_invalid", "loc": ["body", "kind"], "msg": "invalid value"}
    assert "union_tag_invalid" not in SAFE_MESSAGE_TYPES and "string_too_long" in SAFE_MESSAGE_TYPES


def test_a_part_of_loc_that_is_not_shaped_like_a_field_name_is_replaced() -> None:
    odd = {"type": "missing", "loc": ("body", "rows", 3, f"{MARKER} with spaces", "ok_name"), "msg": "Field required"}
    assert validation_detail(odd) == {"type": "missing", "loc": ["body", "rows", 3, "?", "ok_name"], "msg": "Field required"}
    first = {"type": "missing", "loc": (MARKER,), "msg": "Field required"}  # the first part is the kind of request part or nothing
    assert validation_detail(first) == {"type": "missing", "loc": ["?"], "msg": "Field required"}
    assert validation_detail({}) == {"type": "invalid", "loc": [], "msg": "invalid value"}
    assert validation_detail({"type": "missing", "loc": ("body",)}) == {"type": "missing", "loc": ["body"], "msg": "invalid value"}  # no sentence given


def test_a_duplicate_member_id_is_refused_without_the_id_in_the_message(store: Store) -> None:
    record = store.get(store.ids()[0])
    assert isinstance(record, MemberRecord)
    with pytest.raises(ValueError) as refused:
        store.add(record)
    assert str(refused.value) == "duplicate member id"
    assert record.id not in str(refused.value)
