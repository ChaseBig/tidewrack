"""The lab integration: it files each ORU^R01 message as `bronze_results` rows and acknowledges it.

    receiver = Receiver(orders)
    receipt = receiver.receive(data, arrived_at)   # receipt.rows land in bronze_results, receipt.ack goes back to the lab

`dataplatform/oru.py` reads the message; this module decides what of it is filed. One OBX becomes
one bronze row. Each row's fields come from:

| bronze column | from | payload field |
|---|---|---|
| message_id | MSH-10 | |
| result_id | the order book: ORC-2/OBR-2, OBX-3 and OBX-4 name one ordered result; a result under a code the order does not list gets an id from those three | `id` |
| added_by_lab | true for a result under a code the order does not list, which the lab added to it | |
| requisition_id | ORC-2 and OBR-2, the placer order number | the requisition's `id` |
| member_id | the PID-3 repetition whose assigning authority is MEMBER_AUTHORITY, who must be the member the order was placed for | the requisition's `patient` |
| biomarker_code, biomarker_name | OBX-3.1 and OBX-3.2, in the lab's own code system (OBX-3.3). For a result the lab added, the name is this integration's catalog's for the code | `biomarkerLabCodes[].externalCode`, `biomarkerName` |
| biomarker_name_as_sent | OBX-3.2 of a result the lab added, kept beside the catalog's name; empty for an ordered result, whose name is the wire's | |
| observation_sub_id | OBX-4, or the order's sub-id for the code's only result when the lab sends none | |
| result_version | numbered here by the result's state machine: partial 0, final 1, the corrections 2 and on in report order | |
| result_status | OBX-11: F final, C corrected, P and I partial | |
| result_text | OBX-5 as the lab wrote it; SN rendered as written (`<0.10`, `1:40`, `3+`); CWE and CE as their text | `testResult` |
| unit | OBX-6: the CE's identifier, or its text when it has none; a power of ten such as `10^3/uL` or `x10^3/uL` whole (`_units` in dataplatform/oru.py) | `measurementUnits` |
| lab_out_of_range | OBX-8: true for any of H, L, HH, LL, >, <, A, AA; else false for N; null for a susceptibility or a trend alone, and when empty | `testResultOutOfRange` |
| reference_range | OBX-7 as the lab wrote it | `questReferenceRange` |
| drawn_at | OBX-14 when the observation carries its own time, else OBR-7 | `dateOfService` |
| drawn_utc_offset_minutes | the UTC offset that time carries; when it carries none, the offset MSH-7 carries, and when MSH-7 carries none either, the sending facility's zone at that moment | |
| lab_reported_at | OBR-22 | |
| ingested_at | the arrival time the transport gives | |
| source | MSH-4, the sending facility | |

Which result an OBX reports is decided by the order book and the catalog:

| OBX-3 and OBX-4 | The integration |
|---|---|
| a code and a sub-id the order lists | the ordered result |
| a code the order lists, with no OBX-4 | the order's only result of the code; AE when the order lists several |
| a code the order lists, under a sub-id it does not | AE naming OBX-4. A mistyped sub-id on a correction would otherwise correct nothing, and the lab would be told it was filed |
| a code the order does not list and the catalog knows, under the catalog's name for it in any case | a result the lab added, a reflex test: filed under an id of its own, with the catalog's name |
| a code the order does not list and the catalog knows, under another name | held for a person as below. The lab may call the test something else, or may have mistyped a code that is another test's, and the second would show a member a result of a test they did not have |
| a code the order does not list and the catalog does not know | nothing is filed for it and the message is accepted; the receipt names it as held for a person, since a mistyped code and a test this integration has never seen look the same |
| a code neither the order nor the catalog knows, after an SPM of an order whose first SPM follows an OBX of the order | the specimen's own observation, such as its condition or volume, where ORU_R01 puts the specimen group: skipped, nothing is filed or held for it, since this integration files results only |
| a code neither the order nor the catalog knows, after any SPM of an order whose first SPM no OBX of the order precedes | held for a person as above, with a reason that says it may be the specimen's own observation or a result this integration does not know: a lab that writes SPM ahead of its results puts every result after one, and writes one ahead of each tube's results, so its later SPMs head results too and a mistyped code after any of them would otherwise be lost while the lab is told AA |

A code the order or the catalog knows is a result wherever an SPM stands, by the rows above.

Every code of HL7 table 0085 has one entry in STATUS_RULES, which says all this integration does
with an observation of that status:

| OBX-11 | The integration |
|---|---|
| F final | files it with its value; it moves the result's state (below) |
| C corrected | files it with its value; it moves the result's state (below) |
| P preliminary | files a partial with the value and the flag withheld: this repo's app shows a result once it is final, and bronze's rule `only_a_partial_has_no_value` holds the integration to that |
| I in process | files a partial; a value under I is refused with AE, since I says there is none yet |
| X, D, W, U, R, S, N, O | files nothing, accepts the message and names the result in the receipt as held for a person, with the reason. The lab's message was right, so it is never answered AE for one of these, and the other results of the message are filed |

A P or an I that arrives after its result's final is filed as one more partial row and changes
nothing a member sees: a result's state only moves forward, and silver shows the highest version.

A delivery with a control id its sender has already had filed, in the same bytes, is acknowledged
AA and filed as a resend: the rows it gave the first time, each at the version its result gives it
now, under the new arrival time, and the observations it held the first time. The same sender and
control id with other bytes is refused with AE. A control id is its sender's (MSH-3 and MSH-4), so
two facilities may use one.

The integration owns each result's state machine and numbers its versions; HL7 v2 carries no version
number. What is on file for a result is the first final filed for it and every correction filed for
it. The final is version 1. The corrections are numbered from 2 by report time (OBR-22): each later
report time is one version more, and two corrections with one report time are one version, since
the lab issued that version once (generator/feed.py and the app's feed consumer read it the same
way). So a result's versions are a function of the set of finals and corrections filed for it and
never of the order they arrived in.

| The lab sends | The integration |
|---|---|
| a final for a result with none on file | files it as version 1 |
| the same final again under another control id | files it as version 1; the first one filed stays the result's final |
| a second final with another reading | refuses the message with AE: a changed value is sent as a correction (OBX-11 C) |
| a correction reported later than every one on file | files it as the next version |
| a correction reported earlier than every one on file with a later report time | files it at the version its report time gives it, and files each later-reported correction again, one version higher, as a new row under its own message id and this delivery's arrival time. No row already filed is changed |
| a second correction with the report time of one on file | files it at that one's version, at any version, the current one or an earlier one. Of the two silver keeps the one whose control id sorts first as text. When their readings differ the acknowledgement is AA with an ERR of severity W, `version_conflict`, naming the message on file, and silver sets the other aside as a `version_conflict`, which turns `quarantine_empty` red for a person to read |
| a correction with no final on file | files it as version 2; the final is version 1 whenever it arrives |

A member is shown the correction with the latest report time. Every earlier one stays in bronze
and in `silver_results_history`, which names the message that superseded it. Silver derives the
same numbers from status and report time, and a contract rule compares the two, which is the
pipeline's check on this module and catches a feed whose numbers were written by anything else.

What the integration remembers is a `Memory`: every delivery it has answered, whatever the answer.
`ProcessMemory` here lives and dies with the process and is what a unit test runs on.
dataplatform/lab_memory.py keeps the same in a warehouse table, which is what every feed in this
repo files through.

dataplatform/faults.py builds wrong integrations as subclasses of `Receiver`. The methods it
replaces are `_decide`, `_member`, `_check_owner`, `_zone`, `_row` and `_text`, each a decision this class
makes; tests/dataplatform/test_lab_receiver.py fails when a subclass there defines a method this
class does not have, so renaming one of these cannot leave a plant that plants nothing.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone, tzinfo
from enum import Enum
from typing import Callable, Mapping, NamedTuple, Optional, Protocol, TypedDict, Union
from zoneinfo import ZoneInfo

from dataplatform.lab_catalog import BY_CODE, FIRST_LAB, SECOND_LAB
from dataplatform.oru import (
    NORMAL_FLAG,
    OBSERVATION_STATUSES,
    OUT_OF_RANGE_FLAGS,
    PROCESSING_IDS,
    Ack,
    Coded,
    Header,
    Location,
    Notice,
    Observation,
    Order,
    OruMessage,
    Parsed,
    Refusal,
    StructuredNumeric,
    Value,
    acknowledgement,
    read_oru,
)
from dataplatform.stamps import iso

# The assigning authority (PID-3.4) of the member ids this integration files results under. The lab's own patient id
# repeats beside it under the lab's authority, and is never a member id.
MEMBER_AUTHORITY = "FH"
# OBX-3.3: the lab's local codes, HL7 table 0396 `L`. A LOINC code may follow as the alternate identifier.
LAB_CODES = "L"


@dataclass(frozen=True)
class Facility:
    """A lab this integration receives from: the bronze `source` its results are filed under, and the zone its clocks keep."""

    source: str
    zone: ZoneInfo  # a time the facility sends with no UTC offset is its local time, and is read in this zone


# MSH-4 to each lab this integration receives from.
FACILITIES: Mapping[str, Facility] = {
    "SYNLAB-A": Facility(FIRST_LAB, ZoneInfo("America/Chicago")),
    "SYNLAB-B": Facility(SECOND_LAB, ZoneInfo("America/Denver")),
}
# The lab's code to this integration's own name for the test, for every test it has a catalog entry for.
CATALOG: Mapping[str, str] = {code: assay.name for code, assay in BY_CODE.items()}
# The sub-id of a code's only result in an order, which is what an OBX that sends no OBX-4 reports.
FIRST_SUB_ID = "1"
# Namespace of the ids given to results the lab added to an order, so one such result has one id however often it is reported.
LAB_ADDED_RESULTS = uuid.UUID("3f0c6a52-8d1e-4b7a-9c35-e2a4d6f8b190")
# How an SN comparator is written in a result text: `=` is the default and adds nothing, `<>` is "not equal to".
COMPARATOR_AS_WRITTEN: Mapping[str, str] = {"=": "", "<>": "NOT EQUAL TO "}
PARTIAL_VERSION = 0
FINAL_VERSION = 1
FIRST_CORRECTION_VERSION = 2
# How often one delivery is decided again because another integration wrote to the memory while this one was deciding.
ATTEMPTS = 3


class Row(TypedDict):
    """One bronze_results record, its keys in the order of dataplatform/contracts/bronze_results.yaml."""

    message_id: str
    result_id: str
    requisition_id: str
    member_id: str
    biomarker_code: str
    biomarker_name: str
    biomarker_name_as_sent: Optional[str]
    observation_sub_id: str
    result_version: int
    result_status: str
    result_text: Optional[str]
    unit: Optional[str]
    lab_out_of_range: Optional[bool]
    reference_range: Optional[str]
    drawn_at: str
    drawn_utc_offset_minutes: int
    lab_reported_at: str
    ingested_at: str
    source: str
    added_by_lab: bool


class FilingReason(Enum):
    """Why the integration will not file a message the reader read. Each carries its acknowledgement and its HL7 table 0357 code."""

    PROCESSING_ID = ("processing_id_not_filed", Ack.REJECTED, "202")
    CONTROL_ID_REUSED = ("control_id_reused", Ack.ERROR, "205")
    UNKNOWN_SENDER = ("unknown_sender", Ack.ERROR, "204")
    NO_MEMBER_ID = ("no_member_id", Ack.ERROR, "204")
    UNKNOWN_ORDER = ("unknown_order", Ack.ERROR, "204")
    NOT_THE_PATIENTS_ORDER = ("not_the_patients_order", Ack.ERROR, "204")
    NOT_THE_LABS_CODE = ("not_the_labs_code", Ack.ERROR, "103")
    SUB_ID_NEEDED = ("sub_id_needed", Ack.ERROR, "101")
    SUB_ID_NOT_ORDERED = ("sub_id_not_ordered", Ack.ERROR, "204")
    RESULT_REPORTED_TWICE = ("result_reported_twice", Ack.ERROR, "205")
    VALUE_IN_PROCESS = ("value_in_process", Ack.ERROR, "102")
    FINAL_WITHOUT_A_VALUE = ("final_without_a_value", Ack.ERROR, "101")
    TIME_OFF_THE_CALENDAR = ("time_off_the_calendar", Ack.ERROR, "102")
    FINAL_CONTRADICTS_THE_FIRST = ("final_contradicts_the_first", Ack.ERROR, "207")

    def __init__(self, slug: str, ack: Ack, hl7_code: str) -> None:
        self.slug = slug
        self.ack = ack
        self.hl7_code = hl7_code


class FilingNotice(Enum):
    """What the integration files and tells the lab a person will read. Each carries AA and its HL7 table 0357 code."""

    VERSION_CONFLICT = ("version_conflict", Ack.ACCEPTED, "207")

    def __init__(self, slug: str, ack: Ack, hl7_code: str) -> None:
        self.slug = slug
        self.ack = ack
        self.hl7_code = hl7_code


@dataclass(frozen=True)
class OrderBook:
    """The orders the partner placed with the lab: who each was placed for, and the results it asks for."""

    members: Mapping[str, str]  # placer order number (the requisition id) to the member the order was placed for
    results: Mapping[tuple[str, str, str], str]  # (placer order number, OBX-3 code, OBX-4 sub-id) to this repo's app's result id

    def sub_ids(self, placer: str, code: str) -> list[str]:
        """The sub-ids under which the order lists results of `code`."""
        return sorted(sub_id for ordered_under, ordered_code, sub_id in self.results if (ordered_under, ordered_code) == (placer, code))


@dataclass(frozen=True)
class _Named:
    """The result an OBX reports: its id, its sub-id in the order, the name it is filed under, and whether the lab added it to the order."""

    result_id: str
    sub_id: str
    name: str
    added_by_lab: bool = False
    name_as_sent: Optional[str] = None  # the wire's name for a result the lab added, which is filed under the catalog's


class Reading(NamedTuple):
    """What one filed row says about its result. Two finals of one result must agree on all of it (READING in dataplatform/pipeline.py)."""

    text: Optional[str]
    unit: Optional[str]
    out_of_range: Optional[bool]
    reference_range: Optional[str]
    drawn_at: str


def reading_of(row: Row) -> Reading:
    return Reading(row["result_text"], row["unit"], row["lab_out_of_range"], row["reference_range"], row["drawn_at"])


@dataclass(frozen=True)
class ResultState:
    """What is on file for one result: the first final filed, and every correction filed, by report time and control id, each at its version."""

    final: Optional[Row] = None
    corrections: tuple[Row, ...] = ()


def report_order(correction: Row) -> tuple[str, str]:
    """The one order the corrections of a result are kept in, whatever order they arrived in: by report time (OBR-22), then by control id."""
    return correction["lab_reported_at"], correction["message_id"]


def versions(corrections: tuple[Row, ...]) -> dict[str, int]:
    """Message id to version for the corrections of one result: 2 for the earliest report time among them, and one more for each later one."""
    report_times = sorted({correction["lab_reported_at"] for correction in corrections})
    return {correction["message_id"]: FIRST_CORRECTION_VERSION + report_times.index(correction["lab_reported_at"]) for correction in corrections}


def on_file(state: ResultState, row: Row) -> ResultState:
    """`state` once `row` is filed. A partial moves nothing, the first final is kept, and a correction takes its place in report order.

    A correction filed again under its message id replaces the row on file, which is how a
    renumbered correction's new version is taken up.
    """
    if row["result_status"] == "final":
        return replace(state, final=state.final or row)
    if row["result_status"] != "corrected":
        return state
    others = [filed for filed in state.corrections if filed["message_id"] != row["message_id"]]
    return replace(state, corrections=tuple(sorted([*others, row], key=report_order)))


@dataclass(frozen=True)
class Numbered:
    """A report that is filed: its own row at its version, then each correction on file that it moved up, restated at its new version."""

    rows: tuple[Row, ...]
    disagrees_with: Optional[Row] = None  # a correction on file with the same report time and another reading


@dataclass(frozen=True)
class Contradicts:
    """A report that gives another reading than the row on file it would have to stand beside."""

    reason: FilingReason
    on_file: Row


Step = Union[Numbered, Contradicts]


def final_reported(state: ResultState, row: Row) -> Step:
    """A final is version 1 and one result has one: the same reading again is filed beside the first, another reading contradicts it."""
    if state.final is not None and reading_of(state.final) != reading_of(row):
        return Contradicts(FilingReason.FINAL_CONTRADICTS_THE_FIRST, state.final)
    return Numbered((row,))


def correction_reported(state: ResultState, row: Row) -> Step:
    """Every correction is kept and numbered from 2 by report time, whenever each arrives.

    One with a report time earlier than corrections already on file, and equal to none of theirs,
    moves each of those up by one. A moved correction is restated: the row it was filed as, at its
    new version, under the arrival time of the report that moved it.
    """
    now = versions(on_file(state, row).corrections)
    others = [correction for correction in state.corrections if correction["message_id"] != row["message_id"]]
    moved = [
        correction | {"result_version": now[correction["message_id"]], "ingested_at": row["ingested_at"]}
        for correction in others if correction["result_version"] != now[correction["message_id"]]
    ]
    disagrees_with = next(
        (correction for correction in others if correction["lab_reported_at"] == row["lab_reported_at"] and reading_of(correction) != reading_of(row)), None)
    return Numbered((row | {"result_version": now[row["message_id"]]}, *moved), disagrees_with)


class Disposition(Enum):
    """What the integration does with an observation of one OBX-11 status."""

    FILE_WITH_VALUE = "file with its value"
    FILE_WITHOUT_VALUE = "file as a partial, value withheld"
    HOLD = "accept the message, file nothing, name the result for a person"


@dataclass(frozen=True)
class StatusRule:
    """All the integration does with one OBX-11 status."""

    disposition: Disposition
    bronze_status: str = ""  # empty for a status that files no row
    version: int = PARTIAL_VERSION  # the version a row is filed at before the result's state numbers it
    step: Optional[Callable[[ResultState, Row], Step]] = None  # nothing for a status that does not move the result's state
    may_carry_a_value: bool = True  # false for a status that says no value exists yet, under which a value is a contradiction
    why_held: str = ""


def _held(why: str) -> StatusRule:
    return StatusRule(Disposition.HOLD, why_held=why)


# Every code of HL7 table 0085, once. A status this integration files no row for is held and never refused: the lab's message was right.
STATUS_RULES: Mapping[str, StatusRule] = {
    "F": StatusRule(Disposition.FILE_WITH_VALUE, "final", FINAL_VERSION, final_reported),
    "C": StatusRule(Disposition.FILE_WITH_VALUE, "corrected", FIRST_CORRECTION_VERSION, correction_reported),
    "P": StatusRule(Disposition.FILE_WITHOUT_VALUE, "partial"),
    "I": StatusRule(Disposition.FILE_WITHOUT_VALUE, "partial", may_carry_a_value=False),
    "X": _held("the lab cannot obtain this result; nothing is filed, and a person cancels or redraws it"),
    "D": _held("the lab deletes an observation sent before; bronze only gains rows and silver retracts nothing, so a person removes it"),
    "W": _held("the lab marks an observation sent before as wrong; bronze only gains rows, so a person retracts it"),
    "U": _held("the lab makes a preliminary final without resending its value, which was never filed; a person asks the lab for the final"),
    "R": _held("the result is entered and not verified; only verified results are filed"),
    "S": _held("a partial result; a result still in progress is filed from P or I"),
    "N": _held("the observation was not asked for; there is nothing to file"),
    "O": _held("an order detail with no result; there is nothing to file"),
}
if set(STATUS_RULES) != OBSERVATION_STATUSES:
    raise RuntimeError(f"STATUS_RULES must hold every code of HL7 table 0085 once; it differs by {sorted(set(STATUS_RULES) ^ OBSERVATION_STATUSES)}")


@dataclass(frozen=True)
class Held:
    """An observation the lab reported and nothing was filed for: which result, and why."""

    result_id: str
    reason: str


@dataclass(frozen=True)
class Sender:
    """Who sent a message: MSH-3 and MSH-4. A message control id is unique to its sender and to no one else."""

    application: str
    facility: str


class Disposal(Enum):
    """What became of one delivery."""

    FILED = "filed"
    RESENT = "resend"
    REFUSED = "refused"


@dataclass(frozen=True)
class Receipt:
    """One delivery as the integration answered it, which is also all the integration keeps of it."""

    outcome: Ack
    ack: bytes
    rows: tuple[Row, ...] = ()
    held: tuple[Held, ...] = ()
    refusal: Optional[Refusal] = None
    resend: bool = False
    notices: tuple[Notice, ...] = ()
    sender: Sender = Sender("", "")  # as far as the bytes let MSH-3 and MSH-4 be read
    control_id: str = ""  # MSH-10, as far as the bytes let it be read
    digest: str = ""
    received_at: str = ""
    message: bytes = b""

    @property
    def disposal(self) -> Disposal:
        if self.refusal is not None:
            return Disposal.REFUSED
        return Disposal.RESENT if self.resend else Disposal.FILED


class MemoryMoved(Exception):
    """Another integration has written to the memory since this one last read it, so what this one decided may be stale."""


class Memory(Protocol):
    """What the integration remembers between messages: every delivery it answered, and from those, what is on file."""

    def applied(self, sender: Sender, control_id: str) -> Optional[Receipt]:
        """The receipt of the delivery that was filed under this sender's control id, or nothing."""

    def result(self, result_id: str) -> ResultState: ...

    def land(self, receipt: Receipt) -> None:
        """Keep one answered delivery whole or not at all. Raises MemoryMoved when the memory holds deliveries this one has not read."""

    def refresh(self) -> None:
        """Read every delivery another integration has landed since this memory last read."""


