"""Plant each known bug in turn and show which check catches it.

    python scripts/fault_demo.py
    python scripts/fault_demo.py --json fault-demo.json   # also write the result for release checks
    python scripts/fault_demo.py --critical               # also plant each critical-value fault and print its table
    python scripts/fault_demo.py --critical-json critical-fault-demo.json   # also write the critical-value table for release checks
    python scripts/fault_demo.py --pytest-level           # also plant one fault under pytest itself
    python scripts/fault_demo.py --clean-only             # no fault planted: the checks against the app as it is on disk
    python scripts/fault_demo.py --serial                 # every planting in this process, one after another, for debugging

Each planting (the clean app, then each fault alone) builds its own store and app and runs in a
fresh worker process (quality/fault_runner.py, at most six at once), and the tables print once
every run is back. `--serial` runs them in this process, one after another, for a debugger or a
print. Exit code 1 if any fault goes uncaught, if the checks that go red differ from the ones
listed for it, or if a planting raises, exits or runs past FAULT_PLANTING_TIMEOUT seconds (120
when unset); the last three print the planting's name.

With `--critical` or `--critical-json`, a second table does the same for the critical-value
faults (app.logic.CRITICAL_FAULTS) with the critical checks (tests/api/critical_checks.py), each
on a fresh app with a clock the check moves. `make demo` leaves it out so the first command a
reviewer runs stays short; `make critical-faults` prints it. `--critical-json` writes that
table in the same shape as `--json`, for the release check's [critical_faults] rule.

The check catalog is called directly here, so pytest's own reporting is never involved.
`--pytest-level` adds one run that is: it plants the fault `pytest_fault` from
release/criteria.toml, runs pytest on `pytest_target` in a subprocess with the repo's own
conftest and plugins loaded, and requires exit code 1 with at least one failed test. A
plugin that turns failures into passes leaves that run green, which fails here and in the
release check.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.logic import CRITICAL_FAULTS, KNOWN_FAULTS  # noqa: E402
from quality import fault_runner  # noqa: E402
from quality.fault_runner import Red  # noqa: E402
from quality.fault_table import ROW_WIDTH, columns, fault_table, shorten  # noqa: E402
from tests.api.checks import ALL_CHECKS  # noqa: E402
from tests.api.critical_checks import CRITICAL_CHECKS, red_critical_checks  # noqa: E402
from tests.api.test_critical_faults import CATCHES as CRITICAL_CATCHES  # noqa: E402
from tests.api.test_fault_injection import CATCHES  # noqa: E402


def pytest_level_config(criteria_path: Path) -> tuple[str, str]:
    """(fault, pytest target) from the [faults] section of the release criteria. Raises ValueError when either is absent."""
    try:
        section = tomllib.loads(criteria_path.read_text(encoding="utf-8")).get("faults") or {}
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"cannot read {criteria_path}: {exc}") from exc
    fault, target = section.get("pytest_fault"), section.get("pytest_target")
    if not isinstance(fault, str) or not fault or not isinstance(target, str) or not target:
        raise ValueError(f"{criteria_path} [faults] needs pytest_fault and pytest_target")
    if fault not in KNOWN_FAULTS:
        raise ValueError(f"pytest_fault {fault!r} is not in KNOWN_FAULTS")
    return fault, target


def pytest_level(fault: str, target: str, root: Path = ROOT) -> dict[str, object]:
    """Run pytest on `target` with `fault` planted and report its exit code and the tests it failed.

    Failure evidence goes to a temporary folder, so the run leaves the working tree as it found it.
    """
    if fault not in KNOWN_FAULTS:
        raise ValueError(f"{fault!r} is not in KNOWN_FAULTS")
    with tempfile.TemporaryDirectory(prefix="fault-demo-evidence-") as tmp:
        env = {**os.environ, "LRD_ENV": "local", "LRD_FAULTS": fault, "LRD_EVIDENCE_DIR": tmp}
        result = subprocess.run(
            [sys.executable, "-m", "pytest", target, "-rf", "-q", "-p", "no:cacheprovider"],
            cwd=root, env=env, capture_output=True, text=True, check=False,
        )
    failed = sorted(line.split(" ", 1)[1].split(" - ", 1)[0].strip() for line in result.stdout.splitlines() if line.startswith("FAILED "))
    return {"fault": fault, "target": target, "exit_code": result.returncode, "failed": failed}


def clean_only(json_path: Path | None, workers: int, timeout: float) -> int:
    """Run both catalogs against the app as it is on disk, with no fault planted. scripts/break_it.py calls this."""
    app, critical = fault_runner.red_sets([(fault_runner.red_checks, frozenset()), (red_critical_checks, frozenset())], workers, timeout)
    red = {**app, **critical}
    checks = len(ALL_CHECKS) + len(CRITICAL_CHECKS)
    for name in sorted(red):
        print(f"{name}: {shorten(red[name][0], ROW_WIDTH - columns(name) - 2)}")
    if not red:
        print(f"Clean app: all {checks} checks pass.")
    if json_path is not None:
        report = {"clean_app_passes": not red, "checks": checks, "red": red}
        json_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return 1 if red else 0


def critical_section(red: dict[frozenset[str], Red]) -> tuple[bool, dict[str, object]]:
    """The critical-value table from the clean app's red checks and each fault's; (all caught as listed, the report)."""
    print("\nCritical-value escalation (tests/api/critical_checks.py)")
    clean = red[frozenset()]
    if clean:
        print(f"Clean app already fails: {', '.join(clean)}")
        return False, {"clean_app_passes": False, "faults": []}
    print(f"Clean app: all {len(CRITICAL_CHECKS)} critical checks pass.\n")
    ok, results = fault_table(CRITICAL_FAULTS, CRITICAL_CATCHES, red.__getitem__)
    return ok, {"clean_app_passes": True, "faults": results}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Plant each known bug and show which check catches it.")
    parser.add_argument("--json", type=Path, help="also write results to this file")
    parser.add_argument("--critical", action="store_true", help="also plant each critical-value fault")
    parser.add_argument("--critical-json", type=Path, help="also write the critical-value faults' results to this file")
    parser.add_argument("--pytest-level", action="store_true", help="also run pytest with the fault release/criteria.toml names planted, and require it to go red")
    parser.add_argument("--criteria", type=Path, default=ROOT / "release" / "criteria.toml")
    parser.add_argument("--clean-only", action="store_true", help="run the checks once with no fault planted and stop; exit code 1 if any check is red")
    parser.add_argument("--serial", action="store_true", help="run every planting in this process, one after another, so a debugger or a print sees it")
    args = parser.parse_args(argv)
    workers = 1 if args.serial else fault_runner.default_workers()
    try:
        timeout = fault_runner.planting_timeout(os.environ)
        planted = pytest_level_config(args.criteria) if args.pytest_level and not args.clean_only else None
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    try:
        return clean_only(args.json, workers, timeout) if args.clean_only else plant_and_report(args, workers, timeout, planted)
    except fault_runner.PlantingFailed as exc:
        print(f"A planting failed, so no table is printed: {exc}", file=sys.stderr)
        return 1


def plant_and_report(args: argparse.Namespace, workers: int, timeout: float, planted: tuple[str, str] | None) -> int:
    """Plant each fault alone, print the tables, write the reports `args` asks for; 0 when every fault was caught as listed."""
    critical_red: dict[frozenset[str], Red] | None = None
    if args.critical or args.critical_json is not None:
        # A critical run takes several times as long as an app run, so the critical catalog goes to the pool first.
        catalogs = [(red_critical_checks, CRITICAL_FAULTS), (fault_runner.red_checks, KNOWN_FAULTS)]
        critical_red, app_red = fault_runner.plant_each_alone(catalogs, workers, timeout)
    else:
        [app_red] = fault_runner.plant_each_alone([(fault_runner.red_checks, KNOWN_FAULTS)], workers, timeout)
    clean = app_red[frozenset()]
    if clean:
        print(f"Clean app already fails: {', '.join(clean)}")
        return 1
    print(f"Clean app: all {len(ALL_CHECKS)} checks pass. Now each of the {len(KNOWN_FAULTS)} app faults is planted alone and the checks run again.\n")
    ok, results = fault_table(KNOWN_FAULTS, CATCHES, app_red.__getitem__)
    if critical_red is not None:
        critical_ok, critical = critical_section(critical_red)
        ok &= critical_ok
        if args.critical_json:
            args.critical_json.write_text(json.dumps(critical, indent=2), encoding="utf-8")
    report: dict[str, object] = {"clean_app_passes": True, "faults": results}
    if planted is not None:
        run = pytest_level(*planted)
        failed = run["failed"]
        went_red = run["exit_code"] == 1 and isinstance(failed, list) and bool(failed)
        ok &= went_red
        report["pytest_level"] = run
        if went_red and isinstance(failed, list):
            print(f"pytest on {planted[1]} with {planted[0]} planted: exit code 1, {len(failed)} failed, first {failed[0]}")
        else:
            print(f"pytest on {planted[1]} with {planted[0]} planted did NOT go red: exit code {run['exit_code']}")
    if args.json:
        args.json.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
