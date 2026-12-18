"""Run datagen end to end on this repo's own synthetic members, with controls that must fail.

    python scripts/datagen_demo.py            # 20 generated documents, seed 7
    python scripts/datagen_demo.py -n 50 --seed 3 --out-dir /tmp/datagen --verbose

Reads each seeded member's requisitions from the app in process, infers one schema from
them, generates new documents from that schema and three stated hints, and checks every
generated document four ways:

- against the inferred schema (datagen.check.conforms),
- against the API's own response model, contracts.member_app.Requisition, which was written
  by hand from the member app's shape and not inferred from these samples,
- its results and biomarkers against the samples', read with the answer key's own parser
  (scripts/datagen_results.py): shapes, flags and the share out of range; each result's
  catalog combination, unit, words, censored straddling, the patient's sex, and the spread
  of its numbers,
- for any sample value or sample row copied into the output (datagen.check).

Then it plants one fault per control in a copy of a generated document. A control is
caught when the check meant for it reports the fault at the planted place. Each run also
moves the report to another place, gives it another sample field, or leaves it to one check
alone, and none of those may count: the attribution is re-checked on every run, so a judge
loosened later fails the demo, not only a unit test. Each comparison of results has a
control of its own as well. Last, it counts the seeded members that exercise each scenario
in generator/scenarios.py: that describes the samples, not datagen's output. A result is
held when the answer key holds it for a clinician (docs/critical-values.md) and the member
view did not serve it. A scenario every result of which is held is in no sample by design:
it is reported as held, not as missing. The hold is measured both ways, each on a line of
its own that fails the run: a result the answer key holds that the member view served, and a
result the member view left out that the answer key does not hold and the results record
does not hide.

Exit code 1 if a generated document fails a check, a comparison of results is off, a
control is not caught, a scenario is exercised by no seeded member and not held, the member
view served a result the answer key holds, or it left out one with no hold; 2 if a step
cannot run.

The samples here are synthetic. With samples from actual members, keep the sample files and
the inferred schema outside the repo (see datagen/__main__.py).
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# The result comparisons live beside this script (datagen_results.py); a test loads this file by path, so the folder is not on the path by itself.
sys.path.insert(0, str(ROOT / "scripts"))

from datagen_results import (  # noqa: E402
    OUT_OF_RANGE,
    ControlOutcome,
    placement,
    result_report,
    result_rows,
    result_texts,
    run_result_controls,
    sample_words,
    say_results,
)
from fastapi.testclient import TestClient  # noqa: E402
from pydantic import ValidationError  # noqa: E402

from app.main import create_app  # noqa: E402
from app.store import seeded_store  # noqa: E402
from contracts.member_app import validate_requisitions  # noqa: E402
from datagen.check import COMPARED_AS, ROW_FIELDS, Leak, Protection, Unprotected, conforms, declared_values, describe, protect  # noqa: E402
from datagen.generate import apply_hints, generate_documents  # noqa: E402
from datagen.infer import infer_schema  # noqa: E402
from datagen.shapes import CENSORED, NUMBER, WORD, shape_of  # noqa: E402
from generator.scenarios import Scenario  # noqa: E402

# One line each, under 160 characters; the numbers are attempts in tests/datagen/test_leak_attempts.py.
LEAK_MISSES = (
    "leak check misses these, each shown by a numbered attempt in tests/datagen/test_leak_attempts.py: a value split across fields (attempt 5);",
    "  base64, hex or reversed text (attempts 23, 24, 25); a value under 4 characters (attempt 29); a spelled-out local time on another UTC day (attempt 58);",
    "  look-alike letters (attempt 72); a visit time moved whole weeks (attempt 73); a real visit's time of day on another day (attempt 74);",
    "  an abbreviation 2+ letters off (attempt 79); an id one character off inside a word (attempt 80) or under 7 characters (attempt 81)",
)
CONTRACT_LIMITS = "it reads no value, allows extra fields, stops at the first failing requisition"
DOC_SECTION = 'terms and limits explained in docs/test-plan.md, section "What `make datagen-demo` checks, and what its checks miss"'
EXIT_RULE = "exit 1: a failed schema, contract or result check, a copy, an uncaught control, a missing scenario, a result wrongly served or left out; 2 if a step can't run"
# The control printed in full by default: reviewed planted as a string, which both the schema check and the API contract report.
SHOWN_CONTROL = 3
# The longest line the demo prints by default, so a reader sees each without wrapping.
LINE_LIMIT = 160
FRESH_ID = "0000000a-000b-4a00-8b00-0000c0000000"
# A result value no seeded member has, for the row rule's fixture (row_rule_fault).
FIXTURE_RESULT = "27.531"
STATUS = "$[].status"
LAB_CODE = "$[].visits[].biomarkerResults[].biomarkerLabCodes[].externalCode"
SERVICE_TIME = "$[].visits[].biomarkerResults[].dateOfService"
# The lab code inside a result names the same test as the result's own code, and a result's
# time of service is its visit's time. Inference draws each field on its own, so these are
# hints: the judgment a person adds (datagen/generate.py).
LINK_HINTS = {
    LAB_CODE: {"ref": "$[].visits[].biomarkerResults[].questBiomarkerId", "within": "$[].visits[].biomarkerResults[]"},
    SERVICE_TIME: {"ref": "$[].visits[].visitDate", "within": "$[].visits[]"},
}
HINT_READS = {STATUS: "status is one the samples show", LAB_CODE: "lab code = questBiomarkerId", SERVICE_TIME: "dateOfService = visitDate"}


@dataclass(frozen=True)
class Seeded:
    """The seeded members' requisitions as the app serves them; from the answer key, each result's scenario and the results held for a clinician; and the results the results record hides."""

    samples: list[Any]
    scenarios: list[dict[str, str]]
    held: list[frozenset[str]]
    hidden: list[frozenset[str]]


@dataclass(frozen=True)
class ScenarioCount:
    """One generator scenario across the seeded members."""

    members: int  # members with a served result built for it
    served: int  # served results built for it
    held: int  # results built for it that the answer key holds for a clinician and the member view did not serve
    built: int  # results built for it
    served_though_held: int  # results built for it that the answer key holds for a clinician and the member view served
    left_out_though_not_held: int  # results built for it that the member view did not serve, the answer key does not hold and the results record does not hide

    @property
    def held_by_design(self) -> bool:
        """Every result built for it is held and was not served, so no member exercises it, by design."""
        return 0 < self.held == self.built


@dataclass(frozen=True)
class ContractError:
    """One way a document breaks contracts.member_app.Requisition: where and what kind, never the value."""

    document: int
    location: tuple[str, ...]
    kind: str

    @property
    def field(self) -> str:
        """The field the error names: the last part of the location, empty for the whole payload."""
        return self.location[-1] if self.location else ""

    def __str__(self) -> str:
        where = ".".join(self.location)
        return f"document {self.document}: {where}: {self.kind}" if where else f"document {self.document}: {self.kind}"


@dataclass(frozen=True)
class Report:
    """What the three checks said about one planted document."""

    leaks: tuple[Leak, ...]
    schema: tuple[str, ...]
    contract: tuple[ContractError, ...]


@dataclass(frozen=True)
class Expected:
    """Where a control's fault must be reported, by each check meant for it."""

    leak_at: Optional[tuple[str, str]] = None
    schema_at: Optional[str] = None
    contract_at: Optional[str] = None
    # Two faults on one result object are reported at the same schema path; what the line says tells them apart.
    schema_says: str = ""

    def seen_in(self, report: Report) -> bool:
        """Every check meant for the fault reports it at the planted place."""
        leak = self.leak_at is None or any(x.path == self.leak_at[0] and self.leak_at[1] in x.sample_fields for x in report.leaks)
        schema = self.schema_at is None or any(line.startswith(self.schema_at + ":") and self.schema_says in line for line in report.schema)
        contract = self.contract_at is None or any(error.field == self.contract_at for error in report.contract)
        return leak and schema and contract

    def decoys(self, report: Report) -> list[tuple[str, Report]]:
        """The report changed so it no longer shows the fault where it was planted. None of them may count as caught."""
        out: list[tuple[str, Report]] = []
        if self.leak_at:
            out.append(("a leak at another path", replace(report, leaks=tuple(replace(x, path=x.path + ".other") for x in report.leaks))))
            out.append(("a leak from another sample field", replace(report, leaks=tuple(replace(x, sample_fields=("other",)) for x in report.leaks))))
            out.append(("no leak report", replace(report, leaks=())))
        if self.schema_at:
            out.append(("a schema line at another path", replace(report, schema=tuple("$.other" + line[1:] for line in report.schema))))
            out.append(("no schema line", replace(report, schema=())))
        if self.schema_says:
            reworded = tuple(line.replace(self.schema_says, "other") for line in report.schema)
            out.append(("a schema line saying something else", replace(report, schema=reworded)))
        if self.contract_at:
            moved = tuple(replace(error, location=error.location + ("other",)) for error in report.contract)
            out.append(("a contract line for another field", replace(report, contract=moved)))
            out.append(("no contract line", replace(report, contract=())))
        return out

    def describe(self) -> str:
        parts = []
        if self.leak_at:
            parts.append(f"leak check at {self.leak_at[0]}, sample field {self.leak_at[1]}")
        if self.schema_at:
            parts.append(f"schema check at {self.schema_at}" + (f" saying '{self.schema_says}'" if self.schema_says else ""))
        if self.contract_at:
            parts.append(f"API contract at {self.contract_at}")
        return "; ".join(parts)


