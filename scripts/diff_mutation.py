"""Mutate only the app and oracle lines a change touched, and fail if a test suite misses one.

    python scripts/diff_mutation.py                       # lines changed since origin/main
    python scripts/diff_mutation.py --base main --paths app/scheduling.py
    python scripts/diff_mutation.py --all-lines --paths app/logic.py

The planted faults prove each check catches a bug someone imagined. A mutant is a
bug nobody imagined: a flipped comparison, a swapped boolean, an off-by-one, an
emptied string. Code that runs only with a planted fault on is not mutated.
Each surviving mutant on a changed line is either a missing test or
an equivalent change; mark the second kind with `# mutation: equivalent <reason>`
on the line, and a reviewer sees the reason in the diff.

Not covered: a PR that only weakens tests changes no app line, so it makes no mutant;
the assertion guard and the base-relative test count cover that case. generator/ is
the answer key, so a mutant there moves the data and the expected value together and
is not run here; tests/generator/test_golden.py checks the key against the oracles.

Each mutant runs in its own copy of the repo, so the working tree is never edited.
A mutant first meets the test files that name its module (`app.flagging` or
`from app import flagging`), where most mutants die in seconds. Among those,
the test files the same change added or edited come first, then the ones named
after the module (`test_flagging.py`): the tests written with a change are the
likeliest to fail on a mutant of it. One that passes
them meets every test in the list, so a survivor has always passed the whole list.
Writes mutation-diff.md. Exits 1 if any mutant survives, 2 if the run itself broke.
"""

from __future__ import annotations

import argparse
import ast
import copy
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional

REPO = Path(__file__).resolve().parent.parent
DEFAULT_TESTS = ("tests/api", "tests/oracles", "tests/contracts", "tests/generator", "tests/target")
# Tests that read git. The copy the mutants run in is not a checkout, so these fail there before any mutant
# is tried. The same test runs in the suite, on the checkout.
NEEDS_GIT = ("tests/contracts/test_openapi_diff.py::test_the_app_has_no_breaking_change_against_main",)
EQUIVALENT = re.compile(r"#\s*mutation:\s*equivalent\b")
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)
COPY_IGNORE = shutil.ignore_patterns(".venv", ".git", "node_modules", "failure-evidence", "test-results", ".mutmut-cache", "__pycache__")

COMPARE_SWAP: dict[type, type] = {
    ast.Eq: ast.NotEq, ast.NotEq: ast.Eq, ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt,
    ast.In: ast.NotIn, ast.NotIn: ast.In, ast.Is: ast.IsNot, ast.IsNot: ast.Is,
}
BINOP_SWAP: dict[type, type] = {ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Mult: ast.Div, ast.Div: ast.Mult, ast.FloorDiv: ast.Mult, ast.Mod: ast.Mult}


@dataclass(frozen=True)
class Mutant:
    path: str  # repo-relative
    line: int
    description: str
    source: str  # the whole mutated module


@dataclass(frozen=True)
class Outcome:
    mutant: Mutant
    killed: bool
    detail: str


def changed_lines(base: str, paths: list[str]) -> dict[str, set[int]]:
    """Added or modified line numbers per Python file, from the merge base with `base` to the working tree."""
    merge_base = _git("merge-base", base, "HEAD").strip()
    diff = _git("diff", "-U0", "--no-color", merge_base, "--", *paths)
    out: dict[str, set[int]] = {}
    for chunk in re.split(r"^diff --git ", diff, flags=re.MULTILINE)[1:]:
        match = re.search(r"^\+\+\+ b/(\S+)", chunk, re.MULTILINE)
        if not match or not match.group(1).endswith(".py"):
            continue
        lines: set[int] = set()
        for hunk in HUNK.finditer(chunk):
            start, count = int(hunk.group(1)), int(hunk.group(2) or "1")
            if count == 0:
                # A pure deletion adds no line. Mutate the lines on both sides of the cut,
                # so deleting a check still has to leave the code around it tested.
                lines.update({start, start + 1})
            lines.update(range(start, start + count))
        if lines:
            out[match.group(1)] = lines
    return out


def changed_tests(base: str) -> tuple[str, ...]:
    """Test files added or edited from the merge base with `base` to the working tree."""
    merge_base = _git("merge-base", base, "HEAD").strip()
    names = _git("diff", "--name-only", "--no-renames", "--diff-filter=AM", merge_base, "--", "tests/").split()
    return tuple(sorted(name for name in names if Path(name).name.startswith("test_") and name.endswith(".py")))


