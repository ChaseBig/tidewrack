"""Every member-facing app reads results through one function: app.escalation.EscalationDesk.may_see.

The member-facing apps are the lab app (its member routes and the member-app mirror under /api/v1)
and the member gateway, which reads its lab rows through the lab app's gate. The test gives every
stored result a marker text no other field carries, then walks every GET route each app's router
has, as the member, with the member header and the member's bearer token. With may_see answering
"no" for every version, no route may serve a marker. With it answering "yes", the routes that serve
results must serve them, so the first run cannot pass because nothing was served. The same two
walks look for the time the member's requisition was reviewed: with every version held no route
may state it, and with none held the requisition routes and the action plan state it, unless
EscalationDesk.escalation_open answers that every result's escalation is still open. A route added
later is walked without editing this file; one with a parameter this file has no value for fails
until a value is added, and so does a route that answers anything but 200, or 401 or 403 to a
caller who is not its role. A FastAPI app built anywhere in app/ or services/ fails
test_every_fastapi_app_in_the_repo_is_walked until it is walked here. The lab app is walked with
its test controls mounted, as the agent eval runs it, so their GET routes are walked too.

Routes that are not GET (POST and DELETE) are not walked: none of them returns a result. They are
typed in WRITES, and a write route added later fails test_every_write_route_is_typed until it is
typed there. Every lab route under /members/{member_id}, of any method, must take its member
through the gate: test_every_lab_member_route_takes_its_member_through_the_gate.
"""

from __future__ import annotations

import ast
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from typing import get_type_hints

import pytest
from fastapi import Depends, FastAPI
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.escalation import EscalationDesk
from app.main import create_app, member_gate
from app.member_view import MemberView
from app.store import Store, seeded_store
from app import local_auth
from tests.services.checks import stubbed_gateway

ROOT = Path(__file__).resolve().parents[2]
# The routes that serve a result value when the gate lets it through, by app, typed here.
VALUE_ROUTES = {
    "lab /members/{member_id}/results",
    "lab /members/{member_id}/results/{result_id}/history",
    "lab /members/{member_id}/requisitions",
    "lab /members/{member_id}/ai-summary",
    "lab /api/v1/requisitions",
    "lab /api/v1/results-report",
    "gateway /members/{member_id}/overview",
    "gateway /members/{member_id}/page",
}
# The walked member's requisition is stored as reviewed at this time (app.store.REVIEWED_AT), as every route prints it.
STORED_REVIEW_TIME = "2026-08-30T15:00:00Z"
# The routes that say when a clinician reviewed the member's results, by app, typed here.
REVIEW_ROUTES = {"lab /members/{member_id}/requisitions", "lab /api/v1/requisitions", "lab /members/{member_id}/action-plan"}
# A caller who is not the route's role is refused before anything is looked up: clinician routes and the feed's own routes.
REFUSED = (401, 403)
# Every route that is not GET, by app, method and template. Each answers with no result: a booking, an empty 204,
# a clinician's escalation record, the feed's receipt, a test control's empty 204, or the gateway's reset.
WRITES = {
    "lab DELETE /members/{member_id}/appointments/{appointment_id}",
    "lab POST /members/{member_id}/appointments",
    "lab POST /clinician/escalations/{escalation_id}/acknowledge",
    "lab POST /clinician/escalations/{escalation_id}/release",
    "lab POST /feed/lab-results",
    "lab POST /_test/partner/fail-next",
    "lab POST /_test/partner/delay-next",
    "lab POST /_test/partner/take",
    "gateway POST /debug/reset",
}


def marked_store() -> tuple[Store, str, set[str]]:
    """The seeded store with every finished result's text replaced by a marker; (store, a member id, the markers)."""
    store = seeded_store()
    markers: set[str] = set()
    for member_id in store.ids():
        record = store.get(member_id)
        assert record is not None
        for row in (r for r in record.results if r["testResult"] is not None):
            row["testResult"] = f"8642.{len(markers) + 1:03d}"
            markers.add(row["testResult"])
    return store, store.ids()[0], markers