Plant = Callable[[Any], None]


@dataclass(frozen=True)
class Fault:
    """One control: what is planted in a copy of a generated document, and where the checks must report it."""

    name: str
    plant: Plant
    expected: Expected
    # The leak check to judge with, when not the one built from the seeded members.
    against: Optional[Protection] = None


def judge(expected: Expected, report: Report) -> tuple[bool, str]:
    """Caught when the report shows the fault where it was planted and no decoy of the report would."""
    if not expected.seen_in(report):
        counts = f"{len(report.leaks)} leaks, {len(report.schema)} schema lines, {len(report.contract)} contract lines"
        return False, f"wanted {expected.describe()}; got {counts}"
    accepted = [label for label, decoy in expected.decoys(report) if expected.seen_in(decoy)]
    if accepted:
        return False, f"the judge also counts {', '.join(accepted)}"
    return True, expected.describe()


@dataclass
class DemoResult:
    generated: int
    schema_problems: list[str] = field(default_factory=list)
    contract_errors: list[ContractError] = field(default_factory=list)
    contract_failures: int = 0
    results_off: list[str] = field(default_factory=list)
    copied: list[Leak] = field(default_factory=list)
    controls: list[ControlOutcome] = field(default_factory=list)
    missing_scenarios: list[str] = field(default_factory=list)
    served_though_held: int = 0
    left_out_though_not_held: int = 0

    @property
    def failed(self) -> bool:
        return bool(
            self.schema_problems
            or self.contract_failures
            or self.results_off
            or self.copied
            or not all(c.caught for c in self.controls)
            or self.missing_scenarios
            or self.served_though_held
            or self.left_out_though_not_held
        )


