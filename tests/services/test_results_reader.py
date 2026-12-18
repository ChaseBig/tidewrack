"""The TRX and JUnit reader: what it counts, and that the release check accepts what it writes."""

from __future__ import annotations

import importlib.util
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from services import results_reader as rr

FIXTURES = Path(__file__).parent / "fixtures"


def _release_check():
    spec = importlib.util.spec_from_file_location("release_check", Path(__file__).resolve().parents[2] / "scripts" / "release_check.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("release_check", module)
    spec.loader.exec_module(module)
    return module


def test_trx_outcomes_names_and_messages() -> None:
    cases = {c.full_name: c for c in rr.read(FIXTURES / "sample.trx")}
    assert cases['Imaging.Tests.AnswerKeyTests.Studies_match_the_answer_key(memberId: "m1")'].outcome == rr.PASSED
    failed = cases["Imaging.Tests.AnswerKeyTests.Findings_appear_only_on_final_studies"]
    assert failed.outcome == rr.FAILED and failed.message == "Assert.True() Failure" and failed.seconds == 1.5
    assert cases["Imaging.Tests.ChaosTests.Slow_mode_waits"].outcome == rr.SKIPPED
    # Not defined in TestDefinitions: the full name is kept, and a timeout is a failure.
    timed_out = cases["Imaging.Tests.ChaosTests.Timed_out"]
    assert timed_out.classname == "" and timed_out.outcome == rr.FAILED and timed_out.seconds == 0.0


def test_junit_from_another_runner() -> None:
    cases = {c.name: c for c in rr.read(FIXTURES / "sample-junit.xml")}
    assert [cases[n].outcome for n in ("shows findings for final studies", "hides cancelled studies", "renders when imaging is down", "shows a spinner")] == [
        rr.PASSED, rr.FAILED, rr.FAILED, rr.SKIPPED,
    ]
    assert cases["hides cancelled studies"].message == "expected 2 rows, saw 3"
    assert cases["renders when imaging is down"].message.startswith("TypeError")


def test_two_loggers_of_one_run_count_once_and_must_agree() -> None:
    a = [rr.Case("C", "t", rr.PASSED)]
    assert len(rr.merge([a, list(a)])) == 1
    with pytest.raises(rr.ReaderError, match="passed in one file and failed"):
        rr.merge([a, [rr.Case("C", "t", rr.FAILED)]])


# A generic theory fed two rows, as xUnit 2.9.3 under SDK 11.0.101 names it in each output (copied from a run, machine fields left out).
GENERIC_TRX = """<?xml version="1.0" encoding="utf-8"?>
<TestRun id="00000000-0000-0000-0000-000000000002" name="generic" xmlns="http://microsoft.com/schemas/VisualStudio/TeamTest/2010">
  <Results>
    <UnitTestResult testId="g1" testName="Probe.Generics.Generic_fed&lt;Int32&gt;(value: 1)" duration="00:00:00.0003021" outcome="Passed" />
    <UnitTestResult testId="g2" testName="Probe.Generics.Generic_fed&lt;Int32&gt;(value: 2)" duration="00:00:00.0150157" outcome="Passed" />
  </Results>
  <TestDefinitions>
    <UnitTest name="Probe.Generics.Generic_fed&lt;Int32&gt;(value: 1)" id="g1"><TestMethod className="Probe.Generics" name="Generic_fed" /></UnitTest>
    <UnitTest name="Probe.Generics.Generic_fed&lt;Int32&gt;(value: 2)" id="g2"><TestMethod className="Probe.Generics" name="Generic_fed" /></UnitTest>
  </TestDefinitions>
</TestRun>
"""
GENERIC_JUNIT = ('<testsuites><testsuite name="X.dll" tests="2"><testcase classname="Probe.Generics" name="Generic_fed(value: 1)" time="0.000"/>'
                 '<testcase classname="Probe.Generics" name="Generic_fed(value: 2)" time="0.015"/></testsuite></testsuites>')
GENERIC_LISTED = "The following Tests are available:\n    Probe.Generics.Generic_fed<Int32>(value: 1)\n    Probe.Generics.Generic_fed<Int32>(value: 2)\n"


def test_a_generic_theory_the_two_loggers_name_differently_counts_once(tmp_path: Path) -> None:
    """Review B2: both names were kept, so the results held each case twice and a cut feed still reached its count."""
    trx, junit = tmp_path / "run.trx", tmp_path / "run-junit.xml"
    trx.write_text(GENERIC_TRX, encoding="utf-8")
    junit.write_text(GENERIC_JUNIT, encoding="utf-8")
    listed = rr.listed_tests(GENERIC_LISTED)
    trx_first = rr.merge([rr.read(trx), rr.read(junit)])
    assert [(c.classname, c.name) for c in trx_first] == [("Probe.Generics", "Generic_fed<Int32>(value: 1)"), ("Probe.Generics", "Generic_fed<Int32>(value: 2)")]
    assert rr.missing_cases(trx_first, listed) == []
    junit_first = rr.merge([rr.read(junit), rr.read(trx)])
    assert [c.name for c in junit_first] == ["Generic_fed(value: 1)", "Generic_fed(value: 2)"]
    assert rr.missing_cases(junit_first, listed) == []
    assert rr.summary(trx_first) == "2 ran, 0 failed, 0 skipped"


def test_two_instantiations_of_a_generic_test_that_display_alike_stay_two_cases() -> None:
    """Review 3 N1: dropping type arguments from every name made Fed<Int64>(value: 1) present when only Fed<Int32>(value: 1) ran."""
    int32 = rr.Case("Imaging.Tests.P", "Fed<Int32>(value: 1)", rr.PASSED)
    listed = ["Imaging.Tests.P.Fed<Int32>(value: 1)", "Imaging.Tests.P.Fed<Int64>(value: 1)"]
    assert rr.missing_cases([int32], listed) == [rr.Case("missing", "Imaging.Tests.P.Fed<Int64>(value: 1)", rr.FAILED, "listed by the runner but absent from the results")]
    assert rr.missing_cases([rr.Case("Imaging.Tests.P", "Fed(value: 1)", rr.PASSED)], listed) == []
    int64 = rr.Case("Imaging.Tests.P", "Fed<Int64>(value: 1)", rr.FAILED, "Assert.Equal() Failure")
    junit = [rr.Case("Imaging.Tests.P", "Fed(value: 1)", rr.PASSED), rr.Case("Imaging.Tests.P", "Fed(value: 1)", rr.FAILED)]
    assert rr.merge([[int32, int64], junit]) == [int32, int64]
    with pytest.raises(rr.ReaderError, match=r"^Imaging.Tests.P.Fed\(value: 1\): failed or passed in one file and skipped in another$"):
        rr.merge([[int32, int64], [rr.Case("Imaging.Tests.P", "Fed(value: 1)", rr.SKIPPED)]])


def test_a_case_whose_class_the_junit_logger_could_not_name_is_the_case_trx_names(tmp_path: Path) -> None:
    """One NUnit 4.3.2 run of a fixture on two types (copied from a run): counted once, the file held four cases for two."""
    junit = tmp_path / "junit.xml"
    junit.write_text('<testsuites><testsuite tests="2"><testcase classname="UnknownNamespace.UnknownType" name="GF.Holder&lt;Int32&gt;.C(1)" time="0"/>'
                     '<testcase classname="UnknownNamespace.UnknownType" name="GF.Holder&lt;String&gt;.C(1)" time="0"/></testsuite></testsuites>', encoding="utf-8")
    trx = [rr.Case("GF.Holder<Int32>", "C(1)", rr.PASSED), rr.Case("GF.Holder<String>", "C(1)", rr.PASSED)]
    assert rr.read(junit) == trx
    assert rr.merge([trx, rr.read(junit)]) == trx


@pytest.mark.parametrize(("full", "split"), [
    ("GF.Holder<Int32>.C(1)", ("GF.Holder<Int32>", "C(1)")),
    ("N.Outer+Inner(1).Plain", ("N.Outer+Inner(1)", "Plain")),
    ('N.Outer+Inner("a.b)").Reads("x.y",1.5d)', ('N.Outer+Inner("a.b)")', 'Reads("x.y",1.5d)')),
    ('N.Outer+Inner("a\\"b.c").D("x.y\\\\",\'"\')', ('N.Outer+Inner("a\\"b.c")', 'D("x.y\\\\",\'"\')')),
    ("N.Store<List<String>>(6).Gen<Int32>(1)", ("N.Store<List<String>>(6)", "Gen<Int32>(1)")),
    ("N.Holder`1.C", ("N.Holder`1", "C")),
    ("NoClass(1.5d)", ("", "NoClass(1.5d)")),
])
def test_a_full_name_is_split_at_the_last_dot_outside_brackets_and_quotes(full: str, split: tuple[str, str]) -> None:
    assert rr.split_full_name(full) == split


def test_a_case_one_logger_lists_twice_ran_twice() -> None:
    """Two fixtures given long connection strings share the name NUnit cuts them to. Counted once, a lost fixture was not seen."""
    twice = [rr.Case('N.Fixture("Server=db...")', "C", rr.PASSED)] * 2
    assert rr.merge([twice, list(twice)]) == twice
    assert rr.merge([twice[:1], twice]) == twice
    one_failed = [twice[0], rr.Case('N.Fixture("Server=db...")', "C", rr.FAILED, "lost the connection")]
    assert rr.merge([one_failed, list(reversed(one_failed))]) == one_failed
    with pytest.raises(rr.ReaderError, match="passed in one file and failed"):
        rr.merge([twice, one_failed])


def test_only_the_type_arguments_of_the_method_are_left_out_of_a_name() -> None:
    assert rr.without_type_arguments("Fed<Dictionary<String, Int32>>(value: 1)") == "Fed(value: 1)"
    assert rr.without_type_arguments("Probe.Generics.Fed<Int32>") == "Probe.Generics.Fed"
    assert rr.without_type_arguments('Reads(text: "<b>")') == 'Reads(text: "<b>")'
    assert rr.without_type_arguments("Plain") == "Plain"


def test_listed_but_missing_tests_become_failures() -> None:
    cases = rr.read(FIXTURES / "sample.trx")
    missing = rr.missing_cases(cases, rr.listed_tests((FIXTURES / "listed.txt").read_text()))
    assert [m.name for m in missing] == ["Imaging.Tests.ProviderContractTests.Provider_honours_the_member_gateway_contract"]
    assert missing[0].outcome == rr.FAILED
    with pytest.raises(rr.ReaderError, match="available"):
        rr.listed_tests("no header here")


def test_home_folder_is_scrubbed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rr.Path, "home", classmethod(lambda cls: Path("/Users/someone")))
    assert rr._clean("failed at /Users/someone/x.cs\nsecond line") == "failed at ~/x.cs"
    assert rr._clean(None) == "" and rr._clean("  ") == ""


