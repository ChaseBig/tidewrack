"""What the generator knows that the system under test must not: the answer key per result.

Shared by the member-app generator (the store format), the results-record builder and the
FHIR R4 export. Nothing here is written into a payload.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

# Fictional names only. The tests fail if anything outside this list appears.
GIVEN_NAMES = ("Avery", "Jordan", "Riley", "Casey", "Morgan", "Quinn", "Rowan", "Sage")
FAMILY_NAMES = ("Testwell", "Samplefield", "Mockridge", "Fixturer", "Stubbins", "Dummond")


@dataclass(frozen=True)
class Expectation:
    result_id: str
    biomarker: str
    scenario: str
    expected: Optional[str]
    critical: bool
    pending: bool
    unit_missing: bool
    display: Optional[str]          # the result text a member must see; None while pending
    unit: Optional[str]             # the unit a member must see beside it; None when the lab sent none
    reference_range: Optional[str]  # the range text a member must see; None when the lab gave none
    held: bool                      # held for a clinician from the start: the oracle places the text in a critical tier


def stored_text(value: float) -> str:
    """The text of a number as the generator writes it into a payload: every digit, no exponent.

    Written from Python's shortest round-trip repr, not from the app's formatter, so a
    formatting bug in the app does not move the answer key with it.
    """
    text = repr(float(value))
    if "e" in text or "E" in text:
        raise ValueError(f"{value!r} would be shown in exponent form; pick a fixture value without one")
    return text[:-2] if text.endswith(".0") else text