class ProcessMemory:
    """A `Memory` that lives and dies with the process: the double the unit tests run on.

    `landed` is every delivery answered, in order. `messages` and `results` are what follows from
    the filed ones, and only `absorb` changes them.
    """

    def __init__(self) -> None:
        self.landed: list[Receipt] = []
        self.messages: dict[tuple[Sender, str], Receipt] = {}
        self.results: dict[str, ResultState] = {}

    def applied(self, sender: Sender, control_id: str) -> Optional[Receipt]:
        return self.messages.get((sender, control_id))

    def result(self, result_id: str) -> ResultState:
        return self.results.get(result_id, ResultState())

    def land(self, receipt: Receipt) -> None:
        self.absorb(receipt)

    def refresh(self) -> None:
        """Nothing to read: no other integration can write to a memory inside this process."""

    def absorb(self, receipt: Receipt) -> None:
        """Take one landed delivery into what is on file: a filed one is its sender's control id applied, and its rows move their results."""
        self.landed.append(receipt)
        if receipt.disposal is not Disposal.FILED:
            return
        self.messages[(receipt.sender, receipt.control_id)] = receipt
        for row in receipt.rows:
            self.results[row["result_id"]] = on_file(self.result(row["result_id"]), row)


class _NotFiled(Exception):
    """Carries a refusal up from where the integration finds it to `_decide`, which answers with it. Never leaves this module."""

    def __init__(self, reason: FilingReason, detail: str, location: Location) -> None:
        super().__init__(detail)
        self.refusal = Refusal(reason, detail, location)


