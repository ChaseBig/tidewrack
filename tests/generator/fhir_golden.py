"""One requisition in the member app's shape, its catalog and details rows, and the Bundle the FHIR export must write.

Every value here is typed by hand, the expected Bundle included. The ids the export derives (Bundle, Organization,
Practitioner, ServiceRequest, Specimen, DiagnosticReport, the earlier TSH version and its Provenance) were worked out
with `uuid.uuid5` and the namespace in generator/fhir.py, run on its own, and pasted here.

The requisition has five results, one of each kind the export treats apart:
glucose "94" (a plain number, two lab codes, an optimal range), hs-CRP "<0.2" (censored, against an exclusive
bound), ANA "NEGATIVE" (a word with an exact SNOMED CT code), potassium "6.6" (out of range and in priority 1 of
its critical tier) and TSH "2.10" (a correction of "21.0", with a trailing zero JSON cannot keep).

The catalog and details also hold hemoglobin, which the requisition does not order: three details rows, one for every
sex and one each for Male and Female, with a different priority 1 tier and optimal range on each. The tests export a
hemoglobin result for a man and for a woman and read which row each got. The saved details never list a row for every
sex beside sex rows for one biomarker; these rows exist so that reading the All row first, or only, turns a test red.
"""

from __future__ import annotations

from typing import Any

PATIENT = "1111111a-111b-4a11-8b11-1111c1111111"
REQUISITION = "2222222a-222b-4a22-8b22-2222c2222222"
VISIT = "3333333a-333b-4a33-8b33-3333c3333333"
PACKAGE = "4444444a-444b-4a44-8b44-4444c4444444"
PROVIDER = "5555555a-555b-4a55-8b55-5555c5555555"
GLUCOSE, CRP, ANA, POTASSIUM, TSH = (f"6666666a-666b-4a66-8b66-0000c000000{n}" for n in range(1, 6))
GLUCOSE_ENTRY, CRP_ENTRY, ANA_ENTRY, POTASSIUM_ENTRY, TSH_ENTRY, HEMOGLOBIN_ENTRY = (f"7777777a-777b-4a77-8b77-0000c000000{n}" for n in range(1, 7))

BUNDLE = "8457eb34-99fc-5749-92b4-3b2838bb67df"
ORGANIZATION = "c7a7f821-4d48-515f-875c-6dfb470f778b"
PRACTITIONER = "06ddaeed-5710-58f0-bfd2-7e30624490e3"
SERVICE_REQUEST = "ba35a33a-a478-50ac-906b-8766bbd3c02f"
SPECIMEN = "c2219c3b-07a2-5eaf-b000-dd679e56e356"
REPORT = "64737105-fd2d-530c-a895-c2b2c0400331"
TSH_VERSION_1 = "fb8df8fe-e1f0-5fc2-8114-0339c4da7dfb"
TSH_PROVENANCE = "28451a77-d86a-5c81-b6be-3b785f8baca9"

# Names from generator.answer_key's fictional lists.
GIVEN, FAMILY = "Avery", "Testwell"

BASE = "https://fhir.tidewrack.example"
UCUM = "http://unitsofmeasure.org"


def _lab_code(code: str) -> dict[str, str]:
    return {"externalCode": code, "labName": "quest", "providerId": PROVIDER}


def _result(result_id: str, codes: list[str], name: str, text: str, unit: str | None, out_of_range: bool, range_text: str | None,
            created: str = "2026-07-16T20:05:00Z") -> dict[str, Any]:
    return {
        "id": result_id, "questBiomarkerId": codes[0], "biomarkerLabCodes": [_lab_code(c) for c in codes], "biomarkerName": name,
        "dateOfService": "2026-07-15T14:05:00Z", "testResult": text, "measurementUnits": unit, "testResultOutOfRange": out_of_range,
        "questReferenceRange": range_text, "createdAt": created,
    }


