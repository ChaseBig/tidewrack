"""References inside one generated document: ``ref`` and ``shared_within`` hints (datagen/refs.py).

Without them every id in a generated document is drawn on its own: a result's requisition id
matches no requisition, and each requisition carries a different patient.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest

from datagen.__main__ import main as cli
from datagen.generate import SchemaError, generate_documents
from datagen.infer import infer_schema
from datagen.refs import HintError, dangling, leaves, reference_hints, shared_hints, values_at

RESULT = "$[].visits[].results[]"
HINTS: dict[str, dict[str, Any]] = {
    f"{RESULT}.requisitionId": {"ref": "$[].id", "within": "$[]"},
    f"{RESULT}.code": {"ref": f"{RESULT}.labCodes[].externalCode", "within": RESULT},
    "$[].patient.id": {"type": "string", "format": "uuid", "shared_within": "$"},
    "$[].firstVisitId": {"ref": "$[].visits[].id"},
}


def _u(n: int) -> str:
    return str(uuid.UUID(int=n, version=4))


def _sample(base: int) -> list[dict[str, Any]]:
    def requisition(k: int) -> dict[str, Any]:
        rid = _u(base + k)
        results = [
            {"id": _u(base + k + 10 + j), "requisitionId": rid, "code": f"9{k}{j}", "labCodes": [{"externalCode": f"9{k}{j}"}, {"externalCode": f"8{k}{j}"}]}
            for j in range(3)
        ]
        visits = [{"id": _u(base + k + 20), "results": results}, {"id": _u(base + k + 21), "results": results[:2]}]
        return {"id": rid, "firstVisitId": visits[0]["id"], "patient": {"id": _u(base)}, "visits": visits}

    return [requisition(100), requisition(200), requisition(300)]


SCHEMA = infer_schema([_sample(1000), _sample(5000)])


def _documents(count: int = 12, seed: int = 4) -> list[Any]:
    return generate_documents(SCHEMA, count, seed, HINTS)


def test_the_samples_themselves_keep_every_declared_reference() -> None:
    assert dangling([_sample(1000), _sample(5000)], HINTS) == []


def test_without_reference_hints_the_generated_ids_point_at_nothing() -> None:
    documents = generate_documents(SCHEMA, 12, 4, None)
    broken = dangling(documents, HINTS)
    assert len({line.split(": ")[1].split(" holds")[0] for line in broken}) == len(HINTS)


def test_a_result_names_its_own_requisition_and_never_another() -> None:
    documents = _documents()
    seen = 0
    for document in documents:
        assert len(document) == 3
        for requisition in document:
            for visit in requisition["visits"]:
                for result in visit["results"]:
                    seen += 1
                    assert result["requisitionId"] == requisition["id"]
        assert len({r["id"] for r in document}) == 3
    assert seen >= 12 * 3 * 2 * 2


def test_a_code_is_one_of_the_results_own_lab_codes() -> None:
    picked: set[int] = set()
    for document in _documents():
        for requisition in document:
            for visit in requisition["visits"]:
                for result in visit["results"]:
                    own = [c["externalCode"] for c in result["labCodes"]]
                    assert len(own) == 2 and result["code"] in own
                    picked.add(own.index(result["code"]))
    assert picked == {0, 1}


def test_one_patient_id_in_a_document_and_another_in_the_next() -> None:
    documents = _documents()
    per_document = [{r["patient"]["id"] for r in d} for d in documents]
    assert all(len(ids) == 1 for ids in per_document)
    assert len(set().union(*per_document)) == len(documents)


def test_a_reference_without_a_scope_may_pick_any_value_in_the_document() -> None:
    own = other = 0
    for document in _documents(count=40):
        every = {v["id"] for r in document for v in r["visits"]}
        for requisition in document:
            assert requisition["firstVisitId"] in every
            if requisition["firstVisitId"] in {v["id"] for v in requisition["visits"]}:
                own += 1
            else:
                other += 1
    assert own > 0 and other > 0


def test_generated_documents_keep_their_references_and_the_same_seed_gives_the_same_documents() -> None:
    assert dangling(_documents(), HINTS) == []
    assert _documents() == _documents()
    assert _documents(seed=5) != _documents(seed=4)


def test_an_ordinary_hint_still_applies_and_declares_no_reference() -> None:
    plain = {f"{RESULT}.code": {"type": "string", "enum": ["a", "b"]}}
    documents = generate_documents(SCHEMA, 5, 4, plain)
    codes = {x["code"] for d in documents for r in d for v in r["visits"] for x in v["results"]}
    assert codes == {"a", "b"}
    assert dangling(documents, plain) == []


@pytest.mark.parametrize(
    ("path", "change", "words"),
    [
        (f"{RESULT}.requisitionId", lambda d: d[0]["visits"][0]["results"][0].__setitem__("requisitionId", d[1]["id"]), "not found at $[].id"),
        (f"{RESULT}.code", lambda d: d[0]["visits"][0]["results"][0].__setitem__("code", d[0]["visits"][0]["results"][1]["code"] + "0"), "not found at"),
        ("$[].patient.id", lambda d: d[2]["patient"].__setitem__("id", _u(7)), "more than one value within $"),
        ("$[].firstVisitId", lambda d: d[0].__setitem__("firstVisitId", _u(7)), "not found at $[].visits[].id"),
    ],
)
def test_a_broken_reference_is_reported_by_path_and_without_its_value(path: str, change: Any, words: str) -> None:
    documents = _documents(count=2)
    change(documents[1])
    [line] = dangling(documents, HINTS)
    assert line.startswith(f"document 1: {path} ") and words in line
    assert _u(7) not in line and documents[1][1]["id"] not in line


def test_a_null_where_a_reference_would_be_is_not_a_broken_reference() -> None:
    documents = _documents(count=1)
    documents[0][0]["firstVisitId"] = None
    assert dangling(documents, HINTS) == []


@pytest.mark.parametrize(
    ("hints", "words"),
    [
        ({"$[].id": {"ref": "items[].id"}}, "must be a path"),
        ({"$[].id": {"ref": "$..id"}}, "must be a path"),
        ({"$[].id": {"ref": 5}}, "must be a path"),
        ({f"{RESULT}.requisitionId": {"ref": "$[].id", "within": "$[].visits[]"}}, "is not under $[].visits[]"),
        ({"$[].firstVisitId": {"ref": "$[].visits[].id", "within": "$[].visits[]"}}, "is not under its own within"),
        ({"$[].id": {"ref": "$[].id"}}, "refers to itself"),
        ({"$[].patient.id": {"shared_within": "$[].visits[]"}}, "is not under its own shared_within"),
        ({"$[].patient.id": {"shared_within": "$[].patient.id"}}, "is not under its own shared_within"),
        ({"$[].patient.id": {"shared_within": "$", "ref": "$[].id"}}, "not both"),
        ({"$[].firstVisitId": {"ref": "$[].visits[].missing"}}, "nothing to refer to at $[].visits[].missing"),
        ({f"{RESULT}.code": {"ref": f"{RESULT}.missing[].x", "within": RESULT}}, f"within {RESULT}"),
        ({"$": {"ref": "$[].id"}}, "the document itself"),
    ],
)
def test_a_reference_hint_that_cannot_be_honored_stops_generation(hints: dict[str, dict[str, Any]], words: str) -> None:
    with pytest.raises(SchemaError) as caught:
        generate_documents(SCHEMA, 1, 0, hints)
    assert words in str(caught.value)


def test_hint_readers_refuse_the_same_hints_and_skip_ordinary_ones() -> None:
    with pytest.raises(HintError, match="refers to itself"):
        reference_hints({"$[].id": {"ref": "$[].id"}})
    with pytest.raises(HintError, match="not both"):
        shared_hints({"$[].patient.id": {"shared_within": "$", "ref": "$[].id"}})
    ordinary = {"$[].x": {"enum": ["a"]}, "$[].y": "not a hint object"}
    assert reference_hints(ordinary) == {} and shared_hints(ordinary) == {} and reference_hints(None) == {}  # type: ignore[arg-type]
    assert reference_hints(HINTS)[f"{RESULT}.requisitionId"] == ("$[].id", "$[]")
    assert shared_hints(HINTS) == {"$[].patient.id": "$"}


def test_values_at_reads_fields_and_arrays_and_gives_nothing_for_what_is_absent() -> None:
    doc = {"a": [{"b": 1, "c": [[2, 3], [4]]}, {"b": 5}, 6], "d": None}
    assert values_at(doc, "$") == [doc]
    assert values_at(doc, "$.a[].b") == [1, 5]
    assert values_at(doc, "$.a[].c[][]") == [2, 3, 4]
    assert values_at(doc, "$.d") == [None]
    assert values_at(doc, "$.a.b") == [] and values_at(doc, "$.zzz[]") == [] and values_at(doc, "$.d[]") == []
    with pytest.raises(HintError, match="must be a path"):
        values_at(doc, "a.b")


def test_leaves_names_each_value_with_its_path_and_enclosing_nodes() -> None:
    doc = [{"a": 1, "b": [2, {"c": 3}]}]
    found = [(path, value, [p for p, _ in ancestors]) for _, _, path, value, ancestors in leaves(doc)]
    assert found == [
        ("$[].a", 1, ["$", "$[]"]),
        ("$[].b[]", 2, ["$", "$[]", "$[].b"]),
        ("$[].b[].c", 3, ["$", "$[]", "$[].b", "$[].b[]"]),
    ]
    assert list(leaves("just text")) == []


def test_the_command_line_check_fails_on_a_broken_reference_and_passes_on_kept_ones(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    schema, hints, out = tmp_path / "schema.json", tmp_path / "hints.json", tmp_path / "synthetic.json"
    schema.write_text(json.dumps(SCHEMA), encoding="utf-8")
    hints.write_text(json.dumps(HINTS), encoding="utf-8")
    assert cli(["generate", str(schema), "-n", "3", "--seed", "4", "--hints", str(hints), "--out", str(out)]) == 0
    capsys.readouterr()
    assert cli(["check", str(schema), str(out), "--hints", str(hints)]) == 0
    assert capsys.readouterr().out.strip() == "0 schema problem(s), 0 copied sample value(s), 0 broken reference(s)"
    assert cli(["check", str(schema), str(out)]) == 0
    assert capsys.readouterr().out.strip() == "0 schema problem(s), 0 copied sample value(s)"
    documents = json.loads(out.read_text(encoding="utf-8"))
    documents[2][0]["visits"][0]["results"][0]["requisitionId"] = _u(7)
    out.write_text(json.dumps(documents), encoding="utf-8")
    assert cli(["check", str(schema), str(out), "--hints", str(hints)]) == 1
    printed = capsys.readouterr().out.splitlines()
    assert printed == [f"reference: document 2: {RESULT}.requisitionId holds a value not found at $[].id", "0 schema problem(s), 0 copied sample value(s), 1 broken reference(s)"]


def test_the_command_line_names_a_bad_reference_hint_and_exits_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    schema, hints, out = tmp_path / "schema.json", tmp_path / "hints.json", tmp_path / "synthetic.json"
    schema.write_text(json.dumps(SCHEMA), encoding="utf-8")
    hints.write_text(json.dumps({"$[].id": {"ref": "$[].id"}}), encoding="utf-8")
    assert cli(["generate", str(schema), "--hints", str(hints), "--out", str(out)]) == 2
    assert "refers to itself" in capsys.readouterr().err and not out.exists()
    out.write_text("[]", encoding="utf-8")
    assert cli(["check", str(schema), str(out), "--hints", str(hints)]) == 2
    assert "refers to itself" in capsys.readouterr().err
