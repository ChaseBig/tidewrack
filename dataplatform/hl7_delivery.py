"""Two members' lab results as two lab facilities deliver them over five days: ORU^R01 messages, a batch file, and their answer key.

    python -m dataplatform.hl7_delivery            # one line per delivery: when it arrives and what it is
    python -m dataplatform.hl7_delivery --write    # rewrite dataplatform/fixtures/hl7/ from the generator

Each member has one order of 28 tests with one result each: the generator's 22 biomarkers, and six of
the word panel of dataplatform/lab_catalog.py. DRAWN says which of the generator's results each of the
two was given, so that one order carries plain numbers, censored values, words, a critical value and a
result the lab never finishes. Every scenario of every biomarker goes over the same wire in the two-day
feed (dataplatform/feed.py). A woman and a man, so the ranges the lab prints are the ones for each sex
(ALT `6 - 29` against `9 - 46`, HDL `> OR = 50 mg/dL` against `> OR = 40 mg/dL`).
The answer key is the generator's: each result's newest version is the generator's result, and the
key says what the integration must file and silver must show.

The partner did not order the antibody index. The lab adds it on day two, as it adds a reflex
test, so it is in the answer key and not in the order book.

| Who | Facility | How its system writes a time | Drawn |
|---|---|---|---|
| The woman | SYNLAB-A, in US Central time | to the second with its offset, `20260810090500-0500` | 09:05 in the morning, local |
| The man | SYNLAB-B, in US Mountain time | to the minute with no offset, `202608101835`; MSH-7 alone carries `-0600` | 18:35 in the evening, local, which is the next day in UTC. He checked in at 17:50 |

SYNLAB-B's system also lists the specimen first: every order of the man's messages has an SPM
between its OBR and its first OBX, where ORU_R01 has it after the results. SYNLAB-A sends none.

| Day | What the lab sends |
|---|---|
| 1 | Every ordered result, one OBR per test category. Most are final. The blood count is preliminary (OBX-11 P) with values the smear review will move, the send-out infection tests are in process (I), and what the generator holds back is in process too. One order comment; a potassium comment with escaped `&` and `~` and a second, formatted one with `\\H\\`, `\\N\\` and `\\.br\\`. The woman's ALT is reported one unit high |
| 2 | The blood count and the infection tests final, and the antibody index the lab added. For the woman the message is resent an hour later in the same bytes. For the man it arrives before his day-one message, which was held in the lab's queue |
| 4 | A batch file for the woman (FHS, BHS, two messages, BTS, FTS): her ALT corrected to the value that stands, and a copy of that correction from the lab's training system (MSH-11 T) with another value, which a production interface must refuse |
| 5 | An earlier correction of the same ALT, reported an hour before the one that arrived on day four and held in the lab's queue since |

Every message carries three identifiers in PID-3: the lab's account number, the lab's patient id,
and last the member id. MSH-7 is seven minutes after the report time in OBR-22. Censored results go
as SN (`<^0.2`), a ratio and a category as SN too (`^0^/^1`, `^3^+`), the coded answers as CWE and
the other words as ST. A lipid result outside its range carries a second flag for its change since
the last draw (`H~U`, `L~D`). The woman's messages end segments with CR, as HL7 v2 does; the man's
with CRLF, as a file drop that passed through Windows does. The fixtures under
dataplatform/fixtures/hl7/ are these bytes, one file per delivery, named by arrival order;
`tr '\\r' '\\n' < file` shows one segment per line.
"""

from __future__ import annotations

import argparse
import copy
import sys
import uuid
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from enum import Enum
from functools import cached_property, lru_cache
from pathlib import Path
from typing import Any, Optional

import duckdb