TSH_NOW = _result(TSH, ["90000005"], "TSH", "2.10", "mIU/L", False, "0.40-4.50", created="2026-07-17T10:00:00Z")
TSH_BEFORE = _result(TSH, ["90000005"], "TSH", "21.0", "mIU/L", True, "0.40-4.50", created="2026-07-16T09:00:00Z")

REQUISITION_PAYLOAD: dict[str, Any] = {
    "id": REQUISITION,
    "physicianNotes": "Repeat potassium within a week.",
    "patientNotes": None,
    "status": "REVIEWED",
    "reviewed": True,
    "allResultsAvailable": True,
    "dateTimeReviewed": "2026-07-26T15:00:00Z",
    "createdAt": "2026-07-08T14:05:00Z",
    "reviewingPhysician": {"fname": "Synthetic", "lname": "Clinician"},
    "visits": [{
        "id": VISIT, "visitDate": "2026-07-15T14:05:00Z", "streetAddress": "100 Example Way", "city": "Lincoln", "state": "NE",
        "zip": "68508", "confirmationCode": "SYN-123456", "phlebotomyProvider": "internal",
        "packages": [{"id": PACKAGE, "name": "Fx Basic Renewal"}],
        "biomarkerResults": [
            _result(GLUCOSE, ["90000001", "90000011"], "Glucose", "94", "mg/dL", False, "65 - 99"),
            _result(CRP, ["90000002"], "hs-CRP", "<0.2", "mg/L", False, "< 1.0"),
            _result(ANA, ["90000003"], "ANA Screen", "NEGATIVE", None, False, "NEGATIVE"),
            _result(POTASSIUM, ["90000004"], "Potassium", "6.6", "mmol/L", True, "3.5 - 5.3"),
            TSH_NOW,
        ],
    }],
    "patient": {
        "id": PATIENT, "patientIdentifier": "SYN12345678", "fname": GIVEN, "lname": FAMILY, "biologicalSex": "male",
        "patientContactInfo": {"email": "avery.testwell@example.test", "phoneNumber": "555-0100"},
    },
    "requisitionGroup": {"confirmation": True},
    "type": "ANNUAL",
}

# The export reads only a catalog entry's id and Quest code.
CATALOG_PAYLOAD = [
    {"id": GLUCOSE_ENTRY, "questBiomarkerCode": "90000001"},
    {"id": CRP_ENTRY, "questBiomarkerCode": "90000002"},
    {"id": ANA_ENTRY, "questBiomarkerCode": "90000003"},
    {"id": POTASSIUM_ENTRY, "questBiomarkerCode": "90000004"},
    {"id": TSH_ENTRY, "questBiomarkerCode": "90000005"},
    {"id": HEMOGLOBIN_ENTRY, "questBiomarkerCode": "90000006"},
]


def _detail(row_id: str, entry: str, low: str | None, high: str | None, critical: dict[str, Any] | None, sex: str = "All") -> dict[str, Any]:
    return {"id": row_id, "biomarkerId": entry, "sex": sex, "oneLineDescription": None, "questRefRangeLow": None, "questRefRangeHigh": None,
            "optimalRangeLow": low, "optimalRangeHigh": high, "critical": critical}


def _priority_1(row_id: str, critical_id: str, low_tier: str) -> dict[str, Any]:
    return {"id": critical_id, "sexSpecificId": row_id, "isPriority1": True, "priority1Range": [low_tier], "isPriority2": False, "priority2Range": None}


