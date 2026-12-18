"""Validate the FHIR R4 export with Python alone: the official R4 JSON Schema, then the Bundle rules the schema cannot state.

    python -m quality.fhir_validate               # every Bundle of the corpus; exit 1 on any problem
    python -m quality.fhir_validate --write DIR   # also write each Bundle to DIR, for `make fhir-validate-hl7`

The schema is HL7's fhir.schema.json for R4 (4.0.1), vendored as quality/fhir_r4/fhir.schema.json.zip
with its description texts removed and every rule kept. It refuses an element R4 does not define, a value of the wrong type or pattern, a
code outside a required code list and a missing required complex element. It cannot require a primitive, since R4
JSON may carry a primitive's extensions apart from its value (`status` and `_status`): an Observation with no status
passes it. Nor does it hold FHIR's invariants or reference rules. So `bundle_problems` also checks what this export
depends on:

- the primitives the R4 StructureDefinitions give a minimum of 1 in each resource type the export writes;
- each extension is one generator/fhir_definitions defines, with a value of the type its definition gives;
- each fullUrl is the urn:uuid of its resource's id, and no two entries sharing one carry the same versionId or both
  none: bdl-7 holds fullUrl & meta.versionId distinct, so a bare entry and a versioned one may share a fullUrl;
- every reference resolves inside the Bundle;
- every UCUM code is on quality/fhir_r4/ucum-codes.txt;
- a report that says it is done lists no result that is still pending.

The corpus is every Bundle the generator writes for the member scenarios, both sexes, every requisition status and
type, a member with several requisitions, a member with a corrected result, and the saved member-app responses in
tests/target/replay_ranges_on_details/ (exported as served, without the synthetic tag).
"""

from __future__ import annotations

import argparse
import json
import sys
import zipfile
from collections import Counter
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

import jsonschema_rs

from generator.catalog import Sex
from generator.fhir import UCUM, LabReference, Payload, bundles, dumps, export_requisition, lab_reference
from generator.member_app import REQUISITION_STATUSES, REQUISITION_TYPES, MemberAppMember, member, trend
from generator.scenarios import Scenario

HERE = Path(__file__).resolve().parent / "fhir_r4"
SCHEMA_ZIP = HERE / "fhir.schema.json.zip"
UCUM_CODES = HERE / "ucum-codes.txt"
DEFINITIONS = Path(__file__).resolve().parent.parent / "generator" / "fhir_definitions"
REPLAY = Path(__file__).resolve().parent.parent / "tests" / "target" / "replay_ranges_on_details"
PENDING_STATUSES = frozenset({"registered", "preliminary"})
DONE_REPORT_STATUSES = frozenset({"final", "corrected", "amended", "appended"})
# The primitive elements with a minimum cardinality of 1 in the R4 StructureDefinition of each resource type the
# export writes (Patient, Organization, Practitioner and Specimen have none), and Extension.url on every extension.
REQUIRED_PRIMITIVES = {
    "Bundle": ("type",),
    "DiagnosticReport": ("status",),
    "Observation": ("status",),
    "Provenance": ("recorded",),
    "ServiceRequest": ("status", "intent"),
}

Bundle = dict[str, Any]
PriorVersions = Mapping[str, Sequence[Payload]]


@lru_cache(maxsize=1)
def _schema() -> dict[str, Any]:
    with zipfile.ZipFile(SCHEMA_ZIP) as archive:
        loaded: dict[str, Any] = json.loads(archive.read("fhir.schema.json"))
    return loaded


@lru_cache(maxsize=None)
def _validator(resource_type: str) -> Any:
    schema = _schema()
    if resource_type not in schema["definitions"]:
        raise ValueError(f"R4 defines no resource {resource_type!r}")
    return jsonschema_rs.validator_for({"$schema": schema["$schema"], "definitions": schema["definitions"], "$ref": f"#/definitions/{resource_type}"})


def listed_codes(path: Path) -> tuple[str, ...]:
    """The codes of a list under quality/fhir_r4, in its order: the text before the first tab on each line that is
    neither empty nor a `#` comment."""
    lines = path.read_text(encoding="utf-8").splitlines()
    return tuple(line.split("\t", 1)[0] for line in lines if line and not line.startswith("#"))


@lru_cache(maxsize=1)
def ucum_codes() -> frozenset[str]:
    """The UCUM codes on the checked-in list."""
    return frozenset(listed_codes(UCUM_CODES))


