"""Lab result ingestion against the feed cases' answer key (generator/feed.py).

Each case runs on a fresh app, so one case's versions never leak into the next.
"""

from __future__ import annotations

import json
import sys
import threading
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.ingest import MAX_MESSAGE_BYTES, FeedConsumer, Version
from app.main import create_app
from app.store import MemberRecord, Store, seeded_store
from generator.feed import FeedCase, cases, message, poison
from generator.member_app import LAB_NAME, PROVIDER_ID

TOKEN = "feed-test-value"


def _setup(faults: frozenset[str] = frozenset()) -> tuple[TestClient, MemberRecord, dict[str, Any], dict[str, Any]]:
    store = seeded_store()
    record = next(store.get(i) for i in store.ids() if store.get(i).label == "reviewed")  # type: ignore[union-attr]
    assert record is not None
    finished = next(r for r in record.results if r.get("testResult") is not None and r["id"] not in record.hidden_result_ids)
    pending = next(r for r in record.results if r.get("testResult") is None)
    return TestClient(create_app(store, faults=faults, feed_token=TOKEN)), record, finished, pending


def _requisition(record: MemberRecord) -> str:
    return str(record.payload[0]["id"])


def _deliver(client: TestClient, body: bytes) -> dict[str, Any]:
    resp = client.post("/feed/lab-results", content=body, headers={"X-Feed-Token": TOKEN, "Content-Type": "application/json"})
    assert resp.status_code == 202, resp.text
    return resp.json()


def _row(client: TestClient, record: MemberRecord, result_id: str) -> dict[str, Any]:
    rows = client.get(f"/members/{record.id}/results", headers={"X-Member-Id": record.id}).json()
    return next(r for r in rows if r["id"] == result_id)


def _history(client: TestClient, record: MemberRecord, result_id: str) -> dict[str, Any]:
    resp = client.get(f"/members/{record.id}/results/{result_id}/history", headers={"X-Member-Id": record.id})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _case_names() -> list[str]:
    _, record, finished, pending = _setup()
    return [c.name for c in cases(record.id, _requisition(record), finished, pending)]


def _case(name: str) -> tuple[TestClient, MemberRecord, FeedCase]:
    client, record, finished, pending = _setup()
    case = next(c for c in cases(record.id, _requisition(record), finished, pending) if c.name == name)
    return client, record, case


@pytest.mark.parametrize("name", _case_names())
def test_each_delivery_case_ends_where_its_answer_key_says(name: str) -> None:
    client, record, case = _case(name)
    outcomes = [_deliver(client, body)["outcome"] for body in case.deliveries]
    assert outcomes == case.outcomes
    result_id = json.loads(case.deliveries[0])["result_id"]
    assert _row(client, record, result_id)["display"] == case.shown
    history = _history(client, record, result_id)
    assert history["current"]["version"] == case.current_version
    assert history["current"]["display"] == case.shown
    assert [(v["version"], v["display"]) for v in history["earlier"]] == case.earlier


def test_a_corrected_value_is_flagged_from_the_corrected_text() -> None:
    client, record, finished, _ = _setup()
    rng = finished.get("questReferenceRange")
    body = message(record.id, _requisition(record), finished, message_id="flag-1", version=2, testResult="99999", testResultOutOfRange=True)
    assert _deliver(client, body)["outcome"] == "applied"
    row = _row(client, record, finished["id"])
    assert row["display"] == "99999" and row["lab_out_of_range"] is True
    if rng and rng[0].isdigit():
        assert row["flag"] == "above"


def test_a_new_result_id_is_added_to_the_requisition() -> None:
    client, record, finished, _ = _setup()
    row = {**finished, "id": "new-result-0001"}
    assert _deliver(client, message(record.id, _requisition(record), row, message_id="new-1", version=1, status="final"))["outcome"] == "applied"
    assert _row(client, record, "new-result-0001")["display"] == finished["testResult"]


@pytest.mark.parametrize("index", range(len(poison("m", "r", {"id": "x"}))))
def test_a_poison_message_is_dead_lettered_and_changes_nothing(index: int) -> None:
    client, record, finished, _ = _setup()
    body, reason = poison(record.id, _requisition(record), finished)[index]
    before = client.get(f"/members/{record.id}/results", headers={"X-Member-Id": record.id}).json()
    handled = _deliver(client, body)
    assert handled["outcome"] == "dead_lettered" and handled["reason"].startswith(reason), handled
    letters = client.get("/feed/dead-letters", headers={"X-Feed-Token": TOKEN}).json()
    assert len(letters) == 1 and letters[0]["reason"] == handled["reason"]
    assert client.get(f"/members/{record.id}/results", headers={"X-Member-Id": record.id}).json() == before


def test_a_dead_letter_never_shows_the_lab_value() -> None:
    client, record, finished, _ = _setup()
    body = message(record.id, "no-such-requisition", finished, message_id="leak-1", version=5, testResult="31415.9", testResultOutOfRange=True)
    _deliver(client, body)
    text = client.get("/feed/dead-letters", headers={"X-Feed-Token": TOKEN}).text
    assert "31415.9" not in text and record.id not in text


@pytest.mark.parametrize(
    "bad",
    [{"testResultOutOfRange": "31415.9"}, {"version": "31415.9x"}],
    ids=["flag carries a value", "version carries a value"],
)
def test_a_schema_dead_letter_never_quotes_the_bad_input(bad: dict[str, object]) -> None:
    """The schema path builds its reason from the validation error, and that error contains the input."""
    client, record, finished, _ = _setup()
    fields: dict[str, object] = {"message_id": "leak-2", "version": 5, "testResult": "27.1", "testResultOutOfRange": False, **bad}
    body = message(record.id, _requisition(record), finished, **fields)
    assert _deliver(client, body)["outcome"] == "dead_lettered"
    letters = client.get("/feed/dead-letters", headers={"X-Feed-Token": TOKEN})
    assert letters.status_code == 200
    reasons = [d["reason"] for d in letters.json()]
    assert len(reasons) == 1 and reasons[0].startswith("schema: ")
    assert "31415.9" not in letters.text


def test_a_poison_message_does_not_block_the_next_one() -> None:
    client, record, finished, _ = _setup()
    _deliver(client, b"{not json")
    good = message(record.id, _requisition(record), finished, message_id="after-1", version=2, testResult="77.5", testResultOutOfRange=False)
    assert _deliver(client, good)["outcome"] == "applied"
    assert _row(client, record, finished["id"])["display"] == "77.5"


