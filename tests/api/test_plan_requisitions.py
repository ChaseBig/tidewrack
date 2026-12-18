"""Plan state for members with more than one requisition (BR-PLAN-001).

The seeded store has one requisition per member, so these build their own records.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.logic import plan_for
from app.main import create_app
from app.store import MemberRecord, Requisition, RequisitionState, Store, seeded_store
from tests.api.checks import plan_consistent_with_requisitions

OLD_REVIEW = datetime(2026, 5, 2, 15, 0, tzinfo=timezone.utc)
NEW_REVIEW = datetime(2026, 11, 3, 15, 0, tzinfo=timezone.utc)


def reviewed(req_id: str, collected: date, at: datetime) -> Requisition:
    return Requisition(req_id, RequisitionState.REVIEWED, collected_on=collected, reviewed_at=at)


def ready_member() -> MemberRecord:
    store = seeded_store()
    records = [store.get(i) for i in store.ids()]
    match = [r for r in records if r is not None and r.label == "reviewed"]
    assert len(match) == 1 and plan_for(match[0]).status == "ready", "the seeded reviewed member should have a ready plan"
    return match[0]


def with_requisitions(*reqs: Requisition) -> MemberRecord:
    return replace(ready_member(), requisitions=list(reqs))


# rule: BR-PLAN-001
def test_new_uncollected_order_holds_plan_awaiting_results() -> None:
    record = with_requisitions(
        reviewed("req-old", date(2026, 4, 28), OLD_REVIEW),
        Requisition("req-new", RequisitionState.ORDERED),
    )
    plan = plan_for(record)
    assert plan.status == "awaiting_results"
    assert plan.reviewed_at is None


# rule: BR-PLAN-001
def test_samples_at_lab_come_before_results_awaiting_review() -> None:
    record = with_requisitions(
        Requisition("req-a", RequisitionState.RESULTED, collected_on=date(2026, 11, 1)),
        Requisition("req-b", RequisitionState.COLLECTED, collected_on=date(2026, 10, 1)),
    )
    assert plan_for(record).status == "awaiting_results"


# rule: BR-PLAN-001
def test_resulted_older_requisition_still_awaits_review() -> None:
    record = with_requisitions(
        Requisition("req-a", RequisitionState.RESULTED, collected_on=date(2026, 4, 28)),
        reviewed("req-b", date(2026, 10, 30), NEW_REVIEW),
    )
    assert plan_for(record).status == "awaiting_clinician_review"


# rule: BR-PLAN-001
def test_all_reviewed_uses_newest_review_time_regardless_of_order() -> None:
    record = with_requisitions(
        reviewed("req-b", date(2026, 10, 30), NEW_REVIEW),
        reviewed("req-a", date(2026, 4, 28), OLD_REVIEW),
    )
    plan = plan_for(record)
    assert plan.status == "ready"
    assert plan.reviewed_at == NEW_REVIEW


@pytest.mark.parametrize(
    ("reqs", "expected"),
    [
        ((reviewed("r1", date(2026, 4, 28), OLD_REVIEW), Requisition("r2", RequisitionState.ORDERED)), "awaiting_results"),
        ((reviewed("r1", date(2026, 4, 28), OLD_REVIEW), reviewed("r2", date(2026, 10, 30), NEW_REVIEW)), "ready"),
    ],
)
# rule: BR-PLAN-001
def test_api_plan_agrees_with_check(reqs: tuple[Requisition, ...], expected: str) -> None:
    record = with_requisitions(*reqs)
    store = Store()
    store.add(record)
    client = TestClient(create_app(store, faults=frozenset()))
    body = client.get(f"/members/{record.id}/action-plan", headers={"X-Member-Id": record.id}).json()
    assert body["status"] == expected
    assert plan_consistent_with_requisitions(client, record) == []


# rule: BR-PLAN-001
def test_check_flags_ready_plan_with_pending_order() -> None:
    """The check must fail the old behavior: an old review hiding a new order."""

    class StaleClient:
        def get(self, url: str, headers: dict[str, str]) -> object:
            class Response:
                status_code = 200
                content = b"{}"

                @staticmethod
                def json() -> dict[str, object]:
                    return {"status": "ready", "reason": None}

            return Response()

    record = with_requisitions(
        reviewed("req-old", date(2026, 4, 28), OLD_REVIEW),
        Requisition("req-new", RequisitionState.ORDERED),
    )
    problems = plan_consistent_with_requisitions(StaleClient(), record)  # type: ignore[arg-type]
    assert len(problems) == 1
    assert "req-new" in problems[0]
