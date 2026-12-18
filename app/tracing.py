"""OpenTelemetry spans for the demo API, with a rule that no span carries PHI.

FastAPI makes the server span for each request, named by its route template
("GET /members/{member_id}/results"), plus spans for dependencies and the endpoint. Work that
crosses a boundary gets a child span here: `partner.open_slots` and `partner.reserve` for the
lab partner, `feed.handle` for a lab result message, `results.load` for reading results.

The spans this module starts take only the attribute names in ALLOWED_ATTRIBUTES: lab ids,
counts and outcomes. FastAPI's own server span carries `url.path`, which names the member, so
the app has one export path: create_app calls configure_export, which reads the standard
OpenTelemetry variables and installs app.tracing_export.AllowlistProcessor in front of the
exporter. That processor drops every attribute not on its list.

FastAPI can also add an OTLP exporter by itself (FASTAPI_OTEL_AUTO_CONFIGURE=true). That exporter
would send `url.path` as recorded, so create_app passes TELEMETRY, which turns it off. TELEMETRY
also turns off FastAPI's telemetry logs, because they carry exception messages and stack traces,
and an exception message can quote a result.

tests/api/test_tracing.py checks the allowlist with an in-memory exporter.
tests/api/test_trace_export.py starts the app with export on and reads what leaves the process.

With no export variable set the app needs only the OpenTelemetry API and its spans are no-ops.

    OTEL_EXPORTER_OTLP_ENDPOINT=http://collector:4318 uvicorn app.main:app   # OTLP over HTTP
    OTEL_TRACES_EXPORTER=console uvicorn app.main:app                        # spans on stdout
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from contextlib import AbstractContextManager
from typing import Any, Optional

from fastapi.telemetry import TelemetryConfig
from opentelemetry import trace
from opentelemetry.trace import Span

TRACER_NAME = "lab-results-api"
ALLOWED_ATTRIBUTES = frozenset(
    {"http.request.method", "http.route", "http.response.status_code", "lab.id", "result.count", "feed.outcome", "partner.outcome"}
)

# Passed to FastAPI(telemetry=...). An explicit auto_configure value overrides the environment.
TELEMETRY: TelemetryConfig = {"auto_configure": False, "logs": False}
EXPORT_KINDS = ("otlp", "console")


def export_requested(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Which exporter the standard OpenTelemetry variables ask for: "otlp", "console" or None."""
    source = os.environ if env is None else env
    if source.get("OTEL_SDK_DISABLED", "").strip().lower() == "true":
        return None
    kind = (source.get("OTEL_TRACES_EXPORTER") or "otlp").strip().lower()
    if kind == "none":
        return None
    if kind not in EXPORT_KINDS:
        raise ValueError(f"OTEL_TRACES_EXPORTER={kind!r} is not supported; use one of {', '.join(EXPORT_KINDS)} or none")
    if kind == "console":
        return kind
    endpoint = source.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT") or source.get("OTEL_EXPORTER_OTLP_ENDPOINT")
    return kind if endpoint and endpoint.strip() else None


def configure_export(env: Optional[Mapping[str, str]] = None) -> bool:
    """Install the allowlisted exporter when the environment asks for one. True when export is on.

    The SDK is imported only here, so an app with no export variable set runs on the API alone.
    """
    kind = export_requested(env)
    if kind is None:
        return False
    from app.tracing_export import install

    install(kind)
    return True


def span(name: str, **attributes: Any) -> AbstractContextManager[Span]:
    unknown = set(attributes) - ALLOWED_ATTRIBUTES
    if unknown:
        raise ValueError(f"span attribute(s) not allowed: {', '.join(sorted(unknown))}")
    return trace.get_tracer(TRACER_NAME).start_as_current_span(name, attributes=attributes)
