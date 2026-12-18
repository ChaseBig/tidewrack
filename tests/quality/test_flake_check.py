"""The flake check: which tests it repeats, how often, and what that can detect."""

from __future__ import annotations

import importlib.util
import random
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location("flake_check", Path(__file__).resolve().parents[2] / "scripts" / "flake_check.py")
assert SPEC and SPEC.loader
fc = importlib.util.module_from_spec(SPEC)
sys.modules["flake_check"] = fc
SPEC.loader.exec_module(fc)


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), "-c", "user.name=Dev", "-c", "user.email=dev@example.test", *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    for rel in ("tests/api/test_a.py", "tests/api/test_b.py", "tests/api/checks.py", "tests/e2e/test_page.py", "tests/e2e/conftest.py", "tests/test_top.py"):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x = 1\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "base")
    _git(tmp_path, "branch", "base")
    return tmp_path


def test_a_changed_test_file_is_selected(repo: Path) -> None:
    (repo / "tests" / "api" / "test_a.py").write_text("x = 2\n")
    assert fc.select(repo, fc.changed(repo, "base")) == ["tests/api/test_a.py"]


def test_a_changed_helper_selects_every_test_beside_it(repo: Path) -> None:
    """Flakiness placed in tests/api/checks.py was never repeated."""
    (repo / "tests" / "api" / "checks.py").write_text("x = 2\n")
    assert fc.select(repo, fc.changed(repo, "base")) == ["tests/api/test_a.py", "tests/api/test_b.py"]


def test_a_changed_conftest_selects_its_whole_directory(repo: Path) -> None:
    (repo / "tests" / "e2e" / "conftest.py").write_text("x = 2\n")
    assert fc.select(repo, fc.changed(repo, "base")) == ["tests/e2e/test_page.py"]


def test_a_new_test_file_in_any_folder_is_selected(repo: Path) -> None:
    """Tests under tests/bugs/ were filtered out of the old check."""
    (repo / "tests" / "bugs").mkdir()
    (repo / "tests" / "bugs" / "test_new.py").write_text("x = 1\n")
    assert fc.select(repo, fc.changed(repo, "base")) == ["tests/bugs/test_new.py"]


def test_committed_changes_are_selected(repo: Path) -> None:
    (repo / "tests" / "test_top.py").write_text("x = 2\n")
    _git(repo, "commit", "-q", "-am", "change")
    assert fc.select(repo, fc.changed(repo, "base")) == ["tests/test_top.py"]


def test_deleted_and_non_python_files_are_ignored(repo: Path) -> None:
    (repo / "tests" / "api" / "test_b.py").unlink()
    (repo / "tests" / "notes.md").write_text("n\n")
    assert fc.select(repo, fc.changed(repo, "base")) == []


def test_bad_ref_is_an_error(repo: Path) -> None:
    assert fc.main(["--base", "no-such-ref", "--root", str(repo)]) == 2


@pytest.mark.parametrize("runs,p,expected", [(5, 0.10, 0.41), (20, 0.10, 0.88), (20, 0.05, 0.64), (20, 0.01, 0.18), (1, 1.0, 1.0)])
def test_detection_power(runs: int, p: float, expected: float) -> None:
    assert round(fc.power(runs, p), 2) == expected


@pytest.mark.parametrize("runs,p", [(0, 0.1), (5, -0.1), (5, 1.5)])
def test_power_rejects_bad_input(runs: int, p: float) -> None:
    with pytest.raises(ValueError):
        fc.power(runs, p)


def test_power_line_states_the_default() -> None:
    assert fc.power_line(20) == "20 runs catch a flaky test with probability 88% for a 10% flake, 64% for a 5% flake, 18% for a 1% flake."


def test_measured_detection_matches_the_stated_power() -> None:
    """A test failing 10% of the time, 2000 trials of the 20-run check."""
    rng = random.Random(20261124)

    def flaky(files: Sequence[str], env: dict[str, str]) -> int:
        return 1 if rng.random() < 0.10 else 0

    trials = 2000
    caught = sum(fc.repeat(["tests/test_x.py"], 20, flaky) is not None for _ in range(trials))
    assert abs(caught / trials - fc.power(20, 0.10)) < 0.03, caught


def test_each_run_gets_its_own_hash_seed() -> None:
    seeds: list[str] = []

    def record(files: Sequence[str], env: dict[str, str]) -> int:
        seeds.append(env["PYTHONHASHSEED"])
        return 0

    assert fc.repeat(["tests/test_x.py"], 4, record) is None
    assert seeds == ["1", "2", "3", "4"]


