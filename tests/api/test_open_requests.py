"""Which requests the agent eval waits for: a write to the app while it runs, and never a read or a test control."""

from __future__ import annotations

import asyncio

from starlette.types import Message, Receive, Scope, Send

from app.test_controls import CountOpenRequests, LockedCounter


def test_only_a_write_to_the_app_is_open_while_it_runs_and_no_read_or_test_control_is() -> None:
    """Mutant E14 counted test-control POSTs as open. The middleware alone, with an app that records the count it sees."""
    requests = LockedCounter()
    seen: list[tuple[str, str, int]] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        seen.append((scope.get("method", scope["type"]), scope.get("path", ""), requests.count))

    async def receive() -> Message:
        return {"type": "http.request"}

    async def send(message: Message) -> None:
        return None

    middleware = CountOpenRequests(app, requests)
    scopes: list[Scope] = [{"type": "http", "method": method, "path": path} for method, path in (
        ("POST", "/members/m1/appointments"), ("DELETE", "/members/m1/appointments/appt-0001"), ("GET", "/members/m1/appointments"),
        ("HEAD", "/members/m1/appointments"), ("OPTIONS", "/members/m1/appointments"), ("POST", "/_test/partner/take"),
        ("POST", "/_test/partner/delay-next"))]
    for scope in [*scopes, {"type": "lifespan"}]:
        asyncio.run(middleware(scope, receive, send))
    assert seen == [
        ("POST", "/members/m1/appointments", 1), ("DELETE", "/members/m1/appointments/appt-0001", 1),
        ("GET", "/members/m1/appointments", 0), ("HEAD", "/members/m1/appointments", 0), ("OPTIONS", "/members/m1/appointments", 0),
        ("POST", "/_test/partner/take", 0), ("POST", "/_test/partner/delay-next", 0), ("lifespan", "", 0),
    ]
    assert requests.count == 0
