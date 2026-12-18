"""Plant each data fault in turn and show which data checks catch it.

    python -m dataplatform.fault_demo
    python -m dataplatform.fault_demo --json data-faults.json   # in the format scripts/release_check.py reads

Exit 1 when the clean build fails a check, a fault goes uncaught, the checks that go red differ
from tests/dataplatform/test_data_faults.CATCHES, or a fault of the lab integration is caught by
the answer key alone: under the table, each of those is listed with the generated checks that went
red for it on each feed, none of which reads the answer key.
"""

from __future__ import annotations

import argparse
import json
import sys
import textwrap
from pathlib import Path

from dataplatform.checks import DATA_CHECKS, DELIVERY_CHECKS, examine
from dataplatform.faults import DATA_FAULTS, READER_FAULTS

EXAMPLE_WIDTH = 72  # an example is cut at a word, never inside one


def table(header: tuple[str, str, str], rows: list[tuple[str, str, str]]) -> str:
    """The rows under the header, the first two columns as wide as their longest cell so no cell runs into the next."""
    widths = [max(len(row[n]) for row in [header, *rows]) for n in (0, 1)]
    return "\n".join(f"{first:<{widths[0]}}  {second:<{widths[1]}}  {third}" for first, second, third in [header, *rows])


def without_answer_key(fault: str, caught_by: dict[str, list[str]]) -> str:
    """One reader fault and, for each feed, the generated checks that went red for it. None of them reads the answer key."""
    lines = [f"  {feed + ':':<19}{', '.join(checks) or 'nothing: no message of this feed carries what the fault gets wrong'}" for feed, checks in caught_by.items()]
    return "\n".join([fault, *lines])


def main(argv: list[str] | None = None) -> int:
    from tests.dataplatform.test_data_faults import CATCHES

    parser = argparse.ArgumentParser(description="Plant each data fault and show which check catches it.")
    parser.add_argument("--json", type=Path, help="also write the result here")
    args = parser.parse_args(argv)
    clean = examine(frozenset()).red
    if clean:
        print(f"Clean build already fails: {', '.join(clean)}")
        return 1
    print(f"Clean build: all {len(DATA_CHECKS)} data checks pass, and the five-day lab delivery passes its {len(DELIVERY_CHECKS)}.\n")
    ok = True
    results: list[dict[str, object]] = []
    rows: list[tuple[str, str, str]] = []
    reader_faults: list[str] = []
    for fault in sorted(DATA_FAULTS):
        examined = examine(frozenset({fault}))
        red, caught, expected = examined.red, sorted(examined.red), sorted(CATCHES[fault])
        ok &= caught == expected
        example = textwrap.shorten(red[caught[0]][0], width=EXAMPLE_WIDTH, placeholder=" ...") if caught else "NOT CAUGHT"
        rows.append((fault, ", ".join(caught) or "-", example if caught == expected else f"{example}   <-- unexpected"))
        results.append({"fault": fault, "expected": expected, "caught_by": caught})
        if fault in READER_FAULTS:
            ok &= any(examined.without_answer_key.values())
            reader_faults.append(without_answer_key(fault, examined.without_answer_key))
    print(table(("Planted data fault", "Caught by", "Example"), rows))
    print("\nEach fault of the lab integration, and the generated checks that catch it with no answer key (table::check):\n")
    print("\n".join(reader_faults))
    if args.json:
        # scripts/release_check.py reads one report format for every fault matrix; its key for "the clean run passed" is clean_app_passes.
        args.json.write_text(json.dumps({"clean_app_passes": True, "faults": results}, indent=2), encoding="utf-8")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