@pytest.mark.parametrize("headers", [{}, {"X-Feed-Token": "wrong"}, {"X-Feed-Token": ""}])
def test_the_feed_refuses_a_caller_without_the_token(headers: dict[str, str]) -> None:
    client, record, finished, _ = _setup()
    body = message(record.id, _requisition(record), finished, message_id="auth-1", version=2, testResult="1", testResultOutOfRange=False)
    assert client.post("/feed/lab-results", content=body, headers=headers).status_code == 401
    assert client.get("/feed/dead-letters", headers=headers).status_code == 401
    assert _row(client, record, finished["id"])["display"] == finished["testResult"]


def test_with_no_token_configured_the_feed_is_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LRD_FEED_TOKEN", raising=False)
    store = seeded_store()
    one, two = create_app(store, faults=frozenset()), create_app(store, faults=frozenset())
    assert one.state.feed_token != two.state.feed_token and len(one.state.feed_token) >= 32
    assert TestClient(one).post("/feed/lab-results", content=b"{}", headers={"X-Feed-Token": ""}).status_code == 401


def test_a_hidden_results_history_is_not_found() -> None:
    client, record, finished, _ = _setup()
    record.hidden_result_ids.add(finished["id"])
    resp = client.get(f"/members/{record.id}/results/{finished['id']}/history", headers={"X-Member-Id": record.id})
    assert resp.status_code == 404


def test_another_members_history_is_not_found() -> None:
    client, record, finished, _ = _setup()
    other = next(i for i in seeded_store().ids() if i != record.id)
    resp = client.get(f"/members/{record.id}/results/{finished['id']}/history", headers={"X-Member-Id": other})
    assert resp.status_code == 404


def test_the_planted_fault_lets_an_older_version_win() -> None:
    client, record, finished, _ = _setup(frozenset({"ingest_last_write_wins"}))
    newer = message(record.id, _requisition(record), finished, message_id="lww-3", version=3, testResult="3.5", testResultOutOfRange=False)
    older = message(record.id, _requisition(record), finished, message_id="lww-2", version=2, testResult="2.5", testResultOutOfRange=False)
    assert [_deliver(client, b)["outcome"] for b in (newer, older)] == ["applied", "applied"]
    assert _row(client, record, finished["id"])["display"] == "2.5"


def test_the_consumer_size_limit_is_64_kib() -> None:
    assert MAX_MESSAGE_BYTES == 65536
    consumer = FeedConsumer(seeded_store())
    assert consumer.handle(b" " * MAX_MESSAGE_BYTES).reason == "not JSON"
    assert consumer.handle(b" " * (MAX_MESSAGE_BYTES + 1)).reason == f"too large: over {MAX_MESSAGE_BYTES} bytes"


@pytest.mark.parametrize("body", [b"[]", b"1", b'"x"', b"null"], ids=["array", "number", "string", "null"])
def test_json_that_is_not_an_object_is_dead_lettered_as_a_schema_failure(body: bytes) -> None:
    """The bytes parse, so the reason is not "not JSON": the message model refuses the value at its top."""
    assert FeedConsumer(seeded_store()).handle(body).reason == "schema: message model_type"


def test_a_newer_final_keeps_the_version_it_replaces_in_history() -> None:
    """History depends on the version being replaced, not on the new message saying `corrected`."""
    client, record, finished, _ = _setup()
    seeded_text = finished["testResult"]
    body = message(record.id, _requisition(record), finished, message_id="final-2", version=2, status="final", testResult="41.5", testResultOutOfRange=False)
    assert _deliver(client, body)["outcome"] == "applied"
    history = _history(client, record, finished["id"])
    assert (history["current"]["version"], history["current"]["status"], history["current"]["display"]) == (2, "final", "41.5")
    assert [(v["version"], v["display"]) for v in history["earlier"]] == [(1, seeded_text)]


def test_a_correction_that_drops_the_unit_and_range_removes_them() -> None:
    client, record, _, _ = _setup()
    row = next(
        r for r in record.results
        if r.get("testResult") is not None and r.get("measurementUnits") and r.get("questReferenceRange") and r["id"] not in record.hidden_result_ids
    )
    seeded_unit, seeded_range = row["measurementUnits"], row["questReferenceRange"]
    body = message(
        record.id, _requisition(record), row, message_id="drop-1", version=2,
        testResult="NOT DETECTED", testResultOutOfRange=False, measurementUnits=None, questReferenceRange=None,
    )
    assert _deliver(client, body)["outcome"] == "applied"
    shown = _row(client, record, row["id"])
    assert (shown["display"], shown["unit"], shown["reference_range"]) == ("NOT DETECTED", None, None)
    history = _history(client, record, row["id"])
    assert (history["current"]["unit"], history["current"]["reference_range"]) == (None, None)
    assert [(v["unit"], v["reference_range"]) for v in history["earlier"]] == [(seeded_unit, seeded_range)]


def test_every_dead_letter_keeps_the_exact_bytes_for_replay() -> None:
    record = next(r for r in (seeded_store().get(i) for i in seeded_store().ids()) if r is not None)
    finished = next(r for r in record.results if r.get("testResult") is not None)
    unroutable = message(record.id, "no-such-requisition", finished, message_id="raw-1", version=2, testResult="12.5", testResultOutOfRange=False)
    too_large = b" " * (MAX_MESSAGE_BYTES + 1)
    bodies = [b"{not json", unroutable, too_large]
    consumer = FeedConsumer(seeded_store())
    assert [consumer.handle(b).outcome for b in bodies] == ["dead_lettered"] * 3
    assert [d.raw for d in consumer.dead_letters] == bodies


def test_an_unroutable_message_is_applied_when_replayed_after_its_member_exists() -> None:
    """A message that was never applied is not a duplicate: its id is remembered only once it is applied or stale."""
    seeded = seeded_store()
    record = next(r for r in (seeded.get(i) for i in seeded.ids()) if r is not None and r.label == "reviewed")
    finished = next(r for r in record.results if r.get("testResult") is not None)
    body = message(record.id, _requisition(record), finished, message_id="late-member-1", version=2, testResult="63.5", testResultOutOfRange=False)
    store = Store()
    consumer = FeedConsumer(store)
    first = consumer.handle(body)
    assert (first.outcome, first.reason) == ("dead_lettered", "unroutable: no such member or requisition")
    store.add(record)
    assert consumer.handle(consumer.dead_letters[0].raw).outcome == "applied"
    assert record.result(finished["id"])["testResult"] == "63.5"
    assert consumer.handle(body).outcome == "duplicate"


def test_the_dead_letter_list_keeps_every_message() -> None:
    consumer = FeedConsumer(seeded_store())
    bodies = [f"{{not json {i}".encode() for i in range(250)]
    for body in bodies:
        assert consumer.handle(body).outcome == "dead_lettered"
    assert [d.raw for d in consumer.dead_letters] == bodies


