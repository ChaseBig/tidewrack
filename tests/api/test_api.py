"""API behavior with no faults planted: all checks pass, and access is isolated per member."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from app.logic import active_faults
from app.main import create_app
from app.store import MemberRecord, Store, seeded_store
from tests.api.checks import ALL_CHECKS, member_visible, results_match_answer_key


@pytest.fixture(scope="module")
def store() -> Store:
    return seeded_store()


@pytest.fixture(scope="module")
def client(store: Store) -> TestClient:
    # Faults come from LRD_FAULTS (with LRD_ENV=local) so CI can plant a bug and watch this suite go red.
    return TestClient(create_app(store, faults=active_faults()))


def records(store: Store) -> list[MemberRecord]:
    return [store.get(i) for i in store.ids()]  # type: ignore[misc]


@pytest.mark.parametrize("check", list(ALL_CHECKS))
def test_clean_app_passes_every_check(check: str, client: TestClient, store: Store) -> None:
    problems = {r.id[:8]: ALL_CHECKS[check](client, r) for r in records(store)}
    assert all(not p for p in problems.values()), problems


def test_plan_states_cover_all_three_members(client: TestClient, store: Store) -> None:
    by_label = {r.label: client.get(f"/members/{r.id}/action-plan", headers={"X-Member-Id": r.id}).json()["status"] for r in records(store)}
    assert by_label == {
        "awaiting": "awaiting_clinician_review",
        "blocked": "blocked",
        "reviewed": "ready",
        # The two members drawn minutes from midnight UTC are stored as reviewed, and each has critical results held
        # for a clinician, so the plan waits (docs/critical-values.md, "The action plan").
        "drawn_after_midnight": "awaiting_clinician_review",
        "drawn_before_midnight": "awaiting_clinician_review",
    }


def test_blocked_plan_names_the_missing_section(client: TestClient, store: Store) -> None:
    blocked = next(r for r in records(store) if r.incomplete_questionnaire_sections)
    body = client.get(f"/members/{blocked.id}/action-plan", headers={"X-Member-Id": blocked.id}).json()
    assert body["status"] == "blocked" and "medical history" in body["reason"]


def test_stale_wearables_report_their_age(client: TestClient, store: Store) -> None:
    blocked = next(r for r in records(store) if r.incomplete_questionnaire_sections)
    body = client.get(f"/members/{blocked.id}/wearables/hrv_sdnn", headers={"X-Member-Id": blocked.id}).json()
    assert body["days_since_last_reading"] >= 9


MEMBER_GETS = ("/results", "/requisitions", "/action-plan", "/wearables/hrv_sdnn", "/ai-summary", "/appointments")


def test_member_cannot_read_another_member(client: TestClient, store: Store) -> None:
    a, b = records(store)[:2]
    for path in MEMBER_GETS:
        resp = client.get(f"/members/{b.id}{path}", headers={"X-Member-Id": a.id})
        assert resp.status_code == 404, path
        assert b.id not in resp.text


def near_misses(member_id: str) -> list[str]:
    """Header values that look like the member's id but are not equal to it."""
    return [
        member_id[:1],
        member_id[:8],
        member_id[:-1],
        member_id + "0",
        "x" + member_id,
        member_id.upper(),
        f" {member_id}",
        f"{member_id} ",
    ]


@pytest.mark.parametrize("path", MEMBER_GETS)
def test_near_miss_identity_header_is_rejected(client: TestClient, store: Store, path: str) -> None:
    # A prefix-match ownership check passed every suite, because every
    # isolation test used another member's exact id. Header "7" read member 7734d7c1-...
    target = records(store)[0]
    for header in near_misses(target.id):
        if header.strip() == target.id:
            continue  # HTTP clients may trim padding; that case is the member's own id.
        resp = client.get(f"/members/{target.id}{path}", headers={"X-Member-Id": header})
        assert resp.status_code == 404, (path, header, resp.status_code)
        assert target.id not in resp.text, (path, header)


@given(header=st.text(alphabet=st.characters(min_codepoint=33, max_codepoint=126), min_size=1, max_size=64))
@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_any_other_identity_header_is_rejected(client: TestClient, store: Store, header: str) -> None:
    target = records(store)[0]
    resp = client.get(f"/members/{target.id}/results", headers={"X-Member-Id": header})
    expected = 200 if header == target.id else 404
    assert resp.status_code == expected, (header, resp.status_code)


