"""scripts/critical_demo.py: the lines it prints, in order, and the exit code when the app or a fault is not as the oracle and the checks say."""

from __future__ import annotations

import importlib.util
import logging
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.api.critical_checks import FOLLOW_UP_AS_STORED, MIRROR

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("critical_demo", ROOT / "scripts" / "critical_demo.py")
assert SPEC and SPEC.loader
demo = importlib.util.module_from_spec(SPEC)
sys.modules["critical_demo"] = demo
SPEC.loader.exec_module(demo)

# The lines a reviewer reads, in the order the demo must print them. 107 critical values are held at startup: 37 for each
# of the two male members seeded with their critical results and 33 for the female one. Each later step opens the next id.
IN_ORDER = (
    "1. A critical value stored before the app started",
    "  14:00  107 critical values were in the store at startup; each got an alert to on-call at 14:00 (esc-0001 to esc-0107)",
    "  14:00  one is glucose 400 mg/dL: alert esc-0006, priority 1",
    "  14:00  member's results page, that glucose: placeholder, no value",
    "  14:00  member gateway's overview, that glucose: placeholder, no value (the gateway reads results through the lab app's gate)",
    "  14:00  its requisition is stored as status REVIEWED, reviewed true, dateTimeReviewed 2026-08-30T15:00:00Z, reviewingPhysician Synthetic Clinician",
    "  14:00  with 37 of its results held the member reads: status RESULTED, reviewed false, dateTimeReviewed null, reviewingPhysician null, allResultsAvailable false",
    "  14:00  and the member's action plan reads: awaiting_clinician_review, reviewed_at null",
    "2. The seeded results on both sides of each tier shape the catalog states",
    '  14:00  Hepatitis C RNA, priority 1 off, priority 2 the one word "DETECTED":',
    "           DETECTED withheld at priority 2, Detected withheld at priority 2, NOT DETECTED shown, NOT  DETECTED shown, "
    "POSITIVE withheld at priority 2 (unexpected_answer), NEGATIVE shown",
    "  14:00  HIV Ag/Ab Screen, priority 2 with three words:",
    "           REPEATEDLY REACTIVE withheld at priority 2, Repeatedly Reactive withheld at priority 2, REPEATEDLY  REACTIVE withheld at priority 2, "
    "NON-REACTIVE shown, EQUIVOCAL withheld at priority 2 (unexpected_answer)",
    '  14:00  Glucose, priority 1 with a low side "[,40]" and a high side "[400,]":',
    "           40 withheld at priority 1, 40.01 shown, <40 withheld at priority 1, <41 shown, 400 withheld at priority 1",
    '  14:00  Potassium, priority 1 open at its low cutoff "[,2.5)", priority 2 "[2.5,3]":',
    "           2.49 withheld at priority 1, 2.5 withheld at priority 2, 3 withheld at priority 2, 3.01 shown",
    '  14:00  Platelet Count, priority 2 "[0,20)", which starts at zero:',
    "           <5 withheld at priority 2, 19 withheld at priority 2, 20 shown, <=20 shown",
    '  14:00  Hemoglobin A1c, both flags off beside the list "[9,]":',
    "           9 shown, 12.5 shown, >17.1 shown",
    '  14:00  Ferritin, priority 2 "(1000,]" on the Male row; the Female row has no critical object:',
    "           the male member:   1000 shown, 1000.01 withheld at priority 2, >1000 withheld at priority 2",
    "           the female member: 1000 shown, 1000.01 shown, >1000 shown",
    "3. A censored value above the priority 1 cutoff",
    "  14:00  censored-glucose >512 arrives through the lab feed as version 1; alert esc-0108 to on-call: priority 1 (critical), deadline 14:30",
    "  14:00  outreach task opened (a to-do to contact the member, closed when the escalation closes)",
    "4. Acknowledge and release, each naming the version, in a second requisition that has no other result",
    "  14:00  the requisition as the member reads it, as stored, before anything arrives: "
    "status REVIEWED, reviewed true, dateTimeReviewed 2026-09-20T15:00:00Z, reviewingPhysician Synthetic Clinician, allResultsAvailable true",
    "  14:00  the requisition as the member reads it, while that result is held: "
    "status RESULTED, reviewed false, dateTimeReviewed null, reviewingPhysician null, allResultsAvailable false",
    "  14:12  clin-0001 acknowledges esc-0109 naming version 1, priority 2: accepted",
    "  14:15  clin-0001 releases esc-0109 naming version 1: accepted; the outreach task closes",
    "  14:15  member's results page, triglycerides: 333.25 mg/dL",
    "  14:15  the requisition as the member reads it, after the release: "
    "status REVIEWED, reviewed true, dateTimeReviewed 2026-11-11T14:15:00Z, reviewingPhysician Synthetic On-Call Clinician, allResultsAvailable true",
    "5. A released value rewritten outside the feed",
    "  14:17  a backfill rewrites that triglycerides row in the store to 912.5 and keeps version 1; no feed message, no alert yet",
    "  14:17  member's results page, triglycerides: placeholder, no value: a clinician is reviewing this result",
    "  14:17  a /metrics scrape: alert esc-0110 to on-call: priority 1, about version 1 with its new content; the release covered 333.25 only",
    "  14:17  the requisition as the member reads it, now that the rewritten row is held: "
    "status RESULTED, reviewed false, dateTimeReviewed null, reviewingPhysician null, allResultsAvailable false",
    "6. A worse correction after an acknowledgement",
    "  14:27  triglycerides-2 912.75 arrives through the lab feed as version 2; alert esc-0111 to on-call again: priority 1 (critical), deadline 14:57",
    "  14:27  clin-0001 releases esc-0111 naming version 1: refused with HTTP 409",
    "  14:27  member's results page, triglycerides-2: placeholder, no value: a clinician is reviewing this result",
    "  14:27  clin-0001 releases esc-0111 naming version 2: accepted; the outreach task closes",
    "  14:27  member's results page, triglycerides-2: 912.75 mg/dL",
    "7. History after a correction out of range",
    "  14:27  glucose 95.5 arrives through the lab feed as version 3; it is in no critical tier, so esc-0112 closes as corrected",
    "  14:27  member's history of that glucose: version 1: held (superseded), no value, version 2: held (superseded), no value, version 3: 95.5",
    "8. The action plan of a member seeded with nothing withheld",
    "  14:27  the action plan as the member reads it, before anything arrives: ready, reviewed_at 2026-08-30T15:00:00Z",
    "  14:27  their-glucose 437.25 arrives through the lab feed as version 1; alert esc-0113 to on-call: priority 1 (critical), deadline 14:57",
    "  14:27  the action plan as the member reads it, while that glucose is held: awaiting_clinician_review, reviewed_at null",
    "  14:31  clin-0001 releases esc-0113 naming version 1: accepted; the outreach task closes",
    "  14:31  the action plan as the member reads it, after the release: ready, reviewed_at 2026-11-11T14:31:00Z",
    "9. The tier reader fails (a second app, started fresh for this step, so its alert ids start again at esc-0108)",
    "  14:00  glucose 777.25 arrives through the lab feed as version 1; alert esc-0108 to on-call: priority 1 (desk_error), deadline 14:30",
    "  14:00  member's results page, glucose: placeholder, no value: a clinician is reviewing this result",
    "Every step matched the timeline oracle (oracles/escalation.py).",
    "10. Six planted faults, each run against the check written for it",
    "  critical_seeded_shown: seeded_critical_results_are_held_and_alerted went red",
    "  critical_history_after_correction: history_shows_no_unreleased_critical_version went red",
    "  critical_release_after_worsening: worse_correction_needs_a_new_acknowledgement went red",
    "  critical_release_covers_rewritten_row: a_released_row_rewritten_outside_the_feed_is_held_and_alerted went red",
    "  critical_requisition_reviewed_while_held: a_requisition_with_a_held_result_is_not_reviewed went red",
    "  critical_plan_reads_stored_review: the_action_plan_follows_the_hold went red",
)


