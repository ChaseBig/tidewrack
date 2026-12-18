"""Run new and changed tests many times before merge; one failure blocks it.

    python scripts/flake_check.py --base origin/main            # 20 runs
    python scripts/flake_check.py --base origin/main --runs 30

Which tests run:

- every added or modified tests/**/test_*.py file,
- every test file under the directory of an added or modified helper or
  conftest in tests/ (tests/api/checks.py, tests/e2e/conftest.py), since a
  flaky helper makes every test that calls it flaky.

A test file under a folder that needs a running stack (NEEDS_STACK) is left out unless
the variable that names the stack is set: its conftest keeps it out of collection, and a
file passed to pytest by name skips that rule and errors in its fixtures. The job that
starts the stack runs those tests (`make services-test`), and the check prints each file
it left out.

Each run uses a different PYTHONHASHSEED, so set and dict-of-set ordering
changes between runs.

Detection power: a test that fails with probability p in one run is caught by
n runs with probability 1 - (1 - p)^n. With the default 20 runs that is 88% for
a 10% flake, 64% for 5% and 18% for 1%. Measured on the old 5-run check:
a 10% flake passed 7 of 12 trials (theory 59%). Flakes that depend on test
order, the clock or the machine are out of reach here; the nightly job runs
the full suite five times on one commit for those.

Time budget: the CI job has 30 minutes, and a change that touches most test
files cannot be repeated 20 times in that. On pull request 16 one run took 7
minutes and the job was cancelled in its fifth run. The script now stops before
a run that would end after --budget-minutes (22 by default), measured from the
runs it has done. It always does two runs, and it prints how many it did and
what that number can detect.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RUNS = 20
DEFAULT_BUDGET_MINUTES = 22.0
MIN_RUNS = 2  # one run cannot show a test that passes and fails on the same commit

# Folder of tests that run only against a started stack, and the variable that says one is up.
NEEDS_STACK = {"tests/services/network/": "SVC_GATEWAY_URL"}

Runner = Callable[[Sequence[str], dict[str, str]], int]


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {result.stderr.strip()}")
    return result.stdout


def changed(root: Path, base: str) -> list[str]:
    """Added or modified paths under tests/ on this branch, committed or not."""
    _git(root, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")
    committed = _git(root, "diff", "--name-only", "--no-renames", "--diff-filter=AM", f"{base}...HEAD", "--", "tests/")
    pending = _git(root, "diff", "--name-only", "--no-renames", "--diff-filter=AM", "HEAD", "--", "tests/")
    untracked = _git(root, "ls-files", "--others", "--exclude-standard", "--", "tests/")
    return sorted({p for p in (committed + pending + untracked).split() if p})


def _is_test_file(path: Path) -> bool:
    return path.suffix == ".py" and path.name.startswith("test_")


def select(root: Path, paths: Sequence[str]) -> list[str]:
    """Test files to repeat: the changed ones, plus every test that a changed helper or conftest reaches."""
    chosen: set[str] = set()
    for rel in paths:
        path = root / rel
        if path.suffix != ".py" or not path.exists():
            continue
        if _is_test_file(path):
            chosen.add(rel)
            continue
        for test in path.parent.rglob("test_*.py"):
            chosen.add(test.relative_to(root).as_posix())
    return sorted(chosen)


def runnable(files: Sequence[str], env: dict[str, str] | None = None) -> tuple[list[str], list[str]]:
    """Split files into those this check can repeat here and those that need a stack that is not up."""
    source = os.environ if env is None else env
    kept: list[str] = []
    left_out: list[str] = []
    for rel in files:
        needs = next((var for folder, var in NEEDS_STACK.items() if rel.startswith(folder)), None)
        (left_out if needs and not source.get(needs) else kept).append(rel)
    return kept, left_out


def power(runs: int, p: float) -> float:
    """Chance that `runs` runs see at least one failure of a test that fails with probability p."""
    if runs < 1 or not 0.0 <= p <= 1.0:
        raise ValueError(f"need runs >= 1 and 0 <= p <= 1, got runs={runs}, p={p}")
    return 1.0 - (1.0 - p) ** runs


def power_line(runs: int) -> str:
    parts = [f"{round(power(runs, p) * 100)}% for a {round(p * 100)}% flake" for p in (0.10, 0.05, 0.01)]
    return f"{runs} runs catch a flaky test with probability {', '.join(parts)}."


def pytest_runner(files: Sequence[str], env: dict[str, str]) -> int:
    cmd = [sys.executable, "-m", "pytest", *files, "-q", "-p", "no:cacheprovider", "--no-cov"]
    return subprocess.run(cmd, cwd=ROOT, env={**os.environ, **env}, check=False).returncode


def repeat_within(files: Sequence[str], runs: int, runner: Runner, budget_seconds: float | None = None,
                  clock: Callable[[], float] = time.monotonic) -> tuple[int | None, int]:
    """Run the files up to `runs` times. Returns the 1-based run that failed (or None) and the number of runs that passed.

    With a budget, a run does not start when the runs so far say it would end after the budget. The first
    MIN_RUNS runs always start."""
    start = clock()
    done = 0
    for i in range(1, runs + 1):
        if budget_seconds is not None and done >= MIN_RUNS:
            spent = clock() - start
            if spent + spent / done > budget_seconds:
                break
        print(f"run {i} of {runs}", flush=True)
        if runner(files, {"PYTHONHASHSEED": str(i)}) != 0:
            return i, done
        done += 1
    return None, done


def repeat(files: Sequence[str], runs: int, runner: Runner) -> int | None:
    """Run the files `runs` times. Returns the 1-based run that failed, or None when all passed."""
    return repeat_within(files, runs, runner)[0]


def main(argv: list[str] | None = None, runner: Runner = pytest_runner, clock: Callable[[], float] = time.monotonic) -> int:
    parser = argparse.ArgumentParser(description="Repeat new and changed tests; one failure blocks the merge.")
    parser.add_argument("--base", required=True, help="git ref to compare against, e.g. origin/main")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--runs", type=int, default=DEFAULT_RUNS)
    parser.add_argument("--budget-minutes", type=float, default=DEFAULT_BUDGET_MINUTES,
                        help="stop before a run that would end after this many minutes; 0 means no budget")
    args = parser.parse_args(argv)
    if args.runs < 1:
        print("--runs must be at least 1", file=sys.stderr)
        return 2
    if args.budget_minutes < 0:
        print("--budget-minutes must be 0 or more", file=sys.stderr)
        return 2
    try:
        files, left_out = runnable(select(args.root, changed(args.root, args.base)))
    except RuntimeError as exc:
        print(f"flake check could not run: {exc}", file=sys.stderr)
        return 2
    for rel in left_out:
        print(f"Not repeated here, needs a running stack (make services-test runs it): {rel}")
    if not files:
        print("No new or changed tests.")
        return 0
    print("\n".join(files))
    print(power_line(args.runs))
    failed, done = repeat_within(files, args.runs, runner, args.budget_minutes * 60 or None, clock)
    if failed is not None:
        print(f"Failed on run {failed} of {args.runs}: a test that passes and fails on the same commit is flaky. Fix it before merge.")
        return 1
    if done < args.runs:
        print(f"Passed {done} of {args.runs} runs and stopped: one more run would end after the time budget of "
              f"{args.budget_minutes:g} minutes. {power_line(done)}")
        return 0
    print(f"Passed all {args.runs} runs.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