def _value_for(name: str, member_id: str, result_id: str) -> str:
    known = {"member_id": member_id, "result_id": result_id, "metric": "hrv_sdnn", "lab_id": "lab-lincoln", "date": _weekday().isoformat(),
             "pending": "false", "escalation_id": "esc-0001", "start": f"{_weekday().isoformat()}T14:00:00+00:00"}
    if name not in known:
        raise AssertionError(f"no value for the route parameter {name!r}; add one here so the route is walked")
    return known[name]


def _weekday() -> date:
    day = date(2026, 11, 16)
    return day if day.weekday() < 5 else day + timedelta(days=7 - day.weekday())


def member_facing_apps(store: Store) -> dict[str, FastAPI]:
    """Every member-facing app, by name: the lab app on `store` with its test controls, and the gateway reading through it, with imaging stubbed."""
    lab = create_app(store, faults=frozenset(), test_controls=True)
    return {"lab": lab, "gateway": stubbed_gateway(lab)}


def _get_routes(app: FastAPI) -> list[APIRoute]:
    return [route for route in app.router.routes if isinstance(route, APIRoute) and "GET" in route.methods]


def _query_names(dependant: Dependant) -> set[str]:
    """The query parameters of a route and of every dependency it declares."""
    return {p.alias for p in dependant.query_params} | {name for sub in dependant.dependencies for name in _query_names(sub)}


