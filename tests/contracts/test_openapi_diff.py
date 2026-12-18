"""The OpenAPI breaking-change diff (scripts/openapi_diff.py): each rule on a small spec pair,
then the app's own spec against the merge base with origin/main."""

from __future__ import annotations

import copy
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from scripts import openapi_diff
from scripts.openapi_diff import diff

ROOT = Path(__file__).resolve().parents[2]


def spec(result: dict[str, Any], body: dict[str, Any] | None = None, params: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    op: dict[str, Any] = {"responses": {"200": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Result"}}}}}}
    if body is not None:
        op["requestBody"] = {"required": True, "content": {"application/json": {"schema": {"$ref": "#/components/schemas/In"}}}}
    if params is not None:
        op["parameters"] = params
    return {
        "paths": {"/r": {"post": op}},
        "components": {"schemas": {"Result": result, "In": body or {"type": "object", "properties": {}}}},
    }


RESULT = {
    "type": "object",
    "required": ["id", "value", "flag"],
    "properties": {
        "id": {"type": "string"},
        "value": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        "flag": {"type": "string", "enum": ["in_range", "above"]},
        "tags": {"type": "array", "items": {"type": "object", "properties": {"code": {"type": "string"}}}},
    },
}
BODY = {"type": "object", "required": ["lab_id"], "properties": {"lab_id": {"type": "string"}, "mode": {"type": "string", "enum": ["a", "b"]}}}


def _breaking(base: dict[str, Any], head: dict[str, Any]) -> list[str]:
    return [f"{f.where}: {f.what}" for f in diff(base, head) if f.level == "breaking"]


def _changed(change: Any) -> dict[str, Any]:
    result, body = copy.deepcopy(RESULT), copy.deepcopy(BODY)
    change(result, body)
    return spec(result, body)


def test_an_identical_spec_has_no_findings() -> None:
    assert diff(spec(RESULT, BODY), spec(RESULT, BODY)) == []


def test_a_new_response_field_is_allowed() -> None:
    head = _changed(lambda r, b: r["properties"].update(extra={"type": "integer"}))
    assert _breaking(spec(RESULT, BODY), head) == []
    assert any(f.what == "added" and f.where.endswith(".extra") for f in diff(spec(RESULT, BODY), head))


@pytest.mark.parametrize(
    "change,expected",
    [
        (lambda r, b: r["properties"].pop("value"), "200.value: removed"),
        (lambda r, b: r["properties"].update(id={"type": "integer"}), "200.id: type changed"),
        (lambda r, b: r["properties"].update(id={"anyOf": [{"type": "string"}, {"type": "null"}]}), "200.id: may now be null"),
        (lambda r, b: r["required"].remove("flag"), "200.flag: no longer always present"),
        (lambda r, b: r["properties"]["tags"]["items"]["properties"].update(code={"type": "boolean"}), "200.tags[].code: type changed"),
        (lambda r, b: (b["properties"].update(region={"type": "string"}), b["required"].append("region")), "body.region: new required request field"),
        (lambda r, b: b["properties"].update(lab_id={"type": "integer"}), "body.lab_id: type changed"),
        (lambda r, b: b["properties"]["mode"].update(enum=["a"]), "body.mode: no longer accepts ['b']"),
        (lambda r, b: b["required"].append("mode"), "body.mode: now required"),
    ],
    ids=["removed", "retyped", "nullable", "optional", "nested-retyped", "new-required-request", "request-retyped", "enum-narrowed", "now-required"],
)
def test_each_breaking_change_is_reported(change: Any, expected: str) -> None:
    found = _breaking(spec(RESULT, BODY), _changed(change))
    assert any(expected in f for f in found), found


def test_a_response_enum_that_gains_a_value_is_info_only() -> None:
    head = _changed(lambda r, b: r["properties"]["flag"].update(enum=["in_range", "above", "below"]))
    assert _breaking(spec(RESULT, BODY), head) == []
    assert any("may now return ['below']" in f.what for f in diff(spec(RESULT, BODY), head))


def test_parameters_and_paths() -> None:
    base = spec(RESULT, BODY, params=[{"in": "header", "name": "X-Key", "required": False, "schema": {"type": "string"}}])
    optional = spec(RESULT, BODY, params=[*base["paths"]["/r"]["post"]["parameters"], {"in": "query", "name": "q", "required": False, "schema": {"type": "string"}}])
    required = spec(RESULT, BODY, params=[*base["paths"]["/r"]["post"]["parameters"], {"in": "query", "name": "q", "required": True, "schema": {"type": "string"}}])
    tightened = spec(RESULT, BODY, params=[{"in": "header", "name": "x-key", "required": True, "schema": {"type": "string"}}])
    assert _breaking(base, optional) == []
    assert _breaking(base, required) == ["POST /r query q: new required parameter"]
    assert _breaking(base, tightened) == ["POST /r header x-key: parameter now required"]
    gone = copy.deepcopy(base)
    gone["paths"]["/r"]["get"] = gone["paths"]["/r"].pop("post")
    assert "POST /r: operation removed" in _breaking(base, gone)
    assert _breaking(base, {"paths": {}, "components": base["components"]}) == ["/r: path removed"]
    no_200 = copy.deepcopy(base)
    no_200["paths"]["/r"]["post"]["responses"] = {"201": no_200["paths"]["/r"]["post"]["responses"]["200"]}
    assert _breaking(base, no_200) == ["POST /r 200: success response removed"]


def test_the_apps_results_field_removed_is_breaking() -> None:
    head = openapi_diff.current_spec()
    base = copy.deepcopy(head)
    removed = copy.deepcopy(head)
    removed["components"]["schemas"]["ResultOut"]["properties"].pop("lab_out_of_range")
    found = _breaking(base, removed)
    assert found == ["GET /members/{member_id}/results 200[].lab_out_of_range: removed"], found


def _base_ref() -> str:
    got = subprocess.run(["git", "merge-base", "origin/main", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=False)
    return got.stdout.strip() if got.returncode == 0 and got.stdout.strip() else "HEAD"


def test_the_app_has_no_breaking_change_against_main() -> None:
    # Without origin/main (a shallow CI checkout) this compares with HEAD, which still catches
    # an uncommitted breaking change. `make openapi-diff` is the version that needs the base.
    findings = diff(openapi_diff.spec_at(_base_ref()), openapi_diff.current_spec())
    assert [f for f in findings if f.level == "breaking"] == [], [f.__dict__ for f in findings]


def test_the_cli_writes_findings_and_exits_1_on_a_break(tmp_path: Path) -> None:
    base, head = tmp_path / "base.json", tmp_path / "head.json"
    base.write_text(json.dumps(spec(RESULT, BODY)))
    head.write_text(json.dumps(_changed(lambda r, b: r["properties"].pop("id"))))
    out = tmp_path / "findings.json"
    assert openapi_diff.main(["--base-spec", str(base), "--head-spec", str(head), "--json", str(out)]) == 1
    assert json.loads(out.read_text())["findings"][0]["what"] == "removed"
    assert openapi_diff.main(["--base-spec", str(base), "--head-spec", str(base)]) == 0
