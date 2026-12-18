"""scripts/mutation_score.py: what `make mutation` fails on."""

from __future__ import annotations

import importlib.util
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("mutation_score", ROOT / "scripts" / "mutation_score.py")
assert SPEC and SPEC.loader
ms = importlib.util.module_from_spec(SPEC)
sys.modules["mutation_score"] = ms
SPEC.loader.exec_module(ms)


def cache(root: Path, mutants: dict[str, list[str]]) -> Path:
    """A .mutmut-cache with the tables and columns mutmut 2.5.1 writes: one line per mutant, with the given statuses per file."""
    root.mkdir(parents=True, exist_ok=True)
    path = root / ".mutmut-cache"
    with sqlite3.connect(path) as db:
        db.executescript(
            'CREATE TABLE "SourceFile" ("id" INTEGER PRIMARY KEY AUTOINCREMENT, "filename" TEXT NOT NULL, "hash" TEXT);'
            'CREATE TABLE "Line" ("id" INTEGER PRIMARY KEY AUTOINCREMENT, "sourcefile" INTEGER NOT NULL, "line" TEXT, "line_number" INTEGER NOT NULL);'
            'CREATE TABLE "Mutant" ("id" INTEGER PRIMARY KEY AUTOINCREMENT, "line" INTEGER NOT NULL, "index" INTEGER NOT NULL,'
            ' "tested_against_hash" TEXT NOT NULL, "status" TEXT NOT NULL);')
        for name, found in mutants.items():
            file_id = db.execute('INSERT INTO "SourceFile" ("filename") VALUES (?)', (name,)).lastrowid
            # mutmut records every line of a file it visits, including the lines it made no mutant for.
            db.execute('INSERT INTO "Line" ("sourcefile", "line_number") VALUES (?, 9999)', (file_id,))
            for n, status in enumerate(found):
                line_id = db.execute('INSERT INTO "Line" ("sourcefile", "line_number") VALUES (?, ?)', (file_id, n)).lastrowid
                db.execute('INSERT INTO "Mutant" ("line", "index", "tested_against_hash", "status") VALUES (?, 0, "h", ?)', (line_id, status))
    return path


@pytest.mark.parametrize(
    "found,expected",
    [
        (["ok_killed"] * 4, 100.0),
        (["ok_killed"] * 3 + ["ok_suspicious"], 100.0),  # the tests failed, slowly
        (["ok_killed"] * 3 + ["bad_survived"], 75.0),
        # Review 57: a mutant that timed out was left out of the score.
        (["ok_killed", "bad_timeout"], 50.0),
        # Reviews 58 and 59: mutmut reports a mutant it never ran, or one a hook skipped, as a passing test case.
        (["ok_killed", "untested"], 50.0),
        (["ok_killed", "skipped"], 50.0),
        (["ok_killed", "a status this script has never seen"], 50.0),
        (["skipped"] * 4, 0.0),
        ([], 0.0),  # nothing judged is not a pass
    ],
)
def test_only_a_mutant_recorded_as_killed_counts_toward_the_score(found: list[str], expected: float, tmp_path: Path) -> None:
    assert ms.score(ms.statuses(cache(tmp_path, {"oracles/a.py": found}))) == expected


@pytest.mark.parametrize(
    "found,floor,code",
    [
        (["ok_killed"] * 4, "100", 0),
        (["ok_killed"] * 199 + ["bad_survived"], "100", 1),
        (["ok_killed"] * 199 + ["bad_timeout"], "100", 1),
        (["ok_killed"] * 199 + ["untested"], "100", 1),
        (["ok_killed"] * 199 + ["skipped"], "100", 1),
        (["ok_killed"] * 3 + ["bad_survived"], "75", 0),  # at the floor passes
        (["ok_killed"] * 3 + ["bad_survived"], "75.1", 1),
    ],
)
def test_main_exits_1_below_the_floor_and_0_at_or_above_it(found: list[str], floor: str, code: int, tmp_path: Path) -> None:
    cache(tmp_path, {"oracles/a.py": found})
    out = tmp_path / "report.txt"
    assert ms.main(["--min", floor, "--root", str(tmp_path), "--out", str(out)]) == code
    killed = sum(1 for s in found if s.startswith("ok_"))
    assert out.read_text().splitlines()[0].startswith(f"Mutation score {100.0 * killed / len(found):.1f}%: {killed} killed of {len(found)} mutants; not killed: ")
    assert out.read_text().splitlines()[0].endswith("; 0 line(s) marked no mutate")