def walk(shown: bool, escalation_open: bool, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Every GET route's body, by app and route template, asked as the member, with may_see answering `shown` for every
    version and escalation_open answering `escalation_open` for every result."""
    monkeypatch.setattr(EscalationDesk, "may_see", lambda self, record, result_id, version: shown)
    monkeypatch.setattr(EscalationDesk, "escalation_open", lambda self, member_id, result_id: escalation_open)
    store, member_id, _ = marked_store()
    record = store.get(member_id)
    assert record is not None
    result_id = next(r["id"] for r in record.results if r["testResult"] is not None and r["id"] not in record.hidden_result_ids)
    headers = {"X-Member-Id": member_id, "Authorization": f"Bearer {local_auth.mint(member_id)}"}
    bodies: dict[str, str] = {}
    for name, app in member_facing_apps(store).items():
        client = TestClient(app)
        # The router lists every route the app serves, with its parameters, so a new route is walked here unedited.
        for route in _get_routes(app):
            path = route.path
            for param in route.param_convertors:
                path = path.replace(f"{{{param}}}", _value_for(param, member_id, result_id))
            query = {name: _value_for(name, member_id, result_id) for name in _query_names(route.dependant)}
            response = client.get(path, params=query, headers=headers)
            assert response.status_code == 200 or response.status_code in REFUSED, (name, route.path, response.status_code, response.text[:200])
            bodies[f"{name} {route.path}"] = response.text
    return bodies


def _showing(bodies: dict[str, str], markers: set[str]) -> dict[str, list[str]]:
    return {route: sorted(m for m in markers if m in body)[:3] for route, body in bodies.items() if any(m in body for m in markers)}


def test_with_every_version_held_no_member_route_serves_a_result_value(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies = walk(False, True, monkeypatch)
    assert len(bodies) >= 20
    assert _showing(bodies, marked_store()[2]) == {}


def test_with_every_version_shown_the_routes_that_serve_results_serve_them(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies = walk(True, False, monkeypatch)
    assert set(_showing(bodies, marked_store()[2])) == VALUE_ROUTES


def _stating_the_stored_review(bodies: dict[str, str]) -> set[str]:
    return {route for route, body in bodies.items() if STORED_REVIEW_TIME in body}


def test_with_every_version_held_no_route_says_when_the_requisition_was_reviewed(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _stating_the_stored_review(walk(False, True, monkeypatch)) == set()


def test_with_every_version_shown_and_every_escalation_open_no_route_says_when_the_requisition_was_reviewed(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _stating_the_stored_review(walk(True, True, monkeypatch)) == set()


def test_with_every_version_shown_and_no_escalation_open_the_routes_that_state_the_review_state_the_stored_one(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _stating_the_stored_review(walk(True, False, monkeypatch)) == REVIEW_ROUTES


def test_the_walk_reaches_the_test_controls_and_the_member_routes() -> None:
    walked = {route.path for route in _get_routes(member_facing_apps(marked_store()[0])["lab"])}
    assert {"/_test/activity", "/_test/clock", "/_test/partner/holder", "/members/{member_id}/appointments"} <= walked


def test_every_write_route_is_typed() -> None:
    apps = member_facing_apps(marked_store()[0])
    writes = {f"{name} {method} {route.path}" for name, app in apps.items() for route in app.router.routes
              if isinstance(route, APIRoute) for method in route.methods - {"GET", "HEAD"}}
    assert writes == WRITES


def _returns_a_member_view(dependant: Dependant) -> bool:
    """True when a dependency the route declares itself is a callable annotated to return a MemberView.

    Checked: the return annotation of each dependency in the route's own signature. A MemberView reached only through
    another dependency is not counted, because a handler handed something else by a wrapper holds no view to read from.
    Not checked: that the annotated callable asks the gate. app/main.py has one such callable, `owned`, and it does.
    """
    return any(get_type_hints(sub.call).get("return") is MemberView for sub in dependant.dependencies if sub.call is not None)


def test_every_lab_member_route_takes_its_member_through_the_gate() -> None:
    routes = [route for route in create_app(seeded_store(), faults=frozenset()).router.routes
              if isinstance(route, APIRoute) and route.path.startswith("/members/{member_id}")]
    assert "/members/{member_id}/appointments/{appointment_id}" in {route.path for route in routes}
    assert [f"{sorted(route.methods)} {route.path}" for route in routes if not _returns_a_member_view(route.dependant)] == []


def test_a_route_counts_as_gated_only_when_its_own_signature_takes_the_member_view() -> None:
    store = seeded_store()
    gate = member_gate(create_app(store, faults=frozenset()))
    member_id = store.ids()[0]

    def owned() -> MemberView:
        view = gate.view_for(member_id, member_id)
        assert view is not None
        return view

    def owner(view: MemberView = Depends(owned)) -> str:
        return view.member_id

    app = FastAPI()

    @app.get("/declared")
    def declared(view: MemberView = Depends(owned)) -> str:
        return view.member_id

    @app.get("/wrapped")
    def wrapped(member: str = Depends(owner)) -> str:
        return member

    @app.get("/bare")
    def bare() -> str:
        return member_id

    gated = {route.path: _returns_a_member_view(route.dependant) for route in app.router.routes if isinstance(route, APIRoute)}
    assert gated == {"/declared": True, "/wrapped": False, "/bare": False}
    # Each route answers, so the three differ only in how the view reaches the handler.
    client = TestClient(app)
    assert [client.get(path).json() for path in gated] == [member_id] * 3


def _builds_a_fastapi_app(source: Path) -> bool:
    tree = ast.parse(source.read_text(encoding="utf-8"))
    return any(isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "FastAPI" for node in ast.walk(tree))


def test_every_fastapi_app_in_the_repo_is_walked() -> None:
    builders = {path.relative_to(ROOT).as_posix() for folder in ("app", "services") for path in (ROOT / folder).rglob("*.py") if _builds_a_fastapi_app(path)}
    assert builders == {"app/main.py", "services/gateway/app.py"}


def test_the_gate_gives_a_view_only_to_the_member_it_belongs_to() -> None:
    store = seeded_store()
    gate = member_gate(create_app(store, faults=frozenset()))
    first, second = store.ids()[:2]
    view = gate.view_for(first, first)
    assert view is not None and view.member_id == first
    assert (gate.view_for(first, second), gate.view_for("nobody", "nobody")) == (None, None)


def test_a_history_asked_for_a_member_the_store_does_not_have_is_refused() -> None:
    store = seeded_store()
    gate = member_gate(create_app(store, faults=frozenset()))
    view = gate.view_for(store.ids()[0], store.ids()[0])
    assert view is not None
    stranger = replace(view, member_id="nobody")
    with pytest.raises(LookupError, match="a view names member nobody, whom the store does not have"):
        gate.history(stranger, view.rows[0].row["id"])


def test_member_gate_refuses_an_app_create_app_did_not_build() -> None:
    with pytest.raises(TypeError, match="has no member gate"):
        member_gate(FastAPI())
