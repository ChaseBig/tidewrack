"""Test-only controls for a running server: the partner-control and clock ports.

A check that runs over HTTP against a server it did not start cannot reach
`app.state.partner`. These routes give it the same hooks the in-process tests use:
take a slot as another patient, plan the partner's next failure or delay, read who
has a slot, and read the server's "now". The browser suite reads
ACTIVITY: every appointment id the scheduler has issued, cancelled ones included, to
find a visit a test booked during a run that no member holds afterwards, and the
count of open write requests, so that it grades only once none is open, and the count of
calls to the partner controls above, so that a test cannot change the partner unseen.

They are mounted only when `create_app(test_controls=True)` or when
LRD_TEST_CONTROLS=1 and LRD_ENV is `local` or unset. A deployed environment sets
LRD_ENV to its own name, so they cannot be switched on there. They are left out of
the OpenAPI document.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Literal, Optional

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field
from starlette.types import ASGIApp, Receive, Scope, Send

from app.scheduling import FakeLabPartner, Scheduler

PREFIX = "/_test"
ACTIVITY = f"{PREFIX}/activity"
_READ_ONLY_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def enabled_by_env() -> bool:
    return os.environ.get("LRD_TEST_CONTROLS") == "1" and os.environ.get("LRD_ENV") in (None, "", "local")


class FailNextIn(BaseModel):
    kind: Optional[Literal["timeout", "error", "timeout_after_commit"]] = Field(description="null clears a planned failure")


class TakeIn(BaseModel):
    lab_id: str
    start: datetime


class DelayNextIn(BaseModel):
    seconds: float = Field(gt=0, le=10, description="how long the partner's next call waits before it does anything")


class ActivityOut(BaseModel):
    open_requests: int = Field(description="requests that can change state, started and not yet answered")
    appointments: list[tuple[str, bool]] = Field(description="every appointment's id, in issue order, and whether it is cancelled")
    partner_control_calls: int = Field(description="times a test control changed the lab partner")


class LockedCounter:
    """A count that request threads change and read under one lock."""

    def __init__(self) -> None:
        self._count = 0
        self._lock = threading.Lock()

    @property
    def count(self) -> int:
        with self._lock:
            return self._count

    def add(self) -> None:
        with self._lock:
            self._count += 1

    @contextmanager
    def held(self) -> Iterator[None]:
        """One more for as long as the block runs."""
        self.add()
        try:
            yield
        finally:
            with self._lock:
                self._count -= 1


class CountOpenRequests:
    """ASGI middleware: every request that is not a read and not a test control is open from arrival to its answer.

    Pure ASGI rather than BaseHTTPMiddleware, so the count drops only when the route has returned:
    a sync route runs to the end in its worker thread even after the client has gone.
    """

    def __init__(self, app: ASGIApp, requests: LockedCounter) -> None:
        self.app = app
        self.requests = requests

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in _READ_ONLY_METHODS or scope["path"].startswith(PREFIX):
            await self.app(scope, receive, send)
            return
        with self.requests.held():
            await self.app(scope, receive, send)


def register(api: FastAPI, partner: FakeLabPartner, scheduler: Scheduler) -> None:
    requests = LockedCounter()  # writes started and not yet answered
    api.add_middleware(CountOpenRequests, requests=requests)
    # The browser suite checks visits; a partner change made through these controls during a run fails its task instead.
    partner_calls = LockedCounter()  # calls that changed the lab partner: its holds, or its next call

    @api.post(f"{PREFIX}/partner/fail-next", status_code=204, include_in_schema=False)
    def fail_next(body: FailNextIn) -> None:
        partner.fail_next = body.kind
        partner_calls.add()

    @api.post(f"{PREFIX}/partner/delay-next", status_code=204, include_in_schema=False)
    def delay_next(body: DelayNextIn) -> None:
        partner.delay_next = body.seconds
        partner_calls.add()

    @api.post(f"{PREFIX}/partner/take", status_code=204, include_in_schema=False)
    def take(body: TakeIn) -> None:
        if partner.lab(body.lab_id) is None:
            raise HTTPException(status_code=404, detail="lab not found")
        partner.take(body.lab_id, body.start)
        partner_calls.add()

    @api.get(f"{PREFIX}/partner/holder", include_in_schema=False)
    def holder(lab_id: str = Query(...), start: datetime = Query(...)) -> dict[str, Optional[str]]:
        return {"holder": partner.holder_of(lab_id, start)}

    @api.get(ACTIVITY, include_in_schema=False)
    def activity() -> ActivityOut:
        return ActivityOut(open_requests=requests.count, appointments=[(a.id, a.cancelled) for a in scheduler.appointments],
                           partner_control_calls=partner_calls.count)

    @api.get(f"{PREFIX}/clock", include_in_schema=False)
    def clock() -> dict[str, str]:
        return {"now": scheduler.now.isoformat()}
