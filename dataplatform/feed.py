"""The synthetic sources the pipeline reads: lab results from the generator and product events.

The feed behaves like the feeds a data platform gets. Each result arrives as one or more versioned
messages: a partial before the value exists, a final, sometimes a correction. The lab sends each as
an HL7 v2.5.1 ORU^R01 (dataplatform/lab_wire.py) and the integration files it (lab_receiver.py)
through its memory in a warehouse (lab_memory.py), started afresh for each day's deliveries, so
bronze_results is read from the table the integration wrote; the record each message must be filed
as is the app's feed format (generator.feed.message), flattened. Some messages arrive twice, and some arrive
after a newer version of the same result. A second lab sends glucose and LDL in mmol/L, a mobile client retries
some events, and an old client sends an event the registry rejects. Beside the generator's
biomarkers every member with a full order has the word panel of dataplatform/lab_catalog.py: a
blood group, an Rh type, urine colour, appearance, protein and casts, and an antibody index.

The feed grows. `build_feed(day=1)` is the first delivery. `build_feed(day=2)` is bronze a day
later: every record of day one, and beside them a new member's first order, a fourth draw for the
glucose trend member, the finals the lab had left pending for the first two members, corrections
to one final each of the third and fourth, and that day's events. Bronze only gains records, so a
result id or a message id of day one names the same thing on day two.

One final in seventeen is followed by a correction the lab sends under the final's own control id,
which the integration refuses, so it is in no bronze table and no answer key.

`truth` keeps what happened before any of that: the members as the generator built them, which
hold the newest version of every result, and the events members meant to send. The oracles read
`truth`, never the bronze rows.
"""

from __future__ import annotations

import copy
import json
import random
import uuid
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from typing import Any, Optional

import duckdb

from dataplatform.faults import READER_FAULTS, RESULT_PLANTS, check_faults, lab_integration, plant_results, tracker_settings
from dataplatform.feed_faults import FEED_FAULTS
from dataplatform.lab_catalog import (
    ASSAYS,
    BY_CODE,
    FIRST_LAB,
    PANEL,
    SECOND_LAB,
    SI_UNITS,
    PanelAssay,
    bronze_biomarker_details,
    bronze_biomarkers,
    in_si_units,
    range_in_si_units,
)
from dataplatform.lab_memory import WarehouseMemory, filed_rows
from dataplatform.lab_receiver import Ack, OrderBook, Receiver
from dataplatform.lab_wire import (
    FACILITY_OF,
    IN_PROCESS,
    PRELIMINARY,
    SENT_STATUS,
    SentObservation,
    SentOrder,
    SentPatient,
    accession,
    flags,
    lab_patient_id,
    oru,
    partner_member_id,
    typed,
)
from dataplatform.result_text import is_number, with_the_digits_of
from dataplatform.stamps import iso
from dataplatform.tracking import Tracker, load_registry
from generator.answer_key import Expectation
from generator.catalog import CATALOG, Sex
from generator.feed import message
from generator.member_app import (
    LAB_FLAGS_OUT_OF_RANGE,
    LAB_NAME,
    PROVIDER_ID,
    MemberAppMember,
    lab_out_of_range,
    member,
    test_result_text,
    trend,
)
from generator.scenarios import Case, NotApplicable, Scenario, build_case

# The time day one's build runs, and every freshness expectation of that build is measured from.
AS_OF = datetime(2026, 8, 21, 6, 0, tzinfo=timezone.utc)
DAYS = (1, 2)
LAB_PARTNER = "Synthetic Patient Service Center"
SURFACES = ("web", "ios", "android")
GLUCOSE_TREND = [92.0, 105.5, 99.0]
# When day one's full orders were drawn: the two whose held-back results the lab finals on day two, and the rest.
FINALED_ON_DAY_TWO_DRAWN, STILL_PENDING_DRAWN = date(2026, 8, 16), date(2026, 8, 17)
# What the lab reports on day two for a result it had left pending: the first of these the biomarker has.
LATE_FINAL = (Scenario.NORMAL, Scenario.QUALITATIVE_NEGATIVE, Scenario.NO_RANGE)
PANEL_CODES = frozenset(p.code for p in PANEL)
# How long after a client stamps an event the collector stamps its arrival.
COLLECTOR_LAG = timedelta(seconds=3)
_PANEL_RESULTS = uuid.UUID("7c2e9d14-3b6a-4f80-9e51-d0a4c8b7e623")


