"""services/fault_demo.py (make services-faults): the table it prints, with the first problem each fault's checks reported."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from services import fault_demo

# Two cases of one theory with their own messages, a timeout with none, and a pass.
TRX = """<?xml version="1.0" encoding="utf-8"?>
<TestRun id="1" name="fixture" xmlns="http://microsoft.com/schemas/VisualStudio/TeamTest/2010">
  <Results>
    <UnitTestResult testId="a1" testName="Imaging.Tests.AnswerKeyTests.Studies_match(memberId: &quot;m1&quot;)" outcome="Failed">
      <Output><ErrorInfo><Message>Assert.Equal() Failure: findingsSummary was 'mass' on a preliminary study</Message></ErrorInfo></Output>
    </UnitTestResult>
    <UnitTestResult testId="a2" testName="Imaging.Tests.AnswerKeyTests.Studies_match(memberId: &quot;m2&quot;)" outcome="Failed">
      <Output><ErrorInfo><Message>Assert.Equal() Failure: modality was null</Message></ErrorInfo></Output>
    </UnitTestResult>
    <UnitTestResult testId="a3" testName="Imaging.Tests.ChaosTests.Slow_mode_waits" outcome="Timeout" />
    <UnitTestResult testId="a4" testName="Imaging.Tests.ChaosTests.Fast_mode_answers" outcome="Passed" />
  </Results>
  <TestDefinitions>
    <UnitTest id="a1"><TestMethod className="Imaging.Tests.AnswerKeyTests" name="Studies_match" /></UnitTest>
    <UnitTest id="a2"><TestMethod className="Imaging.Tests.AnswerKeyTests" name="Studies_match" /></UnitTest>
    <UnitTest id="a3"><TestMethod className="Imaging.Tests.ChaosTests" name="Slow_mode_waits" /></UnitTest>
    <UnitTest id="a4"><TestMethod className="Imaging.Tests.ChaosTests" name="Fast_mode_answers" /></UnitTest>
  </TestDefinitions>
