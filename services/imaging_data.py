"""Synthetic imaging studies and their answer key, for the imaging service stand-in.

    python -m services.imaging_data            # rewrite services/imaging-dotnet/data/*.json
    python -m services.imaging_data --check    # exit 1 when the committed files are stale

The studies belong to the three seeded members of the lab app (app.store), so the gateway
can show imaging next to labs for the same person. studies.json is what the provider stores,
preliminary dictation included. answer-key.json is what a member must see: cancelled studies
are not listed, and findings appear only once a study is final. The .NET tests read the
answer key; the provider never does.

All names, findings and identifiers here are fictional.
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from app.store import seeded_store

DATA_DIR = Path(__file__).resolve().parent / "imaging-dotnet" / "data"
NAMESPACE = uuid.UUID("6f1c2b4e-58a0-4d43-9a7e-2f3f1d0c9b11")

MODALITY_DISPLAY = {"MR": "MRI", "CT": "CT", "US": "Ultrasound", "DX": "X-ray"}
# Study status as stored, mapped to FHIR R4 DiagnosticReport.status.
FHIR_STATUS = {"registered": "registered", "preliminary": "preliminary", "final": "final", "cancelled": "cancelled"}
CODE_SYSTEM = "urn:tidewrack:imaging-procedure"  # a local code system; no LOINC claim is made here


@dataclass(frozen=True)
class Study:
    key: str
    member_label: str
    modality: str
    body_region: str
    status: str
    performed_at: str
    dictation: Optional[str]  # what the radiologist wrote so far; shown only when final

    def member_id(self, ids: dict[str, str]) -> str:
        return ids[self.member_label]

    def study_id(self) -> str:
        return str(uuid.uuid5(NAMESPACE, self.key))


# One member with final studies and a cancelled one, one with work in progress, one with none.
STUDIES = (
    Study("reviewed-mr-brain", "reviewed", "MR", "Brain", "final", "2026-09-02T14:30:00Z", "No acute intracranial finding. Synthetic report text."),
    Study("reviewed-us-abdomen", "reviewed", "US", "Abdomen", "final", "2026-09-10T16:05:00Z", "Normal liver size and echotexture. Synthetic report text."),
    Study("reviewed-dx-chest", "reviewed", "DX", "Chest", "cancelled", "2026-09-12T13:00:00Z", None),
    Study("blocked-ct-chest", "blocked", "CT", "Chest", "preliminary", "2026-10-01T15:45:00Z", "Preliminary: 4 mm nodule, follow-up pending. Synthetic report text."),
    Study("blocked-mr-knee", "blocked", "MR", "Knee", "registered", "2026-11-20T17:00:00Z", None),
)


def member_ids() -> dict[str, str]:
    store = seeded_store()
    return {store.get(i).label: i for i in store.ids()}  # type: ignore[union-attr]


def stored(ids: dict[str, str]) -> dict[str, Any]:
    """The provider's own store, as services/imaging-dotnet loads it."""
    return {
        "studies": [
            {
                "id": s.study_id(),
                "memberId": s.member_id(ids),
                "modality": s.modality,
                "bodyRegion": s.body_region,
                "status": s.status,
                "performedAt": s.performed_at,
                "dictation": s.dictation,
                "version": 1,
            }
            for s in STUDIES
        ]
    }


def member_view(s: Study, ids: dict[str, str]) -> dict[str, Any]:
    """One study as the member must see it."""
    return {
        "id": s.study_id(),
        "memberId": s.member_id(ids),
        "modality": s.modality,
        "modalityDisplay": MODALITY_DISPLAY[s.modality],
        "bodyRegion": s.body_region,
        "status": s.status,
        "performedAt": s.performed_at,
        "findingsSummary": s.dictation if s.status == "final" else None,
        "version": 1,
    }


def diagnostic_report(s: Study, ids: dict[str, str]) -> dict[str, Any]:
    """The FHIR R4 DiagnosticReport fields the provider must return for a listed study."""
    report: dict[str, Any] = {
        "resourceType": "DiagnosticReport",
        "id": s.study_id(),
        "status": FHIR_STATUS[s.status],
        "category": [{"coding": [{"system": "http://terminology.hl7.org/CodeSystem/v2-0074", "code": "RAD"}]}],
        "code": {"coding": [{"system": CODE_SYSTEM, "code": f"{s.modality}-{s.body_region.upper()}"}], "text": f"{MODALITY_DISPLAY[s.modality]} {s.body_region}"},
        "subject": {"reference": f"Patient/{s.member_id(ids)}"},
        "effectiveDateTime": s.performed_at,
    }
    if s.status == "final":
        report["conclusion"] = s.dictation
    return report


def answer_key(ids: dict[str, str]) -> dict[str, Any]:
    visible = [s for s in STUDIES if s.status != "cancelled"]
    members = {}
    for label in sorted(ids):
        mine = sorted((s for s in visible if s.member_label == label), key=lambda s: s.performed_at, reverse=True)
        members[ids[label]] = {"label": label, "studies": [member_view(s, ids) for s in mine]}
    return {
        "members": members,
        "reports": {s.study_id(): diagnostic_report(s, ids) for s in visible},
        "not_listed": sorted(s.study_id() for s in STUDIES if s.status == "cancelled"),
    }


def rendered() -> dict[str, str]:
    ids = member_ids()
    return {
        "studies.json": json.dumps(stored(ids), indent=2) + "\n",
        "answer-key.json": json.dumps(answer_key(ids), indent=2) + "\n",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write or check the imaging service's synthetic data and answer key.")
    parser.add_argument("--check", action="store_true", help="fail when the committed files differ from the generator")
    args = parser.parse_args(argv)
    stale = []
    for name, text in rendered().items():
        path = DATA_DIR / name
        if args.check:
            if not path.exists() or path.read_text(encoding="utf-8") != text:
                stale.append(name)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
    if stale:
        print(f"stale: {', '.join(stale)}; run python -m services.imaging_data", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
