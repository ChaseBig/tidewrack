"""Trace assertions: the spans a request produces, and no PHI on any of them.

Spans go to an in-memory exporter. The PHI rule is checked against the member's own data
from the generator: the member id, the patient's name and contact details, every result id,
result text and biomarker name. None may appear in a span name or attribute.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.main import create_app
from app.scheduling import FakeLabPartner
from app.store import MemberRecord, Store, seeded_store
from app.tracing import span
from app.tracing_export import EXPORT_ATTRIBUTES, AllowlistProcessor
from generator.feed import message
from tests.api.critical_checks import GLUCOSE, GLUCOSE_P1, Run, bench

RAW = InMemorySpanExporter()  # every span as recorded
EXPORTER = InMemorySpanExporter()  # what a deployment exports, through the allowlist


@pytest.fixture(scope="module", autouse=True)
def provider() -> Iterator[None]:
    current = trace.get_tracer_provider()
    if not isinstance(current, TracerProvider):
        current = TracerProvider()
        trace.set_tracer_provider(current)
    current.add_span_processor(SimpleSpanProcessor(RAW))
    current.add_span_processor(AllowlistProcessor(SimpleSpanProcessor(EXPORTER)))
    yield


@pytest.fixture
def spans() -> Iterator[InMemorySpanExporter]:
    EXPORTER.clear()
    RAW.clear()
    yield EXPORTER


@pytest.fixture(scope="module")
def store() -> Store:
    return seeded_store()


def _member(store: Store, label: str = "reviewed") -> MemberRecord:
    return next(store.get(i) for i in store.ids() if store.get(i).label == label)  # type: ignore[union-attr,return-value]


def _strings(node: Any) -> Iterator[str]:
    if isinstance(node, dict):
        for v in node.values():
            yield from _strings(v)
    elif isinstance(node, list):
        for v in node:
            yield from _strings(v)
    elif isinstance(node, str):
        yield node


def phi_values(record: MemberRecord) -> set[str]:
    """Values that identify the member or state a result. Short codes and enum words are left out."""
    values = {record.id}
    for req in record.payload:
        values |= {v for v in _strings(req.get("patient") or {}) if len(v) >= 4}
    for r in record.results:
        values |= {r["id"], r["biomarkerName"]}
        if r.get("testResult") and len(r["testResult"]) >= 3:
            values.add(r["testResult"])
    return values


def phi_leaks(finished: tuple[ReadableSpan, ...], record: MemberRecord) -> list[str]:
    phi = phi_values(record)
    out = []
    for s in finished:
        texts = [s.name] + [str(v) for v in (s.attributes or {}).values()]
        out += [f"{s.name}: carries {value!r}" for value in phi for text in texts if value in text]
        out += [f"{s.name}: attribute {k!r} is not on the allowed list" for k in (s.attributes or {}) if k not in EXPORT_ATTRIBUTES]
    return out


def _by_name(finished: tuple[ReadableSpan, ...]) -> dict[str, ReadableSpan]:
    return {s.name: s for s in finished}


def _ancestors(s: ReadableSpan, by_id: dict[int, ReadableSpan]) -> list[str]:
    out = []
    while s.parent is not None and s.parent.span_id in by_id:
        s = by_id[s.parent.span_id]
        out.append(s.name)
    return out


def test_a_results_request_produces_a_server_span_and_a_load_span(store: Store, spans: InMemorySpanExporter) -> None:
    record = _member(store)
    client = TestClient(create_app(store, faults=frozenset()))
    assert client.get(f"/members/{record.id}/results", headers={"X-Member-Id": record.id}).status_code == 200
    finished = spans.get_finished_spans()
    by_id = {s.context.span_id: s for s in finished}
    server = next(s for s in finished if s.kind == trace.SpanKind.SERVER)
    load = _by_name(finished)["results.load"]
    assert server.name == "GET /members/{member_id}/results"
    assert server.attributes is not None and server.attributes["http.route"] == "/members/{member_id}/results"
    assert server.attributes["http.response.status_code"] == 200 and "url.path" not in server.attributes
    assert server.name in _ancestors(load, by_id) and load.context.trace_id == server.context.trace_id
    assert load.attributes == {"result.count": len(record.results) - len(record.hidden_result_ids)}


def test_the_frameworks_raw_server_span_names_the_member(store: Store, spans: InMemorySpanExporter) -> None:
    # Why the export allowlist exists: FastAPI records the raw path, which contains the member id.
    record = _member(store)
    TestClient(create_app(store, faults=frozenset())).get(f"/members/{record.id}/results", headers={"X-Member-Id": record.id})
    assert any(record.id in str(v) for s in RAW.get_finished_spans() for v in (s.attributes or {}).values())
    assert phi_leaks(spans.get_finished_spans(), record) == []


def test_a_booking_produces_partner_spans_under_the_request(store: Store, spans: InMemorySpanExporter) -> None:
    record = _member(store, "awaiting")
    client = TestClient(create_app(store, faults=frozenset(), partner=FakeLabPartner(seed=1)))
    h = {"X-Member-Id": record.id}
    start = client.get(f"/members/{record.id}/slots", params={"lab_id": "lab-lincoln", "date": "2026-11-12"}, headers=h).json()["slots"][0]["start"]
    spans.clear()
    assert client.post(f"/members/{record.id}/appointments", json={"lab_id": "lab-lincoln", "start": start}, headers=h).status_code == 201
    got = _by_name(spans.get_finished_spans())
    reserve = got["partner.reserve"]
    by_id = {s.context.span_id: s for s in spans.get_finished_spans()}
    assert "POST /members/{member_id}/appointments" in _ancestors(reserve, by_id)
    assert reserve.attributes == {"lab.id": "lab-lincoln", "partner.outcome": "ok"}


def test_a_partner_timeout_is_recorded_on_its_span_and_the_request_is_an_error(store: Store, spans: InMemorySpanExporter) -> None:
    record = _member(store)
    partner = FakeLabPartner(seed=1)
    client = TestClient(create_app(store, faults=frozenset(), partner=partner))
    partner.fail_next = "timeout"
    resp = client.get(f"/members/{record.id}/slots", params={"lab_id": "lab-omaha", "date": "2026-11-12"}, headers={"X-Member-Id": record.id})
    assert resp.status_code == 503
    got = _by_name(spans.get_finished_spans())
    assert got["partner.open_slots"].attributes == {"lab.id": "lab-omaha", "partner.outcome": "timeout"}
    server = next(s for s in spans.get_finished_spans() if s.kind == trace.SpanKind.SERVER)
    assert server.attributes is not None and server.attributes["http.response.status_code"] == 503


def _booked_visit(store: Store, partner: FakeLabPartner) -> tuple[TestClient, str, str]:
    record = _member(store, "awaiting")
    client = TestClient(create_app(store, faults=frozenset(), partner=partner))
    h = {"X-Member-Id": record.id}
    resp = client.post(f"/members/{record.id}/appointments", json={"lab_id": "lab-lincoln", "start": "2026-11-24T07:00:00-06:00"}, headers=h)
    assert resp.status_code == 201, resp.text
    return client, record.id, resp.json()["id"]


def test_a_cancel_produces_a_partner_release_span_under_the_request(store: Store, spans: InMemorySpanExporter) -> None:
    client, member, appt = _booked_visit(store, FakeLabPartner(seed=1))
    spans.clear()
    assert client.delete(f"/members/{member}/appointments/{appt}", headers={"X-Member-Id": member}).status_code == 204
    finished = spans.get_finished_spans()
    release = _by_name(finished)["partner.release"]
    by_id = {s.context.span_id: s for s in finished}
    assert "DELETE /members/{member_id}/appointments/{appointment_id}" in _ancestors(release, by_id)
    assert release.attributes == {"lab.id": "lab-lincoln", "partner.outcome": "ok"}


def test_a_partner_timeout_on_cancel_is_recorded_on_the_release_span(store: Store, spans: InMemorySpanExporter) -> None:
    partner = FakeLabPartner(seed=1)
    client, member, appt = _booked_visit(store, partner)
    spans.clear()
    partner.fail_next = "timeout"
    assert client.delete(f"/members/{member}/appointments/{appt}", headers={"X-Member-Id": member}).status_code == 503
    assert _by_name(spans.get_finished_spans())["partner.release"].attributes == {"lab.id": "lab-lincoln", "partner.outcome": "timeout"}


@pytest.mark.parametrize("label", ["reviewed", "blocked", "awaiting"])
def test_no_span_carries_phi_across_a_members_session(label: str, spans: InMemorySpanExporter) -> None:
    store = seeded_store()
    record = _member(store, label)
    client = TestClient(create_app(store, faults=frozenset(), feed_token="trace-test-value"))
    h = {"X-Member-Id": record.id}
    for path in ("/results", "/requisitions", "/action-plan", "/wearables/hrv_sdnn", "/ai-summary", "/appointments"):
        assert client.get(f"/members/{record.id}{path}", headers=h).status_code == 200, path
    finished = next(r for r in record.results if r.get("testResult"))
    client.get(f"/members/{record.id}/results/{finished['id']}/history", headers=h)
    body = message(record.id, str(record.payload[0]["id"]), finished, message_id="trace-1", version=2, testResult="123.4", testResultOutOfRange=False)
    assert client.post("/feed/lab-results", content=body, headers={"X-Feed-Token": "trace-test-value"}).json()["outcome"] == "applied"
    start = client.get(f"/members/{record.id}/slots", params={"lab_id": "lab-phoenix", "date": "2026-11-12"}, headers=h).json()["slots"][0]["start"]
    client.post(f"/members/{record.id}/appointments", json={"lab_id": "lab-phoenix", "start": start}, headers=h)
    finished_spans = spans.get_finished_spans()
    assert {"results.load", "feed.handle", "partner.open_slots", "partner.reserve"} <= {s.name for s in finished_spans}
    assert phi_leaks(finished_spans, record) == []


def test_no_span_carries_a_held_critical_value_through_alert_acknowledgement_and_release(spans: InMemorySpanExporter) -> None:
    fresh = bench(frozenset())
    record = _member(fresh.store)
    run = Run(fresh, record)
    assert run.arrive("glucose", GLUCOSE, GLUCOSE_P1) == "applied"
    for path in ("/results", "/requisitions", "/ai-summary"):
        assert fresh.client.get(f"/members/{record.id}{path}", headers=run.member).status_code == 200, path
    assert [run.clinician("glucose", "acknowledge"), run.clinician("glucose", "release")] == [200, 200]
    finished = spans.get_finished_spans()
    assert "POST /clinician/escalations/{escalation_id}/release" in {s.name for s in finished}
    assert record.result(run.result_id("glucose"))["testResult"] == GLUCOSE_P1  # so phi_leaks below looks for the held value
    assert phi_leaks(finished, record) == []


def test_the_phi_rule_catches_a_member_id_on_a_span(store: Store, spans: InMemorySpanExporter) -> None:
    record = _member(store)
    with trace.get_tracer("test").start_as_current_span(f"GET /members/{record.id}/results"):
        pass
    leaks = phi_leaks(spans.get_finished_spans(), record)
    assert leaks and record.id in leaks[0]


def test_a_span_attribute_outside_the_allowed_list_is_refused() -> None:
    with pytest.raises(ValueError, match="member.id"):
        span("results.load", **{"member.id": "x"})


def test_an_exception_message_never_reaches_the_exported_status(spans: InMemorySpanExporter) -> None:
    tracer = trace.get_tracer("test")
    with pytest.raises(RuntimeError):
        with tracer.start_as_current_span("results.load"):
            raise RuntimeError("ldl 190 for member 11")
    (exported,) = [s for s in spans.get_finished_spans() if s.name == "results.load"]
    assert exported.status.status_code is trace.StatusCode.ERROR
    assert exported.status.description is None
    assert all(not e.attributes for e in exported.events)

