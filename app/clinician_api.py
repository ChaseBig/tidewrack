"""Clinician routes for critical-value escalations: list them, read one's audit trail, acknowledge, release.

The caller names themself in X-Clinician-Id, which must be on ROSTER below, compared exactly. That header is a stand-in for a role claim in a verified token, the way X-Member-Id stands in for
member auth in app/main.py; nothing here verifies who sent it (docs/critical-values.md, "Limits").
A member's X-Member-Id opens none of these routes, for any member, so a member cannot learn
whether another member has an escalation. The answer for a caller who is not a clinician is the
same 403 on every route, before any escalation is looked up.

An acknowledgement names the version and priority the clinician was shown, and a release names
the version; the desk refuses either with 409 once the result has moved on. The roster gives each
clinician a role, and the backup gets 403 until the alert has reached the backup.

The escalation list carries the held value, because the clinician acting on it needs it, and only
while the stored row still holds the content the escalation is about: a row rewritten since then is
a new version with its own escalation, and its new value never sits beside another escalation's
version number. No route here is a member surface.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Path
from pydantic import BaseModel, Field

from app.critical_tiers import Cause, Priority
from app.escalation import (
    AUDIT_ACTIONS,
    AuditEntry,
    Clinician,
    Escalation,
    EscalationDesk,
    EscalationNotFound,
    NotYetTheBackups,
    Role,
    State,
    WrongState,
)
from app.ingest import stored_fields
from app.store import Store

log = logging.getLogger(__name__)

PREFIX = "/clinician/escalations"
CLINICIAN_REQUIRED = "clinician role required"
EscalationId = Path(..., min_length=1, max_length=32, pattern=r"^esc-[0-9]{4,}$")
@dataclass(frozen=True)
class RosterEntry:
    """A clinician's role, and the name a requisition carries as reviewingPhysician once they release its last held result."""

    role: Role
    fname: str
    lname: str


# The clinicians the X-Clinician-Id header may name. A stand-in for a role claim in a verified token,
# the way X-Member-Id stands in for member auth (docs/critical-values.md, "Limits"). The names are synthetic.
ROSTER: dict[str, RosterEntry] = {
    "clin-0001": RosterEntry("on-call", "Synthetic", "On-Call Clinician"),
    "clin-0002": RosterEntry("backup", "Synthetic", "Backup Clinician"),
}
CLOSED_REASONS: dict[State, str] = {"released": "released to the member", "corrected": AUDIT_ACTIONS["correct_out"]}


class ErrorOut(BaseModel):
    detail: str


class AlertOut(BaseModel):
    to: Role
    at: datetime


class AcknowledgeIn(BaseModel):
    version: int = Field(ge=1, description="The version the clinician was shown")
    tier: Priority = Field(description="The priority the clinician was shown")


class ReleaseIn(BaseModel):
    version: int = Field(ge=1, description="The version the clinician acknowledged and releases")


class EscalationOut(BaseModel):
    id: str
    member_id: str
    result_id: str
    version: int = Field(description="The version of the result this escalation is about now; a correction moves it")
    content: str = Field(description="A keyed digest of the code, name, value, unit and range this escalation is about. A row rewritten outside "
                                     "the feed keeps its version number and gets another digest. It carries no value")
    biomarker: Optional[str] = Field(description="The result's name; null once the stored row holds other content than this escalation is about")
    value: Optional[str] = Field(description="The result text, for the clinician; never shown to the member while held. Null once the stored row "
                                             "holds other content than this escalation is about")
    unit: Optional[str] = Field(description="The result's unit; null once the stored row holds other content than this escalation is about")
    tier: Priority = Field(description="1 is the more urgent priority")
    cause: Cause = Field(description="unreadable: the app could not read the text, so a clinician must look at it")
    state: State
    opened_at: datetime = Field(description="When the result arrived and the on-call alert and the outreach task opened")
    alerted_at: datetime = Field(description="When the alert that now needs an acknowledgement went to the on-call clinician; "
                                             "a backup alert at or after it lets the backup act")
    deadline: datetime = Field(description="When the backup is alerted if nobody has acknowledged")
    alerts: list[AlertOut]
    acknowledged_by: Optional[str]
    acknowledged_at: Optional[datetime]
    acknowledged_version: Optional[int]
    acknowledged_tier: Optional[Priority]
    released_by: Optional[str]
    released_at: Optional[datetime]
    closed_at: Optional[datetime]
    closed_reason: Optional[str]
    outreach_opened_at: datetime
    outreach_closed_at: Optional[datetime]
    hold_lifted_at: Optional[datetime] = Field(description="When the policy's hold expiry showed the value without a release; null otherwise")


class AuditOut(BaseModel):
    at: datetime
    escalation_id: str
    action: str
    actor: str
    state: State
    version: int
    tier: Priority


FORBIDDEN: dict[int | str, dict[str, Any]] = {403: {"model": ErrorOut, "description": "The caller is not a clinician"}}
NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"model": ErrorOut, "description": "No escalation with this id"}}
CONFLICT: dict[int | str, dict[str, Any]] = {409: {"model": ErrorOut, "description": "The escalation is not in a state that allows this action, or not at the version and priority named"}}
NOT_JSON: dict[int | str, dict[str, Any]] = {400: {"model": ErrorOut, "description": "The body is not JSON"}}


def _row_of(escalation: Escalation, store: Store, desk: EscalationDesk) -> dict[str, Any]:
    """The stored row's fields when they are the content the escalation is about, else none. The feed never removes a row, so a
    missing one is logged, not hidden."""
    record = store.get(escalation.member_id)
    row = next((r for r in record.results if r["id"] == escalation.result_id), None) if record else None
    if row is None:
        log.warning("escalation %s names a result the store no longer has", escalation.id)
        return {}
    fields = stored_fields(row)
    return fields if desk.describes(escalation, fields) else {}