def test_the_demo_prints_each_part_in_order(capsys: pytest.CaptureFixture[str]) -> None:
    assert demo.main() == 0
    lines = capsys.readouterr().out.splitlines()
    assert all(line in lines for line in IN_ORDER), [line for line in IN_ORDER if line not in lines]
    assert [lines.index(line) for line in IN_ORDER] == sorted(lines.index(line) for line in IN_ORDER)


def test_a_disagreement_with_the_oracle_fails_the_demo(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(demo.Run, "disagreements", lambda self: ["glucose at +0 min: held is False, the oracle says True"])
    assert demo.main() == 1
    assert "  glucose at +0 min: held is False, the oracle says True" in capsys.readouterr().out.splitlines()


def test_a_tier_read_from_the_wrong_sexs_row_fails_the_demo(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(demo.Page, "seen", lambda self, name, texts: "the same for both")
    assert demo.main() == 1
    assert "  Ferritin: the male member sees [the same for both] and the female member [the same for both]" in capsys.readouterr().out.splitlines()


def test_a_mirror_that_says_something_else_about_the_review_fails_the_demo(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    as_built = demo.Run.observed_reviews

    def mirror_keeps_the_stored_review(self: Any) -> Any:
        seen = as_built(self)
        return {**seen, MIRROR: {requisition: FOLLOW_UP_AS_STORED for requisition in seen[MIRROR]}}

    monkeypatch.setattr(demo.Run, "observed_reviews", mirror_keeps_the_stored_review)
    assert demo.main() == 1
    said = "status REVIEWED, reviewed true, dateTimeReviewed 2026-09-20T15:00:00Z, reviewingPhysician Synthetic Clinician, allResultsAvailable true"
    assert f"  /api/v1/requisitions says {said} about the requisition while that result is held" in capsys.readouterr().out.splitlines()


def test_a_fault_its_check_misses_fails_the_demo(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setitem(demo.CRITICAL_CHECKS, "seeded_critical_results_are_held_and_alerted", lambda faults: [])
    assert demo.main() == 1
    out = capsys.readouterr().out.splitlines()
    assert "  critical_seeded_shown: seeded_critical_results_are_held_and_alerted went GREEN" in out
    assert "  critical_seeded_shown left seeded_critical_results_are_held_and_alerted green" in out


def test_the_demo_leaves_logging_on_for_the_rest_of_the_process() -> None:
    # Code review 2, F1: the demo turned logging off for the whole pytest process, so the log-scanning checks
    # that ran after it in the same process read no lines.
    assert demo.main() == 0
    assert logging.root.manager.disable == logging.NOTSET
    assert logging.getLogger("app.escalation").isEnabledFor(logging.ERROR) is True
