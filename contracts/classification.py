"""Where a result sits against its reference range: the names the answer key states its calls in.

oracles/results.py returns these and generator/scenarios.py writes each scenario's expected call in
them. The enum holds names only and reads no text, so the generator can state an expected call
without loading the oracles, and the app, which imports the generator, loads none (ADR 0003).
"""

from __future__ import annotations

from enum import Enum


class Classification(str, Enum):
    IN_RANGE = "in_range"
    ABOVE = "above"
    BELOW = "below"
    QUALITATIVE_MATCH = "qualitative_match"
    QUALITATIVE_MISMATCH = "qualitative_mismatch"
    NO_RANGE = "no_range"
    INDETERMINATE = "indeterminate"