</TestRun>
"""


def test_a_dotnet_check_carries_the_failure_message_of_each_failed_case(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []

    def dotnet_test(cmd: list[str], env: dict[str, str], **_: object) -> subprocess.CompletedProcess[str]:
        sent.append(env["IMAGING_FAULTS"])
        (Path(cmd[cmd.index("--results-directory") + 1]) / "run.trx").write_text(TRX, encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 1, "", "")

    monkeypatch.setattr(fault_demo.subprocess, "run", dotnet_test)
    assert fault_demo.red_dotnet("findings_before_final", "dotnet") == {
        "dotnet:AnswerKeyTests.Studies_match": [
            "Assert.Equal() Failure: findingsSummary was 'mass' on a preliminary study",
            "Assert.Equal() Failure: modality was null",
        ],
        "dotnet:ChaosTests.Slow_mode_waits": ["Imaging.Tests.ChaosTests.Slow_mode_waits failed with no message in the TRX"],
    }
    assert sent == ["findings_before_final"]


def test_a_gateway_fault_runs_the_gateway_checks_and_an_imaging_fault_the_dotnet_suite(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fault_demo, "red_python", lambda faults: {"gateway": [f"python ran {sorted(faults)}"]})
    monkeypatch.setattr(fault_demo, "red_dotnet", lambda fault, binary: {"dotnet": [f"{binary} ran {fault}"]})
    assert fault_demo.red_checks(frozenset({"retry_without_backoff"}), "dotnet") == {"gateway": ["python ran ['retry_without_backoff']"]}
    assert fault_demo.red_checks(frozenset({"provider_field_renamed"}), "dotnet") == {"dotnet": ["dotnet ran provider_field_renamed"]}


def test_the_held_value_the_gateway_showed_is_the_first_problem_of_gateway_shows_held_value() -> None:
    red = fault_demo.red_python(frozenset({"gateway_shows_held_value"}))
    assert sorted(red) == ["gateway_holds_what_the_lab_app_holds", "labs_render_when_imaging_down"]
    # The first member by id is male: 37 results held, and the first in the payload is ferritin ">1140", in the Male row's tier "(1000,]".
    assert red["gateway_holds_what_the_lab_app_holds"][0] == "28738582: the gateway shows 37 of the 37 results the answer key holds, first '>1140'"


def test_the_table_prints_each_fault_with_its_checks_and_first_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def build(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def red_python(faults: frozenset[str]) -> dict[str, list[str]]:
        if faults != frozenset({"gateway_shows_held_value"}):
            return {check: [f"{check} red"] for fault in faults for check in fault_demo.CATCHES[fault]}
        return {
            "labs_render_when_imaging_down": ["imaging down: labs for 28738582 differ from the lab app's results"],
            "gateway_holds_what_the_lab_app_holds": ["28738582: the gateway shows 9 of the 9 results the answer key holds, first '>450'"],
        }

    def red_dotnet(fault: str, binary: str) -> dict[str, list[str]]:
        return {check: [f"{check} failed"] for check in fault_demo.CATCHES[fault]} if fault else {}

    monkeypatch.setattr(fault_demo, "dotnet", lambda: "dotnet")
    monkeypatch.setattr(fault_demo.subprocess, "run", build)
    monkeypatch.setattr(fault_demo, "red_python", red_python)
    monkeypatch.setattr(fault_demo, "red_dotnet", red_dotnet)
    out = tmp_path / "services-fault-demo.json"
    assert fault_demo.main(["--json", str(out)]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "Clean services: 7 gateway checks and the .NET suite pass.",
        "",
        "Planted fault               Caught by, then the first problem it reported",
        "consumer_drops_traceparent  trace_continues_across_hop",
        "                              trace_continues_across_hop red",
        "consumer_ignores_order      stale_event_does_not_regress",
        "                              stale_event_does_not_regress red",
        "consumer_not_idempotent     duplicate_event_notifies_once",
        "                              duplicate_event_notifies_once red",
        "findings_before_final       4 checks: dotnet:AnswerKeyTests.Diagnostic_report_matches_the_answer_key and 3 more",
        "                              dotnet:AnswerKeyTests.Diagnostic_report_matches_the_answer_key failed",
        "gateway_shows_held_value    gateway_holds_what_the_lab_app_holds, labs_render_when_imaging_down",
        "                              28738582: the gateway shows 9 of the 9 results the answer key holds, first '>450'",
        "imaging_down_breaks_labs    labs_render_when_imaging_down",
        "                              labs_render_when_imaging_down red",
        "poison_blocks_stream        poison_goes_to_dead_letter",
        "                              poison_goes_to_dead_letter red",
        "provider_field_renamed      4 checks: dotnet:AnswerKeyTests.Findings_appear_only_on_final_studies,"
        " dotnet:AnswerKeyTests.Studies_match_the_answer_key and 2 more",
        "                              dotnet:AnswerKeyTests.Findings_appear_only_on_final_studies failed",
        "retry_without_backoff       retries_back_off",
        "                              retries_back_off red",
        "",
        "9 faults planted one at a time; each was caught by exactly its listed checks.",
    ]
    rows = {row["fault"]: row["caught_by"] for row in json.loads(out.read_text())["faults"]}
    assert rows["gateway_shows_held_value"] == ["gateway_holds_what_the_lab_app_holds", "labs_render_when_imaging_down"]
    # The table folds a long list into "and N more"; the file names every check.
    assert rows["findings_before_final"] == [
        "dotnet:AnswerKeyTests.Diagnostic_report_matches_the_answer_key", "dotnet:AnswerKeyTests.Findings_appear_only_on_final_studies",
        "dotnet:AnswerKeyTests.Studies_match_the_answer_key", "dotnet:ProviderContractTests.Provider_honours_the_member_gateway_contract"]


def test_a_clean_service_that_already_fails_stops_before_the_table(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(fault_demo, "dotnet", lambda: "dotnet")
    monkeypatch.setattr(fault_demo.subprocess, "run", lambda cmd, **_: subprocess.CompletedProcess(cmd, 0, "", ""))
    monkeypatch.setattr(fault_demo, "red_python", lambda faults: {"retries_back_off": ["retried 10 times in 0.0 s"]})
    monkeypatch.setattr(fault_demo, "red_dotnet", lambda fault, binary: {"dotnet:ChaosTests.Slow_mode_waits": ["timed out"]})
    assert fault_demo.main([]) == 1
    assert capsys.readouterr().out == "Clean services already fail: dotnet:ChaosTests.Slow_mode_waits, retries_back_off\n"
