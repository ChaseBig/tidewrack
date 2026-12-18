"""Planted data faults. Each one is a bug a data platform ships or receives in practice; a check must catch it.

tests/dataplatform/test_data_faults.py plants each one and requires the checks it lists, and no
others, to go red. Nothing outside tests, `python -m dataplatform.fault_demo` and the `--fault`
demo options turns a fault on.

CODE_FAULTS are bugs in what the platform runs. One in the pipeline's SQL is a text replacement,
listed in SQL_PLANTS and applied by `planted` to a copy of the statements, so the statements in
dataplatform/pipeline.py carry no test switch. A replacement whose target text is no longer in
the statement raises, so editing the SQL cannot turn a plant into a no-op. The three that are not
SQL are data here as well, so no module outside this one names a fault: RESULT_PLANTS edits the
delivered result records before anything reads them, REGISTRY_PLANTS edits the event schemas as
they load, and TRACKER_SETTINGS gives the tracking client the setting a fault ships it with.

READER_FAULTS are bugs in the lab integration that reads each ORU^R01 message and files it as bronze
rows (dataplatform/lab_receiver.py). Each is a wrong integration built here, in READER_PLANTS: a
subclass of the right one with one of its decisions replaced, or the right one over a memory that
forgets, so dataplatform/lab_receiver.py carries no switch for them; its docstring names the
methods replaced here. What they move is bronze rows, each valid alone (a correction filed as a
final is a well-formed final), so like a fault in the feed they are caught from silver on, and the
promotion matrix, which judges the pipeline's own code, does not take them.

FEED_FAULTS (dataplatform/feed_faults.py) are faults in what arrives while the code is right.
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, Callable, Iterable, Optional

from dataplatform.feed_faults import FEED_FAULTS
from dataplatform.lab_receiver import (
    FINAL_VERSION,
    STATUS_RULES,
    Facility,
    Memory,
    OrderBook,
    Receipt,
    Receiver,
    ResultState,
    Row,
    Sender,
    StatusRule,
    _Named,
    _Shared,
)
from dataplatform.oru import Coded, Observation, Order, OruMessage, StructuredNumeric, Value
from dataplatform.stamps import STAMP

CODE_FAULTS: dict[str, str] = {
    "silver_no_dedup": "Silver keeps every version of a result it was sent, so a corrected result counts twice.",
    "silver_last_arrival_wins": "Silver keeps the delivery that arrived last, so an older version delivered late replaces the newer one.",
    "censored_cast_to_bound": "Silver gives a censored result its bound as the value, so <5 reads as 5 to anyone who averages the column.",
    "unit_factor_wrong": "Silver converts glucose from mmol/L with 18.016 where the feed used 18, which moves the mean a little.",
    "join_fans_out": "The member summary joins results to requisitions on member, so a member with three draws counts each result three times.",
    "phi_leak_gold": "The member summary reads the identity vault and carries the member's raw email address.",
    "event_breaking_change": "booking_completed 1.1 retypes slot_start from string to integer under the same major version.",
    "stale_feed": "The lab feed stops; every result arrived three days earlier, or when the lab reported it, so none in the day before the build.",
    "tracker_skips_validation": "The tracking client writes events without checking them, so malformed events land in bronze.",
    "number_read_as_float": "Silver reads each result's number as a 32-bit float, so 100.98 is stored as 100.980003.",
}
READER_FAULTS: dict[str, str] = {
    "hl7_correction_read_as_final": "The integration files OBX-11 C as F, so a correction is a second final with another value.",
    "hl7_preliminary_filed_as_final": "The integration files OBX-11 P as F with its value, so a preliminary is shown as the result and the real final is refused as contradicting it.",
    "hl7_censored_comparator_dropped": "The integration renders an SN without its comparator, so <^0.2 is filed as 0.2.",
    "hl7_first_patient_id_taken": "The integration takes the first PID-3 repetition, the lab's own patient id, as the member id, and checks it against no order.",
    "hl7_control_ids_forgotten": "The integration keeps no MSH-10 it has applied, so a control id the lab reuses for other content is filed beside the first.",
    "hl7_draw_time_from_report_time": "The integration files OBR-22, when the lab reported, as the draw time, so a draw moves to the day the results came back.",
    "hl7_coded_answer_filed_as_code": "The integration files a CWE answer by its code, so a member is shown NEG where the lab wrote NEGATIVE.",
    "hl7_numeric_separator_dropped": "The integration renders an SN without its separator, so a titre of 1:40 is filed as 140 and 3+ as 3.",
    "hl7_last_flag_taken": "The integration reads the last OBX-8 repetition alone, so a result flagged H with its trend beside it (H~U) is filed with no call.",
    "hl7_added_result_filed_as_ordered": "The integration files a result the lab added to an order as one the partner ordered, so the order holds more results than it asked for.",
    "hl7_facility_zone_ignored": "The integration reads a time the lab wrote with no UTC offset as UTC, so a facility that writes local time has every draw hours early.",
    "hl7_results_after_specimen_dropped": "The integration takes every OBX after an SPM for the specimen's, so a lab that writes SPM first is answered AA and none of its results is filed.",
}
DATA_FAULTS: dict[str, str] = {**CODE_FAULTS, **READER_FAULTS, **{name: fault.what for name, fault in FEED_FAULTS.items()}}


@dataclass(frozen=True)
class Plant:
    """Replace `old` with `new` in the statement that builds `table`. `old` must occur exactly once."""

    table: str
    old: str
    new: str


NEWEST_VERSION_FIRST = "ORDER BY lab_version DESC NULLS LAST, lab_reported_at, message_id"
LAST_ARRIVAL_FIRST = "ORDER BY ingested_at DESC, message_id"
SQL_PLANTS: dict[str, tuple[Plant, ...]] = {
    "silver_no_dedup": (Plant("silver_results", "WHERE standing = 1", ""),),
    "silver_last_arrival_wins": (Plant("result_messages", NEWEST_VERSION_FIRST, LAST_ARRIVAL_FIRST),),
    "censored_cast_to_bound": (Plant("silver_results", "CASE WHEN result_kind = 'numeric' THEN amount END AS value", "CASE WHEN result_kind NOT IN ('pending', 'qualitative') THEN amount END AS value"),),
    "unit_factor_wrong": (Plant("silver_results", "THEN si_factor ELSE 1 END, 6) AS amount", "THEN CASE WHEN biomarker = 'glucose' THEN 18.016 ELSE si_factor END ELSE 1 END, 6) AS amount"),),
    "join_fans_out": (Plant("gold_member_summary", "ON r.requisition_id = q.requisition_id", "ON r.member_key = q.member_key"),),
    "number_read_as_float": (Plant("silver_results", "AS DOUBLE) * CASE WHEN unit = si_unit", "AS FLOAT) * CASE WHEN unit = si_unit"),),
    "phi_leak_gold": (
        Plant("gold_member_summary", "m.sex,", "m.sex, v.email,"),
        Plant("gold_member_summary", "FROM silver_members m", "FROM silver_members m JOIN vault_member_identity v ON v.member_key = m.member_key"),
    ),
}


Records = list[dict[str, Any]]
Schemas = dict[str, dict[str, dict[str, Any]]]  # event to version to JSON Schema


def _feed_stops_three_days_early(results: Records) -> None:
    """Every result arrived 72 hours earlier than it did, but never before the lab reported it, so none arrived in the day before the build."""
    for row in results:
        arrived = datetime.strptime(row["ingested_at"], STAMP) - timedelta(hours=72)
        row["ingested_at"] = max(arrived.strftime(STAMP), row["lab_reported_at"])


def _slot_start_retyped(schemas: Schemas) -> None:
    """booking_completed 1.1 is 1.0 with slot_start an integer: a breaking change under the same major."""
    broken = copy.deepcopy(schemas["booking_completed"]["1.0"])
    broken["properties"]["slot_start"] = {"type": "integer"}
    schemas["booking_completed"]["1.1"] = broken


class _ForgetsControlIds:
    """A memory that keeps what is on file for each result and no control id, as a cache of them does when each delivery reaches a fresh worker."""

    def __init__(self, kept: Memory) -> None:
        self.kept = kept

    def applied(self, sender: Sender, control_id: str) -> Optional[Receipt]:
        return None

    def result(self, result_id: str) -> ResultState:
        return self.kept.result(result_id)

    def land(self, receipt: Receipt) -> None:
        self.kept.land(receipt)

    def refresh(self) -> None:
        self.kept.refresh()


class _DropsTheComparator(Receiver):
    def _text(self, value: Optional[Value]) -> Optional[str]:
        if isinstance(value, StructuredNumeric):
            return f"{value.first}{value.separator}{value.second}"
        return super()._text(value)


class _DropsTheSeparator(Receiver):
    def _text(self, value: Optional[Value]) -> Optional[str]:
        if isinstance(value, StructuredNumeric):
            return f"{value.comparator}{value.first}{value.second}"
        return super()._text(value)


class _FilesTheCode(Receiver):
    def _text(self, value: Optional[Value]) -> Optional[str]:
        return value.code if isinstance(value, Coded) else super()._text(value)


class _DrawnWhenReported(Receiver):
    """Every row it gives, a resend's too, carries the report time where the draw time belongs."""

    def _decide(self, data: bytes, arrived_at: datetime) -> Receipt:
        receipt = super()._decide(data, arrived_at)
        return replace(receipt, rows=tuple(row | {"drawn_at": row["lab_reported_at"]} for row in receipt.rows))


