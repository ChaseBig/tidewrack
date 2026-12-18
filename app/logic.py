"""Business logic for the demo API, with switchable planted faults.

Each fault reproduces a class of bug a lab-results app can have:

- plan_no_content: the action plan returns 204 when no plan exists, and the
  client shows "waiting for clinician" even though review is done.
- blank_summary: a wearable metric with plenty of readings ships an empty
  summary value, so the tile renders blank.
- naive_censor: a censored result such as "<20" is compared as the bare
  number 20, so an in-range value is flagged out of range.
- wearable_unit_swapped: resting heart rate is labeled "ms" instead of "bpm".
- display_reformatted: the results page drops a trailing zero the lab sent,
  so "5.40" is shown as "5.4".

Three more live in app/scheduling.py (stale_slot, tz_shift,
booking_retry_not_idempotent) and one in app/ingest.py
(ingest_last_write_wins).

Seventeen more, on critical-value escalation, are in CRITICAL_FAULTS below.

Faults are off unless named in LRD_FAULTS (comma-separated) and LRD_ENV is
`local`. Any other LRD_ENV, or none, ignores LRD_FAULTS and warns, so a deployed
environment cannot be started with a planted bug by accident.
"""

from __future__ import annotations

import logging
import os
import re
import warnings
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Callable, Optional

from app.flagging import (
    INDETERMINATE,
    NO_RANGE,
    Reading,
    Reference,
    UnreadableText,
    judge,
    mark_disagrees,
    read_range,
    read_result,
    says_no_range,
)
from app.store import MemberRecord, RequisitionState
from generator.wearables import Series

log = logging.getLogger(__name__)

KNOWN_FAULTS = frozenset(
    {
        "plan_no_content",
        "blank_summary",
        "naive_censor",
        "stale_slot",
        "tz_shift",
        "wearable_unit_swapped",
        "display_reformatted",
        "ingest_last_write_wins",
        "booking_retry_not_idempotent",
    }
)

# Faults on critical-value escalation, planted through LRD_FAULTS like the ones above. Each is a bug
# a team building this ships:
#
# - critical_p2_not_held: only priority 1 results are held, so a priority 2 value shows at once.
# - critical_correction_leaves_open: a correction out of the critical range is ignored, so the
#   escalation stays open and the corrected value stays held.
# - critical_value_in_log: the log line for a new escalation carries the result text.
# - critical_duplicate_opens_alert: a redelivered feed message opens a second escalation.
# - critical_member_can_release: the release route lets the member who owns the result release it
#   (app/clinician_api.py).
# - critical_backup_one_window_late: the overdue sweep adds the window to a deadline that already
#   has it, so the backup hears one window late.
# - critical_sweep_skips_priority_2: the overdue sweep looks at priority 1 only.
# - critical_seeded_shown: the hold comes from an escalation the feed opened, not from the value, so
#   a critical value stored before the app started, or written by a backfill, is shown and nobody
#   is alerted.
# - critical_history_after_correction: only the current version is held, so once a correction ends
#   the hold the history route shows the critical versions nobody released (app/member_view.py).
# - critical_release_after_worsening: a critical correction of an acknowledged escalation keeps the
#   acknowledgement, so a release shows a worse value nobody acknowledged and nobody is alerted.
# - critical_censored_not_placed: a censored value (">512") is placed in no tier (app/critical_tiers.py).
# - critical_desk_error_shows_value: an exception while placing a result is taken for "not
#   critical", so the value shows and nobody is alerted.
# - critical_release_covers_rewritten_row: a release is keyed by the version number alone, so a
#   released row rewritten outside the feed (a backfill) shows its new value and nobody is alerted.
# - critical_requisition_reviewed_while_held: a requisition keeps its stored review fields while one
#   of its results is held, so the member reads "reviewed", a date and a physician beside "a
#   clinician is reviewing this result" (app/member_view.py).
# - critical_plan_reads_stored_review: the action plan is built from the stored requisitions, so it reads
#   "ready" with the stored review time while the requisition route says not reviewed (app/member_view.py).
# - critical_unexpected_answer_shown: an answer in words that no word tier names and no range prints ("POSITIVE" against
#   the tier "DETECTED", "EQUIVOCAL" for an HIV screen) is shown, as if the list were all the app knows (app/critical_tiers.py).
#
# They are kept out of KNOWN_FAULTS on purpose. CI plants every name in KNOWN_FAULTS under the
# browser suite and tests/api/test_api.py and fails when either stays green, and most of these
# change nothing a seeded member's page shows. Their own table is CATCHES in
# tests/api/test_critical_faults.py; scripts/fault_demo.py prints it and writes it for the release check.
CRITICAL_FAULTS = frozenset(
    {
        "critical_p2_not_held",
        "critical_correction_leaves_open",
        "critical_value_in_log",
        "critical_duplicate_opens_alert",
        "critical_member_can_release",
        "critical_backup_one_window_late",
        "critical_sweep_skips_priority_2",
        "critical_seeded_shown",
        "critical_history_after_correction",
        "critical_release_after_worsening",
        "critical_censored_not_placed",
        "critical_desk_error_shows_value",
        "critical_release_covers_rewritten_row",
        "critical_requisition_reviewed_while_held",
        "critical_plan_reads_stored_review",
        "critical_unexpected_answer_shown",
    }
)
PLANTABLE_FAULTS = KNOWN_FAULTS | CRITICAL_FAULTS