@given(cut=st.integers(min_value=1, max_value=35))
@settings(max_examples=50, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_every_prefix_of_the_id_is_rejected(client: TestClient, store: Store, cut: int) -> None:
    target = records(store)[0]
    header = target.id[:cut]
    resp = client.get(f"/members/{target.id}/results", headers={"X-Member-Id": header})
    assert resp.status_code == 404, (header, resp.status_code)


def test_each_member_sees_only_their_own_appointments() -> None:
    # GET /appointments returning every member's visits passed every test,
    # because no test had two members with visits and read the list back.
    store = seeded_store()
    c = TestClient(create_app(store, faults=frozenset()))
    a, b = store.ids()[:2]

    def book(mid: str, lab: str) -> dict:  # type: ignore[type-arg]
        h = {"X-Member-Id": mid}
        listed = c.get(f"/members/{mid}/slots", params={"lab_id": lab, "date": "2026-11-17"}, headers=h)
        assert listed.status_code == 200, listed.text
        resp = c.post(f"/members/{mid}/appointments", json={"lab_id": lab, "start": listed.json()["slots"][0]["start"]}, headers=h)
        assert resp.status_code == 201, resp.text
        return resp.json()

    mine, theirs = book(a, "lab-lincoln"), book(b, "lab-omaha")
    for mid, own in ((a, mine), (b, theirs)):
        body = c.get(f"/members/{mid}/appointments", headers={"X-Member-Id": mid}).json()
        assert [x["id"] for x in body] == [own["id"]], (mid, body)
    third = store.ids()[2]
    assert c.get(f"/members/{third}/appointments", headers={"X-Member-Id": third}).json() == []


@pytest.mark.parametrize("field", ["display", "unit", "reference_range"])
def test_results_check_fails_when_a_shown_field_is_wrong(client: TestClient, store: Store, field: str) -> None:
    # The check graded the flag only. A record whose answer key differs in one
    # shown field from what the clean app serves must now be reported, and for that field alone.
    from dataclasses import replace

    from tests.api.checks import results_match_answer_key

    record = records(store)[0]
    exp = next(e for e in record.expectations if e.display and e.unit and e.reference_range)
    changed = replace(exp, **{field: "wrong"})
    bent = replace(record, expectations=[changed if e is exp else e for e in record.expectations])
    problems = results_match_answer_key(client, bent)
    # The first seeded member's first result with all three fields is ALT's normal one; the message names it by id.
    assert len(problems) == 1 and problems[0].startswith("alt/normal ce0c3f08-e126-46f1-8e11-160004524a7c: ")
    assert {"display": "shown ", "unit": "unit ", "reference_range": "range "}[field] in problems[0]


def test_unknown_member_and_not_yours_look_identical(client: TestClient, store: Store) -> None:
    a = records(store)[0]
    not_yours = client.get(f"/members/{records(store)[1].id}/results", headers={"X-Member-Id": a.id})
    missing = client.get("/members/does-not-exist/results", headers={"X-Member-Id": a.id})
    assert (not_yours.status_code, not_yours.json()) == (missing.status_code, missing.json())


def test_missing_identity_header_is_rejected(client: TestClient, store: Store) -> None:
    assert client.get(f"/members/{store.ids()[0]}/results").status_code == 422


def test_unknown_metric_is_rejected(client: TestClient, store: Store) -> None:
    mid = store.ids()[0]
    assert client.get(f"/members/{mid}/wearables/blood_alcohol", headers={"X-Member-Id": mid}).status_code == 422


def test_pending_results_have_null_flag(client: TestClient, store: Store) -> None:
    r = records(store)[0]
    body = client.get(f"/members/{r.id}/results", headers={"X-Member-Id": r.id}).json()
    pending = [x for x in body if x["display"] is None]
    assert pending and all(x["flag"] is None and x["lab_out_of_range"] is None for x in pending)


def test_unknown_fault_name_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown fault"):
        active_faults("plan_no_content,typo")


@pytest.mark.parametrize(
    "text", ["20", "62.5", "0.945", "1234.567", "2500000", "0.00001", "0", "<20", ">300", "<=0.5", "NEGATIVE", "1/40", "3+"]
)
def test_the_lab_text_is_shown_character_for_character(text: str) -> None:
    # rule: SEC-INTEG-001. A number reformatted with `:g` read back as 1234.57; the lab's own text must reach the member.
    from app.logic import display_of

    assert display_of({"id": "r1", "testResult": text}) == text


def test_a_numeric_test_result_is_refused() -> None:
    from app.logic import display_of

    with pytest.raises(TypeError, match="testResult must be text"):
        display_of({"id": "r1", "testResult": 20.0})


def test_results_list_every_observation_once(client: TestClient, store: Store) -> None:
    for r in records(store):
        body = client.get(f"/members/{r.id}/results", headers={"X-Member-Id": r.id}).json()
        assert sorted(x["id"] for x in body) == sorted(e.result_id for e in member_visible(r))


def test_member_cannot_hold_two_visits_at_once() -> None:
    # Found 2026-11-22: the same member booked the same time at Lincoln and Omaha, both 201.
    app = create_app(seeded_store(), faults=frozenset())
    c = TestClient(app)
    mid = seeded_store().ids()[0]
    h = {"X-Member-Id": mid}

    def starts(lab: str) -> set[str]:
        r = c.get(f"/members/{mid}/slots", params={"lab_id": lab, "date": "2026-11-17"}, headers=h)
        assert r.status_code == 200, r.text
        return {s["start"] for s in r.json()["slots"]}

    common = sorted(starts("lab-lincoln") & starts("lab-omaha"))[0]
    first = c.post(f"/members/{mid}/appointments", json={"lab_id": "lab-lincoln", "start": common}, headers=h)
    assert first.status_code == 201, first.text
    second = c.post(f"/members/{mid}/appointments", json={"lab_id": "lab-omaha", "start": common}, headers=h)
    assert second.status_code == 409
    assert second.json()["detail"] == "you already have a visit at that time"
    # The second lab's slot was never reserved and left held.
    from datetime import datetime

    assert app.state.partner.holder_of("lab-omaha", datetime.fromisoformat(common)) is None
    assert len(c.get(f"/members/{mid}/appointments", headers=h).json()) == 1


def test_results_hide_a_result_marked_not_visible() -> None:
    store = seeded_store()
    record = store.get(store.ids()[0])
    assert record is not None
    hidden = record.results[1]
    record.hidden_result_ids.add(hidden["id"])  # the results record's visible: false
    client = TestClient(create_app(store, faults=frozenset()))
    h = {"X-Member-Id": record.id}
    r = client.get(f"/members/{record.id}/results", headers=h)
    assert r.status_code == 200, r.text
    by_id = {row["id"]: row for row in r.json()}
    assert hidden["id"] not in by_id
    assert len(by_id) == len(record.results) - 1
    reqs = client.get(f"/members/{record.id}/requisitions", headers=h).json()
    assert hidden["id"] not in {b["id"] for q in reqs for v in q["visits"] for b in v["biomarkerResults"]}


# --- input limits and plan text the full-app mutation run found unpinned ----


@pytest.mark.parametrize(
    "member_id,status",
    [("a" * 64, 404), ("a" * 65, 422), ("abc_def", 422), ("abc.def", 422)],
)
def test_member_ids_are_up_to_64_letters_digits_and_dashes(member_id: str, status: int) -> None:
    client = TestClient(create_app(seeded_store(), faults=frozenset()))
    assert client.get(f"/members/{member_id}/results", headers={"X-Member-Id": member_id[:64]}).status_code == status


def test_an_identity_header_over_64_characters_is_rejected() -> None:
    store = seeded_store()
    member = store.ids()[0]
    client = TestClient(create_app(store, faults=frozenset()))
    assert client.get(f"/members/{member}/results", headers={"X-Member-Id": member + "x" * 64}).status_code == 422


@pytest.mark.parametrize(
    "lab_id,status",
    [("a", 404), ("a" * 64, 404), ("a" * 65, 422), ("LAB-LINCOLN", 422), ("lab_lincoln", 422)],
)
def test_lab_ids_are_up_to_64_lowercase_letters_digits_and_dashes(lab_id: str, status: int) -> None:
    store = seeded_store()
    member = store.ids()[0]
    client = TestClient(create_app(store, faults=frozenset()))
    resp = client.get(f"/members/{member}/slots", params={"lab_id": lab_id, "date": "2026-11-12"}, headers={"X-Member-Id": member})
    assert resp.status_code == status, resp.text


def test_a_member_with_no_lab_orders_is_told_so() -> None:
    seeded = seeded_store()
    rec = seeded.get(seeded.ids()[0])
    assert rec is not None
    empty = MemberRecord(rec.id, rec.sex, payload=[], expectations=[], requisitions=[], label="no-orders")
    store = Store()
    store.add(empty)
    body = TestClient(create_app(store, faults=frozenset())).get(f"/members/{rec.id}/action-plan", headers={"X-Member-Id": rec.id}).json()
    assert body["status"] == "no_tests" and body["reason"] == "No lab orders yet."


@pytest.mark.parametrize("label,status,word", [("awaiting", "awaiting_clinician_review", "clinician"), ("blocked", "blocked", "medical history")])
def test_every_waiting_plan_tells_the_member_why(label: str, status: str, word: str) -> None:
    store = seeded_store()
    member = next(i for i in store.ids() if store.get(i).label == label)  # type: ignore[union-attr]
    body = TestClient(create_app(store, faults=frozenset())).get(f"/members/{member}/action-plan", headers={"X-Member-Id": member}).json()
    assert body["status"] == status and word in body["reason"].lower(), body


def test_the_seeded_store_hides_a_finished_result(store: Store) -> None:
    hidden = {r.label: r.hidden_result_ids for r in records(store)}
    assert len(hidden["reviewed"]) == 1 and not hidden["blocked"] and not hidden["awaiting"]
    reviewed = next(r for r in records(store) if r.label == "reviewed")
    assert reviewed.result(next(iter(hidden["reviewed"])))["testResult"] is not None


def test_a_leaked_hidden_result_turns_the_answer_key_check_red(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    import app.main
    import app.member_view

    monkeypatch.setattr(app.member_view, "shown_results", lambda record: record.results)
    leaky = TestClient(app.main.create_app(store, faults=frozenset()))
    reviewed = next(r for r in records(store) if r.label == "reviewed")
    problems = results_match_answer_key(leaky, reviewed)
    assert problems == [f"hidden result {next(iter(reviewed.hidden_result_ids))} is in the response"]