from dataplatform.faults import lab_integration
from dataplatform.feed import (
    Feed,
    Truth,
    bronze_members,
    bronze_requisitions,
    iso,
    lab_results,
    order_book,
    preliminary_of,
    with_word_panel,
)
from dataplatform.hl7_batch import receive_file
from dataplatform.lab_catalog import BY_CODE, FIRST_LAB, PANEL, SECOND_LAB, bronze_biomarker_details, bronze_biomarkers
from dataplatform.lab_memory import WarehouseMemory, filed_rows
from dataplatform.lab_receiver import LAB_ADDED_RESULTS, Receipt, Receiver
from dataplatform.lab_wire import (
    CORRECTED,
    FACILITY_OF,
    FINAL,
    IN_PROCESS,
    PRELIMINARY,
    Clock,
    SentObservation,
    SentOrder,
    SentPatient,
    SentSpecimen,
    accession,
    batch_file,
    flags,
    lab_account_number,
    lab_patient_id,
    oru,
    partner_member_id,
    typed,
)
from dataplatform.result_text import with_the_digits_of
from generator.answer_key import Expectation
from generator.catalog import CATALOG, Sex
from generator.member_app import MemberAppMember, member
from generator.scenarios import Scenario

FIXTURES = Path(__file__).parent / "fixtures" / "hl7"
CENTRAL_DAYLIGHT, MOUNTAIN_DAYLIGHT = timezone(timedelta(hours=-5)), timezone(timedelta(hours=-6))
PRELIMINARY_FIRST = "blood"  # a blood count: preliminary on day one, final after the smear review on day two
IN_PROCESS_FIRST = "infection"  # send-out tests: in process on day one, final on day two
LATE = (PRELIMINARY_FIRST, IN_PROCESS_FIRST)
COMPARED_WITH_THE_LAST_DRAW = "heart"  # the lipid panel: a result outside its range also says which way it moved
TREND_AFTER = {"H": "U", "L": "D"}
CORRECTED_BIOMARKER, COMMENTED_BIOMARKER = "alt", "potassium"
# The result each member's draw gave for each biomarker, as the generator prints it; None is one the lab has in process throughout.
# Two of them are what makes a reader fault visible with no answer key (tests/dataplatform/test_reader_faults.py): her platelets of
# 400 are the top of the range and their preliminary 401 is over it, and his vitamin D without its `>` is more than the assay measures.
DRAWN: dict[Sex, dict[str, Optional[str]]] = {
    Sex.FEMALE: {
        "alt": "17.5", "ana_screen": "POSITIVE", "anti_ccp": "<16", "apob": "91.8", "creatinine": "0.73", "eosinophils_pct": "12.5", "ferritin": "15.68",
        "glucose": "82", "hba1c": "5.7", "hcv_rna": "NOT DETECTED", "hdl_c": "49", "hiv_screen": "NON-REACTIVE", "hs_crp": "<0.2", "ldl_c": "190",
        "platelets": "400", "potassium": "4.4", "testosterone": "23.5", "triglycerides": "153", "tsh": None, "urine_bacteria": "NONE SEEN", "urine_wbc": "5",
        "vitamin_d": "29.4",
    },
    Sex.MALE: {
        "alt": ">138", "ana_screen": "NEGATIVE", "anti_ccp": ">60", "apob": "<90", "creatinine": "1.32", "eosinophils_pct": "12.5", "ferritin": "209",
        "glucose": "99", "hba1c": "4.60", "hcv_rna": "Detected", "hdl_c": ">=40", "hiv_screen": "REPEATEDLY REACTIVE", "hs_crp": "1.02", "ldl_c": "80.00",
        "platelets": "408", "potassium": "6.5", "testosterone": None, "triglycerides": "<150", "tsh": "4.5", "urine_bacteria": "POSITIVE", "urine_wbc": "<=5",
        "vitamin_d": ">300",
    },
}
ADDED_BY_THE_LAB = PANEL[-1]  # the antibody index
PANEL_CATEGORY = {
    "abo_group": "blood bank", "rh_type": "blood bank", "antibody_index": "autoimmunity",
    "urine_color": "urinalysis", "urine_appearance": "urinalysis", "urine_protein": "urinalysis", "urine_casts": "urinalysis",
}
# SPM-4 for each test category, in HL7 table 0487 as remembered (no copy of the table was on this machine): urine for the
# urinalysis, whole blood for everything drawn into a tube.
URINE, WHOLE_BLOOD = ("UR", "Urine"), ("BLD", "Whole blood")
SPECIMEN_OF_CATEGORY = {"urinalysis": URINE}
ORDER_COMMENT = "Fasting: YES"
POTASSIUM_COMMENT = ("Specimen slightly hemolyzed (H-index 2+) & potassium was repeated.", "Repeat within ~2% of the first run.")
POTASSIUM_FORMATTED_COMMENT = "\\H\\Recollection advised.\\N\\\\.br\\Call the lab with questions."
WRITTEN_AFTER_REPORT = timedelta(minutes=7)  # MSH-7 against OBR-22
TRAINING_VALUE = 99.0