def verdict_line(result: DemoResult) -> str:
    """The last line: PASS or FAIL, then every count that decides which. The controls pass when all are caught; every other count passes at 0."""
    caught = sum(1 for control in result.controls if control.caught)
    return (
        f"{'FAIL' if result.failed else 'PASS'}: {result.generated} documents: {len(result.schema_problems)} schema problems, "
        f"{result.contract_failures} contract failures, {len(result.results_off)} results off, {len(result.copied)} copies; "
        f"{caught}/{len(result.controls)} controls; {len(result.missing_scenarios)} scenarios missing; "
        f"{result.served_though_held} held results served, {result.left_out_though_not_held} left out"
    )


def seeded() -> Seeded:
    """Each seeded member's requisitions and answer key. Raises RuntimeError on a non-200 answer."""
    store = seeded_store()
    client = TestClient(create_app(store))
    samples: list[Any] = []
    scenarios: list[dict[str, str]] = []
    held: list[frozenset[str]] = []
    hidden: list[frozenset[str]] = []
    for member_id in store.ids():
        response = client.get(f"/members/{member_id}/requisitions", headers={"X-Member-Id": member_id})
        if response.status_code != 200:
            raise RuntimeError(f"GET requisitions for a seeded member answered {response.status_code}")
        samples.append(response.json())
        record = store.get(member_id)
        if record is None:
            raise RuntimeError("a listed member is missing from the store")
        scenarios.append({e.result_id: e.scenario for e in record.expectations})
        held.append(frozenset(e.result_id for e in record.expectations if e.held))
        hidden.append(frozenset(record.hidden_result_ids))
    if not samples:
        raise RuntimeError("the seeded store has no members")
    return Seeded(samples, scenarios, held, hidden)


def served_result_ids(sample: Any) -> list[str]:
    return [row["id"] for row in result_rows([sample])]


def example_rows(documents: list[Any], words: set[str]) -> list[dict[str, Any]]:
    """The first generated result of each kind: a number inside its range, one outside, a censored value, a word."""
    shown: dict[tuple[str, Any], dict[str, Any]] = {}
    for row in result_rows(documents):
        value = row.get("testResult")
        if not isinstance(value, str):
            continue
        shape = shape_of(value, words)
        kind = (shape, row.get("testResultOutOfRange") if shape == NUMBER else None)
        if shape in (NUMBER, CENSORED, WORD) and kind not in shown:
            shown[kind] = row
    order = [(NUMBER, False), (NUMBER, True), (CENSORED, None), (WORD, None)]
    return [shown[kind] for kind in order if kind in shown]


