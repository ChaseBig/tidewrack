"""quality.fhir_validate and quality.fhir_hl7: every Bundle the export writes passes, and each kind of break is reported by name."""

from __future__ import annotations

import copy
import hashlib
import json
import re
import subprocess
from pathlib import Path
from typing import Any, Callable, Sequence

import pytest

from generator.catalog import Sex
from generator.fhir import export
from generator.member_app import member
from generator.scenarios import Scenario
from quality import fhir_hl7
from quality.fhir_validate import SCHEMA_ZIP, UCUM_CODES, _schema, bundle_problems, corpus, main

Bundle = dict[str, Any]


def test_every_bundle_of_the_corpus_validates_with_no_problem() -> None:
    found = corpus()
    # Per sex: three seeds, four statuses by three types, and one member with nothing withheld (16); then three trend
    # requisitions, one corrected result and the seven saved requisitions.
    assert len(found) == 2 * 16 + 3 + 1 + 7
    kinds = {e["resource"]["resourceType"] for _, b in found for e in b["entry"]}
    assert kinds == {"Patient", "Organization", "Practitioner", "ServiceRequest", "Specimen", "DiagnosticReport", "Observation", "Provenance"}
    assert [(label, p) for label, b in found for p in bundle_problems(b)] == []


def test_the_command_prints_its_count_and_exits_0(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 0
    assert capsys.readouterr().out.strip().endswith(": 0 problems")


def test_the_vendored_schema_is_hl7s_published_r4_file() -> None:
    assert hashlib.sha256(SCHEMA_ZIP.read_bytes()).hexdigest() == "75e5560da3cf503895a44c8ca7af17a83b4cca6c2cb5ba1883d2aec0d1cb5ac6"
    assert _schema()["id"] == "http://hl7.org/fhir/json-schema/4.0"


def _small() -> Bundle:
    """One finished glucose and one pending: the report is partial."""
    return export(member(7, Sex.MALE, [Scenario.NORMAL, Scenario.PENDING], biomarkers=["glucose"]))


def _first(bundle: Bundle, kind: str) -> dict[str, Any]:
    return next(e["resource"] for e in bundle["entry"] if e["resource"]["resourceType"] == kind)


def _finished(bundle: Bundle) -> dict[str, Any]:
    return next(e["resource"] for e in bundle["entry"] if e["resource"].get("status") == "final" and e["resource"]["resourceType"] == "Observation")


def _no_status(b: Bundle) -> None:
    _finished(b).pop("status")


def _unknown_status(b: Bundle) -> None:
    _finished(b)["status"] = "done"


def _misspelt_element(b: Bundle) -> None:
    _finished(b)["valueQuantiy"] = _finished(b).pop("valueQuantity")


def _bad_comparator(b: Bundle) -> None:
    _finished(b)["valueQuantity"]["comparator"] = "=<"


def _unresolved(b: Bundle) -> None:
    _first(b, "DiagnosticReport")["result"][0] = {"reference": "urn:uuid:0000000a-000b-4a00-8b00-0000c0000000"}


def _printed_unit_as_ucum(b: Bundle) -> None:
    _finished(b)["valueQuantity"]["code"] = "mIU/L"


def _final_while_pending(b: Bundle) -> None:
    _first(b, "DiagnosticReport")["status"] = "final"


def _same_full_url(b: Bundle) -> None:
    b["entry"].append(copy.deepcopy(b["entry"][-1]))


def _same_full_url_and_version(b: Bundle) -> None:
    _same_full_url(b)
    for entry in b["entry"][-2:]:
        entry["resource"]["meta"]["versionId"] = "1"


def _two_bare_beside_a_versioned(b: Bundle) -> None:
    b["entry"] += [copy.deepcopy(b["entry"][-1]), copy.deepcopy(b["entry"][-1])]
    b["entry"][-1]["resource"]["meta"]["versionId"] = "1"


def _two_entries_without_full_url(b: Bundle) -> None:
    """bdl-7 reads only the entries that have a fullUrl, so these two are reported once each, for the fullUrl alone."""
    b["entry"] += [copy.deepcopy(b["entry"][-1]), copy.deepcopy(b["entry"][-1])]
    for entry in b["entry"][-2:]:
        entry.pop("fullUrl")


def _no_report_status(b: Bundle) -> None:
    _first(b, "DiagnosticReport").pop("status")


def _full_url_of_another_id(b: Bundle) -> None:
    b["entry"][0]["fullUrl"] = "urn:uuid:0000000a-000b-4a00-8b00-0000c0000000"


def _undefined_extension(b: Bundle) -> None:
    _finished(b)["valueQuantity"]["extension"][0]["url"] = "https://fhir.tidewrack.example/StructureDefinition/lab-text"


def _extension_of_another_type(b: Bundle) -> None:
    _finished(b)["valueQuantity"]["extension"][0] = {"url": "https://fhir.tidewrack.example/StructureDefinition/lab-result-text", "valueInteger": 94}


def _no_service_request_intent(b: Bundle) -> None:
    _first(b, "ServiceRequest").pop("intent")


def _provenance_without_recorded(b: Bundle) -> None:
    """A Provenance shaped as the export writes one for a corrected result, revising the finished glucose, with no
    `recorded`. Its other required elements, target and agent, are there and resolve."""
    [finished_url] = [e["fullUrl"] for e in b["entry"] if e["resource"] is _finished(b)]
    [lab_url] = [e["fullUrl"] for e in b["entry"] if e["resource"]["resourceType"] == "Organization"]
    provenance_id = "0000000a-000b-4a00-8b00-0000c0000001"
    b["entry"].append({"fullUrl": f"urn:uuid:{provenance_id}", "resource": {
        "resourceType": "Provenance", "id": provenance_id, "target": [{"reference": finished_url}],
        "activity": {"coding": [{"system": "http://terminology.hl7.org/CodeSystem/v3-DataOperation", "code": "UPDATE", "display": "revise"}]},
        "agent": [{"who": {"reference": lab_url}}],
    }})


def _preliminary_result_in_a_final_report(b: Bundle) -> None:
    _finished(b)["status"] = "preliminary"
    _first(b, "DiagnosticReport")["status"] = "final"


@pytest.mark.parametrize(
    ("damage", "reported", "count"),
    [
        (_no_status, "Observation.status is required (min 1) and missing", 1),
        (_unknown_status, '/status: "done" is not one of', 1),
        (_misspelt_element, "('valueQuantiy' was unexpected)", 1),
        (_bad_comparator, '/valueQuantity/comparator: "=<" is not one of', 1),
        (_unresolved, "reference 'urn:uuid:0000000a-000b-4a00-8b00-0000c0000000' resolves to no entry", 1),
        (_printed_unit_as_ucum, "UCUM code 'mIU/L' is not on ucum-codes.txt", 1),
        (_final_while_pending, "is final while 1 of its results are pending", 1),
        (_same_full_url, "bdl-7: 2 entries share the fullUrl", 1),
        (_same_full_url_and_version, "bdl-7: 2 entries share the fullUrl", 1),
        (_two_bare_beside_a_versioned, "bdl-7: 3 entries share the fullUrl", 1),
        (_two_entries_without_full_url, "fullUrl None is not the urn:uuid of its id", 2),
        (_no_report_status, "DiagnosticReport.status is required (min 1) and missing", 1),
        (_full_url_of_another_id, "is not the urn:uuid of its id", 6),
        (_undefined_extension, "StructureDefinition/lab-text' has no definition in fhir_definitions", 1),
        (_extension_of_another_type, "needs a value of type string", 1),
        (_no_service_request_intent, "ServiceRequest.intent is required (min 1) and missing", 1),
        (_provenance_without_recorded, "Provenance/0000000a-000b-4a00-8b00-0000c0000001: Provenance.recorded is required (min 1) and missing", 1),
        (_preliminary_result_in_a_final_report, "is final while 2 of its results are pending", 1),
    ],
)
def test_each_break_is_reported_by_name(damage: Callable[[Bundle], None], reported: str, count: int) -> None:
    """`count` is 6 where the Patient's fullUrl changes: its five references (ServiceRequest, Specimen, DiagnosticReport
    and two Observations) then resolve to nothing as well."""
    bundle = _small()
    assert bundle_problems(bundle) == []
    damage(bundle)
    found = bundle_problems(bundle)
    assert len(found) == count and reported in found[0], found


def test_without_java_the_hl7_step_says_so_and_passes(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(fhir_hl7.shutil, "which", lambda name: None)
    assert fhir_hl7.validate() == 0
    assert "Java is not installed, so the HL7 validator step did not run" in capsys.readouterr().out


def test_a_jar_that_is_not_the_pinned_one_is_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fake = tmp_path / "validator_cli.jar"
    fake.write_bytes(b"not the validator")
    monkeypatch.setattr(fhir_hl7.shutil, "which", lambda name: "/usr/bin/java")
    monkeypatch.setattr(fhir_hl7, "JAR", fake)
    assert fhir_hl7.validate() == 2
    assert "does not have the pinned sha256" in capsys.readouterr().err


def test_a_missing_jar_names_the_make_target_that_fetches_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(fhir_hl7.shutil, "which", lambda name: "/usr/bin/java")
    monkeypatch.setattr(fhir_hl7, "JAR", tmp_path / "absent.jar")
    assert fhir_hl7.validate() == 2
    assert "run `make fhir-validator` once" in capsys.readouterr().err


def test_two_entries_sharing_a_full_url_each_with_its_own_version_meet_bdl_7() -> None:
    bundle = _small()
    _same_full_url(bundle)
    for version, entry in enumerate(bundle["entry"][-2:], start=1):
        entry["resource"]["meta"]["versionId"] = str(version)
    assert bundle_problems(bundle) == []


@pytest.mark.parametrize("versioned", [0, 1], ids=["first versioned", "second versioned"])
def test_an_entry_with_no_version_and_one_with_a_version_may_share_a_full_url(versioned: int) -> None:
    """bdl-7 in hl7.fhir.r4.core 4.0.1 is `entry.where(fullUrl.exists()).select(fullUrl&resource.meta.versionId)
    .isDistinct()`. FHIRPath's & reads a missing versionId as "", so the two are distinct."""
    bundle = _small()
    _same_full_url(bundle)
    bundle["entry"][-2:][versioned]["resource"]["meta"]["versionId"] = "1"
    assert bundle_problems(bundle) == []


@pytest.mark.parametrize(
    ("status", "reported"),
    [
        ("final", ["is final while 1 of its results are pending"]),
        ("corrected", ["is corrected while 1 of its results are pending"]),
        ("amended", ["is amended while 1 of its results are pending"]),
        ("appended", ["is appended while 1 of its results are pending"]),
        ("partial", []),
        ("preliminary", []),
        ("registered", []),
    ],
)
def test_only_a_report_that_says_it_is_done_may_not_list_a_pending_result(status: str, reported: list[str]) -> None:
    """The small Bundle's report lists one finished glucose and one still registered."""
    bundle = _small()
    report = _first(bundle, "DiagnosticReport")
    report["status"] = status
    assert [p.removeprefix(f"DiagnosticReport/{report['id']} ") for p in bundle_problems(bundle)] == reported


# UcumCheck.java's answer for both UCUM lists, recorded from the pinned validator jar (UCUM essence 2.2): the 28 codes
# of ucum-codes.txt valid, the 17 printed units of invalid-printed-units.txt invalid.
UCUM_ANSWER = (Path(__file__).resolve().parent / "fixtures" / "fhir" / "ucum-answer.tsv").read_text(encoding="utf-8")
# The six SNOMED CT answers' terms in SNOMED International's Global Patient Set (hl7.terminology.r4 6.2.0).
GPS_TERMS = {
    "260385009": "Negative (qualifier value)", "10828004": "Positive (qualifier value)", "260373001": "Detected (qualifier value)",
    "260415000": "Not detected (qualifier value)", "11214006": "Reactive (qualifier value)", "131194007": "Non-Reactive (qualifier value)",
}
# LOINC 11502-2 in the document types of HL7's R4 core package (hl7.fhir.r4.core 4.0.1, ValueSet-c80-doc-typecodes.json).
DOCUMENT_TYPE_TERMS = {"11502-2": "Laboratory report"}


def _value_set(path: Path, system: str, terms: dict[str, str]) -> Path:
    concepts = [{"code": code, "display": display} for code, display in terms.items()]
    path.write_text(json.dumps({"resourceType": "ValueSet", "compose": {"include": [{"system": system, "concept": concepts}]}}), encoding="utf-8")
    return path


def _hl7_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, issues: list[dict[str, Any]], ucum_answer: str = UCUM_ANSWER,
             gps: dict[str, str] = GPS_TERMS, document_types: dict[str, str] = DOCUMENT_TYPE_TERMS) -> int:
    """`make fhir-validate-hl7` (fhir_hl7.main) with Java and the pinned jar, over one Bundle, every step driven by a
    recorded answer: the HL7 validator writes `issues` as its OperationOutcome (and exits 1 when one is an error, as
    it does), UcumCheck.java prints `ucum_answer`, and the packages list the `gps` and `document_types` terms."""
    jar = tmp_path / "validator_cli.jar"
    jar.write_bytes(b"stand-in jar")

    def java(command: Sequence[str], **_: Any) -> subprocess.CompletedProcess[str]:
        if str(fhir_hl7.HERE / "UcumCheck.java") in command:
            return subprocess.CompletedProcess(list(command), 0, ucum_answer, "")
        outcome = Path(command[list(command).index("-output") + 1])
        outcome.write_text(json.dumps({"resourceType": "OperationOutcome", "issue": issues}), encoding="utf-8")
        return subprocess.CompletedProcess(list(command), int(any(i["severity"] == "error" for i in issues)), "", "")

    monkeypatch.setattr(fhir_hl7.shutil, "which", lambda name: "/usr/bin/java")
    monkeypatch.setattr(fhir_hl7, "JAR", jar)
    monkeypatch.setattr(fhir_hl7, "SHA256", hashlib.sha256(b"stand-in jar").hexdigest())
    monkeypatch.setattr(fhir_hl7, "corpus", lambda: [("one member", _small())])
    monkeypatch.setattr(fhir_hl7.subprocess, "run", java)
    monkeypatch.setattr(fhir_hl7, "GPS", _value_set(tmp_path / "gps.json", "http://snomed.info/sct", gps))
    monkeypatch.setattr(fhir_hl7, "DOCUMENT_TYPES", _value_set(tmp_path / "doc-types.json", "http://loinc.org", document_types))
    return fhir_hl7.main([])


def test_an_error_from_the_hl7_validator_fails_the_step(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    error = {"severity": "error", "code": "invalid", "details": {"text": "Observation.status: minimum required = 1, but only found 0"}}
    assert _hl7_run(monkeypatch, tmp_path, [error]) == 1
    out = capsys.readouterr().out
    assert "error x1: Observation.status: minimum required = 1, but only found 0" in out
    assert "HL7 validator 6.7.10: 1 Bundles, 1 errors, 0 warnings" in out.splitlines()


def test_a_fatal_issue_from_the_hl7_validator_fails_the_step(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                                              capsys: pytest.CaptureFixture[str]) -> None:
    """The outcome holds one issue of severity fatal and no error, and the validator exits 0: the outcome decides."""
    fatal = {"severity": "fatal", "code": "structure", "details": {"text": "Unable to parse the resource as JSON"}}
    assert _hl7_run(monkeypatch, tmp_path, [fatal]) == 1
    out = capsys.readouterr().out
    assert "error x1: Unable to parse the resource as JSON" in out
    assert "HL7 validator 6.7.10: 1 Bundles, 1 errors, 0 warnings" in out.splitlines()


def test_warnings_alone_from_the_hl7_validator_pass_the_step(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """With warnings alone, and every UCUM, SNOMED CT and LOINC answer as recorded, every step passes."""
    warning = {"severity": "warning", "code": "invariant", "details": {"text": "Constraint failed: dom-6"}}
    assert _hl7_run(monkeypatch, tmp_path, [warning]) == 0
    out = capsys.readouterr().out
    assert "HL7 validator 6.7.10: 1 Bundles, 0 errors, 1 warnings" in out.splitlines()
    assert "UCUM essence version 2.2\n" in out and "every UCUM code is on its side" in out
    assert out.count("ok    SNOMED CT ") == 6 and "ok    LOINC 11502-2 'Laboratory report'" in out
    assert "WRONG" not in out


@pytest.mark.parametrize(
    ("recorded", "changed", "reported"),
    [
        ("valid\tg/dL\n", "invalid\tg/dL\tThe unit 'g' is unknown\n", "WRONG UCUM 'g/dL' must be valid: invalid (The unit 'g' is unknown)"),
        ("invalid\tmIU/L\tError processing unit 'mIU/L': The unit 'mIU' is unknown' at position 0\n", "valid\tmIU/L\n",
         "WRONG UCUM 'mIU/L' must be invalid: valid"),
        ("valid\tmg/dL\n", "", "WRONG UCUM 'mg/dL' must be valid: no answer"),
    ],
    ids=["a listed code the library calls invalid", "a printed unit the library calls valid", "a code the library does not answer"],
)
def test_a_ucum_code_on_the_wrong_side_fails_the_ucum_step_and_the_target(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                                                         capsys: pytest.CaptureFixture[str], recorded: str, changed: str,
                                                                         reported: str) -> None:
    assert UCUM_ANSWER.count(recorded) == 1
    assert _hl7_run(monkeypatch, tmp_path, [], ucum_answer=UCUM_ANSWER.replace(recorded, changed)) == 1
    out = capsys.readouterr().out
    assert reported in out and out.count("WRONG") == 1
    assert "1 UCUM code(s) on the wrong side" in out


def test_ucum_check_that_cannot_answer_fails_the_ucum_step(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(fhir_hl7.subprocess, "run", lambda command, **_: subprocess.CompletedProcess(command, 2, "", "ucum-essence.xml is not on the class path"))
    assert fhir_hl7._check_ucum("/usr/bin/java") == 1
    assert "UcumCheck.java exited 2, so no UCUM code was checked" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("terms", "reported"),
    [
        ({**GPS_TERMS, "260385009": "Negative result (qualifier value)"},
         "WRONG SNOMED CT 260385009 'Negative': gps.json has 'Negative result (qualifier value)'"),
        ({code: term for code, term in GPS_TERMS.items() if code != "131194007"}, "WRONG SNOMED CT 131194007 'Non-Reactive': gps.json has None"),
    ],
    ids=["a display that differs", "a code the set does not hold"],
)
def test_a_snomed_answer_unlike_the_global_patient_set_fails_the_snomed_step_and_the_target(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], terms: dict[str, str], reported: str
) -> None:
    assert _hl7_run(monkeypatch, tmp_path, [], gps=terms) == 1
    out = capsys.readouterr().out
    assert reported in out and out.count("WRONG") == 1


def test_a_report_display_unlike_the_r4_core_package_fails_the_loinc_step_and_the_target(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _hl7_run(monkeypatch, tmp_path, [], document_types={"11502-2": "Lab report"}) == 1
    out = capsys.readouterr().out
    assert "WRONG LOINC 11502-2 'Laboratory report': doc-types.json has 'Lab report'" in out and out.count("WRONG") == 1


def test_the_ucum_list_names_the_ucum_version_the_docs_state() -> None:
    """The UCUM essence inside the pinned validator jar reports version 2.2 (UcumCheck.java prints it)."""
    header = re.search(r"version (\d+\.\d+)\)", UCUM_CODES.read_text(encoding="utf-8"))
    docs = re.search(r"\(UCUM (\d+\.\d+)\)", (Path(__file__).resolve().parents[2] / "docs" / "fhir-export.md").read_text(encoding="utf-8"))
    assert header is not None and docs is not None
    assert header.group(1) == docs.group(1) == "2.2"
