"""Diff mutation: which lines get mutants, and that a surviving mutant fails the run."""

from __future__ import annotations

import ast
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("diff_mutation", ROOT / "scripts" / "diff_mutation.py")
assert _spec and _spec.loader
dm = importlib.util.module_from_spec(_spec)
sys.modules["diff_mutation"] = dm
_spec.loader.exec_module(dm)

SOURCE = '''"""Module docstring."""


def flag(value, limit, faults):
    """Function docstring."""
    if "hide_it" in faults:
        return "hidden"
    if value > limit and limit != 0:
        return "high"
    note = f"limit {limit}"  # mutation: equivalent message text only
    return "ok"
'''


def descriptions(lines: set[int] | None = None) -> set[tuple[int, str]]:
    return {(m.line, m.description) for m in dm.mutants_for("mod.py", SOURCE, lines)}


def test_changed_lines_only() -> None:
    assert {line for line, _ in descriptions({8})} == {8}
    assert descriptions({8}) == {(8, "Gt -> GtE"), (8, "NotEq -> Eq"), (8, "And -> Or"), (8, "0 -> 1")}


def test_docstrings_equivalent_lines_and_fault_bodies_get_no_mutants() -> None:
    lines = {line for line, _ in descriptions()}
    assert 1 not in lines and 5 not in lines  # docstrings
    assert 7 not in lines  # runs only with a planted fault on
    assert 10 not in lines  # marked equivalent


def test_the_fault_switch_itself_is_mutated() -> None:
    """Flipping `in faults` turns the fault on in the clean app, so that mutant must exist."""
    assert (6, "In -> NotIn") in descriptions()


def test_every_mutant_is_valid_python_that_differs_from_the_original() -> None:
    original = ast.unparse(ast.parse(SOURCE))
    for m in dm.mutants_for("mod.py", SOURCE, None):
        assert m.source != original
        ast.parse(m.source)


def test_hunk_header_without_a_count_is_one_line() -> None:
    match = dm.HUNK.search("@@ -3 +7 @@ def x():")
    assert match and match.group(1) == "7" and match.group(2) is None


def test_a_survivor_fails_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mutant = dm.Mutant("app/x.py", 3, "Gt -> GtE", "")
    monkeypatch.setattr(dm, "changed_lines", lambda base, paths: {"app/x.py": {3}})
    monkeypatch.setattr(dm, "changed_tests", lambda base: ())  # tmp_path is not a git checkout
    monkeypatch.setattr(dm, "mutants_for", lambda path, source, lines: [mutant])
    monkeypatch.setattr(dm, "run_all", lambda mutants, tests, workers, timeout: [dm.Outcome(mutant, killed=False, detail="every test passed")])
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "x.py").write_text("x = 1\n")
    monkeypatch.setattr(dm, "REPO", tmp_path)
    out = tmp_path / "report.md"
    assert dm.main(["--out", str(out)]) == 1
    text = out.read_text()
    assert "1 survived" in text and "**survived**" in text


def test_the_unmutated_copy_must_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    mutant = dm.Mutant("app/x.py", 3, "Gt -> GtE", "")
    monkeypatch.setattr(dm, "_check_isolation", lambda work: None)
    monkeypatch.setattr(dm, "_run_tests", lambda work, tests, timeout: (1, "FAILED tests/api/test_api.py::test_x"))
    monkeypatch.setattr(dm.shutil, "copytree", lambda src, dst, ignore=None: Path(dst).mkdir(parents=True))
    with pytest.raises(RuntimeError, match="unmutated copy fails"):
        dm.run_all([mutant], ("tests/api",), 1, 10)


def test_schema_prose_gets_no_mutants_but_response_text_does() -> None:
    source = 'from pydantic import Field\nx = Field(description="days averaged")\ny = Field(default="days averaged")\n'
    found = {(m.line, m.description) for m in dm.mutants_for("mod.py", source, None)}
    assert not any(line == 2 for line, _ in found)
    assert (3, "'days averaged' -> ''") in found


def test_code_that_runs_in_the_clean_app_is_mutated_even_next_to_a_fault_name() -> None:
    """`if "x" not in faults` was skipped, though its body runs with no fault on."""
    source = (
        "def f(v, faults):\n"
        '    if "x" not in faults and v > 1:\n'
        '        return "clean"\n'
        '    if "y" in faults or v > 5:\n'
        '        return "either"\n'
        '    if "z" in faults and v > 9:\n'
        '        return "fault only"\n'
        "    return None\n"
    )
    lines = {m.line for m in dm.mutants_for("mod.py", source, None)}
    assert {2, 3, 4, 5} <= lines
    assert 7 not in lines


def test_a_deleted_line_mutates_its_neighbours(monkeypatch: pytest.MonkeyPatch) -> None:
    diff = "diff --git a/app/x.py b/app/x.py\n--- a/app/x.py\n+++ b/app/x.py\n@@ -5,2 +4,0 @@ def f():\n"
    monkeypatch.setattr(dm, "_git", lambda *args: "abc123\n" if args[0] == "merge-base" else diff)
    assert dm.changed_lines("origin/main", ["app/"]) == {"app/x.py": {4, 5}}


