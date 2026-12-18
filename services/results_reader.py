"""Turn TRX and JUnit XML from any runner into the one JUnit file the release check reads.

    python -m services.results_reader --out junit-dotnet.xml imaging.trx imaging-junit.xml
    python -m services.results_reader --out junit-dotnet.xml imaging.trx --listed listed.txt

scripts/release_check.py counts <testcase> entries in JUnit XML. dotnet test writes TRX by
default; xUnit, NUnit, Jest and Playwright can each write JUnit, in slightly different shapes.
This reads either format and writes one <testsuites> file with a <testsuite> whose `tests`
attribute equals its testcase count, which is what the release check's JUnit rule requires.

The same test reported by two loggers of one run (TRX and JUnit) is counted once, a generic
method's case and a case of a generic or nested NUnit fixture too, which the two name differently.
Two instantiations of one generic test whose cases display alike (`Fed<Int32>(value: 1)` and
`Fed<Int64>(value: 1)` in TRX) stay two cases, and a case one logger lists twice ran twice: NUnit
cuts a long string in a name, so two fixtures given two connection strings can share one. If the
two loggers disagree on an outcome the reader stops, since one of the files is wrong.

`--listed` takes the output of `dotnet test --list-tests`. Every listed test must appear in
the results; each missing one is written as a failing testcase, so a filtered run cannot
pass the release check. This plays the part `collect` plays for pytest.

Messages keep their first line only and the home folder is replaced with "~", so local
paths from stack traces do not reach the report.
"""

from __future__ import annotations

import argparse
import re
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

TRX_NS = "{http://microsoft.com/schemas/VisualStudio/TeamTest/2010}"
PASSED, FAILED, SKIPPED = "passed", "failed", "skipped"
# TRX outcomes. Anything that is neither a pass nor a deliberate skip counts as a failure.
TRX_OUTCOMES = {"Passed": PASSED, "NotExecuted": SKIPPED, "Inconclusive": SKIPPED}


class ReaderError(ValueError):
    """A results file this reader cannot trust."""


# The type arguments of a generic test method: <Int32> in `Fed<Int32>(value: 1)` or `Demo.Tests.Fed<Int32>(value: 1)`.
TYPE_ARGUMENTS = re.compile(r"^(?P<method>[^(<]+)<[^(]*>(?=\(|$)")


# The class the JUnit logger writes for a case whose class it could not split from the full name: every case of a generic
# or a parametrized nested NUnit fixture, and xUnit's failed case of an open generic class.
UNKNOWN_CLASS = "UnknownNamespace.UnknownType"


def split_full_name(full: str) -> tuple[str, str]:
    """`GF.Holder<Int32>(5).C("a.b")` as (class, case): split at the last dot outside brackets and quotes. A name with no
    such dot has no class."""
    depth, quote, escaped, dot = 0, "", False, -1  # `quote` is the mark that opened the literal `at` is in, "" outside one
    for at, char in enumerate(full):
        if quote:
            quote = quote if escaped or char != quote else ""
            escaped = char == "\\" and not escaped
        elif char in "\"'":
            quote = char
        elif char == "." and depth == 0:
            dot = at
        else:
            depth += (char in "(<[") - (char in ")>]")
    return full[:max(dot, 0)], full[dot + 1:]


def without_type_arguments(name: str) -> str:
    """A test's name as both loggers agree on it. xUnit 2.9 under SDK 11 (measured) writes a generic method's case as
    `Fed<Int32>(value: 1)` in TRX and `Fed(value: 1)` in JUnit; counting both wrote each case twice."""
    return TYPE_ARGUMENTS.sub(r"\g<method>", name, count=1)


@dataclass(frozen=True)
class Case:
    classname: str
    name: str
    outcome: str
    message: str = ""
    seconds: float = 0.0

    @property
    def key(self) -> tuple[str, str]:
        """The name both loggers agree on. Two instantiations of one generic test share it; _same_test tells them apart."""
        return (self.classname, without_type_arguments(self.name))

    @property
    def full_name(self) -> str:
        return f"{self.classname}.{self.name}" if self.classname else self.name


def _clean(text: Optional[str]) -> str:
    first = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    return first.replace(str(Path.home()), "~")[:300]


def _seconds(duration: Optional[str]) -> float:
    """TRX durations look like 00:00:00.3070896."""
    if not duration:
        return 0.0
    try:
        h, m, s = duration.split(":")
        return int(h) * 3600 + int(m) * 60 + float(s)
    except ValueError:
        return 0.0


def read_trx(path: Path) -> list[Case]:
    root = ET.parse(path).getroot()
    if root.tag != f"{TRX_NS}TestRun":
        raise ReaderError(f"{path.name}: not a TRX file (root is {root.tag})")
    classes = {}
    for unit in root.iter(f"{TRX_NS}UnitTest"):
        method = unit.find(f"{TRX_NS}TestMethod")
        if method is not None:
            classes[unit.get("id")] = method.get("className", "")
    cases = []
    for result in root.iter(f"{TRX_NS}UnitTestResult"):
        full = result.get("testName", "")
        classname = classes.get(result.get("testId"), "")
        name = full[len(classname) + 1 :] if classname and full.startswith(classname + ".") else full
        outcome = TRX_OUTCOMES.get(result.get("outcome", ""), FAILED)
        message = result.find(f"{TRX_NS}Output/{TRX_NS}ErrorInfo/{TRX_NS}Message")
        cases.append(Case(classname, name, outcome, _clean(message.text if message is not None else None), _seconds(result.get("duration"))))
    return cases


