"""No module under app/ imports oracles/, and no module under oracles/ imports app/.

The app flags results with app/flagging.py and the answer key is computed with oracles/.
If one imported the other, a bug in the imported code would give the same wrong answer on
both sides and every comparison would pass. The first tests read the syntax tree of every
module in both packages, so an import inside a function or one made by name through
importlib counts too. The last test goes past the import statements: it replaces the
answer key's parser and classifier with functions that raise and reads every member
route that shows a flag.

What this file does not claim: app/store.py and app/member_api.py import generator/ for
the synthetic members. The generator modules they load import no oracles module
(tests/quality/test_agent_rules.py imports the app in a new interpreter and checks), but
the members they seed carry the oracles' calls, read from generator/answer_table.json.
So on the mirror routes under /api/v1/ a result's testResultOutOfRange is the answer key
in another shape and no independent reading of it. The bounds on a details row are read
by the generator's own reader, generator/range_text.py, which
tests/generator/test_range_text.py compares with the answer key's.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Iterator

import pytest
from fastapi.testclient import TestClient

import oracles.ranges
import oracles.results
from app.main import create_app
from app.store import seeded_store

REPO = Path(__file__).resolve().parents[2]


def imported_names(source: str, package: str) -> Iterator[tuple[int, str]]:
    """(line, module) for every import in `source`, with relative imports resolved against `package`."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parts = package.split(".")
                base = ".".join(parts[: len(parts) - node.level + 1])
                yield node.lineno, ".".join(p for p in (base, node.module or "") if p)
            else:
                yield node.lineno, node.module or ""
        elif isinstance(node, ast.Call):
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            if name in ("import_module", "__import__") and node.args:
                first = node.args[0]
                # A module name the syntax tree cannot show is reported as "?", which fails the test.
                yield node.lineno, first.value if isinstance(first, ast.Constant) and isinstance(first.value, str) else "?"


def crossings(package: str, forbidden: str) -> list[str]:
    """Every place a module under `package` imports `forbidden`, as "path:line imports module"."""
    found = []
    files = sorted((REPO / package).rglob("*.py"))
    assert files, f"no modules found under {package}/"
    for path in files:
        module_package = ".".join(path.relative_to(REPO).parent.parts)
        for line, name in imported_names(path.read_text(encoding="utf-8"), module_package):
            if name == "?" or name == forbidden or name.startswith(forbidden + "."):
                found.append(f"{path.relative_to(REPO)}:{line} imports {name}")
    return found


def test_app_does_not_import_oracles() -> None:
    assert crossings("app", "oracles") == []


def test_oracles_does_not_import_app() -> None:
    assert crossings("oracles", "app") == []


def test_both_packages_were_walked() -> None:
    """The two tests above pass on an empty folder, so name modules that must have been read."""
    app_files = {p.name for p in (REPO / "app").rglob("*.py")}
    oracle_files = {p.name for p in (REPO / "oracles").rglob("*.py")}
    assert {"flagging.py", "logic.py", "main.py", "ai_review.py", "store.py"} <= app_files
    assert {"ranges.py", "results.py", "critical.py", "__init__.py"} <= oracle_files


@pytest.mark.parametrize(
    ("source", "package", "expected"),
    [
        ("import oracles", "app", ["oracles"]),
        ("import oracles.ranges as r", "app", ["oracles.ranges"]),
        ("import os, oracles.results", "app", ["os", "oracles.results"]),
        ("from oracles import ranges", "app", ["oracles"]),
        ("from oracles.results import classify", "app", ["oracles.results"]),
        ("def f():\n    from oracles.ranges import parse_range\n", "app", ["oracles.ranges"]),
        ("from . import store", "app", ["app"]),
        ("from .store import Store", "app", ["app.store"]),
        # A relative import stays inside its own package, so it cannot reach the top-level oracles/.
        ("from .. import oracles", "app.web", ["app"]),
        ("from ..oracles import ranges", "app.web", ["app.oracles"]),
        ("import importlib\nimportlib.import_module('oracles.ranges')", "app", ["importlib", "oracles.ranges"]),
        ("__import__('oracles')", "app", ["oracles"]),
        ("import importlib\nimportlib.import_module(name)", "app", ["importlib", "?"]),
        ("from app.store import Store", "oracles", ["app.store"]),
        ("import oraclesque", "app", ["oraclesque"]),
    ],
)
def test_the_walker_sees_each_way_to_import(source: str, package: str, expected: list[str]) -> None:
    assert [name for _, name in imported_names(source, package)] == expected


def test_the_walker_reports_a_crossing_with_its_file_and_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "app" / "web").mkdir(parents=True)
    (tmp_path / "app" / "ok.py").write_text("import os\nimport oraclesque\nfrom app.store import Store\n", encoding="utf-8")
    (tmp_path / "app" / "web" / "bad.py").write_text("import os\n\ndef f():\n    from oracles.results import classify\n", encoding="utf-8")
    monkeypatch.setattr(f"{__name__}.REPO", tmp_path)
    assert crossings("app", "oracles") == ["app/web/bad.py:4 imports oracles.results"]
    (tmp_path / "app" / "web" / "bad.py").write_text("import importlib\nimportlib.import_module(name)\n", encoding="utf-8")
    assert crossings("app", "oracles") == ["app/web/bad.py:2 imports ?"]


FLAG_ROUTES = ("/results", "/ai-summary")


def test_the_app_flags_results_with_the_answer_key_code_switched_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every route that shows a flag answers the same with the answer key's functions raising."""
    store = seeded_store()
    client = TestClient(create_app(store, faults=frozenset()))

    def read() -> dict[str, object]:
        bodies: dict[str, object] = {}
        for member_id in store.ids():
            for route in FLAG_ROUTES:
                response = client.get(f"/members/{member_id}{route}", headers={"X-Member-Id": member_id})
                assert response.status_code == 200, (route, response.text)
                bodies[f"{member_id}{route}"] = response.json()
        return bodies

    before = read()
    flags = {row["flag"] for body in before.values() if isinstance(body, list) for row in body}
    assert {"in_range", "above", "below", "indeterminate", "no_range", "qualitative_match", "qualitative_mismatch", None} == flags

    def switched_off(*args: object, **kwargs: object) -> None:
        raise AssertionError("the app called the answer key's code")

    for module, name in ((oracles.ranges, "parse_range"), (oracles.ranges, "parse_interval"), (oracles.results, "parse_result"), (oracles.results, "classify")):
        monkeypatch.setattr(module, name, switched_off)
    with pytest.raises(AssertionError, match="the app called the answer key's code"):
        oracles.ranges.parse_range("<5")
    assert read() == before