def digest_of(data: bytes) -> str:
    """What tells a resend of a message from other content under its control id, and names the acknowledgement of these bytes."""
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class _Shared:
    """What every row of one message has in common."""

    message_id: str
    member_id: str
    source: str
    zone: tzinfo  # where a time the message gives with no UTC offset is read
    ingested_at: str


@dataclass(frozen=True)
class _Times:
    """When one observation was drawn and when the lab reported it, each placed in its offset."""

    drawn: datetime
    reported: datetime


@dataclass
class _Filed:
    """What one message gives, kept apart from the memory until the whole message is accepted and answered."""

    rows: list[Row] = field(default_factory=list)
    held: list[Held] = field(default_factory=list)
    notices: list[Notice] = field(default_factory=list)
    named: set[str] = field(default_factory=set)  # the result ids the message has reported so far


def _utc_offset_minutes(placed: datetime) -> int:
    """How far the local time of `placed`, an aware time, is from UTC, so the calendar date where the blood was drawn can be read back from bronze."""
    return (placed.utcoffset() or timedelta(0)) // timedelta(minutes=1)


def _out_of_range(flags: tuple[str, ...]) -> Optional[bool]:
    """OBX-8 as the payload's boolean.

    Any flag that places the result outside the reference range, its panic limits or the instrument's
    scale is out of range. Failing that, N is in range. A susceptibility or a trend alone says
    nothing about the range, and neither does no flag: no call.
    """
    if any(flag in OUT_OF_RANGE_FLAGS for flag in flags):
        return True
    return False if NORMAL_FLAG in flags else None