def read_junit(path: Path) -> list[Case]:
    root = ET.parse(path).getroot()
    if root.tag not in ("testsuites", "testsuite"):
        raise ReaderError(f"{path.name}: not a JUnit file (root is {root.tag})")
    cases = []
    for case in root.iter("testcase"):
        bad = case.find("failure")
        if bad is None:
            bad = case.find("error")
        skipped = case.find("skipped")
        outcome = FAILED if bad is not None else SKIPPED if skipped is not None else PASSED
        message = (bad.get("message") or bad.text) if bad is not None else None
        try:
            seconds = float(case.get("time") or 0)
        except ValueError:
            seconds = 0.0
        classname, name = case.get("classname", ""), case.get("name", "")
        if classname == UNKNOWN_CLASS:
            classname, name = split_full_name(name)
        cases.append(Case(classname, name, outcome, _clean(message), seconds))
    return cases


def read(path: Path) -> list[Case]:
    """Either format, told apart by the root element."""
    try:
        tag = ET.parse(path).getroot().tag
    except ET.ParseError as exc:
        raise ReaderError(f"{path.name}: not XML ({exc})") from exc
    return read_trx(path) if tag.startswith(TRX_NS) else read_junit(path)


def _carries_type_arguments(name: str) -> bool:
    return without_type_arguments(name) != name


def _same_test(case: Case, other: Case) -> bool:
    """Whether two cases of one key are one test: the same name, or one of them a name with no type arguments (a JUnit
    name). `Fed<Int32>(value: 1)` and `Fed<Int64>(value: 1)` are two instantiations of a generic test and stay apart."""
    return case.name == other.name or not (_carries_type_arguments(case.name) and _carries_type_arguments(other.name))


def merge(groups: Iterable[list[Case]]) -> list[Case]:
    """One entry per run of a test; the first file to name a test gives its entry. A test one file lists twice ran twice,
    so it keeps two entries, and the second file's two are the same two. Raises ReaderError when two files disagree on an
    outcome."""
    seen: dict[tuple[str, str], list[Case]] = {}
    for cases in groups:
        before = {key: tuple(kept) for key, kept in seen.items()}  # the runs earlier files name
        unmatched = {key: list(kept) for key, kept in before.items()}  # those of them this file has not named yet
        for case in cases:
            earlier = [other for other in before.get(case.key, ()) if _same_test(case, other)]
            if earlier and case.outcome not in {other.outcome for other in earlier}:
                raise ReaderError(f"{case.full_name}: {' or '.join(sorted({other.outcome for other in earlier}))} in one file and {case.outcome} in another")
            run = next((other for other in unmatched.get(case.key, []) if _same_test(case, other) and other.outcome == case.outcome), None)
            if run is None:
                seen.setdefault(case.key, []).append(case)
            else:
                unmatched[case.key].remove(run)
    return [case for kept in seen.values() for case in kept]


def listed_tests(text: str) -> list[str]:
    """Names from `dotnet test --list-tests` output."""
    lines = text.splitlines()
    try:
        start = next(i for i, line in enumerate(lines) if line.strip() == "The following Tests are available:")
    except StopIteration as exc:
        raise ReaderError("--listed file has no 'The following Tests are available:' line") from exc
    return [line.strip() for line in lines[start + 1 :] if line.startswith("    ") and line.strip()]


def missing_cases(cases: list[Case], listed: list[str]) -> list[Case]:
    """Each listed test no case names. A listed name keeps its type arguments, so it matches a case of the same name, or a
    case whose name has none (a JUnit name) once they are dropped: `Fed<Int64>(value: 1)` is missing when the results hold
    only `Fed<Int32>(value: 1)`."""
    named = {c.full_name for c in cases}
    untyped = {c.full_name for c in cases if not _carries_type_arguments(c.name)}
    return [Case("missing", name, FAILED, "listed by the runner but absent from the results")
            for name in listed if name not in named and without_type_arguments(name) not in untyped]


def write_junit(cases: list[Case], path: Path, suite: str) -> None:
    root = ET.Element("testsuites")
    failed = sum(1 for c in cases if c.outcome == FAILED)
    skipped = sum(1 for c in cases if c.outcome == SKIPPED)
    node = ET.SubElement(root, "testsuite", name=suite, tests=str(len(cases)), failures=str(failed), errors="0", skipped=str(skipped))
    for c in sorted(cases, key=lambda c: c.key):
        tc = ET.SubElement(node, "testcase", classname=c.classname, name=c.name, time=f"{c.seconds:.3f}")
        if c.outcome == FAILED:
            ET.SubElement(tc, "failure", message=c.message or "failed")
        elif c.outcome == SKIPPED:
            ET.SubElement(tc, "skipped", message=c.message)
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)


def summary(cases: list[Case]) -> str:
    failed = sum(1 for c in cases if c.outcome == FAILED)
    skipped = sum(1 for c in cases if c.outcome == SKIPPED)
    return f"{len(cases) - skipped} ran, {failed} failed, {skipped} skipped"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Turn TRX and JUnit XML into the release check's JUnit input.")
    parser.add_argument("inputs", nargs="+", type=Path, help="TRX or JUnit XML files from one run")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--suite", default="dotnet")
    parser.add_argument("--listed", type=Path, help="output of `dotnet test --list-tests`; each missing test is written as a failure")
    args = parser.parse_args(argv)
    try:
        cases = merge(read(p) for p in args.inputs)
        if args.listed:
            cases += missing_cases(cases, listed_tests(args.listed.read_text(encoding="utf-8")))
    except (ReaderError, OSError) as exc:
        print(f"results_reader: {exc}", file=sys.stderr)
        return 2
    if not cases:
        print("results_reader: no test cases in the inputs", file=sys.stderr)
        return 2
    write_junit(cases, args.out, args.suite)
    print(f"{args.suite}: {summary(cases)} -> {args.out}")
    return 1 if any(c.outcome == FAILED for c in cases) else 0


if __name__ == "__main__":
    sys.exit(main())
