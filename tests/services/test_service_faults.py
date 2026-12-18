"""Plant each multi-service fault and prove the checks that should catch it do, and only those.

Gateway faults are planted here, in process. Imaging faults live in the .NET service; this
file names the xUnit tests that must fail for each, checks those tests exist in the source,
and services/fault_demo.py runs them (make services-faults).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from services.gateway.faults import GATEWAY_FAULTS, IMAGING_FAULTS, KNOWN_SERVICE_FAULTS
from tests.services.checks import ALL_CHECKS

_RENAMED = (
    "dotnet:AnswerKeyTests.Findings_appear_only_on_final_studies",
    "dotnet:AnswerKeyTests.Studies_match_the_answer_key",
    "dotnet:EventProducerTests.Finalizing_a_study_publishes_one_event_that_matches_schema_v1",
    "dotnet:ProviderContractTests.Provider_honours_the_member_gateway_contract",
)
CATCHES: dict[str, tuple[str, ...]] = {
    "consumer_drops_traceparent": ("trace_continues_across_hop",),
    "retry_without_backoff": ("retries_back_off",),
    "imaging_down_breaks_labs": ("labs_render_when_imaging_down",),
    "consumer_not_idempotent": ("duplicate_event_notifies_once",),
    "consumer_ignores_order": ("stale_event_does_not_regress",),
    "poison_blocks_stream": ("poison_goes_to_dead_letter",),
    # The lab rows differ from the lab app's results, which the degraded-imaging check compares too.
    "gateway_shows_held_value": ("gateway_holds_what_the_lab_app_holds", "labs_render_when_imaging_down"),
    "provider_field_renamed": _RENAMED,
    "findings_before_final": (
        "dotnet:AnswerKeyTests.Diagnostic_report_matches_the_answer_key",
        "dotnet:AnswerKeyTests.Findings_appear_only_on_final_studies",
        "dotnet:AnswerKeyTests.Studies_match_the_answer_key",
        # The contract pins findingsSummary to null on studies that are not final.
        "dotnet:ProviderContractTests.Provider_honours_the_member_gateway_contract",
    ),
}
DOTNET_TESTS = Path(__file__).resolve().parents[2] / "services" / "imaging-dotnet" / "tests" / "Imaging.Tests"
FAULTS_CS = Path(__file__).resolve().parents[2] / "services" / "imaging-dotnet" / "src" / "Imaging.Api" / "Faults.cs"


def test_every_fault_has_catching_checks() -> None:
    assert set(CATCHES) == set(KNOWN_SERVICE_FAULTS)
    assert all(CATCHES.values())


def test_every_gateway_check_is_proven_by_a_fault() -> None:
    named = {c for checks in CATCHES.values() for c in checks if not c.startswith("dotnet:")}
    assert named == set(ALL_CHECKS)


def test_imaging_faults_match_the_dotnet_source() -> None:
    declared = set(re.findall(r'public const string \w+ = "(\w+)";', FAULTS_CS.read_text(encoding="utf-8")))
    assert declared == set(IMAGING_FAULTS)


def test_named_dotnet_tests_exist() -> None:
    source = "\n".join(p.read_text(encoding="utf-8") for p in DOTNET_TESTS.glob("*.cs"))
    for checks in CATCHES.values():
        for check in (c for c in checks if c.startswith("dotnet:")):
            cls, method = check.removeprefix("dotnet:").split(".")
            assert re.search(rf"class {cls}\b", source), check
            assert re.search(rf"public (async Task|void) {method}\(", source), check


@pytest.mark.parametrize("fault", sorted(GATEWAY_FAULTS))
def test_gateway_fault_turns_exactly_its_checks_red(fault: str) -> None:
    red = sorted(name for name, check in ALL_CHECKS.items() if check(frozenset({fault})))
    assert red == sorted(CATCHES[fault])


def test_clean_gateway_passes_every_check() -> None:
    assert {name: check(frozenset()) for name, check in ALL_CHECKS.items()} == {name: [] for name in ALL_CHECKS}


def test_dotnet_check_names_drop_namespace_and_arguments() -> None:
    from services import fault_demo  # imports this module's CATCHES, so not at the top
    from services.results_reader import FAILED, Case

    case = Case("Imaging.Tests.AnswerKeyTests", 'Studies_match_the_answer_key(memberId: "x")', FAILED)
    assert fault_demo.check_name(case) == "dotnet:AnswerKeyTests.Studies_match_the_answer_key"
    assert fault_demo.dotnet_env("x")["IMAGING_FAULTS"] == "x"
