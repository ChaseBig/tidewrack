"""References between fields of one generated document.

A document's ids are not independent. A result names the requisition it sits in, a line
item names a product listed elsewhere in the same document, and one member id repeats on
every record. A generator that draws each id on its own produces documents where every id
is well formed and none of them finds its record. Two hint keys say how a field relates to
the rest of its document:

    {"$[].visits[].results[].requisitionId": {"ref": "$[].id", "within": "$[]"},
     "$[].patient.id": {"type": "string", "format": "uuid", "shared_within": "$"}}

- ``ref`` copies a value found at the target path. With ``within``, only values under the
  same enclosing element count: above, a result gets the id of its own requisition and
  never another one's. Without ``within`` any value at the target path in the document may be picked.
- ``shared_within`` gives every occurrence of the field under one enclosing element the same
  value: above, one patient id for the whole document.

Paths use the form the schema and the other hints use: ``$`` is the document, ``.name`` a
field, ``[]`` every item of an array. A field name that itself contains a dot or ``[]``
cannot be addressed.
"""

from __future__ import annotations

from typing import Any, Iterator, Optional

Ancestors = tuple[tuple[str, Any], ...]


class HintError(ValueError):
    """A reference hint that cannot be honored: a bad path, a scope that does not enclose the field, or no value to copy."""


def check_path(path: Any, what: str) -> str:
    if not isinstance(path, str) or not path.startswith("$") or any(not token.replace("[]", "") for token in path.split(".")):
        raise HintError(f"{what} must be a path such as $.items[].id, got {path!r}")
    return path


def values_at(node: Any, path: str) -> list[Any]:
    """Every value at ``path`` under ``node``. A missing field or a non-array where ``[]`` is asked gives nothing."""
    check_path(path, "path")
    current = [node]
    for token in path.split("."):
        name = token.replace("[]", "")
        if name != "$":
            current = [c[name] for c in current if isinstance(c, dict) and name in c]
        for _ in range(token.count("[]")):
            current = [item for c in current if isinstance(c, list) for item in c]
    return current


def leaves(node: Any, path: str = "$", ancestors: Ancestors = ()) -> Iterator[tuple[Any, Any, str, Any, Ancestors]]:
    """Every value that is not an object or array: (its container, its key or index, its path, the value, the enclosing nodes)."""
    here = ancestors + ((path, node),)
    if isinstance(node, dict):
        children: list[tuple[Any, str, Any]] = [(key, f"{path}.{key}", child) for key, child in node.items()]
    elif isinstance(node, list):
        children = [(index, path + "[]", child) for index, child in enumerate(node)]
    else:
        return
    for key, child_path, child in children:
        if isinstance(child, (dict, list)):
            yield from leaves(child, child_path, here)
        else:
            yield node, key, child_path, child, here


def scope_of(ancestors: Ancestors, within: Optional[str], path: str) -> Any:
    """The enclosing node a reference is read in: the document, or the nearest node at ``within``."""
    if within is None:
        return ancestors[0][1]
    for ancestor_path, node in reversed(ancestors):
        if ancestor_path == within:
            return node
    raise HintError(f"{path}: no enclosing element at {within}")


def relative(target: str, within: Optional[str]) -> str:
    """The target path as read from the scope node."""
    if within is None:
        return target
    if not target.startswith(within):
        raise HintError(f"the target {target} is not under {within}")
    return "$" + target[len(within):]


def reference_hints(hints: Optional[dict[str, dict[str, Any]]]) -> dict[str, tuple[str, Optional[str]]]:
    """The ``ref`` hints as path -> (target, within), each checked."""
    out: dict[str, tuple[str, Optional[str]]] = {}
    for path, hint in (hints or {}).items():
        if not isinstance(hint, dict) or "ref" not in hint:
            continue
        check_path(path, "a hint key")
        target = check_path(hint["ref"], f"the ref of {path}")
        within = hint.get("within")
        if within is not None:
            check_path(within, f"the within of {path}")
            relative(target, within)
            if not path.startswith(within):
                raise HintError(f"{path} is not under its own within {within}")
        if target == path:
            raise HintError(f"{path} refers to itself; use shared_within for one value in many places")
        out[path] = (target, within)
    return out


def shared_hints(hints: Optional[dict[str, dict[str, Any]]]) -> dict[str, str]:
    """The ``shared_within`` hints as path -> scope path, each checked."""
    out: dict[str, str] = {}
    for path, hint in (hints or {}).items():
        if not isinstance(hint, dict) or "shared_within" not in hint:
            continue
        check_path(path, "a hint key")
        within = check_path(hint["shared_within"], f"the shared_within of {path}")
        if not path.startswith(within) or path == within:
            raise HintError(f"{path} is not under its own shared_within {within}")
        if "ref" in hint:
            raise HintError(f"{path}: a hint takes ref or shared_within, not both")
        out[path] = within
    return out


def dangling(documents: list[Any], hints: Optional[dict[str, dict[str, Any]]]) -> list[str]:
    """References the hints declare that a document does not keep. One line each, with the path and never the value."""
    problems: list[str] = []
    refs, shared = reference_hints(hints), shared_hints(hints)
    for n, document in enumerate(documents):
        seen: dict[tuple[str, int], Any] = {}
        for _, _, path, value, ancestors in leaves(document):
            if path in refs and value is not None:
                target, within = refs[path]
                if value not in values_at(scope_of(ancestors, within, path), relative(target, within)):
                    problems.append(f"document {n}: {path} holds a value not found at {target}")
            if path in shared:
                key = (path, id(scope_of(ancestors, shared[path], path)))
                if seen.setdefault(key, value) != value:
                    problems.append(f"document {n}: {path} holds more than one value within {shared[path]}")
    return problems
