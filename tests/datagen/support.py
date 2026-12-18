"""Helpers for the datagen tests: asserting on the leak check, and loading the demo script."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, Iterable

from datagen.check import find_leaks

ROOT = Path(__file__).resolve().parents[2]


def copied(samples: list[Any], generated: list[Any], declared: Iterable[str] = ()) -> list[str]:
    """The sample values found in the output, as the samples wrote them, in the order find_leaks gives."""
    return [value for leak in find_leaks(samples, generated, declared) for value in leak.values]


def load_script(name: str) -> ModuleType:
    """scripts/<name>.py as a module named ``name``, the name the demo imports its sibling by. A script is not a package member, so it is loaded by path."""
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    if spec is None or spec.loader is None:
        raise ImportError(f"scripts/{name}.py cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    # Registered before it runs: its dataclasses look their module up in sys.modules.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def load_demo() -> ModuleType:
    """scripts/datagen_demo.py as a module."""
    return load_script("datagen_demo")
