"""quality/fault_runner.py: the plantings run in worker processes give the red checks a run in this process gives, in order."""

from __future__ import annotations

import os
import signal
import time
from collections.abc import Iterator
from types import FrameType

import pytest

from app.logic import CRITICAL_FAULTS, KNOWN_FAULTS
from quality.fault_runner import (
    DEFAULT_TIMEOUT_SECONDS,
    PlantingFailed,
    Red,
    Run,
    describe,
    each_alone,
    plant_each_alone,
    planting_timeout,
    pool_size,
    red_checks,
    red_sets,
    time_limit,
)
from tests.api.critical_checks import red_critical_checks

# The runs below are module functions, not closures, because a spawned worker imports its run by module and name.
MARKS = "FAULT_RUNNER_TEST_MARKS"


def pid_of(faults: frozenset[str]) -> Red:
    """The process it ran in, under the faults' names."""
    return {fault: [str(os.getpid())] for fault in faults}


def leaves_a_mark(faults: frozenset[str]) -> Red:
    """A planting that leaves state in its process, as the review's P4 break did: under each fault, the marks earlier
    plantings left in this process; then it adds its own."""
    found = os.environ.get(MARKS, "")
    os.environ[MARKS] = found + "".join(sorted(faults))
    return {fault: [found] for fault in faults}


def exits_with_0(faults: frozenset[str]) -> Red:
    raise SystemExit(0)


def exits_with_3(faults: frozenset[str]) -> Red:
    raise SystemExit(3)


class Halt(BaseException):
    """Neither an Exception nor SystemExit."""


def raises_a_base_exception(faults: frozenset[str]) -> Red:
    raise Halt("stopped by the planting")


def hangs(faults: frozenset[str]) -> Red:
    time.sleep(60)
    return {}


def exits_on_tz_shift(faults: frozenset[str]) -> Red:
    """Every planting turns nothing red, except that tz_shift ends its process with exit code 0."""
    if "tz_shift" in faults:
        raise SystemExit(0)
    return {}


def hangs_on_tz_shift(faults: frozenset[str]) -> Red:
    if "tz_shift" in faults:
        time.sleep(60)
    return {}


@pytest.mark.parametrize(("cpu_count", "workers"), [(12, 6), (6, 6), (5, 5), (1, 1), (None, 1)])
def test_one_worker_per_core_up_to_six(cpu_count: int | None, workers: int) -> None:
    assert pool_size(cpu_count) == workers


def test_the_clean_app_comes_first_then_each_fault_alone_in_name_order() -> None:
    assert each_alone(frozenset({"tz_shift", "blank_summary"})) == [frozenset(), frozenset({"blank_summary"}), frozenset({"tz_shift"})]


def test_no_worker_is_refused_with_the_count() -> None:
    with pytest.raises(ValueError, match="workers must be at least 1, got 0"):
        red_sets([(pid_of, frozenset({"a"}))], 0)


def test_one_worker_runs_every_job_in_this_process_in_order() -> None:
    ran: list[frozenset[str]] = []

    def record(faults: frozenset[str]) -> Red:  # a closure: a spawned worker could not import it
        ran.append(faults)
        return pid_of(faults)

    jobs = [(record, frozenset({"b"})), (record, frozenset({"a"}))]
    assert red_sets(jobs, 1) == [{"b": [str(os.getpid())]}, {"a": [str(os.getpid())]}]
    assert ran == [frozenset({"b"}), frozenset({"a"})]


def test_two_workers_run_the_jobs_in_other_processes_and_keep_their_order() -> None:
    red = red_sets([(pid_of, frozenset({"b"})), (pid_of, frozenset({"a"})), (pid_of, frozenset({"c"}))], 2)
    assert [sorted(r) for r in red] == [["b"], ["a"], ["c"]]
    assert str(os.getpid()) not in {pid for r in red for pids in r.values() for pid in pids}


def test_each_catalog_gets_its_own_plantings_keyed_by_what_was_planted() -> None:
    first, second = plant_each_alone([(pid_of, frozenset({"y", "x"})), (pid_of, frozenset({"z"}))], 1)
    here = [str(os.getpid())]
    assert first == {frozenset(): {}, frozenset({"x"}): {"x": here}, frozenset({"y"}): {"y": here}}
    assert second == {frozenset(): {}, frozenset({"z"}): {"z": here}}