class _FilesCorrectionsAsFinals(Receiver):
    """Every correction it gives is filed as a final: version 1, beside the final it corrects."""

    def _decide(self, data: bytes, arrived_at: datetime) -> Receipt:
        receipt = super()._decide(data, arrived_at)
        return replace(receipt, rows=tuple(
            row | {"result_status": "final", "result_version": FINAL_VERSION} if row["result_status"] == "corrected" else row for row in receipt.rows))


class _FilesPreliminariesAsFinals(Receiver):
    """A preliminary (OBX-11 P) is filed as a final with the value and the flag it carries."""

    def _row(self, shared: _Shared, order: Order, obs: Observation, named: _Named, rule: StatusRule) -> Row:
        return super()._row(shared, order, obs, named, STATUS_RULES["F"] if obs.status == "P" and obs.value is not None else rule)


# One segment of a message with the line end it was sent with.
SEGMENT_AS_SENT = re.compile(rb"[^\r\n]+(?:\r\n|\r|\n|\Z)")
ENDS_A_SPECIMEN_GROUP = (b"ORC", b"OBR")


def _without_what_follows_a_specimen(data: bytes) -> bytes:
    """`data` without the OBX and NTE segments between an SPM and the next order: what a reader that trusts ORU_R01's segment order sees of them."""
    kept, after_specimen = [], False
    for segment in SEGMENT_AS_SENT.findall(data):
        name = segment[:3]
        after_specimen = name == b"SPM" or (after_specimen and name not in ENDS_A_SPECIMEN_GROUP)
        if not (after_specimen and name in (b"OBX", b"NTE")):
            kept.append(segment)
    return b"".join(kept)