def lab_flag_words(row: dict[str, Any]) -> str:
    """What the lab's out-of-range flag says. The lab leaves the flag false on a result it cannot call, so false reads
    "in range" only where the answer key can place the result: "<70.8" against "65 - 99" may be 68 or 40."""
    flag = row.get("testResultOutOfRange")
    if flag is None:
        return "no flag"
    if flag:
        return "flagged out of range"
    out_of_range = OUT_OF_RANGE.get(placement(row))  # None where the answer key makes no call either
    if out_of_range is None:
        return "lab made no call"
    return "not flagged, though its range puts it out of range" if out_of_range else "in range"


def describe_result(row: dict[str, Any]) -> str:
    """One result as a lab report line: biomarker, value and unit, range, and what the out-of-range flag says."""
    unit = row.get("measurementUnits") or "(no unit)"
    return f"{row.get('biomarkerName')} = {row.get('testResult')} {unit}; range {row.get('questReferenceRange') or '(none)'}; {lab_flag_words(row)}"


def unit_note(row: dict[str, Any], sample_rows: list[dict[str, Any]]) -> str:
    """For an example with no unit: how many of the samples' results for its biomarker also have none."""
    if row.get("measurementUnits"):
        return ""
    same = [r for r in sample_rows if r.get("biomarkerName") == row.get("biomarkerName")]
    bare = sum(1 for r in same if not r.get("measurementUnits"))
    return f"; the samples give no unit in {bare} of {len(same)} {row.get('biomarkerName')} results"


def _requisitions(document: Any) -> list[dict[str, Any]]:
    return [req for req in document if isinstance(req, dict)] if isinstance(document, list) else []


def _email_is_name(req: dict[str, Any]) -> bool:
    """The email's local part is first.last name, as every sample's is."""
    found = req.get("patient")
    patient: dict[str, Any] = found if isinstance(found, dict) else {}
    found = patient.get("patientContactInfo")
    contact: dict[str, Any] = found if isinstance(found, dict) else {}
    email, first, last = contact.get("email"), patient.get("fname"), patient.get("lname")
    return all(isinstance(x, str) for x in (email, first, last)) and str(email).split("@")[0] == f"{first}.{last}".lower()


def _status_fits_reviewed(req: dict[str, Any]) -> bool:
    """Status REVIEWED exactly when the reviewed flag is true, as in every sample."""
    return (req.get("status") == "REVIEWED") == (req.get("reviewed") is True)


def agreeing(documents: list[Any], agrees: Callable[[dict[str, Any]], bool]) -> int:
    """Documents with one or more requisitions in which every requisition agrees."""
    return sum(1 for document in documents if _requisitions(document) and all(agrees(req) for req in _requisitions(document)))


def not_kept(samples: list[Any], documents: list[Any]) -> list[str]:
    """What generation does not keep across fields, counted in the output and in the samples."""
    n, m = len(documents), len(samples)
    return [
        f"not kept: each field is drawn on its own, so the email is the patient's first.last name in {agreeing(documents, _email_is_name)} of {n} documents "
        f"(samples {agreeing(samples, _email_is_name)} of {m})",
        f"  and status is REVIEWED exactly when reviewed is true in {agreeing(documents, _status_fits_reviewed)} of {n} "
        f"(samples {agreeing(samples, _status_fits_reviewed)} of {m}); every visit falls on one day, as in the samples",
    ]


def counted(count: int, noun: str) -> str:
    """The count with its noun in the singular for one: "1 result", "44 results"."""
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def row_rule_adds(samples: list[Any], protection: Protection) -> str:
    """What the row rule protects that the value rule does not, on these samples.

    That is the member-specific values of sample rows that are not protected alone, and the
    result values one sample alone holds.
    """
    only_in_rows = {norm for row in protection.rows for norm in row.values if norm not in protection.alone}
    held_by: dict[str, set[int]] = defaultdict(set)
    for n, sample in enumerate(samples):
        for text in result_texts(result_rows([sample])):
            held_by[text].add(n)
    one_sample = sum(1 for documents in held_by.values() if len(documents) == 1)
    adds = "nothing beyond the value rule" if not only_in_rows else f"{counted(len(only_in_rows), 'value')} the value rule leaves"
    return (
        f"leak check: on these samples the row rule adds {adds} ({one_sample} of {len(held_by)} testResult values are member-specific); "
        "control 18 tests it on a fixture"
    )


