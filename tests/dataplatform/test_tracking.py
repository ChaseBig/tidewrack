"""Events are checked against the registry when they are emitted, and the registry follows its evolution rules."""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from dataplatform.evolution import breaking_changes, main, published_changes, registry_problems
from dataplatform.faults import tracker_settings
from dataplatform.tracking import REGISTRY, Registry, Tracker, load_registry, member_key, parse_version

WHEN = "2026-07-16T09:00:00Z"
GOOD = {
    "result_viewed": {"result_id": "r-1", "biomarker_code": "91234567", "surface": "web"},
    "booking_started": {"lab_partner": "Synthetic Lab", "surface": "ios"},
    "booking_completed": {"booking_id": "b-1", "lab_partner": "Synthetic Lab", "slot_start": "2026-09-01T14:00:00Z"},
    "ai_summary_opened": {"summary_version": "t1", "surface": "android"},
}


def _tracker(**kw: Any) -> tuple[Tracker, list[dict[str, Any]]]:
    written: list[dict[str, Any]] = []
    return Tracker(load_registry(), written.append, **kw), written


@pytest.mark.parametrize("event", sorted(GOOD))
def test_a_valid_event_is_written_once(event: str) -> None:
    tracker, written = _tracker()
    assert tracker.emit(event, "member-1", WHEN, GOOD[event]) is True
    assert len(written) == 1 and tracker.accepted == 1 and not tracker.rejected
    assert written[0]["member_key"] == member_key("member-1") != "member-1"
    published = sorted((f.stem for f in (REGISTRY / event).glob("*.json")), key=lambda v: tuple(int(x) for x in v.split(".")))
    assert written[0]["version"] == published[-1]


BAD = [
    ("result_viewed", {"result_id": "r-1", "biomarker_code": "91234567"}, "missing surface"),
    ("result_viewed", {"result_id": "r-1", "biomarker_code": "1234", "surface": "web"}, "bad code"),
    ("result_viewed", {"result_id": "r-1", "biomarker_code": "91234567", "surface": "tv"}, "unknown surface"),
    ("result_viewed", {**GOOD["result_viewed"], "email": "a@example.test"}, "extra field"),
    ("booking_completed", {**GOOD["booking_completed"], "slot_start": 1756735200}, "retyped field"),
    ("booking_completed", {**GOOD["booking_completed"], "slot_start": "Sept 1"}, "bad timestamp"),
]


@pytest.mark.parametrize("event,props,why", BAD, ids=[b[2] for b in BAD])
def test_an_invalid_event_is_counted_and_never_written(event: str, props: dict[str, Any], why: str) -> None:
    tracker, written = _tracker()
    assert tracker.emit(event, "member-1", WHEN, props) is False, why
    assert written == [] and tracker.accepted == 0
    assert tracker.rejected[event] == 1 and len(tracker.reasons) == 1


def test_an_unregistered_event_or_version_is_rejected() -> None:
    tracker, written = _tracker()
    assert tracker.emit("page_scrolled", "m", WHEN, {}) is False
    assert tracker.emit("result_viewed", "m", WHEN, GOOD["result_viewed"], version="9.0") is False
    assert tracker.emit("result_viewed", "m", "yesterday", GOOD["result_viewed"]) is False
    assert written == [] and sum(tracker.rejected.values()) == 3
    assert "has no version 9.0" in " ".join(tracker.reasons)


def test_a_pinned_client_uses_its_version() -> None:
    tracker, written = _tracker(pinned={"ai_summary_opened": "1.0"})
    assert tracker.emit("ai_summary_opened", "m", WHEN, GOOD["ai_summary_opened"])
    assert written[0]["version"] == "1.0"
    # results_count arrived in 1.1, so a 1.0 client may not send it.
    assert not tracker.emit("ai_summary_opened", "m", WHEN, {**GOOD["ai_summary_opened"], "results_count": 3})
    assert tracker.emit("ai_summary_opened", "m", WHEN, {**GOOD["ai_summary_opened"], "results_count": 3}, version="1.1")


