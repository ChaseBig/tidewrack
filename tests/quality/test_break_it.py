"""scripts/break_it.py (make break-it): find the edit under app/, run the checks, name what caught it."""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable, Iterator

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("break_it", ROOT / "scripts" / "break_it.py")
assert SPEC and SPEC.loader
bi = importlib.util.module_from_spec(SPEC)
sys.modules["break_it"] = bi
SPEC.loader.exec_module(bi)

SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__", ".pytest_cache", ".hypothesis", ".mypy_cache", ".ruff_cache"}
FLAG_LINE = "    return judge(reading, reference)\n"


def git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=break-it-test", "-c", "user.email=break-it@example.invalid", "-c", "commit.gpgsign=false", *args],
        cwd=root, check=True, capture_output=True, text=True,
    )


def repo_files() -> list[Path]:
    """The repo's files relative to ROOT: git's list when there is one, a walk of the folder when there is not."""
    listed = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True, check=False)
    if listed.returncode == 0 and listed.stdout:
        return [Path(name) for name in listed.stdout.split("\0") if name and (ROOT / name).is_file()]
    found: list[Path] = []
    for folder, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        found.extend((Path(folder) / name).relative_to(ROOT) for name in files)
    return found


@pytest.fixture
def small_repo(tmp_path: Path) -> Path:
    """A git repo with one committed file under app/ and one outside it."""
    (tmp_path / "app" / "web").mkdir(parents=True)
    (tmp_path / "app" / "logic.py").write_text("X = 1\n")
    (tmp_path / "app" / "web" / "index.html").write_text("<p>one</p>\n")
    (tmp_path / "notes.txt").write_text("one\n")
    git(tmp_path, "init", "-q")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "start")
    return tmp_path


@pytest.fixture(scope="module")
def repo_copy(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """This repo's files committed in a fresh git repo, so an edit there is the only diff."""
    copy = tmp_path_factory.mktemp("break-it-copy")
    for relative in repo_files():
        target = copy / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relative, target)
    git(copy, "init", "-q")
    git(copy, "add", "-A")
    git(copy, "commit", "-q", "-m", "copy")
    yield copy


def stage_stub(name: str, calls: list[str], **fields: object) -> Callable[[Path], object]:
    def run(root: Path) -> object:
        calls.append(name)
        return bi.Outcome(name, **fields)

    return run


def test_the_printed_mutation_score_is_the_one_quality_readme_reports() -> None:
    text = (ROOT / "quality" / "README.md").read_text(encoding="utf-8")
    assert "74.2% (374 of 504)" in text
    assert bi.MUTATION_SCORE.startswith("74.2% (374 of 504 ")


def test_a_clean_tree_has_no_edit(small_repo: Path) -> None:
    edit = bi.edited_paths(small_repo)
    assert edit.paths == () and edit.web_only is False


def test_edits_are_found_staged_unstaged_and_untracked_and_only_under_app(small_repo: Path) -> None:
    (small_repo / "notes.txt").write_text("two\n")
    assert bi.edited_paths(small_repo).paths == ()
    (small_repo / "app" / "logic.py").write_text("X = 2\n")
    assert bi.edited_paths(small_repo) == bi.Edit(tracked=("app/logic.py",), untracked=())
    git(small_repo, "add", "app/logic.py")
    assert bi.edited_paths(small_repo).tracked == ("app/logic.py",)
    (small_repo / "app" / "extra.py").write_text("Y = 1\n")
    edit = bi.edited_paths(small_repo)
    assert edit == bi.Edit(tracked=("app/logic.py",), untracked=("app/extra.py",))
    assert edit.web_only is False
    assert bi.restore_hint(edit) == "git checkout HEAD -- app/logic.py && rm app/extra.py"


def test_an_edit_only_under_app_web_is_web_only(small_repo: Path) -> None:
    (small_repo / "app" / "web" / "index.html").write_text("<p>two</p>\n")
    assert bi.edited_paths(small_repo).web_only is True


