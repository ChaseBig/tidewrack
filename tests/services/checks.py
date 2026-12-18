"""Cross-service checks that run in process: the gateway against a stub imaging provider and a lab app, and the event consumer.

Each check builds what it needs with the given gateway faults and returns a list of
problems; an empty list is a pass. The stub serves the imaging answer key, the same data
the .NET provider is verified against, so what the gateway shows can be checked against it.
The gateway reads its lab rows through a lab app built on a seeded store, and the lab rows are
checked against that lab app's own results route and the generator's answer key.
services/fault_demo.py plants each fault and records which checks go red.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx2
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.main import create_app
from app.store import Store, seeded_store
from services.gateway.app import HELD_TEXT, UNAVAILABLE_TEXT, create_gateway
from services.gateway.events import Consumer, InMemoryStream
from services.gateway.imaging_client import ImagingClient, RetryPolicy
from services.gateway.tracing import Tracing

ANSWER_KEY = json.loads((Path(__file__).resolve().parents[2] / "services" / "imaging-dotnet" / "data" / "answer-key.json").read_text(encoding="utf-8"))
TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
CALLER_SPAN = "00f067aa0ba902b7"


@dataclass
class ImagingStub:
    """Answers like the provider, from the answer key. `fail_first` 503s, then `mode` decides the rest.

    Like the provider, it answers only a caller whose X-Member-Id names the member in the path.
    """

    mode: str = "ok"  # ok, down (connection refused), slow (timeout), error (always 503)
    fail_first: int = 0
    requests: list[httpx2.Request] = field(default_factory=list)

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if len(self.requests) <= self.fail_first or self.mode == "error":
            return httpx2.Response(503)
        if self.mode == "down":
            raise httpx2.ConnectError("connection refused", request=request)
        if self.mode == "slow":
            raise httpx2.ReadTimeout("timed out", request=request)
        member = request.url.path.split("/")[2]
        if request.headers.get_list("X-Member-Id") != [member]:
            return httpx2.Response(404, json={"detail": "member not found"})
        studies = ANSWER_KEY["members"].get(member, {"studies": []})["studies"]
        return httpx2.Response(200, json=studies)


@dataclass
class FakeClock:
    now: float = 0.0
    sleeps: list[float] = field(default_factory=list)

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@dataclass
class GatewayRig:
    client: TestClient
    lab: TestClient  # the lab app the gateway reads its lab rows through
    store: Store
    stub: ImagingStub
    clock: FakeClock
    tracing: Tracing


def gateway_rig(faults: frozenset[str], stub: ImagingStub | None = None) -> GatewayRig:
    stub = stub or ImagingStub()
    clock = FakeClock()
    tracing = Tracing()
    store = seeded_store()
    lab = create_app(store, faults=frozenset())
    api = stubbed_gateway(lab, faults, stub, clock, tracing)
    return GatewayRig(TestClient(api), TestClient(lab), store, stub, clock, tracing)


def stubbed_gateway(lab: FastAPI, faults: frozenset[str] = frozenset(), stub: ImagingStub | None = None, clock: FakeClock | None = None,
                    tracing: Tracing | None = None) -> FastAPI:
    """A gateway reading its lab rows through `lab`, with imaging answered by the stub, so no call leaves the process."""
    clock, tracing = clock or FakeClock(), tracing or Tracing()
    imaging = ImagingClient("http://imaging.test", tracing.tracer, faults, RetryPolicy(), transport=httpx2.MockTransport(stub or ImagingStub()),
                            sleep=clock.sleep, clock=clock)
    return create_gateway(faults=faults, env="local", client=imaging, tracing=tracing, lab=lab)


# The fields of a gateway lab row, each the field of the lab app's results row it repeats.
LAB_ROW_FIELDS = {"id": "id", "name": "name", "display": "display", "unit": "unit", "flag": "flag", "lab_out_of_range": "lab_out_of_range",
                  "unjudged_reason": "unjudged_reason", "held": "held"}


def lab_app_rows(lab: TestClient, member: str) -> list[dict[str, Any]]:
    """The lab app's results route for `member`, in the gateway's row shape."""
    served = lab.get(f"/members/{member}/results", headers={"X-Member-Id": member}).json()
    return [{ours: row[theirs] for ours, theirs in LAB_ROW_FIELDS.items()} for row in served]


def members() -> list[tuple[str, str]]:
    store = seeded_store()
    return [(i, store.get(i).label) for i in store.ids()]  # type: ignore[union-attr]


def member_labelled(wanted: str) -> str:
    return next(i for i, label in members() if label == wanted)


def reviewed_member() -> str:
    return member_labelled("reviewed")


def trace_continues_across_hop(faults: frozenset[str]) -> list[str]:
    h = gateway_rig(faults)
    member = reviewed_member()
    r = h.client.get(f"/members/{member}/overview", headers={"X-Member-Id": member, "traceparent": f"00-{TRACE_ID}-{CALLER_SPAN}-01"})
    if r.status_code != 200:
        return [f"overview answered {r.status_code}"]
    problems = []
    sent = [req.headers.get("traceparent") for req in h.stub.requests]
    spans = h.tracing.spans()
    server = [s for s in spans if s["kind"] == "server"]
    clients = {s["spanId"] for s in spans if s["kind"] == "client"}
    if not server or server[0]["traceId"] != TRACE_ID or server[0]["parentSpanId"] != CALLER_SPAN:
        problems.append(f"gateway server span does not continue the caller's trace: {server}")
    for value in sent:
        parts = (value or "").split("-")
        if len(parts) != 4:
            problems.append(f"imaging call carried no traceparent (got {value!r})")
        elif parts[1] != TRACE_ID:
            problems.append(f"imaging call is on trace {parts[1]}, the member request is on {TRACE_ID}")
        elif parts[2] not in clients:
            problems.append(f"imaging call's parent span {parts[2]} is not a gateway client span")
    return problems


def retries_back_off(faults: frozenset[str]) -> list[str]:
    problems = []
    member = reviewed_member()
    h = gateway_rig(faults, ImagingStub(fail_first=2))
    body = h.client.get(f"/members/{member}/overview", headers={"X-Member-Id": member}).json()
    if body.get("imaging", {}).get("status") != "ok":
        problems.append(f"two 503s then a 200 should show imaging, got {body.get('imaging')}")
    if len(h.clock.sleeps) != 2 or any(s <= 0 for s in h.clock.sleeps) or h.clock.sleeps != sorted(h.clock.sleeps):
        problems.append(f"retries must wait longer each time; waits were {h.clock.sleeps}")
    h = gateway_rig(faults, ImagingStub(mode="error"))
    h.client.get(f"/members/{member}/overview", headers={"X-Member-Id": member})
    limit = RetryPolicy().attempts
    if len(h.stub.requests) > limit:
        problems.append(f"an imaging service answering 503 got {len(h.stub.requests)} calls for one page view (limit {limit})")
    return problems


def labs_render_when_imaging_down(faults: frozenset[str]) -> list[str]:
    problems = []
    for mode in ("down", "slow", "error"):
        h = gateway_rig(faults, ImagingStub(mode=mode))
        for member, _ in members():
            r = h.client.get(f"/members/{member}/overview", headers={"X-Member-Id": member})
            if r.status_code != 200:
                problems.append(f"imaging {mode}: overview for {member[:8]} answered {r.status_code}")
                continue
            body = r.json()
            if body["labs"] != lab_app_rows(h.lab, member):
                problems.append(f"imaging {mode}: labs for {member[:8]} differ from the lab app's results")
            if body["imaging"]["status"] != "unavailable":
                problems.append(f"imaging {mode}: imaging status {body['imaging']['status']}, expected unavailable")
            page = h.client.get(f"/members/{member}/page", headers={"X-Member-Id": member})
            if page.status_code != 200 or UNAVAILABLE_TEXT not in page.text:
                problems.append(f"imaging {mode}: page for {member[:8]} answered {page.status_code} without the unavailable notice")
    return problems


def event(study: str, version: int, member: str = "m-1", event_id: str | None = None) -> dict[str, str]:
    payload = {
        "schemaVersion": 1,
        "type": "imaging.study.finalized",
        "eventId": event_id or str(uuid.uuid4()),
        "occurredAt": "2026-11-26T12:00:00Z",
        "studyId": study,
        "memberId": member,
        "studyVersion": version,
        "modality": "CT",
    }
    return {"event": json.dumps(payload), "traceparent": f"00-{TRACE_ID}-{CALLER_SPAN}-01"}


def _consumer(faults: frozenset[str]) -> tuple[Consumer, InMemoryStream]:
    stream = InMemoryStream()
    return Consumer(stream, Tracing().tracer, faults), stream


def duplicate_event_notifies_once(faults: frozenset[str]) -> list[str]:
    consumer, stream = _consumer(faults)
    first = event("study-a", 2, event_id="1111111a-111b-4a11-8b11-1111c1111111")
    stream.add(first)
    stream.add(first)  # the producer retried a publish
    stream.add(event("study-a", 2))  # same study version under a new event id
    for _ in range(3):
        consumer.poll()
    got = [n.study_version for n in consumer.notifications]
    return [] if got == [2] else [f"one finalized study version produced {len(got)} notifications: {got}"]


def stale_event_does_not_regress(faults: frozenset[str]) -> list[str]:
    consumer, stream = _consumer(faults)
    stream.add(event("study-b", 3))
    stream.add(event("study-b", 2))  # published earlier, delivered later
    for _ in range(2):
        consumer.poll()
    got = [n.study_version for n in consumer.notifications]
    return [] if got == [3] else [f"an older event applied after a newer one: notifications {got}"]


def poison_goes_to_dead_letter(faults: frozenset[str]) -> list[str]:
    consumer, stream = _consumer(faults)
    stream.add({"event": "{not json"})
    v2 = json.loads(event("study-c", 1)["event"]) | {"schemaVersion": 2}
    stream.add({"event": json.dumps(v2)})
    stream.add(event("study-c", 1))
    for _ in range(5):
        consumer.poll()
    problems = []
    if len(stream.dead) != 2:
        problems.append(f"expected 2 dead-lettered messages, found {len(stream.dead)}")
    if stream.pending:
        problems.append(f"{len(stream.pending)} message(s) still pending after 5 polls: redelivered forever")
    if [n.study_id for n in consumer.notifications] != ["study-c"]:
        problems.append("the valid event behind the poison messages was not applied once")
    return problems


def gateway_holds_what_the_lab_app_holds(faults: frozenset[str]) -> list[str]:
    """Every result the answer key holds for a clinician is a placeholder on the gateway's overview and page, with no
    value; once a clinician releases one on the lab app, the gateway shows it, because the lab app's gate is the only owner."""
    h = gateway_rig(faults)
    problems = []
    for member, _ in members():
        record = h.store.get(member)
        if record is None:
            raise LookupError(f"the seeded store has no member {member}")
        held = {e.result_id for e in record.expectations if e.held and e.result_id not in record.hidden_result_ids}
        texts = {r["id"]: str(r["testResult"]) for r in record.results if r["id"] in held}
        rows = {r["id"]: r for r in h.client.get(f"/members/{member}/overview", headers={"X-Member-Id": member}).json()["labs"]}
        shown = sorted(rid for rid in held if (rows[rid]["held"], rows[rid]["display"]) != (True, None))
        if shown:
            problems.append(f"{member[:8]}: the gateway shows {len(shown)} of the {len(held)} results the answer key holds, first {texts[shown[0]]!r}")
        page = h.client.get(f"/members/{member}/page", headers={"X-Member-Id": member}).text
        if page.count(f"<td>{HELD_TEXT}</td>") != len(held):
            problems.append(f"{member[:8]}: the gateway page has {page.count(f'<td>{HELD_TEXT}</td>')} held cells; the answer key holds {len(held)}")
    return problems + _released_on_the_lab_app_shows_on_the_gateway(h)


