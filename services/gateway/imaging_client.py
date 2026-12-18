"""The gateway's HTTP client for the imaging service.

Each attempt has its own timeout, and all attempts share one deadline, so a slow imaging
service cannot keep the member page waiting longer than `budget` seconds. Connection errors,
timeouts and 502/503/504 are retried with exponential backoff and jitter; any other status
is returned to the caller at once. Every attempt is a client span, and its W3C traceparent
goes in the request headers so the imaging service continues the same trace. The member the
gateway reads for goes in X-Member-Id, because the imaging service answers only the member
the studies belong to; the gateway has already checked its own caller against that id.

The response is checked against the fields the gateway reads (the consumer contract in
services/contracts/), so a renamed field is an imaging failure on this side and the page
degrades instead of showing blanks.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx2
from opentelemetry.trace import SpanKind, Tracer

from services.gateway.tracing import inject

RETRY_STATUS = frozenset({502, 503, 504})
MEMBER_HEADER = "X-Member-Id"
# The fields of a study the gateway reads. services/contracts/ records the same list for the provider.
STUDY_FIELDS = ("id", "modality", "modalityDisplay", "bodyRegion", "status", "performedAt", "findingsSummary", "version")


class ImagingUnavailable(Exception):
    """Imaging could not be read in time; the reason is safe to log."""


@dataclass
class RetryPolicy:
    attempts: int = 3
    base_delay: float = 0.1
    max_delay: float = 1.0
    attempt_timeout: float = 1.0
    budget: float = 2.5

    def delay(self, retry: int, rng: random.Random) -> float:
        """Equal jitter: half the exponential step, plus up to the other half at random."""
        step = min(self.max_delay, self.base_delay * (2**retry))
        return step / 2 + rng.random() * step / 2


@dataclass
class ImagingClient:
    base_url: str
    tracer: Tracer
    faults: frozenset[str] = frozenset()
    policy: RetryPolicy = field(default_factory=RetryPolicy)
    transport: Optional[httpx2.BaseTransport] = None
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    rng: random.Random = field(default_factory=lambda: random.Random(7))

    def __post_init__(self) -> None:
        self._http = httpx2.Client(base_url=self.base_url, transport=self.transport)

    def close(self) -> None:
        self._http.close()

    def studies(self, member_id: str) -> list[dict[str, Any]]:
        body = self._get(f"/members/{member_id}/studies", member_id)
        if not isinstance(body, list):
            raise ImagingUnavailable("contract: studies response is not a list")
        for study in body:
            missing = [f for f in STUDY_FIELDS if not isinstance(study, dict) or f not in study]
            if missing:
                raise ImagingUnavailable(f"contract: study missing {', '.join(missing)}")
        return body

    def _get(self, path: str, member_id: str) -> Any:
        attempts, no_wait = (10, True) if "retry_without_backoff" in self.faults else (self.policy.attempts, False)
        deadline = self.clock() + self.policy.budget
        last = "no attempt made"
        for attempt in range(attempts):
            left = deadline - self.clock()
            if left <= 0:
                raise ImagingUnavailable(f"deadline of {self.policy.budget}s spent after {attempt} attempt(s): {last}")
            with self.tracer.start_as_current_span(f"GET imaging {path.rsplit('/', 1)[-1]}", kind=SpanKind.CLIENT) as span:
                span.set_attribute("http.request.method", "GET")
                span.set_attribute("url.path", path)
                span.set_attribute("retry.attempt", attempt)
                headers: dict[str, str] = {MEMBER_HEADER: member_id}
                if "consumer_drops_traceparent" not in self.faults:
                    inject(headers)
                try:
                    response = self._http.get(path, headers=headers, timeout=min(self.policy.attempt_timeout, left))
                except httpx2.TimeoutException:
                    last = "timed out"
                except httpx2.TransportError as exc:
                    last = f"connection failed: {type(exc).__name__}"
                else:
                    span.set_attribute("http.response.status_code", response.status_code)
                    if response.status_code not in RETRY_STATUS:
                        if response.status_code != 200:
                            raise ImagingUnavailable(f"imaging answered {response.status_code}")
                        try:
                            return response.json()
                        except ValueError as exc:
                            raise ImagingUnavailable("imaging sent a body that is not JSON") from exc
                    last = f"imaging answered {response.status_code}"
            if attempt + 1 < attempts and not no_wait:
                self.sleep(min(self.policy.delay(attempt, self.rng), max(0.0, deadline - self.clock())))
        raise ImagingUnavailable(f"{attempts} attempt(s) failed: {last}")
