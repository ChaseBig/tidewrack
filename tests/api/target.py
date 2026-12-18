"""The ports the check catalog (tests/api/checks.py) needs from the system under test.

A check talks to the API through `get` and `post`, and through three ports a running
service has to offer for the checks that change state: partner control (take a slot as
another patient, plan the partner's next failure, read who has a slot), the service's
clock, and the lab-feed token. Two adapters provide them:

- a FastAPI TestClient, in process, reading `app.state`;
- `HttpTarget`, over HTTP against a server the tests did not start, through the local-only
  routes in app/test_controls.py and a feed token the caller passes in.

The answer key always comes from the generator in the test process, never from the target.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional, Protocol

import httpx2


class PartnerPort(Protocol):
    fail_next: Optional[str]

    def take(self, lab_id: str, start: datetime, holder: str = "other-patient") -> None: ...

    def holder_of(self, lab_id: str, start: datetime) -> Optional[str]: ...


class HttpPartner:
    """Partner control over HTTP. Assigning fail_next plans the next failure on the server."""

    def __init__(self, http: httpx2.Client) -> None:
        self._http = http

    @property
    def fail_next(self) -> Optional[str]:
        return None  # the server clears it after one call; reading it back is not offered

    @fail_next.setter
    def fail_next(self, kind: Optional[str]) -> None:
        resp = self._http.post("/_test/partner/fail-next", json={"kind": kind})
        resp.raise_for_status()

    def take(self, lab_id: str, start: datetime, holder: str = "other-patient") -> None:
        self._http.post("/_test/partner/take", json={"lab_id": lab_id, "start": start.isoformat()}).raise_for_status()

    def holder_of(self, lab_id: str, start: datetime) -> Optional[str]:
        resp = self._http.get("/_test/partner/holder", params={"lab_id": lab_id, "start": start.isoformat()})
        resp.raise_for_status()
        holder: Optional[str] = resp.json()["holder"]
        return holder


class HttpTarget(httpx2.Client):
    """An httpx client for a running server, with the ports the catalog needs."""

    def __init__(self, base_url: str, feed_token: str, timeout: float = 10.0) -> None:
        super().__init__(base_url=base_url, timeout=timeout)
        self.partner: PartnerPort = HttpPartner(self)
        self.feed_token = feed_token

    def now(self) -> datetime:
        resp = self.get("/_test/clock")
        resp.raise_for_status()
        return datetime.fromisoformat(resp.json()["now"])


def partner_of(target: Any) -> PartnerPort:
    app = getattr(target, "app", None)
    port: PartnerPort = app.state.partner if app is not None else target.partner
    return port


def now_of(target: Any) -> datetime:
    app = getattr(target, "app", None)
    when: datetime = app.state.scheduler.now if app is not None else target.now()
    return when


def feed_token_of(target: Any) -> str:
    app = getattr(target, "app", None)
    return str(app.state.feed_token if app is not None else target.feed_token)