DETAILS_PAYLOAD = [
    _detail("8888888a-888b-4a88-8b88-0000c0000001", GLUCOSE_ENTRY, "72", "85", {
        "id": "9999999a-999b-4a99-8b99-0000c0000001", "sexSpecificId": "8888888a-888b-4a88-8b88-0000c0000001",
        "isPriority1": True, "priority1Range": ["[,40]", "[400,]"], "isPriority2": True, "priority2Range": ["[250,400)"]}),
    _detail("8888888a-888b-4a88-8b88-0000c0000003", ANA_ENTRY, "", "", None),
    _detail("8888888a-888b-4a88-8b88-0000c0000004", POTASSIUM_ENTRY, None, None, {
        "id": "9999999a-999b-4a99-8b99-0000c0000004", "sexSpecificId": "8888888a-888b-4a88-8b88-0000c0000004",
        "isPriority1": True, "priority1Range": ["[,2.5)", "[6.5,]"], "isPriority2": True, "priority2Range": ["[2.5,3]"]}),
    # Hemoglobin 7.8 g/dL lies in the Male tier "[,8)" only; 7.2 lies in the Female tier "[,7.5)" too; neither lies in "[,7)".
    _detail("8888888a-888b-4a88-8b88-0000c0000006", HEMOGLOBIN_ENTRY, "13.0", "15.0",
            _priority_1("8888888a-888b-4a88-8b88-0000c0000006", "9999999a-999b-4a99-8b99-0000c0000006", "[,7)")),
    _detail("8888888a-888b-4a88-8b88-0000c0000007", HEMOGLOBIN_ENTRY, "14.0", "16.5",
            _priority_1("8888888a-888b-4a88-8b88-0000c0000007", "9999999a-999b-4a99-8b99-0000c0000007", "[,8)"), sex="Male"),
    _detail("8888888a-888b-4a88-8b88-0000c0000008", HEMOGLOBIN_ENTRY, "12.5", "15.5",
            _priority_1("8888888a-888b-4a88-8b88-0000c0000008", "9999999a-999b-4a99-8b99-0000c0000008", "[,7.5)"), sex="Female"),
]

LOINC_BY_CODE = {"90000001": "2345-7", "90000002": "30522-7", "90000003": "8061-4", "90000004": "2823-3", "90000005": "3016-3", "90000006": "718-7"}

# A hemoglobin result, flagged low against a range printed for either sex; the tests set the value and the sex.
HEMOGLOBIN = "6666666a-666b-4a66-8b66-0000c0000006"
HEMOGLOBIN_RESULT = _result(HEMOGLOBIN, ["90000006"], "Hemoglobin", "7.8", "g/dL", True, "11.7-17.1")


def _resource(kind: str, resource_id: str, **fields: Any) -> dict[str, Any]:
    """An expected resource. Every one is built here, from its type, so this file holds no Patient written out as JSON
    text: quality/secret_scan.py reports one with any name or text near it, and these names are fictional."""
    return {"resourceType": kind, "id": resource_id, **fields}


def _ref(resource_id: str) -> dict[str, str]:
    return {"reference": f"urn:uuid:{resource_id}"}


def _quantity(value: float, unit: str, code: str) -> dict[str, Any]:
    return {"value": value, "unit": unit, "system": UCUM, "code": code}


def _text(text: str) -> list[dict[str, str]]:
    return [{"url": f"{BASE}/StructureDefinition/lab-result-text", "valueString": text}]


def _interpretation(code: str, display: str) -> list[dict[str, Any]]:
    return [{"coding": [{"system": "http://terminology.hl7.org/CodeSystem/v3-ObservationInterpretation", "code": code, "display": display}]}]


QUEST_RANGE = {"coding": [{"system": "http://terminology.hl7.org/CodeSystem/referencerange-meaning", "code": "normal", "display": "Normal Range"}],
               "text": "Quest reference range"}
OPTIMAL_RANGE = {"coding": [{"system": f"{BASE}/CodeSystem/reference-range-type", "code": "optimal", "display": "Provider optimal range"}],
                 "text": "Provider optimal range"}


def _code(loinc: str, codes: list[str], name: str) -> dict[str, Any]:
    quest = [{"system": f"{BASE}/CodeSystem/quest-result-code", "code": c, "display": name} for c in codes]
    return {"coding": [{"system": "http://loinc.org", "code": loinc}, *quest], "text": name}