class Sent(Enum):
    """The messages the lab writes about one member."""

    DAY_ONE = "1"
    DAY_TWO = "2"
    EARLIER_CORRECTION = "3"
    CORRECTION = "4"
    TRAINING_COPY = "4T"


@dataclass(frozen=True)
class Arrival:
    name: str
    data: bytes
    arrives: datetime
    what: str


@dataclass(frozen=True)
class Plan:
    """One member's deliveries: the facility that reports them, how it writes a time, and when each message is reported."""

    who: str
    ordered: MemberAppMember  # the order as the partner placed it
    reported: MemberAppMember  # the same member with the result the lab added: the answer key
    source: str
    zone: timezone  # the offset the facility's clock keeps on these August days
    clock: Clock
    segment_end: str
    lists_the_specimen_first: bool  # the facility's system writes an SPM between each OBR and its results
    reported_after: dict[Sent, timedelta]  # from the draw to each message's OBR-22

    @property
    def drawn(self) -> datetime:
        return datetime.fromisoformat(self.ordered.results[0]["dateOfService"].replace("Z", "+00:00"))

    @property
    def requisition(self) -> str:
        return str(self.ordered.requisitions[0]["id"])

    @cached_property
    def sub_ids(self) -> dict[str, str]:
        """Each result's OBX-4: which result of its code in the order it is."""
        return {r.result["id"]: r.sub_id for r in lab_results([self.reported])}

    @cached_property
    def critical(self) -> frozenset[str]:
        """The results the answer key places in a critical tier, which the lab flags HH or LL."""
        return frozenset(e.result_id for e in self.reported.expectations if e.critical)

    @cached_property
    def commented(self) -> str:
        """The result the lab writes its comments on: the member's potassium."""
        return next(r["id"] for r in self.ordered.results if BY_CODE[r["questBiomarkerId"]].key == COMMENTED_BIOMARKER)

    @cached_property
    def corrected(self) -> dict[str, Any]:
        """The result the lab corrects: the member's in-range ALT."""
        (normal,) = [e for e in self.ordered.expectations if e.biomarker == CORRECTED_BIOMARKER and e.scenario == Scenario.NORMAL.value]
        return next(r for r in self.ordered.results if r["id"] == normal.result_id)

    @cached_property
    def added(self) -> dict[str, Any]:
        """The result the lab added to the order."""
        return next(r for r in self.reported.results if r["questBiomarkerId"] == ADDED_BY_THE_LAB.code)

    def local(self, moment: datetime) -> datetime:
        return moment.astimezone(self.zone)


def _one_draw(m: MemberAppMember) -> MemberAppMember:
    """The member with one result for each biomarker, the one DRAWN names: the first the generator built with that text, which has its unit."""
    texts = {r["id"]: r["testResult"] for r in m.results}
    kept: dict[str, Expectation] = {}
    for e in m.expectations:
        if texts[e.result_id] == DRAWN[m.sex][e.biomarker]:
            kept.setdefault(e.biomarker, e)
    if unmatched := DRAWN[m.sex].keys() - kept.keys():
        raise ValueError(f"the generator builds no result with the text DRAWN gives for {', '.join(sorted(unmatched))}")
    ids = {e.result_id for e in kept.values()}
    requisitions = copy.deepcopy(m.requisitions)
    visit = requisitions[0]["visits"][0]
    visit["biomarkerResults"] = [r for r in visit["biomarkerResults"] if r["id"] in ids]
    return replace(m, requisitions=requisitions, expectations=list(kept.values()))


