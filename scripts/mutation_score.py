"""Summarize a mutmut run: mutants killed and not killed, and the score.

    python scripts/mutation_score.py --refuse-config          # before `mutmut run`
    python scripts/mutation_score.py --min 100 --paths oracles  # after it; exit 1 below the score

Reads mutmut's own result store (.mutmut-cache, a SQLite file) and writes mutation-report.txt.
Only a mutant mutmut recorded as killed counts as killed. One that survived, timed out, was
skipped or was never run counts as not killed: mutmut's junitxml output writes the last two as
passing test cases, and mutmut exits 0 when its worker dies part way.

A surviving mutant is a change to the code that no test noticed: either a missing test or an
equivalent mutant.
"""

from __future__ import annotations

import argparse
import ast
import configparser
import os
import sqlite3
import subprocess
import sys
import tomllib
from pathlib import Path

CACHE = ".mutmut-cache"
KILLED = ("ok_killed", "ok_suspicious")  # suspicious: the tests failed, slowly


def config_overrides(root: Path) -> list[str]:
    """Files that would change what mutmut mutates or skip mutants without the Makefile saying so."""
    found: list[str] = []
    # mutmut imports `mutmut_config` from the working folder: a .py file, a compiled .pyc or a package folder.
    found += [f"{path.name} (its hooks can skip mutants or change the test command)" for path in sorted(root.glob("mutmut_config*"))]
    pyproject = root / "pyproject.toml"
    if pyproject.exists() and "mutmut" in (tomllib.loads(pyproject.read_text(encoding="utf-8")).get("tool") or {}):
        found.append("pyproject.toml [tool.mutmut] (it can exclude files and mutation types)")
    setup_cfg = root / "setup.cfg"
    if setup_cfg.exists():
        parser = configparser.ConfigParser()
        parser.read(setup_cfg, encoding="utf-8")
        if parser.has_section("mutmut"):
            found.append("setup.cfg [mutmut] (it can exclude files and mutation types)")
    return found


def pragma_lines(root: Path, folders: list[str]) -> list[str]:
    """`file:line` of every line mutmut leaves out, by mutmut's own rule: "# pragma:" with "no mutate" after it."""
    found = []
    for folder in folders:
        for path in sorted((root / folder).rglob("*.py")):
            # Split at "\n" only, as mutmut does. splitlines() also breaks at a form feed and at U+2028, which
            # would cut `# pragma:<form feed>no mutate` in two and hide a line mutmut leaves out.
            for number, line in enumerate(path.read_bytes().decode("utf-8").split("\n"), 1):
                if "# pragma:" in line and "no mutate" in line.partition("# pragma:")[-1]:
                    found.append(f"{path.relative_to(root)}:{number}")
    return found


# mutmut makes no mutant for a statement that starts by assigning to one of these names, whatever is on the right.
UNMUTATED_NAMES = frozenset(f"__{name}__" for name in (
    "all", "version", "title", "package_name", "author", "description", "email", "license", "copyright"))