def _released_on_the_lab_app_shows_on_the_gateway(h: GatewayRig) -> list[str]:
    member = member_labelled("awaiting")  # seeded with its critical results, a glucose of 400 among them
    record = h.store.get(member)
    if record is None:
        raise LookupError(f"the seeded store has no member {member}")
    glucose = next(r["id"] for r in record.results if r["biomarkerName"] == "Glucose" and r["testResult"] == "400")
    clinician = {"X-Clinician-Id": "clin-0001"}
    escalation = next(e for e in h.lab.get("/clinician/escalations", headers=clinician).json() if e["result_id"] == glucose)
    for action, body in (("acknowledge", {"version": 1, "tier": 1}), ("release", {"version": 1})):
        h.lab.post(f"/clinician/escalations/{escalation['id']}/{action}", json=body, headers=clinician).raise_for_status()
    row = next(r for r in h.client.get(f"/members/{member}/overview", headers={"X-Member-Id": member}).json()["labs"] if r["id"] == glucose)
    return [] if (row["held"], row["display"]) == (False, "400") else [f"after a release on the lab app the gateway row is {(row['held'], row['display'])}; expected (False, '400')"]


ALL_CHECKS: dict[str, Callable[[frozenset[str]], list[str]]] = {
    "trace_continues_across_hop": trace_continues_across_hop,
    "retries_back_off": retries_back_off,
    "labs_render_when_imaging_down": labs_render_when_imaging_down,
    "duplicate_event_notifies_once": duplicate_event_notifies_once,
    "stale_event_does_not_regress": stale_event_does_not_regress,
    "poison_goes_to_dead_letter": poison_goes_to_dead_letter,
    "gateway_holds_what_the_lab_app_holds": gateway_holds_what_the_lab_app_holds,
}
