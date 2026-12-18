"""The escalation timeline oracle, one rule per test. Every expected state, time and text is written out here."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

import pytest

from oracles.critical import CriticalRule
from oracles.escalation import (
    Acknowledge,
    Delivery,
    Event,
    Expected,
    Plan,
    Policy,
    Read,
    Release,
    Review,
    Role,
    Seed,
    Start,
    StoreWrite,
    Timeline,
    expected_at,
    plan_of,
    reviews_at,
)

T0 = datetime(2026, 11, 11, 14, 0, tzinfo=timezone.utc)
GLUCOSE = CriticalRule("97339417", "Glucose", "mg/dL", ("[400,]",), ("[250,400)",))
RULES = {"97339417": {"All": GLUCOSE}}
POLICY = Policy(acknowledge_within={1: timedelta(minutes=30), 2: timedelta(minutes=120)})
SEEDS = {"r": Seed(member="m1", requisition="q1", sex="Male", code="97339417", name="Glucose", text=None, unit=None)}
CATALOG_NAMES = {"97339417": "Glucose", "12345678": "Ferritin"}


def at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


def arrive(
    minutes: float, text: str, version: int = 1, message_id: str = "", unit: Optional[str] = "mg/dL", code: str = "97339417", name: str = "Glucose"
) -> Delivery:
    return Delivery(at(minutes), "r", message_id or f"m-{version}", version, text, unit, code, name)


def ack(minutes: float, version: int = 1, tier: int = 1, role: Role = "on-call") -> Acknowledge:
    return Acknowledge(at(minutes), "r", role, version, tier)


ON_CALL, BACKUP = ("Avery", "Oncall"), ("Blake", "Backup")


def release(minutes: float, version: int = 1, role: Role = "on-call", result: str = "r") -> Release:
    return Release(at(minutes), result, role, version, BACKUP if role == "backup" else ON_CALL)


def write(minutes: float, text: str, unit: Optional[str] = "mg/dL", code: str = "97339417") -> StoreWrite:
    return StoreWrite(at(minutes), "r", text, unit, code)


def state(events: list[Event], minutes: float, policy: Policy = POLICY, seeds: Optional[dict[str, Seed]] = None, failing: frozenset[str] = frozenset()) -> Expected:
    timeline = Timeline(policy, RULES, CATALOG_NAMES, seeds or SEEDS, failing)
    return expected_at(timeline, [Start(T0), *events], at(minutes))["r"]


def test_a_priority_1_value_opens_an_alert_with_the_priority_1_deadline_and_is_held() -> None:
    assert state([arrive(0, "437.25")], 0) == Expected(
        state="alerted", tier=1, cause="critical", opened_at=at(0), deadline=at(30), alerts=(("on-call", at(0)),), backup_alerted=False,
        escalations=1, held=True, member_sees=None, history=((1, None),),
    )


def test_a_priority_2_value_gets_the_priority_2_deadline() -> None:
    got = state([arrive(5, "263.75")], 5)
    assert (got.tier, got.deadline, got.held) == (2, at(125), True)


def test_a_value_in_no_tier_opens_nothing_and_is_shown() -> None:
    assert state([arrive(0, "95.5")], 0) == Expected(
        state="none", tier=None, cause=None, opened_at=None, deadline=None, alerts=(), backup_alerted=False, escalations=0, held=False,
        member_sees="95.5", history=((1, "95.5"),),
    )


def test_a_critical_value_stored_before_the_start_is_alerted_at_the_start_and_held() -> None:
    seeds = {"r": Seed(member="m1", requisition="q1", sex="Male", code="97339417", name="Glucose", text="400", unit="mg/dL")}
    got = state([], 10, seeds=seeds)
    assert (got.state, got.opened_at, got.held, got.history) == ("alerted", at(0), True, ((1, None),))


def test_an_acknowledgement_at_the_deadline_is_in_time_and_one_second_later_is_not() -> None:
    on_time = state([arrive(0, "437.25"), ack(30)], 60)
    late = state([arrive(0, "437.25"), Acknowledge(at(30) + timedelta(seconds=1), "r", "on-call", 1, 1)], 60)
    assert (on_time.state, on_time.backup_alerted) == ("acknowledged", False)
    assert (late.state, late.backup_alerted, late.alerts[-1]) == ("acknowledged", True, ("backup", at(30) + timedelta(seconds=1)))


def test_the_backup_is_alerted_at_the_first_read_after_the_deadline() -> None:
    events: list[Event] = [arrive(0, "437.25"), Read(at(30)), Read(at(45))]
    assert state(events[:2], 30).backup_alerted is False
    assert state(events, 50).alerts == (("on-call", at(0)), ("backup", at(45)))


def test_release_after_acknowledgement_shows_the_value() -> None:
    got = state([arrive(0, "437.25"), ack(10), release(20)], 20)
    assert (got.state, got.held, got.member_sees, got.history) == ("released", False, "437.25", ((1, "437.25"),))


def test_release_before_acknowledgement_is_refused_and_the_value_stays_held() -> None:
    got = state([arrive(0, "437.25"), release(5)], 5)
    assert (got.state, got.held, got.member_sees) == ("alerted", True, None)


@pytest.mark.parametrize(("version", "tier"), [(1, 2), (2, 1)])
def test_an_acknowledgement_of_another_version_or_priority_is_refused(version: int, tier: int) -> None:
    assert state([arrive(0, "437.25"), ack(1, version, tier)], 1).state == "alerted"


def test_the_backup_may_act_only_after_the_backup_was_alerted() -> None:
    early = state([arrive(0, "437.25"), ack(10, role="backup")], 10)
    late = state([arrive(0, "437.25"), ack(31, role="backup"), release(32, role="backup")], 32)
    assert (early.state, late.state, late.member_sees) == ("alerted", "released", "437.25")


def test_a_correction_out_of_every_tier_closes_the_escalation_and_hides_every_unreleased_critical_version() -> None:
    got = state([arrive(0, "437.25"), arrive(1, "612.5", version=2), arrive(2, "95.5", version=3)], 2)
    assert (got.state, got.held, got.member_sees, got.escalations, got.history) == ("corrected", False, "95.5", 1, ((1, None), (2, None), (3, "95.5")))


def test_a_correction_from_priority_2_to_1_alerts_again_and_takes_the_earlier_deadline() -> None:
    got = state([arrive(0, "263.75"), arrive(10, "437.25", version=2)], 10)
    assert (got.state, got.tier, got.deadline, got.alerts, got.escalations) == ("alerted", 1, at(40), (("on-call", at(0)), ("on-call", at(10))), 1)


def test_a_correction_from_priority_1_to_2_keeps_the_priority_1_deadline() -> None:
    got = state([arrive(0, "437.25"), arrive(1, "263.75", version=2)], 1)
    assert (got.tier, got.deadline) == (2, at(30))


def test_a_critical_correction_after_an_acknowledgement_needs_a_new_one() -> None:
    events: list[Event] = [arrive(0, "263.75"), ack(5, 1, 2), arrive(10, "437.25", version=2), release(11, 1), release(12, 2)]
    got = state(events, 12)
    assert (got.state, got.tier, got.deadline, got.held) == ("alerted", 1, at(40), True)
    after = state([*events, ack(13, 2, 1), release(14, 2)], 14)
    assert (after.state, after.member_sees, after.history) == ("released", "437.25", ((1, None), (2, "437.25")))


def test_a_duplicate_message_and_a_stale_version_change_nothing() -> None:
    events: list[Event] = [arrive(0, "437.25", version=2, message_id="a"), arrive(1, "437.25", version=2, message_id="a"), arrive(2, "95.5", version=1, message_id="b")]
    got = state(events, 2)
    assert (got.state, got.escalations, got.held, got.history) == ("alerted", 1, True, ((2, None),))


@pytest.mark.parametrize(("text", "unit", "code", "placed"), [
    (">512", "mg/dL", "97339417", (1, "critical")),
    ("<20", "mg/dL", "97339417", None),
    ("1,437.25", "mg/dL", "97339417", (1, "unreadable")),
    ("25", "mmol/L", "97339417", (1, "other_unit")),
    ("612", "mg/dL", "483", (1, "unknown_code")),
])
def test_each_delivery_is_placed_by_the_clinical_rule(text: str, unit: str, code: str, placed: Optional[tuple[int, str]]) -> None:
    got = state([arrive(0, text, unit=unit, code=code)], 0)
    assert (None if got.state == "none" else (got.tier, got.cause)) == placed


def test_a_text_the_tier_reader_fails_on_is_held_at_priority_1_with_the_cause_desk_error() -> None:
    got = state([arrive(0, "95.5")], 0, failing=frozenset({"95.5"}))
    assert (got.state, got.tier, got.cause, got.held) == ("alerted", 1, "desk_error", True)


def test_an_expired_hold_shows_the_value_and_a_clock_moved_back_holds_it_again() -> None:
    policy = Policy(acknowledge_within=POLICY.acknowledge_within, hold_expires_after=timedelta(minutes=60))
    before = state([arrive(0, "437.25")], 59, policy=policy)
    after = state([arrive(0, "437.25")], 60, policy=policy)
    back = state([arrive(0, "437.25"), Read(at(60))], 30, policy=policy)
    assert (before.held, after.held, after.member_sees, after.state, back.held) == (True, False, "437.25", "alerted", True)


def test_a_start_forgets_releases_versions_and_alerts_and_alerts_every_critical_value_again() -> None:
    events: list[Event] = [arrive(0, "95.5"), arrive(1, "437.25", version=2), ack(2, 2, 1), release(3, 2), Start(at(10))]
    got = state(events, 10)
    assert (got.state, got.opened_at, got.escalations, got.held, got.history) == ("alerted", at(10), 1, True, ((1, None),))
    redelivered = state([*events, arrive(11, "437.25", version=2, message_id="m-2")], 11)
    assert redelivered.history == ((1, None), (2, None))


def test_a_critical_correction_after_release_opens_a_second_escalation() -> None:
    events: list[Event] = [arrive(0, "437.25"), ack(1), release(2), arrive(50, "263.75", version=2)]
    got = state(events, 50)
    assert (got.state, got.tier, got.opened_at, got.deadline, got.escalations, got.history) == ("alerted", 2, at(50), at(170), 2, ((1, "437.25"), (2, None)))


def test_an_event_for_a_result_with_no_seed_is_refused() -> None:
    with pytest.raises(ValueError, match="has no seed"):
        expected_at(Timeline(POLICY, RULES, CATALOG_NAMES, SEEDS), [Start(T0), Release(at(1), "other", "on-call", 1, ON_CALL)], at(2))


def test_a_store_write_over_a_released_version_is_held_at_once_and_alerted_at_the_next_read() -> None:
    events: list[Event] = [arrive(0, "437.25"), ack(1), release(2), write(5, "912.5")]
    held = state(events, 6)
    assert (held.state, held.held, held.member_sees, held.escalations, held.history) == ("released", True, None, 1, ((1, None),))
    alerted = state([*events, Read(at(7))], 7)
    assert (alerted.state, alerted.opened_at, alerted.deadline, alerted.escalations, alerted.held) == ("alerted", at(7), at(37), 2, True)


def test_a_store_write_back_to_the_released_content_is_shown_again() -> None:
    got = state([arrive(0, "437.25"), ack(1), release(2), write(5, "912.5"), write(6, "437.25"), Read(at(7))], 7)
    assert (got.state, got.held, got.member_sees, got.escalations) == ("released", False, "437.25", 1)


def test_a_store_write_while_acknowledged_needs_a_new_acknowledgement_after_the_next_read() -> None:
    got = state([arrive(0, "437.25"), ack(1), write(3, "612.5"), Read(at(4)), release(5)], 5)
    assert (got.state, got.alerts, got.deadline, got.held) == ("alerted", (("on-call", at(0)), ("on-call", at(4))), at(34), True)


def test_a_store_write_over_a_result_with_no_stored_row_is_refused() -> None:
    with pytest.raises(ValueError, match="a store write rewrites a stored row, and result 'r' has none yet"):
        state([write(1, "5")], 1)


def test_a_read_changes_nothing_for_a_version_its_escalation_is_already_about() -> None:
    got = state([arrive(0, "263.75"), Read(at(10)), Read(at(20))], 20)
    assert (got.alerts, got.deadline, got.escalations) == ((("on-call", at(0)),), at(120), 1)



def test_a_release_naming_an_earlier_version_while_acknowledged_is_refused() -> None:
    # Review 2, n22: an oracle that released any version while acknowledged passed every suite.
    got = state([arrive(0, "263.75"), arrive(1, "437.25", version=2), ack(2, 2, 1), release(3, 1)], 3)
    assert (got.state, got.held, got.member_sees) == ("acknowledged", True, None)


def test_after_a_worse_correction_of_a_late_acknowledgement_the_backup_waits_for_the_new_deadline() -> None:
    # Review 2, n23 and code review 2, F2: the backup's alert about the earlier alert does not let it act on the new one.
    events: list[Event] = [arrive(0, "263.75"), Read(at(121)), ack(122, 1, 2), arrive(126, "437.25", version=2), ack(127, 2, 1, role="backup")]
    refused = state(events, 127)
    assert (refused.state, refused.backup_alerted, refused.deadline) == ("alerted", False, at(156))
    later = state([*events, Read(at(157))], 157)
    assert later.alerts == (("on-call", at(0)), ("backup", at(121)), ("on-call", at(126)), ("backup", at(157)))


def test_a_hold_expiry_counts_from_each_versions_own_first_alert() -> None:
    policy = Policy(acknowledge_within=POLICY.acknowledge_within, hold_expires_after=timedelta(minutes=60))
    events: list[Event] = [arrive(0, "437.25"), arrive(50, "612.5", version=2)]
    assert [state(events, minutes, policy=policy).member_sees for minutes in (60, 109, 110)] == [None, None, "612.5"]


def test_a_message_id_seen_for_one_result_is_a_duplicate_for_another() -> None:
    # Code review 2, oracle 5: the app remembers message ids per feed consumer, so the oracle remembers them across results.
    seeds = {**SEEDS, "t": Seed(member="m1", requisition="q1", sex="Male", code="97339417", name="Glucose", text=None, unit=None)}
    events: list[Event] = [arrive(0, "437.25", message_id="shared"), Delivery(at(1), "t", "shared", 1, "263.75", "mg/dL", "97339417", "Glucose")]
    got = expected_at(Timeline(POLICY, RULES, CATALOG_NAMES, seeds), [Start(T0), *events], at(1))
    assert (got["r"].state, got["t"].state, got["t"].history) == ("alerted", "none", ())
    after_start = expected_at(Timeline(POLICY, RULES, CATALOG_NAMES, seeds), [Start(T0), *events, Start(at(2)), events[1]], at(2))
    assert after_start["t"].state == "alerted"


@pytest.mark.parametrize(
    ("code", "name"),
    [("12345678", "Glu"), ("483", "Ferritin")],
    ids=["an untiered catalog code under an unlisted name", "an unknown code under an untiered catalog name"],
)
def test_a_critical_value_delivered_as_an_untiered_catalog_biomarker_is_shown_with_no_alert(code: str, name: str) -> None:
    # The stated limit in docs/critical-values.md: the delivered code or name is an untiered biomarker's, so nothing marks it as glucose.
    assert state([arrive(0, "612", code=code, name=name)], 0) == Expected(
        state="none", tier=None, cause=None, opened_at=None, deadline=None, alerts=(), backup_alerted=False, escalations=0, held=False,
        member_sees="612", history=((1, "612"),),
    )


def test_the_delivered_name_not_the_seeded_one_places_a_result_under_an_unknown_code() -> None:
    seeds = {"r": Seed(member="m1", requisition="q1", sex="Male", code="483", name="Ferritin", text=None, unit=None)}
    got = state([arrive(0, "612", code="483", name="Glucose")], 0, seeds=seeds)
    assert (got.state, got.tier, got.cause, got.held) == ("alerted", 1, "unknown_code", True)



def test_a_delivery_with_no_result_text_changes_nothing_and_its_message_id_can_be_used_again() -> None:
    refused = Delivery(at(0), "r", "m-1", 1, None, "mg/dL", "97339417", "Glucose")
    got = state([refused], 1)
    assert (got.state, got.history, got.member_sees) == ("none", (), None)
    got = state([refused, arrive(2, "95.5")], 3)
    assert (got.state, got.history, got.member_sees) == ("none", ((1, "95.5"),), "95.5")


# What a requisition says about review. Two results of one requisition, glucose "r" and a second glucose "t".
REVIEWED_IN_AUGUST = Review("REVIEWED", True, True, datetime(2026, 8, 30, 15, 0, tzinfo=timezone.utc), ("Synthetic", "Clinician"))
NOT_REVIEWED = Review("RESULTED", False, False, None, None)
TWO_RESULTS = {**SEEDS, "t": Seed(member="m1", requisition="q1", sex="Male", code="97339417", name="Glucose", text=None, unit=None)}


def second(minutes: float, text: str, version: int = 1) -> Delivery:
    return Delivery(at(minutes), "t", f"t-{version}", version, text, "mg/dL", "97339417", "Glucose")


def review(events: list[Event], minutes: float, stored: Review = REVIEWED_IN_AUGUST, policy: Policy = POLICY) -> Review:
    timeline = Timeline(policy, RULES, CATALOG_NAMES, TWO_RESULTS, stored_reviews={"q1": stored})
    return reviews_at(timeline, [Start(T0), *events], at(minutes))["q1"]


def by(clinician: tuple[str, str], minutes: float) -> Review:
    return Review("REVIEWED", True, True, at(minutes), clinician)


def test_a_requisition_with_nothing_held_and_no_release_reads_as_stored() -> None:
    assert review([arrive(0, "95.5")], 1) == REVIEWED_IN_AUGUST


def test_a_requisition_with_a_held_result_is_not_reviewed_whatever_the_store_says() -> None:
    assert review([arrive(0, "437.25")], 1) == NOT_REVIEWED
    assert review([arrive(0, "437.25"), ack(1)], 2) == NOT_REVIEWED


def test_a_requisition_not_yet_reviewed_keeps_its_stored_status_while_a_result_is_held_and_after_its_release() -> None:
    awaiting = Review("RESULTED", False, True, None, None)
    assert review([arrive(0, "437.25")], 1, stored=awaiting) == NOT_REVIEWED
    assert review([arrive(0, "437.25"), ack(1), release(2)], 3, stored=awaiting) == awaiting
    in_progress = Review("IN_PROGRESS", False, False, None, None)
    assert review([arrive(0, "437.25")], 1, stored=in_progress) == Review("IN_PROGRESS", False, False, None, None)


def test_releasing_one_of_two_held_results_leaves_the_requisition_not_reviewed() -> None:
    events: list[Event] = [arrive(0, "437.25"), second(0, "263.75"), ack(1), release(2)]
    assert review(events, 3) == NOT_REVIEWED


def test_the_release_made_last_is_the_review_once_nothing_is_held() -> None:
    events: list[Event] = [arrive(0, "437.25"), second(0, "263.75"), ack(1), release(2), Acknowledge(at(3), "t", "on-call", 1, 2), release(4, result="t")]
    assert review(events, 5) == by(ON_CALL, 4)


def test_the_backups_release_names_the_backup() -> None:
    events: list[Event] = [arrive(0, "437.25"), Read(at(31)), ack(31, role="backup"), release(32, role="backup")]
    assert review(events, 33) == by(BACKUP, 32)


def test_a_critical_correction_of_a_released_result_takes_the_review_away_until_it_is_released() -> None:
    events: list[Event] = [arrive(0, "437.25"), ack(1), release(2), arrive(5, "612.5", version=2)]
    assert review(events, 6) == NOT_REVIEWED
    assert review([*events, ack(7, version=2), release(8, version=2)], 9) == by(ON_CALL, 8)


def test_a_correction_out_of_every_tier_leaves_the_last_release_standing() -> None:
    events: list[Event] = [arrive(0, "437.25"), ack(1), release(2), arrive(5, "95.5", version=2)]
    assert review(events, 6) == by(ON_CALL, 2)
    assert review([arrive(0, "437.25"), arrive(5, "95.5", version=2)], 6) == REVIEWED_IN_AUGUST


def test_a_row_rewritten_outside_the_feed_after_its_release_is_held_again_and_the_requisition_is_not_reviewed() -> None:
    assert review([arrive(0, "437.25"), ack(1), release(2), write(5, "912.5")], 5) == NOT_REVIEWED


def test_the_last_release_is_the_one_made_last_even_when_the_clock_went_back() -> None:
    events: list[Event] = [arrive(0, "437.25"), second(0, "263.75"), ack(10), release(10), Acknowledge(at(3), "t", "on-call", 1, 2), release(3, result="t")]
    assert review(events, 11) == by(ON_CALL, 3)


def test_a_start_forgets_every_release_so_the_requisition_is_not_reviewed_again() -> None:
    events: list[Event] = [arrive(0, "437.25"), ack(1), release(2), Start(at(5))]
    assert review(events, 6) == NOT_REVIEWED


def test_a_value_shown_by_the_policys_expiry_leaves_the_requisition_not_reviewed_until_a_clinician_releases_it() -> None:
    expiring = Policy(acknowledge_within=POLICY.acknowledge_within, hold_expires_after=timedelta(minutes=60))
    assert review([arrive(0, "437.25")], 60, policy=expiring) == NOT_REVIEWED
    assert review([arrive(0, "437.25"), ack(61), release(62)], 63, policy=expiring) == by(ON_CALL, 62)


def test_a_row_rewritten_out_of_every_tier_reads_not_reviewed_until_a_read_closes_its_escalation() -> None:
    events: list[Event] = [arrive(0, "437.25"), write(1, "95.5")]
    assert review(events, 2) == NOT_REVIEWED
    assert review([*events, Read(at(3))], 4) == REVIEWED_IN_AUGUST


def test_a_seed_in_a_requisition_with_no_stored_review_is_refused() -> None:
    timeline = Timeline(POLICY, RULES, CATALOG_NAMES, SEEDS, stored_reviews={"another": REVIEWED_IN_AUGUST})
    with pytest.raises(ValueError, match="seed 'r' names requisition 'q1', which has no stored review"):
        reviews_at(timeline, [Start(T0)], at(1))


REVIEWED_IN_NOVEMBER = Review("REVIEWED", True, True, datetime(2026, 11, 3, 15, 0, tzinfo=timezone.utc), ("Synthetic", "On-Call Clinician"))
IN_AUGUST, IN_NOVEMBER = REVIEWED_IN_AUGUST.reviewed_at, REVIEWED_IN_NOVEMBER.reviewed_at
ORDERED = Review("PENDING", False, False, None, None)
AT_THE_LAB = Review("IN_PROGRESS", False, False, None, None)


@pytest.mark.parametrize(
    ("reviews", "finished", "plan"),
    [
        ((), True, Plan("no_tests", None)),
        ((REVIEWED_IN_AUGUST,), True, Plan("ready", IN_AUGUST)),
        ((REVIEWED_IN_AUGUST,), False, Plan("blocked", IN_AUGUST)),
        ((REVIEWED_IN_NOVEMBER, REVIEWED_IN_AUGUST), True, Plan("ready", IN_NOVEMBER)),
        ((REVIEWED_IN_AUGUST, REVIEWED_IN_NOVEMBER), False, Plan("blocked", IN_NOVEMBER)),
        ((NOT_REVIEWED,), True, Plan("awaiting_clinician_review", None)),
        ((REVIEWED_IN_NOVEMBER, NOT_REVIEWED), False, Plan("awaiting_clinician_review", None)),
        ((NOT_REVIEWED, AT_THE_LAB), True, Plan("awaiting_results", None)),
        ((REVIEWED_IN_AUGUST, ORDERED), True, Plan("awaiting_results", None)),
    ],
)
def test_the_action_plan_is_read_off_what_the_members_requisitions_read(reviews: tuple[Review, ...], finished: bool, plan: Plan) -> None:
    assert plan_of(reviews, finished) == plan


def test_the_plan_of_a_reviewed_requisition_waits_while_a_result_is_held_and_names_the_release_after_it() -> None:
    events: list[Event] = [arrive(0, "437.25"), ack(1), release(2)]
    plans = [plan_of([review(events[:count], minute)], True) for count, minute in ((0, 0), (1, 0), (3, 2))]
    assert plans == [Plan("ready", IN_AUGUST), Plan("awaiting_clinician_review", None), Plan("ready", at(2))]