def _checked_in_at(m: MemberAppMember, visit: datetime) -> MemberAppMember:
    """The member with the visit recorded at check-in, before the draw the lab times."""
    requisitions = copy.deepcopy(m.requisitions)
    requisitions[0]["visits"][0]["visitDate"] = iso(visit)
    return replace(m, requisitions=requisitions)


def _with_the_added_result_under_its_filed_id(m: MemberAppMember) -> MemberAppMember:
    """The member with the lab-added result under the id the integration gives it: no app issued one, since no one ordered it."""
    requisition = m.requisitions[0]["id"]
    (given,) = [r["id"] for r in m.results if r["questBiomarkerId"] == ADDED_BY_THE_LAB.code]
    filed = str(uuid.uuid5(LAB_ADDED_RESULTS, f"{requisition}:{ADDED_BY_THE_LAB.code}:1"))
    requisitions = copy.deepcopy(m.requisitions)
    for result in requisitions[0]["visits"][0]["biomarkerResults"]:
        if result["id"] == given:
            result["id"] = filed
    return replace(m, requisitions=requisitions, expectations=[replace(e, result_id=filed) if e.result_id == given else e for e in m.expectations])


@lru_cache(maxsize=1)
def plans() -> tuple[Plan, Plan]:
    """The woman's and the man's deliveries."""
    woman = _one_draw(member(501, Sex.FEMALE, list(Scenario), drawn_on=date(2026, 8, 10), drawn_at=time(14, 5)))
    man = _one_draw(member(502, Sex.MALE, list(Scenario), drawn_on=date(2026, 8, 11), drawn_at=time(0, 35)))
    checked_in = datetime(2026, 8, 10, 23, 50, tzinfo=timezone.utc)
    hours = timedelta(hours=1)
    return (
        Plan(
            "the woman", with_word_panel(woman, 2, PANEL[:-1]), _with_the_added_result_under_its_filed_id(with_word_panel(woman, 2)),
            FIRST_LAB, CENTRAL_DAYLIGHT, Clock.WITH_OFFSET, "\r", False,
            {Sent.DAY_ONE: 18 * hours, Sent.DAY_TWO: 43 * hours, Sent.EARLIER_CORRECTION: 92 * hours, Sent.CORRECTION: 93 * hours, Sent.TRAINING_COPY: 93 * hours},
        ),
        Plan(
            "the man", _checked_in_at(with_word_panel(man, 1, PANEL[:-1]), checked_in),
            _checked_in_at(_with_the_added_result_under_its_filed_id(with_word_panel(man, 1)), checked_in),
            SECOND_LAB, MOUNTAIN_DAYLIGHT, Clock.LOCAL_TO_THE_MINUTE, "\r\n", True, {Sent.DAY_ONE: 10 * hours, Sent.DAY_TWO: 32 * hours},
        ),
    )


def delivery_members() -> list[MemberAppMember]:
    """The woman and the man as the partner ordered their tests."""
    return [plan.ordered for plan in plans()]


def category_of(result: dict[str, Any]) -> str:
    """The test category a result is ordered under, which is the OBR it is reported in."""
    key = BY_CODE[result["questBiomarkerId"]].key
    return CATALOG[key].category if key in CATALOG else PANEL_CATEGORY[key]


def _sent_flags(plan: Plan, result: dict[str, Any], text: Optional[str]) -> tuple[str, ...]:
    """OBX-8 for the text the lab sends: HH or LL where the answer key says critical, and for a lipid outside its range, its trend too."""
    called = result["testResultOutOfRange"] if text is not None else None
    sent = flags(text, result["questReferenceRange"], called)
    if result["id"] in plan.critical:
        return tuple(flag * 2 if flag in TREND_AFTER else flag for flag in sent)
    if category_of(result) == COMPARED_WITH_THE_LAST_DRAW:
        return tuple(flag for first in sent for flag in ((first, TREND_AFTER[first]) if first in TREND_AFTER else (first,)))
    return sent


