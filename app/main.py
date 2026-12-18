"""Demo lab-results API.

    uvicorn app.main:app --reload
    LRD_ENV=local LRD_FAULTS=plan_no_content,blank_summary uvicorn app.main:app

Scheduling goes through a lab-partner adapter (app/scheduling.py). The app
keeps the partner on app.state.partner so tests can change partner state.

Callers identify themselves with the X-Member-Id header (a stand-in for production
auth). A member can only read their own records. Clinicians use X-Clinician-Id on the
routes in app/clinician_api.py.

A result whose value places in a critical tier is held for a clinician (app/escalation.py),
however it reached the store. While it is held, /results shows it as a placeholder row with
held true and no value, /history shows each held version with no value, and every other
member route leaves it out. Every member route reads results through app/member_view.py.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import pathlib
import re
import secrets
from datetime import date, datetime, timezone
from typing import Any, Callable, Literal, Optional, cast

from fastapi import Depends, FastAPI, Header, HTTPException, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field, field_validator
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.routing import Match

from app.clinician_api import register as register_clinician_api
from app.critical_tiers import TierBook
from app.escalation import DEFAULT_POLICY, EscalationDesk, EscalationPolicy, utc_now
from app.ingest import FeedConsumer, message_schema
from app.logic import active_faults, display_for, shown_flag, wearable_summary, why_unjudged
from app.member_view import MemberGate, MemberView, ShownVersion
from app.metrics import Metrics, MetricsMiddleware
from app.scheduling import (
    LABS,
    AppointmentNotFound,
    FakeLabPartner,
    KeyForCancelledVisit,
    KeyReused,
    Lab,
    MemberBusy,
    PartnerError,
    Scheduler,
    SlotNotOffered,
    SlotTaken,
    VisitStarted,
    lab_by_id,
    slot_label,
)
from app.store import AS_OF, Store, seeded_store
from app.test_controls import enabled_by_env as test_control_env
from app.test_controls import register as register_test_controls
from app.tracing import TELEMETRY, configure_export, span
from contracts.member_app import Requisition, validate_details
from generator.catalog import CATALOG
from generator.member_app import details

# 8:00 AM in Lincoln on the store's as-of date. Injectable so tests control "now".
DEFAULT_NOW = datetime(AS_OF.year, AS_OF.month, AS_OF.day, 14, 0, tzinfo=timezone.utc)

PlanStatus = Literal["no_tests", "awaiting_results", "awaiting_clinician_review", "blocked", "ready"]
Flag = Literal["in_range", "above", "below", "qualitative_match", "qualitative_mismatch", "no_range", "indeterminate"]
UnjudgedReason = Literal["no_range", "mark_conflict", "not_placed"]


# A booking or a lab message is well under a kilobyte; anything this size is a mistake or an attack.
MAX_BODY_BYTES = 64 * 1024


class ResultOut(BaseModel):
    id: str = Field(description="The biomarker result id from the lab feed")
    quest_code: str = Field(description="questBiomarkerId: the Quest code the result is keyed to")
    name: str
    date_of_service: str
    display: Optional[str] = Field(description="What the member sees, as the lab sent it; null while pending")
    unit: Optional[str]
    reference_range: Optional[str] = Field(description="questReferenceRange; null when the lab gave none")
    flag: Optional[Flag] = Field(description="The app's judgement from display and reference_range; null only while pending")
    lab_out_of_range: Optional[bool] = Field(description="testResultOutOfRange, the lab's own call; null while pending")
    # When lab_out_of_range is true and flag is "indeterminate", "no_range", "in_range" or
    # "qualitative_match", the page says that the lab marked the result out of range (app/web/index.html).
    unjudged_reason: Optional[UnjudgedReason] = Field(
        description="Why flag is no_range or indeterminate: no_range (the lab sent no range), mark_conflict (the number was compared and "
                    "the lab's mark beside it disagrees) or not_placed (a range is printed and the result could not be read or placed "
                    "against it); null for every other flag and while pending")
    held: bool = Field(description="True while a clinician reviews a critical result. display, unit, reference_range, flag, "
                                   "lab_out_of_range and unjudged_reason are then null")



class PlanOut(BaseModel):
    status: PlanStatus
    reason: Optional[str]
    reviewed_at: Optional[datetime]


class Point(BaseModel):
    date: date
    value: Optional[float]


class WearableOut(BaseModel):
    metric: str
    unit: str
    display_value: str = Field(description="7-day average ending at last_reading; empty only when there is no data")
    last_reading: Optional[date]
    days_since_last_reading: Optional[int]
    points: list[Point]
    window_days: int = Field(description="how many days display_value averages over")


class LabOut(BaseModel):
    id: str
    name: str
    timezone: str = Field(description="IANA zone; slot labels are in this zone")
    first_bookable: date = Field(description="The lab's own date today; the earliest date /slots accepts")
    last_bookable: date = Field(description="The latest date /slots accepts, in the lab's own calendar")


class SlotOut(BaseModel):
    start: datetime = Field(description="Slot start with the lab's UTC offset")
    label: str = Field(description="Wall-clock time at the lab, e.g. '7:00 AM'")


class SlotsOut(BaseModel):
    lab_id: str
    date: date
    timezone: str
    slots: list[SlotOut]


class BookIn(BaseModel):
    lab_id: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9-]+$")
    start: datetime = Field(description="Must carry a UTC offset")

    @field_validator("start")
    @classmethod
    def _aware(cls, v: datetime) -> datetime:
        if v.tzinfo is None or v.utcoffset() is None:
            raise ValueError("start must include a UTC offset")
        # Years 1 and 9999 overflow when converted to UTC or the lab's zone; no booking is that far out.
        if not 2000 <= v.year <= 2100:
            raise ValueError("start must be between the years 2000 and 2100")
        return v


class AppointmentOut(BaseModel):
    id: str
    lab_id: str
    start: datetime
    label: str
    timezone: str
    confirmation: Optional[str] = Field(description="The lab partner's confirmation; null means the partner never confirmed")


class DemoMemberOut(BaseModel):
    id: str
    label: str


class ErrorOut(BaseModel):
    detail: str


class FeedOutcomeOut(BaseModel):
    outcome: Literal["applied", "duplicate", "stale", "dead_lettered"]
    message_id: Optional[str] = Field(description="The message's idempotency key; null when the body could not be parsed")
    reason: Optional[str] = Field(description="Why the message changed nothing or was dead-lettered; never quotes a value")


class DeadLetterOut(BaseModel):
    reason: str
    sha256: str = Field(description="Hash of the raw message, to find it for replay without showing its contents")


class ResultVersionOut(BaseModel):
    version: int
    status: str = Field(description="final or corrected; pending for a result that had no value yet")
    display: Optional[str]
    unit: Optional[str]
    reference_range: Optional[str]
    held: bool = Field(description="True when the member may not see this version's value: the current version until a clinician releases it, "
                                   "or an earlier version that was held when a newer one replaced it (superseded). display, unit and "
                                   "reference_range are then null")
    superseded: bool = Field(description="True for an earlier version that is held: a newer version replaced it before a clinician released it, so "
                                         "no clinician can release it now and it stays held. False for the current version and for every version "
                                         "the member may see")


class ResultHistoryOut(BaseModel):
    result_id: str
    current: ResultVersionOut
    earlier: list[ResultVersionOut] = Field(description="Versions this result replaced, oldest first")


NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"model": ErrorOut, "description": "Member, metric or lab not found, or not yours"}}
# Health data never goes to a shared or browser cache, whatever the status.
HEALTH_DATA_PREFIXES = ("/members/", "/feed/", "/api/", "/clinician/")
HEALTH_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}

# Where a request part is named by this app, never by the caller: the kind of part, then a field of a model or a parameter.
REQUEST_PARTS = frozenset({"body", "header", "path", "query"})
SCHEMA_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
# The error types this app's parameters and models produce today. The sentence of each is fixed text or quotes only this
# app's schema (a length, a pattern, the allowed values, the sentence of a validator in this file). Any other type gets a
# fixed sentence, since Pydantic has types that quote the input. tests/api/test_validation_errors.py has a request for each.
SAFE_MESSAGE_TYPES = frozenset({
    "missing", "string_type", "string_too_short", "string_too_long", "string_pattern_mismatch", "json_invalid", "model_attributes_type",
    "datetime_type", "datetime_from_date_parsing", "date_from_datetime_parsing", "literal_error", "value_error",
})


FIXED_SENTENCE = "invalid value"


def validation_detail(error: dict[str, Any]) -> dict[str, Any]:
    """One entry of a 422 body: `type`, `loc` and `msg`, with nothing taken from the request.

    `loc` keeps the kind of request part, list positions and names shaped like a field name. `msg` is
    Pydantic's own sentence for the error type, or the fixed sentence of a validator in this file; for a
    type whose sentence could quote the input it is replaced."""
    kind = str(error.get("type", "invalid"))
    loc: list[Any] = []
    for i, part in enumerate(error.get("loc", ())):
        if isinstance(part, int) or (i == 0 and part in REQUEST_PARTS) or (i > 0 and isinstance(part, str) and SCHEMA_NAME.fullmatch(part)):
            loc.append(part)
        else:
            loc.append("?")
    msg = str(error.get("msg") or FIXED_SENTENCE) if kind in SAFE_MESSAGE_TYPES else FIXED_SENTENCE
    return {"type": kind, "loc": loc, "msg": msg}


MemberId = Path(..., min_length=1, max_length=64, pattern=r"^[A-Za-z0-9-]+$")


PARTNER_DOWN: dict[int | str, dict[str, Any]] = {
    503: {
        "model": ErrorOut,
        "description": "Lab partner timed out or failed; retry later",
        "headers": {"Retry-After": {"description": "Seconds to wait before retrying", "schema": {"type": "integer"}}},
    }
}
SERVER_ERROR: dict[int | str, dict[str, Any]] = {500: {"model": ErrorOut, "description": "Unexpected server error; the body never carries the cause"}}
REJECTED: dict[int | str, dict[str, Any]] = {400: {"model": ErrorOut, "description": "Date outside the booking window, or not a bookable slot"}}


def create_app(
    store: Optional[Store] = None,
    faults: Optional[frozenset[str]] = None,
    partner: Optional[FakeLabPartner] = None,
    now: Optional[datetime] = None,
    feed_token: Optional[str] = None,
    test_controls: Optional[bool] = None,
    clock: Optional[Callable[[], datetime]] = None,
    policy: Optional[EscalationPolicy] = None,
    tiers: Optional[TierBook] = None,
) -> FastAPI:
    """`now` is the scheduler's fixed "now". `clock` drives critical-value escalation and the feed's
    arrival times; it defaults to the wall clock, and tests pass one they move by hand. `tiers`
    defaults to the catalog's critical tiers; tests pass one that fails, to show a failure holds."""
    store = store or seeded_store()
    faults = active_faults() if faults is None else faults
    partner = partner or FakeLabPartner()
    now = now or DEFAULT_NOW
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    scheduler = Scheduler(partner=partner, faults=faults, now=now)
    # Trace export goes through the attribute allowlist or does not happen (app/tracing.py).
    configure_export()
    api = FastAPI(
        title="tidewrack",
        version="0.1.0",
        description="A method a path does not serve answers 405 with an Allow header listing the methods it does.",
        responses=SERVER_ERROR,
        telemetry=TELEMETRY,
    )
    api.state.partner = partner
    api.state.scheduler = scheduler
    # The lab feed authenticates with a shared token. With none configured, a random one is
    # made per process, so the feed route is never open by default.
    api.state.feed_token = feed_token or os.environ.get("LRD_FEED_TOKEN") or secrets.token_urlsafe(32)
    metrics = Metrics(version=os.environ.get("LRD_VERSION", "dev"))
    clock = clock or utc_now
    consumer = FeedConsumer(store, faults, clock=clock)
    tier_book = tiers or TierBook(validate_details(details()), CATALOG.values())
    desk = EscalationDesk(store, consumer.versions, tier_book, policy or DEFAULT_POLICY, clock, faults, metrics.acknowledged)
    consumer.on_delivery = desk.on_delivery
    # Every critical value already stored is alerted now; the hold itself needs nothing done.
    desk.reconcile_all()
    gate = MemberGate(store, desk, consumer.versions, faults)
    api.state.feed = consumer
    api.state.member_gate = gate
    api.add_middleware(MetricsMiddleware, metrics=metrics)

    @api.middleware("http")
    async def health_data_headers(request: Request, call_next: Any) -> Response:
        """Refuse oversized bodies, and keep member health data out of shared and browser caches."""
        length = request.headers.get("content-length")
        # The lab feed is exempt: it dead-letters an oversized message so the lab can see it was refused.
        if request.method in ("POST", "PUT", "PATCH") and request.url.path.startswith("/members/") and length and length.isdigit() and int(length) > MAX_BODY_BYTES:
            return JSONResponse(status_code=413, content={"detail": f"body over {MAX_BODY_BYTES} bytes"}, headers=HEALTH_HEADERS)
        response: Response = await call_next(request)
        if request.url.path.startswith(HEALTH_DATA_PREFIXES):
            response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @api.get("/metrics", include_in_schema=False)
    def prometheus_metrics() -> Response:
        """Request counts and latency by route template, and the escalation gauges (app/metrics.py), for Prometheus.
        A scrape also alerts every critical value written into the store since the last one, by any path."""
        desk.reconcile_all()
        counts = desk.counts()
        metrics.set_escalations(counts.open, counts.overdue)
        body, content_type = metrics.render()
        return Response(content=body, media_type=content_type)

    @api.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        headers = dict(exc.headers or {})
        if exc.status_code == 405:
            # Starlette fills Allow from the first route matching the path. A path served
            # by two routes (GET and POST /appointments) needs every route's methods.
            methods: set[str] = set()
            for route in api.router.routes:
                match, _ = route.matches(request.scope)
                route_methods = getattr(route, "methods", None)
                if match is not Match.NONE and route_methods:
                    methods |= route_methods
            headers["Allow"] = ", ".join(sorted(methods))
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=headers)

    @api.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        # FastAPI's own 422 body repeats the rejected value in `input`, and `ctx` can carry it too. A header,
        # a path part or a booking body can contain member data, so the body says where the error is and what
        # kind it is, in the three fields the OpenAPI schema names, and repeats nothing the caller sent.
        return JSONResponse({"detail": [validation_detail(error) for error in exc.errors()]}, status_code=422)

    @api.exception_handler(Exception)
    async def server_error(request: Request, exc: Exception) -> JSONResponse:
        # A fixed body: an exception message can carry member data, so it stays in the server log.
        # Starlette answers this outside the middleware stack, so the headers are set here.
        return JSONResponse({"detail": "internal error"}, status_code=500, headers=HEALTH_HEADERS)

    def owned(member_id: str = MemberId, x_member_id: str = Header(..., min_length=1, max_length=64)) -> MemberView:
        view = gate.view_for(member_id, x_member_id)
        # Same 404 for "no such member" and "not yours" so ids can't be probed.
        if view is None:
            raise HTTPException(status_code=404, detail="member not found")
        return view

    @api.get("/members/{member_id}/results", response_model=list[ResultOut], responses=NOT_FOUND)
    def results(view: MemberView = Depends(owned)) -> list[ResultOut]:
        with span("results.load") as current:
            current.set_attribute("result.count", len(view.rows))
        out: list[ResultOut] = []
        for shown in view.rows:
            r = shown.row
            if shown.held:
                out.append(held_row(r))
                continue
            flag = shown_flag(r, faults, metrics.refusal_counter("results"))
            out.append(ResultOut(
                id=r["id"],
                quest_code=r["questBiomarkerId"],
                name=r["biomarkerName"],
                date_of_service=r["dateOfService"],
                display=display_for(r, faults),
                unit=r.get("measurementUnits"),
                reference_range=r.get("questReferenceRange"),
                flag=cast(Optional[Flag], flag),
                lab_out_of_range=r.get("testResultOutOfRange"),
                unjudged_reason=cast(Optional[UnjudgedReason], why_unjudged(r, flag, faults)),
                held=False,
            ))
        return out

    def held_row(r: dict[str, Any]) -> ResultOut:
        """The placeholder for a held result: which test it is and when it was drawn, nothing of its value."""
        return ResultOut(id=r["id"], quest_code=r["questBiomarkerId"], name=r["biomarkerName"], date_of_service=r["dateOfService"], display=None,
                         unit=None, reference_range=None, flag=None, lab_out_of_range=None, unjudged_reason=None, held=True)

    def version_out(shown: ShownVersion, replaced: bool) -> ResultVersionOut:
        values = {} if shown.held else shown.version.values
        return ResultVersionOut(
            version=shown.version.version,
            status=shown.version.status,
            display=values.get("testResult"),
            unit=values.get("measurementUnits"),
            reference_range=values.get("questReferenceRange"),
            held=shown.held,
            superseded=shown.held and replaced,
        )

    @api.get("/members/{member_id}/results/{result_id}/history", response_model=ResultHistoryOut, responses=NOT_FOUND)
    def result_history(
        result_id: str = Path(..., min_length=1, max_length=64, pattern=r"^[A-Za-z0-9-]+$"),
        view: MemberView = Depends(owned),
    ) -> ResultHistoryOut:
        """The result's current version and every version it replaced. A hidden result is not found. A held version is
        listed with its number and status and no value; an earlier held version is marked superseded."""
        history = gate.history(view, result_id)
        if history is None:
            raise HTTPException(status_code=404, detail="result not found")
        current, earlier = history
        return ResultHistoryOut(result_id=result_id, current=version_out(current, replaced=False), earlier=[version_out(v, replaced=True) for v in earlier])

    def feed_caller(x_feed_token: Optional[str] = Header(default=None, max_length=256)) -> None:
        if not x_feed_token or not hmac.compare_digest(x_feed_token.encode(), str(api.state.feed_token).encode()):
            raise HTTPException(status_code=401, detail="feed token missing or wrong")

    FEED_UNAUTHORIZED: dict[int | str, dict[str, Any]] = {401: {"model": ErrorOut, "description": "Feed token missing or wrong"}}

    @api.post(
        "/feed/lab-results",
        response_model=FeedOutcomeOut,
        status_code=202,
        responses=FEED_UNAUTHORIZED,
        openapi_extra={"requestBody": {"required": True, "content": {"application/json": {"schema": message_schema()}}}},
    )
    async def feed_lab_result(request: Request, _: None = Depends(feed_caller)) -> FeedOutcomeOut:
        """One lab result message. Always 202 once the caller is authenticated: a message that
        cannot be applied goes to the dead-letter list instead of being refused, as a queue consumer would."""
        body = await request.body()
        with span("feed.handle") as current:
            handled = consumer.handle(body)
            current.set_attribute("feed.outcome", handled.outcome)
        return FeedOutcomeOut(outcome=handled.outcome, message_id=handled.message_id, reason=handled.reason)

    @api.get("/feed/dead-letters", response_model=list[DeadLetterOut], responses=FEED_UNAUTHORIZED)
    def dead_letters(_: None = Depends(feed_caller)) -> list[DeadLetterOut]:
        return [DeadLetterOut(reason=d.reason, sha256=d.sha256) for d in list(consumer.dead_letters)]

    @api.get("/members/{member_id}/requisitions", response_model=list[Requisition], responses=NOT_FOUND)
    def requisitions(view: MemberView = Depends(owned)) -> list[dict[str, Any]]:
        """The member's requisitions in the member app's shape (contracts.member_app.Requisition).
        Results the member may not see, and results held for a clinician, are left out of each visit."""
        return list(view.requisitions)

    @api.get(
        "/members/{member_id}/action-plan",
        response_model=PlanOut,
        responses={**NOT_FOUND, 204: {"description": "Faulty behavior: no plan and no reason"}},
    )
    def action_plan(view: MemberView = Depends(owned)):
        plan = view.plan
        if "plan_no_content" in faults and plan.status == "blocked":
            return Response(status_code=204)  # variant selected by LRD_FAULTS: no body
        return PlanOut(status=cast(PlanStatus, plan.status), reason=plan.reason, reviewed_at=plan.reviewed_at)

    @api.get("/members/{member_id}/wearables/{metric}", response_model=WearableOut, responses=NOT_FOUND)
    def wearable(metric: Literal["hrv_sdnn", "resting_hr", "steps"], view: MemberView = Depends(owned)) -> WearableOut:
        series = view.wearables.get(metric)
        if series is None:
            raise HTTPException(status_code=404, detail="metric not found")
        s = wearable_summary(series, AS_OF, faults)
        return WearableOut(
            metric=s.metric,
            unit=s.unit,
            display_value=s.display_value,
            last_reading=s.last_reading,
            days_since_last_reading=s.days_since_last_reading,
            points=[Point(date=d, value=v) for d, v in s.points],
            window_days=s.window_days,
        )

    def known_lab(lab_id: str) -> Lab:
        lab = lab_by_id(lab_id)
        if lab is None:
            raise HTTPException(status_code=404, detail="lab not found")
        return lab

    def partner_down(exc: PartnerError) -> HTTPException:
        return HTTPException(status_code=503, detail=f"lab partner unavailable ({exc.kind})", headers={"Retry-After": "5"})

    def appointment_out(a) -> AppointmentOut:
        lab = known_lab(a.lab_id)
        return AppointmentOut(
            id=a.id,
            lab_id=a.lab_id,
            start=a.start.astimezone(lab.tz),
            label=slot_label(a.start, lab, faults),
            timezone=lab.timezone,
            confirmation=a.confirmation,
        )

    @api.get("/labs", response_model=list[LabOut])
    def labs() -> list[LabOut]:
        out = []
        for lab in LABS:
            first, last = scheduler.booking_window(lab)
            out.append(LabOut(id=lab.id, name=lab.name, timezone=lab.timezone, first_bookable=first, last_bookable=last))
        return out

    @api.get(
        "/members/{member_id}/slots",
        response_model=SlotsOut,
        responses={**NOT_FOUND, **PARTNER_DOWN, **REJECTED},
    )
    def slots(
        lab_id: str = Query(..., min_length=1, max_length=64, pattern=r"^[a-z0-9-]+$"),
        day: date = Query(..., alias="date"),
        _: MemberView = Depends(owned),
    ) -> SlotsOut:
        lab = known_lab(lab_id)
        problem = scheduler.validate_day(day, lab)
        if problem:
            raise HTTPException(status_code=400, detail=problem)
        try:
            starts = scheduler.list_slots(lab, day)
        except PartnerError as exc:
            raise partner_down(exc) from exc
        return SlotsOut(
            lab_id=lab.id,
            date=day,
            timezone=lab.timezone,
            slots=[SlotOut(start=s.astimezone(lab.tz), label=slot_label(s, lab, faults)) for s in starts],
        )

    @api.post(
        "/members/{member_id}/appointments",
        response_model=AppointmentOut,
        status_code=201,
        responses={
            201: {"headers": {"Idempotent-Replayed": {"description": "true when this answer replays an earlier booking with the same Idempotency-Key", "schema": {"type": "string", "enum": ["true"]}}}},
            **NOT_FOUND,
            **PARTNER_DOWN,
            **REJECTED,
            409: {"model": ErrorOut, "description": "Slot was taken after it was listed, the member already has a visit at that time, "
                                                    "or the Idempotency-Key belongs to a visit that was cancelled (nothing is booked)"},
            413: {"model": ErrorOut, "description": f"Body over {MAX_BODY_BYTES} bytes"},
            422: {"description": "Invalid body, or an Idempotency-Key already used for a different booking"},
        },
    )
    def book(
        body: BookIn,
        response: Response,
        view: MemberView = Depends(owned),
        idempotency_key: Optional[str] = Header(
            default=None, min_length=8, max_length=128, pattern=r"^[A-Za-z0-9-]+$",
            description="Send the same key when retrying one booking; the retry returns the first appointment and never books twice. "
                        "When that appointment was cancelled, the retry gets 409 and books nothing",
        ),
    ) -> AppointmentOut:
        lab = known_lab(body.lab_id)
        start = body.start.astimezone(timezone.utc)
        problem = scheduler.validate_day(start.astimezone(lab.tz).date(), lab)
        if problem:
            raise HTTPException(status_code=400, detail=problem)
        try:
            appt, replayed = scheduler.book_once(view.member_id, lab, start, idempotency_key)
        except KeyReused as exc:
            raise HTTPException(status_code=422, detail="this Idempotency-Key was used for a different booking") from exc
        except KeyForCancelledVisit as exc:
            raise HTTPException(status_code=409, detail="this Idempotency-Key belongs to a visit that was cancelled; book again with a new key") from exc
        except SlotTaken as exc:
            raise HTTPException(status_code=409, detail="slot no longer available") from exc
        except MemberBusy as exc:
            raise HTTPException(status_code=409, detail="you already have a visit at that time") from exc
        except SlotNotOffered as exc:
            raise HTTPException(status_code=400, detail="not a bookable slot for this lab") from exc
        except PartnerError as exc:
            raise partner_down(exc) from exc
        if replayed:
            response.headers["Idempotent-Replayed"] = "true"
        return appointment_out(appt)

    @api.get("/members/{member_id}/appointments", response_model=list[AppointmentOut], responses=NOT_FOUND)
    def appointments(view: MemberView = Depends(owned)) -> list[AppointmentOut]:
        return [appointment_out(a) for a in scheduler.for_member(view.member_id)]

    @api.delete(
        "/members/{member_id}/appointments/{appointment_id}",
        status_code=204,
        response_class=Response,
        responses={
            404: {"model": ErrorOut, "description": "Member or visit not found, not yours, or already cancelled"},
            **PARTNER_DOWN,
            400: {"model": ErrorOut, "description": "The visit has already started"},
        },
    )
    def cancel(
        appointment_id: str = Path(..., min_length=1, max_length=64, pattern=r"^[A-Za-z0-9-]+$"),
        view: MemberView = Depends(owned),
    ) -> Response:
        """Cancel one visit and release its slot at the lab partner. When the partner does not answer,
        the visit stays booked and the answer is 503."""
        try:
            scheduler.cancel(view.member_id, appointment_id)
        except AppointmentNotFound as exc:
            raise HTTPException(status_code=404, detail="visit not found") from exc
        except VisitStarted as exc:
            raise HTTPException(status_code=400, detail="the visit has already started") from exc
        except PartnerError as exc:
            raise partner_down(exc) from exc
        return Response(status_code=204)  # mutation: equivalent with response_class=Response and status_code=204, FastAPI turns a None return into the same empty 204; no dependency sets response headers to merge

    @api.get("/demo/members", response_model=list[DemoMemberOut])
    def demo_members() -> list[DemoMemberOut]:
        """Synthetic members for the demo page's picker. A production app would not list members."""
        return [DemoMemberOut(id=i, label=store.get(i).label) for i in store.ids()]  # type: ignore[union-attr]

    register_clinician_api(api, desk, store, faults)
    if test_controls or (test_controls is None and test_control_env()):
        register_test_controls(api, partner, scheduler)

    page_html = WEB_PAGE.read_text(encoding="utf-8")
    page_headers = page_security_headers(page_html)

    @api.get("/", response_class=HTMLResponse, include_in_schema=False)
    def page() -> HTMLResponse:
        return HTMLResponse(page_html, headers=page_headers)

    return api


