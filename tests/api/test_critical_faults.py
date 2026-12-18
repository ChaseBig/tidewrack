"""Plant each critical-value fault and prove the matching checks catch it, and only those checks.

The table is typed by hand. A fault reaches every check that walks the path it breaks:
critical_p2_not_held shows every priority 2 value, so every check that sends one goes red, the
history of a corrected priority 2 result included, and so does the check of the seeded results,
19 of which a male member has at priority 2. A check that reads the history of a corrected
result catches critical_history_after_correction and critical_seeded_shown, because both leave an
earlier critical version shown. critical_censored_not_placed and critical_seeded_shown also change
how many seeded results are overdue, which the overdue check counts. The check of a released row
that a backfill rewrites reads the member's routes, the summary included, while a value is held
that no feed delivered, so it also catches critical_summary_shows_held_value and
critical_seeded_shown.

Every check that compares the app with the oracle also compares what the member's requisitions
say about review, so critical_requisition_reviewed_while_held turns all of those red: the seeded
requisition is stored as reviewed and has results held from the start. The two checks it leaves
green never ask the oracle. The check of a release reviewing a requisition has a priority 2 result
released by on-call and a priority 1 result released by the backup one minute past its deadline, so
it also catches critical_p2_not_held and critical_backup_one_window_late. A fault that shows seeded
results (critical_seeded_shown, critical_censored_not_placed, critical_p2_not_held) changes how
many of the member's results are held, which the check of the seeded requisition counts; and under
critical_seeded_shown a requisition whose only fed result was released reads as reviewed while the
oracle still has its seeded results held, which the roster check then reports.

Every check that compares the app with the oracle also compares each member's action plan, so
critical_plan_reads_stored_review turns the same checks red as the requisition fault, and the
check of the plan with them. That check sends a priority 2 result to a member seeded with nothing
held and restarts the app with both results released, so it also catches critical_p2_not_held and,
after the restart, critical_seeded_shown.

critical_unexpected_answer_shown shows the seeded hepatitis C RNA "POSITIVE" and HIV screen
"EQUIVOCAL" of each member with critical results: the seeded check finds them shown, and the check
of the seeded requisition counts two fewer held results than typed. Both wait at priority 2, whose
window outlasts the overdue check's 31 minutes, so that check does not see them.
"""

from __future__ import annotations

import pytest

from app.logic import CRITICAL_FAULTS, KNOWN_FAULTS, active_faults
from tests.api.critical_checks import CRITICAL_CHECKS, red_critical_checks