def _observation(resource_id: str, code: dict[str, Any], issued: str, **rest: Any) -> dict[str, Any]:
    status = rest.pop("status", "final")
    return {
        **_resource("Observation", resource_id, **rest.pop("head", {})),
        "basedOn": [_ref(SERVICE_REQUEST)],
        "status": status,
        "category": [{"coding": [{"system": "http://terminology.hl7.org/CodeSystem/observation-category", "code": "laboratory", "display": "Laboratory"}]}],
        "code": code,
        "subject": _ref(PATIENT),
        "effectiveDateTime": "2026-07-15T14:05:00Z",
        "issued": issued,
        "performer": [_ref(ORGANIZATION)],
        **rest,
        "specimen": _ref(SPECIMEN),
    }


TSH_RANGE = {"low": _quantity(0.4, "mIU/L", "m[IU]/L"), "high": _quantity(4.5, "mIU/L", "m[IU]/L"), "type": QUEST_RANGE, "text": "0.40-4.50"}

EXPECTED_RESOURCES: list[dict[str, Any]] = [
    _resource(
        "Patient", PATIENT,
        identifier=[{"system": f"{BASE}/NamingSystem/patient-identifier", "value": "SYN12345678"}],
        name=[{"family": FAMILY, "given": [GIVEN]}],
        telecom=[{"system": "email", "value": "avery.testwell@example.test"}, {"system": "phone", "value": "555-0100"}],
        gender="male",
    ),
    _resource(
        "Organization", ORGANIZATION,
        identifier=[{"system": f"{BASE}/NamingSystem/lab-provider", "value": PROVIDER}],
        name="Quest Diagnostics", alias=["quest"],
    ),
    _resource("Practitioner", PRACTITIONER, name=[{"family": "Clinician", "given": ["Synthetic"]}]),
    _resource(
        "ServiceRequest", SERVICE_REQUEST,
        requisition={"system": "urn:ietf:rfc:3986", "value": f"urn:uuid:{REQUISITION}"},
        status="completed", intent="order",
        category=[{"coding": [{"system": f"{BASE}/CodeSystem/requisition-type", "code": "ANNUAL", "display": "ANNUAL"}]}],
        code={"coding": [{"system": f"{BASE}/CodeSystem/package", "code": PACKAGE, "display": "Fx Basic Renewal"}], "text": "Fx Basic Renewal"},
        subject=_ref(PATIENT), authoredOn="2026-07-08T14:05:00Z",
    ),
    _resource(
        "Specimen", SPECIMEN,
        identifier=[{"system": f"{BASE}/NamingSystem/visit-confirmation-code", "value": "SYN-123456"}],
        subject=_ref(PATIENT), request=[_ref(SERVICE_REQUEST)], collection={"collectedDateTime": "2026-07-15T14:05:00Z"},
    ),
    _resource(
        "DiagnosticReport", REPORT,
        identifier=[{"system": "urn:ietf:rfc:3986", "value": f"urn:uuid:{REQUISITION}"}],
        basedOn=[_ref(SERVICE_REQUEST)],
        status="corrected",
        category=[{"coding": [{"system": "http://terminology.hl7.org/CodeSystem/v2-0074", "code": "LAB", "display": "Laboratory"}]}],
        code={"coding": [{"system": "http://loinc.org", "code": "11502-2", "display": "Laboratory report"}], "text": "Laboratory report"},
        subject=_ref(PATIENT),
        effectiveDateTime="2026-07-15T14:05:00Z",
        issued="2026-07-17T10:00:00Z",
        performer=[_ref(ORGANIZATION)],
        resultsInterpreter=[_ref(PRACTITIONER)],
        specimen=[_ref(SPECIMEN)],
        result=[_ref(GLUCOSE), _ref(CRP), _ref(ANA), _ref(POTASSIUM), _ref(TSH)],
        conclusion="Repeat potassium within a week.",
    ),
    _observation(
        GLUCOSE, _code("2345-7", ["90000001", "90000011"], "Glucose"), "2026-07-16T20:05:00Z",
        valueQuantity={"extension": _text("94"), **_quantity(94, "mg/dL", "mg/dL")},
        interpretation=_interpretation("N", "Normal"),
        referenceRange=[
            {"low": _quantity(65, "mg/dL", "mg/dL"), "high": _quantity(99, "mg/dL", "mg/dL"), "type": QUEST_RANGE, "text": "65 - 99"},
            {"low": _quantity(72, "mg/dL", "mg/dL"), "high": _quantity(85, "mg/dL", "mg/dL"), "type": OPTIMAL_RANGE, "text": "72-85"},
        ],
    ),
    _observation(
        CRP, _code("30522-7", ["90000002"], "hs-CRP"), "2026-07-16T20:05:00Z",
        valueQuantity={"extension": _text("<0.2"), "value": 0.2, "comparator": "<", "unit": "mg/L", "system": UCUM, "code": "mg/L"},
        interpretation=_interpretation("N", "Normal"),
        referenceRange=[{"type": QUEST_RANGE, "text": "< 1.0"}],
    ),
    _observation(
        ANA, _code("8061-4", ["90000003"], "ANA Screen"), "2026-07-16T20:05:00Z",
        valueCodeableConcept={"coding": [{"system": "http://snomed.info/sct", "code": "260385009", "display": "Negative"}], "text": "NEGATIVE"},
        interpretation=_interpretation("N", "Normal"),
        referenceRange=[{"type": QUEST_RANGE, "text": "NEGATIVE"}],
    ),
    _observation(
        POTASSIUM, _code("2823-3", ["90000004"], "Potassium"), "2026-07-16T20:05:00Z",
        head={"extension": [{"url": f"{BASE}/StructureDefinition/critical-priority", "valueInteger": 1}]},
        valueQuantity={"extension": _text("6.6"), **_quantity(6.6, "mmol/L", "mmol/L")},
        interpretation=_interpretation("HH", "Critical high"),
        referenceRange=[{"low": _quantity(3.5, "mmol/L", "mmol/L"), "high": _quantity(5.3, "mmol/L", "mmol/L"), "type": QUEST_RANGE, "text": "3.5 - 5.3"}],
    ),
    _observation(
        TSH_VERSION_1, _code("3016-3", ["90000005"], "TSH"), "2026-07-16T09:00:00Z",
        valueQuantity={"extension": _text("21.0"), **_quantity(21, "mIU/L", "m[IU]/L")},
        interpretation=_interpretation("H", "High"),
        referenceRange=[TSH_RANGE],
    ),
    _observation(
        TSH, _code("3016-3", ["90000005"], "TSH"), "2026-07-17T10:00:00Z",
        status="corrected", head={"meta": {"versionId": "2"}},
        valueQuantity={"extension": _text("2.10"), **_quantity(2.1, "mIU/L", "m[IU]/L")},
        interpretation=_interpretation("N", "Normal"),
        referenceRange=[TSH_RANGE],
    ),
    _resource(
        "Provenance", TSH_PROVENANCE,
        target=[_ref(TSH)],
        recorded="2026-07-17T10:00:00Z",
        activity={"coding": [{"system": "http://terminology.hl7.org/CodeSystem/v3-DataOperation", "code": "UPDATE", "display": "revise"}]},
        agent=[{"who": _ref(ORGANIZATION)}],
        entity=[{"role": "revision", "what": _ref(TSH_VERSION_1)}],
    ),
]

EXPECTED_BUNDLE: dict[str, Any] = {
    "resourceType": "Bundle",
    "id": BUNDLE,
    "type": "collection",
    "entry": [{"fullUrl": f"urn:uuid:{r['id']}", "resource": r} for r in EXPECTED_RESOURCES],
}
