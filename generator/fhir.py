"""FHIR R4 export of the member app's requisitions payload: one Bundle per requisition.

Labs do not send FHIR here; Quest reports to a partner as HL7 v2 ORU^R01. The provider exposes results to outside
AI clients through its MCP connector, and this export is the shape a FHIR R4 reader of them would take. It reads the
payload as the member app serves it and writes it as R4 without changing a value: the lab's text, flag and range text
all survive, and docs/fhir-export.md maps each field to its element with the reason.

A Bundle (type collection) holds the Patient, the performing lab as an Organization, the reviewing physician as a
Practitioner, one ServiceRequest per ordered package (all sharing the requisition as ServiceRequest.requisition), one
Specimen per visit, the DiagnosticReport and one Observation per result. Every fullUrl is a urn:uuid and every
reference points at one. Ids are the payload's own (Patient, Observation) or derived from them with uuid5, so the
same payload always gives the same bytes.

The served values win. Interpretation is the lab's testResultOutOfRange, given a direction where the result's place
against the printed range shows one and raised to a critical code where the value lies in a critical tier of
the provider's details payload. Where that place and the flag disagree, the flag stands.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Optional, Sequence

from contracts.member_app import Critical
from generator.catalog import CATALOG
from generator.fhir_units import ucum_code
from generator.member_app import MemberAppMember, catalog, details
from oracles.critical import critical_tier
from oracles.ranges import RangeKind, RangeParseError, parse_range, spelling_of
from oracles.results import Censor, Classification, Measure, ResultParseError, parse_result, place

Resource = dict[str, Any]
Payload = Mapping[str, Any]

# A domain reserved for examples (RFC 6761), so no URI here claims to be the provider's or Quest's.
BASE = "https://fhir.tidewrack.example"
LAB_RESULT_TEXT = f"{BASE}/StructureDefinition/lab-result-text"
LAB_RESULT_UNIT = f"{BASE}/StructureDefinition/lab-result-unit"
CRITICAL_PRIORITY = f"{BASE}/StructureDefinition/critical-priority"
QUEST_RESULT_CODE = f"{BASE}/CodeSystem/quest-result-code"
REQUISITION_TYPE = f"{BASE}/CodeSystem/requisition-type"
PACKAGE = f"{BASE}/CodeSystem/package"
PATIENT_IDENTIFIER = f"{BASE}/NamingSystem/patient-identifier"
LAB_PROVIDER = f"{BASE}/NamingSystem/lab-provider"
VISIT_CONFIRMATION = f"{BASE}/NamingSystem/visit-confirmation-code"
OPTIMAL_RANGE = f"{BASE}/CodeSystem/reference-range-type"

LOINC = "http://loinc.org"
UCUM = "http://unitsofmeasure.org"
SNOMED = "http://snomed.info/sct"
RFC3986 = "urn:ietf:rfc:3986"
INTERPRETATION = "http://terminology.hl7.org/CodeSystem/v3-ObservationInterpretation"
OBSERVATION_CATEGORY = "http://terminology.hl7.org/CodeSystem/observation-category"
REPORT_CATEGORY = "http://terminology.hl7.org/CodeSystem/v2-0074"
RANGE_MEANING = "http://terminology.hl7.org/CodeSystem/referencerange-meaning"
DATA_OPERATION = "http://terminology.hl7.org/CodeSystem/v3-DataOperation"
SYNTHETIC_TAG = {"tag": [{"system": "urn:tidewrack", "code": "synthetic"}]}

# LOINC 11502-2, the code for a report that gathers a requisition's lab results, with LOINC's display as HL7's R4
# core package hl7.fhir.r4.core 4.0.1 lists it in package/ValueSet-c80-doc-typecodes.json; `make fhir-validate-hl7`
# compares it with that file. A result's LOINC coding carries no display: this repo holds no LOINC release to take
# LOINC's display from for those codes, and a validator that checks terminology flags a display that is not LOINC's.
LAB_REPORT_LOINC = ("11502-2", "Laboratory report")
LAB_REPORT_CODE = {"coding": [{"system": LOINC, "code": LAB_REPORT_LOINC[0], "display": LAB_REPORT_LOINC[1]}], "text": LAB_REPORT_LOINC[1]}
LAB_NAMES = {"quest": "Quest Diagnostics"}
INTERPRETATION_DISPLAY = {
    "N": "Normal", "H": "High", "L": "Low", "A": "Abnormal", "HH": "Critical high", "LL": "Critical low", "AA": "Critical abnormal",
}
# The qualitative answers with one exact SNOMED CT qualifier value each, keyed by spelling_of (case, spaces and hyphens
# folded); any other answer is sent as text alone. `make fhir-validate-hl7` finds each in SNOMED International's Global
# Patient Set, whose term for it is the display here with " (qualifier value)" after it.
SNOMED_ANSWERS = {
    "NEGATIVE": ("260385009", "Negative"),
    "POSITIVE": ("10828004", "Positive"),
    "DETECTED": ("260373001", "Detected"),
    "NOTDETECTED": ("260415000", "Not detected"),
    "REACTIVE": ("11214006", "Reactive"),
    "NONREACTIVE": ("131194007", "Non-Reactive"),
}
_COMPARATOR = {Censor.BELOW: "<", Censor.BELOW_OR_EQUAL: "<=", Censor.ABOVE: ">", Censor.ABOVE_OR_EQUAL: ">="}
_DIRECTION = {Classification.ABOVE: "H", Classification.BELOW: "L"}
_CLASS = re.compile(r"\d+/\d+")
_NAMESPACE = uuid.UUID("0b6a3f9e-2c4d-4e8a-9f1b-7d5c3a2e1f40")


@dataclass(frozen=True)
class LabReference:
    """What the export reads beside the requisitions: the catalog ids under each Quest code, the details rows by
    (catalog id, sex label), and the LOINC code for each Quest code the catalog maps one for."""

    catalog_ids_by_code: Mapping[str, tuple[str, ...]]
    detail_rows: Mapping[tuple[str, str], Payload]
    loinc_by_code: Mapping[str, str]

    def row_for(self, quest_code: str, sex_label: str) -> Optional[Payload]:
        """The details row a member of this sex is read against: the row for the sex, else the row for every sex.

        A result reaches the catalog only through its Quest code, and the saved catalog lists one code under two
        entries, one of which has no details. A code whose entries hold more than one row for the member is refused,
        since the export could not say which range or tier applies."""
        rows = [row for catalog_id in self.catalog_ids_by_code.get(quest_code, ()) if (row := self._row(catalog_id, sex_label)) is not None]
        if len(rows) > 1:
            raise ValueError(f"Quest code {quest_code!r} reaches {len(rows)} details rows for sex {sex_label!r}")
        return rows[0] if rows else None

    def _row(self, catalog_id: str, sex_label: str) -> Optional[Payload]:
        return self.detail_rows.get((catalog_id, sex_label)) or self.detail_rows.get((catalog_id, "All"))


def lab_reference(catalog_payload: Sequence[Payload], details_payload: Sequence[Payload], loinc_by_code: Mapping[str, str]) -> LabReference:
    """Index the catalog and details payloads as the member app serves them."""
    ids: dict[str, tuple[str, ...]] = {}
    for entry in catalog_payload:
        code = entry["questBiomarkerCode"]
        if code is not None:
            ids[code] = (*ids.get(code, ()), entry["id"])
    rows = {(row["biomarkerId"], row["sex"]): row for row in details_payload}
    return LabReference(ids, rows, dict(loinc_by_code))


def generated_reference() -> LabReference:
    """The reference data of the synthetic catalog, which maps a LOINC code for every biomarker."""
    return lab_reference(catalog(), details(), {b.quest_code: b.loinc for b in CATALOG.values()})


def _derived_id(kind: str, *parts: str) -> str:
    return str(uuid.uuid5(_NAMESPACE, ":".join((kind, *parts))))


def _urn(resource_id: str) -> str:
    """The fullUrl of a resource whose id is a UUID. A payload id that is not one in canonical form is refused."""
    try:
        canonical = str(uuid.UUID(resource_id))
    except ValueError:
        raise ValueError(f"id {resource_id!r} is not a UUID, so it cannot be a urn:uuid fullUrl") from None
    if canonical != resource_id:
        raise ValueError(f"id {resource_id!r} is not in canonical UUID form")
    return f"urn:uuid:{resource_id}"


def _ref(resource_id: str) -> dict[str, str]:
    return {"reference": _urn(resource_id)}


def _when(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _instant(text: str, field: str) -> str:
    """A payload timestamp as an R4 instant, verbatim. An instant needs a time zone."""
    if _when(text).tzinfo is None:
        raise ValueError(f"{field} {text!r} has no UTC offset, and a FHIR instant needs one")
    return text


def _decimal(value: float) -> int | float:
    """A number as JSON writes it most plainly: 65 rather than 65.0."""
    return int(value) if value.is_integer() else value


def _coding(system: str, code: str, display: str) -> dict[str, str]:
    return {"system": system, "code": code, "display": display}


def _with_meta(resource: Resource, synthetic: bool, version: Optional[int] = None) -> Resource:
    """The resource with `meta` after its id: the version, and the synthetic tag on a generated member's resources."""
    meta: dict[str, Any] = {}
    if version is not None:
        meta["versionId"] = str(version)
    if synthetic:
        meta.update(SYNTHETIC_TAG)
    head = {"resourceType": resource["resourceType"], "id": resource["id"], **({"meta": meta} if meta else {})}
    return {**head, **{k: v for k, v in resource.items() if k not in head}}