def test_unreadable_inputs_are_errors(tmp_path: Path) -> None:
    (tmp_path / "x.xml").write_text("<html/>")
    (tmp_path / "y.xml").write_text("not xml")
    trx = tmp_path / "z.trx"
    trx.write_text('<TestRun xmlns="other"/>')
    for name in ("x.xml", "y.xml"):
        with pytest.raises(rr.ReaderError):
            rr.read(tmp_path / name)
    with pytest.raises(rr.ReaderError, match="not a TRX"):
        rr.read_trx(trx)


def test_cli_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "out.xml"
    assert rr.main([str(FIXTURES / "sample.trx"), "--out", str(out)]) == 1  # the fixture has failures
    assert "ran" in capsys.readouterr().out
    green = tmp_path / "green.xml"
    rr.write_junit([rr.Case("C", "t", rr.PASSED)], green, "x")
    assert rr.main([str(green), "--out", str(out)]) == 0
    assert rr.main([str(tmp_path / "absent.xml"), "--out", str(out)]) == 2
    empty = tmp_path / "empty.xml"
    empty.write_text("<testsuites/>")
    assert rr.main([str(empty), "--out", str(out)]) == 2
    assert rr.main([str(green), "--out", str(out), "--listed", str(FIXTURES / "listed.txt")]) == 1


def test_release_check_counts_the_written_file(tmp_path: Path) -> None:
    rc = _release_check()
    out = tmp_path / "junit-dotnet.xml"
    cases = rr.merge([rr.read(FIXTURES / "sample.trx")])
    rr.write_junit(cases, out, "dotnet")
    row = rc._junit(out, max_failures=0, min_tests=1, rule="dotnet tests")
    assert not row.ok and "3 ran, 2 failed, 1 skipped" in row.detail
    passing = [c for c in cases if c.outcome == rr.PASSED]
    rr.write_junit(passing, out, "dotnet")
    row = rc._junit(out, max_failures=0, min_tests=1, rule="dotnet tests", max_skipped=0)
    assert row.ok, row.detail
    suite = ET.parse(out).getroot().find("testsuite")
    assert suite is not None and suite.get("tests") == "1"
