"""Synthetic members in the member app's own shape: requisitions, visits and biomarker results.

This is the generator's primary output. Each result is built from a named edge-case
scenario (generator.scenarios) and carries what the lab sends with it:

- ``testResult`` as text, censored and qualitative forms included ("<20", ">300", "NEGATIVE")
- ``measurementUnits`` and ``questReferenceRange``, either of which can be null
- ``testResultOutOfRange``, the lab's own call, set from the answer key's classification

The answer key stays outside the payload, so the system under test never sees it. Every
payload validates against contracts.member_app; a test fails if it stops doing so.

The app imports this module and seeds its store with member() when app.main is imported, so this
module loads no oracle code (ADR 0003). The catalog and details payloads are built with the
generator's own range reader (generator.range_text). What a seeded result is expected to be and
whether it is held are the oracles' calls, read from the table they wrote (generator.answer_table);
the scenario's own arithmetic picks the text and judges nothing. trend(), which the app does not
call, classifies the values its caller gives with the oracles.
FHIR R4 output (generator.fhir.export) is an export for interoperability, not the store format.
"""

from __future__ import annotations

import random
import uuid
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Iterable, Optional

from contracts.classification import Classification
from generator import answer_table
from generator.answer_key import FAMILY_NAMES, GIVEN_NAMES, Expectation, stored_text
from generator.catalog import CATALOG, Biomarker, CriticalTiers, Sex, get
from generator.range_text import detail_bounds
from generator.scenarios import Case, Scenario, cases

LAB_NAME = "quest"
PROVIDER_ID = "synthetic-lab-partner"
PACKAGE_BY_TYPE = {"ANNUAL": "Annual Panel", "ADDONS_REQUISITION": "Add-on Tests", "FOLLOW_UP": "Follow-up Panel"}
REQUISITION_TYPES = tuple(PACKAGE_BY_TYPE)
REQUISITION_STATUSES = ("PENDING", "IN_PROGRESS", "RESULTED", "REVIEWED")

# The lab's out-of-range call. A result the lab cannot judge (no range, or a censored value
# that straddles a bound) carries False: the lab flags only what it can call.
LAB_FLAGS_OUT_OF_RANGE = frozenset({Classification.ABOVE, Classification.BELOW, Classification.QUALITATIVE_MISMATCH})


@dataclass(frozen=True)
class MemberAppMember:
    """One synthetic member: the requisitions payload the app serves, plus the answer key."""

    patient_id: str
    sex: Sex
    requisitions: list[dict[str, Any]]
    expectations: list[Expectation]

    @property
    def results(self) -> list[dict[str, Any]]:
        return [r for req in self.requisitions for v in req["visits"] for r in v["biomarkerResults"]]


def _uuid(rng: random.Random) -> str:
    return str(uuid.UUID(int=rng.getrandbits(128), version=4))


_REFERENCE_NAMESPACE = uuid.UUID("3d9a5f0c-7b1e-4f62-8c2d-5a4e9b7c1d30")


def _shared_id(kind: str, *parts: str) -> str:
    """The id of a record that more than one payload names: the same parts always give the same id.

    A sex-specific detail is listed under its catalog entry, returned by the details payload and
    named by its critical tier. A package is named by every visit that ordered it. An id drawn
    from the seeded stream would differ at each of those places and point at nothing.
    """
    if not kind or not parts or not all(parts):
        raise ValueError("a shared id needs a kind and at least one non-empty part")
    return str(uuid.uuid5(_REFERENCE_NAMESPACE, ":".join((kind, *parts))))


def package(requisition_type: str) -> dict[str, str]:
    """The package a requisition type orders. One package has one id on every visit of every member."""
    if requisition_type not in PACKAGE_BY_TYPE:
        raise ValueError(f"requisition_type must be one of {tuple(PACKAGE_BY_TYPE)}, got {requisition_type!r}")
    name = PACKAGE_BY_TYPE[requisition_type]
    return {"id": _shared_id("package", name), "name": name}


def _iso(when: datetime) -> str:
    if when.tzinfo is None:
        raise ValueError("timestamps must carry a UTC offset")
    return when.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _lab_codes(b: Biomarker) -> list[dict[str, str]]:
    return [{"externalCode": b.quest_code, "labName": LAB_NAME, "providerId": PROVIDER_ID}]


def test_result_text(case: Case) -> Optional[str]:
    """The text the lab sends: the scenario's display, with the stored number written in full."""
    if case.pending:
        return None
    if case.value is None:
        if not case.display:
            raise ValueError(f"{case.biomarker}/{case.scenario.value}: a qualitative result needs text")
        return case.display
    if case.lab_text is not None:
        return case.lab_text
    return f"{case.comparator or ''}{stored_text(round(case.value, 4))}"


