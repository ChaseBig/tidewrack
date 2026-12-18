"""Export spans with an attribute allowlist, so PHI never leaves the process in a trace.

app.tracing.configure_export calls install() when the environment asks for export. install()
puts the exporter behind AllowlistProcessor and nowhere else:

    provider.add_span_processor(AllowlistProcessor(BatchSpanProcessor(OTLPSpanExporter())))

FastAPI's server span records `url.path`, and `/members/<member id>/results` names the member.
This processor copies each finished span with only the attributes in EXPORT_ATTRIBUTES and
with event attributes and the status description removed (an exception message can quote a
value, and the SDK copies it into both), then hands the copy on.
It needs the OpenTelemetry SDK, and the OTLP HTTP exporter for "otlp"; both are in the serve extra.
The OTLP exporter reads its endpoint, headers and timeout from the OTEL_EXPORTER_OTLP_* variables.
Resource attributes (OTEL_SERVICE_NAME, OTEL_RESOURCE_ATTRIBUTES) are set by the deployment and
pass through unchanged, so no member data belongs in them.
"""

from __future__ import annotations

import threading
from typing import Optional

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.sdk.trace import Event, ReadableSpan, Span, SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter, SpanExporter
from opentelemetry.trace import Status

from app.tracing import ALLOWED_ATTRIBUTES

EXPORT_ATTRIBUTES = ALLOWED_ATTRIBUTES | {
    "http.request.method", "http.route", "http.response.status_code", "url.scheme",
    "server.address", "server.port", "network.protocol.version", "code.function.name",
}


class AllowlistProcessor(SpanProcessor):
    def __init__(self, inner: SpanProcessor) -> None:
        self.inner = inner

    def on_start(self, span: Span, parent_context: Optional[Context] = None) -> None:
        self.inner.on_start(span, parent_context)

    def on_end(self, span: ReadableSpan) -> None:
        kept = {k: v for k, v in (span.attributes or {}).items() if k in EXPORT_ATTRIBUTES}
        events = [Event(e.name, {}, e.timestamp) for e in span.events]
        self.inner.on_end(ReadableSpan(
            name=span.name, context=span.context, parent=span.parent, resource=span.resource, attributes=kept,
            events=events, links=span.links, kind=span.kind, status=Status(span.status.status_code), start_time=span.start_time,
            end_time=span.end_time, instrumentation_scope=span.instrumentation_scope,
        ))

    def shutdown(self) -> None:
        self.inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self.inner.force_flush(timeout_millis)


_LOCK = threading.Lock()
_installed: Optional[TracerProvider] = None


def exporter_for(kind: str) -> SpanExporter:
    """The exporter for "console" or "otlp". The OTLP one is imported here so "console" needs only the SDK."""
    if kind == "console":
        return ConsoleSpanExporter()
    if kind != "otlp":
        raise ValueError(f"unknown trace exporter {kind!r}")
    try:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    except ImportError as exc:
        raise RuntimeError(
            "OTLP trace export was requested but opentelemetry-exporter-otlp-proto-http is not installed; "
            "install the serve extra or set OTEL_TRACES_EXPORTER=none"
        ) from exc
    return OTLPSpanExporter()


def attach(provider: TracerProvider, exporter: SpanExporter) -> AllowlistProcessor:
    """Add exporter to provider behind the allowlist, batched, and return the processor that was added."""
    if not isinstance(provider, TracerProvider):
        raise TypeError("attach needs an SDK TracerProvider")
    processor = AllowlistProcessor(BatchSpanProcessor(exporter))
    provider.add_span_processor(processor)
    return processor


def install(kind: str) -> TracerProvider:
    """Make the allowlisted exporter the process's trace export, once. Later calls return the same provider.

    A missing exporter package raises, so a deployment that asks for traces and cannot send them
    fails at startup instead of running without them.
    """
    global _installed
    with _LOCK:
        if _installed is not None:
            return _installed
        exporter = exporter_for(kind)
        current = trace.get_tracer_provider()
        if isinstance(current, TracerProvider):
            provider = current
        else:
            provider = TracerProvider()
            trace.set_tracer_provider(provider)
        attach(provider, exporter)
        _installed = provider
        return provider
