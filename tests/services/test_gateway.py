"""The member gateway against a stub imaging provider that answers from the imaging answer key."""

from __future__ import annotations

import httpx2
import pytest
from fastapi.testclient import TestClient

from app.main import create_app, member_gate
from app.member_view import MemberGate
from app.store import Store, seeded_store
from services.gateway import faults as gw_faults
from services.gateway.app import create_gateway, labs_for, render_page
from services.gateway.imaging_client import ImagingClient, ImagingUnavailable, RetryPolicy
from services.gateway.tracing import Tracing
from tests.services.checks import ANSWER_KEY, FakeClock, ImagingStub, gateway_rig, lab_app_rows, members


def gate_on(store: Store) -> MemberGate:
    """The member gate of a lab app on `store`: what the gateway reads lab rows through."""
    return member_gate(create_app(store, faults=frozenset()))


def labs(gate: MemberGate, member: str) -> list[dict[str, object]]:
    view = gate.view_for(member, member)
    assert view is not None
    return labs_for(view)


@pytest.mark.parametrize("member,label", members())
def test_overview_shows_labs_and_imaging_from_the_answer_keys(member: str, label: str) -> None:
    h = gateway_rig(frozenset())
    body = h.client.get(f"/members/{member}/overview", headers={"X-Member-Id": member}).json()
    assert body["labs"] == lab_app_rows(h.lab, member)
    assert body["labs"], label
    assert body["imaging"] == {"status": "ok", "studies": ANSWER_KEY["members"][member]["studies"]}


def test_another_members_id_is_404_like_the_lab_app() -> None:
    h = gateway_rig(frozenset())
    (a, _), (b, _) = members()[:2]
    assert h.client.get(f"/members/{a}/overview", headers={"X-Member-Id": b}).status_code == 404
    assert h.client.get("/members/nobody/overview", headers={"X-Member-Id": "nobody"}).status_code == 404
    assert h.client.get(f"/members/{a}/notifications", headers={"X-Member-Id": b}).status_code == 404
    assert h.stub.requests == []


def test_page_shows_findings_only_for_final_studies() -> None:
    h = gateway_rig(frozenset())
    member = next(m for m, label in members() if label == "blocked")
    page = h.client.get(f"/members/{member}/page", headers={"X-Member-Id": member}).text
    assert "Not final yet" in page and "Preliminary:" not in page
    assert "<table id='labs'>" in page


def test_page_for_a_member_without_imaging() -> None:
    data = {"labs": [], "imaging": {"status": "ok", "studies": []}}
    assert "No imaging studies." in render_page(data)


def test_debug_endpoints_exist_only_in_local_and_preview() -> None:
    for env, code in (("local", 200), ("preview", 200), ("staging", 404), ("production", 404)):
        client = TestClient(create_gateway(faults=frozenset(), env=env, imaging_url="http://imaging.test"))
        assert client.get("/debug/spans").status_code == code, env
        assert client.get("/health").json()["status"] == "ok"