def lab_out_of_range(case: Case) -> Optional[bool]:
    if case.pending:
        return None
    if case.expected is None:
        raise ValueError(f"{case.biomarker}/{case.scenario.value}: a finished result needs an expected classification")
    return case.expected in LAB_FLAGS_OUT_OF_RANGE


def judged(case: Case, sex: Sex) -> Case:
    """The case with the answer key's call in place of the scenario's own: the oracles classified the text the lab
    sends, and a text they did not classify is refused. A pending result has no text and no call."""
    text = test_result_text(case)
    if text is None:
        return case
    return replace(case, expected=answer_table.expected(case.biomarker, sex.value, text))


def critical_fields(critical: CriticalTiers) -> dict[str, Any]:
    """The flags and lists of a critical object as the details payload carries them: a list is null where the catalog states none."""
    first, second = critical.tiers
    return {
        "isPriority1": first.enabled,
        "priority1Range": None if first.entries is None else list(first.entries),
        "isPriority2": second.enabled,
        "priority2Range": None if second.entries is None else list(second.entries),
    }


def held_from_the_start(b: Biomarker, sex: Sex, text: Optional[str], unit: Optional[str]) -> bool:
    """The answer key's call, as the oracle made it: a finished result in a critical tier of the member's own details row is held for a clinician."""
    if text is None or b.critical_for(sex) is None:
        return False
    return answer_table.held(b.key, sex.value, text, unit)


# The biomarkers the first seeded members had. Their results draw ids from the member's stream, and the visit id, the
# confirmation code and the requisition id are drawn after them; tests and saved fixtures name some of those values.
_IDS_DRAWN_FROM_THE_STREAM = frozenset({
    "alt", "ana_screen", "anti_ccp", "apob", "creatinine", "eosinophils_pct", "ferritin", "glucose", "hba1c", "hdl_c", "hs_crp", "ldl_c",
    "testosterone", "triglycerides", "tsh", "urine_bacteria", "urine_wbc", "vitamin_d",
})


def _result_id(rng: random.Random, patient_id: str, case: Case) -> str:
    """The id of one seeded result. A result of a biomarker added since, and every critical_bound result, gets an id made
    from what it is, so adding a biomarker or a text to the catalog moves no value drawn from the stream."""
    if case.biomarker in _IDS_DRAWN_FROM_THE_STREAM and case.scenario is not Scenario.CRITICAL_BOUND:
        return _uuid(rng)
    return _shared_id("result", patient_id, case.biomarker, case.scenario.value, case.display or "pending")


def biomarker_result(result_id: str, b: Biomarker, case: Case, sex: Sex, drawn: datetime) -> dict[str, Any]:
    range_text = b.range_text_for(sex).strip()
    return {
        "id": result_id,
        "questBiomarkerId": b.quest_code,
        "biomarkerLabCodes": _lab_codes(b),
        "biomarkerName": b.name,
        "dateOfService": _iso(drawn),
        "testResult": test_result_text(case),
        "measurementUnits": case.unit if case.value is not None else None,
        "testResultOutOfRange": lab_out_of_range(case),
        "questReferenceRange": range_text or None,
        "createdAt": _iso(drawn + timedelta(hours=30)),
    }


def _patient(rng: random.Random, sex: Sex) -> dict[str, Any]:
    given, family = rng.choice(GIVEN_NAMES), rng.choice(FAMILY_NAMES)
    return {
        "id": _uuid(rng),
        "patientIdentifier": f"SYN{rng.randrange(10**7, 10**8)}",
        "fname": given,
        "lname": family,
        "biologicalSex": sex.value,
        "patientContactInfo": {"email": f"{given.lower()}.{family.lower()}@example.test", "phoneNumber": "555-0100"},
    }


def _requisition(
    rng: random.Random,
    patient: dict[str, Any],
    drawn: datetime,
    results: list[dict[str, Any]],
    status: str,
    requisition_type: str,
    reviewed_at: Optional[datetime],
) -> dict[str, Any]:
    reviewed = status == "REVIEWED"
    all_back = all(r["testResult"] is not None for r in results)
    visit = {
        "id": _uuid(rng),
        "visitDate": _iso(drawn),
        "streetAddress": "100 Example Way",
        "city": "Lincoln",
        "state": "NE",
        "zip": "68508",
        "confirmationCode": f"SYN-{rng.randrange(10**5, 10**6)}",
        "phlebotomyProvider": "Synthetic Patient Service Center",
        "packages": [package(requisition_type)],
        "biomarkerResults": results,
    }
    rng.getrandbits(128)  # the package id was drawn here before it became a shared id; later ids keep their values
    requisition = {
        "id": _uuid(rng),
        "physicianNotes": None,
        "patientNotes": None,
        "status": status,
        "reviewed": reviewed,
        "allResultsAvailable": all_back,
        "dateTimeReviewed": _iso(reviewed_at) if reviewed_at else None,
        "createdAt": _iso(drawn - timedelta(days=7)),
        "reviewingPhysician": {"fname": "Synthetic", "lname": "Clinician"} if reviewed else None,
        "visits": [visit],
        "patient": patient,
        "requisitionGroup": {"confirmation": True},
        "type": requisition_type,
    }
    return requisition