def test_the_summary_names_each_status_that_is_not_killed() -> None:
    line = ms.summary({"ok_killed": 5, "ok_suspicious": 1, "bad_survived": 2, "skipped": 1})
    assert line == "Mutation score 66.7%: 6 killed of 9 mutants; not killed: 2 bad_survived, 1 skipped"
    assert ms.summary({"ok_killed": 2}) == "Mutation score 100.0%: 2 killed of 2 mutants; not killed: none"


@pytest.mark.parametrize("make_cache", ["none", "empty", "garbage"])
def test_main_exits_2_and_writes_no_report_when_there_are_no_results(make_cache: str, tmp_path: Path) -> None:
    if make_cache == "empty":
        cache(tmp_path, {})
    if make_cache == "garbage":
        (tmp_path / ".mutmut-cache").write_text("not a database")
    assert ms.main(["--min", "100", "--root", str(tmp_path), "--out", str(tmp_path / "report.txt")]) == 2
    assert not (tmp_path / "report.txt").exists()


def test_main_fails_when_a_source_file_under_the_paths_has_no_mutant(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # Review 59: an exclude setting made a file with survivors vanish from the run and the score stayed 100%.
    (tmp_path / "oracles").mkdir()
    (tmp_path / "oracles" / "a.py").write_text("A = 1\n")
    (tmp_path / "oracles" / "b.py").write_text("B = 2\n")
    (tmp_path / "oracles" / "__init__.py").write_text("")  # an empty file has nothing to mutate
    (tmp_path / "oracles" / "deep" / "er").mkdir(parents=True)
    (tmp_path / "oracles" / "deep" / "er" / "c.py").write_text("C = 3\n")
    cache(tmp_path, {"oracles/a.py": ["ok_killed"], "oracles/deep/er/c.py": ["ok_killed"]})
    out = tmp_path / "report.txt"
    assert ms.main(["--min", "100", "--root", str(tmp_path), "--out", str(out), "--paths", "oracles"]) == 1
    assert "not mutated: oracles/b.py" in capsys.readouterr().err and "not mutated: oracles/b.py" in out.read_text()
    (tmp_path / ".mutmut-cache").unlink(missing_ok=True)
    cache(tmp_path, {"oracles/a.py": ["ok_killed"], "oracles/b.py": ["ok_killed"]})
    assert ms.main(["--min", "100", "--root", str(tmp_path), "--out", str(out), "--paths", "oracles"]) == 1
    assert "not mutated: oracles/deep/er/c.py" in capsys.readouterr().err  # a file in a nested folder is looked for too
    # Review 60: mutmut lists a file it visited even when every line of it was left out, so a listed file with no mutant is still missing.
    (tmp_path / ".mutmut-cache").unlink(missing_ok=True)
    cache(tmp_path, {"oracles/a.py": ["ok_killed"], "oracles/b.py": [], "oracles/deep/er/c.py": ["ok_killed"]})
    assert ms.main(["--min", "100", "--root", str(tmp_path), "--out", str(out), "--paths", "oracles"]) == 1
    assert "not mutated: oracles/b.py" in capsys.readouterr().err
    (tmp_path / ".mutmut-cache").unlink(missing_ok=True)
    cache(tmp_path, {"oracles/a.py": ["ok_killed"], "oracles/b.py": ["ok_killed"], "oracles/deep/er/c.py": ["ok_killed"]})
    assert ms.main(["--min", "100", "--root", str(tmp_path), "--out", str(out), "--paths", "oracles"]) == 0


@pytest.mark.parametrize(
    "name,content,named",
    [
        ("mutmut_config.py", "def pre_mutation(context):\n    context.skip = True\n", "mutmut_config.py"),
        ("mutmut_config.pyc", "compiled", "mutmut_config.pyc"),
        ("mutmut_config/__init__.py", "def pre_mutation(context):\n    context.config.test_command = 'false'\n", "mutmut_config "),
        ("pyproject.toml", '[tool.mutmut]\npaths_to_exclude = "oracles/results.py"\n', "pyproject.toml [tool.mutmut]"),
        ("setup.cfg", "[mutmut]\npaths_to_exclude=oracles/results.py\n", "setup.cfg [mutmut]"),
    ],
)
def test_main_refuses_to_run_or_score_beside_a_mutmut_config_file(name: str, content: str, named: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # Review 59: each of these made `make mutation` print 100% with mutants skipped or files left out.
    cache(tmp_path, {"oracles/a.py": ["ok_killed"]})
    (tmp_path / name).parent.mkdir(exist_ok=True)
    (tmp_path / name).write_text(content)
    assert ms.main(["--refuse-config", "--root", str(tmp_path)]) == 1
    assert named in capsys.readouterr().err
    assert ms.main(["--min", "100", "--root", str(tmp_path), "--out", str(tmp_path / "report.txt")]) == 1
    assert not (tmp_path / "report.txt").exists()


def test_refuse_config_passes_in_a_folder_with_other_settings_only(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\n[project.optional-dependencies]\nmutation = ["mutmut==2.5.1"]\n[tool.ruff]\nline-length = 140\n')
    (tmp_path / "setup.cfg").write_text("[flake8]\nmax-line-length = 140\n")
    assert ms.main(["--refuse-config", "--root", str(tmp_path)]) == 0


def test_this_repository_has_no_mutmut_config_and_one_line_left_out_of_mutation() -> None:
    # A no-mutate mark removes every mutant on its line from the run, so each one is listed here with its reason.
    assert ms.config_overrides(ROOT) == []
    marked = [f"{where.split(':')[0]}: {(ROOT / where.split(':')[0]).read_text(encoding='utf-8').splitlines()[int(where.split(':')[1]) - 1].split('#')[0].strip()}"
              for where in ms.pragma_lines(ROOT, ["oracles"])]
    # results.py: a default of None behaves the same as False (the one reader tests it for truth); True is killed by test_results.py.
    assert marked == ["oracles/results.py: label_says_found: bool = False"]


@pytest.mark.parametrize(
    "line,left_out",
    [
        ("X = 1  # pragma: no mutate", True),
        ("X = 1  # pragma: no cover, no mutate", True),  # review 60: mutmut honours this spelling too
        ("X = 1  # pragma:no mutate (reason)", True),
        # Review 62: mutmut splits a file at "\n" only, so these are one line to it and it leaves them out.
        ("X = 1  # pragma:\x0cno mutate", True),
        ("X = 1  # pragma:\N{LINE SEPARATOR}no mutate", True),
        ("X = 1  # pragma:\x1cno mutate", True),
        ("X = 1  # pragma:\x85no mutate", True),
        ("X = 1  # pragma: no cover", False),
        ("X = 1  # no mutate", False),
        ('X = "no mutate"  # pragma: no cover', False),
    ],
)
def test_a_line_is_counted_as_left_out_by_the_rule_mutmut_itself_uses(line: str, left_out: bool, tmp_path: Path) -> None:
    (tmp_path / "oracles" / "deep").mkdir(parents=True)
    (tmp_path / "oracles" / "a.py").write_bytes(f"A = 0\n{line}\n".encode())
    (tmp_path / "oracles" / "deep" / "b.py").write_bytes(f"{line}\n".encode())  # a nested folder is read too
    assert ms.pragma_lines(tmp_path, ["oracles"]) == (["oracles/a.py:2", "oracles/deep/b.py:1"] if left_out else [])


def test_main_fails_when_more_lines_are_left_out_than_the_makefile_allows(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "oracles").mkdir()
    (tmp_path / "oracles" / "a.py").write_text("A = 0\nB = 1  # pragma: no mutate\nC = 2  # pragma: no cover, no mutate\n")
    cache(tmp_path, {"oracles/a.py": ["ok_killed"]})
    base = ["--min", "100", "--root", str(tmp_path), "--out", str(tmp_path / "report.txt"), "--paths", "oracles"]
    assert ms.main([*base, "--max-pragma", "1"]) == 1
    assert "2 lines are marked no mutate, more than the 1 allowed: oracles/a.py:2, oracles/a.py:3" in capsys.readouterr().err
    # `mutmut results`, which main runs for the survivor list, replaces a cache that lacks mutmut's own bookkeeping table.
    (tmp_path / ".mutmut-cache").unlink(missing_ok=True)
    cache(tmp_path, {"oracles/a.py": ["ok_killed"]})
    assert ms.main([*base, "--max-pragma", "2"]) == 0
    assert (tmp_path / "report.txt").read_text().splitlines()[0].endswith("; 2 line(s) marked no mutate")


def test_make_runs_exactly_these_commands_for_the_mutation_target() -> None:
    # Reviews 60 and 61: comparing pieces of the Makefile text passed when a later line reset the floor, when a second
    # `mutation:` rule replaced the recipe and when a comment line carried $(eval ...). So this asks make what it would run.
    run = subprocess.run(["make", "-n", "mutation", "PY=python", "DEP="], cwd=ROOT, capture_output=True, text=True, check=False)
    assert run.returncode == 0 and "overriding" not in run.stderr, run.stderr
    tests = "tests/oracles tests/contracts tests/target tests/generator"
    assert [line.strip() for line in run.stdout.splitlines() if not line.startswith("#")] == [
        """python -c "import mutmut" 2>/dev/null || { echo 'make mutation needs the mutation extra: python -m pip install -e ".[test,mutation]" -c constraints.txt'; exit 1; }""",
        "python scripts/mutation_score.py --refuse-config",
        "rm -f .mutmut-cache",
        f"""python -m mutmut run --paths-to-mutate oracles/ --tests-dir tests/oracles/ --runner "python -m pytest {tests} -x -q -p no:cacheprovider"; status=$?; \\""",
        """if [ $((status & 1)) -ne 0 ] || [ $status -gt 15 ]; then echo "mutmut run did not finish (exit $status)"; exit 1; fi""",
        f"python -m pytest {tests} -x -q -p no:cacheprovider",
        """git diff --quiet -- oracles/ || { echo "oracles/ differs from the commit after the mutation run"; exit 1; }""",
        "python -m mutmut show all > mutation-survivors.txt 2>&1",
        "python scripts/mutation_score.py --min 100 --paths oracles --max-pragma 1",
    ]
    # Review 64: `make -n` hides a leading "-" on a recipe line, an .IGNORE target and an -i flag, each of which makes
    # make carry on after a failed command and exit 0. The database dump shows all three.
    dump = subprocess.run(["make", "-pn", "mutation", "PY=python", "DEP="], cwd=ROOT, capture_output=True, text=True, check=False).stdout
    lines = dump.splitlines()
    start = lines.index("mutation:")
    recipe = [line[1:] for line in lines[start:lines.index("", start)] if line.startswith("\t") and line.strip()]
    assert len([line for line in recipe if not line.startswith("@#")]) == 9
    for line in recipe:
        prefix = line[:len(line) - len(line.lstrip("@-+"))]
        assert "-" not in prefix, line
    assert not any(line.startswith(".IGNORE") for line in lines)
    flags = [line for line in lines if line.startswith(("MAKEFLAGS ", "MFLAGS ", "GNUMAKEFLAGS "))]
    assert flags and not any(set("ik") & set(word.lstrip("-")) for line in flags for word in line.split("=", 1)[1].split("--")[0].split())
    assert "ignore-errors" not in " ".join(flags) and "keep-going" not in " ".join(flags)
    # The floor cannot be lowered from the command line.
    lowered = subprocess.run(["make", "-n", "mutation", "PY=python", "DEP=", "MUTATION_MIN=0"], cwd=ROOT, capture_output=True, text=True, check=False)
    assert lowered.stdout.splitlines()[-1].strip() == "python scripts/mutation_score.py --min 100 --paths oracles --max-pragma 1"


@pytest.mark.parametrize(
    "source,expected",
    [
        ("", False),
        ('"""Docstring only."""\n', False),
        ('"""Doc."""\n\nfrom a import b\nimport c\n\n__all__ = ["b"]\n__version__: str = "1"\n', False),
        ("X = 1\n", True),
        ('"""Doc."""\n\ndef f():\n    return 1\n', True),
        ('from a import b\n\n"not a docstring here"\n', True),
        ("__all__ = other = []\n", True),
        ("__private = 1\n", True),  # two leading underscores alone do not make a dunder name
    ],
)
def test_a_file_needs_mutants_unless_it_holds_only_a_docstring_imports_and_dunder_names(source: str, expected: bool, tmp_path: Path) -> None:
    # The local run of 2026-12-10 killed 684 of 684 and still failed on oracles/__init__.py, which mutmut has nothing to mutate in.
    path = tmp_path / "m.py"
    path.write_text(source)
    assert ms.has_code(path) is expected


def test_the_oracles_package_file_needs_no_mutant_and_every_other_oracle_file_does() -> None:
    needs = {path.name: ms.has_code(path) for path in (ROOT / "oracles").rglob("*.py")}
    assert needs.pop("__init__.py") is False
    assert needs and all(needs.values())


def test_main_fails_on_a_symbolic_link_under_the_paths(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # Review 61: mutmut does not walk into a linked folder, so code behind one was never mutated and never reported.
    (tmp_path / "lib" / "sub").mkdir(parents=True)
    (tmp_path / "lib" / "sub" / "m.py").write_text("def neg(x):\n    return -x\n")
    (tmp_path / "oracles").mkdir()
    (tmp_path / "oracles" / "a.py").write_text("A = 1\n")
    (tmp_path / "oracles" / "sub").symlink_to(tmp_path / "lib" / "sub", target_is_directory=True)
    cache(tmp_path, {"oracles/a.py": ["ok_killed"]})
    assert ms.main(["--min", "100", "--root", str(tmp_path), "--out", str(tmp_path / "report.txt"), "--paths", "oracles"]) == 1
    assert "symbolic link, which mutmut does not follow: oracles/sub" in capsys.readouterr().err
    assert ms.symlinks(ROOT, ["oracles"]) == []



@pytest.mark.parametrize(
    "source,lines",
    [
        ('__all__ = ["a", "b"]\n', []),
        ('__all__ = ("a",)\n', []),
        ("X = 5\n", []),
        ("__private__ = 5\n", []),  # not on mutmut's list, so mutmut mutates it
        # Review 63: each of these gets no mutant from mutmut, and the gate passed with the logic untested.
        ("__title__ = lambda x: x > 5\n", [1]),
        ("__version__ = LIMIT = 5\n", [1]),
        ('__all__ = ["a"] + compute()\n', [1]),
        ('__all__ = ["a", limit_check() > 5]\n', [1]),  # review 64: a list that holds anything but plain strings
        ('__all__ = ["a", 5]\n', [1]),
        # Review 64: mutmut makes no mutant inside a call chain that starts with __import__.
        ('def g(x):\n    return __import__("operator").gt(x * 2, 5 + 1)\n', [2]),
        # Review 65: the same holds for every other way to start an expression with that name.
        ('def g(x):\n    return __import__.__call__("operator").gt(x * 2, 5 + 1)\n', [2]),
        ('def g(x):\n    return __import__.__self__.max(x * 2, 5 + 1)\n', [2]),
        ('def g(x):\n    load = __import__\n    return load("operator").gt(x, 5)\n', [2]),
        ('import importlib\n\ndef g(x):\n    return importlib.import_module("operator").gt(x, 5)\n', []),
        ('__all__ = other = ["a"]\n', [1]),
        ("__all__ = [name for name in dir()]\n", [1]),
        ('X = 1\n\ndef f():\n    __author__ = 3 > 2\n    return __author__\n', [4]),
        ('__license__: int = 7\n', [1]),
        ('__email__ = "a"\n__email__ += "b"\n', [1, 2]),
        ("\n".join(f"__{n}__ = 1" for n in ("version", "title", "package_name", "author", "description", "email", "license", "copyright")) + "\n", [1, 2, 3, 4, 5, 6, 7, 8]),
    ],
)
def test_an_assignment_mutmut_skips_for_its_name_is_reported_unless_it_is_a_plain_list_of_names(source: str, lines: list[int], tmp_path: Path) -> None:
    (tmp_path / "oracles" / "deep").mkdir(parents=True)
    (tmp_path / "oracles" / "deep" / "a.py").write_text(source)
    assert ms.unmutated_assignments(tmp_path, ["oracles"]) == [f"oracles/deep/a.py:{n}" for n in lines]


def test_main_fails_when_logic_sits_in_an_assignment_mutmut_never_mutates(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "oracles").mkdir()
    (tmp_path / "oracles" / "a.py").write_text("__title__ = lambda x: x > 5\n\n\ndef high(x):\n    return __title__(x)\n")
    cache(tmp_path, {"oracles/a.py": ["ok_killed", "ok_killed"]})
    assert ms.main(["--min", "100", "--root", str(tmp_path), "--out", str(tmp_path / "report.txt"), "--paths", "oracles"]) == 1
    assert "code mutmut never mutates because of a name in it: oracles/a.py:1" in capsys.readouterr().err


def test_no_oracle_file_holds_such_an_assignment_and_the_names_are_the_ones_mutmut_lists() -> None:
    assert ms.unmutated_assignments(ROOT, ["oracles"]) == []
    assert sorted(ms.UNMUTATED_NAMES) == sorted(f"__{n}__" for n in ["all", "version", "title", "package_name", "author", "description", "email", "license", "copyright"])
