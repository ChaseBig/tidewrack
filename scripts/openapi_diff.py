"""Fail on a breaking change between the API spec at a base commit and the spec at HEAD.

    python scripts/openapi_diff.py                       # base: merge base with origin/main
    python scripts/openapi_diff.py --base 4c153ad
    python scripts/openapi_diff.py --base-spec old.json --head-spec new.json

The base spec is generated from the base commit's own code (`git archive` into a temporary
folder, then `create_app().openapi()` there), so nothing has to be committed for it to work.

Breaking, exit 1:
- a path or operation is removed, or a documented success response is removed,
- a response field is removed, changes type, may now be null, or is no longer always present,
- a request gains a required parameter or a required body field, a request field or
  parameter changes type, or a request enum drops a value.

Allowed, reported as info: new paths, new operations, new response fields, new optional
request fields and parameters, and a response enum that gains a value (a consumer with an
exhaustive switch should treat that as a warning).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
METHODS = ("get", "put", "post", "delete", "patch", "head", "options")
DUMP = "import json,sys; from app.main import create_app; json.dump(create_app().openapi(), sys.stdout)"


@dataclass(frozen=True)
class Finding:
    level: str  # "breaking" or "info"
    where: str
    what: str


class Spec:
    def __init__(self, doc: dict[str, Any]) -> None:
        self.doc = doc
        self.schemas = doc.get("components", {}).get("schemas", {})

    def resolve(self, node: Any, seen: frozenset[str] = frozenset()) -> tuple[Any, frozenset[str]]:
        while isinstance(node, dict) and "$ref" in node:
            name = node["$ref"].rsplit("/", 1)[-1]
            if name in seen:
                return {}, seen
            seen = seen | {name}
            node = self.schemas.get(name, {})
        return node, seen


def _types(spec: Spec, schema: Any, seen: frozenset[str]) -> set[str]:
    schema, seen = spec.resolve(schema, seen)
    if not isinstance(schema, dict):
        return set()
    out: set[str] = set()
    t = schema.get("type")
    if isinstance(t, str):
        out.add(t)
    elif isinstance(t, list):
        out |= set(t)
    for key in ("anyOf", "oneOf"):
        for member in schema.get(key, []):
            out |= _types(spec, member, seen)
    if not out and ("properties" in schema or "additionalProperties" in schema):
        out.add("object")
    if not out and "enum" in schema:
        out |= {type(v).__name__.replace("str", "string").replace("NoneType", "null") for v in schema["enum"]}
    if "integer" in out:
        out.add("number")  # an integer is also a number to a JSON reader
    return out


def _branch(spec: Spec, schema: Any, kind: str, seen: frozenset[str]) -> tuple[Any, frozenset[str]]:
    """The member of an Optional/anyOf that carries `kind` (object or array), resolved."""
    schema, seen = spec.resolve(schema, seen)
    if not isinstance(schema, dict):
        return {}, seen
    if kind in _types(spec, {k: v for k, v in schema.items() if k not in ("anyOf", "oneOf")}, seen):
        return schema, seen
    for key in ("anyOf", "oneOf"):
        for member in schema.get(key, []):
            got, s2 = spec.resolve(member, seen)
            if kind in _types(spec, got, s2):
                return got, s2
    return schema, seen


def _enum(spec: Spec, schema: Any, seen: frozenset[str]) -> set[Any] | None:
    schema, seen = spec.resolve(schema, seen)
    if not isinstance(schema, dict):
        return None
    if "enum" in schema:
        return set(schema["enum"])
    if "const" in schema:
        return {schema["const"]}
    values: set[Any] = set()
    for key in ("anyOf", "oneOf"):
        for member in schema.get(key, []):
            got = _enum(spec, member, seen)
            if got is None and "null" not in _types(spec, member, seen):
                return None
            values |= got or set()
    return values or None


def compare(base: Spec, head: Spec, b: Any, h: Any, where: str, direction: str, out: list[Finding],
            b_seen: frozenset[str] = frozenset(), h_seen: frozenset[str] = frozenset(), depth: int = 0) -> None:
    """Compare one schema in a response ("response") or a request ("request")."""
    if depth > 12:
        return
    bt, ht = _types(base, b, b_seen), _types(head, h, h_seen)
    if bt and ht:
        if direction == "response":
            new = ht - bt
            if new == {"null"}:
                out.append(Finding("breaking", where, "may now be null"))
            elif new:
                out.append(Finding("breaking", where, f"type changed from {sorted(bt)} to {sorted(ht)}"))
        elif bt - ht:
            out.append(Finding("breaking", where, f"type changed from {sorted(bt)} to {sorted(ht)}"))
    be, he = _enum(base, b, b_seen), _enum(head, h, h_seen)
    if be is not None and he is not None:
        if direction == "request" and be - he:
            out.append(Finding("breaking", where, f"no longer accepts {sorted(map(str, be - he))}"))
        if direction == "response" and he - be:
            out.append(Finding("info", where, f"may now return {sorted(map(str, he - be))}"))
    if "object" in bt and "object" in ht:
        bo, bs = _branch(base, b, "object", b_seen)
        ho, hs = _branch(head, h, "object", h_seen)
        bp, hp = bo.get("properties", {}), ho.get("properties", {})
        breq, hreq = set(bo.get("required", [])), set(ho.get("required", []))
        for name in sorted(set(bp) | set(hp)):
            at = f"{where}.{name}"
            if name not in hp:
                if direction == "response":
                    out.append(Finding("breaking", at, "removed"))
                continue
            if name not in bp:
                if direction == "request" and name in hreq:
                    out.append(Finding("breaking", at, "new required request field"))
                else:
                    out.append(Finding("info", at, "added"))
                continue
            if direction == "response" and name in breq and name not in hreq:
                out.append(Finding("breaking", at, "no longer always present"))
            if direction == "request" and name in hreq and name not in breq:
                out.append(Finding("breaking", at, "now required"))
            compare(base, head, bp[name], hp[name], at, direction, out, bs, hs, depth + 1)
    if "array" in bt and "array" in ht:
        ba, bs = _branch(base, b, "array", b_seen)
        ha, hs = _branch(head, h, "array", h_seen)
        compare(base, head, ba.get("items", {}), ha.get("items", {}), f"{where}[]", direction, out, bs, hs, depth + 1)


def _json_body(op: dict[str, Any]) -> Any:
    return (op.get("requestBody") or {}).get("content", {}).get("application/json", {}).get("schema")


def diff(base_doc: dict[str, Any], head_doc: dict[str, Any]) -> list[Finding]:
    base, head = Spec(base_doc), Spec(head_doc)
    out: list[Finding] = []
    bpaths, hpaths = base_doc.get("paths", {}), head_doc.get("paths", {})
    for path in sorted(set(bpaths) | set(hpaths)):
        if path not in hpaths:
            out.append(Finding("breaking", path, "path removed"))
            continue
        if path not in bpaths:
            out.append(Finding("info", path, "path added"))
            continue
        for method in METHODS:
            bop, hop = bpaths[path].get(method), hpaths[path].get(method)
            where = f"{method.upper()} {path}"
            if bop is None:
                if hop is not None:
                    out.append(Finding("info", where, "operation added"))
                continue
            if hop is None:
                out.append(Finding("breaking", where, "operation removed"))
                continue
            bparams = {(p["in"], p["name"].lower()): p for p in bop.get("parameters", [])}
            hparams = {(p["in"], p["name"].lower()): p for p in hop.get("parameters", [])}
            for key in sorted(set(hparams) - set(bparams)):
                level = "breaking" if hparams[key].get("required") else "info"
                out.append(Finding(level, f"{where} {key[0]} {key[1]}", "new required parameter" if level == "breaking" else "new optional parameter"))
            for key in sorted(set(bparams) & set(hparams)):
                if hparams[key].get("required") and not bparams[key].get("required"):
                    out.append(Finding("breaking", f"{where} {key[0]} {key[1]}", "parameter now required"))
                compare(base, head, bparams[key].get("schema", {}), hparams[key].get("schema", {}), f"{where} {key[0]} {key[1]}", "request", out)
            bbody, hbody = _json_body(bop), _json_body(hop)
            if hbody is not None and bbody is None and (hop.get("requestBody") or {}).get("required"):
                out.append(Finding("breaking", f"{where} body", "new required request body"))
            elif hbody is not None and bbody is not None:
                compare(base, head, bbody, hbody, f"{where} body", "request", out)
            for status, bresp in sorted(bop.get("responses", {}).items()):
                if not str(status).startswith("2"):
                    continue
                hresp = hop.get("responses", {}).get(status)
                if hresp is None:
                    out.append(Finding("breaking", f"{where} {status}", "success response removed"))
                    continue
                bs = bresp.get("content", {}).get("application/json", {}).get("schema")
                hs = hresp.get("content", {}).get("application/json", {}).get("schema")
                if bs is not None and hs is not None:
                    compare(base, head, bs, hs, f"{where} {status}", "response", out)
    return out


def spec_at(ref: str, root: Path = ROOT, python: str = sys.executable) -> dict[str, Any]:
    """The OpenAPI document the code at `ref` generates."""
    archive = subprocess.run(["git", "archive", "--format=tar", ref], cwd=root, capture_output=True, check=False)
    if archive.returncode != 0:
        raise RuntimeError(f"git archive {ref} failed: {archive.stderr.decode(errors='replace').strip()}")
    with tempfile.TemporaryDirectory() as tmp:
        with tarfile.open(fileobj=BytesIO(archive.stdout)) as tar:
            tar.extractall(tmp, filter="data")
        env = {**os.environ, "PYTHONPATH": tmp, "LRD_FAULTS": "", "LRD_TEST_CONTROLS": ""}
        got = subprocess.run([python, "-c", DUMP], cwd=tmp, env=env, capture_output=True, text=True, check=False)
    if got.returncode != 0:
        raise RuntimeError(f"could not build the spec at {ref}: {got.stderr.strip()[-500:]}")
    doc: dict[str, Any] = json.loads(got.stdout)
    return doc


def current_spec() -> dict[str, Any]:
    from app.main import create_app

    doc: dict[str, Any] = json.loads(json.dumps(create_app(faults=frozenset(), test_controls=False).openapi()))
    return doc


def merge_base(ref: str, root: Path = ROOT) -> str:
    got = subprocess.run(["git", "merge-base", ref, "HEAD"], cwd=root, capture_output=True, text=True, check=False)
    if got.returncode != 0 or not got.stdout.strip():
        raise RuntimeError(f"no merge base with {ref}: {got.stderr.strip()}")
    return got.stdout.strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--base", help="commit to compare against (default: merge base with --main)")
    parser.add_argument("--main", default="origin/main")
    parser.add_argument("--base-spec", type=Path, help="read the base spec from this file instead")
    parser.add_argument("--head-spec", type=Path, help="read the head spec from this file instead of the app at HEAD")
    parser.add_argument("--json", type=Path, help="also write the findings here")
    args = parser.parse_args(argv)
    if args.base_spec:
        base_doc, base_name = json.loads(args.base_spec.read_text(encoding="utf-8")), str(args.base_spec)
    else:
        ref = args.base or merge_base(args.main)
        base_doc, base_name = spec_at(ref), ref
    head_doc = json.loads(args.head_spec.read_text(encoding="utf-8")) if args.head_spec else current_spec()
    findings = diff(base_doc, head_doc)
    breaking = [f for f in findings if f.level == "breaking"]
    for f in findings:
        print(f"{f.level:<9} {f.where}: {f.what}")
    print(f"{len(breaking)} breaking change(s) against {base_name}")
    if args.json:
        args.json.write_text(json.dumps({"base": base_name, "findings": [f.__dict__ for f in findings]}, indent=2), encoding="utf-8")
    return 1 if breaking else 0


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    sys.exit(main())