def _when(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


@dataclass(frozen=True)
class Truth:
    members: list[MemberAppMember]
    events: list[dict[str, Any]]   # every valid event, once, as the member's app meant to send it
    invalid_sent: int              # events the old client sent that the registry must reject
    sent: dict[str, tuple[Optional[str], Optional[str]]]  # result id to the text and unit of its newest version, as the lab wrote them
    arrived: dict[str, str]        # result id to the time its newest version first arrived


@dataclass
class Feed:
    truth: Truth
    bronze: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    rejected: int = 0
    as_of: datetime = AS_OF  # when this feed's build runs; freshness is measured from it


def _panel_result(m: MemberAppMember, p: PanelAssay, turn: int) -> tuple[dict[str, Any], Expectation]:
    """One word-panel result for a member, drawn at their first visit, and its answer key."""
    text, expected = p.reports[turn % len(p.reports)]
    drawn = m.requisitions[0]["visits"][0]["visitDate"]
    result = {
        "id": str(uuid.uuid5(_PANEL_RESULTS, f"{m.patient_id}:{p.key}")),
        "questBiomarkerId": p.code,
        "biomarkerLabCodes": [{"externalCode": p.code, "labName": LAB_NAME, "providerId": PROVIDER_ID}],
        "biomarkerName": p.name,
        "dateOfService": drawn,
        "testResult": text,
        "measurementUnits": None,
        "testResultOutOfRange": expected in LAB_FLAGS_OUT_OF_RANGE,
        "questReferenceRange": p.range_text,
        "createdAt": m.results[0]["createdAt"],
    }
    # A word-panel assay has no critical bounds, so the oracle places none of its texts in a critical tier and none is held.
    key = Expectation(
        result["id"], p.key, "word_panel", expected.value,
        critical=False, pending=False, unit_missing=False, display=text, unit=None, reference_range=p.range_text, held=False,
    )
    return result, key


def with_word_panel(m: MemberAppMember, turn: int, assays: tuple[PanelAssay, ...] = PANEL) -> MemberAppMember:
    """The member with one result of each of `assays`, the whole word panel by default, added to their first order. `turn` picks which report each assay gives."""
    requisitions = copy.deepcopy(m.requisitions)
    added = [_panel_result(m, p, turn) for p in assays]
    requisitions[0]["visits"][0]["biomarkerResults"] += [result for result, _ in added]
    return replace(m, requisitions=requisitions, expectations=[*m.expectations, *(key for _, key in added)])


def _full_order(seed: int, turn: int, **drawn: Any) -> MemberAppMember:
    """A member with every scenario of every generator biomarker, and the word panel."""
    return with_word_panel(member(seed, Sex.FEMALE if seed % 2 else Sex.MALE, list(Scenario), **drawn), turn)


def members(cohort: int = 0) -> list[MemberAppMember]:
    """Day one: eight members with a full order, and three with several draws of one biomarker.

    Each cohort is another draw of members from the same generator: other ids, the same values.
    The full orders were drawn in the days before the build, so a result still pending is one the
    lab is still working on. The lab finals the first two members' held-back results on day two;
    they were drawn a day before the other six.
    """
    first = cohort * 1000
    out = [
        _full_order(first + seed, turn=seed - 1, drawn_on=FINALED_ON_DAY_TWO_DRAWN if seed <= 2 else STILL_PENDING_DRAWN)
        for seed in range(1, 9)
    ]
    out.append(trend(first + 101, Sex.FEMALE, "glucose", GLUCOSE_TREND, date(2025, 8, 18)))
    out.append(trend(first + 102, Sex.MALE, "ldl_c", [131.0, 118.0, 96.0], date(2025, 8, 18)))
    out.append(trend(first + 103, Sex.MALE, "vitamin_d", [24.0, 31.0, 44.5], date(2025, 8, 18)))
    return out


def _reported(m: MemberAppMember, result_id: str, case: Case) -> MemberAppMember:
    """The member once the lab reports `case` as the newest version of one result: the result and its answer key both change."""
    requisitions = copy.deepcopy(m.requisitions)
    for requisition in requisitions:
        results = requisition["visits"][0]["biomarkerResults"]
        for result in results:
            if result["id"] == result_id:
                result.update(testResult=test_result_text(case), measurementUnits=case.unit if case.value is not None else None, testResultOutOfRange=lab_out_of_range(case))
        requisition["allResultsAvailable"] = all(r["testResult"] is not None for r in results)
    told = replace(
        next(e for e in m.expectations if e.result_id == result_id),
        scenario=case.scenario.value, expected=case.expected.value if case.expected else None, critical=case.critical, pending=False,
        unit_missing=case.value is not None and case.unit is None, display=test_result_text(case), unit=case.unit if case.value is not None else None,
    )
    return replace(m, requisitions=requisitions, expectations=[told if e.result_id == result_id else e for e in m.expectations])


def _late_final(biomarker: str, sex: Sex) -> Case:
    for scenario in LATE_FINAL:
        try:
            return build_case(CATALOG[biomarker], scenario, sex)
        except NotApplicable:
            continue
    raise ValueError(f"{biomarker} has none of the scenarios a late final is built from")


def _finished(m: MemberAppMember) -> MemberAppMember:
    """The member once the lab has sent a final for every result it had left pending."""
    for e in [e for e in m.expectations if e.pending]:
        m = _reported(m, e.result_id, _late_final(e.biomarker, m.sex))
    return m


def _alt_corrected(m: MemberAppMember) -> MemberAppMember:
    """The member once the lab has corrected their in-range ALT to a value just above the range."""
    (normal,) = [e for e in m.expectations if e.biomarker == "alt" and e.scenario == Scenario.NORMAL.value]
    return _reported(m, normal.result_id, build_case(CATALOG["alt"], Scenario.JUST_ABOVE, m.sex))


def second_day_members(cohort: int = 0) -> list[MemberAppMember]:
    """Day one's members as the second delivery leaves them, and the member who joins that day."""
    first, second, third, fourth, *rest = members(cohort)
    grown = cohort * 1000
    rest[4] = trend(grown + 101, Sex.FEMALE, "glucose", [*GLUCOSE_TREND, 97.0], date(2025, 8, 18))
    joined = _full_order(grown + 9, turn=8, drawn_on=date(2026, 8, 18))
    return [_finished(first), _finished(second), _alt_corrected(third), _alt_corrected(fourth), *rest, joined]


@dataclass(frozen=True)
class LabResult:
    """One result as the lab integration files it: whose it is, its order, and its number in the lab's own sequence."""

    member_id: str
    requisition_id: str
    result: dict[str, Any]
    sub_id: str  # tells apart two results for one code in one order
    n: int

    @property
    def biomarker(self) -> str:
        return BY_CODE[self.result["questBiomarkerId"]].key

    @property
    def drawn(self) -> datetime:
        return _when(self.result["dateOfService"])


def lab_results(people: list[MemberAppMember], numbers: Optional[dict[str, int]] = None) -> list[LabResult]:
    """Every result of `people` in the order the lab lists them.

    A result keeps the number `numbers` gives its id. The rest are numbered after those, the
    generator's biomarkers before the word panel, so the panel renumbers no other result.
    """
    listed: list[tuple[str, str, dict[str, Any], str]] = []
    for m in people:
        for req in m.requisitions:
            for visit in req["visits"]:
                seen: Counter[str] = Counter()
                for r in visit["biomarkerResults"]:
                    seen[r["questBiomarkerId"]] += 1
                    listed.append((m.patient_id, req["id"], r, str(seen[r["questBiomarkerId"]])))
    numbers = dict(numbers or {})
    for panel in (False, True):
        for _, _, r, _ in listed:
            if (r["questBiomarkerId"] in PANEL_CODES) == panel:
                numbers.setdefault(r["id"], len(numbers) + 1)
    return [LabResult(member_id, requisition_id, r, sub_id, numbers[r["id"]]) for member_id, requisition_id, r, sub_id in listed]


def delivery_record(body: bytes, *, observation_sub_id: str, ingested_at: str, source: str = FIRST_LAB) -> dict[str, Any]:
    """One feed message as the flat record the lab integration drops for bronze.

    `observation_sub_id` tells apart two results for one code in one order, and `ingested_at` is
    stamped on arrival; neither is in the message the app's consumer reads.
    """
    msg = json.loads(body)
    result = msg["result"]
    return {
        "message_id": msg["message_id"],
        "result_id": msg["result_id"],
        "requisition_id": msg["requisition_id"],
        "member_id": msg["member_id"],
        "biomarker_code": result["questBiomarkerId"],
        "biomarker_name": result["biomarkerName"],
        "biomarker_name_as_sent": None,  # kept for a result the lab added; every result of the app's feed is one the partner ordered
        "observation_sub_id": observation_sub_id,
        "result_version": msg["version"],
        "result_status": msg["status"],
        "result_text": result["testResult"],
        "unit": result["measurementUnits"],
        "lab_out_of_range": result["testResultOutOfRange"],
        "reference_range": result["questReferenceRange"],
        "drawn_at": result["dateOfService"],
        "drawn_utc_offset_minutes": 0,  # the app's feed message states the draw in UTC
        "lab_reported_at": msg["reported_at"],
        "ingested_at": ingested_at,
        "source": source,
        "added_by_lab": False,  # every result of the app's feed is one the partner ordered
    }


def _delivery(r: LabResult, version: int, status: str, reported: datetime, arrived: datetime, in_si: bool = False, **changes: Any) -> dict[str, Any]:
    """One message about `r` as a bronze record. `in_si` sends the number and its range as the second lab prints them, in SI units."""
    if in_si and (text := changes.get("testResult", r.result["testResult"])) is not None:
        si_unit, _ = SI_UNITS[r.biomarker]
        changes = {**changes, "testResult": in_si_units(float(text), r.biomarker), "measurementUnits": si_unit,
                   "questReferenceRange": range_in_si_units(r.result["questReferenceRange"], r.biomarker)}
    body = message(r.member_id, r.requisition_id, r.result, message_id=f"lab-{r.n:05d}-v{version}", version=version, status=status,
                   reported_at=iso(reported), **changes)
    return delivery_record(body, observation_sub_id=r.sub_id, ingested_at=iso(arrived), source=SECOND_LAB if in_si else FIRST_LAB)


@dataclass(frozen=True)
class Preliminary:
    """The value and flag a lab sends with OBX-11 P before its final."""

    text: str
    out_of_range: bool


@dataclass(frozen=True)
class Delivery:
    """One message the lab sends: the bronze record it says, and for a partial before a final, the preliminary it carries."""

    record: dict[str, Any]
    preliminary: Optional[Preliminary] = None
    reuses_a_control_id: bool = False  # the lab sent this under the message id of another message, so it must be refused and never filed


def preliminary_of(text: str, out_of_range: bool) -> Preliminary:
    """What the lab reported before a final of `text`: a number one step higher in its last printed digit, or the same words, with the final's call."""
    if is_number(text):
        text = with_the_digits_of(text, float(text) + 10.0 ** -len(text.partition(".")[2]))
    return Preliminary(text, out_of_range)


def first_deliveries(r: LabResult, built: datetime) -> list[Delivery]:
    """Every delivery of a result in the batch that first brings it, in arrival order. Its newest version is the generator's result."""
    n, text = r.n, r.result["testResult"]
    plain = is_number(text) and r.result["measurementUnits"] == ASSAYS[r.biomarker].unit
    in_si = r.biomarker in SI_UNITS and n % 2 == 0 and plain
    arrived = built - timedelta(hours=n % 20 + 1)

    def send(version: int, status: str, reported_after_hours: int, late_minutes: int = 0, **changes: Any) -> dict[str, Any]:
        return _delivery(r, version, status, r.drawn + timedelta(hours=reported_after_hours), arrived + timedelta(minutes=late_minutes), in_si, **changes)

    if text is None:
        out = [Delivery(send(0, "partial", 6))]
    elif n % 11 == 0 and plain:  # the lab corrected its first value, and the first value arrives last
        out = [Delivery(send(2, "corrected", 54)), Delivery(send(1, "final", 30, late_minutes=30, testResult=with_the_digits_of(text, float(text) + 1.0)))]
    else:
        out = [Delivery(send(1, "final", 30))]
    if text is not None and n % 13 == 0:  # a preliminary precedes the final; every other one arrives after it
        (final,) = [d.record for d in out if d.record["result_status"] == "final"]
        partial = send(0, "partial", 6, late_minutes=45 if n % 26 == 0 else -45, testResult=None, testResultOutOfRange=None)
        out.append(Delivery(partial, preliminary_of(final["result_text"], final["lab_out_of_range"])))
    if n % 7 == 0:  # the lab resends its newest message; the copy arrives an hour later
        out.append(replace(out[0], record={**out[0].record, "ingested_at": iso(arrived + timedelta(hours=1))}))
    if n % 17 == 0 and plain and len(out) == 1:  # the lab reuses the final's control id for a correction, which the integration must refuse
        reused = send(2, "corrected", 40, late_minutes=30, testResult=with_the_digits_of(text, float(text) + 1.0))
        out.append(Delivery({**reused, "message_id": out[0].record["message_id"]}, reuses_a_control_id=True))
    return sorted(out, key=lambda d: d.record["ingested_at"])


def later_report(r: LabResult, earlier: list[dict[str, Any]], built: datetime) -> Delivery:
    """The message that brings a new version of a result bronze already holds: a final after a partial, or one more correction."""
    newest = max(row["result_version"] for row in earlier)
    arrived = built - timedelta(hours=r.n % 20 + 1)
    return Delivery(_delivery(r, newest + 1, "corrected" if newest else "final", arrived - timedelta(hours=2), arrived, in_si=earlier[0]["source"] == SECOND_LAB))


def lab_deliveries(cohort: int = 0, day: int = 1) -> list[Delivery]:
    """Every result message the labs send up to `day`, in arrival order within each result, each with the bronze record it must be filed as."""
    first_day = lab_results(members(cohort))
    sent = [d for r in first_day for d in first_deliveries(r, AS_OF)]
    if day == 1:
        return sent
    built = AS_OF + timedelta(days=1)
    told = {r.result["id"]: r.result["testResult"] for r in first_day}
    for r in lab_results(second_day_members(cohort), {r.result["id"]: r.n for r in first_day}):
        if r.result["id"] not in told:
            sent += first_deliveries(r, built)
        elif r.result["testResult"] != told[r.result["id"]]:
            filed = [d.record for d in sent if d.record["result_id"] == r.result["id"] and not d.reuses_a_control_id]
            sent.append(later_report(r, filed, built))
    return sent


def single_result_message(d: Delivery) -> bytes:
    """One delivery of the two-day feed as its own ORU^R01: one ORC, OBR and OBX, MSH-10 the feed's message id.

    A partial that precedes its final carries the lab's preliminary value (OBX-11 P); one for a
    result still in the lab is OBX-11 I with no value.
    """
    r = d.record
    if r["result_status"] != "partial":
        status, text, called = SENT_STATUS[r["result_status"]], r["result_text"], r["lab_out_of_range"]
    elif d.preliminary is not None:
        status, text, called = PRELIMINARY, d.preliminary.text, d.preliminary.out_of_range
    else:
        status, text, called = IN_PROCESS, None, None
    value_type, value = typed(text)
    observation = SentObservation(r["biomarker_code"], r["biomarker_name"], r["observation_sub_id"], value_type, value, r["unit"],
                                  r["reference_range"], flags(text, r["reference_range"], called), status)
    order = SentOrder(r["requisition_id"], accession(r["requisition_id"]), (r["biomarker_code"], BY_CODE[r["biomarker_code"]].name),
                      _when(r["drawn_at"]), _when(r["lab_reported_at"]), PRELIMINARY if status in (PRELIMINARY, IN_PROCESS) else status, (observation,))
    patient = SentPatient((lab_patient_id(r["member_id"]), partner_member_id(r["member_id"])))
    return oru(r["message_id"], FACILITY_OF[r["source"]], _when(r["lab_reported_at"]), patient, (order,))


def send_over_hl7(deliveries: list[Delivery], receiver: Receiver, planted: bool = False) -> None:
    """Every delivery sent to `receiver` as an ORU^R01, in the order given.

    Raises ValueError when the right integration refuses a message the lab was right to send: that
    is a defect in the lab's writer or the reader, never a property of the feed. A `planted`
    integration is a wrong one on purpose, and what it refuses is part of what its fault does. A
    message the lab was wrong to send (`reuses_a_control_id`) files whatever `receiver` makes of
    it, which for the right integration is nothing.
    """
    for d in deliveries:
        receipt = receiver.receive(single_result_message(d), _when(d.record["ingested_at"]))
        if receipt.outcome is not Ack.ACCEPTED and not d.reuses_a_control_id and not planted:
            raise ValueError(f"the integration refused the synthetic lab's message {d.record['message_id']}: {receipt.refusal}")


def filed_over_hl7(days: list[list[Delivery]], orders: OrderBook, faults: frozenset[str] = frozenset()) -> list[dict[str, Any]]:
    """The bronze_results rows a warehouse holds once each day's deliveries are filed by an integration started afresh that day.

    The integration is the one `faults` chooses. Each day's is a new one over the same warehouse,
    so all it knows of the day before is what the warehouse's `lab_messages` table kept, and the
    rows returned are read from that table.
    """
    warehouse = duckdb.connect(":memory:")
    try:
        for deliveries in days:
            send_over_hl7(deliveries, lab_integration(orders, WarehouseMemory(warehouse), faults), planted=bool(faults & set(READER_FAULTS)))
        return filed_rows(warehouse)
    finally:
        warehouse.close()


def order_book(people: list[MemberAppMember]) -> OrderBook:
    """Every order the partner placed: whom each requisition is for, and each result it asks for by lab code and sub-id."""
    ordered = lab_results(people)
    return OrderBook(
        members={r.requisition_id: r.member_id for r in ordered},
        results={(r.requisition_id, r.result["questBiomarkerId"], r.sub_id): r.result["id"] for r in ordered},
    )


def newest_deliveries(deliveries: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Result id to the first delivery of the highest version the lab sent."""
    newest: dict[str, dict[str, Any]] = {}
    for row in sorted(deliveries, key=lambda row: (-row["result_version"], row["ingested_at"])):
        newest.setdefault(row["result_id"], row)
    return newest


def bronze_members(people: list[MemberAppMember]) -> list[dict[str, Any]]:
    rows = []
    for m in people:
        p = m.requisitions[0]["patient"]
        rows.append({
            "member_id": m.patient_id,
            "patient_identifier": p["patientIdentifier"],
            "first_name": p["fname"],
            "last_name": p["lname"],
            "email": p["patientContactInfo"]["email"],
            "phone": p["patientContactInfo"]["phoneNumber"],
            "sex": p["biologicalSex"],
        })
    return rows


def bronze_requisitions(people: list[MemberAppMember], visit_utc_offsets: Optional[dict[str, int]] = None) -> list[dict[str, Any]]:
    """Each order as the partner's own systems hold it. `visit_utc_offsets` gives, by requisition, how far the clock where the
    visit took place was from UTC, in minutes; a requisition it does not name was booked in UTC, as the app's payload states its times."""
    offsets = visit_utc_offsets or {}
    return [
        {
            "requisition_id": r["id"], "member_id": m.patient_id, "status": r["status"], "type": r["type"], "created_at": r["createdAt"],
            "visit_at": r["visits"][0]["visitDate"], "visit_utc_offset_minutes": offsets.get(r["id"], 0),
            "ordered_results": len(r["visits"][0]["biomarkerResults"]),
        }
        for m in people
        for r in m.requisitions
    ]


def member_events(i: int, m: MemberAppMember, built: datetime) -> list[dict[str, Any]]:
    """What the i-th member's app means to send in the day and a half before `built`, in order. Deterministic per member."""
    rng = random.Random(f"events-{m.patient_id}")
    surface = SURFACES[i % 3]
    start = built - timedelta(hours=40 - i)
    steps: list[tuple[str, dict[str, Any], str]] = []
    finished = [r for r in m.results if r["testResult"] is not None]
    for r in finished:
        if rng.random() < 0.4:
            steps.append(("result_viewed", {"result_id": r["id"], "biomarker_code": r["questBiomarkerId"], "surface": surface}, "1.0"))
    if i % 2 == 0:
        steps.append(("ai_summary_opened", {"summary_version": "template-1", "surface": surface}, "1.0"))
        if surface == "ios":
            steps.append(("ai_summary_opened", {"summary_version": "template-1", "surface": surface, "results_count": len(finished)}, "1.1"))
    if i % 3 != 2:
        steps.append(("booking_started", {"lab_partner": LAB_PARTNER, "surface": surface}, "1.0"))
    if i % 3 == 0:
        slot = built + timedelta(days=30 + i)
        steps.append(("booking_completed", {"booking_id": f"bk-{i:03d}", "lab_partner": LAB_PARTNER, "slot_start": iso(slot)}, "1.0"))
    return [
        {"event": event, "member_id": m.patient_id, "occurred_at": iso(start + timedelta(minutes=7 * t)), "properties": props, "version": version}
        for t, (event, props, version) in enumerate(steps, start=1)
    ]


def intended_events(cohort: int = 0, day: int = 1) -> list[dict[str, Any]]:
    """Every event members' apps mean to send up to `day`, each with its id. Day two adds the events of the member who joins."""
    planned = [e for i, m in enumerate(members(cohort)) for e in member_events(i, m, AS_OF)]
    if day == 2:
        people = second_day_members(cohort)
        planned += member_events(len(people) - 1, people[-1], AS_OF + timedelta(days=1))
    for n, e in enumerate(planned):
        e["event_id"] = f"ev-{n:05d}"
    return planned


def build_feed(faults: frozenset[str] = frozenset(), cohort: int = 0, day: int = 1) -> Feed:
    """Every bronze table as it stands after `day` deliveries, with the chosen faults of the feed planted in its records."""
    faults = check_faults(faults)
    if day not in DAYS:
        raise ValueError(f"the synthetic feed has deliveries for days {DAYS}, not day {day!r}")
    generated = _generated(faults - set(FEED_FAULTS), cohort, day)
    feed = replace(generated, bronze=copy.deepcopy(generated.bronze))
    for name in sorted(faults & set(FEED_FAULTS)):
        FEED_FAULTS[name].plant(feed.bronze)
    return feed


# The faults that change what the labs' messages are filed as: a wrong integration, or a record edited before it is sent.
LAB_FEED_FAULTS = frozenset(READER_FAULTS) | frozenset(RESULT_PLANTS)


@dataclass(frozen=True)
class _LabFeed:
    """The lab's side of a feed: the bronze rows the integration filed, and what the answer key says of each result's newest version."""

    filed: list[dict[str, Any]]
    sent: dict[str, tuple[Optional[str], Optional[str]]]
    arrived: dict[str, str]


@lru_cache(maxsize=16)
def _lab_feed(faults: frozenset[str], cohort: int, day: int) -> _LabFeed:
    """Every lab message up to `day` filed through the integration `faults` chooses. Cached: a fault outside LAB_FEED_FAULTS files the same rows."""
    people = members(cohort) if day == 1 else second_day_members(cohort)
    deliveries = lab_deliveries(cohort, day)
    first_day = len(lab_deliveries(cohort))  # a later day's deliveries follow the first day's in the list
    sent = [d.record for d in deliveries if not d.reuses_a_control_id]
    # A record a plant edits here is one a message is then written from, so the edit reaches bronze through the wire.
    plant_results(sent, faults)
    newest = newest_deliveries(sent)
    return _LabFeed(
        filed_over_hl7([deliveries[:first_day], deliveries[first_day:]], order_book(people), faults),
        sent={result_id: (row["result_text"], row["unit"]) for result_id, row in newest.items()},
        arrived={result_id: row["ingested_at"] for result_id, row in newest.items()},
    )


@lru_cache(maxsize=16)
def _generated(faults: frozenset[str], cohort: int, day: int) -> Feed:
    """The feed as the labs and the apps send it, written through the tracking client. Cached, so a caller takes a copy of its bronze."""
    people = members(cohort) if day == 1 else second_day_members(cohort)
    planned = intended_events(cohort, day)
    written: list[dict[str, Any]] = []
    tracker = Tracker(load_registry(faults=faults), written.append, **tracker_settings(faults))
    invalid = 0
    for n, e in enumerate(planned):
        tracker.emit(e["event"], e["member_id"], e["occurred_at"], e["properties"], version=e["version"], event_id=e["event_id"])
        if n % 10 == 0:  # the mobile client retries; the copy has the same event id
            tracker.emit(e["event"], e["member_id"], e["occurred_at"], e["properties"], version=e["version"], event_id=e["event_id"])
        if e["event"] == "result_viewed" and n % 9 == 0:  # an old client sends a surface the registry does not know
            invalid += 1
            tracker.emit("result_viewed", e["member_id"], e["occurred_at"], {**e["properties"], "surface": "smart_tv"}, version="1.0", event_id=f"{e['event_id']}-old")
    events = [{**r, "properties": json.dumps(r["properties"], sort_keys=True), "received_at": iso(_when(r["occurred_at"]) + COLLECTOR_LAG)} for r in written]
    lab = _lab_feed(faults & LAB_FEED_FAULTS, cohort, day)
    truth = Truth(people, planned, invalid, sent=lab.sent, arrived=lab.arrived)
    feed = Feed(truth, rejected=sum(tracker.rejected.values()), as_of=AS_OF + timedelta(days=day - 1))
    feed.bronze = {
        "bronze_members": bronze_members(people),
        "bronze_requisitions": bronze_requisitions(people),
        "bronze_results": lab.filed,
        "bronze_biomarkers": bronze_biomarkers(),
        "bronze_biomarker_details": bronze_biomarker_details(),
        "bronze_events": events,
    }
    return feed