def member(
    seed: int,
    sex: Sex,
    scenarios: Iterable[Scenario],
    biomarkers: Optional[Iterable[str]] = None,
    drawn_on: date = date(2026, 7, 15),
    status: str = "REVIEWED",
    requisition_type: str = "ANNUAL",
    reviewed_at: Optional[datetime] = None,
    drawn_at: time = time(14, 5),
    nothing_withheld: bool = False,
) -> MemberAppMember:
    """One requisition with one visit, and the results each scenario seeds for each biomarker it applies to: one, or for
    critical_bound one per text the catalog entry lists.

    `nothing_withheld` leaves out every result the answer key would withhold for a clinician, so the requisition reads
    as it is stored. The id of a result left out is still drawn, so every result that stays has the id it has without it.

    `drawn_at` is the UTC time of the draw. A draw minutes from midnight UTC is the case
    where a page that formats the date in the reader's own time zone shows the wrong day.
    """
    if not isinstance(drawn_at, time) or drawn_at.tzinfo is not None:
        raise TypeError("drawn_at must be a naive time, read as UTC")
    if not isinstance(seed, int) or isinstance(seed, bool):
        raise TypeError("seed must be an int")
    if status not in REQUISITION_STATUSES:
        raise ValueError(f"status must be one of {REQUISITION_STATUSES}, got {status!r}")
    if requisition_type not in REQUISITION_TYPES:
        raise ValueError(f"requisition_type must be one of {REQUISITION_TYPES}, got {requisition_type!r}")
    reviewed = status == "REVIEWED"
    if reviewed and reviewed_at is None:
        reviewed_at = datetime.combine(drawn_on + timedelta(days=11), time(15, 0), tzinfo=timezone.utc)
    if not reviewed and reviewed_at is not None:
        raise ValueError("only a REVIEWED requisition has a review time")

    rng = random.Random(seed)
    patient = _patient(rng, sex)
    drawn = datetime.combine(drawn_on, drawn_at, tzinfo=timezone.utc)
    keys = list(biomarkers) if biomarkers is not None else sorted(CATALOG)
    scenario_list = list(scenarios)
    results: list[dict[str, Any]] = []
    expectations: list[Expectation] = []
    for key in keys:
        b = get(key)
        for case in (judged(case, sex) for sc in scenario_list for case in cases(b, sc, sex)):
            result = biomarker_result(_result_id(rng, patient["id"], case), b, case, sex, drawn)
            held = held_from_the_start(b, sex, result["testResult"], result["measurementUnits"])
            if held and nothing_withheld:
                continue
            results.append(result)
            range_text = b.range_text_for(sex).strip()
            expectations.append(
                Expectation(
                    result_id=result["id"],
                    biomarker=key,
                    scenario=case.scenario.value,
                    expected=case.expected.value if case.expected else None,
                    critical=case.critical,
                    pending=case.pending,
                    unit_missing=case.value is not None and case.unit is None,
                    display=test_result_text(case),
                    unit=case.unit if case.value is not None else None,
                    reference_range=range_text or None,
                    held=held,
                )
            )

    requisition = _requisition(rng, patient, drawn, results, status, requisition_type, reviewed_at)
    return MemberAppMember(patient["id"], sex, [requisition], expectations)


def _row_sexes(b: Biomarker) -> list[tuple[str, Sex]]:
    """Each details row of a biomarker: its label, and a sex whose members are read against it. One row serves every sex unless the ranges differ."""
    return [("Male", Sex.MALE), ("Female", Sex.FEMALE)] if b.sex_ranges else [("All", Sex.MALE)]


def _sex_detail(b: Biomarker, label: str, sex: Sex) -> dict[str, Any]:
    """One row of a biomarker's ``sexDetails``: the lab range for that sex, and the optimal range."""
    low, high = detail_bounds(b.range_text_for(sex))
    opt_low, opt_high = b.optimal_bounds()
    return {
        "id": _shared_id("sex-detail", b.key, label),
        "sex": label,
        "oneLineDescription": None,
        "questRefRangeLow": low,
        "questRefRangeHigh": high,
        "optimalRangeLow": opt_low,
        "optimalRangeHigh": opt_high,
    }