def _observation(plan: Plan, result: dict[str, Any], status: str, text: Optional[str], comments: tuple[str, ...] = (), formatted: str = "") -> SentObservation:
    value_type, value = typed(text)
    return SentObservation(result["questBiomarkerId"], result["biomarkerName"], plan.sub_ids[result["id"]], value_type, value,
                           result["measurementUnits"], result["questReferenceRange"], _sent_flags(plan, result, text), status,
                           plan.local(plan.drawn), comments, formatted)


def _moved(result: dict[str, Any], by: float) -> str:
    """The result's number moved by `by`, with the digits the lab prints it in."""
    return with_the_digits_of(result["testResult"], float(result["testResult"]) + by)


def _day_one(plan: Plan, result: dict[str, Any]) -> SentObservation:
    text, category = result["testResult"], category_of(result)
    if text is None or category == IN_PROCESS_FIRST:
        return _observation(plan, result, IN_PROCESS, None)
    if category == PRELIMINARY_FIRST:
        return _observation(plan, result, PRELIMINARY, preliminary_of(text, result["testResultOutOfRange"]).text)
    if Sent.CORRECTION in plan.reported_after and result["id"] == plan.corrected["id"]:
        return _observation(plan, result, FINAL, _moved(result, 1.0))
    if result["id"] == plan.commented:
        return _observation(plan, result, FINAL, text, POTASSIUM_COMMENT, POTASSIUM_FORMATTED_COMMENT)
    return _observation(plan, result, FINAL, text)


def _order_status(statuses: set[str]) -> str:
    """OBR-25 for an order holding observations of these statuses: corrected, else still in progress, else final."""
    if CORRECTED in statuses:
        return CORRECTED
    return PRELIMINARY if statuses & {PRELIMINARY, IN_PROCESS} else FINAL


def _orders(plan: Plan, observations: list[tuple[dict[str, Any], SentObservation]], reported: datetime, comments: tuple[str, ...] = ()) -> list[SentOrder]:
    """One OBR per test category, in the order the categories first appear, each with its OBX segments."""
    by_category: dict[str, list[SentObservation]] = {}
    for result, observation in observations:
        by_category.setdefault(category_of(result), []).append(observation)
    return [
        SentOrder(plan.requisition, accession(plan.requisition), (f"SL-{category.upper().replace(' ', '-')}", category.title()), plan.local(plan.drawn),
                  plan.local(reported), _order_status({o.status for o in held}), tuple(held), comments if n == 0 else (), _specimen(plan, category, n))
        for n, (category, held) in enumerate(by_category.items())
    ]


def _specimen(plan: Plan, category: str, n: int) -> Optional[SentSpecimen]:
    """The SPM of the plan's n-th order (from 0), for a facility that writes one: the accession and the tube's number, and what the tube holds."""
    if not plan.lists_the_specimen_first:
        return None
    return SentSpecimen(f"{accession(plan.requisition)}-S{n + 1}", *SPECIMEN_OF_CATEGORY.get(category, WHOLE_BLOOD))


def _message(plan: Plan, sent: Sent, observations: list[tuple[dict[str, Any], SentObservation]], comments: tuple[str, ...] = ()) -> bytes:
    """One message about the plan's member, reported when the plan says and written seven minutes later."""
    m = plan.ordered
    patient = m.requisitions[0]["patient"]
    ids = (lab_account_number(m.patient_id), lab_patient_id(m.patient_id), partner_member_id(m.patient_id))
    reported = plan.drawn + plan.reported_after[sent]
    return oru(
        control_id(plan, sent), FACILITY_OF[plan.source], plan.local(reported + WRITTEN_AFTER_REPORT),
        SentPatient(ids, patient["lname"], patient["fname"], "F" if m.sex == Sex.FEMALE else "M"), _orders(plan, observations, reported, comments),
        segment_end=plan.segment_end, processing_id="T" if sent is Sent.TRAINING_COPY else "P", clock=plan.clock,
    )


def control_id(plan: Plan, sent: Sent) -> str:
    return f"{accession(plan.requisition)}-{sent.value}"


def _late(plan: Plan) -> list[dict[str, Any]]:
    """The results that are final on day two: the blood count, the send-out tests, and the one the lab added."""
    return [r for r in plan.ordered.results if category_of(r) in LATE and r["testResult"] is not None] + [plan.added]