def scenario_counts(data: Seeded) -> dict[str, ScenarioCount]:
    """Each scenario in generator/scenarios.py across the seeded members: the answer key's results set against what the member view served."""
    counts: dict[str, ScenarioCount] = {}
    for scenario in Scenario:
        members = served = held = built = served_though_held = left_out_though_not_held = 0
        for sample, answer, withheld, hidden in zip(data.samples, data.scenarios, data.held, data.hidden, strict=True):
            served_ids = served_result_ids(sample)
            hits = sum(1 for rid in served_ids if answer.get(rid) == scenario.value)
            ids = [rid for rid, name in answer.items() if name == scenario.value]
            members += 1 if hits else 0
            served += hits
            held += sum(1 for rid in ids if rid in withheld and rid not in served_ids)
            built += len(ids)
            served_though_held += sum(1 for rid in ids if rid in withheld and rid in served_ids)
            left_out_though_not_held += sum(1 for rid in ids if rid not in withheld and rid not in served_ids and rid not in hidden)
        counts[scenario.value] = ScenarioCount(members, served, held, built, served_though_held, left_out_though_not_held)
    return counts


def missing_scenarios(counts: dict[str, ScenarioCount]) -> list[str]:
    """Scenarios no seeded member exercises for a reason other than the hold: a case the samples lack by accident."""
    return [name for name, count in counts.items() if count.members == 0 and not count.held_by_design]


def held_scenarios(counts: dict[str, ScenarioCount]) -> list[str]:
    """Scenarios no seeded member exercises because every result built for them is held: held and not served, so no member has one."""
    return [name for name, count in counts.items() if count.held_by_design]


def served_though_held(counts: dict[str, ScenarioCount]) -> int:
    """Results the answer key holds for a clinician that the member view served all the same."""
    return sum(count.served_though_held for count in counts.values())


def left_out_though_not_held(counts: dict[str, ScenarioCount]) -> int:
    """Results the member view left out with no reason: the answer key does not hold them and the results record does not hide them."""
    return sum(count.left_out_though_not_held for count in counts.values())


def status_hint(samples: list[Any]) -> dict[str, dict[str, Any]]:
    """The requisition status takes the values the samples show.

    Inference stores no text value seen only once (it could be personal), so without this hint a
    status only one member shows is drawn as random words. The seeded samples show each status in
    two or more members; the hint keeps the schema right for samples that do not.
    """
    statuses = sorted({req["status"] for sample in samples for req in sample})
    return {STATUS: {"type": "string", "enum": statuses}}


def contract_errors(document: Any, n: int) -> list[ContractError]:
    """Each error the API contract reports for one generated document."""
    try:
        validate_requisitions(document)
    except TypeError as exc:
        return [ContractError(n, (), str(exc))]
    except ValidationError as exc:
        return [ContractError(n, tuple(str(part) for part in err["loc"]), err["type"]) for err in exc.errors()]
    return []


def _first_result(document: Any) -> dict[str, Any]:
    return document[0]["visits"][0]["biomarkerResults"][0]