def _git(*args: str) -> str:
    run = subprocess.run(["git", *args], cwd=REPO, capture_output=True, text=True)
    if run.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {run.stderr.strip()}")
    return run.stdout


def _docstring_ids(tree: ast.AST) -> set[int]:
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                ids.add(id(first.value))
    return ids


def _fstring_part_ids(tree: ast.AST) -> set[int]:
    return {id(v) for node in ast.walk(tree) if isinstance(node, ast.JoinedStr) for v in node.values}


DOC_KEYWORDS = frozenset({"description", "summary", "title"})


def _doc_keyword_ids(tree: ast.AST) -> set[int]:
    """Text passed as description=, summary= or title= (OpenAPI and Field docs). Emptying it
    changes the schema's prose, never a response, so a test cannot and should not catch it."""
    return {
        id(n)
        for node in ast.walk(tree)
        if isinstance(node, ast.keyword) and node.arg in DOC_KEYWORDS
        for n in ast.walk(node.value)
    }


def _mentions_faults(node: ast.AST) -> bool:
    return any(isinstance(n, ast.Name) and n.id == "faults" for n in ast.walk(node))


def _is_fault_on(node: ast.AST) -> bool:
    """`"name" in faults`: true only while that planted fault is switched on."""
    return (
        isinstance(node, ast.Compare)
        and len(node.ops) == 1
        and isinstance(node.ops[0], ast.In)
        and isinstance(node.comparators[0], ast.Name)
        and node.comparators[0].id == "faults"
    )


def _runs_only_with_a_fault(test: ast.expr) -> bool:
    """The condition can be true only with a fault on: `x in faults`, or an `and` with one such part.
    `not in faults`, or an `or`, lets the body run in the clean app, so that body is mutated."""
    if _is_fault_on(test):
        return True
    return isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And) and any(_is_fault_on(v) for v in test.values)


def _fault_gated_ids(tree: ast.AST) -> set[int]:
    """Nodes that run only with a planted fault on: the body of `if ... in faults`, and the
    parts of that condition other than the fault test. They are test scaffolding, so a
    mutant there changes how a planted bug looks, not how the product behaves. The
    `in faults` test itself is still mutated, because flipping it turns a fault on in the
    clean app."""
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and _runs_only_with_a_fault(node.test):
            for stmt in node.body:
                ids.update(id(n) for n in ast.walk(stmt))
            for part in ast.walk(node.test):
                if isinstance(part, ast.Compare) and not _mentions_faults(part):
                    ids.update(id(n) for n in ast.walk(part))
    return ids


def _sites(node: ast.AST) -> Iterator[tuple[str, ast.AST]]:
    """Every single-point mutation of one node, as (description, replacement node)."""
    if isinstance(node, ast.Compare):
        for i, op in enumerate(node.ops):
            swap = COMPARE_SWAP.get(type(op))
            if swap is not None:
                new = copy.deepcopy(node)
                new.ops[i] = swap()
                yield f"{type(op).__name__} -> {swap.__name__}", new
    elif isinstance(node, ast.BoolOp):
        boolop = copy.deepcopy(node)
        boolop.op = ast.Or() if isinstance(node.op, ast.And) else ast.And()
        yield f"{type(node.op).__name__} -> {type(boolop.op).__name__}", boolop
    elif isinstance(node, ast.BinOp):
        swap = BINOP_SWAP.get(type(node.op))
        if swap is not None:
            binop = copy.deepcopy(node)
            binop.op = swap()
            yield f"{type(node.op).__name__} -> {swap.__name__}", binop
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        yield "drop not", copy.deepcopy(node.operand)
    elif isinstance(node, ast.Constant):
        value = node.value
        if isinstance(value, bool):
            yield f"{value} -> {not value}", ast.Constant(not value)
        elif isinstance(value, int):
            yield f"{value} -> {value + 1}", ast.Constant(value + 1)
        elif isinstance(value, float):
            yield f"{value} -> {value + 1}", ast.Constant(value + 1.0)
        elif isinstance(value, str) and value:
            yield f"{value[:20]!r} -> ''", ast.Constant("")
    elif isinstance(node, ast.Return) and node.value is not None and not (isinstance(node.value, ast.Constant) and node.value.value is None):
        yield "return None", ast.Return(value=ast.Constant(None))


class _Replace(ast.NodeTransformer):
    def __init__(self, target: ast.AST, replacement: ast.AST) -> None:
        self.target, self.replacement = target, replacement

    def visit(self, node: ast.AST) -> ast.AST:
        if node is self.target:
            return ast.copy_location(self.replacement, node)
        return super().visit(node)


