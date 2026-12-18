"""Plant each multi-service fault in turn and record which checks catch it and the first problem they report.

    python -m services.fault_demo                                   # table only
    python -m services.fault_demo --json services-fault-demo.json   # also the release-check input

Gateway faults run in process against tests/services/checks.py. Imaging faults run the .NET
xUnit suite with IMAGING_FAULTS set and read the failing tests from its TRX; those checks are
named dotnet:<Class>.<Method>, and their problem is the failure message in the TRX. The table and the
JSON come from quality/fault_table.py, as scripts/fault_demo.py's do, so the release check's
planted-fault rule can read the JSON with tests.services.test_service_faults:CATCHES.
Exit 1 if the clean services fail, or a fault is caught by other checks than CATCHES lists.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from quality.fault_table import fault_table  # noqa: E402
from services import results_reader  # noqa: E402
from services.gateway.faults import GATEWAY_FAULTS, IMAGING_FAULTS  # noqa: E402
from tests.services.checks import ALL_CHECKS  # noqa: E402
from tests.services.test_service_faults import CATCHES  # noqa: E402

SOLUTION = ROOT / "services" / "imaging-dotnet" / "Imaging.sln"


def dotnet() -> str:
    found = shutil.which("dotnet") or str(Path.home() / ".dotnet" / "dotnet")
    if not Path(found).exists():
        raise RuntimeError("dotnet not found on PATH or in ~/.dotnet")
    return found


def dotnet_env(fault: str) -> dict[str, str]:
    env = {**os.environ, "TMPDIR": os.environ.get("TMPDIR") or "/tmp/", "DOTNET_CLI_TELEMETRY_OPTOUT": "1", "DOTNET_NOLOGO": "1", "IMAGING_FAULTS": fault}
    env.pop("IMAGING_VERIFICATION_OUT", None)  # a planted run must not overwrite the clean verification record
    return env


def check_name(case: results_reader.Case) -> str:
    """dotnet:<Class>.<Method>, without the namespace or theory arguments."""
    cls = case.classname.rsplit(".", 1)[-1]
    return f"dotnet:{cls}.{re.sub(r'[(].*$', '', case.name)}"


def red_dotnet(fault: str, binary: str) -> dict[str, list[str]]:
    """Each .NET test that failed with IMAGING_FAULTS=`fault`, with the failure message of each of its cases."""
    with tempfile.TemporaryDirectory(prefix="svc-faults-") as tmp:
        cmd = [binary, "test", str(SOLUTION), "--no-build", "--logger", "trx;LogFileName=run.trx", "--results-directory", tmp]
        subprocess.run(cmd, env=dotnet_env(fault), capture_output=True, text=True, check=False)
        trx = Path(tmp) / "run.trx"
        if not trx.exists():
            raise RuntimeError(f"dotnet test wrote no TRX with IMAGING_FAULTS={fault!r}")
        red: dict[str, list[str]] = {}
        for case in results_reader.read_trx(trx):
            if case.outcome == results_reader.FAILED:
                red.setdefault(check_name(case), []).append(case.message or f"{case.full_name} failed with no message in the TRX")
        return red


def red_python(faults: frozenset[str]) -> dict[str, list[str]]:
    """Each gateway check that went red with `faults` planted, with its problems."""
    red = {name: check(faults) for name, check in ALL_CHECKS.items()}
    return {name: problems for name, problems in red.items() if problems}


def red_checks(faults: frozenset[str], binary: str) -> dict[str, list[str]]:
    """The red checks with one fault planted: an imaging fault runs the .NET suite, a gateway fault the gateway checks."""
    imaging = faults & IMAGING_FAULTS
    return red_dotnet(",".join(sorted(imaging)), binary) if imaging else red_python(faults)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Plant each multi-service fault and show which checks catch it.")
    parser.add_argument("--json", type=Path)
    args = parser.parse_args(argv)
    binary = dotnet()
    build = subprocess.run([binary, "build", str(SOLUTION), "-v", "quiet", "-nologo"], env=dotnet_env(""), capture_output=True, text=True, check=False)
    if build.returncode != 0:
        print(build.stdout[-2000:] + build.stderr[-2000:], file=sys.stderr)
        return 2
    clean = sorted({**red_python(frozenset()), **red_dotnet("", binary)})
    if clean:
        print(f"Clean services already fail: {', '.join(clean)}")
        return 1
    print(f"Clean services: {len(ALL_CHECKS)} gateway checks and the .NET suite pass.\n")
    ok, results = fault_table(GATEWAY_FAULTS | IMAGING_FAULTS, CATCHES, lambda faults: red_checks(faults, binary))
    if args.json:
        args.json.write_text(json.dumps({"clean_app_passes": True, "faults": results}, indent=2), encoding="utf-8")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