def messages(plan: Plan) -> dict[Sent, bytes]:
    """Each message the lab writes for the plan's member."""
    written = {
        Sent.DAY_ONE: _message(plan, Sent.DAY_ONE, [(r, _day_one(plan, r)) for r in plan.ordered.results], (ORDER_COMMENT,)),
        Sent.DAY_TWO: _message(plan, Sent.DAY_TWO, [(r, _observation(plan, r, FINAL, r["testResult"])) for r in _late(plan)]),
    }
    if Sent.CORRECTION not in plan.reported_after:
        return written
    alt = plan.corrected
    note = (f"Corrected result: previously reported as {_moved(alt, 1.0)} {alt['measurementUnits']}.", "Performing site: Synthetic Lab A | 100 Example Way, Anytown")
    for sent, text in ((Sent.EARLIER_CORRECTION, _moved(alt, 0.5)), (Sent.CORRECTION, alt["testResult"]), (Sent.TRAINING_COPY, _moved(alt, TRAINING_VALUE - float(alt["testResult"])))):
        written[sent] = _message(plan, sent, [(alt, _observation(plan, alt, CORRECTED, text, note))])
    return written


def arrivals() -> list[Arrival]:
    """Every delivery of both members, in the order they arrive."""
    woman, man = plans()
    hers, his = messages(woman), messages(man)
    day = date(2026, 8, 10)

    def at(days: int, hour: int, minute: int) -> datetime:
        return datetime.combine(day + timedelta(days=days), time(hour, minute), tzinfo=timezone.utc)

    # The lab's file drop writes the file a quarter of an hour after the correction is reported, an hour before it arrives.
    batch_written = woman.local(woman.drawn + woman.reported_after[Sent.CORRECTION] + timedelta(minutes=15))
    batch = batch_file(FACILITY_OF[woman.source], [hers[Sent.CORRECTION], hers[Sent.TRAINING_COPY]], batch_written, f"{accession(woman.requisition)}-F1")
    delivered = [
        (at(1, 8, 20), control_id(woman, Sent.DAY_ONE), hers[Sent.DAY_ONE], "the woman, day one: every ordered result, her ALT one unit high"),
        (at(2, 9, 30), control_id(woman, Sent.DAY_TWO), hers[Sent.DAY_TWO], "the woman, day two: blood count and send-outs final, and the antibody index the lab added"),
        (at(2, 9, 40), control_id(man, Sent.DAY_TWO), his[Sent.DAY_TWO], "the man, day two, ahead of his day one: finals and the antibody index the lab added"),
        (at(2, 10, 30), control_id(woman, Sent.DAY_TWO), hers[Sent.DAY_TWO], "the woman, day two again: a resend in the same bytes"),
        (at(2, 12, 0), control_id(man, Sent.DAY_ONE), his[Sent.DAY_ONE], "the man, day one, held in the lab's queue: every ordered result"),
        (at(4, 11, 15), f"{accession(woman.requisition)}-batch", batch, "a batch file: the woman's ALT corrected, and a training copy that must be refused"),
        (at(5, 9, 0), control_id(woman, Sent.EARLIER_CORRECTION), hers[Sent.EARLIER_CORRECTION], "an earlier correction of the woman's ALT, held in the lab's queue: version 2, and the standing one moves to 3"),
    ]
    return [Arrival(f"{n:02d}-{name}.hl7", data, when, what) for n, (when, name, data, what) in enumerate(delivered, start=1)]


def receive(receiver: Receiver, arrival: Arrival) -> tuple[Receipt, ...]:
    """One delivery received: a batch file gives a receipt per message, a single message one."""
    if arrival.data.startswith(b"FHS"):
        return receive_file(arrival.data, receiver, arrival.arrives).receipts
    return (receiver.receive(arrival.data, arrival.arrives),)


def replay(arrived: list[Arrival], receiver: Receiver) -> list[tuple[Receipt, ...]]:
    """Every delivery received by one integration, in arrival order: the receipts each gave."""
    return [receive(receiver, a) for a in arrived]


