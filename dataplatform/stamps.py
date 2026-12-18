"""The one text form every bronze timestamp has: UTC to the second, ending in `Z`."""

from __future__ import annotations

from datetime import datetime, timezone

STAMP = "%Y-%m-%dT%H:%M:%SZ"


def iso(when: datetime) -> str:
    """An aware datetime as a bronze timestamp."""
    return when.astimezone(timezone.utc).strftime(STAMP)
