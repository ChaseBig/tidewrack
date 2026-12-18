"""The member gateway: lab results and imaging studies for one member, side by side.

    IMAGING_URL=http://127.0.0.1:8081 uvicorn --factory services.gateway.app:from_environment --port 8080
    SVC_ENV=local SVC_FAULTS=imaging_down_breaks_labs uvicorn --factory services.gateway.app:from_environment

Labs come from a lab app (app.main.create_app) in this process, through its member gate
(app/member_view.py): the gateway holds no store of its own, and every lab row it serves went
through the same EscalationDesk.may_see as the lab app's member routes. A result the lab app
holds is a placeholder here too, and a clinician's release on that lab app shows it here too.
Started on its own (from_environment), the gateway builds its own lab app, whose clinician routes
it does not serve, so a critical value there stays held. Imaging comes from the .NET imaging
service over HTTP (services/gateway/imaging_client.py). When imaging is slow or down the page
still shows labs and says imaging is unavailable. With REDIS_URL set, a background thread
consumes imaging.study.finalized events into member notifications.

Callers identify themselves with X-Member-Id, as in app/main.py.
"""

from __future__ import annotations

import html
import os
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from typing import Any, Optional

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse
from opentelemetry.trace import SpanKind

from app.logic import display_for, shown_flag, why_unjudged
from app.main import create_app, member_gate
from app.member_view import MemberView
from services.gateway.events import Consumer, InMemoryStream, RedisStream, Stream
from services.gateway.faults import active_faults
from services.gateway.imaging_client import ImagingClient, ImagingUnavailable, RetryPolicy
from services.gateway.tracing import Tracing, extract

UNAVAILABLE_TEXT = "Imaging results are unavailable right now. Your lab results are below."
HELD_TEXT = "Being reviewed by a clinician"


def labs_for(view: MemberView, faults: frozenset[str] = frozenset()) -> list[dict[str, Any]]:
    """The member's lab results as the lab app's results endpoint shows them: a held result is a placeholder with no value."""
    if "gateway_shows_held_value" in faults:
        return [_lab_row(shown.row) for shown in view.rows]  # variant selected by SVC_FAULTS: the hold is not asked
    return [_placeholder(shown.row) if shown.held else _lab_row(shown.row) for shown in view.rows]


def _placeholder(r: dict[str, Any]) -> dict[str, Any]:
    """Which test a held result is, and nothing of its value, as on the lab app's held results row."""
    return {"id": r["id"], "name": r["biomarkerName"], "display": None, "unit": None, "flag": None, "lab_out_of_range": None, "unjudged_reason": None, "held": True}


def _lab_row(r: dict[str, Any]) -> dict[str, Any]:
    clean: frozenset[str] = frozenset()
    flag = shown_flag(r, clean)
    return {
        "id": r["id"],
        "name": r["biomarkerName"],
        "display": display_for(r, clean),
        "unit": r.get("measurementUnits"),
        "flag": flag,
        # The lab's own call, beside the flag as on the lab app's results row, so a result
        # the app cannot judge still says what the lab said.
        "lab_out_of_range": r.get("testResultOutOfRange"),
        # Why the flag is no_range or indeterminate, as on the lab app's results row, so a
        # consumer can pick the sentence for the lab's call that is true for the result.
        "unjudged_reason": why_unjudged(r, flag, clean),
        "held": False,
    }