def test_the_skip_validation_fault_writes_bad_events() -> None:
    assert tracker_settings({"tracker_skips_validation"}) == {"validate": False}
    tracker, written = _tracker(**tracker_settings({"tracker_skips_validation"}))
    assert tracker.emit("result_viewed", "m", WHEN, {"surface": "tv"})
    assert len(written) == 1 and not tracker.rejected


def test_unknown_faults_and_versions_raise() -> None:
    with pytest.raises(ValueError, match="unknown data fault"):
        load_registry(faults=frozenset({"nope"}))
    with pytest.raises(ValueError, match="major"):
        parse_version("1")
    with pytest.raises(KeyError, match="unknown event"):
        load_registry().versions("nope")


def test_the_registry_at_head_follows_the_rules() -> None:
    assert registry_problems(load_registry()) == []
    assert main([]) == 0


def test_the_planted_breaking_change_is_caught() -> None:
    problems = registry_problems(load_registry(faults=frozenset({"event_breaking_change"})))
    assert problems == ["booking_completed 1.1 retypes slot_start from string to integer; that needs version 2.0"]


BASE = {"type": "object", "properties": {"a": {"type": "string"}, "s": {"type": "string", "enum": ["x", "y"]}}, "required": ["a"], "additionalProperties": False}


def _with(**changes: Any) -> dict[str, Any]:
    new = copy.deepcopy(BASE)
    for key, value in changes.items():
        if key == "props":
            new["properties"] = value
        else:
            new[key] = value
    return new


@pytest.mark.parametrize(
    "new,expected",
    [
        (_with(props={**BASE["properties"], "b": {"type": "integer"}}), []),
        (_with(props={**BASE["properties"], "s": {"type": "string", "enum": ["x", "y", "z"]}}), []),
        (_with(props={"s": BASE["properties"]["s"]}), ["removes a"]),
        (_with(props={**BASE["properties"], "a": {"type": "integer"}}), ["retypes a from string to integer"]),
        (_with(props={**BASE["properties"], "s": {"type": "string", "enum": ["x"]}}), ["narrows the values of s"]),
        (_with(props={**BASE["properties"], "b": {"type": "integer"}}, required=["a", "b"]), ["makes b required"]),
        (_with(required=[]), ["makes a optional"]),
        (_with(additionalProperties=True), ["allows extra properties"]),
    ],
    ids=["optional field", "wider enum", "removed", "retyped", "narrower enum", "new required", "now optional", "open"],
)
def test_breaking_change_rules(new: dict[str, Any], expected: list[str]) -> None:
    assert breaking_changes(BASE, new) == expected


BOOKING = {
    "type": "object",
    "properties": {"booking_id": {"type": "string", "minLength": 1}, "lab_partner": {"type": "string", "minLength": 1}, "party": {"type": "integer", "minimum": 1, "maximum": 6}},
    "required": ["booking_id", "lab_partner"],
    "additionalProperties": False,
}


def _booking(name: str, **constraints: Any) -> dict[str, Any]:
    new = copy.deepcopy(BOOKING)
    new["properties"][name].update(constraints)
    return new


@pytest.mark.parametrize(
    "new,expected",
    [
        (_booking("booking_id", enum=["bk-1", "bk-2"]), ["adds enum to booking_id"]),
        (_booking("lab_partner", pattern="^Synthetic"), ["adds pattern to lab_partner"]),
        (_booking("booking_id", maxLength=1), ["adds maxLength to booking_id"]),
        (_booking("lab_partner", const="Synthetic Lab"), ["adds const to lab_partner"]),
    ],
    ids=["E1 enum on a free string", "E2 pattern", "E3 maxLength", "E4 const"],
)
def test_a_constraint_added_to_an_existing_property_is_breaking(new: dict[str, Any], expected: list[str]) -> None:
    assert breaking_changes(BOOKING, new) == expected