def faults(sample: Any) -> list[Fault]:
    """One fault per control, each made from the first sample the way a pipeline would copy it or break the shape."""
    requisition = sample[0]
    visit = requisition["visits"][0]
    result = visit["biomarkerResults"][0]
    contact = requisition["patient"]["patientContactInfo"]
    phone = "+1" + "".join(ch for ch in contact["phoneNumber"] if ch.isdigit())
    # The requisition's own date, which every requisition has. The first sample's review date is null: that member has
    # critical results held for a clinician, and a requisition with one reads as not reviewed (docs/critical-values.md).
    created = datetime.fromisoformat(requisition["createdAt"])
    created_day = f"{created:%b} {created.day}, {created.year}"
    visit_seconds = str(int(datetime.fromisoformat(visit["visitDate"]).timestamp()))
    two_hours_east = datetime.fromisoformat(result["dateOfService"]).astimezone(timezone(timedelta(hours=2))).isoformat()
    id_digits = int("".join(ch for ch in requisition["patient"]["patientIdentifier"] if ch.isdigit()))
    row_as_json = json.dumps({**result, "id": FRESH_ID, "dateOfService": two_hours_east})
    street = visit["streetAddress"]

    def email_in_notes(d: Any) -> None:
        d[0]["physicianNotes"] = f"  call {contact['email'].upper()} about the results "

    def flag_against_range(d: Any) -> None:
        placed = next(((row, at) for row in result_rows([d]) if (at := placement(row)) in OUT_OF_RANGE), None)
        if placed is None:
            raise LookupError("no generated result has a value its range places inside or outside")
        row, at = placed
        row["testResultOutOfRange"] = not OUT_OF_RANGE[at]

    def patient_as_json(d: Any) -> None:
        # Exactly ROW_FIELDS of the patient's member-specific values, so a looser row rule misses them.
        patient = requisition["patient"]
        d[0]["patientNotes"] = json.dumps({"member": {key: patient[key] for key in ("fname", "lname", "patientIdentifier")}})

    def name_of_another_biomarker(d: Any) -> None:
        row = _first_result(d)
        row["biomarkerName"] = "Glucose" if row["biomarkerName"] != "Glucose" else "Ferritin"

    results = "$[].visits[].biomarkerResults[]"
    notes, patient_notes = "$[0].physicianNotes", "$[0].patientNotes"
    reviewed_breaks, status_breaks = Expected(schema_at="$[].reviewed", contract_at="reviewed"), Expected(schema_at="$[].status", contract_at="status")
    null_breaks = Expected(schema_at=results, contract_at="testResult")
    phone_leak = Expected(leak_at=("$[0].patient.patientContactInfo.phoneNumber", "phoneNumber"))
    street_leak = Expected(leak_at=("$[0].visits[0].streetAddress", "streetAddress"))
    id_leak = Expected(leak_at=("$[0].patient.patientIdentifier", "patientIdentifier"))
    off_catalog = Expected(schema_at=results, schema_says="not a combination the samples show")
    return [
        Fault("email upper-cased in a note", email_in_notes, Expected(leak_at=(notes, "email"))),
        Fault("a result id as the requisition id", lambda d: d[0].update(id=result["id"]), Expected(leak_at=("$[0].id", "id"))),
        Fault("reviewed as the string 'yes'", lambda d: d[0].update(reviewed="yes"), reviewed_breaks),
        Fault("status removed", lambda d: d[0].pop("status"), status_breaks),
        Fault("phone as +1 and its digits", lambda d: d[0]["patient"]["patientContactInfo"].update(phoneNumber=phone), phone_leak),
        Fault("created day spelled out", lambda d: d[0].update(createdAt=created_day), Expected(leak_at=("$[0].createdAt", "createdAt"))),
        Fault("a result row, new id, time at +02:00, as JSON", lambda d: d[0].update(physicianNotes=row_as_json), Expected(leak_at=(notes, "dateOfService"))),
        Fault("the street address all samples share", lambda d: d[0]["visits"][0].update(streetAddress=street), street_leak),
        Fault("an extra field on a result", lambda d: _first_result(d).update(comment="added by a pipeline"), Expected(schema_at=f"{results}.comment")),
        Fault("status CANCELLED, outside the enum", lambda d: d[0].update(status="CANCELLED"), status_breaks),
        Fault("testResult null with its flag set", lambda d: _first_result(d).update(testResult=None, testResultOutOfRange=True), null_breaks),
        Fault("patient id digits as a JSON number", lambda d: d[0]["patient"].update(patientIdentifier=id_digits), id_leak),
        Fault("a flag against its value and range", flag_against_range, Expected(schema_at=results, schema_says="testResultOutOfRange is")),
        Fault("testResult a word no sample shows", lambda d: _first_result(d).update(testResult="TRACE"), Expected(schema_at=f"{results}.testResult")),
        Fault("another biomarker's name on a result", name_of_another_biomarker, off_catalog),
        Fault("names and id as JSON in patientNotes", patient_as_json, Expected(leak_at=(f"{patient_notes}(json).member", "patientIdentifier"))),
        Fault("visit time as Unix seconds", lambda d: d[0].update(patientNotes=visit_seconds), Expected(leak_at=(patient_notes, "visitDate"))),
    ]


def row_rule_fault(samples: list[Any], declared: set[str]) -> Fault:
    """A control for the row rule on a fixture where it matters: the seeded members, with member 0's first result given a value no other member has.

    That value is member-specific and, as a number, protected only with its row. Planted with
    the row's id and createdAt, which the value rule reports on their own, the value is caught
    only if the row rule names it.
    """
    fixture = copy.deepcopy(samples)
    row = fixture[0][0]["visits"][0]["biomarkerResults"][0]
    row["testResult"] = FIXTURE_RESULT

    def plant(d: Any) -> None:
        _first_result(d).update(testResult=FIXTURE_RESULT, id=row["id"], createdAt=row["createdAt"])

    expected = Expected(leak_at=("$[0].visits[0].biomarkerResults[0]", "testResult"))
    return Fault("row rule, fixture with a one-member result", plant, expected, against=protect(fixture, declared))