# Each critical check kind in one of three faults: hold and alert with a censored value and the requisition's review
# (critical_censored_not_placed), logging state and the desk-error path (critical_value_in_log), and a correction's
# acknowledgement (critical_release_after_worsening).
THREE_CRITICAL = frozenset({"critical_censored_not_placed", "critical_release_after_worsening", "critical_value_in_log"})


def test_the_pool_turns_red_the_checks_and_problems_a_serial_run_does_for_the_app_faults_and_three_critical_ones() -> None:
    """The default run's version of the full comparison below: the clean app and the 11 app faults, then the clean app and three
    critical faults: every check name and every problem line."""
    catalogs = [(red_critical_checks, THREE_CRITICAL), (red_checks, KNOWN_FAULTS)]
    pooled = plant_each_alone(catalogs, 6)
    serial = plant_each_alone(catalogs, 1)
    assert [len(red) for red in pooled] == [4, 12]
    assert pooled[0][frozenset()] == {} and pooled[1][frozenset()] == {}
    assert sorted(pooled[0][frozenset({"critical_censored_not_placed"})]) == [
        "a_requisition_with_a_held_result_is_not_reviewed", "censored_critical_value_is_held", "overdue_alert_goes_to_the_backup",
        "seeded_critical_results_are_held_and_alerted",
    ]
    assert sorted(pooled[0][frozenset({"critical_value_in_log"})]) == ["desk_error_holds_the_value", "held_value_stays_out_of_logs_and_metrics"]
    assert sorted(pooled[0][frozenset({"critical_release_after_worsening"})]) == ["worse_correction_needs_a_new_acknowledgement"]
    assert sorted(pooled[1][frozenset({"tz_shift"})]) == ["slot_labels_match_lab_time"]
    assert pooled == serial


@pytest.mark.slow_full_catalog
def test_the_pool_turns_red_exactly_the_checks_and_problems_a_serial_run_does() -> None:
    """The clean app and the 11 app faults, then the clean app and the 17 critical faults: every check name and every problem line."""
    assert (len(KNOWN_FAULTS), len(CRITICAL_FAULTS)) == (11, 17)
    catalogs = [(red_critical_checks, CRITICAL_FAULTS), (red_checks, KNOWN_FAULTS)]
    pooled = plant_each_alone(catalogs, 6)
    serial = plant_each_alone(catalogs, 1)
    assert [len(red) for red in pooled] == [18, 12]
    assert pooled[0][frozenset()] == {} and pooled[1][frozenset()] == {}
    assert sorted(pooled[1][frozenset({"stale_slot"})]) == ["booking_never_double_books", "booking_retry_is_idempotent"]
    assert sorted(pooled[0][frozenset({"critical_release_after_worsening"})]) == ["worse_correction_needs_a_new_acknowledgement"]
    assert pooled == serial


def test_each_planting_in_the_pool_starts_in_a_process_no_other_planting_ran_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two workers and four plantings: without a fresh process per planting, one worker runs two of them and the second sees the first's mark."""
    monkeypatch.setenv(MARKS, "")
    jobs = [(leaves_a_mark, frozenset({fault})) for fault in "abcd"]
    assert red_sets(jobs, 2) == [{"a": [""]}, {"b": [""]}, {"c": [""]}, {"d": [""]}]


def test_one_worker_runs_the_plantings_in_this_process_where_each_sees_the_marks_of_the_ones_before(monkeypatch: pytest.MonkeyPatch) -> None:
    """--serial: nothing separates the plantings, which is why the pool test above uses a run that really leaves a mark."""
    monkeypatch.setenv(MARKS, "")
    jobs = [(leaves_a_mark, frozenset({fault})) for fault in "abc"]
    assert red_sets(jobs, 1) == [{"a": [""]}, {"b": ["a"]}, {"c": ["ab"]}]


@pytest.mark.parametrize("workers", [1, 2], ids=["serial", "pooled"])
@pytest.mark.parametrize(
    ("run", "message"),
    [
        (exits_with_0, "exits_with_0 with tz_shift planted: SystemExit: 0"),
        (exits_with_3, "exits_with_3 with tz_shift planted: SystemExit: 3"),
        (raises_a_base_exception, "raises_a_base_exception with tz_shift planted: Halt: stopped by the planting"),
    ],
    ids=["exit-0", "exit-3", "base-exception"],
)
def test_a_planting_that_exits_or_raises_a_base_exception_fails_the_run_with_its_name(run: Run, message: str, workers: int) -> None:
    with pytest.raises(PlantingFailed) as failed:
        red_sets([(pid_of, frozenset({"blank_summary"})), (run, frozenset({"tz_shift"}))], workers)
    assert str(failed.value) == message