def _placed(when: datetime, zone: tzinfo, field: str, location: Location) -> datetime:
    """`when` in its own offset when the lab wrote one, else in `zone`.

    In a facility's zone, a local time a daylight-saving change repeats is read as its first
    occurrence, and one the change skips as if the clock had not moved, which is how `zoneinfo`
    reads both.
    """
    placed = when if when.tzinfo else when.replace(tzinfo=zone)
    try:
        placed.astimezone(timezone.utc)
    except OverflowError as beyond:
        raise _NotFiled(FilingReason.TIME_OFF_THE_CALENDAR, f"{field} {when:%Y-%m-%d %H:%M} leaves the calendar once it is read in UTC", location) from beyond
    return placed


def _times(order: Order, obs: Observation, zone: tzinfo) -> _Times:
    reported = _placed(order.reported_at, zone, "OBR-22", Location("OBR", order.sequence, 22))
    if obs.observed_at is not None:
        return _Times(_placed(obs.observed_at, zone, "OBX-14", Location("OBX", obs.sequence, 14)), reported)
    return _Times(_placed(order.observed_at, zone, "OBR-7", Location("OBR", order.sequence, 7)), reported)


def _check_value(obs: Observation, rule: StatusRule) -> None:
    """A status that says no value exists yet carries none, and a final or a correction carries one."""
    if not rule.may_carry_a_value and obs.value is not None:
        raise _NotFiled(
            FilingReason.VALUE_IN_PROCESS, f"OBX-11 is {obs.status}, a result with no value yet, and OBX-5 holds a value", Location("OBX", obs.sequence, 5))
    if rule.disposition is Disposition.FILE_WITH_VALUE and obs.value is None:
        raise _NotFiled(
            FilingReason.FINAL_WITHOUT_A_VALUE, f"OBX-11 is {obs.status} and OBX-5 is empty; a {rule.bronze_status} result is filed with its value",
            Location("OBX", obs.sequence, 5))