def run_controls(data: Seeded, root: dict[str, Any], documents: list[Any], protection: Protection, declared: set[str]) -> list[ControlOutcome]:
    """Plant each control's fault in a copy of the first generated document and judge what the three checks report.

    A control that cannot be planted (the document is not a requisition list) counts as not caught.
    """
    controls: list[ControlOutcome] = []
    for fault in [*faults(data.samples[0]), row_rule_fault(data.samples, declared)]:
        planted = copy.deepcopy(documents[0])
        try:
            fault.plant(planted)
        except (LookupError, TypeError, AttributeError) as exc:
            controls.append(ControlOutcome(fault.name, False, f"could not be planted: {type(exc).__name__}"))
            continue
        leak_check = fault.against or protection
        report = Report(tuple(leak_check.leaks_in([planted])), tuple(conforms(planted, root)), tuple(contract_errors(planted, 0)))
        caught, detail = judge(fault.expected, report)
        reported = (*(f"leak check: {describe(x)}" for x in report.leaks), *(f"schema: {x}" for x in report.schema), *(f"contract: {x}" for x in report.contract))
        controls.append(ControlOutcome(fault.name, caught, detail, reported))
    return controls


def say_protection(protection: Protection, row_rule: str, say: Callable[[str], None], verbose: bool) -> None:
    values = len({text for text, _ in protection.alone.values()})
    say(
        f"leak check, value rule: {values} sample values, in {len(protection.alone)} forms (a date's other forms, an id's digits), "
        "each searched for alone in every generated string or number"
    )
    say(f"  and {len(protection.near)} personal values of 7+ characters with a digit (ids, phone, address) also with one character changed, added or dropped")
    say(f"  compared as {COMPARED_AS}")
    say(
        f"leak check, row rule: an object holding {ROW_FIELDS}+ member-specific values of one of {len(protection.rows)} sample objects, "
        "under any keys or in JSON, is a copied row"
    )
    say("  member-specific: no object in another sample has the value under the same key along with one more of the same non-personal key-value pairs")
    reasons = [reason for reason in Unprotected if reason in protection.not_alone]
    counts = "; ".join(f"{sum(protection.not_alone[reason].values())} {reason.value}" for reason in reasons)
    say(f"leak check, not searched alone: {counts}" + ("" if verbose else " (--verbose by field)"))
    if verbose:
        for reason in reasons:
            say(f"  {reason.value}: " + ", ".join(f"{name or '(top level)'} {n}" for name, n in sorted(protection.not_alone[reason].items())))
    say(row_rule)
    for line in LEAK_MISSES:
        say(line)


def say_controls(controls: list[ControlOutcome], say: Callable[[str], None], verbose: bool) -> None:
    """Every control by number and name, a few to a line; in full where it was not caught, and for every one with --verbose."""
    caught = sum(control.caught for control in controls)
    say(
        f"controls: {len(controls)} faults, each planted alone in a copy of a generated document; {caught} of {len(controls)} caught"
        + ("" if verbose else " (--verbose: where each was reported)")
    )
    say("  caught: every check meant for a fault reports it at the planted path and field (one of two is not enough); for 19 to 28, its own result check goes off")
    if len(controls) >= SHOWN_CONTROL:
        shown = controls[SHOWN_CONTROL - 1]
        outcome = "caught" if shown.caught else "NOT CAUGHT"
        say(f"  control {SHOWN_CONTROL} (planted: {shown.name}) {outcome}: " + ("; ".join(shown.reported) or "none"))
    line = " "
    for n, control in enumerate(controls, 1):
        if verbose or not control.caught:
            say(f"control {n}, {control.name}: {'caught' if control.caught else 'NOT CAUGHT'} ({control.detail})")
            continue
        entry = f" {n} {control.name};"
        if len(line) + len(entry) >= LINE_LIMIT:
            say(line)
            line = " "
        line += entry
    if line.strip():
        say(line)


def say_scenarios(counts: dict[str, ScenarioCount], members: int, say: Callable[[str], None], verbose: bool) -> None:
    """One line on how many scenarios every seeded member exercises, one on any held result served, one on any result left out with no hold, one on the results held; with --verbose, one per scenario."""
    everywhere = sum(1 for count in counts.values() if count.members == members)
    missing, held = missing_scenarios(counts), held_scenarios(counts)
    say(
        f"  coverage: {everywhere} of {len(counts)} generator scenarios are in all {members} samples"
        + (f"; IN NO SAMPLE: {', '.join(missing)}" if missing else "")
        + "; checked because a case the samples lack is one datagen cannot learn"
    )
    leaked = served_though_held(counts)
    if leaked:
        say(f"  SERVED THOUGH HELD: the member view served {counted(leaked, 'result')} the answer key holds for a clinician (docs/critical-values.md)")
    left_out = left_out_though_not_held(counts)
    if left_out:
        say(f"  LEFT OUT THOUGH NOT HELD: the member view left out {counted(left_out, 'result')} the answer key does not hold and the results record does not hide")
    held_results = sum(count.held for count in counts.values())
    if held_results:
        say(
            f"  held from the member view until a clinician releases them: {counted(held_results, 'result')}"
            + (f", so no sample has {', '.join(held)}" if held else "")
            + "; datagen learns none (docs/critical-values.md)"
        )
    if verbose:
        for name, count in counts.items():
            held_note = f", {count.held} held" if count.held else ""
            say(f"  scenario {name}: {count.members} of {members} members, {count.served} served results{held_note}")


