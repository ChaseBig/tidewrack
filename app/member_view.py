"""What a member may see of their own record: the one gate every member route reads results through.

A member route is handed a MemberView, never a MemberRecord. The view lists the results the member
may see at all (a result the results record marks visible: false is left out) and, for each one,
whether its current version is held for a clinician. Its requisitions already leave out every
hidden and every held result, and each says about review what the hold allows: not reviewed while
one of its results is held or has an open escalation, and reviewed by the clinician who made the
last release once none has (review_fields below). The action plan is built from those
requisitions, so it states no review a requisition denies. The view carries the wearables too,
so no route can reach the stored record with the hold not applied. The history route asks the
gate about every earlier version as well.
Each of those answers comes from one function, app.escalation.EscalationDesk.may_see.
tests/api/test_member_routes_gate.py walks every member route with that function answering "no"
and fails if any route still serves a value.

A version's fields are the row's own fields as the store holds them now (app/ingest.py), so the
hold is decided on exactly what the route serves. A row read while the feed is recording its
correction, or rewritten outside the feed, is decided on what it holds, never on another version's
value.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from types import MappingProxyType
from typing import Any, Mapping, Optional, Sequence

from app.escalation import EscalationDesk, Review, VersionsOf
from app.ingest import Version, utc_to_the_second
from app.logic import Plan, plan_for, shown_results, visible_payload
from app.store import MemberRecord, Requisition, Store, requisition_state
from generator.wearables import Series


@dataclass(frozen=True)
class ShownRow:
    """One result the member may see, whether its current version's value is held, and whether its result has an open escalation."""

    row: dict[str, Any]
    held: bool
    escalation_open: bool

    @property
    def awaits_clinician(self) -> bool:
        """Held, or shown while its escalation is open: by a policy's hold expiry, or by a row rewritten out of every tier that the next reconcile has not settled."""
        return self.held or self.escalation_open


@dataclass(frozen=True)
class ShownVersion:
    """One version of a result, and whether its value is held."""

    version: Version
    held: bool


REVIEWED, RESULTED = "REVIEWED", "RESULTED"
# What a requisition says about review, in the member app's field names.
REVIEW_FIELDS = ("status", "reviewed", "allResultsAvailable", "dateTimeReviewed", "reviewingPhysician")
# What a requisition says about review while one of its results awaits a clinician, apart from its status: no field states a review.
NOT_REVIEWED: Mapping[str, Any] = MappingProxyType({**dict.fromkeys(REVIEW_FIELDS), "reviewed": False, "allResultsAvailable": False})
NO_REVIEWS: Mapping[str, Review] = MappingProxyType({})


def review_fields(stored: Mapping[str, Any], rows: Sequence[ShownRow], reviews: Mapping[str, Review], faults: frozenset[str] = frozenset()) -> dict[str, Any]:
    """What a member reads about review on one requisition (docs/critical-values.md, "The requisition's review fields").

    `rows` are the requisition's results the member may see at all, and `reviews` the release made last for each result.
    Only the fields the stored requisition states are returned: one that says nothing about review is left as it is."""
    return {name: value for name, value in _review(stored, rows, reviews, faults).items() if name in stored}


def _review(stored: Mapping[str, Any], rows: Sequence[ShownRow], reviews: Mapping[str, Review], faults: frozenset[str]) -> dict[str, Any]:
    awaits_clinician = any(shown.awaits_clinician for shown in rows)
    if "critical_requisition_reviewed_while_held" in faults:
        awaits_clinician = False  # variant selected by LRD_FAULTS: the stored review is served while a result is held
    status = stored.get("status")
    if awaits_clinician:
        return {**NOT_REVIEWED, "status": RESULTED if status == REVIEWED else status}
    as_stored = {name: stored.get(name) for name in REVIEW_FIELDS}
    released = [reviews[shown.row["id"]] for shown in rows if shown.row["id"] in reviews]
    if status != REVIEWED or not released:
        return as_stored
    last = max(released, key=lambda review: review.order)
    return {**as_stored, "dateTimeReviewed": utc_to_the_second(last.at), "reviewingPhysician": {"fname": last.fname, "lname": last.lname}}


def _result_ids(requisition: Mapping[str, Any]) -> list[str]:
    return [row["id"] for visit in requisition["visits"] for row in visit["biomarkerResults"]]


def _rows_of(requisition: Mapping[str, Any], by_id: Mapping[str, ShownRow]) -> list[ShownRow]:
    """The requisition's results the member may see at all, in the order it lists them."""
    return [by_id[result_id] for result_id in _result_ids(requisition) if result_id in by_id]


