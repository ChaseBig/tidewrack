"""How a name and a value are written into a SQL statement, once for every module that builds one."""

from __future__ import annotations

from typing import Any


def identifier(name: str) -> str:
    """`name` as a quoted SQL identifier."""
    return '"' + name.replace('"', '""') + '"'


def literal(value: Any) -> str:
    """`value` as a SQL literal: a string in single quotes with each quote doubled, anything else as Python writes it."""
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    return repr(value)
