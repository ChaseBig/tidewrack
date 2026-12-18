"""Run HL7's own FHIR validator over every Bundle the export writes, and the UCUM library it ships over every UCUM code.

    python -m quality.fhir_hl7 --download   # once: fetch the pinned jar and check its sha256 (make fhir-validator)
    python -m quality.fhir_hl7              # validate (make fhir-validate-hl7)

quality.fhir_validate is the check that needs Python alone. This is the second opinion from the reference
implementation: the R4 StructureDefinitions with their invariants, the extension and CodeSystem definitions in
generator/fhir_definitions, required bindings to code systems it holds, and reference resolution. It runs with no
terminology server (`-tx n/a`), so it cannot check a UCUM code; quality/fhir_r4/UcumCheck.java asks the UCUM library
and ucum-essence.xml inside the same jar about each code, and this module requires every code the export may write to
be valid and every printed unit the export rewrites to be invalid. Each SNOMED CT answer the export writes is looked up
in SNOMED International's Global Patient Set, which the HL7 terminology package carries, and the report's LOINC display
in the R4 core package. On its first run the validator downloads those packages into ~/.fhir/packages.

Without Java this says so and exits 0: the Python validation does not need it. A jar that is missing or whose sha256
differs from the pin is refused. Errors fail the run; warnings are counted by message and printed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any, Iterable, Mapping

from generator.fhir import LAB_REPORT_LOINC, SNOMED_ANSWERS, dumps
from quality.fhir_validate import DEFINITIONS, HERE, corpus, listed_codes

VERSION = "6.7.10"
SHA256 = "48c11cff26071d99fae04ca4337ebcb6bad8313193efa6c09b286b4ec5f27df5"
URL = f"https://github.com/hapifhir/org.hl7.fhir.core/releases/download/{VERSION}/validator_cli.jar"
JAR = Path(__file__).resolve().parent.parent / ".fhir-validator" / f"validator_cli-{VERSION}.jar"
# Each UCUM list with the side its codes must be on: valid, or invalid.
UCUM_LISTS = ((HERE / "ucum-codes.txt", True), (HERE / "invalid-printed-units.txt", False))
PACKAGES = Path.home() / ".fhir" / "packages"
# SNOMED International's Global Patient Set, in the HL7 terminology package the validator downloads on its first run.
GPS = PACKAGES / "hl7.terminology.r4#6.2.0" / "package" / "ValueSet-snomed-intl-gps.json"
# The LOINC document types, in the R4 core package the validator downloads on its first run; it lists 11502-2.
DOCUMENT_TYPES = PACKAGES / "hl7.fhir.r4.core#4.0.1" / "package" / "ValueSet-c80-doc-typecodes.json"
_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_CODE = re.compile(r"code '[^']*'")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def download() -> int:
    """Fetch the pinned jar once. A download whose sha256 differs from the pin is deleted and refused."""
    if JAR.exists() and _sha256(JAR) == SHA256:
        print(f"{JAR} is already there, sha256 as pinned")
        return 0
    JAR.parent.mkdir(parents=True, exist_ok=True)
    part = JAR.with_suffix(".part")
    try:
        urllib.request.urlretrieve(URL, part)
    except OSError as exc:
        print(f"could not download {URL}: {exc}", file=sys.stderr)
        return 1
    got = _sha256(part)
    if got != SHA256:
        part.unlink()
        print(f"{URL} has sha256 {got}, not the pinned {SHA256}; refused", file=sys.stderr)
        return 1
    part.rename(JAR)
    print(f"downloaded {JAR}, sha256 as pinned")
    return 0


def _issues(outcome_file: Path) -> list[dict[str, Any]]:
    loaded = json.loads(outcome_file.read_text(encoding="utf-8"))
    outcomes = [e["resource"] for e in loaded["entry"]] if loaded["resourceType"] == "Bundle" else [loaded]
    return [issue for outcome in outcomes for issue in outcome.get("issue", [])]


def _summary(issues: list[dict[str, Any]], severity: str) -> Counter[str]:
    """Issues of one severity counted by message, with ids and codes taken out so like messages count together."""
    return Counter(
        _CODE.sub("code X", _ID.sub("<id>", issue.get("details", {}).get("text", "")))
        for issue in issues
        if issue["severity"] == severity
    )


def _validate_bundles(java: str, folder: Path) -> int:
    written = []
    for number, (_, bundle) in enumerate(corpus(), start=1):
        path = folder / f"bundle-{number:03d}.json"
        path.write_text(dumps(bundle), encoding="utf-8")
        written.append(str(path))
    outcome = folder / "outcome.json"
    command = [java, "-jar", str(JAR), *written, "-version", "4.0.1", "-tx", "n/a", "-ig", str(DEFINITIONS), "-output", str(outcome)]
    run = subprocess.run(command, capture_output=True, text=True, check=False)
    if not outcome.exists():
        print(run.stdout[-4000:], run.stderr[-4000:], sep="\n", file=sys.stderr)
        print(f"the HL7 validator exited {run.returncode} and wrote no outcome", file=sys.stderr)
        return 1
    issues = _issues(outcome)
    errors, warnings = _summary(issues, "error") + _summary(issues, "fatal"), _summary(issues, "warning")
    for label, counted in (("error", errors), ("warning", warnings)):
        for message, count in counted.most_common():
            print(f"{label} x{count}: {message}")
    print(f"HL7 validator {VERSION}: {len(written)} Bundles, {sum(errors.values())} errors, {sum(warnings.values())} warnings")
    return 1 if errors else 0


def _check_ucum(java: str) -> int:
    """Each code on ucum-codes.txt must be valid UCUM and each printed unit on invalid-printed-units.txt invalid, as the
    UCUM library inside the jar answers through UcumCheck.java."""
    must_be_valid = {code: valid for path, valid in UCUM_LISTS for code in listed_codes(path)}
    command = [java, "-cp", str(JAR), str(HERE / "UcumCheck.java"), *must_be_valid]
    run = subprocess.run(command, capture_output=True, text=True, check=False)
    if run.returncode != 0:
        print(run.stdout[-4000:], run.stderr[-4000:], sep="\n", file=sys.stderr)
        print(f"UcumCheck.java exited {run.returncode}, so no UCUM code was checked", file=sys.stderr)
        return 1
    return _judge_ucum(run.stdout, must_be_valid)


def _judge_ucum(answer: str, must_be_valid: Mapping[str, bool]) -> int:
    """1 when a code is on the wrong side of `answer` (UcumCheck.java's output), or `answer` leaves it out."""
    said: dict[str, tuple[bool, str]] = {}
    for line in answer.splitlines():
        verdict, _, rest = line.partition("\t")
        if not rest:
            print(line)
            continue
        code, _, reason = rest.partition("\t")
        said[code] = (verdict == "valid", reason)
    wrong = 0
    for code, valid in must_be_valid.items():
        found = said.get(code)
        right = found is not None and found[0] == valid
        if not right:
            wrong += 1
        answered = "no answer" if found is None else "valid" if found[0] else f"invalid ({found[1]})"
        print(f"{'ok   ' if right else 'WRONG'} UCUM {code!r} must be {'valid' if valid else 'invalid'}: {answered}")
    print(f"{wrong} UCUM code(s) on the wrong side" if wrong else "every UCUM code is on its side")
    return 1 if wrong else 0


def _value_set_terms(value_set: Path) -> dict[str, str]:
    """The display of each concept a ValueSet's compose lists, by code."""
    listed = json.loads(value_set.read_text(encoding="utf-8"))
    return {c["code"]: c["display"] for part in listed["compose"]["include"] for c in part.get("concept", [])}


def _check_displays(system: str, value_set: Path, displays: Iterable[tuple[str, str]], suffix: str = "") -> int:
    """1 when a (code, display) the export writes is not in `value_set` with that display, once `suffix` is taken off
    the ValueSet's display."""
    if not value_set.exists():
        print(f"{value_set} is missing: the validator downloads it on its first run", file=sys.stderr)
        return 1
    terms = _value_set_terms(value_set)
    wrong = 0
    for code, display in sorted(displays):
        found = terms.get(code)
        right = found is not None and found.removesuffix(suffix) == display
        if not right:
            wrong += 1
        print(f"{'ok   ' if right else 'WRONG'} {system} {code} {display!r}: {value_set.name} has {found!r}")
    return 1 if wrong else 0


def _check_snomed() -> int:
    """Each SNOMED CT answer the export writes must be in the Global Patient Set, with a display that is its term there."""
    return _check_displays("SNOMED CT", GPS, SNOMED_ANSWERS.values(), " (qualifier value)")


def _check_loinc() -> int:
    """The report's LOINC display must be the one HL7's R4 core package lists for its code."""
    return _check_displays("LOINC", DOCUMENT_TYPES, [LAB_REPORT_LOINC])


def validate() -> int:
    java = shutil.which("java")
    if java is None:
        print("Java is not installed, so the HL7 validator step did not run; `make fhir-validate` needs Python alone")
        return 0
    if not JAR.exists():
        print(f"{JAR} is missing; run `make fhir-validator` once to download it", file=sys.stderr)
        return 2
    if _sha256(JAR) != SHA256:
        print(f"{JAR} does not have the pinned sha256 {SHA256}; delete it and run `make fhir-validator`", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="fhir-hl7-") as folder:
        bundles_status = _validate_bundles(java, Path(folder))
    return max(bundles_status, _check_ucum(java), _check_snomed(), _check_loinc())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fhir_hl7", description="Validate the FHIR R4 export with the HL7 validator.")
    parser.add_argument("--download", action="store_true", help="fetch the pinned validator jar and stop")
    args = parser.parse_args(argv)
    return download() if args.download else validate()


if __name__ == "__main__":
    sys.exit(main())
