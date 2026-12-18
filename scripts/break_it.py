"""Run the checks against an edit under app/ and say what caught it.

    make break-it                  # after changing a file under app/
    python scripts/break_it.py

Order: the check catalog on the edited app, then pytest on tests/api and tests/oracles, then
the browser suite. An edit that touches only app/web/ gets the browser suite before pytest.
The run stops at the first stage that goes red and names the check or test that failed.

Exit code 0 when a check caught the edit, 1 when none did, 2 when app/ has no edit or git
cannot say.

Nothing from app/ is imported here. Each stage runs in a subprocess, so an edit that stops the
app from importing is reported as caught and does not end in a traceback from this script.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import textwrap
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# One local run of scripts/diff_mutation.py --all-lines --paths app/. quality/README.md reports
# the same figure, and tests/quality/test_break_it.py fails if the two differ.
MUTATION_SCORE = "74.2% (374 of 504 mutants killed)"

PYTEST_TARGETS = ("tests/api", "tests/oracles")
BROWSER_TARGETS = ("tests/e2e",)
WEB_PREFIX = "app/web/"


class GitError(RuntimeError):
    """git could not list the edits under app/."""


@dataclass(frozen=True)
class Edit:
    tracked: tuple[str, ...]
    untracked: tuple[str, ...]

    @property
    def paths(self) -> tuple[str, ...]:
        return self.tracked + self.untracked

    @property
    def web_only(self) -> bool:
        return bool(self.paths) and all(p.startswith(WEB_PREFIX) for p in self.paths)


@dataclass(frozen=True)
class Outcome:
    stage: str
    ran: bool
    caught: bool
    by: str = ""
    message: str = ""
    note: str = ""


def _git_lines(root: Path, *args: str) -> tuple[str, ...]:
    try:
        result = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=False)
    except OSError as exc:
        raise GitError(f"cannot run git: {exc}") from exc
    if result.returncode != 0:
        raise GitError(result.stderr.strip() or f"git {' '.join(args)} exited {result.returncode}")
    return tuple(sorted(line for line in result.stdout.splitlines() if line.strip()))


def edited_paths(root: Path = ROOT) -> Edit:
    """Files under app/ that differ from HEAD (staged or not), and new files git does not track yet."""
    if not (root / "app").is_dir():
        raise GitError(f"{root} has no app/ folder")
    tracked = _git_lines(root, "diff", "--name-only", "HEAD", "--", "app")
    untracked = _git_lines(root, "ls-files", "--others", "--exclude-standard", "--", "app")
    return Edit(tracked=tracked, untracked=untracked)


def stage_env(evidence_dir: str) -> dict[str, str]:
    """The caller's environment with no planted fault, so a red stage is the edit's doing."""
    env = {k: v for k, v in os.environ.items() if k != "LRD_FAULTS"}
    env["LRD_ENV"] = "local"
    env["LRD_EVIDENCE_DIR"] = evidence_dir
    return env


def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else ""


def run_catalog(root: Path = ROOT) -> Outcome:
    """The API check catalog against the edited app with no fault planted."""
    stage = "check catalog"
    script = root / "scripts" / "fault_demo.py"
    if not script.is_file():
        return Outcome(stage, ran=False, caught=False, note=f"{script} is missing")
    with tempfile.TemporaryDirectory(prefix="break-it-") as tmp:
        out = Path(tmp) / "clean.json"
        result = subprocess.run(
            [sys.executable, str(script), "--clean-only", "--json", str(out)],
            cwd=root, env=stage_env(tmp), capture_output=True, text=True, check=False,
        )
        doc: object = None
        if out.is_file():
            try:
                doc = json.loads(out.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                doc = None
    red = doc.get("red") if isinstance(doc, dict) else None
    if result.returncode == 0 and isinstance(doc, dict) and doc.get("clean_app_passes") is True:
        return Outcome(stage, ran=True, caught=False, note=f"{doc.get('checks', 'all')} checks pass")
    if result.returncode == 1 and isinstance(red, dict) and red:
        names = sorted(str(name) for name in red)
        first = red[names[0]]
        message = str(first[0]) if isinstance(first, list) and first else ""
        return Outcome(stage, ran=True, caught=True, by=", ".join(names), message=message)
    # No result file: the app did not import or start, which is also a catch.
    return Outcome(
        stage, ran=True, caught=True,
        by=f"the app failed to load (exit code {result.returncode})",
        message=_last_line(result.stderr) or _last_line(result.stdout),
    )


def run_pytest(root: Path, targets: tuple[str, ...], stage: str) -> Outcome:
    """pytest on `targets`, stopping at the first failure. Failure evidence goes to a temporary folder."""
    missing = [t for t in targets if not (root / t).exists()]
    if missing:
        return Outcome(stage, ran=False, caught=False, note=f"{', '.join(missing)} not found")
    with tempfile.TemporaryDirectory(prefix="break-it-") as tmp:
        # pytest cuts the summary line to the terminal width, which drops the message after a long test id.
        env = {**stage_env(tmp), "COLUMNS": "1000"}
        result = subprocess.run(
            [sys.executable, "-m", "pytest", *targets, "-x", "-rfE", "-p", "no:cacheprovider"],
            cwd=root, env=env, capture_output=True, text=True, check=False,
        )
    if result.returncode == 0:
        # No -q here: the repo's addopts already has one, and a second hides the "N passed" line.
        return Outcome(stage, ran=True, caught=False, note=_last_line(result.stdout).strip("= "))
    if result.returncode == 5:
        return Outcome(stage, ran=False, caught=False, note="pytest collected no tests")
    for line in result.stdout.splitlines():
        for prefix in ("FAILED ", "ERROR "):
            if line.startswith(prefix):
                nodeid, _, message = line[len(prefix):].partition(" - ")
                return Outcome(stage, ran=True, caught=True, by=nodeid.strip(), message=message.strip())
    return Outcome(
        stage, ran=True, caught=True,
        by=f"pytest exited {result.returncode} without naming a test",
        message=_last_line(result.stdout) or _last_line(result.stderr),
    )


def run_api_suites(root: Path = ROOT) -> Outcome:
    return run_pytest(root, PYTEST_TARGETS, "pytest tests/api tests/oracles")


def run_browser(root: Path = ROOT) -> Outcome:
    stage = "browser suite"
    if importlib.util.find_spec("playwright") is None:
        return Outcome(stage, ran=False, caught=False, note="Playwright is not installed; make setup installs it")
    return run_pytest(root, BROWSER_TARGETS, stage)


def restore_hint(edit: Edit) -> str:
    parts: list[str] = []
    if edit.tracked:
        parts.append(f"git checkout HEAD -- {' '.join(edit.tracked)}")
    if edit.untracked:
        parts.append(f"rm {' '.join(edit.untracked)}")
    return " && ".join(parts)


def main(argv: list[str] | None = None, root: Path = ROOT) -> int:
    parser = argparse.ArgumentParser(description="Run the checks against an edit under app/ and say what caught it.")
    parser.parse_args(argv)
    try:
        edit = edited_paths(root)
    except GitError as exc:
        print(f"break-it needs a git checkout to see what changed: {exc}", file=sys.stderr)
        return 2
    if not edit.paths:
        print("Nothing under app/ differs from HEAD. Change a file there, then run make break-it again.")
        return 2
    print(f"Edited under app/: {', '.join(edit.paths)}")
    print(
        f"Whole-app mutation testing scored {MUTATION_SCORE}, so an edit that no check notices is possible. "
        "quality/README.md says where the survivors were."
    )
    stages = [run_catalog, run_browser, run_api_suites] if edit.web_only else [run_catalog, run_api_suites, run_browser]
    skipped: list[Outcome] = []
    for number, stage in enumerate(stages, start=1):
        outcome = stage(root)
        if not outcome.ran:
            skipped.append(outcome)
            print(f"{number}. {outcome.stage}: not run ({outcome.note})", flush=True)
            continue
        if not outcome.caught:
            print(f"{number}. {outcome.stage}: green ({outcome.note})", flush=True)
            continue
        print(f"{number}. {outcome.stage}: red", flush=True)
        print(f"\nCaught by {outcome.by}")
        if outcome.message:
            print(textwrap.indent(textwrap.shorten(outcome.message, width=400, placeholder=" ..."), "  "))
        print(f"\nRestore with: {restore_hint(edit)}")
        return 0
    if skipped:
        print(f"\nNo stage that ran caught this edit; {', '.join(o.stage for o in skipped)} did not run.")
    else:
        print("\nNo check caught this edit. That is a gap in the suite.")
    print(f"Restore with: {restore_hint(edit)}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