def test_a_folder_that_is_not_a_git_checkout_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    with pytest.raises(bi.GitError, match="no app/ folder"):
        bi.edited_paths(tmp_path)
    (tmp_path / "app").mkdir()
    with pytest.raises(bi.GitError):
        bi.edited_paths(tmp_path)
    assert bi.main([], root=tmp_path) == 2
    assert "needs a git checkout" in capsys.readouterr().err


def test_no_edit_exits_2_and_runs_no_stage(small_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    calls: list[str] = []
    for name in ("run_catalog", "run_api_suites", "run_browser"):
        monkeypatch.setattr(bi, name, stage_stub(name, calls, ran=True, caught=False))
    assert bi.main([], root=small_repo) == 2
    assert calls == [] and "Nothing under app/ differs from HEAD" in capsys.readouterr().out


def test_stages_run_without_a_planted_fault(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LRD_FAULTS", "naive_censor")
    env = bi.stage_env("/tmp/evidence")
    assert "LRD_FAULTS" not in env and env["LRD_ENV"] == "local" and env["LRD_EVIDENCE_DIR"] == "/tmp/evidence"


def test_pytest_stage_names_the_first_failing_test_and_its_message(tmp_path: Path) -> None:
    (tmp_path / "test_a.py").write_text("def test_green():\n    assert 1 == 1\n\n\ndef test_red():\n    assert 1 == 2\n\n\ndef test_later():\n    assert 3 == 4\n")
    outcome = bi.run_pytest(tmp_path, ("test_a.py",), "stage")
    assert outcome.ran and outcome.caught and outcome.by == "test_a.py::test_red", outcome
    assert "1 == 2" in outcome.message


def test_pytest_stage_keeps_the_message_after_a_test_id_longer_than_a_terminal_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COLUMNS", "80")
    name = "test_" + "a_long_name_" * 10 + "end"
    (tmp_path / "test_a.py").write_text(f"def {name}():\n    assert 401 == 403\n")
    outcome = bi.run_pytest(tmp_path, ("test_a.py",), "stage")
    assert outcome.caught and outcome.by == f"test_a.py::{name}", outcome
    assert "401 == 403" in outcome.message


def test_pytest_stage_is_green_when_every_test_passes(tmp_path: Path) -> None:
    (tmp_path / "test_a.py").write_text("def test_green():\n    assert 1 == 1\n")
    outcome = bi.run_pytest(tmp_path, ("test_a.py",), "stage")
    assert outcome.ran and not outcome.caught and "1 passed" in outcome.note, outcome


def test_pytest_stage_counts_a_file_that_cannot_be_collected_as_caught(tmp_path: Path) -> None:
    (tmp_path / "test_a.py").write_text("import module_that_does_not_exist_anywhere\n\n\ndef test_green():\n    assert 1 == 1\n")
    outcome = bi.run_pytest(tmp_path, ("test_a.py",), "stage")
    assert outcome.ran and outcome.caught and outcome.by.startswith("test_a.py"), outcome


def test_pytest_stage_does_not_count_a_missing_or_empty_target_as_a_run(tmp_path: Path) -> None:
    missing = bi.run_pytest(tmp_path, ("tests/absent",), "stage")
    assert not missing.ran and not missing.caught and "tests/absent not found" in missing.note
    (tmp_path / "test_a.py").write_text("X = 1\n")
    empty = bi.run_pytest(tmp_path, ("test_a.py",), "stage")
    assert not empty.ran and not empty.caught and empty.note == "pytest collected no tests"


def test_browser_stage_says_so_when_playwright_is_absent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(bi.importlib.util, "find_spec", lambda name: None)
    outcome = bi.run_browser(tmp_path)
    assert not outcome.ran and not outcome.caught and "Playwright is not installed" in outcome.note


def test_the_catalog_is_green_on_the_app_as_committed(repo_copy: Path) -> None:
    outcome = bi.run_catalog(repo_copy)
    assert outcome.ran and not outcome.caught and outcome.note.endswith("checks pass"), outcome


def test_an_edit_to_the_flag_logic_is_caught_by_the_catalog_and_named(
    repo_copy: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    logic = repo_copy / "app" / "logic.py"
    original = logic.read_text(encoding="utf-8")
    assert original.count(FLAG_LINE) == 1
    calls: list[str] = []
    monkeypatch.setattr(bi, "run_api_suites", stage_stub("run_api_suites", calls, ran=True, caught=False))
    monkeypatch.setattr(bi, "run_browser", stage_stub("run_browser", calls, ran=True, caught=False))
    try:
        logic.write_text(original.replace(FLAG_LINE, '    return "in_range"\n'), encoding="utf-8")
        assert bi.main([], root=repo_copy) == 0
    finally:
        logic.write_text(original, encoding="utf-8")
    out = capsys.readouterr().out
    assert "Edited under app/: app/logic.py" in out and "1. check catalog: red" in out
    assert "Caught by " in out and "results_match_answer_key" in out
    assert "74.2% (374 of 504 mutants killed)" in out
    assert "Restore with: git checkout HEAD -- app/logic.py" in out
    assert calls == []


def test_an_edit_that_stops_the_app_importing_is_reported_as_caught(repo_copy: Path) -> None:
    logic = repo_copy / "app" / "logic.py"
    original = logic.read_text(encoding="utf-8")
    try:
        logic.write_text(original + "\ndef broken(:\n", encoding="utf-8")
        outcome = bi.run_catalog(repo_copy)
    finally:
        logic.write_text(original, encoding="utf-8")
    assert outcome.ran and outcome.caught and outcome.by.startswith("the app failed to load"), outcome
    assert "SyntaxError" in outcome.message


def test_an_edit_nothing_catches_exits_1_and_says_it_is_a_gap(small_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    (small_repo / "app" / "logic.py").write_text("X = 2\n")
    calls: list[str] = []
    for name in ("run_catalog", "run_api_suites", "run_browser"):
        monkeypatch.setattr(bi, name, stage_stub(name, calls, ran=True, caught=False, note="ok"))
    assert bi.main([], root=small_repo) == 1
    assert calls == ["run_catalog", "run_api_suites", "run_browser"]
    out = capsys.readouterr().out
    assert "No check caught this edit. That is a gap in the suite." in out
    assert "Restore with: git checkout HEAD -- app/logic.py" in out


def test_a_stage_that_did_not_run_is_named_when_nothing_caught_the_edit(small_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    (small_repo / "app" / "logic.py").write_text("X = 2\n")
    calls: list[str] = []
    monkeypatch.setattr(bi, "run_catalog", stage_stub("check catalog", calls, ran=True, caught=False, note="ok"))
    monkeypatch.setattr(bi, "run_api_suites", stage_stub("api", calls, ran=True, caught=False, note="ok"))
    monkeypatch.setattr(bi, "run_browser", stage_stub("browser suite", calls, ran=False, caught=False, note="Playwright is not installed"))
    assert bi.main([], root=small_repo) == 1
    out = capsys.readouterr().out
    assert "3. browser suite: not run (Playwright is not installed)" in out
    assert "No stage that ran caught this edit; browser suite did not run." in out
    assert "That is a gap" not in out


def test_a_page_only_edit_runs_the_browser_suite_before_pytest_and_stops_at_the_catch(
    small_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (small_repo / "app" / "web" / "index.html").write_text("<p>two</p>\n")
    calls: list[str] = []
    monkeypatch.setattr(bi, "run_catalog", stage_stub("check catalog", calls, ran=True, caught=False, note="ok"))
    monkeypatch.setattr(bi, "run_api_suites", stage_stub("api", calls, ran=True, caught=False, note="ok"))
    monkeypatch.setattr(
        bi, "run_browser",
        stage_stub("browser suite", calls, ran=True, caught=True, by="tests/e2e/test_member_page.py::test_x", message="expected 'one'"),
    )
    assert bi.main([], root=small_repo) == 0
    assert calls == ["check catalog", "browser suite"]
    out = capsys.readouterr().out
    assert "Caught by tests/e2e/test_member_page.py::test_x" in out and "expected 'one'" in out