def test_gateway_faults_need_svc_env_local(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SVC_FAULTS", "retry_without_backoff")
    for env in (None, "preview", "production", "LOCAL"):
        if env is None:
            monkeypatch.delenv("SVC_ENV", raising=False)
        else:
            monkeypatch.setenv("SVC_ENV", env)
        with pytest.warns(RuntimeWarning, match="SVC_FAULTS ignored"):
            assert gw_faults.active_faults() == frozenset()
    monkeypatch.setenv("SVC_ENV", "local")
    assert gw_faults.active_faults() == frozenset({"retry_without_backoff"})
    with pytest.raises(ValueError, match="unknown gateway fault"):
        gw_faults.active_faults("provider_field_renamed")  # a .NET fault is not switched here
    assert gw_faults.active_faults(" ") == frozenset()


def _client(handler, policy: RetryPolicy | None = None) -> tuple[ImagingClient, FakeClock]:
    clock = FakeClock()
    return ImagingClient("http://imaging.test", Tracing().tracer, frozenset(), policy or RetryPolicy(), transport=httpx2.MockTransport(handler), sleep=clock.sleep, clock=clock), clock


def test_a_404_is_not_retried() -> None:
    calls = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        return httpx2.Response(404)

    client, _ = _client(handler)
    with pytest.raises(ImagingUnavailable, match="answered 404"):
        client.studies("m")
    assert len(calls) == 1


@pytest.mark.parametrize(
    "response,match",
    [
        (httpx2.Response(200, text="<html>"), "not JSON"),
        (httpx2.Response(200, json={"studies": []}), "not a list"),
        (httpx2.Response(200, json=[{"id": "s", "findings": "x"}]), "missing modality"),
    ],
)
def test_a_response_outside_the_contract_is_unavailable(response: httpx2.Response, match: str) -> None:
    client, _ = _client(lambda request: response)
    with pytest.raises(ImagingUnavailable, match=match):
        client.studies("m")


def test_the_deadline_caps_total_time_across_attempts() -> None:
    clock_holder: list[FakeClock] = []

    def slow(request: httpx2.Request) -> httpx2.Response:
        clock_holder[0].now += 1.0  # each attempt spends its whole timeout
        raise httpx2.ReadTimeout("timed out", request=request)

    client, clock = _client(slow, RetryPolicy(attempts=5, attempt_timeout=1.0, budget=2.5))
    clock_holder.append(clock)
    with pytest.raises(ImagingUnavailable, match="deadline"):
        client.studies("m")
    assert clock.now <= 2.5 + 1.0


def test_backoff_grows_and_stays_under_the_cap() -> None:
    import random

    policy, rng = RetryPolicy(base_delay=0.1, max_delay=0.4), random.Random(1)
    delays = [policy.delay(n, rng) for n in range(6)]
    assert all(0.05 <= d <= 0.4 for d in delays)
    assert delays[0] <= 0.1 <= delays[1] <= 0.2 <= delays[2]


def test_stub_rejects_nothing_it_does_not_know() -> None:
    request = httpx2.Request("GET", "http://imaging.test/members/unknown/studies", headers={"X-Member-Id": "unknown"})
    assert ImagingStub()(request).json() == []


def test_stub_answers_only_the_member_the_studies_belong_to() -> None:
    (a, _), (b, _) = [(m, label) for m, label in members() if ANSWER_KEY["members"][m]["studies"]][:2]
    url = f"http://imaging.test/members/{a}/studies"
    assert ImagingStub()(httpx2.Request("GET", url, headers={"X-Member-Id": a})).json() == ANSWER_KEY["members"][a]["studies"]
    for headers in ({}, {"X-Member-Id": b}, {"X-Member-Id": ""}, [("X-Member-Id", a), ("X-Member-Id", b)]):
        refused = ImagingStub()(httpx2.Request("GET", url, headers=headers))
        assert refused.status_code == 404, headers
        assert all(s["id"] not in refused.text for s in ANSWER_KEY["members"][a]["studies"]), headers


@pytest.mark.parametrize("member,label", members())
def test_gateway_asks_imaging_as_the_member_it_reads_for_on_every_attempt(member: str, label: str) -> None:
    h = gateway_rig(frozenset(), ImagingStub(fail_first=2))
    assert h.client.get(f"/members/{member}/overview", headers={"X-Member-Id": member}).json()["imaging"]["status"] == "ok", label
    assert len(h.stub.requests) == 3
    for request in h.stub.requests:
        assert request.url.path == f"/members/{member}/studies"
        assert request.headers.get_list("X-Member-Id") == [member]


def test_a_refused_caller_never_reaches_imaging() -> None:
    h = gateway_rig(frozenset())
    (a, _), (b, _) = members()[:2]
    assert h.client.get(f"/members/{a}/overview", headers={"X-Member-Id": b}).status_code == 404
    assert h.client.get(f"/members/{a}/page", headers={"X-Member-Id": b}).status_code == 404
    assert h.stub.requests == []


def test_a_client_that_sends_no_member_gets_no_studies_from_the_stub() -> None:
    member = next(m for m, _ in members() if ANSWER_KEY["members"][m]["studies"])
    stub = ImagingStub()
    bare = httpx2.Client(base_url="http://imaging.test", transport=httpx2.MockTransport(stub))
    try:
        assert bare.get(f"/members/{member}/studies").status_code == 404
    finally:
        bare.close()
    client, _ = _client(stub)
    assert client.studies(member) == ANSWER_KEY["members"][member]["studies"]


# Every field the gateway shows or keys on, written out here so a shorter STUDY_FIELDS cannot shrink the check with it.
READ_FIELDS = ("id", "modality", "modalityDisplay", "bodyRegion", "status", "performedAt", "findingsSummary", "version")


def _valid_study() -> dict[str, object]:
    member = next(m for m, label in members() if label == "reviewed")
    study = dict(ANSWER_KEY["members"][member]["studies"][0])
    assert set(READ_FIELDS) <= set(study)
    return study


@pytest.mark.parametrize("dropped", READ_FIELDS)
def test_a_study_missing_a_field_the_gateway_reads_is_unavailable(dropped: str) -> None:
    study = {k: v for k, v in _valid_study().items() if k != dropped}
    client, _ = _client(lambda request: httpx2.Response(200, json=[study]))
    with pytest.raises(ImagingUnavailable, match=f"missing {dropped}"):
        client.studies("m")


def test_each_attempt_timeout_fits_inside_what_is_left_of_the_budget() -> None:
    clock_holder: list[FakeClock] = []
    asked: list[tuple[float, float]] = []

    def slow(request: httpx2.Request) -> httpx2.Response:
        clock = clock_holder[0]
        asked.append((request.extensions["timeout"]["read"], clock.now))
        clock.now += request.extensions["timeout"]["read"]
        raise httpx2.ReadTimeout("timed out", request=request)

    policy = RetryPolicy(attempts=4, attempt_timeout=1.0, budget=1.6, base_delay=0.0, max_delay=0.0)
    client, clock = _client(slow, policy)
    clock_holder.append(clock)
    with pytest.raises(ImagingUnavailable):
        client.studies("m")
    assert len(asked) >= 2
    for timeout, started in asked:
        assert timeout <= policy.budget - started + 1e-9, (timeout, started)
    assert clock.now <= policy.budget + 1e-9


def test_the_gateway_lab_list_never_shows_a_hidden_result() -> None:
    member = next(m for m, label in members() if label == "reviewed")
    store = seeded_store()
    record = store.get(member)
    assert record is not None
    hidden = record.results[0]
    record.hidden_result_ids.add(hidden["id"])
    shown = labs(gate_on(store), member)
    assert hidden["id"] not in {r["id"] for r in shown}
    assert len(record.hidden_result_ids) == 2  # the seeded hidden result plus this one
    assert {r["id"] for r in shown} == {r["id"] for r in record.results} - record.hidden_result_ids


def test_the_page_escapes_provider_text() -> None:
    hostile = "<script>alert(1)</script>"
    study = {**_valid_study(), "status": "final", "findingsSummary": hostile, "bodyRegion": "<b>chest</b>"}
    page = render_page({"labs": [], "imaging": {"status": "ok", "studies": [study]}})
    assert hostile not in page and "<b>chest</b>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page


@pytest.mark.parametrize("dropped", READ_FIELDS)
def test_a_bad_second_study_makes_imaging_unavailable_and_keeps_the_labs(dropped: str) -> None:
    """Every study in the list is checked, so a broken one after a good one cannot crash the page."""
    good = _valid_study()
    broken = {k: v for k, v in good.items() if k != dropped}
    member = next(m for m, label in members() if label == "reviewed")
    clock = FakeClock()
    tracing = Tracing()
    transport = httpx2.MockTransport(lambda request: httpx2.Response(200, json=[good, broken]))
    imaging = ImagingClient("http://imaging.test", tracing.tracer, frozenset(), RetryPolicy(attempts=1), transport=transport, sleep=clock.sleep, clock=clock)
    lab = create_app(seeded_store(), faults=frozenset())
    client = TestClient(create_gateway(faults=frozenset(), env="local", client=imaging, tracing=tracing, lab=lab))
    page = client.get(f"/members/{member}/page", headers={"X-Member-Id": member})
    assert page.status_code == 200, page.text
    assert "<table id='labs'>" in page.text and "<td>" in page.text
    body = client.get(f"/members/{member}/overview", headers={"X-Member-Id": member}).json()
    assert body["imaging"]["status"] == "unavailable" and f"missing {dropped}" in body["imaging"]["reason"]
    assert body["labs"] == lab_app_rows(TestClient(lab), member)


def test_a_range_the_reader_cannot_read_flags_that_lab_row_indeterminate_and_the_rest_still_load() -> None:
    """The gateway shows the same flags as the lab app's results page: a range such as "Not Estab." is not an error."""
    member, _ = members()[0]
    store = seeded_store()
    record, gate = store.get(member), gate_on(store)
    assert record is not None
    before = labs(gate, member)
    changed = next(r for r in record.results if r["id"] == before[0]["id"])
    changed["questReferenceRange"] = "Not Estab."
    after = labs(gate, member)
    assert after[0]["flag"] == "indeterminate"
    assert after[1:] == before[1:]


def test_a_lab_row_carries_the_labs_own_call_beside_the_flag() -> None:
    """A review on 2026-12-08 found the gateway row with the flag only, so a result the app could
    not judge and the lab had marked out of range read as "indeterminate" and nothing else."""
    member, _ = members()[0]
    store = seeded_store()
    record, gate = store.get(member), gate_on(store)
    assert record is not None
    rows = labs(gate, member)
    by_id = {r["id"]: r for r in record.results}
    shown = [r for r in rows if not r["held"]]
    assert [r["lab_out_of_range"] for r in shown] == [by_id[r["id"]].get("testResultOutOfRange") for r in shown]
    assert {r["lab_out_of_range"] for r in rows if r["held"]} == {None}  # a held row carries nothing the lab said about the value
    assert {r["lab_out_of_range"] for r in rows} >= {True, False}
    changed = by_id[rows[0]["id"]]
    changed["testResult"], changed["testResultOutOfRange"] = "5.4 mg/dL", True
    after = labs(gate, member)
    assert (after[0]["flag"], after[0]["lab_out_of_range"]) == ("indeterminate", True)
    assert after[1:] == rows[1:]


def test_a_lab_row_carries_the_reason_a_result_is_unjudged_as_the_results_row_does() -> None:
    """A review on 2026-12-09 (r49, finding 2) found the gateway row with the flag and the lab's
    call only. A consumer that words the lab's call needs the reason too: without it "TNP" with
    no range and "450 L" against "9 - 46" could only get the sentence for a result the app
    could not read against a printed range."""
    store = seeded_store()
    lab = create_app(store, faults=frozenset())
    lab_app, gate = TestClient(lab), member_gate(lab)
    seen: set[tuple[object, object]] = set()
    for member, _ in members():
        record = store.get(member)
        assert record is not None
        served = lab_app.get(f"/members/{member}/results", headers={"X-Member-Id": member}).json()
        rows = labs(gate, member)
        assert [(r["id"], r["flag"], r["lab_out_of_range"], r["unjudged_reason"]) for r in rows] == [
            (r["id"], r["flag"], r["lab_out_of_range"], r["unjudged_reason"]) for r in served]
        seen |= {(r["flag"], r["unjudged_reason"]) for r in rows}
    assert seen >= {("no_range", "no_range"), ("indeterminate", "not_placed"), ("in_range", None), (None, None)}
    member, _ = members()[0]
    record = store.get(member)
    assert record is not None
    first = labs(gate, member)[0]
    changed = next(r for r in record.results if r["id"] == first["id"])
    cases = (("TNP", None, "no_range"), ("450", "None given", "no_range"), ("450 L", "9 - 46", "mark_conflict"), ("5.4 H", "4 - 6", "mark_conflict"),
             ("1,200", "9 - 46", "not_placed"))
    for text, range_text, reason in cases:
        changed["testResult"], changed["questReferenceRange"], changed["testResultOutOfRange"] = text, range_text, True
        row = labs(gate, member)[0]
        assert (row["flag"], row["lab_out_of_range"], row["unjudged_reason"]) == ("indeterminate", True, reason), (text, range_text)
    changed["testResult"], changed["questReferenceRange"], changed["testResultOutOfRange"] = "20", "9 - 46", False
    row = labs(gate, member)[0]
    assert (row["flag"], row["lab_out_of_range"], row["unjudged_reason"]) == ("in_range", False, None)
    # The overview route serves the same rows.
    h = gateway_rig(frozenset())
    body = h.client.get(f"/members/{member}/overview", headers={"X-Member-Id": member}).json()
    assert all("unjudged_reason" in r for r in body["labs"]) and body["labs"]