def active_faults(raw: Optional[str] = None) -> frozenset[str]:
    """Fault names from `raw`, or from LRD_FAULTS when LRD_ENV is `local`. Explicit `raw` is always honored."""
    if raw is None:
        text = os.environ.get("LRD_FAULTS", "")
        if text.strip() and os.environ.get("LRD_ENV") != "local":
            warnings.warn("LRD_FAULTS ignored: set LRD_ENV=local to plant faults", RuntimeWarning, stacklevel=2)
            return frozenset()
    else:
        text = raw
    names = frozenset(n.strip() for n in text.split(",") if n.strip())
    unknown = names - PLANTABLE_FAULTS
    if unknown:
        raise ValueError(f"unknown fault(s): {', '.join(sorted(unknown))}; known: {', '.join(sorted(PLANTABLE_FAULTS))}")
    return names


def plain_number(value: float) -> str:
    """Every digit of a stored number, in plain notation, with no trailing zeros.

    `:g` keeps six significant digits and switches to exponent form, so 1234.567 was
    shown as 1234.57 and 2500000 as 2.5e+06. A lab value must read back as stored.
    """
    text = format(Decimal(repr(float(value))), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def display_of(result: dict[str, Any]) -> Optional[str]:
    """The result text exactly as the lab sent it ("<20", "5.4", "NEGATIVE"); None while pending."""
    text = result.get("testResult")
    if text is not None and not isinstance(text, str):
        raise TypeError(f"result {result.get('id')!r}: testResult must be text, got {type(text).__name__}")
    return text


_NUMBER_TEXT = re.compile(r"(<=|>=|<|>)?(-?\d+(?:\.\d+)?)")


def display_for(result: dict[str, Any], faults: frozenset[str]) -> Optional[str]:
    """The result text the results page shows. Clean, this is the lab's text unchanged."""
    shown = display_of(result)
    if shown is not None and "display_reformatted" in faults:
        match = _NUMBER_TEXT.fullmatch(shown)
        if match:
            shown = f"{match.group(1) or ''}{plain_number(float(match.group(2)))}"  # variant selected by LRD_FAULTS: "5.40" shown as "5.4"
    return shown


def shown_results(record: MemberRecord) -> list[dict[str, Any]]:
    """Results the member may see. A result the results record marks visible: false never
    reaches the results page."""
    return [r for r in record.results if r["id"] not in record.hidden_result_ids]


def visible_payload(record: MemberRecord, held: frozenset[str]) -> list[dict[str, Any]]:
    """The member's requisitions with every hidden result, and every result held for a clinician, left out of each visit."""
    withheld = record.hidden_result_ids | held
    return [
        {**req, "visits": [{**v, "biomarkerResults": [r for r in v["biomarkerResults"] if r["id"] not in withheld]} for v in req["visits"]]}
        for req in record.payload
    ]


def result_flag(result: dict[str, Any], faults: frozenset[str]) -> Optional[str]:
    """Classification label for one biomarker result, or None while pending.

    Judged from the result text and the Quest reference range, not from the lab's own
    testResultOutOfRange, so the two can be checked against each other. The reading is
    done by app/flagging.py, which is written apart from the answer key in oracles/.

    Text the reader cannot read raises UnreadableText here, as the answer key refuses it on
    its side, and tests/api/test_flag_differential.py compares the two on that as well. The
    results page call shown_flag below, which never raises it.
    """
    shown = display_of(result)
    if shown is None:
        return None
    reading, reference = _reading_and_range(shown, result, faults)
    return judge(reading, reference)


def _reading_and_range(shown: str, result: dict[str, Any], faults: frozenset[str]) -> tuple[Reading, Reference]:
    reference = read_range(result.get("questReferenceRange"))
    reading = read_result(shown)
    if "naive_censor" in faults and reading.number is not None and reference.kind == "numeric":
        reading = reading.as_bare_number()  # variant selected by LRD_FAULTS: compare the bare number
    return reading, reference


# Why a finished result has the flag no_range or indeterminate. The results row carries one of
# these in unjudged_reason, and the page choose their sentence for the lab's
# call from it, so that neither names a range the lab did not send or says a range cannot
# confirm what it does confirm.
NO_RANGE_SENT = "no_range"  # the lab sent no range, or range text that only says there is none; whatever the result text is
MARK_CONFLICT = "mark_conflict"  # the number was compared with the range and the lab's mark beside it disagrees
NOT_PLACED = "not_placed"  # a range is printed, and the app could not read the result or the range, or place one against the other


def why_unjudged(result: dict[str, Any], flag: Optional[str], faults: frozenset[str]) -> Optional[str]:
    """Which of the three reasons above applies; None for every other flag and while pending.

    `flag` is what shown_flag returned for the same result. "TNP" and "1,200" with no range are
    flagged indeterminate and not no_range, because the result is read before the range is
    looked at, and they still get NO_RANGE_SENT here: a review on 2026-12-09 found the page
    saying "the range printed here" beside "None given". Range text that itself says there is
    no range ("None given", "Not Estab.", "N/A"; app.flagging.says_no_range has the list) is
    flagged indeterminate too, because the reader and the answer key both refuse it as a range,
    and it gets NO_RANGE_SENT here: a second review that day found the same sentence beside it.
    """
    shown = display_of(result)
    if shown is None or flag not in (NO_RANGE, INDETERMINATE):
        return None
    try:
        if says_no_range(result.get("questReferenceRange")):
            return NO_RANGE_SENT
        reading, reference = _reading_and_range(shown, result, faults)
        return MARK_CONFLICT if mark_disagrees(reading, reference) else NOT_PLACED
    except (UnreadableText, ArithmeticError):
        return NOT_PLACED  # shown_flag has logged and counted this refusal already


def shown_flag(result: dict[str, Any], faults: frozenset[str], on_refusal: Optional[Callable[[], None]] = None) -> Optional[str]:
    """The flag the results page give one result, or None while pending.

    A result or range the reader cannot read ("5.4 mg/dL", "1,200", "Not Estab.", "N/A") is
    indeterminate. The page still shows the text as the lab sent it, and the member's other
    results still load. Before 2026-12-07 one such row made the whole results page and the
    page answer 500.

    Each refusal is logged and, when the caller passes `on_refusal`, counted (app/metrics.py).
    The log line carries the reader's reason, which is one of its own fixed sentences, and
    the lab's code for the test when the code is at most 10 digits. Any other code is logged
    as "not printable", because the feed takes free text in that field and a name or a date
    would fit a looser pattern. The line carries no result text, no range text and no member id.

    Arithmetic the reader cannot do is treated the same way. The reader refuses a number
    above 1e12 before it computes with it, and this second catch is for a case nobody has
    found yet: until 2026-12-08 the text "1e1000000" raised decimal.Overflow from here and
    the whole page answered 500.
    The lab's own call for the result travels beside the flag in the row's lab_out_of_range,
    so a result the lab marked out of range is never shown as only "can't tell". why_unjudged
    below gives the reason that goes with it.
    """
    try:
        return result_flag(result, faults)
    except (UnreadableText, ArithmeticError) as refusal:
        reason = str(refusal) if isinstance(refusal, UnreadableText) else "a number the reader cannot compute with"
        log.warning("lab text not read: %s (%s)", reason, printable_lab_code(result.get("questBiomarkerId")))
        if on_refusal is not None:
            on_refusal()
        return INDETERMINATE


_LAB_CODE = re.compile(r"[0-9]{1,10}")


def printable_lab_code(code: Any) -> str:
    """The lab's code for a log line, or a fixed phrase when the code is not short and plain."""
    if isinstance(code, str) and _LAB_CODE.fullmatch(code):
        return f"lab code {code}"
    return "lab code not printable"


@dataclass(frozen=True)
class Plan:
    status: str
    reason: Optional[str]
    reviewed_at: Optional[datetime]


def plan_for(record: MemberRecord) -> Plan:
    """The action-plan state, derived from the record's requisitions.

    Any requisition not yet reviewed keeps the plan in an awaiting state, whatever its
    dates: a new order with no collection date is still the newest work in flight.
    Samples still at the lab come before results waiting on a clinician.

    A member route never passes the stored record: app/member_view.py passes it with its
    requisitions as the member reads them, so a requisition with a result held for a
    clinician counts here as resulted and not reviewed.
    """
    if not record.requisitions:
        return Plan("no_tests", "No lab orders yet.", None)
    states = {r.state for r in record.requisitions}
    if states & {RequisitionState.ORDERED, RequisitionState.COLLECTED}:
        return Plan("awaiting_results", "Your samples are with the lab.", None)
    if RequisitionState.RESULTED in states:
        return Plan("awaiting_clinician_review", "A clinician is reviewing your results.", None)
    reviewed_at = max(r.reviewed_at for r in record.requisitions if r.reviewed_at is not None)
    if record.incomplete_questionnaire_sections:
        sections = ", ".join(s.replace("_", " ") for s in record.incomplete_questionnaire_sections)
        return Plan("blocked", f"Finish your {sections} to generate your plan.", reviewed_at)
    return Plan("ready", None, reviewed_at)


@dataclass(frozen=True)
class WearableSummary:
    metric: str
    unit: str
    display_value: str
    last_reading: Optional[date]
    days_since_last_reading: Optional[int]
    points: list[tuple[date, Optional[float]]]
    window_days: int


WINDOW_DAYS = 7  # the wearable summary averages the 7 calendar days ending on last_reading; a day with no reading is left out


def wearable_summary(series: Series, as_of: date, faults: frozenset[str]) -> WearableSummary:
    last = series.last_reading
    if last is None:
        display = ""
    elif "blank_summary" in faults:
        display = ""  # variant selected by LRD_FAULTS: empty summary
    else:
        avg = series.window_average(last, WINDOW_DAYS)
        display = f"{avg:.0f}" if series.metric == "steps" else f"{avg:.1f}"
    unit = series.unit
    if "wearable_unit_swapped" in faults and series.metric == "resting_hr":
        unit = "ms"  # variant selected by LRD_FAULTS: resting heart rate labeled in milliseconds
    return WearableSummary(
        metric=series.metric,
        unit=unit,
        display_value=display,
        last_reading=last,
        days_since_last_reading=(as_of - last).days if last else None,
        points=list(series.points),
        window_days=WINDOW_DAYS,
    )
