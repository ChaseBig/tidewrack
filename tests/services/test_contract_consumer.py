"""Consumer side of the gateway-imaging contract: the gateway's own client against the Pact mock server."""

from __future__ import annotations

import json

from services.gateway import contract
from services.gateway.imaging_client import STUDY_FIELDS, ImagingClient, RetryPolicy
from services.gateway.tracing import Tracing
from services.imaging_data import member_ids


def test_committed_contract_matches_the_consumer_definition() -> None:
    assert contract.main(["--check"]) == 0, "run python -m services.gateway.contract and commit the file"


def test_gateway_client_works_against_the_contract() -> None:
    ids = member_ids()
    pact = contract.define(ids)
    # The mock server fails the block on exit if a request missed or an interaction went unused.
    with pact.serve() as server:
        client = ImagingClient(str(server.url), Tracing().tracer, frozenset(), RetryPolicy(attempts=1))
        try:
            final = client.studies(ids["reviewed"])
            in_progress = client.studies(ids["blocked"])
            none = client.studies(ids["awaiting"])
        finally:
            client.close()
    assert final and all(isinstance(s["findingsSummary"], str) and s["status"] == "final" for s in final)
    assert in_progress and all(s["findingsSummary"] is None for s in in_progress)
    assert none == []


def test_every_interaction_pins_every_field_the_client_reads() -> None:
    data = json.loads(contract.CONTRACT.read_text(encoding="utf-8"))
    assert data["consumer"]["name"] == "member-gateway" and data["provider"]["name"] == "imaging-service"
    for interaction in data["interactions"]:
        for study in interaction["response"]["body"]["content"]:
            assert set(STUDY_FIELDS) <= set(study), interaction["description"]


def test_tool_versions_are_left_out_so_upgrades_do_not_dirty_the_file() -> None:
    raw = json.dumps({"metadata": {"pactRust": {"ffi": "1"}, "pactPython": "4", "pactSpecification": {"version": "4.0"}}})
    assert contract.normalized(raw) == {"metadata": {"pactSpecification": {"version": "4.0"}}}
