"""Write a synthetic member in the member app's shape, its FHIR R4 export, and the answer key.

    python -m generator --sex female --seed 7 --out out/

Writes requisitions.json and results-record.json (the store format), bundle.json (FHIR R4
export) and expectations.json (the answer key, kept apart from every payload).
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from generator.catalog import Sex
from generator.fhir import export
from generator.member_app import member
from generator.results_record import results_record
from generator.scenarios import Scenario


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Generate a synthetic member with edge-case lab results.")
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--sex", choices=[s.value for s in Sex], default=Sex.MALE.value)
    p.add_argument("--scenario", action="append", choices=[s.value for s in Scenario], help="repeatable; default all")
    p.add_argument("--out", type=Path, required=True, help="output folder (created if missing)")
    args = p.parse_args(argv)

    scenarios = [Scenario(s) for s in args.scenario] if args.scenario else list(Scenario)
    m = member(args.seed, Sex(args.sex), scenarios)
    outputs = {
        "requisitions.json": m.requisitions,
        "results-record.json": results_record(m),
        "bundle.json": export(m),
        "expectations.json": [asdict(e) for e in m.expectations],
    }
    try:
        args.out.mkdir(parents=True, exist_ok=True)
        for name, payload in outputs.items():
            (args.out / name).write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except OSError as exc:
        print(f"could not write output: {exc}", file=sys.stderr)
        return 1
    print(f"wrote {len(m.results)} results and {len(m.expectations)} expectations to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