CATCHES: dict[str, tuple[str, ...]] = {
    "critical_p2_not_held": (
        "alert_deadline_runs_from_arrival", "correction_moves_the_escalation", "critical_result_is_held_on_the_results_page",
        "a_release_reviews_the_requisition_when_nothing_else_is_held", "a_requisition_with_a_held_result_is_not_reviewed",
        "held_value_reaches_no_member_surface", "hold_expiry_shows_the_value_only_after_the_policy_time", "overdue_alert_goes_to_the_backup",
        "seeded_critical_results_are_held_and_alerted", "the_action_plan_follows_the_hold", "worse_correction_needs_a_new_acknowledgement",
    ),
    "critical_summary_shows_held_value": ("a_released_row_rewritten_outside_the_feed_is_held_and_alerted", "held_value_reaches_no_member_surface"),
    "critical_correction_leaves_open": ("correction_moves_the_escalation", "history_shows_no_unreleased_critical_version"),
    "critical_value_in_log": ("desk_error_holds_the_value", "held_value_stays_out_of_logs_and_metrics"),
    "critical_duplicate_opens_alert": ("redelivery_opens_no_second_alert",),
    "critical_member_can_release": ("only_a_clinician_acknowledges_and_releases",),
    "critical_backup_one_window_late": ("a_release_reviews_the_requisition_when_nothing_else_is_held", "overdue_alert_goes_to_the_backup"),
    "critical_sweep_skips_priority_2": ("overdue_alert_goes_to_the_backup",),
    "critical_seeded_shown": (
        "a_release_reviews_the_requisition_when_nothing_else_is_held", "a_released_row_rewritten_outside_the_feed_is_held_and_alerted",
        "a_requisition_with_a_held_result_is_not_reviewed", "correction_moves_the_escalation", "history_shows_no_unreleased_critical_version",
        "hold_expiry_shows_the_value_only_after_the_policy_time", "only_a_clinician_acknowledges_and_releases", "overdue_alert_goes_to_the_backup",
        "seeded_critical_results_are_held_and_alerted", "the_action_plan_follows_the_hold", "worse_correction_needs_a_new_acknowledgement",
    ),
    "critical_history_after_correction": (
        "correction_moves_the_escalation", "history_shows_no_unreleased_critical_version", "worse_correction_needs_a_new_acknowledgement",
    ),
    "critical_release_after_worsening": ("worse_correction_needs_a_new_acknowledgement",),
    "critical_censored_not_placed": (
        "a_requisition_with_a_held_result_is_not_reviewed", "censored_critical_value_is_held", "overdue_alert_goes_to_the_backup",
        "seeded_critical_results_are_held_and_alerted",
    ),
    "critical_desk_error_shows_value": ("desk_error_holds_the_value",),
    "critical_release_covers_rewritten_row": ("a_released_row_rewritten_outside_the_feed_is_held_and_alerted",),
    "critical_requisition_reviewed_while_held": (
        "a_release_reviews_the_requisition_when_nothing_else_is_held", "a_released_row_rewritten_outside_the_feed_is_held_and_alerted",
        "a_requisition_with_a_held_result_is_not_reviewed", "alert_deadline_runs_from_arrival", "censored_critical_value_is_held",
        "correction_moves_the_escalation", "critical_result_is_held_on_the_results_page", "desk_error_holds_the_value",
        "held_value_reaches_no_member_surface", "history_shows_no_unreleased_critical_version", "hold_expiry_shows_the_value_only_after_the_policy_time",
        "only_a_clinician_acknowledges_and_releases", "overdue_alert_goes_to_the_backup", "redelivery_opens_no_second_alert",
        "the_action_plan_follows_the_hold", "worse_correction_needs_a_new_acknowledgement",
    ),
    "critical_plan_reads_stored_review": (
        "a_release_reviews_the_requisition_when_nothing_else_is_held", "a_released_row_rewritten_outside_the_feed_is_held_and_alerted",
        "a_requisition_with_a_held_result_is_not_reviewed", "alert_deadline_runs_from_arrival", "censored_critical_value_is_held",
        "correction_moves_the_escalation", "critical_result_is_held_on_the_results_page", "desk_error_holds_the_value",
        "held_value_reaches_no_member_surface", "history_shows_no_unreleased_critical_version", "hold_expiry_shows_the_value_only_after_the_policy_time",
        "only_a_clinician_acknowledges_and_releases", "overdue_alert_goes_to_the_backup", "redelivery_opens_no_second_alert",
        "the_action_plan_follows_the_hold", "worse_correction_needs_a_new_acknowledgement",
    ),
    "critical_unexpected_answer_shown": ("a_requisition_with_a_held_result_is_not_reviewed", "seeded_critical_results_are_held_and_alerted"),
}


def test_every_critical_fault_has_a_catching_check() -> None:
    assert set(CATCHES) == set(CRITICAL_FAULTS)
    assert all(set(checks) <= set(CRITICAL_CHECKS) for checks in CATCHES.values())


def test_every_critical_check_is_proven_by_a_fault() -> None:
    assert {c for checks in CATCHES.values() for c in checks} == set(CRITICAL_CHECKS)


def test_the_critical_faults_stay_out_of_the_list_ci_plants_under_the_browser_suite() -> None:
    assert not CRITICAL_FAULTS & KNOWN_FAULTS
    assert len(CRITICAL_FAULTS) == 17


def test_the_clean_app_passes_every_critical_check() -> None:
    assert red_critical_checks(frozenset()) == {}


@pytest.mark.parametrize("fault", sorted(CRITICAL_FAULTS))
def test_critical_fault_turns_exactly_its_checks_red(fault: str) -> None:
    red = red_critical_checks(frozenset({fault}))
    assert sorted(red) == sorted(CATCHES[fault]), {k: v[:3] for k, v in red.items()}


def test_a_critical_fault_is_planted_only_with_lrd_env_local(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LRD_FAULTS", "critical_p2_not_held")
    monkeypatch.setenv("LRD_ENV", "staging")
    with pytest.warns(RuntimeWarning, match="LRD_FAULTS ignored"):
        assert active_faults() == frozenset()
    monkeypatch.setenv("LRD_ENV", "local")
    assert active_faults() == frozenset({"critical_p2_not_held"})
