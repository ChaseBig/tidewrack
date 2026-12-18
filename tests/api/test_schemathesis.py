"""Property-based API tests generated from the app's own OpenAPI schema.

Schemathesis sends generated paths, ids and headers and checks that the app
never returns a server error and that every response matches its schema.
"""

from __future__ import annotations

import schemathesis
from hypothesis import HealthCheck, settings
from schemathesis.specs.openapi.checks import positive_data_acceptance

from app.main import create_app
from app.store import seeded_store

STORE = seeded_store()
APP = create_app(STORE, faults=frozenset())
schema = schemathesis.openapi.from_asgi("/openapi.json", APP)
REAL_ID = STORE.ids()[0]

# Scheduling rules (booking window, 10-minute grid, draw hours) can't be written in
# OpenAPI, so a schema-valid request can still earn a documented 400. Every other
# check still runs on these paths.
BUSINESS_RULE_PATHS = {"/members/{member_id}/slots", "/members/{member_id}/appointments"}


@schema.parametrize()
@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much])
def test_api_conforms_to_its_schema(case) -> None:
    # Half the time act as the actual owner so the 200 paths get exercised too.
    if case.path_parameters and len(str(case.path_parameters.get("member_id", ""))) % 2 == 0:
        case.path_parameters["member_id"] = REAL_ID
        case.headers = {**(case.headers or {}), "X-Member-Id": REAL_ID}
    excluded = [positive_data_acceptance] if case.operation.path in BUSINESS_RULE_PATHS else []
    case.call_and_validate(excluded_checks=excluded)