def _newest_arrival(plan: Plan, result: dict[str, Any], arrived: dict[str, datetime]) -> datetime:
    """When the message carrying a result's newest version first arrives: the answer key's `arrived`, from the plan alone."""
    if Sent.CORRECTION in plan.reported_after and result["id"] == plan.corrected["id"]:
        return arrived[f"{accession(plan.requisition)}-batch"]
    if result["id"] == plan.added["id"] or (category_of(result) in LATE and result["testResult"] is not None):
        return arrived[control_id(plan, Sent.DAY_TWO)]
    return arrived[control_id(plan, Sent.DAY_ONE)]


def delivery_feed(faults: frozenset[str] = frozenset(), until: Optional[datetime] = None) -> Feed:
    """The bronze tables once every delivery that arrived by `until` (all of them by default) is filed, and the answer key for the whole delivery.

    `faults` chooses a planted reader fault (dataplatform/faults.py READER_FAULTS) for the integration that files them.
    Raises ValueError when nothing has arrived by `until`.
    """
    arrived = [a for a in arrivals() if until is None or a.arrives <= until]
    if not arrived:
        raise ValueError(f"no delivery has arrived by {until}; the first arrives at {arrivals()[0].arrives}")
    return filed_feed(filed_with_a_restart_before_each(arrived, faults), arrived[-1].arrives)


def filed_with_a_restart_before_each(arrived: list[Arrival], faults: frozenset[str] = frozenset()) -> list[dict[str, Any]]:
    """The bronze_results rows a warehouse holds once each delivery, in the order given, is filed by an integration started for it alone.

    All an integration knows of the deliveries before its own is what the warehouse's
    `lab_messages` table kept, and the rows returned are read from that table.
    """
    orders = order_book(delivery_members())
    warehouse = duckdb.connect(":memory:")
    try:
        for arrival in arrived:
            receive(lab_integration(orders, WarehouseMemory(warehouse), faults), arrival)
        return filed_rows(warehouse)
    finally:
        warehouse.close()


def filed_feed(results: list[dict[str, Any]], last_arrival: datetime) -> Feed:
    """The bronze tables with `results` as bronze_results, built an hour after the last delivery, and the answer key for the whole delivery."""
    both = plans()
    first_arrival: dict[str, datetime] = {}
    for a in arrivals():
        first_arrival.setdefault(a.name[3:-4], a.arrives)
    reported, ordered = [plan.reported for plan in both], [plan.ordered for plan in both]
    truth = Truth(
        reported, [], 0,
        sent={r["id"]: (r["testResult"], r["measurementUnits"]) for m in reported for r in m.results},
        arrived={r["id"]: iso(_newest_arrival(plan, r, first_arrival)) for plan in both for r in plan.reported.results},
    )
    bronze = {
        "bronze_members": bronze_members(ordered),
        "bronze_requisitions": bronze_requisitions(ordered, {plan.requisition: plan.zone.utcoffset(None) // timedelta(minutes=1) for plan in both}),
        "bronze_results": results,
        "bronze_biomarkers": bronze_biomarkers(), "bronze_biomarker_details": bronze_biomarker_details(), "bronze_events": [],
    }
    return Feed(truth, bronze, as_of=last_arrival + timedelta(hours=1))


def write_fixtures(directory: Path = FIXTURES) -> list[Path]:
    """Every delivery as a file under `directory`, replacing the .hl7 files there."""
    directory.mkdir(parents=True, exist_ok=True)
    for old in directory.glob("*.hl7"):
        old.unlink()
    written = []
    for a in arrivals():
        path = directory / a.name
        path.write_bytes(a.data)
        written.append(path)
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="List the five-day ORU^R01 delivery, or write its fixtures from the generator.")
    parser.add_argument("--write", action="store_true", help=f"rewrite {FIXTURES}")
    args = parser.parse_args(argv)
    print("arrives (UTC)     file                          bytes   what it is")
    for a in arrivals():
        print(f"{a.arrives:%Y-%m-%d %H:%M}  {a.name:<28}  {len(a.data):>6}  {a.what}")
    if args.write:
        print(f"wrote {len(write_fixtures())} files to {FIXTURES}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
