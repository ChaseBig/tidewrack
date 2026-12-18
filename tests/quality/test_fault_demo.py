"""scripts/fault_demo.py: the default run a reviewer sees first, the time `make help` states for it, and --pytest-level, where one
planted fault must turn pytest itself red."""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

from quality.fault_runner import Job, Red, Run
from tests.quality.test_fault_runner import exits_on_tz_shift, hangs_on_tz_shift

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("fault_demo", ROOT / "scripts" / "fault_demo.py")
assert SPEC and SPEC.loader
fd = importlib.util.module_from_spec(SPEC)
sys.modules["fault_demo"] = fd
SPEC.loader.exec_module(fd)

VERDICT = "faults planted one at a time; each was caught by exactly its listed checks."
# The one place a time for `make demo` is stated is its `make help` line. tests/quality/test_tour_claims.py reads every time the
# docs a reviewer meets first state.
STATED_DEMO_SECONDS = 30
DEMO_HELP_LINE = re.compile(r"^make demo +.*\(under (\d+) s on six cores or more at a load of up to two per core\)$", re.M)
# A make run inside `make test` inherits these; they would make the inner make print its directory or change what it runs.
OUTER_MAKE_VARIABLES = ("MAKEFLAGS", "MAKELEVEL", "MFLAGS")
Answer = Callable[[str, frozenset[str]], Red]
Calls = list[tuple[int, list[tuple[str, frozenset[str]]]]]


def answer_from(answer: Answer, calls: Calls) -> Callable[[Sequence[Job], int, float], list[Red]]:
    """A stand-in for quality.fault_runner.red_sets: records (workers, [(run name, faults planted)]) and answers each job from `answer`."""

    def red_sets(jobs: Sequence[Job], workers: int, timeout: float) -> list[Red]:
        calls.append((workers, [(run.__name__, faults) for run, faults in jobs]))
        return [answer(run.__name__, faults) for run, faults in jobs]

    return red_sets


def as_listed(run_name: str, faults: frozenset[str]) -> Red:
    """Each planted fault turns exactly its listed checks red."""
    catches = fd.CRITICAL_CATCHES if run_name == "red_critical_checks" else fd.CATCHES
    return {check: ["red"] for fault in faults for check in catches[fault]}


FLIPPING_CONFTEST = """import pytest


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if report.failed:
        report.outcome = "passed"
"""


@dataclass(frozen=True)
class DemoRun:
    code: int
    lines: list[str]
    stderr: str
    seconds: float
    load: float  # the 1-minute load average when the run started


def make(*args: str) -> subprocess.CompletedProcess[str]:
    """This checkout's make with `args`, in an environment no enclosing make run has changed."""
    env = {name: value for name, value in os.environ.items() if name not in OUTER_MAKE_VARIABLES}
    return subprocess.run(["make", *args], cwd=ROOT, env=env, capture_output=True, text=True, check=False)


@pytest.fixture(scope="module")
def default_run() -> DemoRun:
    """`make demo` itself, run and timed once for the tests that read its output and its time."""
    load = os.getloadavg()[0]
    started = time.monotonic()
    done = make("demo", f"PY={sys.executable}", "DEP=.")
    return DemoRun(done.returncode, done.stdout.splitlines(), done.stderr, time.monotonic() - started, load)


def load_skip_reason(load: float, cpus: int) -> str | None:
    """Why a wall-clock time taken here says nothing about the one `make help` states; None when it does."""
    if cpus < 6:
        return f"{cpus} core(s), and the stated time is for six or more, one for each planting the pool runs at once"
    if load > 2 * cpus:
        return f"1-minute load {load:.1f} is above {2 * cpus}, two per core, so a time taken now measures the machine"
    return None


def test_make_help_states_the_one_time_for_make_demo() -> None:
    help_text = make("help").stdout
    assert [int(seconds) for seconds in DEMO_HELP_LINE.findall(help_text)] == [STATED_DEMO_SECONDS], help_text