def _quantity(value: float, unit: Optional[str], comparator: Optional[str] = None) -> dict[str, Any]:
    quantity: dict[str, Any] = {"value": _decimal(value)}
    if comparator:
        quantity["comparator"] = comparator
    if unit:
        quantity["unit"] = unit
        code = ucum_code(unit)
        if code is not None:
            quantity.update({"system": UCUM, "code": code})
    return quantity


def _amount(text: str) -> Optional[tuple[float, Optional[str]]]:
    """(number, FHIR comparator) for a plain or censored amount ("94", "<0.2", "> OR = 60", "<0.8 NEG", "300+");
    None for anything else: words, grades ("2+"), classes ("1/2"), titers, spans and numbers the lab marked."""
    try:
        read = parse_result(text)
    except ResultParseError:
        return None
    if read.value is None or read.measure is not Measure.AMOUNT or read.span_top is not None or read.lab_called is not None:
        return None
    return read.value, _COMPARATOR.get(read.censor)


def _is_words(text: str) -> bool:
    try:
        read = parse_result(text)
    except ResultParseError:
        return False
    return read.text is not None and _CLASS.fullmatch(read.text) is None


def _value(result: Payload) -> dict[str, Any]:
    """value[x] for a finished result. A valueQuantity carries the lab's text verbatim, since a JSON number loses the
    comparator's spelling, a label after it and trailing zeros ("2.10"). A word or other text carries the lab's unit,
    where it sent one ("NONE SEEN" in "/HPF"), since neither a CodeableConcept nor a string has a unit element."""
    text: str = result["testResult"]
    unit: Optional[str] = result["measurementUnits"]
    amount = _amount(text)
    if amount is not None:
        number, comparator = amount
        return {"valueQuantity": {"extension": [{"url": LAB_RESULT_TEXT, "valueString": text}], **_quantity(number, unit, comparator)}}
    unit_extension = {"extension": [{"url": LAB_RESULT_UNIT, "valueString": unit}]} if unit else {}
    if not _is_words(text):
        return {"valueString": text, **({"_valueString": unit_extension} if unit_extension else {})}
    answer = SNOMED_ANSWERS.get(spelling_of(text))
    coding = {"coding": [_coding(SNOMED, *answer)]} if answer is not None else {}
    return {"valueCodeableConcept": {**unit_extension, **coding, "text": text}}


