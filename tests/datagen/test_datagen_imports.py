"""datagen/ imports only the standard library and itself, so it can be copied into another repo alone (ADOPTING.md).

It also keeps datagen independent of oracles/: the demo checks generated flags with the
answer key's range reader, which would agree with a shared wrong rule if datagen used it.
"""

from __future__ import annotations

import sys
from pathlib import Path

from tests.api.test_import_boundary import imported_names

DATAGEN = Path(__file__).resolve().parents[2] / "datagen"


def foreign_imports(folder: Path) -> list[str]:
    """Every import in the folder's modules that is neither the standard library nor the folder's own package."""
    found = []
    for path in sorted(folder.glob("*.py")):
        for line, name in imported_names(path.read_text(encoding="utf-8"), folder.name):
            top = name.split(".")[0]
            if top != folder.name and top not in sys.stdlib_module_names:
                found.append(f"{path.name}:{line} imports {name}")
    return found


def test_datagen_imports_only_the_standard_library_and_itself() -> None:
    assert {p.name for p in DATAGEN.glob("*.py")} >= {"check.py", "generate.py", "infer.py", "refs.py", "shapes.py", "__main__.py"}
    assert foreign_imports(DATAGEN) == []


def test_an_import_from_outside_is_reported_with_its_file_and_line(tmp_path: Path) -> None:
    folder = tmp_path / "datagen"
    folder.mkdir()
    (folder / "ok.py").write_text("import json\nfrom datagen.check import conforms\n", encoding="utf-8")
    (folder / "bad.py").write_text("import os\n\ndef f():\n    from oracles.ranges import parse_range\n", encoding="utf-8")
    assert foreign_imports(folder) == ["bad.py:4 imports oracles.ranges"]
