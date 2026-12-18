"""Schema-following synthetic data.

    python -m datagen infer samples/*.json --out schema.json
    python -m datagen generate schema.json -n 20 --seed 7 --hints hints.json --out synthetic.json
    python -m datagen check schema.json synthetic.json --samples samples/*.json --hints hints.json

Sample files and schemas inferred from member data belong outside the repo.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from datagen.check import conforms, declared_values, describe, find_leaks
from datagen.generate import SchemaError, apply_hints, generate_documents
from datagen.infer import infer_schema
from datagen.refs import HintError, dangling


def _load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="datagen", description="Infer a schema from sample JSON and generate synthetic data that follows it.")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("infer", help="infer a schema from sample documents")
    a.add_argument("samples", nargs="+", type=Path)
    a.add_argument("--out", type=Path, required=True)
    b = sub.add_parser("generate", help="generate synthetic documents")
    b.add_argument("schema", type=Path)
    b.add_argument("-n", "--count", type=int, default=1)
    b.add_argument("--seed", type=int, default=0)
    b.add_argument("--hints", type=Path)
    b.add_argument("--out", type=Path, required=True)
    c = sub.add_parser("check", help="check generated documents against the schema and for copied sample values")
    c.add_argument("schema", type=Path)
    c.add_argument("generated", type=Path)
    c.add_argument("--samples", nargs="*", type=Path, default=[])
    c.add_argument("--hints", type=Path, help="the hints the documents were generated with; their ref and shared_within rules are checked")
    args = p.parse_args(argv)
    try:
        if args.cmd == "infer":
            schema = infer_schema([_load(s) for s in args.samples])
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(schema, indent=2), encoding="utf-8")
            print(f"schema written to {args.out}")
        elif args.cmd == "generate":
            hints = _load(args.hints) if args.hints else None
            docs = generate_documents(_load(args.schema), args.count, args.seed, hints)
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(docs, indent=2), encoding="utf-8")
            print(f"{len(docs)} document(s) written to {args.out}")
        else:
            schema, docs = _load(args.schema), _load(args.generated)
            hints = _load(args.hints) if args.hints else None
            root = apply_hints(schema["root"], hints)
            problems = [x for d in docs for x in conforms(d, root)]
            leaked = find_leaks([_load(s) for s in args.samples], docs, declared_values(schema, hints))
            for x in problems[:50]:
                print(f"schema: {x}")
            for leak in leaked[:50]:
                print(f"copied: {describe(leak)}")
            broken = dangling(docs, hints) if args.hints else []
            for x in broken[:50]:
                print(f"reference: {x}")
            print(f"{len(problems)} schema problem(s), {len(leaked)} copied sample value(s)" + (f", {len(broken)} broken reference(s)" if args.hints else ""))
            return 1 if problems or leaked or broken else 0
    except (OSError, json.JSONDecodeError, SchemaError, HintError, ValueError, KeyError) as exc:
        print(f"datagen failed: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