def _lab_range(text: str, unit: Optional[str]) -> dict[str, Any]:
    """Quest's range: its text verbatim, with low and high where the text gives a bound FHIR can hold. FHIR's low and
    high are inclusive, so an exclusive bound ("< 100") is left to the text rather than written as a wrong 100."""
    entry: dict[str, Any] = {}
    try:
        rng = parse_range(text)
    except RangeParseError:
        rng = None
    if rng is not None and rng.kind is RangeKind.NUMERIC:
        if rng.low != float("-inf") and rng.low_inclusive:
            entry["low"] = _quantity(rng.low, unit)
        if rng.high != float("inf") and rng.high_inclusive:
            entry["high"] = _quantity(rng.high, unit)
    entry["type"] = {"coding": [_coding(RANGE_MEANING, "normal", "Normal Range")], "text": "Quest reference range"}
    entry["text"] = text
    return entry


def _quest_range(result: Payload) -> Optional[dict[str, Any]]:
    text = result["questReferenceRange"]
    return None if text is None else _lab_range(text, result["measurementUnits"])


def _plain_number(text: str) -> Optional[float]:
    try:
        return float(text)
    except ValueError:
        return None


def _optimal_range(row: Optional[Payload], unit: Optional[str]) -> Optional[dict[str, Any]]:
    """the provider's optimal range from the member's details row. The text is the two bounds as the row holds them, in
    the results record's `optimalRange` form ("40-80", "-90"), since a bound can be text no number says ("<= 6", "A");
    low and high are written for a bound that is a plain number."""
    if row is None:
        return None
    low, high = ((row[key] or "").strip() for key in ("optimalRangeLow", "optimalRangeHigh"))
    if not low and not high:
        return None
    entry: dict[str, Any] = {}
    for element, text in (("low", low), ("high", high)):
        number = _plain_number(text) if text else None
        if number is not None:
            entry[element] = _quantity(number, unit)
    entry["type"] = {"coding": [_coding(OPTIMAL_RANGE, "optimal", "Provider optimal range")], "text": "Provider optimal range"}
    entry["text"] = f"{low}-{high}"
    return entry