def _escalation_out(escalation: Escalation, store: Store, desk: EscalationDesk) -> EscalationOut:
    row = _row_of(escalation, store, desk)
    return EscalationOut(
        id=escalation.id,
        member_id=escalation.member_id,
        result_id=escalation.result_id,
        version=escalation.version,
        content=escalation.content,
        biomarker=row.get("biomarkerName"),
        value=row.get("testResult"),
        unit=row.get("measurementUnits"),
        tier=escalation.tier,
        cause=escalation.cause,
        state=escalation.state,
        opened_at=escalation.opened_at,
        alerted_at=escalation.alerted_at,
        deadline=escalation.deadline,
        alerts=[AlertOut(to=a.to, at=a.at) for a in escalation.alerts],
        acknowledged_by=escalation.acknowledged.by if escalation.acknowledged else None,
        acknowledged_at=escalation.acknowledged.at if escalation.acknowledged else None,
        acknowledged_version=escalation.acknowledged.version if escalation.acknowledged else None,
        acknowledged_tier=escalation.acknowledged.tier if escalation.acknowledged else None,
        released_by=escalation.released.by if escalation.released else None,
        released_at=escalation.released.at if escalation.released else None,
        closed_at=escalation.closed_at,
        closed_reason=CLOSED_REASONS.get(escalation.state),
        outreach_opened_at=escalation.opened_at,
        outreach_closed_at=escalation.closed_at,
        hold_lifted_at=escalation.hold_lifted_at,
    )


def _audit_out(entry: AuditEntry) -> AuditOut:
    return AuditOut(at=entry.at, escalation_id=entry.escalation_id, action=entry.action, actor=entry.actor, state=entry.state, version=entry.version, tier=entry.tier)


def register(api: FastAPI, desk: EscalationDesk, store: Store, faults: frozenset[str]) -> None:
    def clinician(x_clinician_id: Optional[str] = Header(default=None, max_length=64)) -> Clinician:
        entry = ROSTER.get(x_clinician_id or "")
        if x_clinician_id is None or entry is None:
            raise HTTPException(status_code=403, detail=CLINICIAN_REQUIRED)
        return Clinician(x_clinician_id, entry.role, entry.fname, entry.lname)

    def _owner(escalation_id: str) -> Optional[str]:
        try:
            return desk.member_of(escalation_id)
        except EscalationNotFound:
            return None

    def releaser(
        escalation_id: str = EscalationId,
        x_clinician_id: Optional[str] = Header(default=None, max_length=64),
        x_member_id: Optional[str] = Header(default=None, max_length=64),
    ) -> Clinician:
        try:
            return clinician(x_clinician_id)
        except HTTPException:
            if "critical_member_can_release" in faults and x_member_id and _owner(escalation_id) == x_member_id:
                return Clinician(f"member {x_member_id}", "on-call", "", "")  # variant selected by LRD_FAULTS: the route checks that the caller owns the result
            raise

    def _as_http(action: Callable[[], Escalation]) -> EscalationOut:
        """Run a clinician action and turn the desk's refusals into HTTP answers."""
        try:
            return _escalation_out(action(), store, desk)
        except EscalationNotFound as exc:
            raise HTTPException(status_code=404, detail="escalation not found") from exc
        except NotYetTheBackups as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except WrongState as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @api.get(PREFIX, response_model=list[EscalationOut], responses=FORBIDDEN, tags=["clinician"])
    def escalations(_: Clinician = Depends(clinician)) -> list[EscalationOut]:
        """Every escalation, oldest first. Reading the list alerts any critical value stored since the last look, and runs the overdue sweep."""
        desk.reconcile_all()
        return [_escalation_out(e, store, desk) for e in desk.escalations()]

    @api.get(f"{PREFIX}/{{escalation_id}}/audit", response_model=list[AuditOut], responses={**FORBIDDEN, **NOT_FOUND}, tags=["clinician"])
    def audit(escalation_id: str = EscalationId, _: Clinician = Depends(clinician)) -> list[AuditOut]:
        """Every state change of one escalation, oldest first. Entries are only ever added."""
        try:
            return [_audit_out(entry) for entry in desk.audit(escalation_id)]
        except EscalationNotFound as exc:
            raise HTTPException(status_code=404, detail="escalation not found") from exc

    @api.post(f"{PREFIX}/{{escalation_id}}/acknowledge", response_model=EscalationOut, responses={**NOT_JSON, **FORBIDDEN, **NOT_FOUND, **CONFLICT}, tags=["clinician"])
    def acknowledge(body: AcknowledgeIn, escalation_id: str = EscalationId, who: Clinician = Depends(clinician)) -> EscalationOut:
        """Acknowledge the version and priority the clinician was shown. 409 when the result has moved on."""
        return _as_http(lambda: desk.acknowledge(escalation_id, who, body.version, body.tier))

    @api.post(f"{PREFIX}/{{escalation_id}}/release", response_model=EscalationOut, responses={**NOT_JSON, **FORBIDDEN, **NOT_FOUND, **CONFLICT}, tags=["clinician"])
    def release(body: ReleaseIn, escalation_id: str = EscalationId, who: Clinician = Depends(releaser)) -> EscalationOut:
        """Show the held version to the member. Only an acknowledged escalation, at the version acknowledged, can be released."""
        return _as_http(lambda: desk.release(escalation_id, who, body.version))
