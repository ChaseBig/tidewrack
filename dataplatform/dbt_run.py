"""Run the emitted dbt project over a warehouse this repo's pipeline builds.

    python -m dataplatform.dbt_run                          # clean build: every model and test must pass
    python -m dataplatform.dbt_run --fault unit_factor_wrong   # the dbt tests restating the red checks fail
    python -m dataplatform.dbt_run --dbt /path/to/dbt       # a dbt that is not on PATH

The pipeline builds every layer into a DuckDB file in a temporary directory. The project in
dataplatform/emitted/dbt/ points its profile at that file and runs `dbt deps` (when the packages are
not installed yet), `dbt parse` and `dbt build`, each with warnings as errors, so a deprecated or
unknown property in the generated schema.yml fails the run. Freshness is measured from the time the
synthetic feed is stamped against. Exit 0 when dbt passes, 1 when it fails, 2 when dbt is missing.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from dataplatform.faults import check_faults
from dataplatform.feed import AS_OF, build_feed
from dataplatform.pipeline import build

PROJECT = Path(__file__).resolve().parent / "emitted" / "dbt"
INSTALL = "python -m pip install dbt-core==1.11.17 dbt-duckdb==1.11.1 duckdb==2.0.1"


def dbt_commands(dbt: str) -> list[list[str]]:
    """The dbt invocations of one run, in order. `deps` is left out when the packages are installed."""
    as_of = f"{{as_of: \"{AS_OF.replace(tzinfo=None):%Y-%m-%d %H:%M:%S}\"}}"
    commands = [] if (PROJECT / "dbt_packages").is_dir() else [[dbt, "deps"]]
    return commands + [[dbt, "--warn-error", "parse"], [dbt, "--warn-error", "build", "--vars", as_of]]


def failed_nodes() -> list[str]:
    """The name of every model and test the last dbt command failed or errored on, from dbt's own run_results.json."""
    results = json.loads((PROJECT / "target" / "run_results.json").read_text(encoding="utf-8"))["results"]
    return sorted(result["unique_id"].split(".")[2] for result in results if result["status"] in ("fail", "error"))


def run_dbt(dbt: str, faults: frozenset[str]) -> int:
    """Build a warehouse with `faults` planted and run the project over it. Returns the first non-zero dbt exit code, or 0."""
    with tempfile.TemporaryDirectory(prefix="dbt-warehouse-") as tmp:
        warehouse = Path(tmp) / "warehouse.duckdb"
        build(faults, feed=build_feed(faults), database=str(warehouse)).close()
        env = {**os.environ, "LRTF_WAREHOUSE": str(warehouse), "DBT_PROFILES_DIR": str(PROJECT)}
        for command in dbt_commands(dbt):
            print("$ " + " ".join(command), flush=True)
            done = subprocess.run(command, cwd=PROJECT, env=env, check=False)
            if done.returncode != 0:
                return done.returncode
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the emitted dbt project over a warehouse the pipeline builds.")
    parser.add_argument("--dbt", default="dbt", help="the dbt executable (default: dbt on PATH)")
    parser.add_argument("--fault", action="append", default=[], help="build the warehouse with a planted data fault (repeatable)")
    args = parser.parse_args(argv)
    dbt = shutil.which(args.dbt)
    if dbt is None:
        print(f"dbt is not installed ({args.dbt!r} not found), so nothing ran. Install it in its own environment: {INSTALL}", file=sys.stderr)
        return 2
    return run_dbt(dbt, check_faults(args.fault))


if __name__ == "__main__":
    sys.exit(main())