def unmutated_assignments(root: Path, folders: list[str]) -> list[str]:
    """`file:line` of each statement mutmut skips because of a name in it: an assignment to one of UNMUTATED_NAMES other
    than `__all__ = [...]` of plain strings, and any use of the name `__import__`.

    Logic written there (`__title__ = lambda x: x > 5`, `__version__ = LIMIT = 5`) would never be mutated or counted.
    """
    found = []
    for folder in folders:
        for path in sorted((root / folder).rglob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                # mutmut also makes no mutant anywhere inside an expression that starts with the name __import__, whatever
                # follows it (a call, an attribute, a subscript), so every use of that name is refused.
                if isinstance(node, ast.Name) and node.id == "__import__":
                    found.append(f"{path.relative_to(root)}:{node.lineno}")
                if not isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                    continue
                first = node.targets[0] if isinstance(node, ast.Assign) else node.target
                if not (isinstance(first, ast.Name) and first.id in UNMUTATED_NAMES):
                    continue
                value = node.value
                plain_all = (first.id == "__all__" and isinstance(node, ast.Assign) and len(node.targets) == 1
                             and isinstance(value, (ast.List, ast.Tuple))
                             and all(isinstance(item, ast.Constant) and isinstance(item.value, str) for item in value.elts))
                if not plain_all:
                    found.append(f"{path.relative_to(root)}:{node.lineno}")
    return sorted(found, key=lambda where: (where.rsplit(":", 1)[0], int(where.rsplit(":", 1)[1])))


def has_code(path: Path) -> bool:
    """False for a file that holds only a docstring, imports and names such as __all__, which mutmut makes no mutant for."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for index, node in enumerate(tree.body):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        if index == 0 and isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        if targets and all(isinstance(t, ast.Name) and t.id.startswith("__") and t.id.endswith("__") for t in targets):
            continue
        return True
    return False


def symlinks(root: Path, folders: list[str]) -> list[str]:
    """Links under the folders. mutmut does not walk into a linked folder, so code behind one is never mutated."""
    found = []
    for folder in folders:
        for current, dirs, names in os.walk(root / folder):
            found += [str((Path(current) / name).relative_to(root)) for name in (*dirs, *names) if (Path(current) / name).is_symlink()]
    return sorted(found)


def statuses(cache: Path) -> dict[str, int]:
    """How many mutants mutmut recorded under each status."""
    with sqlite3.connect(f"file:{cache}?mode=ro", uri=True) as db:
        return {str(status): int(n) for status, n in db.execute('SELECT status, COUNT(*) FROM "Mutant" GROUP BY status')}


def mutated_files(cache: Path) -> set[str]:
    with sqlite3.connect(f"file:{cache}?mode=ro", uri=True) as db:
        return {str(name) for (name,) in db.execute(
            'SELECT DISTINCT s.filename FROM "SourceFile" s JOIN "Line" l ON l.sourcefile = s.id JOIN "Mutant" m ON m.line = l.id')}


def score(by_status: dict[str, int]) -> float:
    total = sum(by_status.values())
    return 100.0 * sum(by_status.get(s, 0) for s in KILLED) / total if total else 0.0


def summary(by_status: dict[str, int]) -> str:
    killed = sum(by_status.get(s, 0) for s in KILLED)
    rest = ", ".join(f"{n} {status}" for status, n in sorted(by_status.items()) if status not in KILLED) or "none"
    return f"Mutation score {score(by_status):.1f}%: {killed} killed of {sum(by_status.values())} mutants; not killed: {rest}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Summarize a mutmut run.")
    parser.add_argument("--min", type=float, default=0.0, help="fail below this mutation score")
    parser.add_argument("--out", type=Path, default=Path("mutation-report.txt"))
    parser.add_argument("--root", type=Path, default=Path("."), help="folder holding .mutmut-cache")
    parser.add_argument("--paths", nargs="+", default=[], help="folders whose .py files must all have been mutated")
    parser.add_argument("--max-pragma", type=int, help="fail when more lines than this under --paths are marked no mutate")
    parser.add_argument("--refuse-config", action="store_true", help="exit 1 if a mutmut config file is present, then stop")
    args = parser.parse_args(argv)
    found = config_overrides(args.root)
    if found:
        print("mutmut would read settings the Makefile does not pass: " + "; ".join(found), file=sys.stderr)
        return 1
    if args.refuse_config:
        return 0
    cache = args.root / CACHE
    try:
        by_status = statuses(cache) if cache.is_file() else {}
        files = mutated_files(cache) if by_status else set()
    except sqlite3.Error as exc:
        print(f"cannot read {cache}: {exc}", file=sys.stderr)
        return 2
    if not by_status:
        print(f"no mutmut results in {cache}; run `make mutation` first", file=sys.stderr)
        return 2
    first = summary(by_status)
    links = symlinks(args.root, args.paths)
    hidden = unmutated_assignments(args.root, args.paths)
    missing = sorted(
        str(p.relative_to(args.root)) for folder in args.paths for p in (args.root / folder).rglob("*.py")
        if str(p.relative_to(args.root)) not in files and has_code(p))
    left_out = pragma_lines(args.root, args.paths)
    too_many = args.max_pragma is not None and len(left_out) > args.max_pragma
    first += f"; {len(left_out)} line(s) marked no mutate"
    survivors = subprocess.run([sys.executable, "-m", "mutmut", "results"], capture_output=True, text=True, check=False, cwd=args.root).stdout
    args.out.write_text(first + "\n" + ("".join(f"not mutated: {name}\n" for name in missing)) + "\n" + survivors, encoding="utf-8")
    print(first)
    for name in missing:
        print(f"not mutated: {name}", file=sys.stderr)
    for name in links:
        print(f"symbolic link, which mutmut does not follow: {name}", file=sys.stderr)
    for name in hidden:
        print(f"code mutmut never mutates because of a name in it: {name}", file=sys.stderr)
    if too_many:
        print(f"{len(left_out)} lines are marked no mutate, more than the {args.max_pragma} allowed: {', '.join(left_out)}", file=sys.stderr)
    return 0 if score(by_status) >= args.min and not missing and not too_many and not links and not hidden else 1


if __name__ == "__main__":
    sys.exit(main())