@pytest.mark.parametrize(
    "new,expected",
    [
        (_booking("booking_id", minLength=2), ["raises minLength of booking_id from 1 to 2"]),
        (_booking("party", minimum=2), ["raises minimum of party from 1 to 2"]),
        (_booking("party", maximum=4), ["lowers maximum of party from 6 to 4"]),
        (_booking("party", format="int32"), ["adds format to party"]),
        (_booking("booking_id", minLength=0), []),
        (_booking("party", minimum=0, maximum=8), []),
    ],
    ids=["longer minimum length", "higher minimum", "lower maximum", "new format", "shorter minimum length", "wider bounds"],
)
def test_a_tightened_constraint_is_breaking_and_a_loosened_one_is_not(new: dict[str, Any], expected: list[str]) -> None:
    assert breaking_changes(BOOKING, new) == expected


def test_a_changed_pattern_is_breaking_in_either_direction() -> None:
    old = _booking("lab_partner", pattern="^Synthetic")
    assert breaking_changes(old, _booking("lab_partner", pattern="^Syn")) == ["changes pattern of lab_partner"]
    assert breaking_changes(old, old) == []


def test_a_constraint_added_in_a_minor_version_fails_the_registry_check() -> None:
    registry = Registry({"booking_completed": {"1.0": BOOKING, "1.1": _booking("booking_id", maxLength=1)}}, {})
    assert registry_problems(registry) == ["booking_completed 1.1 adds maxLength to booking_id; that needs version 2.0"]
    assert registry_problems(Registry({"booking_completed": {"1.0": BOOKING, "2.0": _booking("booking_id", maxLength=1)}}, {})) == []


def test_version_numbering_rules() -> None:
    assert registry_problems(Registry({"e": {"1.0": BASE, "2.0": _with(props={})}}, {})) == []
    found = registry_problems(Registry({"e": {"1.0": BASE, "1.2": BASE, "3.0": BASE, "4.1": BASE}}, {}))
    assert found == ["e: 1.2 skips a minor version after 1.0", "e: 3.0 skips a major version after 1.2", "e: a new major starts at .0, found 4.1"]
    assert registry_problems(Registry({"e": {"2.0": BASE}}, {})) == ["e: the first version must be 1.0, found 2.0"]
    assert registry_problems(Registry({"e": {"1.0": _with(additionalProperties=True)}}, {})) == ["e 1.0: must set additionalProperties to false"]


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args], cwd=repo, check=True, capture_output=True)


def test_a_published_version_file_may_not_change(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(REGISTRY, repo / "registry")
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    root = repo / "registry"
    assert published_changes("HEAD", root) == []
    path = root / "result_viewed" / "1.0.json"
    schema = json.loads(path.read_text())
    schema["properties"]["surface"]["enum"].append("watch")
    path.write_text(json.dumps(schema))
    (root / "booking_started" / "1.0.json").unlink()
    assert published_changes("HEAD", root) == [
        "registry/booking_started/1.0.json: published on HEAD and deleted",
        "registry/result_viewed/1.0.json: published on HEAD and edited; add a new version file instead",
    ]
    with pytest.raises(RuntimeError, match="ls-tree"):
        published_changes("no-such-ref", root)


def test_latest_is_the_highest_version_not_the_first_listed() -> None:
    schemas = {"e": {"1.10": {}, "1.2": {}, "1.0": {}, "2.0": {}}}
    registry = Registry(schemas=schemas, envelope={})
    assert registry.latest("e") == "2.0"
    assert registry.versions("e") == ["1.0", "1.2", "1.10", "2.0"]


def test_an_events_member_key_is_the_silver_key_for_the_same_id() -> None:
    """Events join to silver on member_key, so both sides must hash the id as given, capitals included."""
    import duckdb

    from dataplatform.pipeline import _key

    for member_id in ("member-1", "Member-1", "MEMBER-1", "3F2504E0-4F89-11D3-9A0C-0305E82C3301"):
        row = duckdb.connect().execute(f"SELECT {_key('?')}", [member_id]).fetchone()
        assert row is not None and row[0] == member_key(member_id), member_id
    assert member_key("Member-1") != member_key("member-1")
