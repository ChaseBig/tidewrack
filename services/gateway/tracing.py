"""OpenTelemetry for the gateway: one tracer provider per app, spans kept in memory.

Each gateway instance owns its provider instead of the global one, so tests can build many
apps side by side. The in-memory exporter is what /debug/spans serves in local and preview;
a deployed gateway would add an OTLP exporter here instead.
"""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from typing import Any, Optional

from opentelemetry.context import Context
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import Tracer
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

SERVICE_NAME = "member-gateway"
PROPAGATOR = TraceContextTextMapPropagator()


class Tracing:
    def __init__(self, service: str = SERVICE_NAME) -> None:
        self.exporter = InMemorySpanExporter()
        self.provider = TracerProvider(resource=Resource.create({"service.name": service}))
        self.provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        self.tracer: Tracer = self.provider.get_tracer(service)

    def spans(self) -> list[dict[str, Any]]:
        return [span_dict(s) for s in self.exporter.get_finished_spans()]

    def clear(self) -> None:
        self.exporter.clear()


def extract(headers: Mapping[str, str]) -> Context:
    """The caller's trace context from a W3C traceparent header, if any."""
    return PROPAGATOR.extract(carrier=dict(headers))


def inject(headers: MutableMapping[str, str]) -> None:
    """Write the current span's traceparent into outgoing headers."""
    PROPAGATOR.inject(carrier=headers)


def span_dict(span: ReadableSpan) -> dict[str, Any]:
    ctx = span.context
    parent: Optional[str] = format(span.parent.span_id, "016x") if span.parent else None
    return {
        "traceId": format(ctx.trace_id, "032x") if ctx else None,
        "spanId": format(ctx.span_id, "016x") if ctx else None,
        "parentSpanId": parent,
        "name": span.name,
        "kind": span.kind.name.lower(),
        "attributes": dict(span.attributes or {}),
    }