def mutants_for(path: str, source: str, lines: Optional[set[int]]) -> list[Mutant]:
    """Mutants of nodes that start on one of `lines` (every line when None), skipping docstrings,
    f-string text, description=/summary=/title= text and lines marked `# mutation: equivalent`."""
    tree = ast.parse(source)
    text_lines = source.splitlines()
    skip = _docstring_ids(tree) | _fstring_part_ids(tree) | _fault_gated_ids(tree) | _doc_keyword_ids(tree)
    found: list[Mutant] = []
    for node in ast.walk(tree):
        line = getattr(node, "lineno", None)
        if line is None or id(node) in skip or (lines is not None and line not in lines):
            continue
        if EQUIVALENT.search(text_lines[line - 1]):
            continue
        for description, replacement in _sites(node):
            found.append(Mutant(path, line, description, _mutate(source, node, replacement)))
    return found


def _mutate(source: str, target: ast.AST, replacement: ast.AST) -> str:
    """The module with `target` (a node of ast.parse(source)) replaced, located again by position."""
    fresh = ast.parse(source)
    key = (type(target), getattr(target, "lineno", None), getattr(target, "col_offset", None),
           getattr(target, "end_lineno", None), getattr(target, "end_col_offset", None))
    match = next(
        n for n in ast.walk(fresh)
        if (type(n), getattr(n, "lineno", None), getattr(n, "col_offset", None), getattr(n, "end_lineno", None), getattr(n, "end_col_offset", None)) == key
    )
    new_tree = _Replace(match, replacement).visit(fresh)
    ast.fix_missing_locations(new_tree)
    return ast.unparse(new_tree)


TIMED_OUT = -1