# --- review 40, code-app F1 and F2: the mirror routes after the feed changes a member's results ---


def _bearer(record: MemberRecord) -> dict[str, str]:
    from app import local_auth

    return {"Authorization": f"Bearer {local_auth.mint(record.id)}"}


def _report_entry(client: TestClient, record: MemberRecord, result_id: str) -> dict[str, Any]:
    resp = client.get("/api/v1/results-report", headers=_bearer(record))
    assert resp.status_code == 200, resp.text
    entries = resp.json()["data"]["biomarkerResultsRecord"]
    return next(e for e in entries if e["currentResult"]["id"] == result_id)


def test_a_new_result_id_is_served_by_the_requisition_routes() -> None:
    client, record, finished, _ = _setup()
    row = {**finished, "id": "new-result-0002"}
    assert _deliver(client, message(record.id, _requisition(record), row, message_id="new-2", version=1, status="final"))["outcome"] == "applied"
    listed = client.get(f"/members/{record.id}/requisitions", headers={"X-Member-Id": record.id})
    assert listed.status_code == 200, listed.text
    mirrored = client.get("/api/v1/requisitions", headers=_bearer(record))
    assert mirrored.status_code == 200, mirrored.text
    ids = [r["id"] for req in mirrored.json() for v in req["visits"] for r in v["biomarkerResults"]]
    assert "new-result-0002" in ids


def test_a_new_result_id_is_in_the_results_report() -> None:
    client, record, finished, _ = _setup()
    row = {**finished, "id": "new-result-0003"}
    assert _deliver(client, message(record.id, _requisition(record), row, message_id="new-3", version=1, status="final"))["outcome"] == "applied"
    entry = _report_entry(client, record, "new-result-0003")
    assert entry["currentResult"]["displayResult"] == finished["testResult"]


def test_the_results_report_flags_a_corrected_value_from_the_corrected_text() -> None:
    client, record, _, _ = _setup()
    rows = client.get(f"/members/{record.id}/results", headers={"X-Member-Id": record.id}).json()
    in_range = {r["id"] for r in rows if r["flag"] == "in_range"}
    finished = next(
        r for r in record.results
        if r["id"] in in_range and r["id"] not in record.hidden_result_ids and (r.get("questReferenceRange") or "")[:1].isdigit()
    )
    before = _report_entry(client, record, finished["id"])
    assert before["currentResult"]["inRange"] is True
    body = message(record.id, _requisition(record), finished, message_id="report-1", version=2, status="corrected", testResult="99999", testResultOutOfRange=True)
    assert _deliver(client, body)["outcome"] == "applied"
    assert _row(client, record, finished["id"])["flag"] == "above"
    after = _report_entry(client, record, finished["id"])
    assert after["currentResult"]["displayResult"] == "99999"
    assert after["currentResult"]["inRange"] is False
    assert after["outOfRangeType"] != before["outOfRangeType"]
    assert after["interpretation"]["classification"] != "in_range"


# --- found by the fresh review of 7e09331, findings 4 to 7 ---


def _mirrored_row(client: TestClient, record: MemberRecord, result_id: str) -> dict[str, Any]:
    resp = client.get("/api/v1/requisitions", headers=_bearer(record))
    assert resp.status_code == 200, resp.text
    return next(r for req in resp.json() for v in req["visits"] for r in v["biomarkerResults"] if r["id"] == result_id)


def test_a_new_result_row_names_the_lab_code_the_feed_sent() -> None:
    client, record, finished, _ = _setup()
    # An untiered catalog name under a new code: a code and a name the catalog does not list are withheld for a clinician.
    row = {**finished, "id": "new-result-0004", "questBiomarkerId": "00000777", "biomarkerName": "HDL Cholesterol"}
    assert _deliver(client, message(record.id, _requisition(record), row, message_id="new-4", version=1, status="final"))["outcome"] == "applied"
    assert _mirrored_row(client, record, "new-result-0004")["biomarkerLabCodes"] == [{"externalCode": "00000777", "labName": LAB_NAME, "providerId": PROVIDER_ID}]


def test_a_correction_that_changes_the_lab_code_changes_the_rows_lab_code() -> None:
    client, record, finished, _ = _setup()
    body = message(record.id, _requisition(record), finished, message_id="code-1", version=2, questBiomarkerId="00000778")
    assert _deliver(client, body)["outcome"] == "applied"
    assert _mirrored_row(client, record, finished["id"])["biomarkerLabCodes"] == [{"externalCode": "00000778", "labName": LAB_NAME, "providerId": PROVIDER_ID}]
    assert _report_entry(client, record, finished["id"])["questBiomarkerId"] == "00000778"


def test_a_correction_that_keeps_the_lab_code_keeps_the_rows_lab_codes() -> None:
    client, record, finished, _ = _setup()
    finished["biomarkerLabCodes"].append({"externalCode": "LEGACY-1", "labName": LAB_NAME, "providerId": PROVIDER_ID})  # the store's own row
    seeded_codes = json.loads(json.dumps(finished["biomarkerLabCodes"]))
    assert len(seeded_codes) == 2
    body = message(record.id, _requisition(record), finished, message_id="code-2", version=2, testResult="41.5", testResultOutOfRange=False)
    assert _deliver(client, body)["outcome"] == "applied"
    assert _mirrored_row(client, record, finished["id"])["biomarkerLabCodes"] == seeded_codes


def test_a_new_rows_created_at_is_the_arrival_time_in_utc_to_the_second() -> None:
    store = seeded_store()
    record = next(r for r in (store.get(i) for i in store.ids()) if r is not None and r.label == "reviewed")
    finished = next(r for r in record.results if r.get("testResult") is not None)
    arrival = datetime(2026, 12, 8, 21, 5, 7, 299674, tzinfo=timezone(timedelta(hours=-6)))
    consumer = FeedConsumer(store, clock=lambda: arrival)
    row = {**finished, "id": "new-result-0005"}
    assert consumer.handle(message(record.id, _requisition(record), row, message_id="new-5", version=1, status="final")).outcome == "applied"
    assert record.result("new-result-0005")["createdAt"] == "2026-12-09T03:05:07Z"
    assert len(finished["createdAt"]) == len("2026-12-09T03:05:07Z")