def test_the_tests_that_name_a_module_are_found(tmp_path: Path) -> None:
    files = {
        "tests/api/test_a.py": "from app.flagging import flag\n",
        "tests/api/test_b.py": "from app import logic, flagging\n",
        "tests/api/test_c.py": "import app.flagging_extra\nfrom app import flagging_extra\n",
        "tests/api/helper.py": "from app.flagging import flag\n",
        "tests/oracles/test_d.py": "import oracles.results\n",
        "tests/api/sub/test_e.py": "x = 'app.flagging'\n",
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    tests = ("tests/api", "tests/oracles", "tests/missing")
    assert dm.near_tests("app/flagging.py", tests, tmp_path) == ("tests/api/sub/test_e.py", "tests/api/test_a.py", "tests/api/test_b.py")
    assert dm.near_tests("oracles/results.py", tests, tmp_path) == ("tests/oracles/test_d.py",)
    assert dm.near_tests("app/__init__.py", tests, tmp_path) == ()
    assert dm.near_tests("app/web/page.py", tests, tmp_path) == ()
    assert dm.near_tests("app/flagging.py", ("tests/api/test_b.py",), tmp_path) == ("tests/api/test_b.py",)
    assert dm.near_tests("app/flagging.py", tests, tmp_path, first=("tests/api/test_b.py", "tests/api/test_other.py")) == (
        "tests/api/test_b.py", "tests/api/sub/test_e.py", "tests/api/test_a.py")  # a test file the change touched comes first
    (tmp_path / "tests/oracles/test_flagging_units.py").write_text("import app.flagging\n")
    assert dm.near_tests("app/flagging.py", tests, tmp_path) == (
        "tests/oracles/test_flagging_units.py", "tests/api/sub/test_e.py", "tests/api/test_a.py", "tests/api/test_b.py")


def test_a_mutant_that_passes_the_near_tests_still_meets_the_whole_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "x.py").write_text("A = 1\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text("import app.x\n")
    (tmp_path / "tests" / "test_y.py").write_text("")
    monkeypatch.setattr(dm, "REPO", tmp_path)
    monkeypatch.setattr(dm, "_check_isolation", lambda work: None)
    calls: list[tuple[str, ...]] = []

    def survive(work: Path, tests: tuple[str, ...], timeout: int) -> tuple[int, str]:
        calls.append(tests)
        return 0, "every test passed"

    monkeypatch.setattr(dm, "_run_tests", survive)
    mutant = dm.Mutant("app/x.py", 1, "1 -> 2", "A = 2\n")
    outcomes = dm.run_all([mutant], ("tests",), 1, 10)
    assert [o.killed for o in outcomes] == [False]
    assert calls == [("tests",), ("tests/test_x.py",), ("tests",)]  # the unmutated copy, the near tests, then the whole list

    calls.clear()

    def die_near(work: Path, tests: tuple[str, ...], timeout: int) -> tuple[int, str]:
        calls.append(tests)
        return (0, "every test passed") if len(calls) == 1 else (1, "FAILED tests/test_x.py::test_x")

    monkeypatch.setattr(dm, "_run_tests", die_near)
    outcomes = dm.run_all([mutant], ("tests",), 1, 10)
    assert [o.killed for o in outcomes] == [True] and calls == [("tests",), ("tests/test_x.py",)]  # killed by the near tests alone


def test_the_test_files_a_change_touched_are_listed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=Dev", "-c", "user.email=dev@example.test", *args], check=True, capture_output=True)

    git("init", "-q")
    for name in ("tests/api/test_old.py", "tests/api/test_edited.py", "tests/api/helper.py", "app/x.py"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("x = 1\n")
    git("add", ".")
    git("commit", "-q", "-m", "base")
    git("branch", "base")
    (tmp_path / "tests/api/test_edited.py").write_text("x = 2\n")
    (tmp_path / "tests/api/helper.py").write_text("x = 2\n")
    (tmp_path / "tests/api/test_new.py").write_text("x = 1\n")
    (tmp_path / "app/x.py").write_text("x = 2\n")
    git("add", ".")
    git("commit", "-q", "-m", "change")
    (tmp_path / "tests/api/test_old.py").write_text("x = 3\n")  # edited and not committed: the working tree counts
    monkeypatch.setattr(dm, "REPO", tmp_path)
    assert dm.changed_tests("base") == ("tests/api/test_edited.py", "tests/api/test_new.py", "tests/api/test_old.py")



def test_a_mutant_whose_tests_time_out_is_not_counted_as_killed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Review 58: a timeout returned -1 and was scored as killed, though no test had failed.
    (tmp_path / "app").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "app" / "x.py").write_text("A = 1\n")
    monkeypatch.setattr(dm, "REPO", tmp_path)
    monkeypatch.setattr(dm, "_check_isolation", lambda work: None)
    calls: list[tuple[str, ...]] = []

    def clean_then_hang(work: Path, tests: tuple[str, ...], timeout: int) -> tuple[int, str]:
        calls.append(tests)
        return (0, "every test passed") if len(calls) == 1 else (dm.TIMED_OUT, "timed out")

    monkeypatch.setattr(dm, "_run_tests", clean_then_hang)
    outcomes = dm.run_all([dm.Mutant("app/x.py", 1, "1 -> 2", "A = 2\n")], ("tests",), 1, 10)
    assert [(o.killed, o.detail) for o in outcomes] == [(False, "timed out")]