def schema_problems(resource: Mapping[str, Any]) -> list[str]:
    """Where one resource breaks the R4 JSON Schema, as `Type/id path: message`."""
    kind = resource.get("resourceType")
    if not isinstance(kind, str):
        return ["a resource with no resourceType"]
    where = f"{kind}/{resource.get('id')}"
    return [f"{where} /{'/'.join(map(str, e.instance_path))}: {e.message}" for e in _validator(kind).iter_errors(resource)]


def required_problems(resource: Mapping[str, Any]) -> list[str]:
    """The 1..1 primitives the schema cannot require: missing from a resource, or an extension with no url."""
    kind = resource.get("resourceType")
    where = f"{kind}/{resource.get('id')}"
    missing = [f"{where}: {kind}.{name} is required (min 1) and missing" for name in REQUIRED_PRIMITIVES.get(str(kind), ()) if name not in resource]
    return missing + [f"{where}: an extension with no url" for node in _walk(resource) for ext in node.get("extension", []) if "url" not in ext]


@lru_cache(maxsize=1)
def extension_types() -> dict[str, str]:
    """The value[x] type of each extension generator/fhir_definitions defines, by its url."""
    types: dict[str, str] = {}
    for path in sorted(DEFINITIONS.glob("StructureDefinition-*.json")):
        definition = json.loads(path.read_text(encoding="utf-8"))
        [value] = [e for e in definition["differential"]["element"] if e["path"] == "Extension.value[x]"]
        types[definition["url"]] = value["type"][0]["code"]
    return types


def extension_problems(resource: Mapping[str, Any]) -> list[str]:
    """An extension whose url is in this export's namespace and has no definition, or whose value is of another type."""
    where = f"{resource.get('resourceType')}/{resource.get('id')}"
    known = extension_types()
    problems = []
    for node in _walk(resource):
        for ext in node.get("extension", []):
            url = ext.get("url", "")
            if url not in known:
                problems.append(f"{where}: extension {url!r} has no definition in {DEFINITIONS.name}")
            elif f"value{known[url][0].upper()}{known[url][1:]}" not in ext:
                problems.append(f"{where}: extension {url!r} needs a value of type {known[url]}")
    return problems


def _walk(node: Any) -> Iterator[Mapping[str, Any]]:
    if isinstance(node, Mapping):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value)