def test_a_result_id_that_belongs_to_another_requisition_is_dead_lettered() -> None:
    """Review 40 code-app F5. A result id names one result of one requisition. The same id arriving
    for another requisition was stored as a second row, and the real result's next correction was then stale."""
    store = seeded_store()
    record = next(r for r in (store.get(i) for i in store.ids()) if r is not None and r.label == "reviewed")
    finished = next(r for r in record.results if r.get("testResult") is not None and r["id"] not in record.hidden_result_ids)
    original = finished["testResult"]
    second = json.loads(json.dumps(record.payload[0]))
    second["id"] = "req-second"
    for visit in second["visits"]:
        visit["biomarkerResults"] = []
    record.payload.append(second)
    consumer = FeedConsumer(store)
    stray = consumer.handle(message(record.id, "req-second", finished, message_id="stray-1", version=2, testResult="556", testResultOutOfRange=True))
    assert (stray.outcome, stray.reason) == ("dead_lettered", "unroutable: result id belongs to another requisition")
    assert [r["testResult"] for r in record.results if r["id"] == finished["id"]] == [original]
    real = consumer.handle(message(record.id, _requisition(record), finished, message_id="real-1", version=2, testResult="28.5", testResultOutOfRange=False))
    assert real.outcome == "applied"
    assert [r["testResult"] for r in record.results if r["id"] == finished["id"]] == ["28.5"]


# --- found by the fresh review of c2a9dc7 (reviews r42), findings 2, 4 and 9 ---


def test_a_new_row_is_complete_at_the_moment_it_is_listed() -> None:
    """The member routes read the payload on other threads. A row listed before it had its
    lab codes made GET /members/{id}/requisitions fail validation for a reader in that window."""
    from contracts.member_app import validate_requisitions

    store = seeded_store()
    record = next(r for r in (store.get(i) for i in store.ids()) if r is not None and r.label == "reviewed")
    finished = next(r for r in record.results if r.get("testResult") is not None)
    seen: list[list[dict[str, Any]]] = []

    class Watched(list):  # type: ignore[type-arg]
        def append(self, row: Any) -> None:
            super().append(row)
            seen.append(json.loads(json.dumps(record.payload)))

    visit = record.payload[0]["visits"][0]
    visit["biomarkerResults"] = Watched(visit["biomarkerResults"])
    row = {**finished, "id": "new-result-0006"}
    assert FeedConsumer(store).handle(message(record.id, _requisition(record), row, message_id="new-6", version=1, status="final")).outcome == "applied"
    assert len(seen) == 1
    validate_requisitions(seen[0])
    listed = next(r for r in seen[0][0]["visits"][0]["biomarkerResults"] if r["id"] == "new-result-0006")
    assert listed == record.result("new-result-0006")


def test_another_members_result_id_is_dead_lettered_over_the_feed_route() -> None:
    client, record, finished, _ = _setup()
    store = seeded_store()
    other = next(r for r in (store.get(i) for i in store.ids()) if r is not None and r.id != record.id)
    theirs = next(r for r in other.results if r.get("testResult") is not None)
    assert theirs["id"] not in {r["id"] for r in record.results}
    before = client.get(f"/members/{record.id}/results", headers={"X-Member-Id": record.id}).json()
    handled = _deliver(client, message(record.id, _requisition(record), {**finished, "id": theirs["id"]}, message_id="cross-1", version=2, testResult="31415.9"))
    assert (handled["outcome"], handled["reason"]) == ("dead_lettered", "unroutable: result id belongs to another requisition")
    assert client.get(f"/members/{record.id}/results", headers={"X-Member-Id": record.id}).json() == before
    letters = client.get("/feed/dead-letters", headers={"X-Feed-Token": TOKEN}).text
    assert "31415.9" not in letters and theirs["id"] not in letters and record.id not in letters


def test_a_clock_without_a_utc_offset_is_refused() -> None:
    store = seeded_store()
    record = next(r for r in (store.get(i) for i in store.ids()) if r is not None and r.label == "reviewed")
    finished = next(r for r in record.results if r.get("testResult") is not None)
    consumer = FeedConsumer(store, clock=lambda: datetime(2026, 12, 8, 21, 5, 7))
    with pytest.raises(ValueError, match="UTC offset"):
        consumer.handle(message(record.id, _requisition(record), {**finished, "id": "new-result-0007"}, message_id="new-7", version=1, status="final"))
    assert "new-result-0007" not in {r["id"] for r in record.results}


# --- found by the review of abeb099 (reviews r43), findings 1 to 9, and r42 mutant M25 ---

IN_USE = "unroutable: result id belongs to another requisition"


def _reviewed(store: Store) -> MemberRecord:
    return next(r for r in (store.get(i) for i in store.ids()) if r is not None and r.label == "reviewed")


def _first_finished(record: MemberRecord) -> dict[str, Any]:
    return next(r for r in record.results if r.get("testResult") is not None and r["id"] not in record.hidden_result_ids)


def _other(store: Store, record: MemberRecord) -> MemberRecord:
    return next(r for r in (store.get(i) for i in store.ids()) if r is not None and r.id != record.id)


def _owners(store: Store, result_id: str) -> list[str]:
    """The member id of every stored row under this result id, one entry per row."""
    return [m for m in store.ids() for r in store.get(m).results if r["id"] == result_id]  # type: ignore[union-attr]


def _new(record: MemberRecord, row: dict[str, Any], result_id: str, message_id: str) -> bytes:
    return message(record.id, _requisition(record), {**row, "id": result_id}, message_id=message_id, version=1, status="final")


def _watch_replacements(record: MemberRecord, result_id: str) -> list[list[dict[str, Any]]]:
    """Swap in a result list that copies the whole payload each time one of its rows is replaced."""
    seen: list[list[dict[str, Any]]] = []

    class Watched(list):  # type: ignore[type-arg]
        def __setitem__(self, index: Any, row: Any) -> None:
            super().__setitem__(index, row)
            seen.append(json.loads(json.dumps(record.payload)))

    visit = next(v for req in record.payload for v in req["visits"] if any(r["id"] == result_id for r in v["biomarkerResults"]))
    visit["biomarkerResults"] = Watched(visit["biomarkerResults"])
    return seen