def _tier(result: Payload, row: Optional[Payload]) -> Optional[int]:
    """The critical tier (1 or 2) the result's values lie in, from the provider's details row; None for none, for a
    result that lies partly in a tier, and for text no tier can read."""
    if row is None or row.get("critical") is None or result["testResult"] is None:
        return None
    try:
        tier = critical_tier(result["testResult"], Critical.model_validate(row["critical"]))
    except ResultParseError:
        return None
    return tier if tier in (1, 2) else None


def _interpretation(result: Payload, tier: Optional[int]) -> Optional[str]:
    """The lab's flag as a v3 interpretation code. Out of range gives H or L where the result's place against the
    printed range shows the side, else A, doubled where a critical tier applies. In range gives N where a range
    was printed; with no range there is nothing to be normal against, so no code."""
    flagged = result["testResultOutOfRange"]
    if flagged is None:
        return None
    if not flagged:
        return "N" if result["questReferenceRange"] else None
    code = _DIRECTION.get(place(result["testResult"], result["questReferenceRange"]) or Classification.INDETERMINATE, "A")
    return code * 2 if tier is not None else code


def _quest_codes(result: Payload) -> list[dict[str, str]]:
    codes = [code["externalCode"] for code in result["biomarkerLabCodes"]]
    if not codes or codes[0] != result["questBiomarkerId"]:
        raise ValueError(f"result {result['id']}: questBiomarkerId {result['questBiomarkerId']!r} is not its first lab code {codes[:1]}")
    return [_coding(QUEST_RESULT_CODE, code, result["biomarkerName"]) for code in codes]


def _code(result: Payload, reference: LabReference) -> dict[str, Any]:
    """The LOINC code where the catalog maps one, then Quest's codes. The lab's name is `text` and the display of each
    Quest code; it is not LOINC's display, so the LOINC coding carries none (see LAB_REPORT_LOINC)."""
    loinc = reference.loinc_by_code.get(result["questBiomarkerId"])
    coding = ([{"system": LOINC, "code": loinc}] if loinc else []) + _quest_codes(result)
    return {"coding": coding, "text": result["biomarkerName"]}


@dataclass(frozen=True)
class _Context:
    """What every Observation of one requisition points at."""

    patient: str
    service_requests: tuple[str, ...]
    specimen: str
    sex_label: str
    reference: LabReference
    synthetic: bool


def _organization_id(provider_id: str) -> str:
    return _derived_id("organization", provider_id)