def run(count: int, seed: int, out_dir: Path, say: Callable[[str], None] = print, verbose: bool = False) -> DemoResult:
    """Infer, generate, check, run the controls and count the scenarios."""
    if count < 1:
        raise ValueError("count must be at least 1")
    data = seeded()
    schema = infer_schema(data.samples)
    hints = {**status_hint(data.samples), **LINK_HINTS}
    documents = generate_documents(schema, count, seed, hints)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "schema.json").write_text(json.dumps(schema, indent=2), encoding="utf-8")
    (out_dir / "hints.json").write_text(json.dumps(hints, indent=2), encoding="utf-8")
    (out_dir / "synthetic.json").write_text(json.dumps(documents, indent=2), encoding="utf-8")
    result = DemoResult(generated=len(documents))
    root = apply_hints(schema["root"], hints)
    words = sample_words(data.samples)

    sample_rows, rows = result_rows(data.samples), result_rows(documents)
    say(
        f"input, the samples: {len(data.samples)} documents, one per seeded member built by generator/, as the app serves them, holding {len(sample_rows)} lab results"
    )
    counts = scenario_counts(data)
    result.missing_scenarios = missing_scenarios(counts)
    result.served_though_held, result.left_out_though_not_held = served_though_held(counts), left_out_though_not_held(counts)
    say_scenarios(counts, len(data.samples), say, verbose)
    say(
        f"hints (rules a person adds to what inference learns): {'; '.join(HINT_READS[path] for path in hints) or 'none'}"
    )
    pending = sum(1 for row in rows if row.get("testResult") is None)
    say(
        f"output: {len(documents)} generated documents (seed {seed}), {len(rows)} lab results: {len(rows) - pending} with a value, "
        f"{pending} pending; four of them:"
    )
    for row in example_rows(documents, words):
        say(f"  example: {describe_result(row)}{unit_note(row, sample_rows)}")
    for line in not_kept(data.samples, documents):
        say(line)

    result.schema_problems = [p for document in documents for p in conforms(document, root)]
    say(f"schema check: {len(result.schema_problems)} problems")
    for problem in result.schema_problems[:20]:
        say(f"  schema: {problem}")

    per_document = [contract_errors(document, n) for n, document in enumerate(documents)]
    result.contract_errors = [error for errors in per_document for error in errors]
    result.contract_failures = sum(1 for errors in per_document if errors)
    say(f"API contract (member_app.Requisition): {result.contract_failures} of {len(documents)} documents fail; {CONTRACT_LIMITS}")
    for error in result.contract_errors[:20]:
        say(f"  contract: {error}")

    report = result_report(data.samples, documents)
    result.results_off = report.off
    say_results(report, say)
    if report.off:
        say(f"result checks off: {', '.join(report.off)}")

    declared = declared_values(schema, hints)
    protection = protect(data.samples, declared)
    say_protection(protection, row_rule_adds(data.samples, protection), say, verbose)
    result.copied = protection.leaks_in(documents)
    say(f"leak check: {len(result.copied)} copies in {len(documents)} documents")
    for leak in result.copied[:20]:
        say(f"  copied: {describe(leak)}")

    result.controls = run_controls(data, root, documents, protection, declared) + run_result_controls(data.samples, documents[0])
    say_controls(result.controls, say, verbose)
    say(EXIT_RULE)
    say(DOC_SECTION)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Infer a schema from the seeded members' requisitions, generate from it, check the output and run controls that must fail."
    )
    parser.add_argument("-n", "--count", type=int, default=20)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--out-dir", type=Path, help="keep schema.json, hints.json and synthetic.json here (default: a temporary folder)")
    parser.add_argument("--verbose", action="store_true", help="also print what is not protected alone by field, and each scenario")
    args = parser.parse_args(argv)
    try:
        if args.out_dir:
            result = run(args.count, args.seed, args.out_dir, verbose=args.verbose)
        else:
            with tempfile.TemporaryDirectory(prefix="datagen-demo-") as tmp:
                result = run(args.count, args.seed, Path(tmp), verbose=args.verbose)
    # The errors a step raises on purpose, each with a message naming its cause; datagen's
    # SchemaError is a ValueError. Anything else is a bug and keeps its traceback.
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"datagen demo failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(verdict_line(result))
    return 1 if result.failed else 0


if __name__ == "__main__":
    sys.exit(main())
