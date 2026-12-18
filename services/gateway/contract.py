"""The gateway's consumer contract with the imaging service, written with pact-python.

    python -m services.gateway.contract            # rewrite services/contracts/member-gateway-imaging-service.json
    python -m services.gateway.contract --check    # exit 1 when the committed contract is stale

Only what the gateway reads is in the contract: the study list, with the fields
services/gateway/imaging_client.py checks (STUDY_FIELDS). Each request carries X-Member-Id
with the member it reads for, so a client that stops sending it breaks the contract. The
contract does not show that the provider enforces the header, because every interaction
sends the right one; OwnershipTests.cs in the .NET test project checks that. Values are matched by type or
pattern, so the provider may change its data; it may not rename, drop or retype a field.
tests/services/test_contract_consumer.py runs the gateway's client against the Pact mock
server built from these interactions. The .NET test project verifies the provider against
the committed file (ProviderContractTests).
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from pact import Pact, match

from services.gateway.imaging_client import MEMBER_HEADER, STUDY_FIELDS

CONSUMER, PROVIDER = "member-gateway", "imaging-service"
CONTRACT = Path(__file__).resolve().parents[1] / "contracts" / f"{CONSUMER}-{PROVIDER}.json"
ISO_UTC = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$"
STATUS = r"^(registered|preliminary|final)$"
MODALITY = r"^(MR|CT|US|DX)$"


def study_shape(member_id: str, *, final: bool) -> dict[str, Any]:
    shape: dict[str, Any] = {
        "id": match.str("00000000-0000-5000-8000-000000000001"),
        "memberId": member_id,
        "modality": match.regex("MR", regex=MODALITY),
        "modalityDisplay": match.str("MRI"),
        "bodyRegion": match.str("Brain"),
        "status": match.regex("final" if final else "registered", regex=STATUS),
        "performedAt": match.regex("2026-09-02T14:30:00Z", regex=ISO_UTC),
        # Findings are text on a final study and null before it; the two interactions pin each case.
        "findingsSummary": match.str("Synthetic report text.") if final else None,
        "version": match.int(1),
    }
    assert set(shape) >= set(STUDY_FIELDS), "the contract must cover every field the client reads"
    return shape


def define(ids: dict[str, str]) -> Pact:
    """Interactions keyed to the seeded members (labels from app.store)."""
    pact = Pact(CONSUMER, PROVIDER).with_specification("V4")
    (
        pact.upon_receiving("a request for the studies of a member with final studies")
        .with_request("GET", f"/members/{ids['reviewed']}/studies")
        .with_header(MEMBER_HEADER, ids["reviewed"])
        .will_respond_with(200)
        .with_body(match.each_like(study_shape(ids["reviewed"], final=True), min=1), content_type="application/json")
    )
    (
        pact.upon_receiving("a request for the studies of a member whose studies are not final")
        .with_request("GET", f"/members/{ids['blocked']}/studies")
        .with_header(MEMBER_HEADER, ids["blocked"])
        .will_respond_with(200)
        .with_body(match.each_like(study_shape(ids["blocked"], final=False), min=1), content_type="application/json")
    )
    (
        pact.upon_receiving("a request for the studies of a member with no imaging")
        .with_request("GET", f"/members/{ids['awaiting']}/studies")
        .with_header(MEMBER_HEADER, ids["awaiting"])
        .will_respond_with(200)
        .with_body([], content_type="application/json")  # type: ignore[arg-type]  # an empty JSON array is a valid body
    )
    return pact


def normalized(text: str) -> dict[str, Any]:
    """The contract without the tool versions pact-python writes into metadata."""
    data = json.loads(text)
    data.get("metadata", {}).pop("pactRust", None)
    data.get("metadata", {}).pop("pactPython", None)
    return data


def render(ids: dict[str, str]) -> str:
    with tempfile.TemporaryDirectory(prefix="pact-") as tmp:
        define(ids).write_file(tmp, overwrite=True)
        text = (Path(tmp) / CONTRACT.name).read_text(encoding="utf-8")
    return json.dumps(normalized(text), indent=2, sort_keys=True) + "\n"


def main(argv: list[str] | None = None) -> int:
    from services.imaging_data import member_ids

    parser = argparse.ArgumentParser(description="Write or check the gateway's consumer contract.")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    text = render(member_ids())
    if args.check:
        if not CONTRACT.exists() or CONTRACT.read_text(encoding="utf-8") != text:
            print(f"stale: {CONTRACT.name}; run python -m services.gateway.contract", file=sys.stderr)
            return 1
        return 0
    CONTRACT.parent.mkdir(parents=True, exist_ok=True)
    CONTRACT.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