def _observation(result: Payload, ctx: _Context, status: str, resource_id: str, version: Optional[int] = None) -> Resource:
    row = ctx.reference.row_for(result["questBiomarkerId"], ctx.sex_label)
    obs: Resource = {"resourceType": "Observation", "id": resource_id}
    tier = _tier(result, row)
    if tier is not None:
        obs["extension"] = [{"url": CRITICAL_PRIORITY, "valueInteger": tier}]
    obs.update({
        "basedOn": [_ref(sr) for sr in ctx.service_requests],
        "status": status,
        "category": [{"coding": [_coding(OBSERVATION_CATEGORY, "laboratory", "Laboratory")]}],
        "code": _code(result, ctx.reference),
        "subject": _ref(ctx.patient),
        "effectiveDateTime": result["dateOfService"],
    })
    finished = result["testResult"] is not None
    if finished:
        obs["issued"] = _instant(result["createdAt"], "createdAt")
    obs["performer"] = [_ref(_organization_id(code["providerId"])) for code in _lab_providers(result)]
    if finished:
        obs.update(_value(result))
    code = _interpretation(result, tier)
    if code is not None:
        obs["interpretation"] = [{"coding": [_coding(INTERPRETATION, code, INTERPRETATION_DISPLAY[code])]}]
    ranges = [r for r in (_quest_range(result), _optimal_range(row, result["measurementUnits"])) if r is not None]
    if ranges:
        obs["referenceRange"] = ranges
    obs["specimen"] = _ref(ctx.specimen)
    return _with_meta(obs, ctx.synthetic, version)


def _lab_providers(result: Payload) -> list[Payload]:
    """One lab code per provider, in the order the result lists them."""
    seen: dict[str, Payload] = {}
    for code in result["biomarkerLabCodes"]:
        seen.setdefault(code["providerId"], code)
    return list(seen.values())


def _observations(results: Sequence[Payload], ctx: _Context, prior_versions: Mapping[str, Sequence[Payload]]) -> list[Resource]:
    """Each result's Observation, in the payload's order. A corrected result also gets its earlier versions and the
    Provenance that says the current one revises them."""
    out: list[Resource] = []
    for result in results:
        earlier = prior_versions.get(result["id"], ())
        if earlier:
            out += _corrected(result, earlier, ctx)
        else:
            out.append(_observation(result, ctx, "registered" if result["testResult"] is None else "final", result["id"]))
    return out


def _corrected(result: Payload, earlier: Sequence[Payload], ctx: _Context) -> list[Resource]:
    """A corrected result: each earlier version as its own final Observation (id derived from the result id and the
    version number), then the current one, which keeps the result id, has status corrected and versionId one past the
    last earlier version, then a Provenance naming each earlier version as an entity the current one revises.

    Two entries with one fullUrl and two versionIds are allowed in a collection Bundle (bdl-7), but a reference to that
    fullUrl then matches both, and the HL7 validator reports it as an error. A version is kept apart for that reason."""
    snapshots = []
    for number, prior in enumerate(earlier, start=1):
        if prior["id"] != result["id"]:
            raise ValueError(f"an earlier version of result {result['id']} carries the id {prior['id']}")
        snapshots.append(_observation(prior, ctx, "final", _derived_id("observation-version", result["id"], str(number))))
    current = _observation(result, ctx, "corrected", result["id"], version=len(earlier) + 1)
    provenance = _with_meta({
        "resourceType": "Provenance",
        "id": _derived_id("provenance", result["id"], str(len(earlier) + 1)),
        "target": [_ref(result["id"])],
        "recorded": _instant(result["createdAt"], "createdAt"),
        "activity": {"coding": [_coding(DATA_OPERATION, "UPDATE", "revise")]},
        "agent": [{"who": _ref(_organization_id(code["providerId"]))} for code in _lab_providers(result)],
        "entity": [{"role": "revision", "what": _ref(snapshot["id"])} for snapshot in snapshots],
    }, ctx.synthetic)
    return [*snapshots, current, provenance]


def _patient(patient: Payload, synthetic: bool) -> Resource:
    contact = patient["patientContactInfo"]
    return _with_meta({
        "resourceType": "Patient",
        "id": patient["id"],
        "identifier": [{"system": PATIENT_IDENTIFIER, "value": patient["patientIdentifier"]}],
        "name": [{"family": patient["lname"], "given": [patient["fname"]]}],
        "telecom": [{"system": "email", "value": contact["email"]}, {"system": "phone", "value": contact["phoneNumber"]}],
        "gender": _gender(patient["biologicalSex"]),
    }, synthetic)


def _gender(biological_sex: str) -> str:
    gender = biological_sex.strip().lower()
    if gender not in ("male", "female"):
        raise ValueError(f"biologicalSex {biological_sex!r} is neither male nor female")
    return gender


