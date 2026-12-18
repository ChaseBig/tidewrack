"""Trace export as a deployment runs it: the app in its own process, export switched on by the
standard OpenTelemetry variables, and a local HTTP server standing in for the collector.

tests/api/test_tracing.py checks the allowlist processor against an in-memory exporter that the
test wires up itself. These cases check that the app installs that processor without help, and
that the bytes leaving the process name no member. One case points the same collector at a bare
FastAPI app with FastAPI's own OTLP export turned on, where the member id does arrive; that is
the leak the app closes, and it shows the collector here would see one.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import ConsoleSpanExporter
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.tracing import configure_export, export_requested
from app.tracing_export import AllowlistProcessor, attach, exporter_for

ROOT = Path(__file__).resolve().parents[2]
ROUTE = b"/members/{member_id}/results"

# Reads one member's results from the app and prints the identifiers a trace must not carry.
APP_SESSION = """
import json, sys
from fastapi.testclient import TestClient
from app.main import app
with TestClient(app) as client:
    member = next(m["id"] for m in client.get("/demo/members").json() if m["label"] == "reviewed")
    response = client.get(f"/members/{member}/results", headers={"X-Member-Id": member})
    assert response.status_code == 200, response.status_code
    missing = client.get(f"/members/{member}/results/not-a-result/history", headers={"X-Member-Id": member})
    print(json.dumps({"member": member, "results": [r["id"] for r in response.json()], "missing": missing.status_code}), file=sys.stderr)
"""

# The same route shape on a bare FastAPI app that lets FastAPI configure OTLP export by itself.
BARE_SESSION = """
import json, sys
from fastapi import FastAPI
from fastapi.testclient import TestClient
api = FastAPI(telemetry={"auto_configure": True})
@api.get("/members/{member_id}/results")
def results(member_id: str) -> list[str]:
    return []
member = "87751d4c-1b2a-4c3d-9e8f-0a1b2c3d4e5f"
with TestClient(api) as client:
    assert client.get(f"/members/{member}/results").status_code == 200
print(json.dumps({"member": member, "results": [], "missing": 0}), file=sys.stderr)
"""


class Collector:
    """Keeps every POST body by path."""

    def __init__(self) -> None:
        self.posts: list[tuple[str, bytes]] = []
        collector = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802  (http.server's method name)
                length = int(self.headers.get("content-length") or 0)
                collector.posts.append((self.path, self.rfile.read(length)))
                self.send_response(200)
                self.send_header("content-length", "0")
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002  (http.server's signature)
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def bodies(self, path: str) -> bytes:
        return b"".join(body for posted, body in self.posts if posted == path)


@pytest.fixture
def collector() -> Iterator[Collector]:
    c = Collector()
    c.thread.start()
    try:
        yield c
    finally:
        c.server.shutdown()
        c.server.server_close()
        c.thread.join(timeout=10)


def run_session(code: str, extra_env: dict[str, str]) -> tuple[dict[str, object], str]:
    """Run code in a fresh interpreter. Returns the JSON line it printed on stderr, and its stdout."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OTEL_", "FASTAPI_OTEL_"))}
    env |= {"LRD_ENV": "local", "LRD_FAULTS": "", "LRD_TEST_CONTROLS": "1", "OTEL_BSP_SCHEDULE_DELAY": "200"} | extra_env
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
    line = next(text for text in reversed(done.stderr.splitlines()) if text.startswith("{"))
    return json.loads(line), done.stdout


def test_the_app_exports_spans_through_the_allowlist_when_an_otlp_endpoint_is_set(collector: Collector) -> None:
    # FASTAPI_OTEL_AUTO_CONFIGURE=true is what a deployment guide for FastAPI says to set. The app must not obey it.
    seen, _ = run_session(APP_SESSION, {"OTEL_EXPORTER_OTLP_ENDPOINT": collector.url, "FASTAPI_OTEL_AUTO_CONFIGURE": "true"})
    traces = collector.bodies("/v1/traces")
    assert traces, f"no trace export arrived; posts: {[path for path, _ in collector.posts]}"
    assert ROUTE in traces and b"results.load" in traces
    member, results = str(seen["member"]), [str(r) for r in seen["results"]]  # type: ignore[union-attr]
    assert len(member) >= 8 and len(results) >= 5 and seen["missing"] == 404
    everything = b"".join(body for _, body in collector.posts)
    assert member.encode() not in everything
    assert [r for r in results if r.encode() in everything] == []
    assert b"url.path" not in everything and b"not-a-result" not in everything
    assert {path for path, _ in collector.posts} == {"/v1/traces"}, "only spans leave the process: no telemetry logs"


def test_fastapis_own_otlp_export_would_send_the_member_id(collector: Collector) -> None:
    seen, _ = run_session(BARE_SESSION, {"OTEL_EXPORTER_OTLP_ENDPOINT": collector.url})
    traces = collector.bodies("/v1/traces")
    assert ROUTE in traces
    assert str(seen["member"]).encode() in traces and b"url.path" in traces