def test_make_demo_runs_within_the_time_make_help_states(default_run: DemoRun) -> None:
    reason = load_skip_reason(default_run.load, os.cpu_count() or 1)
    if reason:
        pytest.skip(reason)
    assert default_run.code == 0, "test_the_default_run_plants_only_the_app_faults names the failure"
    assert default_run.seconds < STATED_DEMO_SECONDS, f"make demo took {default_run.seconds:.1f} s at a 1-minute load of {default_run.load:.1f}"


@pytest.mark.parametrize(
    ("load", "cpus", "reason"),
    [(0.0, 12, None), (24.0, 12, None), (24.1, 12, "1-minute load 24.1 is above 24, two per core, so a time taken now measures the machine"),
     (12.0, 6, None), (0.0, 5, "5 core(s), and the stated time is for six or more, one for each planting the pool runs at once")],
    ids=["idle", "at-the-limit", "just-above", "six-cores", "five-cores"],
)
def test_the_time_is_held_on_six_cores_up_to_two_runnable_processes_per_core_and_skipped_elsewhere(load: float, cpus: int, reason: str | None) -> None:
    assert load_skip_reason(load, cpus) == reason


def test_the_default_run_plants_only_the_app_faults(default_run: DemoRun) -> None:
    code, lines = default_run.code, default_run.lines
    verdicts = [line for line in lines if line.endswith(VERDICT)]
    assert code == 0, default_run.stderr
    assert lines[0] == "Clean app: all 12 checks pass. Now each of the 11 app faults is planted alone and the checks run again."
    assert verdicts == [f"11 {VERDICT}"], verdicts  # one per fault in app.logic.KNOWN_FAULTS
    assert lines[-1] == f"11 {VERDICT}"
    assert not any("Critical-value escalation" in line for line in lines)


def test_no_line_of_the_default_run_passes_160_columns(default_run: DemoRun) -> None:
    assert [line for line in default_run.lines if len(line) > 160] == []


def test_the_naive_censor_row_names_the_answer_key_check_first_and_shows_its_problem(default_run: DemoRun) -> None:
    lines = default_run.lines
    row = next(i for i, line in enumerate(lines) if line.startswith("naive_censor "))
    assert lines[row] == (
        "naive_censor                  results_match_answer_key, ai_findings_match_answer_key, ai_numbers_match_source,"
        " flags_agree_with_lab_call"
    )
    assert lines[row + 1] == (
        "                                alt/above_near_upper 93c012aa-3b3c-4aa1-aba3-be7682e92419: flag in_range != expected indeterminate (shown '>45.08')"
    )