def _run_tests(work: Path, tests: tuple[str, ...], timeout: int) -> tuple[int, str]:
    env = {**os.environ, "PYTHONPATH": str(work), "PYTHONDONTWRITEBYTECODE": "1"}
    env.pop("LRD_FAULTS", None)
    cmd = [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "--no-cov", *tests,
           *(f"--deselect={test}" for test in NEEDS_GIT)]
    try:
        run = subprocess.run(cmd, cwd=work, env=env, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return TIMED_OUT, "timed out"
    if run.returncode == 0:
        return 0, "every test passed"
    failed = [ln for ln in run.stdout.splitlines() if ln.startswith(("FAILED", "ERROR"))]
    return run.returncode, failed[0] if failed else (run.stdout.strip() or run.stderr.strip())[-200:]


# Set by main() for a run on changed lines: the test files the same change touched.
FIRST_TESTS: tuple[str, ...] = ()


def near_tests(path: str, tests: tuple[str, ...], root: Path = REPO, first: Optional[tuple[str, ...]] = None) -> tuple[str, ...]:
    """The test files under `tests` whose text names the module at `path`. The files in `first` (FIRST_TESTS when
    not given) come first, then the ones named after the module. Empty when none names it or the path is a package file."""
    module = Path(path).with_suffix("")
    if module.name == "__init__" or len(module.parts) < 2:
        return ()
    dotted = ".".join(module.parts)
    imported = re.compile(rf"^\s*from\s+{re.escape('.'.join(module.parts[:-1]))}\s+import\s+[^\n]*\b{re.escape(module.name)}\b", re.MULTILINE)
    named = re.compile(rf"(?<![\w.]){re.escape(dotted)}(?!\w)")
    found: list[str] = []
    for entry in tests:
        base = root / entry
        files = sorted(base.rglob("test_*.py")) if base.is_dir() else [base] if base.is_file() else []
        for file in files:
            text = file.read_text(encoding="utf-8", errors="replace")
            if named.search(text) or imported.search(text):
                found.append(file.relative_to(root).as_posix())
    own = "test_" + module.name
    touched = FIRST_TESTS if first is None else first
    return tuple(sorted(found, key=lambda file: (file not in touched, not Path(file).name.startswith(own), file)))


def _check_isolation(work: Path) -> None:
    """The copy must import its own app package, or every mutant would test the original tree."""
    env = {**os.environ, "PYTHONPATH": str(work)}
    run = subprocess.run([sys.executable, "-c", "import app; print(app.__file__)"], cwd=work, env=env, capture_output=True, text=True)
    found = Path(run.stdout.strip()).resolve() if run.returncode == 0 else None
    if found is None or work.resolve() not in found.parents:
        raise RuntimeError(f"copy imports app from {run.stdout.strip() or run.stderr.strip()}, not from {work}")


def run_all(mutants: list[Mutant], tests: tuple[str, ...], workers: int, timeout: int) -> list[Outcome]:
    if not mutants:
        return []
    root = Path(tempfile.mkdtemp(prefix="diffmut-"))
    try:
        copies = []
        for i in range(min(workers, len(mutants))):
            work = root / f"w{i}"
            shutil.copytree(REPO, work, ignore=COPY_IGNORE)
            copies.append(work)
        _check_isolation(copies[0])
        code, detail = _run_tests(copies[0], tests, timeout)
        if code != 0:
            raise RuntimeError(f"the unmutated copy fails its tests: {detail}")
        batches = [mutants[i::len(copies)] for i in range(len(copies))]

        def work_batch(work: Path, batch: list[Mutant]) -> list[Outcome]:
            results = []
            for m in batch:
                target = work / m.path
                original = target.read_text()
                target.write_text(m.source)
                try:
                    near = near_tests(m.path, tests, work)
                    code, detail = _run_tests(work, near, timeout) if near else (0, "")
                    if code == 0:  # every survivor has passed the whole list
                        code, detail = _run_tests(work, tests, timeout)
                finally:
                    target.write_text(original)
                # A run that timed out (-1) did not show a test failing, so the mutant is not counted as killed.
                results.append(Outcome(m, killed=code not in (0, TIMED_OUT), detail=detail))
            return results

        with ThreadPoolExecutor(max_workers=len(copies)) as pool:
            done = pool.map(work_batch, copies, batches)
        return sorted((o for batch in done for o in batch), key=lambda o: (o.mutant.path, o.mutant.line, o.mutant.description))
    finally:
        shutil.rmtree(root, ignore_errors=True)


def report(outcomes: list[Outcome], scope: str, tests: tuple[str, ...], seconds: float) -> str:
    survived = [o for o in outcomes if not o.killed]
    killed = len(outcomes) - len(survived)
    rows = "\n".join(
        f"| `{o.mutant.path}:{o.mutant.line}` | {o.mutant.description} | {'killed' if o.killed else '**survived**'} | {o.detail.replace('|', '/')[:120]} |"
        for o in outcomes
    )
    score = f"{100.0 * killed / len(outcomes):.1f}%" if outcomes else "n/a"
    return (
        f"# Diff mutation\n\n{scope}. Tests: {', '.join(tests)}. {len(outcomes)} mutants, "
        f"{killed} killed, {len(survived)} survived, score {score}, {seconds:.0f} s.\n\n"
        "| Line | Mutation | Result | First failure |\n|---|---|---|---|\n" + (rows or "| none | | | |") + "\n"
    )


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", default="origin/main", help="branch or commit to diff against (merge base)")
    parser.add_argument("--paths", nargs="+", default=["app/", "oracles/"], help="files or folders to mutate")
    parser.add_argument("--all-lines", action="store_true", help="mutate every line of the paths, not only changed ones")
    parser.add_argument("--tests", nargs="+", default=list(DEFAULT_TESTS))
    parser.add_argument("--workers", type=int, default=max(1, min(6, (os.cpu_count() or 2) // 2)))
    parser.add_argument("--timeout", type=int, default=300, help="seconds per mutant run")
    parser.add_argument("--out", type=Path, default=REPO / "mutation-diff.md")
    args = parser.parse_args(argv)
    if args.workers < 1 or args.timeout < 1:
        parser.error("--workers and --timeout must be at least 1")
    try:
        if args.all_lines:
            files = [str(p.relative_to(REPO)) for raw in args.paths for p in sorted((REPO / raw).rglob("*.py") if (REPO / raw).is_dir() else [REPO / raw])]
            targets: dict[str, Optional[set[int]]] = {f: None for f in files}
        else:
            targets = dict(changed_lines(args.base, args.paths))
            global FIRST_TESTS
            FIRST_TESTS = changed_tests(args.base)
        mutants = [m for path, lines in sorted(targets.items()) for m in mutants_for(path, (REPO / path).read_text(), lines)]
        start = time.monotonic()
        outcomes = run_all(mutants, tuple(args.tests), args.workers, args.timeout)
    except (RuntimeError, OSError, SyntaxError) as exc:
        print(f"diff mutation could not run: {exc}", file=sys.stderr)
        return 2
    scope = f"Every line of {', '.join(args.paths)}" if args.all_lines else f"Lines changed since the merge base with `{args.base}`"
    text = report(outcomes, scope, tuple(args.tests), time.monotonic() - start)
    args.out.write_text(text)
    print(text)
    return 1 if any(not o.killed for o in outcomes) else 0


if __name__ == "__main__":
    sys.exit(main())