def test_console_export_prints_route_templates_and_no_member_id() -> None:
    seen, stdout = run_session(APP_SESSION, {"OTEL_TRACES_EXPORTER": "console"})
    assert '"name": "GET /members/{member_id}/results"' in stdout and '"result.count"' in stdout
    assert str(seen["member"]) not in stdout and "url.path" not in stdout


def test_nothing_is_exported_without_an_export_variable(collector: Collector) -> None:
    _, stdout = run_session(APP_SESSION, {})
    assert collector.posts == [] and "trace_id" not in stdout


def test_a_trace_export_that_cannot_be_honored_stops_the_app_at_startup() -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("OTEL_")} | {"OTEL_TRACES_EXPORTER": "zipkin", "LRD_ENV": "local"}
    done = subprocess.run([sys.executable, "-c", "import app.main"], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    assert done.returncode != 0 and "OTEL_TRACES_EXPORTER='zipkin' is not supported" in done.stderr


@pytest.mark.parametrize(("env", "expected"), [
    ({}, None),
    ({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318"}, "otlp"),
    ({"OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://collector:4318/v1/traces"}, "otlp"),
    ({"OTEL_EXPORTER_OTLP_ENDPOINT": "   "}, None),
    ({"OTEL_TRACES_EXPORTER": "otlp"}, None),
    ({"OTEL_TRACES_EXPORTER": " Console "}, "console"),
    ({"OTEL_TRACES_EXPORTER": "none", "OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318"}, None),
    ({"OTEL_SDK_DISABLED": "TRUE", "OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318"}, None),
    ({"OTEL_SDK_DISABLED": "false", "OTEL_TRACES_EXPORTER": "console"}, "console"),
])
def test_the_standard_variables_choose_the_exporter(env: dict[str, str], expected: str | None) -> None:
    assert export_requested(env) == expected
    if expected is None:
        assert configure_export(env) is False


def test_an_unsupported_exporter_name_is_an_error() -> None:
    with pytest.raises(ValueError, match="zipkin"):
        export_requested({"OTEL_TRACES_EXPORTER": "zipkin"})
    with pytest.raises(ValueError, match="unknown trace exporter"):
        exporter_for("zipkin")


def test_attach_puts_the_exporter_behind_the_allowlist() -> None:
    provider = TracerProvider(shutdown_on_exit=False)
    exporter = InMemorySpanExporter()
    processor = attach(provider, exporter)
    assert isinstance(processor, AllowlistProcessor)
    with provider.get_tracer("test").start_as_current_span("GET /x", attributes={"url.path": "/members/m1/results", "http.route": "/x"}):
        pass
    assert provider.force_flush(5000)
    (exported,) = exporter.get_finished_spans()
    assert dict(exported.attributes or {}) == {"http.route": "/x"}
    provider.shutdown()
    with pytest.raises(TypeError):
        attach(object(), exporter)  # type: ignore[arg-type]


def test_exporter_for_builds_both_kinds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:9")
    assert isinstance(exporter_for("console"), ConsoleSpanExporter)
    otlp = exporter_for("otlp")
    assert type(otlp).__name__ == "OTLPSpanExporter"
    otlp.shutdown()


def test_install_attaches_the_allowlist_to_the_sdk_provider_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from app import tracing_export

    provider = TracerProvider(shutdown_on_exit=False)
    exporter = InMemorySpanExporter()
    monkeypatch.setattr(tracing_export, "_installed", None)
    monkeypatch.setattr(tracing_export, "exporter_for", lambda kind: exporter)
    monkeypatch.setattr(tracing_export.trace, "get_tracer_provider", lambda: provider)

    assert tracing_export.install("console") is provider
    assert tracing_export.install("console") is provider  # the second call adds nothing
    with provider.get_tracer("test").start_as_current_span("GET /x", attributes={"url.path": "/members/m1/results", "http.route": "/x"}):
        pass
    assert provider.force_flush(5000)
    (exported,) = exporter.get_finished_spans()  # one span, so one processor
    assert dict(exported.attributes or {}) == {"http.route": "/x"}
    provider.shutdown()


def test_install_makes_an_sdk_provider_when_the_process_has_none(monkeypatch: pytest.MonkeyPatch) -> None:
    from app import tracing_export

    registered: list[TracerProvider] = []
    monkeypatch.setattr(tracing_export, "_installed", None)
    monkeypatch.setattr(tracing_export, "exporter_for", lambda kind: InMemorySpanExporter())
    monkeypatch.setattr(tracing_export.trace, "get_tracer_provider", lambda: object())
    monkeypatch.setattr(tracing_export.trace, "set_tracer_provider", registered.append)

    provider = tracing_export.install("console")
    assert isinstance(provider, TracerProvider)
    assert registered == [provider]
    provider.shutdown()


def test_otlp_export_without_the_exporter_package_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "opentelemetry.exporter.otlp.proto.http.trace_exporter", None)
    with pytest.raises(RuntimeError, match="not installed"):
        exporter_for("otlp")
