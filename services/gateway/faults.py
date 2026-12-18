"""Planted cross-service faults on the Python side, switched the same way as app/logic.py.

- consumer_drops_traceparent: the gateway calls imaging without the W3C traceparent header,
  so the imaging span starts a new trace and the hop cannot be followed.
- retry_without_backoff: a failing imaging call is retried ten times with no wait, the
  pattern that turns one slow dependency into a retry storm.
- imaging_down_breaks_labs: an imaging failure propagates and the whole member page fails,
  lab results included.
- consumer_not_idempotent: a redelivered finalized event creates a second notification.
- consumer_ignores_order: an older event that arrives late is applied over a newer one.
- poison_blocks_stream: a message that fails the event schema is neither acknowledged nor
  dead-lettered, so it is redelivered forever.
- gateway_shows_held_value: the gateway builds its lab rows without asking the lab app's member
  gate whether each one is held, so it shows a critical value the lab app holds for a clinician.

Two more live in the .NET imaging service (services/imaging-dotnet/src/Imaging.Api/Faults.cs):
provider_field_renamed and findings_before_final.

Off unless named in SVC_FAULTS and SVC_ENV is `local`.
"""

from __future__ import annotations

import os
import warnings
from typing import Optional

GATEWAY_FAULTS = frozenset(
    {
        "consumer_drops_traceparent",
        "retry_without_backoff",
        "imaging_down_breaks_labs",
        "consumer_not_idempotent",
        "consumer_ignores_order",
        "poison_blocks_stream",
        "gateway_shows_held_value",
    }
)
IMAGING_FAULTS = frozenset({"provider_field_renamed", "findings_before_final"})
KNOWN_SERVICE_FAULTS = GATEWAY_FAULTS | IMAGING_FAULTS


def active_faults(raw: Optional[str] = None) -> frozenset[str]:
    """Gateway fault names from `raw`, or from SVC_FAULTS when SVC_ENV is `local`."""
    if raw is None:
        text = os.environ.get("SVC_FAULTS", "")
        if text.strip() and os.environ.get("SVC_ENV") != "local":
            warnings.warn("SVC_FAULTS ignored: set SVC_ENV=local to plant faults", RuntimeWarning, stacklevel=2)
            return frozenset()
    else:
        text = raw
    names = frozenset(n.strip() for n in text.split(",") if n.strip())
    unknown = names - GATEWAY_FAULTS
    if unknown:
        raise ValueError(f"unknown gateway fault(s): {', '.join(sorted(unknown))}; known: {', '.join(sorted(GATEWAY_FAULTS))}")
    return names