def _as_member_reads(
    record: MemberRecord, rows: Sequence[ShownRow], withheld: frozenset[str], reviews: Mapping[str, Review], faults: frozenset[str]
) -> tuple[dict[str, Any], ...]:
    """Every stored requisition as the member reads it: the withheld results left out of each visit, and the review fields
    (review_fields) decided on the requisition's own results."""
    by_id = {shown.row["id"]: shown for shown in rows}
    served = visible_payload(record, withheld)
    return tuple({**read, **review_fields(stored, _rows_of(stored, by_id), reviews, faults)} for stored, read in zip(record.payload, served, strict=True))


def _as_read(stored: Sequence[Requisition], read: Sequence[Mapping[str, Any]]) -> list[Requisition]:
    """The plan's requisitions with the review the member reads on each. One the payload states no status for is left as stored."""
    by_id = {requisition["id"]: requisition_state(requisition) for requisition in read if "status" in requisition}
    return [by_id.get(requisition.id, requisition) for requisition in stored]


@dataclass(frozen=True)
class MemberView:
    """One member's results as the member may see them at one instant."""

    member_id: str
    rows: tuple[ShownRow, ...]
    withheld_ids: frozenset[str]  # hidden by the results record, or held for a clinician
    requisitions: tuple[dict[str, Any], ...]  # the stored requisitions with every withheld result left out of each visit, and review_fields applied
    wearables: Mapping[str, Series]
    plan: Plan
    results_viewed_at: Optional[datetime]

    @classmethod
    def of(cls, record: MemberRecord, rows: tuple[ShownRow, ...], reviews: Mapping[str, Review] = NO_REVIEWS, faults: frozenset[str] = frozenset()) -> MemberView:
        """The view of `record` whose results are `rows`, each with its hold decided, given the release made last for each result."""
        withheld = frozenset(record.hidden_result_ids) | {shown.row["id"] for shown in rows if shown.held}
        requisitions = _as_member_reads(record, rows, withheld, reviews, faults)
        as_read = replace(record, requisitions=_as_read(record.requisitions, requisitions))
        if "critical_plan_reads_stored_review" in faults:
            as_read = record  # variant selected by LRD_FAULTS: the plan is built from the stored review
        return cls(record.id, rows, withheld, requisitions, record.wearables, plan_for(as_read), record.results_viewed_at)


@dataclass(frozen=True)
class MemberGate:
    """Finds a member's record for a caller and builds every MemberView, and every result history, from the desk's answer for each version."""

    store: Store
    desk: EscalationDesk
    versions: VersionsOf
    faults: frozenset[str]

    def view_for(self, member_id: str, caller: str) -> Optional[MemberView]:
        """The member's view when the caller is that member; None for a member the store does not have and for another member's id alike."""
        record = self.store.get(member_id)
        if record is None or caller != member_id:
            return None
        rows = tuple(self._shown(record, row) for row in shown_results(record))
        return MemberView.of(record, rows, self.desk.reviews(record.id), self.faults)

    def _shown(self, record: MemberRecord, row: dict[str, Any]) -> ShownRow:
        held = self._held(record, row["id"], self.versions(record.id, row)[0])
        return ShownRow(row, held, self.desk.escalation_open(record.id, row["id"]))

    def history(self, view: MemberView, result_id: str) -> Optional[tuple[ShownVersion, list[ShownVersion]]]:
        """The result's current version and every version it replaced, oldest first, each with its hold; None for a result not in the view."""
        row = next((shown.row for shown in view.rows if shown.row["id"] == result_id), None)
        if row is None:
            return None
        record = self._stored(view.member_id)
        current, earlier = self.versions(view.member_id, row)
        return ShownVersion(current, self._held(record, result_id, current)), [self._earlier(record, result_id, version) for version in earlier]

    def _stored(self, member_id: str) -> MemberRecord:
        record = self.store.get(member_id)
        if record is None:
            raise LookupError(f"a view names member {member_id}, whom the store does not have; the store never removes a member")
        return record

    def _earlier(self, record: MemberRecord, result_id: str, version: Version) -> ShownVersion:
        if "critical_history_after_correction" in self.faults:
            return ShownVersion(version, False)  # variant selected by LRD_FAULTS: only the current version is held
        return ShownVersion(version, self._held(record, result_id, version))

    def _held(self, record: MemberRecord, result_id: str, version: Version) -> bool:
        return not self.desk.may_see(record, result_id, version)
