"""Tolerant-reader contracts: what gates, and what is only reported.

The contracts in this package are consumer contracts. A field the consumer reads must be
present with its type, so a removed, renamed or retyped field fails validation. A field
the provider adds is kept on the model and ignored by the consumer, so an additive change
passes. The contracts used to forbid unknown fields, which turns every
additive backend change into a red build that a team would soon switch off.

`unknown_fields` lists the added fields so a run can report them as drift warnings, and
so this repo's own generator can still be held to emit nothing undocumented.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict


class Contract(BaseModel):
    """Base for every contract model: strict types, frozen, unknown fields kept but not required."""

    model_config = ConfigDict(extra="allow", strict=True, frozen=True)


def unknown_fields(parsed: Any, at: str = "") -> list[str]:
    """Dotted paths of every field the contracts do not name, in `parsed` and below, deduplicated, in first-seen order."""
    seen: dict[str, None] = {}

    def walk(node: Any, where: str) -> None:
        if isinstance(node, BaseModel):
            for name in node.model_extra or {}:
                seen.setdefault(f"{where}.{name}" if where else name, None)
            for name in type(node).model_fields:
                walk(getattr(node, name), f"{where}.{name}" if where else name)
        elif isinstance(node, (list, tuple)):
            for item in node:
                walk(item, f"{where}[]")

    walk(parsed, at)
    return list(seen)