def test_a_correction_replaces_the_row_and_leaves_the_one_a_reader_has_as_it_was() -> None:
    """A member route takes a row from the list once and then reads its fields one at a time. A
    correction that changed that same row served the new value beside the old range to a reader
    in between. The corrected row is a new row put in the list in one step."""
    store = seeded_store()
    record = _reviewed(store)
    finished = _first_finished(record)
    order = [r["id"] for r in record.results]
    held = record.result(finished["id"])
    as_read = json.loads(json.dumps(held))
    seen = _watch_replacements(record, finished["id"])
    body = message(
        record.id, _requisition(record), finished, message_id="swap-1", version=2,
        testResult="41.5", measurementUnits="swapped", questReferenceRange="40 - 43", questBiomarkerId="00000779", testResultOutOfRange=True,
    )
    assert FeedConsumer(store).handle(body).outcome == "applied"
    assert held == as_read
    now = record.result(finished["id"])
    assert now is not held
    assert (now["testResult"], now["measurementUnits"], now["questReferenceRange"], now["questBiomarkerId"], now["testResultOutOfRange"]) == (
        "41.5", "swapped", "40 - 43", "00000779", True,
    )
    assert now["biomarkerLabCodes"] == [{"externalCode": "00000779", "labName": LAB_NAME, "providerId": PROVIDER_ID}]
    assert now["createdAt"] == as_read["createdAt"]
    assert [r["id"] for r in record.results] == order
    assert len(seen) == 1
    assert next(r for req in seen[0] for v in req["visits"] for r in v["biomarkerResults"] if r["id"] == finished["id"]) == now


def test_a_correction_that_keeps_the_lab_code_leaves_the_row_a_reader_has_as_it_was() -> None:
    store = seeded_store()
    record = _reviewed(store)
    finished = _first_finished(record)
    held = record.result(finished["id"])
    as_read = json.loads(json.dumps(held))
    body = message(record.id, _requisition(record), finished, message_id="swap-2", version=2, testResult="41.5", testResultOutOfRange=False)
    assert FeedConsumer(store).handle(body).outcome == "applied"
    assert held == as_read
    assert record.result(finished["id"])["testResult"] == "41.5"
    assert record.result(finished["id"])["biomarkerLabCodes"] == as_read["biomarkerLabCodes"]


@pytest.mark.parametrize("kind", ["finished", "pending"])
@pytest.mark.parametrize("owner_position", [0, -1], ids=["first member of the store", "last member of the store"])
def test_a_result_id_of_any_other_member_is_dead_lettered_and_kept_for_replay(owner_position: int, kind: str) -> None:
    store = seeded_store()
    record = _reviewed(store)
    owner = store.get(store.ids()[owner_position])
    assert owner is not None and owner.id != record.id
    theirs = next(r for r in owner.results if (r.get("testResult") is None) is (kind == "pending"))
    assert theirs["id"] not in {r["id"] for r in record.results}
    rows_before = json.loads(json.dumps(record.payload))
    consumer = FeedConsumer(store)
    body = message(record.id, _requisition(record), {**_first_finished(record), "id": theirs["id"]}, message_id="cross-2", version=2, testResult="31415.9")
    handled = consumer.handle(body)
    assert (handled.outcome, handled.reason) == ("dead_lettered", IN_USE)
    assert [(d.reason, d.raw) for d in consumer.dead_letters] == [(IN_USE, body)]
    assert record.payload == rows_before


def test_a_result_id_under_a_second_requisition_is_kept_in_the_dead_letter_list_with_its_reason() -> None:
    store = seeded_store()
    record = _reviewed(store)
    finished = _first_finished(record)
    second = json.loads(json.dumps(record.payload[0]))
    second["id"] = "req-second"
    for visit in second["visits"]:
        visit["biomarkerResults"] = []
    record.payload.append(second)
    consumer = FeedConsumer(store)
    body = message(record.id, "req-second", finished, message_id="stray-2", version=2, testResult="556", testResultOutOfRange=True)
    assert consumer.handle(body).outcome == "dead_lettered"
    assert [(d.reason, d.raw) for d in consumer.dead_letters] == [(IN_USE, body)]


def test_a_result_id_the_feed_added_is_in_use_for_every_other_member_and_still_takes_its_own_correction() -> None:
    store = seeded_store()
    record = _reviewed(store)
    other = next(r for r in (store.get(i) for i in store.ids()) if r is not None and r.id != record.id)
    consumer = FeedConsumer(store)
    row = {**_first_finished(record), "id": "new-result-0008"}
    assert consumer.handle(message(record.id, _requisition(record), row, message_id="new-8", version=1, status="final")).outcome == "applied"
    taken = consumer.handle(message(other.id, _requisition(other), row, message_id="new-8-other", version=1, status="final"))
    assert (taken.outcome, taken.reason) == ("dead_lettered", IN_USE)
    assert "new-result-0008" not in {r["id"] for r in other.results}
    corrected = consumer.handle(message(record.id, _requisition(record), row, message_id="new-8-v2", version=2, testResult="19.5"))
    assert corrected.outcome == "applied"
    assert [r["testResult"] for r in record.results if r["id"] == "new-result-0008"] == ["19.5"]
    again = consumer.handle(message(other.id, _requisition(other), row, message_id="new-8-other-2", version=3, status="final"))
    assert (again.outcome, again.reason) == ("dead_lettered", IN_USE)


def test_a_dead_lettered_result_id_is_not_in_use() -> None:
    """An id that only ever arrived in a message that was dead-lettered names no stored row."""
    store = seeded_store()
    record = _reviewed(store)
    other = next(r for r in (store.get(i) for i in store.ids()) if r is not None and r.id != record.id)
    consumer = FeedConsumer(store)
    row = {**_first_finished(record), "id": "new-result-0009"}
    lost = consumer.handle(message(record.id, "no-such-requisition", row, message_id="new-9", version=1, status="final"))
    assert (lost.outcome, lost.reason) == ("dead_lettered", "unroutable: no such member or requisition")
    assert consumer.handle(message(other.id, _requisition(other), row, message_id="new-9-other", version=1, status="final")).outcome == "applied"
    assert "new-result-0009" in {r["id"] for r in other.results}


def test_a_member_added_to_the_store_after_the_first_new_result_has_its_result_ids_in_use() -> None:
    seeded = seeded_store()
    record = _reviewed(seeded)
    late = next(r for r in (seeded.get(i) for i in seeded.ids()) if r is not None and r.id != record.id)
    store = Store()
    store.add(record)
    consumer = FeedConsumer(store)
    finished = _first_finished(record)
    first = consumer.handle(message(record.id, _requisition(record), {**finished, "id": "new-result-0010"}, message_id="new-10", version=1, status="final"))
    assert first.outcome == "applied"
    store.add(late)
    theirs = late.results[0]["id"]
    handled = consumer.handle(message(record.id, _requisition(record), {**finished, "id": theirs}, message_id="new-10-late", version=1, status="final"))
    assert (handled.outcome, handled.reason) == ("dead_lettered", IN_USE)