class _DropsWhatFollowsASpecimen(Receiver):
    def _decide(self, data: bytes, arrived_at: datetime) -> Receipt:
        return super()._decide(_without_what_follows_a_specimen(data), arrived_at)


class _TakesTheLastFlag(Receiver):
    def _row(self, shared: _Shared, order: Order, obs: Observation, named: _Named, rule: StatusRule) -> Row:
        return super()._row(shared, order, replace(obs, abnormal_flags=obs.abnormal_flags[-1:]), named, rule)


class _FilesAddedResultsAsOrdered(Receiver):
    def _row(self, shared: _Shared, order: Order, obs: Observation, named: _Named, rule: StatusRule) -> Row:
        return super()._row(shared, order, obs, replace(named, added_by_lab=False), rule)


class _ReadsLocalTimeAsUtc(Receiver):
    def _zone(self, message: OruMessage, facility: Facility) -> tzinfo:
        return timezone.utc


class _TakesTheFirstPatientId(Receiver):
    def _member(self, message: OruMessage) -> str:
        return message.patient_ids[0].id

    def _check_owner(self, order: Order, member_id: str) -> None:
        """Checks nothing: an integration that reads the member from the wrong repetition has no member to check an order against."""


RESULT_PLANTS: dict[str, Callable[[Records], None]] = {"stale_feed": _feed_stops_three_days_early}
# Each builds a wrong lab integration over the orders and the memory: a subclass with one decision replaced, or the right one over a memory that forgets.
READER_PLANTS: dict[str, Callable[[OrderBook, Memory], Receiver]] = {
    "hl7_correction_read_as_final": lambda orders, memory: _FilesCorrectionsAsFinals(orders, memory=memory),
    "hl7_preliminary_filed_as_final": lambda orders, memory: _FilesPreliminariesAsFinals(orders, memory=memory),
    "hl7_censored_comparator_dropped": lambda orders, memory: _DropsTheComparator(orders, memory=memory),
    "hl7_first_patient_id_taken": lambda orders, memory: _TakesTheFirstPatientId(orders, memory=memory),
    "hl7_control_ids_forgotten": lambda orders, memory: Receiver(orders, memory=_ForgetsControlIds(memory)),
    "hl7_draw_time_from_report_time": lambda orders, memory: _DrawnWhenReported(orders, memory=memory),
    "hl7_coded_answer_filed_as_code": lambda orders, memory: _FilesTheCode(orders, memory=memory),
    "hl7_numeric_separator_dropped": lambda orders, memory: _DropsTheSeparator(orders, memory=memory),
    "hl7_results_after_specimen_dropped": lambda orders, memory: _DropsWhatFollowsASpecimen(orders, memory=memory),
    "hl7_facility_zone_ignored": lambda orders, memory: _ReadsLocalTimeAsUtc(orders, memory=memory),
    "hl7_last_flag_taken": lambda orders, memory: _TakesTheLastFlag(orders, memory=memory),
    "hl7_added_result_filed_as_ordered": lambda orders, memory: _FilesAddedResultsAsOrdered(orders, memory=memory),
}
REGISTRY_PLANTS: dict[str, Callable[[Schemas], None]] = {"event_breaking_change": _slot_start_retyped}
TRACKER_SETTINGS: dict[str, dict[str, Any]] = {"tracker_skips_validation": {"validate": False}}