def _unknown_code(order: Order, obs: Observation) -> str:
    """Why an OBX-3 that neither the order nor the catalog knows is held for a person, and what the person decides."""
    unknown = f"OBX-3 {obs.code} ({obs.name}) is not on order {order.placer} and not in this integration's catalog; nothing is filed for it"
    if obs.in_specimen_group:  # after the results, `_describes_the_specimen` has skipped it already
        return (f"{unknown}. It follows an SPM, and no OBX of the order precedes the order's first SPM, so it may be the specimen's own "
                "observation or a result this integration does not know, and a person decides which")
    return f"{unknown}, and a person decides whether it is a new test or a mistyped code"


def _named_otherwise(order: Order, obs: Observation, known_as: str) -> str:
    """Why an OBX-3 whose code is the catalog's and whose name is not is held for a person, and what the person decides."""
    return (f"OBX-3 {obs.code} ({obs.name}) is not on order {order.placer}, and this integration's catalog has {obs.code} as {known_as}; nothing is "
            "filed for it, and a person decides whether the lab names that test otherwise or mistyped the code")


def _version_conflict(obs: Observation, row: Row, on_file: Row) -> Notice:
    """What the lab is told of a correction filed beside another one it reported at the same time with another reading."""
    return Notice(
        FilingNotice.VERSION_CONFLICT,
        f"result {obs.code} sub-id {row['observation_sub_id']} has a correction reported at {row['lab_reported_at']} on file from message "
        f"{on_file['message_id']} with another reading; both are filed at version {row['result_version']}, the one whose control id sorts first as text stands for it, "
        "and the other is set aside as a version conflict", Location("OBX", obs.sequence, 5))