def create_gateway(
    imaging_url: Optional[str] = None,
    faults: Optional[frozenset[str]] = None,
    lab: Optional[FastAPI] = None,
    client: Optional[ImagingClient] = None,
    stream: Optional[Stream] = None,
    env: Optional[str] = None,
    consume_in_background: bool = False,
    tracing: Optional[Tracing] = None,
) -> FastAPI:
    """`lab` is the lab app whose member gate decides every lab row; without one the gateway builds its own.
    `client` and `tracing` are for tests: pass both, built on the same tracer."""
    faults = active_faults() if faults is None else faults
    env = env if env is not None else os.environ.get("SVC_ENV", "production")
    gate = member_gate(lab or create_app())
    tracing = tracing or Tracing()
    imaging = client or ImagingClient(imaging_url or os.environ.get("IMAGING_URL", "http://127.0.0.1:8081"), tracing.tracer, faults, RetryPolicy())
    consumer = Consumer(stream or InMemoryStream(), tracing.tracer, faults)
    stop = threading.Event()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        worker = None
        if consume_in_background:
            worker = threading.Thread(target=_consume, args=(consumer, stop), name="event-consumer", daemon=True)
            worker.start()
        yield
        stop.set()
        if worker:
            worker.join(timeout=5)
        imaging.close()

    api = FastAPI(title="member-gateway", version="0.1.0", lifespan=lifespan)
    api.state.tracing = tracing
    api.state.consumer = consumer
    api.state.imaging = imaging

    def owned(member_id: str, x_member_id: str) -> MemberView:
        view = gate.view_for(member_id, x_member_id)
        if view is None:
            raise HTTPException(status_code=404, detail="member not found")
        return view

    def overview(request: Request, member_id: str, x_member_id: str) -> dict[str, Any]:
        view = owned(member_id, x_member_id)
        with tracing.tracer.start_as_current_span(f"{request.method} {request.url.path}", context=extract(request.headers), kind=SpanKind.SERVER):
            labs = labs_for(view, faults)
            try:
                imaging_part: dict[str, Any] = {"status": "ok", "studies": imaging.studies(member_id)}
            except ImagingUnavailable as exc:
                if "imaging_down_breaks_labs" in faults:
                    raise HTTPException(status_code=502, detail="imaging failed") from exc  # variant selected by SVC_FAULTS
                imaging_part = {"status": "unavailable", "reason": str(exc), "message": UNAVAILABLE_TEXT}
            return {"member_id": member_id, "labs": labs, "imaging": imaging_part}

    @api.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "service": "member-gateway"}

    @api.get("/members/{member_id}/overview")
    def overview_json(request: Request, member_id: str, x_member_id: str = Header(..., min_length=1, max_length=64)) -> dict[str, Any]:
        return overview(request, member_id, x_member_id)

    @api.get("/members/{member_id}/page", response_class=HTMLResponse)
    def page(request: Request, member_id: str, x_member_id: str = Header(..., min_length=1, max_length=64)) -> str:
        return render_page(overview(request, member_id, x_member_id))

    @api.get("/members/{member_id}/notifications")
    def notifications(member_id: str, x_member_id: str = Header(..., min_length=1, max_length=64)) -> list[dict[str, Any]]:
        owned(member_id, x_member_id)
        return [asdict(n) for n in consumer.for_member(member_id)]

    if env in ("local", "preview"):

        @api.get("/debug/spans")
        def spans() -> list[dict[str, Any]]:
            return tracing.spans()

        @api.post("/debug/reset")
        def reset() -> dict[str, bool]:
            tracing.clear()
            consumer.reset()
            return {"reset": True}

        @api.get("/debug/dead-letters")
        def dead_letters() -> list[dict[str, str]]:
            s = consumer.stream
            return s.dead_letters() if isinstance(s, RedisStream) else list(getattr(s, "dead", []))

    return api


def _consume(consumer: Consumer, stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            consumer.poll(count=10, block_ms=500)
        except Exception:  # the broker restarting must not kill the worker
            stop.wait(1.0)


def render_page(data: dict[str, Any]) -> str:
    rows = "".join(
        f"<tr><td>{html.escape(r['name'])}</td><td>{html.escape(HELD_TEXT if r['held'] else r['display'] or 'Pending')}</td><td>{html.escape(r['unit'] or '')}</td></tr>"
        for r in data["labs"]
    )
    imaging = data["imaging"]
    if imaging["status"] == "ok":
        items = "".join(
            f"<li>{html.escape(s['modalityDisplay'])} {html.escape(s['bodyRegion'])}: {html.escape(s['findingsSummary'] or 'Not final yet')}</li>"
            for s in imaging["studies"]
        )
        imaging_html = f"<ul id='imaging'>{items or '<li>No imaging studies.</li>'}</ul>"
    else:
        imaging_html = f"<p id='imaging' role='status'>{html.escape(imaging['message'])}</p>"
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'><title>Your results</title></head><body>"
        f"<h1>Your results</h1><h2>Imaging</h2>{imaging_html}<h2>Lab results</h2><table id='labs'>{rows}</table></body></html>"
    )


def from_environment() -> FastAPI:
    """For `uvicorn --factory services.gateway.app:from_environment`. Reads IMAGING_URL, REDIS_URL, SVC_ENV and SVC_FAULTS."""
    url = os.environ.get("REDIS_URL")
    stream: Optional[Stream] = RedisStream(url) if url else None
    return create_gateway(stream=stream, consume_in_background=stream is not None)