@pytest.mark.parametrize("workers", [1, 2], ids=["serial", "pooled"])
def test_a_planting_that_runs_past_its_limit_fails_the_run_with_its_name(workers: int) -> None:
    started = time.monotonic()
    with pytest.raises(PlantingFailed) as failed:
        red_sets([(pid_of, frozenset({"blank_summary"})), (hangs, frozenset({"tz_shift"}))], workers, timeout=0.5)
    assert str(failed.value) == "hangs with tz_shift planted: TimeoutError: ran past its limit of 0.5 s (FAULT_PLANTING_TIMEOUT)"
    assert time.monotonic() - started < 30  # the hang sleeps 60 s


def test_the_clean_app_is_named_as_such_when_it_fails() -> None:
    with pytest.raises(PlantingFailed, match="^exits_with_0 on the clean app: SystemExit: 0$"):
        red_sets([(exits_with_0, frozenset())], 1)


@pytest.mark.parametrize(("environ", "seconds"), [({}, 120.0), ({"FAULT_PLANTING_TIMEOUT": "2.5"}, 2.5)], ids=["unset", "set"])
def test_the_planting_limit_is_120_seconds_unless_the_variable_sets_it(environ: dict[str, str], seconds: float) -> None:
    assert DEFAULT_TIMEOUT_SECONDS == 120.0
    assert planting_timeout(environ) == seconds


@pytest.mark.parametrize(
    ("text", "message"),
    [("soon", "FAULT_PLANTING_TIMEOUT='soon' is not a number of seconds"), ("0", "FAULT_PLANTING_TIMEOUT='0' must be more than 0 seconds"),
     ("nan", "FAULT_PLANTING_TIMEOUT='nan' must be more than 0 seconds"), ("", "FAULT_PLANTING_TIMEOUT='' is not a number of seconds")],
    ids=["words", "zero", "nan", "empty"],
)
def test_a_planting_limit_that_is_not_a_positive_number_is_refused(text: str, message: str) -> None:
    with pytest.raises(ValueError) as refused:
        planting_timeout({"FAULT_PLANTING_TIMEOUT": text})
    assert str(refused.value) == message


@pytest.fixture
def enclosing_alarms() -> Iterator[list[int]]:
    """An enclosing SIGALRM handler, as a pytest-timeout or a shell's alarm sets, recording each signal it gets; removed after the test."""
    fired: list[int] = []

    def record(signum: int, frame: FrameType | None) -> None:
        fired.append(signum)

    previous = signal.signal(signal.SIGALRM, record)
    try:
        yield fired
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def test_an_enclosing_timer_runs_on_after_a_planting_with_the_time_it_had_left_and_its_own_handler(enclosing_alarms: list[int]) -> None:
    """Review 5 R5-7: the planting's limit used to cancel an enclosing timer for the rest of a serial run."""
    handler = signal.getsignal(signal.SIGALRM)
    signal.setitimer(signal.ITIMER_REAL, 30)
    with time_limit(5):
        time.sleep(0.2)
    left, interval = signal.getitimer(signal.ITIMER_REAL)
    assert 29 < left < 29.9 and interval == 0
    assert signal.getsignal(signal.SIGALRM) is handler
    assert enclosing_alarms == []


def test_an_enclosing_timer_that_came_due_inside_a_planting_fires_as_the_planting_ends(enclosing_alarms: list[int]) -> None:
    signal.setitimer(signal.ITIMER_REAL, 0.05)
    with time_limit(5):
        time.sleep(0.2)
    time.sleep(0.05)
    assert enclosing_alarms == [signal.SIGALRM]


class Answers:
    """A run that is a callable object, not a function: it has no __name__."""

    def __call__(self, faults: frozenset[str]) -> Red:
        return {}

    def __repr__(self) -> str:
        return "Answers()"


def test_a_planting_is_described_by_its_run_and_its_faults_even_when_the_run_has_no_name() -> None:
    assert describe((pid_of, frozenset({"tz_shift", "blank_summary"}))) == "pid_of with blank_summary, tz_shift planted"
    assert describe((Answers(), frozenset())) == "Answers() on the clean app"