@pytest.mark.parametrize(("argv", "cpu_count", "workers"), [([], 12, 6), ([], 3, 3), ([], None, 1), (["--serial"], 12, 1)], ids=["12-cores", "3-cores", "unknown", "serial"])
def test_the_pool_has_one_worker_per_core_up_to_six_and_serial_asks_for_one(
    argv: list[str], cpu_count: int | None, workers: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: Calls = []
    monkeypatch.setattr("quality.fault_runner.os.cpu_count", lambda: cpu_count)
    monkeypatch.setattr("quality.fault_runner.red_sets", answer_from(as_listed, calls))
    assert fd.main(argv) == 0
    assert fd.main([*argv, "--clean-only"]) == 0
    assert [w for w, _ in calls] == [workers, workers]


@pytest.mark.parametrize("argv", [[], ["--serial"]], ids=["pooled", "serial"])
@pytest.mark.parametrize(
    ("run", "limit", "cause"),
    [(exits_on_tz_shift, "120", "SystemExit: 0"), (hangs_on_tz_shift, "0.5", "TimeoutError: ran past its limit of 0.5 s (FAULT_PLANTING_TIMEOUT)")],
    ids=["exits-with-0", "hangs"],
)
def test_a_planting_that_exits_or_hangs_ends_the_demo_with_exit_code_1_and_names_it(
    run: Run, limit: str, cause: str, argv: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Review N3 and N4: the run used to end with exit code 0 and no output, or never end."""
    monkeypatch.setattr("quality.fault_runner.red_checks", run)
    monkeypatch.setenv("FAULT_PLANTING_TIMEOUT", limit)
    assert fd.main(argv) == 1
    out = capsys.readouterr()
    assert out.err == f"A planting failed, so no table is printed: {run.__name__} with tz_shift planted: {cause}\n"
    assert out.out == ""


def test_a_fault_that_turns_red_its_listed_checks_and_one_more_ends_the_demo_with_exit_code_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Review 2 R2-4: tz_shift turns red slot_labels_match_lab_time, its one listed check, and results_match_answer_key too."""

    def answer(run_name: str, faults: frozenset[str]) -> Red:
        extra: Red = {"results_match_answer_key": ["shown '>45.08'"]} if faults == {"tz_shift"} else {}
        return {**as_listed(run_name, faults), **extra}

    monkeypatch.setattr("quality.fault_runner.red_sets", answer_from(answer, []))
    assert fd.main([]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert "tz_shift                      results_match_answer_key, slot_labels_match_lab_time   <-- expected slot_labels_match_lab_time" in lines
    assert lines[-1] == "11 faults planted one at a time; some were not caught as listed."


def test_a_planting_limit_that_is_not_a_number_is_refused_before_anything_runs(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    calls: Calls = []
    monkeypatch.setattr("quality.fault_runner.red_sets", answer_from(as_listed, calls))
    monkeypatch.setenv("FAULT_PLANTING_TIMEOUT", "soon")
    assert fd.main([]) == 2
    assert capsys.readouterr().err == "FAULT_PLANTING_TIMEOUT='soon' is not a number of seconds\n"
    assert calls == []


def test_the_repo_criteria_name_a_known_fault_and_an_existing_target() -> None:
    fault, target = fd.pytest_level_config(ROOT / "release" / "criteria.toml")
    assert fault in fd.KNOWN_FAULTS and (ROOT / target).is_file()


@pytest.mark.parametrize(
    "content,text",
    [
        ("[faults]\nreport = 'fault-demo.json'\n", "needs pytest_fault and pytest_target"),
        ("[faults]\npytest_fault = 'invented'\npytest_target = 'tests/api/test_api.py'\n", "'invented' is not in KNOWN_FAULTS"),
        ("[faults\n", "cannot read"),
    ],
    ids=["keys-absent", "unknown-fault", "bad-toml"],
)
def test_criteria_without_a_usable_pytest_fault_are_refused(tmp_path: Path, content: str, text: str) -> None:
    criteria = tmp_path / "criteria.toml"
    criteria.write_text(content)
    with pytest.raises(ValueError, match=text):
        fd.pytest_level_config(criteria)
    assert fd.main(["--pytest-level", "--criteria", str(criteria)]) == 2


def test_a_missing_criteria_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="cannot read"):
        fd.pytest_level_config(tmp_path / "absent.toml")


def test_pytest_goes_red_on_the_api_suite_with_the_named_fault_planted() -> None:
    fault, target = fd.pytest_level_config(ROOT / "release" / "criteria.toml")
    run = fd.pytest_level(fault, target)
    assert run["exit_code"] == 1 and run["fault"] == fault and run["target"] == target, run
    assert run["failed"] and all(str(nodeid).startswith(target + "::") for nodeid in run["failed"]), run


def test_an_unknown_fault_is_refused_before_pytest_runs() -> None:
    with pytest.raises(ValueError, match="not in KNOWN_FAULTS"):
        fd.pytest_level("invented", "tests/api/test_api.py")


def test_a_hook_that_turns_failures_into_passes_leaves_the_run_green(tmp_path: Path) -> None:
    """The case this run exists for: the suite has a failing test and pytest still exits 0."""
    (tmp_path / "conftest.py").write_text(FLIPPING_CONFTEST)
    (tmp_path / "test_red.py").write_text("def test_red():\n    assert 1 == 2\n")
    fault = sorted(fd.KNOWN_FAULTS)[0]
    run = fd.pytest_level(fault, "test_red.py", root=tmp_path)
    assert run["exit_code"] == 0 and run["failed"] == [], run
    (tmp_path / "conftest.py").unlink()
    run = fd.pytest_level(fault, "test_red.py", root=tmp_path)
    assert run["exit_code"] == 1 and run["failed"] == ["test_red.py::test_red"], run


def test_clean_only_runs_no_fault_and_reports_red_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "clean.json"
    assert fd.main(["--clean-only", "--json", str(out)]) == 0
    assert json.loads(out.read_text()) == {"clean_app_passes": True, "checks": len(fd.ALL_CHECKS) + len(fd.CRITICAL_CHECKS), "red": {}}
    assert f"all {len(fd.ALL_CHECKS) + len(fd.CRITICAL_CHECKS)} checks pass" in capsys.readouterr().out
    calls: Calls = []

    def app_red(run_name: str, faults: frozenset[str]) -> Red:
        return {"results_match_answer_key": ["LDL flag was in_range, answer key says high"]} if run_name == "red_checks" else {}

    monkeypatch.setattr("quality.fault_runner.red_sets", answer_from(app_red, calls))
    assert fd.main(["--clean-only", "--json", str(out)]) == 1
    assert [jobs for _, jobs in calls] == [[("red_checks", frozenset()), ("red_critical_checks", frozenset())]]
    assert json.loads(out.read_text())["red"] == {"results_match_answer_key": ["LDL flag was in_range, answer key says high"]}
    assert "results_match_answer_key: LDL flag was in_range" in capsys.readouterr().out
    assert fd.main(["--clean-only"]) == 1


def test_clean_only_exits_1_when_only_a_critical_check_is_red(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Review 5 R5-1: `make break-it` calls --clean-only first, so an edit under app/ that turns only a critical check red must count there."""

    def critical_red(run_name: str, faults: frozenset[str]) -> Red:
        return {"held_value_reaches_no_member_surface": ["the summary shows 520 mg/dL"]} if run_name == "red_critical_checks" else {}

    monkeypatch.setattr("quality.fault_runner.red_sets", answer_from(critical_red, []))
    out = tmp_path / "clean.json"
    assert fd.main(["--clean-only", "--json", str(out)]) == 1
    report = json.loads(out.read_text())
    assert (report["clean_app_passes"], report["red"]) == (False, {"held_value_reaches_no_member_surface": ["the summary shows 520 mg/dL"]})
    assert capsys.readouterr().out == "held_value_reaches_no_member_surface: the summary shows 520 mg/dL\n"


def test_a_clean_only_problem_is_cut_where_its_line_reaches_160_columns(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def long_problem(run_name: str, faults: frozenset[str]) -> Red:
        return {"held_value_reaches_no_member_surface": ["the summary shows 520 mg/dL " * 10]} if run_name == "red_critical_checks" else {}

    monkeypatch.setattr("quality.fault_runner.red_sets", answer_from(long_problem, []))
    assert fd.main(["--clean-only"]) == 1
    # The name and ": " take 38 columns, which leaves 122: 118 for words and 4 for " ...".
    assert capsys.readouterr().out == "held_value_reaches_no_member_surface: " + "the summary shows 520 mg/dL " * 4 + "the ...\n"


def test_main_writes_the_pytest_run_into_the_report_and_fails_when_it_stays_green(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "fault-demo.json"
    assert fd.main(["--json", str(out), "--pytest-level"]) == 0
    doc = json.loads(out.read_text())
    assert doc["pytest_level"]["exit_code"] == 1 and doc["pytest_level"]["failed"], doc["pytest_level"]
    assert "exit code 1" in capsys.readouterr().out
    green = {"fault": doc["pytest_level"]["fault"], "target": doc["pytest_level"]["target"], "exit_code": 0, "failed": []}
    monkeypatch.setattr(fd, "pytest_level", lambda fault, target: green)
    assert fd.main(["--json", str(out), "--pytest-level"]) == 1
    assert json.loads(out.read_text())["pytest_level"] == green
    assert "did NOT go red" in capsys.readouterr().out


def test_main_writes_the_critical_faults_to_their_own_report_in_the_shape_the_release_check_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each planted fault turns exactly its listed checks red, except critical_p2_not_held, which is caught by nothing.
    def answer(run_name: str, faults: frozenset[str]) -> Red:
        return as_listed(run_name, faults - {"critical_p2_not_held"})

    monkeypatch.setattr("quality.fault_runner.red_sets", answer_from(answer, []))
    main, critical = tmp_path / "fault-demo.json", tmp_path / "critical-fault-demo.json"
    assert fd.main(["--json", str(main), "--critical-json", str(critical)]) == 1
    doc = json.loads(critical.read_text())
    assert set(doc) == {"clean_app_passes", "faults"} and doc["clean_app_passes"] is True
    rows = {row["fault"]: row["caught_by"] for row in doc["faults"]}
    assert len(rows) == 17 and rows["critical_p2_not_held"] == []  # one row for each fault in app.logic.CRITICAL_FAULTS
    assert rows["critical_release_after_worsening"] == ["worse_correction_needs_a_new_acknowledgement"]
    assert "critical_faults" not in json.loads(main.read_text()) and "critical_clean_app_passes" not in json.loads(main.read_text())


def test_a_clean_app_that_already_fails_a_critical_check_ends_make_critical_faults_with_make_s_exit_code_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Review 4 R4-2: `make critical-faults` runs `fault_demo.py --critical`; with no fault planted, held_value_reaches_no_member_surface
    is red, so no fault row can say which check caught it. The script exits 1, and GNU Make reports that as Error 1 and exits 2 (review 5 R5-2)."""
    recipe = make("-n", "critical-faults", "PY=python", "DEP=")
    assert (recipe.returncode, recipe.stdout) == (0, "python scripts/fault_demo.py --critical\n"), recipe.stderr
    exits_1 = f"PY={sys.executable} -c 'raise SystemExit(1)'"
    failed = make("critical-faults", exits_1, "DEP=")
    assert failed.returncode == 2 and "[critical-faults] Error 1" in failed.stderr, failed.stderr

    def answer(run_name: str, faults: frozenset[str]) -> Red:
        held: Red = {"held_value_reaches_no_member_surface": ["the summary shows 520 mg/dL"]}
        return held if (run_name, faults) == ("red_critical_checks", frozenset()) else as_listed(run_name, faults)

    monkeypatch.setattr("quality.fault_runner.red_sets", answer_from(answer, []))
    critical = tmp_path / "critical-fault-demo.json"
    assert fd.main(["--critical", "--critical-json", str(critical)]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert lines[-2:] == ["Critical-value escalation (tests/api/critical_checks.py)", "Clean app already fails: held_value_reaches_no_member_surface"]
    assert json.loads(critical.read_text()) == {"clean_app_passes": False, "faults": []}


@pytest.mark.parametrize(
    ("faults", "red"),
    [(frozenset(), []), (frozenset({"critical_desk_error_shows_value"}), ["desk_error_holds_the_value"])],
    ids=["clean", "desk-error-fault-planted"],
)
def test_the_critical_checks_print_no_app_log_line_on_stderr_and_leave_logging_as_it_was(
    faults: frozenset[str], red: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Narrow review nit 1: the failing tier reader logged on every read, and with no handler on the root logger (a plain
    # `python scripts/fault_demo.py` run) Python's last-resort handler wrote each line to stderr ahead of the tables.
    monkeypatch.setattr(logging.root, "handlers", [])
    level = logging.root.level
    assert sorted(fd.red_critical_checks(faults)) == red
    assert capsys.readouterr().err == ""
    assert (logging.root.handlers, logging.root.level) == ([], level)
