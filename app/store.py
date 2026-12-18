"""In-memory member records for the demo API, seeded from the synthetic generator.

Each record stores the member app's own requisitions payload (generator.member_app), so
the API serves results in the shape the lab feed delivers: flat biomarker results with the
result as text, the lab's out-of-range call and the Quest reference range.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone
from enum import Enum
from typing import Any, Mapping, NamedTuple, Optional

from generator.answer_key import Expectation
from generator.catalog import Sex
from generator.member_app import member
from generator.scenarios import Scenario
from generator.wearables import Series, daily_series


class RequisitionState(str, Enum):
    ORDERED = "ordered"
    COLLECTED = "collected"
    RESULTED = "resulted"
    REVIEWED = "reviewed"


# The member app's requisition status, mapped to the plan's state model. PENDING and
# IN_PROGRESS are this repo's assumption for work before results; REVIEWED is observed.
STATE_BY_STATUS = {
    "PENDING": RequisitionState.ORDERED,
    "IN_PROGRESS": RequisitionState.COLLECTED,
    "RESULTED": RequisitionState.RESULTED,
    "REVIEWED": RequisitionState.REVIEWED,
}


@dataclass
class Requisition:
    id: str
    state: RequisitionState
    collected_on: Optional[date] = None
    reviewed_at: Optional[datetime] = None

    def __post_init__(self) -> None:
        if self.state is RequisitionState.REVIEWED and self.reviewed_at is None:
            raise ValueError("a reviewed requisition needs reviewed_at")


def parse_time(text: Optional[str]) -> Optional[datetime]:
    if text is None:
        return None
    when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if when.tzinfo is None:
        raise ValueError(f"timestamp {text!r} has no UTC offset")
    return when


def requisition_state(req: Mapping[str, Any]) -> Requisition:
    """The plan's view of one requisition in the member app's shape."""
    status = req.get("status")
    if status not in STATE_BY_STATUS:
        raise ValueError(f"requisition {req.get('id')!r} has unknown status {status!r}")
    visits = req.get("visits") or []
    drawn = parse_time(visits[0]["visitDate"]) if visits else None
    return Requisition(
        id=req["id"],
        state=STATE_BY_STATUS[status],
        collected_on=drawn.date() if drawn else None,
        reviewed_at=parse_time(req.get("dateTimeReviewed")),
    )


def requisition_states(payload: list[dict[str, Any]]) -> list[Requisition]:
    """The plan's view of each requisition in a member-app payload."""
    return [requisition_state(req) for req in payload]


@dataclass
class MemberRecord:
    id: str
    sex: Sex
    payload: list[dict[str, Any]]
    expectations: list[Expectation]
    requisitions: list[Requisition]
    incomplete_questionnaire_sections: list[str] = field(default_factory=list)
    wearables: dict[str, Series] = field(default_factory=dict)
    label: str = ""
    # Results the member must not see, as the results record marks them visible: false.
    hidden_result_ids: set[str] = field(default_factory=set)
    # When the member last opened their results; None when they never have. A result created after it is new to them.
    results_viewed_at: Optional[datetime] = None

    @property
    def results(self) -> list[dict[str, Any]]:
        """Every biomarker result in the payload, in feed order, hidden ones included."""
        return [r for req in self.payload for v in req.get("visits") or [] for r in v.get("biomarkerResults") or []]

    def result(self, result_id: str) -> dict[str, Any]:
        for r in self.results:
            if r["id"] == result_id:
                return r
        raise KeyError(result_id)


class Store:
    def __init__(self) -> None:
        self._members: dict[str, MemberRecord] = {}
        # One lock for adding members and for the result ids below, so every feed consumer on
        # this store sees the same ids in use. Store.get and Store.ids take no lock.
        self._lock = threading.Lock()
        # The result id of every row read from a member's payload or added by add_result.
        self._result_ids: set[str] = set()
        # Members added since the ids were last looked at; their rows have not been read yet.
        self._unread: list[MemberRecord] = []

    def add(self, record: MemberRecord) -> None:
        with self._lock:
            if record.id in self._members:
                raise ValueError("duplicate member id")  # the id stays out of the text: an exception message can reach a log
            self._members[record.id] = record
            self._unread.append(record)

    def get(self, member_id: str) -> Optional[MemberRecord]:
        return self._members.get(member_id)

    def ids(self) -> list[str]:
        return sorted(self._members)

    def _ids_in_use(self) -> set[str]:
        """The result ids in use. The caller has the lock.

        A member's rows are read the first time the ids are looked at after the member was added,
        and not again once that read has finished. A stored row with no "id" makes the read raise,
        and the members that were waiting to be read are then read again at the next look. A
        member whose payload repeats an id another member has is added like any other,
        and the id is in the set once."""
        for record in self._unread:
            self._result_ids.update(r["id"] for r in record.results)
        self._unread.clear()
        return self._result_ids

    def result_id_in_use(self, result_id: str) -> bool:
        """True when a member's payload has a result with this id, pending ones included.

        The ids are kept in a set. Once every member's rows have been read (_ids_in_use), the
        answer walks no stored row and does not depend on how many members the store has. The
        set follows add_result. A row that other code puts into a member's payload after that
        member's rows were read is not in the set, and a row that other code removes stays in it."""
        with self._lock:
            return result_id in self._ids_in_use()

    def add_result(self, rows: list[dict[str, Any]], row: dict[str, Any]) -> bool:
        """Append `row` to `rows`, a result list of a member in this store, unless its id is in use.

        The check and the append are one step under the store's lock, so two feed consumers on
        this store cannot both add a row under one id. False means the id was in use and nothing
        changed."""
        with self._lock:
            ids = self._ids_in_use()
            if row["id"] in ids:
                return False
            rows.append(row)
            ids.add(row["id"])
            return True