def test_main_stops_at_the_first_failing_run(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (repo / "tests" / "api" / "test_a.py").write_text("x = 2\n")
    calls: list[int] = []

    def fails_third(files: Sequence[str], env: dict[str, str]) -> int:
        calls.append(1)
        return 1 if len(calls) == 3 else 0

    assert fc.main(["--base", "base", "--root", str(repo), "--runs", "10"], runner=fails_third) == 1
    out = capsys.readouterr().out
    assert len(calls) == 3 and "Failed on run 3 of 10" in out and "10 runs catch a flaky test" in out


def test_main_passes_when_every_run_passes(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (repo / "tests" / "api" / "test_a.py").write_text("x = 2\n")
    assert fc.main(["--base", "base", "--root", str(repo), "--runs", "3"], runner=lambda files, env: 0) == 0
    assert "Passed all 3 runs." in capsys.readouterr().out


def test_main_with_nothing_changed(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert fc.main(["--base", "base", "--root", str(repo)], runner=lambda files, env: 1) == 0
    assert "No new or changed tests." in capsys.readouterr().out


def test_main_rejects_zero_runs(repo: Path) -> None:
    assert fc.main(["--base", "base", "--root", str(repo), "--runs", "0"]) == 2


def test_ci_runs_this_script_with_20_runs() -> None:
    ci = (fc.ROOT / ".github" / "workflows" / "ci.yml").read_text()
    assert 'python scripts/flake_check.py --base "$BASE" --runs 20' in ci
    assert "grep -v '^tests/bugs/'" not in ci


class Clock:
    """A clock a fake runner moves forward by the time one run takes."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _timed_runner(clock: Clock, seconds: float, fail_on: int = 0) -> tuple[fc.Runner, list[str]]:
    seeds: list[str] = []

    def runner(files: Sequence[str], env: dict[str, str]) -> int:
        seeds.append(env["PYTHONHASHSEED"])
        clock.now += seconds
        return 1 if len(seeds) == fail_on else 0

    return runner, seeds


def test_a_run_that_would_end_after_the_budget_does_not_start() -> None:
    clock = Clock()
    runner, seeds = _timed_runner(clock, 432.0)  # 7.2 minutes a run, as on pull request 16
    assert fc.repeat_within(["tests/test_x.py"], 20, runner, 22 * 60.0, clock) == (None, 3)
    assert seeds == ["1", "2", "3"]  # a fourth run would end at 28.8 minutes


def test_two_runs_are_done_whatever_the_budget() -> None:
    clock = Clock()
    runner, seeds = _timed_runner(clock, 3600.0)
    assert fc.repeat_within(["tests/test_x.py"], 20, runner, 60.0, clock) == (None, 2)
    assert seeds == ["1", "2"]


def test_short_runs_and_a_run_without_a_budget_do_all_of_them() -> None:
    clock = Clock()
    runner, seeds = _timed_runner(clock, 60.0)
    assert fc.repeat_within(["tests/test_x.py"], 20, runner, 22 * 60.0, clock) == (None, 20)
    slow_clock = Clock()
    slow, slow_seeds = _timed_runner(slow_clock, 3600.0)
    assert fc.repeat_within(["tests/test_x.py"], 5, slow, None, slow_clock) == (None, 5)
    assert len(seeds) == 20 and len(slow_seeds) == 5


def test_a_failure_inside_the_budget_is_reported_with_the_runs_that_passed() -> None:
    clock = Clock()
    runner, _ = _timed_runner(clock, 432.0, fail_on=3)
    assert fc.repeat_within(["tests/test_x.py"], 20, runner, 22 * 60.0, clock) == (3, 2)


def test_main_says_how_many_runs_it_did_and_what_they_can_detect(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (repo / "tests" / "api" / "test_a.py").write_text("x = 2\n")
    clock = Clock()
    runner, _ = _timed_runner(clock, 432.0)
    assert fc.main(["--base", "base", "--root", str(repo)], runner=runner, clock=clock) == 0
    last = capsys.readouterr().out.splitlines()[-1]
    assert last == ("Passed 3 of 20 runs and stopped: one more run would end after the time budget of 22 minutes. "
                    "3 runs catch a flaky test with probability 27% for a 10% flake, 14% for a 5% flake, 3% for a 1% flake.")
    assert fc.main(["--base", "base", "--root", str(repo), "--budget-minutes", "0"], runner=_timed_runner(Clock(), 432.0)[0]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "Passed all 20 runs."
    assert fc.main(["--base", "base", "--root", str(repo), "--budget-minutes", "-1"], runner=runner) == 2


def test_a_test_that_needs_a_running_stack_is_left_out_unless_the_stack_is_up() -> None:
    """Pull request 41 changed tests/services/network/test_cross_service.py; passed by name, its fixtures raised KeyError."""
    files = ["tests/api/test_a.py", "tests/services/network/test_cross_service.py", "tests/services/test_gateway.py"]
    assert fc.runnable(files, {}) == (["tests/api/test_a.py", "tests/services/test_gateway.py"], ["tests/services/network/test_cross_service.py"])
    assert fc.runnable(files, {"SVC_GATEWAY_URL": ""})[1] == ["tests/services/network/test_cross_service.py"]
    assert fc.runnable(files, {"SVC_GATEWAY_URL": "http://127.0.0.1:18080"}) == (files, [])


def test_every_folder_that_needs_a_stack_keeps_its_tests_out_of_collection_the_same_way() -> None:
    for folder, var in fc.NEEDS_STACK.items():
        conftest = (fc.ROOT / folder / "conftest.py").read_text(encoding="utf-8")
        assert f'os.environ.get("{var}")' in conftest and "collect_ignore_glob" in conftest, folder


def test_main_names_the_file_it_left_out_and_repeats_the_rest(repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("SVC_GATEWAY_URL", raising=False)
    network = repo / "tests" / "services" / "network"
    network.mkdir(parents=True)
    (network / "test_net.py").write_text("x = 1\n")
    (repo / "tests" / "api" / "test_a.py").write_text("x = 2\n")
    seen: list[list[str]] = []

    def runner(files, env):  # type: ignore[no-untyped-def]
        seen.append(list(files))
        return 0

    assert fc.main(["--base", "base", "--root", str(repo), "--runs", "2", "--budget-minutes", "0"], runner=runner) == 0
    assert seen == [["tests/api/test_a.py"]] * 2
    assert "Not repeated here, needs a running stack (make services-test runs it): tests/services/network/test_net.py" in capsys.readouterr().out