def check_faults(faults: Iterable[str]) -> frozenset[str]:
    """The fault set, or ValueError naming an unknown fault."""
    chosen = frozenset(faults)
    unknown = sorted(chosen - set(DATA_FAULTS))
    if unknown:
        raise ValueError(f"unknown data fault(s): {', '.join(unknown)}; known: {', '.join(sorted(DATA_FAULTS))}")
    return chosen


def statement_faults(faults: Iterable[str]) -> frozenset[str]:
    """The chosen faults that edit the pipeline's statements. Lineage is derived from the statements, so it depends on these alone."""
    return frozenset(faults) & set(SQL_PLANTS)


def planted(statements: dict[str, str], faults: Iterable[str]) -> dict[str, str]:
    """A copy of the statements with every chosen fault that names one of them applied.

    Raises ValueError when a plant's target text is not in its statement exactly once.
    """
    out = dict(statements)
    for fault in sorted(check_faults(faults)):
        for plant in SQL_PLANTS.get(fault, ()):
            if plant.table not in out:
                continue
            if out[plant.table].count(plant.old) != 1:
                raise ValueError(f"{fault}: {plant.old!r} occurs {out[plant.table].count(plant.old)} times in the statement for {plant.table}; a plant needs exactly one")
            out[plant.table] = out[plant.table].replace(plant.old, plant.new)
    return out


def plant_results(results: Records, faults: Iterable[str]) -> None:
    """Apply every chosen fault that edits delivered result records, in place."""
    for fault in sorted(check_faults(faults) & set(RESULT_PLANTS)):
        RESULT_PLANTS[fault](results)


def plant_registry(schemas: Schemas, faults: Iterable[str]) -> None:
    """Apply every chosen fault that edits the event schemas, in place."""
    for fault in sorted(check_faults(faults) & set(REGISTRY_PLANTS)):
        REGISTRY_PLANTS[fault](schemas)


def lab_integration(orders: OrderBook, memory: Memory, faults: Iterable[str] = ()) -> Receiver:
    """The lab integration over `orders` and `memory`: the right one, or the wrong one the chosen reader fault builds.

    Raises ValueError for two reader faults at once: each is a whole integration, and two cannot both file a message.
    """
    chosen = sorted(check_faults(faults) & set(READER_PLANTS))
    if len(chosen) > 1:
        raise ValueError(f"one reader fault at a time; got {', '.join(chosen)}")
    return READER_PLANTS[chosen[0]](orders, memory) if chosen else Receiver(orders, memory=memory)


def tracker_settings(faults: Iterable[str]) -> dict[str, Any]:
    """The settings the chosen faults give the tracking client; empty for a correct one."""
    settings: dict[str, Any] = {}
    for fault in sorted(check_faults(faults) & set(TRACKER_SETTINGS)):
        settings.update(TRACKER_SETTINGS[fault])
    return settings