def _organization(lab_code: Payload, synthetic: bool) -> Resource:
    lab = lab_code["labName"]
    if lab not in LAB_NAMES:
        raise ValueError(f"lab {lab!r} is not one of {tuple(LAB_NAMES)}")
    return _with_meta({
        "resourceType": "Organization",
        "id": _organization_id(lab_code["providerId"]),
        "identifier": [{"system": LAB_PROVIDER, "value": lab_code["providerId"]}],
        "name": LAB_NAMES[lab],
        "alias": [lab],
    }, synthetic)


def _practitioner(requisition: Payload, synthetic: bool) -> Optional[Resource]:
    physician = requisition["reviewingPhysician"]
    if physician is None:
        return None
    return _with_meta({
        "resourceType": "Practitioner",
        "id": _derived_id("practitioner", requisition["id"]),
        "name": [{"family": physician["lname"], "given": [physician["fname"]]}],
    }, synthetic)


def _service_request(requisition: Payload, visit: Payload, package: Payload, patient_id: str, synthetic: bool) -> Resource:
    kind = requisition["type"]
    return _with_meta({
        "resourceType": "ServiceRequest",
        "id": _derived_id("service-request", visit["id"], package["id"]),
        "requisition": {"system": RFC3986, "value": _urn(requisition["id"])},
        "status": "completed" if requisition["allResultsAvailable"] else "active",
        "intent": "order",
        "category": [{"coding": [_coding(REQUISITION_TYPE, kind, kind)]}],
        "code": {"coding": [_coding(PACKAGE, package["id"], package["name"])], "text": package["name"]},
        "subject": _ref(patient_id),
        "authoredOn": requisition["createdAt"],
    }, synthetic)


def _specimen(visit: Payload, patient_id: str, service_requests: Sequence[str], synthetic: bool) -> Resource:
    return _with_meta({
        "resourceType": "Specimen",
        "id": _derived_id("specimen", visit["id"]),
        "identifier": [{"system": VISIT_CONFIRMATION, "value": visit["confirmationCode"]}],
        "subject": _ref(patient_id),
        "request": [_ref(sr) for sr in service_requests],
        "collection": {"collectedDateTime": visit["visitDate"]},
    }, synthetic)


def report_status(requisition: Payload, corrected: bool) -> str:
    """DiagnosticReport.status from the requisition as served: partial until allResultsAvailable, then corrected where
    a result replaced a final value, else final. amended is never written: the payload does not say that a result
    was added after the report went final."""
    if not requisition["allResultsAvailable"]:
        return "partial"
    return "corrected" if corrected else "final"


def _effective(visits: Sequence[Payload]) -> dict[str, Any]:
    dates = [v["visitDate"] for v in visits]
    if len(dates) == 1:
        return {"effectiveDateTime": dates[0]}
    return {"effectivePeriod": {"start": min(dates, key=_when), "end": max(dates, key=_when)}}


@dataclass(frozen=True)
class _ReportIds:
    """The ids a DiagnosticReport points at."""

    patient: str
    organizations: tuple[str, ...]
    practitioner: Optional[str]
    service_requests: tuple[str, ...]
    specimens: tuple[str, ...]


def _report(requisition: Payload, ids: _ReportIds, results: Sequence[Payload], corrected: bool, synthetic: bool) -> Resource:
    report: Resource = {
        "resourceType": "DiagnosticReport",
        "id": _derived_id("report", requisition["id"]),
        "identifier": [{"system": RFC3986, "value": _urn(requisition["id"])}],
        "basedOn": [_ref(sr) for sr in ids.service_requests],
        "status": report_status(requisition, corrected),
        "category": [{"coding": [_coding(REPORT_CATEGORY, "LAB", "Laboratory")]}],
        "code": LAB_REPORT_CODE,
        "subject": _ref(ids.patient),
        **_effective(requisition["visits"]),
    }
    finished = [r["createdAt"] for r in results if r["testResult"] is not None]
    if finished:
        report["issued"] = _instant(max(finished, key=_when), "createdAt")
    report["performer"] = [_ref(org) for org in ids.organizations]
    if ids.practitioner is not None:
        report["resultsInterpreter"] = [_ref(ids.practitioner)]
    report["specimen"] = [_ref(s) for s in ids.specimens]
    report["result"] = [_ref(r["id"]) for r in results]
    if requisition["physicianNotes"]:
        report["conclusion"] = requisition["physicianNotes"]
    return _with_meta(report, synthetic)