def sex_details(b: Biomarker) -> list[dict[str, Any]]:
    """The sex-specific rows of one biomarker, as the catalog lists them under ``sexDetails``."""
    return [_sex_detail(b, label, sex) for label, sex in _row_sexes(b)]


def details(seed: int = 0) -> list[dict[str, Any]]:
    """Biomarker details: lab and optimal ranges per sex, and critical tiers, for the catalog.

    Each row is a catalog entry's ``sexDetails`` row with the same id, plus ``biomarkerId`` and
    ``critical``. A critical tier names its own row in ``sexSpecificId``. Only the critical
    tier's own id comes from the seed; nothing else refers to it.
    """
    if not isinstance(seed, int) or isinstance(seed, bool):
        raise TypeError("seed must be an int")
    rng = random.Random(seed)
    out: list[dict[str, Any]] = []
    for key in sorted(CATALOG):
        b = CATALOG[key]
        for label, sex in _row_sexes(b):
            row = _sex_detail(b, label, sex)
            stated = b.critical_for(sex)
            critical = None if stated is None else {"id": _uuid(rng), "sexSpecificId": row["id"], **critical_fields(stated)}
            # The payload's field order: id, biomarkerId, the row's own fields, critical.
            out.append({"id": row["id"], "biomarkerId": b.catalog_id, **row, "critical": critical})
    return out


def critical_of(name: str, sex: Sex) -> Optional[dict[str, Any]]:
    """The `critical` object of a biomarker's details for that sex (or for all), by biomarker name; None when it has
    none. The tiers are seed-independent, so the details of seed 0 serve."""
    biomarker_id = next((b.catalog_id for b in CATALOG.values() if b.name == name), None)
    rows = [row for row in details() if row["biomarkerId"] == biomarker_id and row.get("critical") and row["sex"] in ("All", sex.value)]
    found: Optional[dict[str, Any]] = rows[0]["critical"] if rows else None
    return found


def catalog() -> list[dict[str, Any]]:
    """The biomarker catalog in the member app's shape."""
    return [
        {
            "id": b.catalog_id,
            "categories": [{"id": f"cat-{category}", "categoryName": category.title()} for category in b.categories],
            "name": b.name,
            "questBiomarkerCode": b.quest_code,
            "biomarkerLabCodes": _lab_codes(b),
            "sexDetails": sex_details(b),
            "status": "ACTIVE",
        }
        for b in (CATALOG[k] for k in sorted(CATALOG))
    ]


def trend(
    seed: int,
    sex: Sex,
    biomarker: str,
    values: list[float],
    start: date,
    every_days: int = 120,
    same_day_duplicate: bool = False,
) -> MemberAppMember:
    """Several draws of one biomarker over time, one requisition per draw.

    With ``same_day_duplicate`` the last draw repeats the previous date, as lab feeds can.
    """
    from generator import oracle_calls  # the values come from the caller, so no table holds their calls

    if not isinstance(seed, int) or isinstance(seed, bool):
        raise TypeError("seed must be an int")
    if len(values) < 2:
        raise ValueError("a trend needs at least two values")
    if every_days < 1:
        raise ValueError("every_days must be at least 1")
    b = get(biomarker)
    rng = random.Random(seed)
    patient = _patient(rng, sex)
    range_text = b.range_text_for(sex).strip()
    requisitions: list[dict[str, Any]] = []
    expectations: list[Expectation] = []
    for i, v in enumerate(values):
        offset = (len(values) - 2 if same_day_duplicate and i == len(values) - 1 else i) * every_days
        drawn = datetime.combine(start + timedelta(days=offset), time(14, 5), tzinfo=timezone.utc)
        text = stored_text(round(float(v), 4))
        expected = oracle_calls.classification(text, b, sex)
        case = Case(Scenario.NORMAL, biomarker, text, float(v), None, b.unit, expected)
        result = biomarker_result(_uuid(rng), b, case, sex, drawn)
        reviewed_at = drawn + timedelta(days=11)
        requisitions.append(_requisition(rng, patient, drawn, [result], "REVIEWED", "ANNUAL" if i == 0 else "FOLLOW_UP", reviewed_at))
        expectations.append(
            Expectation(
                result_id=result["id"],
                biomarker=biomarker,
                scenario=Scenario.NORMAL.value,
                expected=expected.value,
                critical=False,
                pending=False,
                unit_missing=b.unit is None,
                display=text,
                unit=b.unit,
                reference_range=range_text or None,
                held=oracle_calls.held(b, sex, text, b.unit),
            )
        )
    return MemberAppMember(patient["id"], sex, requisitions, expectations)