def _at_its_version_now(row: Row, state: ResultState, ingested_at: str) -> Row:
    """A row filed before as it is filed again by a resend: a correction at the version its result gives it now, under the new arrival time."""
    now = next((filed["result_version"] for filed in state.corrections if filed["message_id"] == row["message_id"]), row["result_version"])
    return row | {"result_version": now if row["result_status"] == "corrected" else row["result_version"], "ingested_at": ingested_at}


@dataclass
class Receiver:
    """Files messages in the order they arrive, over the memory of every delivery answered and of what is on file for each result."""

    orders: OrderBook
    processing_id: str = "P"  # the one MSH-11 this interface files; a message with another is rejected
    memory: Memory = field(default_factory=ProcessMemory)
    catalog: Mapping[str, str] = field(default_factory=lambda: CATALOG)  # the lab's code to this integration's name for each test it knows
    facilities: Mapping[str, Facility] = field(default_factory=lambda: FACILITIES)  # MSH-4 to each lab this interface receives from

    def __post_init__(self) -> None:
        if self.processing_id not in PROCESSING_IDS:
            raise ValueError(f"processing_id must be one of {', '.join(PROCESSING_IDS)} (HL7 table 0103); got {self.processing_id!r}")

    def receive(self, data: bytes, arrived_at: datetime) -> Receipt:
        """File one delivered message, keep the delivery and answer it.

        Nothing in `data` makes this raise: every refusal is in the receipt and its ACK. The
        receipt is returned only once the memory has kept it, so a memory that cannot be written
        raises, no acknowledgement leaves, and the lab sends the message again. MemoryMoved leaves
        this only when other integrations wrote to the memory during every one of ATTEMPTS decisions.
        """
        return self._kept(lambda: self._decide(data, arrived_at))

    def keep_refused(self, receipt: Receipt) -> Receipt:
        """Keep a delivery that was refused before any message of it reached this integration, such as a batch file whose envelope
        is broken, so the memory holds every delivery answered. Raises as `receive` does when the memory cannot keep it."""
        return self._kept(lambda: receipt)

    def _kept(self, decide: Callable[[], Receipt]) -> Receipt:
        """The receipt `decide` gives once the memory has kept it, decided again from a refreshed memory while another integration moves it."""
        moved: Optional[MemoryMoved] = None
        for _ in range(ATTEMPTS):
            receipt = decide()
            try:
                self.memory.land(receipt)
            except MemoryMoved as stale:
                moved = stale
                self.memory.refresh()
            else:
                return receipt
        raise MemoryMoved(f"the memory moved under each of {ATTEMPTS} decisions on this delivery") from moved

    def _decide(self, data: bytes, arrived_at: datetime) -> Receipt:
        """What the integration makes of one delivery, from the memory as it stands. Changes nothing."""
        read, digest = read_oru(data), digest_of(data)
        header = read.header

        def answered(
                refusal: Optional[Refusal], rows: tuple[Row, ...] = (), held: tuple[Held, ...] = (), resend: bool = False, notices: tuple[Notice, ...] = ()
        ) -> Receipt:
            ack = acknowledgement(header, digest, refusal, arrived_at, self.processing_id, notices)
            return Receipt(
                refusal.reason.ack if refusal else Ack.ACCEPTED, ack, rows, held, refusal, resend, notices, _sender(header), header.control_id, digest,
                iso(arrived_at), data)

        if not isinstance(read, Parsed):
            return answered(read.refusal)
        message = read.message
        try:
            self._check_processing_id(message.processing_id)
            earlier = self.memory.applied(_sender(header), message.control_id)
            if earlier is not None:
                return answered(None, self._resent(earlier, digest, iso(arrived_at)), earlier.held, resend=True, notices=earlier.notices)
            filed = self._file(message, arrived_at)
        except _NotFiled as not_filed:
            return answered(not_filed.refusal)
        return answered(None, tuple(filed.rows), tuple(filed.held), notices=tuple(filed.notices))

    def _check_processing_id(self, sent: str) -> None:
        """An interface files one processing id: a training or debugging message must never stand beside production results."""
        if sent != self.processing_id:
            raise _NotFiled(
                FilingReason.PROCESSING_ID,
                f"MSH-11 is {sent} ({PROCESSING_IDS[sent]}); this interface is configured for {self.processing_id} "
                f"({PROCESSING_IDS[self.processing_id]}) and files nothing else", Location("MSH", 1, 11))

    def _resent(self, earlier: Receipt, digest: str, ingested_at: str) -> tuple[Row, ...]:
        """The rows a message gave of its own the first time, as they stand now; a refusal when the bytes are not the first's."""
        if earlier.digest != digest:
            raise _NotFiled(
                FilingReason.CONTROL_ID_REUSED, f"MSH-10 {earlier.control_id} was filed before for this sender with other content", Location("MSH", 1, 10))
        own = [row for row in earlier.rows if row["message_id"] == earlier.control_id]
        return tuple(_at_its_version_now(row, self.memory.result(row["result_id"]), ingested_at) for row in own)

    def _file(self, message: OruMessage, arrived_at: datetime) -> _Filed:
        """Everything the message gives. Changes nothing of the receiver's, so a refusal files nothing."""
        facility = self._facility(message)
        shared = _Shared(message.control_id, self._member(message), facility.source, self._zone(message, facility), iso(arrived_at))
        filed = _Filed()
        for order in message.orders:
            self._check_owner(order, shared.member_id)
            for obs in order.observations:
                self._file_observation(shared, order, obs, filed)
        return filed

    def _facility(self, message: OruMessage) -> Facility:
        facility = self.facilities.get(message.sending_facility)
        if facility is None:
            raise _NotFiled(FilingReason.UNKNOWN_SENDER, f"MSH-4 {message.sending_facility!r} is not a lab this integration receives from", Location("MSH", 1, 4))
        return facility

    def _zone(self, message: OruMessage, facility: Facility) -> tzinfo:
        """Where a time the message gives with no UTC offset is read: the offset MSH-7 carries, else the facility's zone.

        MSH-7's time zone is the default for every time in its message. That is the standard's
        rule as remembered: no copy of the v2.5.1 text was on the machine this was written on. A
        message whose MSH-7 carries no offset says nothing, and the facility's configured zone is
        what is left.
        """
        return message.sent_at.tzinfo or facility.zone

    def _member(self, message: OruMessage) -> str:
        """The one PID-3 identifier issued under MEMBER_AUTHORITY, whatever its position among the repetitions."""
        members = sorted({i.id for i in message.patient_ids if i.authority == MEMBER_AUTHORITY and i.id})
        if len(members) != 1:
            found = ", ".join(members) or "none"
            raise _NotFiled(FilingReason.NO_MEMBER_ID, f"PID-3 must hold exactly one identifier issued by {MEMBER_AUTHORITY}; it holds {found}", Location("PID", 1, 3))
        return members[0]

    def _check_owner(self, order: Order, member_id: str) -> None:
        """The order must be one the partner placed, and placed for the member PID-3 names."""
        owner = self.orders.members.get(order.placer)
        if owner is None:
            raise _NotFiled(FilingReason.UNKNOWN_ORDER, f"placer order number {order.placer!r} is not an order this partner placed", Location("OBR", order.sequence, 2))
        if owner != member_id:
            # The refusal does not name the member the order was placed for: an acknowledgement must not carry one member's id to
            # whoever sent a message about another.
            raise _NotFiled(
                FilingReason.NOT_THE_PATIENTS_ORDER, f"order {order.placer} was not placed for member {member_id}, whom PID-3 names; nothing is filed",
                Location("OBR", order.sequence, 2))

    def _file_observation(self, shared: _Shared, order: Order, obs: Observation, filed: _Filed) -> None:
        if self._describes_the_specimen(order, obs):
            return
        named = self._named_once(order, obs, filed)
        if isinstance(named, Held):
            filed.held.append(named)
            return
        rule = STATUS_RULES[obs.status]  # total: the reader refuses a status outside table 0085, and STATUS_RULES holds every code of it
        if rule.disposition is Disposition.HOLD:
            filed.held.append(Held(named.result_id, f"OBX-11 {obs.status}: {rule.why_held}"))
            return
        _check_value(obs, rule)
        row = self._row(shared, order, obs, named, rule)
        if rule.step is None:
            filed.rows.append(row)
            return
        step = rule.step(self.memory.result(named.result_id), row)
        if isinstance(step, Contradicts):
            raise _NotFiled(
                step.reason,
                f"result {obs.code} sub-id {row['observation_sub_id']} was reported final in message {step.on_file['message_id']} with another reading; "
                "a changed value is sent as a correction (OBX-11 C)", Location("OBX", obs.sequence, 5))
        filed.rows.extend(step.rows)
        if step.disagrees_with is not None:
            filed.notices.append(_version_conflict(obs, step.rows[0], step.disagrees_with))

    def _describes_the_specimen(self, order: Order, obs: Observation) -> bool:
        """An OBX whose code neither the order nor the catalog knows, in a specimen group whose first SPM follows a result: the specimen's own, which is skipped.

        That is where ORU_R01 puts the specimen's condition, volume or handling, and none is a test to
        hold for a person. A lab that writes SPM ahead of its results puts every result after one,
        and a second SPM ahead of a second tube's results, so an unknown code anywhere in an order
        whose first SPM no OBX precedes may be a mistyped result and is held (`_named`).
        """
        return obs.in_specimen_group_after_results and not self.orders.sub_ids(order.placer, obs.code) and obs.code not in self.catalog

    def _named_once(self, order: Order, obs: Observation, filed: _Filed) -> Union[_Named, Held]:
        """The result the OBX reports, or why it is held for a person; either way one the message has not reported before."""
        sub_id = obs.sub_id or self._only_sub_id(order, obs)
        named = self._named(order, obs, sub_id)
        if named.result_id in filed.named:
            raise _NotFiled(
                FilingReason.RESULT_REPORTED_TWICE,
                f"order {order.placer} reports result {obs.code} sub-id {sub_id} more than once; one message says one thing about a result",
                Location("OBX", obs.sequence, 3))
        filed.named.add(named.result_id)
        return named

    def _named(self, order: Order, obs: Observation, sub_id: str) -> Union[_Named, Held]:
        """Which result the OBX reports under `sub_id`, by the table in the module docstring."""
        if obs.coding_system != LAB_CODES:
            raise _NotFiled(
                FilingReason.NOT_THE_LABS_CODE, f"OBX-3 {obs.code} is coded in {obs.coding_system!r}; results are filed by the lab's own codes ({LAB_CODES})",
                Location("OBX", obs.sequence, 3))
        ordered = self.orders.results.get((order.placer, obs.code, sub_id))
        if ordered is not None:
            return _Named(ordered, sub_id, obs.name)
        listed = self.orders.sub_ids(order.placer, obs.code)
        if listed:
            raise _NotFiled(
                FilingReason.SUB_ID_NOT_ORDERED,
                f"OBX-4 is {sub_id!r} and order {order.placer} lists results of {obs.code} under sub-id(s) {', '.join(listed)} only; "
                "a result is reported under the sub-id the order has for it", Location("OBX", obs.sequence, 4))
        added = str(uuid.uuid5(LAB_ADDED_RESULTS, f"{order.placer}:{obs.code}:{sub_id}"))
        known_as = self.catalog.get(obs.code)
        if known_as is None:
            return Held(added, _unknown_code(order, obs))
        if obs.name.lower() != known_as.lower():
            return Held(added, _named_otherwise(order, obs, known_as))
        return _Named(added, sub_id, known_as, added_by_lab=True, name_as_sent=obs.name)

    def _only_sub_id(self, order: Order, obs: Observation) -> str:
        """The sub-id of an OBX that sends none: that of the order's only result of the code, or the first for a code the order does not list."""
        listed = self.orders.sub_ids(order.placer, obs.code)
        if len(listed) > 1:
            raise _NotFiled(
                FilingReason.SUB_ID_NEEDED,
                f"OBX-4 is empty and order {order.placer} lists {len(listed)} results of {obs.code} (sub-ids {', '.join(listed)}); OBX-4 says which this is",
                Location("OBX", obs.sequence, 4))
        return listed[0] if listed else FIRST_SUB_ID

    def _text(self, value: Optional[Value]) -> Optional[str]:
        """OBX-5 as the one text bronze holds: an SN as the lab wrote it (`<^0.10` is `<0.10`, `^1^:^40` is `1:40`, `^3^+` is `3+`), a coded answer as its words."""
        if isinstance(value, StructuredNumeric):
            return f"{COMPARATOR_AS_WRITTEN.get(value.comparator, value.comparator)}{value.first}{value.separator}{value.second}"
        if isinstance(value, Coded):
            return value.text
        return value

    def _row(self, shared: _Shared, order: Order, obs: Observation, named: _Named, rule: StatusRule) -> Row:
        """One bronze_results record, at the version its status alone gives it."""
        times = _times(order, obs, shared.zone)
        keeps_value = rule.disposition is Disposition.FILE_WITH_VALUE
        return {
            "message_id": shared.message_id,
            "result_id": named.result_id,
            "requisition_id": order.placer,
            "member_id": shared.member_id,
            "biomarker_code": obs.code,
            "biomarker_name": named.name,
            "biomarker_name_as_sent": named.name_as_sent,
            "observation_sub_id": named.sub_id,
            "result_version": rule.version,
            "result_status": rule.bronze_status,
            "result_text": self._text(obs.value) if keeps_value else None,
            "unit": obs.units,
            "lab_out_of_range": _out_of_range(obs.abnormal_flags) if keeps_value else None,
            "reference_range": obs.reference_range,
            "drawn_at": iso(times.drawn),
            "drawn_utc_offset_minutes": _utc_offset_minutes(times.drawn),
            "lab_reported_at": iso(times.reported),
            "ingested_at": shared.ingested_at,
            "source": shared.source,
            "added_by_lab": named.added_by_lab,
        }


def _sender(header: Header) -> Sender:
    return Sender(header.sending_application, header.sending_facility)