AS_OF = date(2026, 11, 11)
REVIEWED_AT = datetime(2026, 8, 30, 15, 0, tzinfo=timezone.utc)
# Every seeded member opened their results on the day the store stands at, after every seeded result was created, so
# only a result the feed brings later is new to them.
RESULTS_VIEWED_AT = datetime(AS_OF.year, AS_OF.month, AS_OF.day, tzinfo=timezone.utc)


class SeededMember(NamedTuple):
    """One member of the seeded store: the generator's inputs, and what the member has left to do."""

    label: str
    seed: int
    sex: Sex
    status: str
    incomplete_sections: tuple[str, ...] = ()
    wearables_stale_days: int = 0
    drawn_at: time = time(14, 5)
    # False seeds every critical result, which the app withholds from the start: the requisition then reads not reviewed.
    nothing_withheld: bool = False


SEEDED_MEMBERS = (
    SeededMember("reviewed", 11, Sex.MALE, "REVIEWED", nothing_withheld=True),
    SeededMember("blocked", 12, Sex.FEMALE, "REVIEWED", ("medical_history",), wearables_stale_days=9, nothing_withheld=True),
    SeededMember("awaiting", 13, Sex.MALE, "RESULTED"),
    SeededMember("drawn_after_midnight", 14, Sex.FEMALE, "REVIEWED", drawn_at=time(0, 10)),
    SeededMember("drawn_before_midnight", 15, Sex.MALE, "REVIEWED", drawn_at=time(23, 50)),
)


def seeded_store() -> Store:
    """Five members: three for the plan, review and wearable states the planted faults exercise,
    and two drawn minutes from midnight UTC.

    - reviewed: results reviewed, medical history complete, fresh wearables; no critical result, so the plan is ready
    - blocked: results reviewed, medical history incomplete, wearables stopped syncing 9 days ago; no critical result
    - awaiting: results back but not yet reviewed by a clinician; critical results withheld
    - drawn_after_midnight: drawn at 00:10 UTC, so a reader west of UTC is still on the day before; stored as reviewed,
      and read as not reviewed while its critical results are withheld
    - drawn_before_midnight: drawn at 23:50 UTC, so a reader east of UTC is already on the next day; the same
    """
    store = Store()
    for spec in SEEDED_MEMBERS:
        m = member(
            seed=spec.seed,
            sex=spec.sex,
            scenarios=list(Scenario),
            drawn_on=date(2026, 7, 15),
            status=spec.status,
            reviewed_at=REVIEWED_AT if spec.status == "REVIEWED" else None,
            drawn_at=spec.drawn_at,
            nothing_withheld=spec.nothing_withheld,
        )
        wearables = {
            metric: daily_series(seed=spec.seed * 10 + i, metric=metric, as_of=AS_OF, stale_days=spec.wearables_stale_days, missing_rate=0.05)
            for i, metric in enumerate(("hrv_sdnn", "resting_hr", "steps"))
        }
        record = MemberRecord(
            m.patient_id, spec.sex, m.requisitions, m.expectations, requisition_states(m.requisitions), list(spec.incomplete_sections), wearables, spec.label,
            results_viewed_at=RESULTS_VIEWED_AT,
        )
        if spec.label == "reviewed":
            # One finished result the results record marks visible: false, so every surface
            # that lists results (API, page, requisitions, AI summary) runs the hidden path.
            record.hidden_result_ids.add([r["id"] for r in record.results if r["testResult"] is not None][-1])
        store.add(record)
    return store


def members_by_label(store: Store) -> dict[str, str]:
    """Member id by label, as the browser tests name members."""
    return {record.label: record.id for record in (store.get(i) for i in store.ids()) if record is not None}