def member_gate(api: FastAPI) -> MemberGate:
    """The gate a lab app built by create_app reads member results through, for another surface that serves them."""
    gate = getattr(api.state, "member_gate", None)
    if not isinstance(gate, MemberGate):
        raise TypeError("the app was not built by app.main.create_app: it has no member gate")
    return gate


WEB_PAGE = pathlib.Path(__file__).with_name("web") / "index.html"

_INLINE = re.compile(r"<(script|style)>(.*?)</\1>", re.DOTALL)


def page_security_headers(html: str) -> dict[str, str]:
    """Headers for the member page. The CSP allows only the page's own inline script and style,
    by hash, and fetches to this origin. A changed or injected script does not run, and no
    other site can frame the page."""
    hashes: dict[str, list[str]] = {"script": [], "style": []}
    for tag, body in _INLINE.findall(html):
        digest = base64.b64encode(hashlib.sha256(body.encode("utf-8")).digest()).decode("ascii")
        hashes[tag].append(f"'sha256-{digest}'")
    if not hashes["script"]:
        raise ValueError("member page has no inline script to allow")
    style_src = " ".join(hashes["style"]) or "'none'"
    policy = "; ".join(
        [
            "default-src 'none'",
            f"script-src {' '.join(hashes['script'])}",
            f"style-src {style_src}",
            "connect-src 'self'",
            "img-src 'self' data:",
            "base-uri 'none'",
            "form-action 'none'",
            "frame-ancestors 'none'",
        ]
    )
    return {
        "Content-Security-Policy": policy,
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
    }


app = create_app()