def _entry(resource: Resource) -> dict[str, Any]:
    return {"fullUrl": _urn(resource["id"]), "resource": resource}


def export_requisition(
    requisition: Payload,
    reference: LabReference,
    prior_versions: Mapping[str, Sequence[Payload]] | None = None,
    synthetic: bool = False,
) -> dict[str, Any]:
    """The Bundle for one requisition as the member app serves it.

    `prior_versions` maps a result id to the versions the lab sent before the one the requisition holds, oldest
    first, each in the result's own shape. Such a result is exported as status corrected, after its earlier versions.
    `synthetic` tags every resource as made up, for the generator's members."""
    priors = prior_versions or {}
    unknown = set(priors) - _result_ids(requisition)
    if unknown:
        raise ValueError(f"earlier versions given for results this requisition does not hold: {sorted(unknown)}")
    patient = requisition["patient"]
    results = [r for v in requisition["visits"] for r in v["biomarkerResults"]]
    labs = {code["providerId"]: code for r in results for code in _lab_providers(r)}
    organizations = [_organization(code, synthetic) for code in labs.values()]
    practitioner = _practitioner(requisition, synthetic)
    requests = {v["id"]: [_service_request(requisition, v, p, patient["id"], synthetic) for p in v["packages"]] for v in requisition["visits"]}
    specimens = {v["id"]: _specimen(v, patient["id"], [sr["id"] for sr in requests[v["id"]]], synthetic) for v in requisition["visits"]}
    sex_label = _gender(patient["biologicalSex"]).title()
    observations = [
        obs
        for v in requisition["visits"]
        for obs in _observations(
            v["biomarkerResults"],
            _Context(patient["id"], tuple(sr["id"] for sr in requests[v["id"]]), specimens[v["id"]]["id"], sex_label, reference, synthetic),
            priors,
        )
    ]
    all_requests = [sr for visit_requests in requests.values() for sr in visit_requests]
    ids = _ReportIds(
        patient["id"], tuple(o["id"] for o in organizations), None if practitioner is None else practitioner["id"],
        tuple(sr["id"] for sr in all_requests), tuple(s["id"] for s in specimens.values()),
    )
    report = _report(requisition, ids, results, bool(priors), synthetic)
    resources = [_patient(patient, synthetic), *organizations, *([practitioner] if practitioner else []), *all_requests, *specimens.values(), report, *observations]
    return {"resourceType": "Bundle", "id": _derived_id("bundle", requisition["id"]), "type": "collection", "entry": [_entry(r) for r in resources]}


def bundles(m: MemberAppMember, prior_versions: Mapping[str, Sequence[Payload]] | None = None) -> list[dict[str, Any]]:
    """One Bundle per requisition of a synthetic member, every resource tagged synthetic."""
    if not isinstance(m, MemberAppMember):
        raise TypeError("bundles needs a MemberAppMember")
    reference = generated_reference()
    priors = prior_versions or {}
    return [
        export_requisition(req, reference, {k: v for k, v in priors.items() if k in _result_ids(req)}, synthetic=True)
        for req in m.requisitions
    ]


def _result_ids(requisition: Payload) -> set[str]:
    return {r["id"] for v in requisition["visits"] for r in v["biomarkerResults"]}


def export(m: MemberAppMember, prior_versions: Mapping[str, Sequence[Payload]] | None = None) -> dict[str, Any]:
    """The Bundle of a synthetic member with one requisition. Raises on anything but a MemberAppMember, and on a member
    with several requisitions, whose Bundles `bundles` returns."""
    if not isinstance(m, MemberAppMember):
        raise TypeError("export needs a MemberAppMember")
    if len(m.requisitions) != 1:
        raise ValueError(f"export writes the Bundle of one requisition and this member has {len(m.requisitions)}; use bundles()")
    [bundle] = bundles(m, prior_versions)
    return bundle


def dumps(bundle: Mapping[str, Any]) -> str:
    """The Bundle as the bytes the export writes: two-space indent, UTF-8 text unescaped, one newline at the end."""
    return json.dumps(bundle, indent=2, ensure_ascii=False) + "\n"