def _entries(bundle: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    entries = bundle.get("entry")
    if not isinstance(entries, list):
        raise TypeError("a Bundle without an entry list")
    return entries


def _full_url_problems(entries: Sequence[Mapping[str, Any]]) -> list[str]:
    problems = []
    versions: dict[str, list[Any]] = {}
    for entry in entries:
        resource = entry["resource"]
        if entry.get("fullUrl") != f"urn:uuid:{resource.get('id')}":
            problems.append(f"{resource['resourceType']}/{resource.get('id')}: fullUrl {entry.get('fullUrl')!r} is not the urn:uuid of its id")
        if "fullUrl" in entry:
            versions.setdefault(entry["fullUrl"], []).append(resource.get("meta", {}).get("versionId"))
    for url, ids in versions.items():
        if len(set(ids)) != len(ids):
            problems.append(f"bdl-7: {len(ids)} entries share the fullUrl {url} and two of them carry the same meta.versionId, or both carry none")
    return problems


def _reference_problems(entries: Sequence[Mapping[str, Any]]) -> list[str]:
    urls = {entry.get("fullUrl") for entry in entries}
    return [
        f"{entry['resource']['resourceType']}/{entry['resource'].get('id')}: reference {node['reference']!r} resolves to no entry"
        for entry in entries
        for node in _walk(entry["resource"])
        if isinstance(node.get("reference"), str) and node["reference"] not in urls
    ]


def _ucum_problems(entries: Sequence[Mapping[str, Any]]) -> list[str]:
    known = ucum_codes()
    return [
        f"{entry['resource']['resourceType']}/{entry['resource'].get('id')}: UCUM code {node.get('code')!r} is not on {UCUM_CODES.name}"
        for entry in entries
        for node in _walk(entry["resource"])
        if node.get("system") == UCUM and node.get("code") not in known
    ]


def _report_problems(entries: Sequence[Mapping[str, Any]]) -> list[str]:
    """A report that says it is done may not list a result that is not."""
    by_url = {entry.get("fullUrl"): entry["resource"] for entry in entries}
    problems = []
    for entry in entries:
        report = entry["resource"]
        if report["resourceType"] != "DiagnosticReport" or report.get("status") not in DONE_REPORT_STATUSES:
            continue
        pending = [ref["reference"] for ref in report.get("result", []) if by_url.get(ref["reference"], {}).get("status") in PENDING_STATUSES]
        if pending:
            problems.append(f"DiagnosticReport/{report.get('id')} is {report['status']} while {len(pending)} of its results are pending")
    return problems


def bundle_problems(bundle: Mapping[str, Any]) -> list[str]:
    """Every problem with one Bundle: its schema, then the rules the schema cannot state."""
    entries = _entries(bundle)
    shell = {**bundle, "entry": [{k: v for k, v in e.items() if k != "resource"} for e in entries]}
    problems = schema_problems(shell) + required_problems(shell)
    for entry in entries:
        problems += schema_problems(entry["resource"]) + required_problems(entry["resource"]) + extension_problems(entry["resource"])
    return problems + _full_url_problems(entries) + _reference_problems(entries) + _ucum_problems(entries) + _report_problems(entries)


def replay_reference() -> LabReference:
    """The saved catalog and details responses, which map no LOINC code."""
    return lab_reference(_read_replay("biomarkers.json"), _read_replay("biomarker-details.json"), {})


def _read_replay(name: str) -> Any:
    return json.loads((REPLAY / name).read_text(encoding="utf-8"))


def _corrected() -> tuple[MemberAppMember, PriorVersions]:
    """A member one of whose results the lab corrected: "21.0" sent first, then the value the requisition holds."""
    m = member(7, Sex.FEMALE, [Scenario.NORMAL], biomarkers=["tsh"])
    [result] = m.results
    earlier = {**result, "testResult": "21.0", "testResultOutOfRange": True, "createdAt": "2026-07-16T09:00:00Z"}
    return m, {result["id"]: [earlier]}


def members() -> list[tuple[str, MemberAppMember, PriorVersions]]:
    """(label, member, earlier versions of its results) for every synthetic member the corpus exports."""
    out: list[tuple[str, MemberAppMember, PriorVersions]] = []
    for sex in Sex:
        out += [(f"member seed {seed} {sex.value}", member(seed, sex, list(Scenario)), {}) for seed in (1, 7, 42)]
        out += [
            (f"member {sex.value} {status} {kind}", member(3, sex, list(Scenario), status=status, requisition_type=kind), {})
            for status in REQUISITION_STATUSES
            for kind in REQUISITION_TYPES
        ]
        out.append((f"member {sex.value} nothing withheld", member(5, sex, list(Scenario), nothing_withheld=True), {}))
    out.append(("trend of three requisitions", trend(2, Sex.MALE, "ldl_c", [90, 110, 130], start=date(2025, 6, 1)), {}))
    out.append(("corrected result", *_corrected()))
    return out


def corpus() -> list[tuple[str, Bundle]]:
    """(label, Bundle) for every Bundle the module docstring lists."""
    out = [(label, b) for label, m, priors in members() for b in bundles(m, priors)]
    reference = replay_reference()
    out += [(f"replay requisition {i}", export_requisition(req, reference)) for i, req in enumerate(_read_replay("requisitions.json"), start=1)]
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fhir_validate", description="Validate every Bundle the FHIR R4 export writes.")
    parser.add_argument("--write", type=Path, help="also write each Bundle to this folder as bundle-NNN.json")
    args = parser.parse_args(argv)
    found = corpus()
    counts: Counter[str] = Counter()
    problems: list[str] = []
    for number, (label, bundle) in enumerate(found, start=1):
        counts.update(e["resource"]["resourceType"] for e in bundle["entry"])
        problems += [f"{label}: {p}" for p in bundle_problems(bundle)]
        if args.write is not None:
            args.write.mkdir(parents=True, exist_ok=True)
            (args.write / f"bundle-{number:03d}.json").write_text(dumps(bundle), encoding="utf-8")
    for problem in problems:
        print(problem)
    kinds = ", ".join(f"{kind} {count}" for kind, count in sorted(counts.items()))
    print(f"{len(found)} Bundles, {sum(counts.values())} resources ({kinds}): {len(problems)} problems")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
