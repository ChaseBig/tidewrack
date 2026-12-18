"""Prometheus metrics for the API, served at /metrics.

Two series feed the post-promotion error-rate analysis in deploy/analysis-templates.yaml:

- http_requests_total{method, route, status}: one count per response.
- http_request_duration_seconds{method, route}: latency histogram.

`route` is the route template, such as /members/{member_id}/results. The raw path is never
read, so a member id cannot end up in a label. A request that matches no route is counted
under `unmatched`. `method` is one of GET, HEAD, POST, PUT, PATCH, DELETE and OPTIONS, matched
case-sensitively as HTTP does; any other method the caller sends is counted as `other`, so the
caller's text never reaches a label and junk methods add at most one series. `status` is the
code the app sent. lab_results_build_info{version} reports LRD_VERSION, so a deploy can
check which build a Service is serving.

lab_results_unreadable_text_total{surface} counts each time the results page ("results") was built with a result whose text or range the reader refused
(app.logic.shown_flag). The count is per row served, so one such result adds one on every
page load. It has no label that comes from the member or from the text.

Three series cover critical-value escalation (app/escalation.py). They carry no label at all.
/metrics answers without auth, and a member who sees a placeholder could otherwise read the
priority of their own held result off a per-priority series in a quiet system; no member id or
result value can reach one either. The priority of each escalation is on the clinician routes.

- lab_results_critical_escalations_open: escalations alerted or acknowledged.
- lab_results_critical_escalations_overdue: open escalations nobody acknowledged by their deadline.
- lab_results_critical_time_to_acknowledge_seconds: from the alert to the acknowledgement,
  observed once per acknowledgement.

The two gauges are set from the escalation desk each time /metrics is read.

Each app gets its own registry, so tests can build many apps in one process.
"""

from __future__ import annotations

import time
from typing import Any, Callable

from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Gauge, Histogram, generate_latest
from starlette.types import ASGIApp, Message, Receive, Scope, Send

UNMATCHED = "unmatched"
OTHER_METHOD = "other"
KNOWN_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
# Seconds: one minute up to a day, around the acknowledgement windows a medical team is likely to set.
ACKNOWLEDGE_BUCKETS = (60, 300, 900, 1800, 3600, 7200, 14400, 28800, 86400)


class Metrics:
    def __init__(self, version: str) -> None:
        self.registry = CollectorRegistry()
        self.requests = Counter(
            "http_requests", "Responses served, by route template and status code", ["method", "route", "status"], registry=self.registry
        )
        self.latency = Histogram(
            "http_request_duration_seconds", "Time to serve a request, by route template", ["method", "route"], registry=self.registry
        )
        self.unreadable_text = Counter(
            "lab_results_unreadable_text", "Rows served whose result or range text the reader refused, by surface", ["surface"], registry=self.registry
        )
        self.critical_open = Gauge("lab_results_critical_escalations_open", "Critical-value escalations alerted or acknowledged", registry=self.registry)
        self.critical_overdue = Gauge(
            "lab_results_critical_escalations_overdue", "Open critical-value escalations nobody acknowledged by their deadline", registry=self.registry
        )
        self.critical_time_to_acknowledge = Histogram(
            "lab_results_critical_time_to_acknowledge_seconds",
            "From a critical-value alert to a clinician's acknowledgement",
            buckets=ACKNOWLEDGE_BUCKETS,
            registry=self.registry,
        )
        Gauge("lab_results_build_info", "The build this process runs (LRD_VERSION)", ["version"], registry=self.registry).labels(
            version=version
        ).set(1)

    def refusal_counter(self, surface: str) -> Callable[[], None]:
        """What app.logic.shown_flag calls when the reader refuses a text. `surface` is a fixed name."""
        return self.unreadable_text.labels(surface=surface).inc

    def acknowledged(self, seconds: float) -> None:
        """What the escalation desk calls on each acknowledgement."""
        self.critical_time_to_acknowledge.observe(seconds)

    def set_escalations(self, open_count: int, overdue: int) -> None:
        self.critical_open.set(open_count)
        self.critical_overdue.set(overdue)

    def render(self) -> tuple[bytes, str]:
        return generate_latest(self.registry), CONTENT_TYPE_LATEST


def route_template(scope: Scope) -> str:
    """The template of the route that served the request. Never the raw path."""
    route: Any = scope.get("route")
    if route is None and "endpoint" in scope:
        # Plain Starlette routes (/openapi.json, /docs) set only the endpoint on the scope.
        router: Any = getattr(scope.get("app"), "router", None)
        route = next((r for r in getattr(router, "routes", []) if getattr(r, "endpoint", None) is scope["endpoint"]), None)
    template = getattr(route, "path_format", None)
    return template if isinstance(template, str) else UNMATCHED


def method_label(scope: Scope) -> str:
    """The request method if it is a standard one, else `other`. HTTP methods are case-sensitive."""
    method = scope.get("method")
    return method if method in KNOWN_METHODS else OTHER_METHOD


class MetricsMiddleware:
    """Pure ASGI, so the route the router picked is on the scope when the response ends."""

    def __init__(self, app: ASGIApp, metrics: Metrics) -> None:
        self.app = app
        self.metrics = metrics

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        status = 500
        start = time.perf_counter()

        async def record_status(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, record_status)
        finally:
            route = route_template(scope)
            method = method_label(scope)
            self.metrics.requests.labels(method=method, route=route, status=str(status)).inc()
            self.metrics.latency.labels(method=method, route=route).observe(time.perf_counter() - start)
