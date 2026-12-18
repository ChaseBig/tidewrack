"""Schema evolution rules for the event registry, run in CI.

    python -m dataplatform.evolution                 # rules inside the registry at HEAD
    python -m dataplatform.evolution --base origin/main   # also: published versions are unchanged

Within one major version a new minor may only add optional properties or widen an enum.
Removing a property, retyping it, making a field required or optional, narrowing an enum,
adding a constraint to an existing property or tightening one it has, or allowing extra
properties needs a new major version: a client built against the older minor may already send a
value the new one would reject. A version file, once on the base branch,
never changes; a change goes into a new file.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from dataplatform.tracking import REGISTRY, Registry, load_registry, parse_version

# Constraints on a property's value. A higher lower bound or a lower upper bound refuses values that were valid.
LOWER_BOUNDS = ("minLength", "minimum", "exclusiveMinimum", "minItems")
UPPER_BOUNDS = ("maxLength", "maximum", "exclusiveMaximum", "maxItems")
EXACT = ("pattern", "const", "format", "multipleOf")


def tightened(name: str, old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """Constraints `new` adds to the property, or makes stricter than `old` has them."""
    problems = [f"adds {keyword} to {name}" for keyword in ("enum", *LOWER_BOUNDS, *UPPER_BOUNDS, *EXACT) if keyword in new and keyword not in old]
    problems += [f"raises {k} of {name} from {old[k]} to {new[k]}" for k in LOWER_BOUNDS if k in old and k in new and new[k] > old[k]]
    problems += [f"lowers {k} of {name} from {old[k]} to {new[k]}" for k in UPPER_BOUNDS if k in old and k in new and new[k] < old[k]]
    problems += [f"changes {k} of {name}" for k in EXACT if k in old and k in new and new[k] != old[k]]
    return problems


def breaking_changes(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """What in `new` would break a consumer written against `old`."""
    problems: list[str] = []
    old_props, new_props = old.get("properties", {}), new.get("properties", {})
    for name, spec in old_props.items():
        if name not in new_props:
            problems.append(f"removes {name}")
            continue
        if spec.get("type") != new_props[name].get("type"):
            problems.append(f"retypes {name} from {spec.get('type')} to {new_props[name].get('type')}")
        old_enum, new_enum = spec.get("enum"), new_props[name].get("enum")
        if old_enum is not None and new_enum is not None and not set(old_enum) <= set(new_enum):
            problems.append(f"narrows the values of {name}")
        problems += tightened(name, spec, new_props[name])
    old_req, new_req = set(old.get("required", [])), set(new.get("required", []))
    problems += [f"makes {n} required" for n in sorted(new_req - old_req)]
    problems += [f"makes {n} optional" for n in sorted(old_req - new_req)]
    if old.get("additionalProperties") is False and new.get("additionalProperties") is not False:
        problems.append("allows extra properties")
    return problems


def registry_problems(registry: Registry) -> list[str]:
    """Every rule break inside the registry: version numbering and minor-version compatibility."""
    problems: list[str] = []
    for event in sorted(registry.schemas):
        versions = registry.versions(event)
        parsed = [parse_version(v) for v in versions]
        if parsed[0] != (1, 0):
            problems.append(f"{event}: the first version must be 1.0, found {versions[0]}")
        pairs = list(zip(versions, parsed, strict=True))
        for (prev_v, prev), (cur_v, cur) in zip(pairs, pairs[1:], strict=False):
            if cur[0] == prev[0] and cur[1] != prev[1] + 1:
                problems.append(f"{event}: {cur_v} skips a minor version after {prev_v}")
            if cur[0] == prev[0] + 1 and cur[1] != 0:
                problems.append(f"{event}: a new major starts at .0, found {cur_v}")
            if cur[0] > prev[0] + 1:
                problems.append(f"{event}: {cur_v} skips a major version after {prev_v}")
            if cur[0] == prev[0]:
                for change in breaking_changes(registry.schema(event, prev_v), registry.schema(event, cur_v)):
                    problems.append(f"{event} {cur_v} {change}; that needs version {cur[0] + 1}.0")
        for version in versions:
            schema = registry.schema(event, version)
            if schema.get("additionalProperties") is not False:
                problems.append(f"{event} {version}: must set additionalProperties to false")
    return problems


def _git(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)


def published_changes(base: str, root: Path = REGISTRY) -> list[str]:
    """Version files on `base` that HEAD changed or deleted. Raises RuntimeError when git cannot say."""
    repo = Path(_git("rev-parse", "--show-toplevel", cwd=root).stdout.strip())
    rel = root.resolve().relative_to(repo.resolve()).as_posix()
    listing = _git("ls-tree", "-r", "--name-only", base, "--", rel, cwd=repo)
    if listing.returncode != 0:
        raise RuntimeError(f"git ls-tree {base} failed: {listing.stderr.strip()}")
    problems: list[str] = []
    for name in listing.stdout.split():
        if not name.endswith(".json") or name.endswith("_envelope.json"):
            continue
        old = json.loads(_git("show", f"{base}:{name}", cwd=repo).stdout)
        path = repo / name
        if not path.exists():
            problems.append(f"{name}: published on {base} and deleted")
        elif json.loads(path.read_text(encoding="utf-8")) != old:
            problems.append(f"{name}: published on {base} and edited; add a new version file instead")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check event schema evolution rules.")
    parser.add_argument("--base", help="also require every version file on this ref to be unchanged")
    args = parser.parse_args(argv)
    problems = registry_problems(load_registry())
    if args.base:
        try:
            problems += published_changes(args.base)
        except RuntimeError as exc:
            print(exc, file=sys.stderr)
            return 2
    for p in problems:
        print(p)
    print(f"{len(problems)} schema evolution problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