def test_a_new_result_id_is_looked_up_without_reading_the_rows_of_the_other_members_again() -> None:
    """The check for an id in use ran over every stored row of every member, under the consumer's
    lock, for each new id. The rows of the members a message does not name are read for the first
    new id on the store and not again, whichever consumer on the store gets the next one."""
    store = seeded_store()
    record = _reviewed(store)
    finished = _first_finished(record)
    reads: list[str] = []

    def counted(owner: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        class Counted(list):  # type: ignore[type-arg]
            def __iter__(self) -> Any:
                reads.append(owner)
                return super().__iter__()

            def __getitem__(self, index: Any) -> Any:
                reads.append(owner)
                return super().__getitem__(index)

        return Counted(rows)

    others = [r for r in (store.get(i) for i in store.ids()) if r is not None and r.id != record.id]
    for member in others:
        for req in member.payload:
            for visit in req["visits"]:
                visit["biomarkerResults"] = counted(member.id, visit["biomarkerResults"])
    one, two = FeedConsumer(store), FeedConsumer(store)
    assert one.handle(_new(record, finished, "new-result-0011", "new-11")).outcome == "applied"
    assert set(reads) == {member.id for member in others}
    reads.clear()
    for n, consumer in ((12, one), (13, two), (14, one)):
        assert consumer.handle(_new(record, finished, f"new-result-00{n}", f"new-{n}")).outcome == "applied"
    taken = two.handle(_new(record, finished, others[-1].results[0]["id"], "new-11-theirs"))
    assert (taken.outcome, taken.reason) == ("dead_lettered", IN_USE)
    assert reads == [others[-1].id]  # the one read is this test's own, for the id it sent


class _NoOffset(tzinfo):
    """A tzinfo that names no offset. Python treats a datetime carrying it as naive."""

    def utcoffset(self, dt: Any) -> None:
        return None

    def dst(self, dt: Any) -> None:
        return None

    def tzname(self, dt: Any) -> str:
        return "no offset"


def test_a_clock_whose_time_zone_gives_no_offset_is_refused() -> None:
    store = seeded_store()
    record = _reviewed(store)
    consumer = FeedConsumer(store, clock=lambda: datetime(2026, 12, 8, 21, 5, 7, tzinfo=_NoOffset()))
    row = {**_first_finished(record), "id": "new-result-0014"}
    with pytest.raises(ValueError, match="UTC offset"):
        consumer.handle(message(record.id, _requisition(record), row, message_id="new-14", version=1, status="final"))
    assert "new-result-0014" not in {r["id"] for r in record.results}


def test_a_message_refused_for_its_clock_is_applied_when_delivered_again_with_a_good_clock() -> None:
    """The refusal leaves nothing behind: the message id is not remembered and no version is recorded,
    so the same delivery is neither a duplicate nor stale once the clock is right."""
    store = seeded_store()
    record = _reviewed(store)
    times = [datetime(2026, 12, 8, 21, 5, 7), datetime(2026, 12, 8, 21, 5, 7, tzinfo=timezone.utc)]
    consumer = FeedConsumer(store, clock=lambda: times.pop(0))
    row = {**_first_finished(record), "id": "new-result-0015"}
    body = message(record.id, _requisition(record), row, message_id="new-15", version=1, status="final")
    with pytest.raises(ValueError, match="UTC offset"):
        consumer.handle(body)
    assert consumer.current(record.id, {"id": "new-result-0015"}).version == 0
    assert consumer.dead_letters == []
    again = consumer.handle(body)
    assert (again.outcome, again.reason) == ("applied", None)
    assert record.result("new-result-0015")["createdAt"] == "2026-12-08T21:05:07Z"
    assert consumer.handle(body).outcome == "duplicate"


def test_a_correction_that_fails_part_way_leaves_no_history_entry_behind() -> None:
    """A stored row whose lab codes are malformed makes the correction raise. Each redelivery used to
    add the replaced version to the history again."""
    store = seeded_store()
    record = _reviewed(store)
    finished = _first_finished(record)
    stored_codes = finished["biomarkerLabCodes"]
    finished["biomarkerLabCodes"] = ["not a lab code"]  # the store's own row; the feed cannot write this
    consumer = FeedConsumer(store)
    body = message(record.id, _requisition(record), finished, message_id="broken-1", version=2, testResult="41.5", testResultOutOfRange=False)
    for _ in range(3):
        with pytest.raises(AttributeError):
            consumer.handle(body)
        assert consumer.history(record.id, finished["id"]) == []
        assert consumer.current(record.id, record.result(finished["id"])).version == 1
        assert record.result(finished["id"])["testResult"] == finished["testResult"]
    record.result(finished["id"])["biomarkerLabCodes"] = stored_codes
    assert consumer.handle(body).outcome == "applied"
    assert [v.version for v in consumer.history(record.id, finished["id"])] == [1]


def test_a_correction_under_the_second_code_a_row_lists_keeps_the_rows_lab_codes() -> None:
    store = seeded_store()
    record = _reviewed(store)
    finished = _first_finished(record)
    finished["biomarkerLabCodes"].append({"externalCode": "LEGACY-1", "labName": LAB_NAME, "providerId": PROVIDER_ID})  # the store's own row
    stored_codes = json.loads(json.dumps(finished["biomarkerLabCodes"]))
    assert [c["externalCode"] for c in stored_codes][1] == "LEGACY-1"
    body = message(record.id, _requisition(record), finished, message_id="code-3", version=2, questBiomarkerId="LEGACY-1")
    assert FeedConsumer(store).handle(body).outcome == "applied"
    assert record.result(finished["id"])["biomarkerLabCodes"] == stored_codes
    assert record.result(finished["id"])["questBiomarkerId"] == "LEGACY-1"


# --- found by the review of 5606640 (reviews r46), findings 1, 3, 4 and 5 ---


def test_a_result_id_one_consumer_added_is_in_use_for_a_second_consumer_on_the_same_store() -> None:
    """Each consumer kept its own ids in use. A second consumer on the store did not know a row the
    first one had added, and stored the same id under another member."""
    store = seeded_store()
    record = _reviewed(store)
    other = _other(store, record)
    row = _first_finished(record)
    one, two = FeedConsumer(store), FeedConsumer(store)
    assert two.handle(_new(record, row, "new-result-0016", "new-16")).outcome == "applied"  # the second consumer has looked an id up before
    assert one.handle(_new(record, row, "new-result-0017", "new-17")).outcome == "applied"
    body = _new(other, row, "new-result-0017", "new-17-other")
    taken = two.handle(body)
    assert (taken.outcome, taken.reason) == ("dead_lettered", IN_USE)
    assert [(d.reason, d.raw) for d in two.dead_letters] == [(IN_USE, body)]
    assert _owners(store, "new-result-0017") == [record.id]


def test_a_result_id_added_through_one_app_is_dead_lettered_by_a_second_app_on_the_same_store() -> None:
    store = seeded_store()
    record = _reviewed(store)
    other = _other(store, record)
    row = _first_finished(record)
    one, two = (TestClient(create_app(store, faults=frozenset(), feed_token=TOKEN)) for _ in range(2))
    assert _deliver(two, _new(record, row, "new-result-0018", "new-18"))["outcome"] == "applied"
    assert _deliver(one, _new(record, row, "new-result-0019", "new-19"))["outcome"] == "applied"
    taken = _deliver(two, _new(other, row, "new-result-0019", "new-19-other"))
    assert (taken["outcome"], taken["reason"]) == ("dead_lettered", IN_USE)
    assert _owners(store, "new-result-0019") == [record.id]


def test_two_consumers_delivering_one_new_result_id_for_two_members_at_once_store_it_once() -> None:
    store = seeded_store()
    record = _reviewed(store)
    other = _other(store, record)
    row = _first_finished(record)
    one, two = FeedConsumer(store), FeedConsumer(store)
    for n, consumer in enumerate((one, two)):
        assert consumer.handle(_new(record, row, f"warm-result-{n}", f"warm-{n}")).outcome == "applied"
    rounds = 200

    def deliver(consumer: FeedConsumer, body: bytes, start: threading.Barrier, handled: list[Any]) -> None:
        start.wait()
        handled.append(consumer.handle(body))

    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        for n in range(rounds):
            result_id = f"race-result-{n:04d}"
            start = threading.Barrier(2)
            handled: list[Any] = []
            threads = [
                threading.Thread(target=deliver, args=(one, _new(record, row, result_id, f"race-a-{n}"), start, handled)),
                threading.Thread(target=deliver, args=(two, _new(other, row, result_id, f"race-b-{n}"), start, handled)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            assert sorted((h.outcome, h.reason) for h in handled) == [("applied", None), ("dead_lettered", IN_USE)], result_id
            assert len(_owners(store, result_id)) == 1, result_id
    finally:
        sys.setswitchinterval(interval)
    assert len(one.dead_letters) + len(two.dead_letters) == rounds


def test_a_result_id_another_consumer_stores_between_the_check_and_the_new_row_is_dead_lettered() -> None:
    """The consumer reads its clock after it has found the id free. A second consumer stores the id
    for another member at that moment, so the first one must find the id taken when it adds its row."""
    store = seeded_store()
    record = _reviewed(store)
    other = _other(store, record)
    row = _first_finished(record)
    two = FeedConsumer(store)
    landed: list[str] = []

    def clock() -> datetime:
        landed.append(two.handle(_new(other, row, "new-result-0020", "new-20-other")).outcome)
        return datetime(2026, 12, 8, 21, 5, 7, tzinfo=timezone.utc)

    one = FeedConsumer(store, clock=clock)
    body = _new(record, row, "new-result-0020", "new-20")
    lost = one.handle(body)
    assert landed == ["applied"]
    assert (lost.outcome, lost.reason) == ("dead_lettered", IN_USE)
    assert [(d.reason, d.raw) for d in one.dead_letters] == [(IN_USE, body)]
    assert _owners(store, "new-result-0020") == [other.id]
    assert one.current(record.id, {"id": "new-result-0020"}).version == 0
    again = one.handle(body)
    assert (again.outcome, again.reason) == ("dead_lettered", IN_USE)
    assert landed == ["applied"]


def test_a_member_added_with_a_result_id_already_stored_is_accepted_and_the_id_stays_in_use() -> None:
    """The store does not refuse such a member. Its ids, the shared one included, are in use from then on."""
    seeded = seeded_store()
    record = _reviewed(seeded)
    late, third = [r for r in (seeded.get(i) for i in seeded.ids()) if r is not None and r.id != record.id][:2]
    store = Store()
    store.add(record)
    store.add(third)
    consumer = FeedConsumer(store)
    row = _first_finished(record)
    shared, theirs = late.results[0]["id"], late.results[1]["id"]
    assert consumer.handle(_new(record, row, shared, "new-21")).outcome == "applied"
    store.add(late)
    assert sorted(_owners(store, shared)) == sorted([record.id, late.id])
    for n, result_id in enumerate((shared, theirs)):
        taken = consumer.handle(_new(third, row, result_id, f"new-21-third-{n}"))
        assert (taken.outcome, taken.reason) == ("dead_lettered", IN_USE)
    assert sorted(_owners(store, shared)) == sorted([record.id, late.id])
    assert _owners(store, theirs) == [late.id]


def test_the_history_route_reads_the_current_version_and_the_earlier_ones_in_one_step(monkeypatch: pytest.MonkeyPatch) -> None:
    """The route took the consumer's lock twice, once for the current version and once for the
    earlier ones. A correction applied between the two listed the current version among the earlier ones."""
    store = seeded_store()
    record = _reviewed(store)
    finished = _first_finished(record)
    landed: list[str] = []
    reads_during_the_request: list[int] = []  # one entry per read of the result while the history request runs
    original = FeedConsumer.versions

    def correction_lands_after_the_history_read(self: FeedConsumer, member_id: str, result: dict[str, Any]) -> tuple[Version, list[Version]]:
        read = original(self, member_id, result)
        if result["id"] == finished["id"] and armed:
            reads_during_the_request.append(1)
            # The member's view reads this result first and the history route second; the correction lands the moment the
            # history's read returns, where another request thread can take the lock.
            if len(reads_during_the_request) == 2:
                landed.append(self.handle(third).outcome)
        return read

    armed = False
    monkeypatch.setattr(FeedConsumer, "versions", correction_lands_after_the_history_read)
    api = create_app(store, faults=frozenset(), feed_token=TOKEN)
    client = TestClient(api)
    second = message(record.id, _requisition(record), finished, message_id="hist-2", version=2, testResult="2.5", testResultOutOfRange=False)
    third = message(record.id, _requisition(record), finished, message_id="hist-3", version=3, testResult="3.5", testResultOutOfRange=False)
    assert _deliver(client, second)["outcome"] == "applied"
    armed = True
    during = _history(client, record, finished["id"])
    armed = False
    assert landed == ["applied"]
    assert (during["current"]["version"], during["current"]["display"]) == (2, "2.5")
    assert [(v["version"], v["display"]) for v in during["earlier"]] == [(1, finished["testResult"])]
    after = _history(client, record, finished["id"])
    assert (after["current"]["version"], after["current"]["display"]) == (3, "3.5")
    assert [(v["version"], v["display"]) for v in after["earlier"]] == [(1, finished["testResult"]), (2, "2.5")]


def test_a_correction_whose_row_cannot_be_put_in_the_list_leaves_no_history_entry_behind() -> None:
    """The replaced version was added to the history before the new row was put in the list, so a
    list that refused the row left one history entry for each delivery."""
    store = seeded_store()
    record = _reviewed(store)
    finished = _first_finished(record)

    class Refusing(list):  # type: ignore[type-arg]
        def __setitem__(self, index: Any, row: Any) -> None:
            raise MemoryError("no room")

    visit = next(v for req in record.payload for v in req["visits"] if any(r["id"] == finished["id"] for r in v["biomarkerResults"]))
    rows = visit["biomarkerResults"]
    visit["biomarkerResults"] = Refusing(rows)
    consumer = FeedConsumer(store)
    body = message(record.id, _requisition(record), finished, message_id="refused-1", version=2, testResult="41.5", testResultOutOfRange=False)
    for _ in range(3):
        with pytest.raises(MemoryError):
            consumer.handle(body)
        assert consumer.history(record.id, finished["id"]) == []
        assert consumer.current(record.id, record.result(finished["id"])).version == 1
        assert record.result(finished["id"])["testResult"] == finished["testResult"]
    visit["biomarkerResults"] = rows
    assert consumer.handle(body).outcome == "applied"
    assert [v.version for v in consumer.history(record.id, finished["id"])] == [1]
    assert consumer.handle(body).outcome == "duplicate"


def test_the_store_adds_a_row_under_a_free_result_id_and_refuses_a_second_row_under_it() -> None:
    store = seeded_store()
    record = _reviewed(store)
    other = _other(store, record)
    row = {**_first_finished(record), "id": "new-result-0022"}
    mine, theirs = (m.payload[0]["visits"][0]["biomarkerResults"] for m in (record, other))
    listed = [r["id"] for r in theirs]
    assert store.result_id_in_use("new-result-0022") is False
    assert store.add_result(mine, row) is True
    assert store.result_id_in_use("new-result-0022") is True
    assert store.add_result(theirs, dict(row)) is False
    assert [r["id"] for r in theirs] == listed
    assert _owners(store, "new-result-0022") == [record.id]


# --- found by the review of 15c4e84 (reviews r48), findings 1 and 3 ---


class _SaysWhenWaitedFor:
    """Stands in for the store's lock. It sets `waited` when a thread finds the lock taken, before
    that thread starts to wait for it."""

    def __init__(self, lock: Any, waited: threading.Event) -> None:
        self._lock = lock
        self._waited = waited

    def __enter__(self) -> Any:
        if not self._lock.acquire(blocking=False):
            self._waited.set()
            self._lock.acquire()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._lock.release()


def test_a_second_consumer_that_arrives_while_the_store_appends_a_new_row_waits_and_is_refused() -> None:
    """The store checks the id and appends the row under its lock. A second consumer that sends the
    same id for another member at the moment of the first one's append has to wait at that lock.
    Without the lock in add_result it finds the id free and stores a second row under it."""
    store = seeded_store()
    record = _reviewed(store)
    other = _other(store, record)
    row = _first_finished(record)
    one, two = FeedConsumer(store), FeedConsumer(store)
    settled = threading.Event()  # the second consumer is waiting at the store's lock, or has finished
    store._lock = _SaysWhenWaitedFor(store._lock, settled)  # type: ignore[assignment]
    second: list[Any] = []
    waiting_at_append: list[bool] = []
    threads: list[threading.Thread] = []

    def late() -> None:
        try:
            second.append(two.handle(_new(other, row, "new-result-0023", "new-23-other")))
        finally:
            settled.set()

    class AtAppend(list):  # type: ignore[type-arg]
        def append(self, item: Any) -> None:
            thread = threading.Thread(target=late)
            threads.append(thread)
            thread.start()
            assert settled.wait(30)
            waiting_at_append.append(second == [])
            super().append(item)

    visit = record.payload[0]["visits"][0]
    visit["biomarkerResults"] = AtAppend(visit["biomarkerResults"])
    first = one.handle(_new(record, row, "new-result-0023", "new-23"))
    assert len(threads) == 1
    threads[0].join(30)
    assert not threads[0].is_alive()
    assert waiting_at_append == [True]
    assert (first.outcome, first.reason) == ("applied", None)
    assert [(h.outcome, h.reason) for h in second] == [("dead_lettered", IN_USE)]
    assert _owners(store, "new-result-0023") == [record.id]


def test_result_ids_already_in_use_stay_in_use_after_another_member_is_added() -> None:
    """Adding a member reads that member's rows into the ids in use. The ids read before it, a
    seeded row's and one the feed added, are still refused for every other member."""
    seeded = seeded_store()
    record = _reviewed(seeded)
    second, late = [r for r in (seeded.get(i) for i in seeded.ids()) if r is not None and r.id != record.id][:2]
    store = Store()
    store.add(record)
    store.add(second)
    consumer = FeedConsumer(store)
    row = _first_finished(record)
    assert consumer.handle(_new(record, row, "new-result-0024", "new-24")).outcome == "applied"
    store.add(late)
    for n, (sender, result_id) in enumerate(((second, "new-result-0024"), (late, "new-result-0024"), (late, row["id"]), (second, row["id"]))):
        taken = consumer.handle(_new(sender, row, result_id, f"new-24-taken-{n}"))
        assert (taken.outcome, taken.reason) == ("dead_lettered", IN_USE), (n, result_id)
    assert store.result_id_in_use(second.results[0]["id"]) is True
    assert _owners(store, "new-result-0024") == [record.id]
    assert _owners(store, row["id"]) == [record.id]


def test_a_member_refused_as_a_duplicate_does_not_put_its_result_ids_in_use() -> None:
    """A second record under a stored member's id is refused. Its rows are not read: an id only the
    refused record has is still free, and the feed can add it."""
    store = seeded_store()
    record = _reviewed(store)
    row = _first_finished(record)
    payload = json.loads(json.dumps(record.payload))
    payload[0]["visits"][0]["biomarkerResults"].append({**row, "id": "new-result-0025"})
    refused = MemberRecord(record.id, record.sex, payload, record.expectations, record.requisitions)
    assert "new-result-0025" in {r["id"] for r in refused.results}
    with pytest.raises(ValueError, match="duplicate member id"):
        store.add(refused)
    assert store.get(record.id) is record
    assert store.result_id_in_use("new-result-0025") is False
    consumer = FeedConsumer(store)
    assert consumer.handle(_new(record, row, "new-result-0025", "new-25")).outcome == "applied"
    assert _owners(store, "new-result-0025") == [record.id]
