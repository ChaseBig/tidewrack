"""Lab feed delivery cases with their answer key.

Each case is a list of message bodies in the order the feed delivers them, plus what
the consumer must end with. The expected values are fixed when the case is built: the
case writes version n with value V, so "the newest version wins" is known by
construction and never computed by the code under test.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Optional

FEED_KEYS = ("questBiomarkerId", "biomarkerName", "dateOfService", "testResult", "measurementUnits", "questReferenceRange", "testResultOutOfRange")


@dataclass(frozen=True)
class FeedCase:
    name: str
    deliveries: list[bytes]
    outcomes: list[str]  # the consumer's outcome for each delivery, in order
    shown: Optional[str]  # the result text the member must see at the end
    earlier: list[tuple[int, Optional[str]]] = field(default_factory=list)  # (version, text) of each replaced version, oldest first
    current_version: int = 0
    dead_letters: int = 0


def message(member_id: str, requisition_id: str, base: dict[str, Any], *, message_id: str, version: int,
            status: str = "corrected", reported_at: Optional[str] = None, **changes: Any) -> bytes:
    """One feed message for `base` (a feed result row) with `changes` applied to its fields.

    `reported_at` is the time the lab issued this version. The app's consumer ignores it; the data
    pipeline derives the version from the status and this time, never from arrival.
    """
    result = {k: base.get(k) for k in FEED_KEYS}
    result.update(changes)
    body = {
        "message_id": message_id,
        "member_id": member_id,
        "requisition_id": requisition_id,
        "result_id": base["id"],
        "version": version,
        "status": status,
        "result": result,
    }
    if reported_at is not None:
        body["reported_at"] = reported_at
    return json.dumps(body).encode()


def issued_at(mid: str) -> str:
    """The lab issues the case messages a, b, c ... an hour apart, in that order."""
    return f"2026-07-17T{8 + ord(mid) - ord('a'):02d}:00:00Z"


def cases(member_id: str, requisition_id: str, finished: dict[str, Any], pending: dict[str, Any]) -> list[FeedCase]:
    """Delivery cases for one finished and one pending result of the same member.

    The finished result is seeded as version 1; the pending one as version 0.
    """
    rid = finished["id"]
    original = finished["testResult"]

    def m(mid: str, version: int, text: str, issued_with: Optional[str] = None) -> bytes:
        # Two messages that claim one version carry one report time: the lab issued that version once.
        return message(member_id, requisition_id, finished, message_id=f"{rid[:8]}-{mid}", version=version, status="corrected",
                       reported_at=issued_at(issued_with or mid), testResult=text, testResultOutOfRange=False)

    return [
        FeedCase("duplicate delivery applies once", [m("a", 2, "101.5"), m("a", 2, "101.5")],
                 ["applied", "duplicate"], "101.5", [(1, original)], 2),
        FeedCase("an older version delivered late is ignored", [m("c", 3, "103.5"), m("b", 2, "102.5")],
                 ["applied", "stale"], "103.5", [(1, original)], 3),
        FeedCase("the same version under a new message id is ignored", [m("d", 2, "104.5"), m("e", 2, "105.5", issued_with="d")],
                 ["applied", "stale"], "104.5", [(1, original)], 2),
        FeedCase("a correction replaces the final and keeps it in history", [m("f", 2, "106.5"), m("g", 3, "107.5")],
                 ["applied", "applied"], "107.5", [(1, original), (2, "106.5")], 3),
        FeedCase("a final for a pending result fills it with no history",
                 [message(member_id, requisition_id, pending, message_id=f"{pending['id'][:8]}-h", version=1, status="final",
                          reported_at=issued_at("h"), testResult="5.25", testResultOutOfRange=False)],
                 ["applied"], "5.25", [], 1),
    ]


def poison(member_id: str, requisition_id: str, finished: dict[str, Any]) -> list[tuple[bytes, str]]:
    """Messages that must go to the dead-letter list, each with the start of the reason it must carry."""
    def m(**changes: Any) -> dict[str, Any]:
        return json.loads(message(member_id, requisition_id, finished, message_id="poison-1", version=9, **changes))

    no_value = m(testResult=None)
    no_call = m()
    no_call["result"].pop("testResultOutOfRange")
    bad_version = m()
    bad_version["version"] = 0
    unknown_req = m()
    unknown_req["requisition_id"] = "no-such-requisition"
    unknown_member = m()
    unknown_member["member_id"] = "no-such-member"
    return [
        (b"{not json", "not JSON"),
        (b"[]", "schema"),
        (json.dumps(no_value).encode(), "schema: result.testResult"),
        (json.dumps(no_call).encode(), "schema: result.testResultOutOfRange"),
        (json.dumps(bad_version).encode(), "schema: version"),
        (json.dumps(unknown_req).encode(), "unroutable"),
        (json.dumps(unknown_member).encode(), "unroutable"),
        (b"x" * (64 * 1024 + 1), "too large"),
    ]
