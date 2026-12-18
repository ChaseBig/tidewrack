"""Schema inference and generation, tested on invented samples shaped like a lab-results feed."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from datagen.__main__ import main as cli
from datagen.check import conforms, declared_values
from datagen.generate import SchemaError, generate_documents
from datagen.infer import infer_schema, is_pii_key, string_format
from tests.datagen.support import copied


def sample(i: int) -> dict:
    return {
        "patient": {"fname": f"Realname{i}", "lname": "Privateperson", "email": f"real{i}@private.example", "phoneNumber": f"402555{i:04d}", "patientId": f"P-{i:06d}"},
        "reportHash": f"{i:08x}-1111-4111-8111-111111111111",
        "results": [
            {"id": f"{j:08x}-2222-4222-8222-222222222222", "name": "LDL", "status": "final" if j % 2 else "pending", "value": f"{90 + j}.5", "units": "mg/dL" if j else None, "withinRange": bool(j % 2), "collectedOn": f"2026-0{1 + j}-15", "draws": 1 + j}
            for j in range(3)
        ],
        "notes": None if i % 2 else "free text that is unique per member " + str(i),
    }


SAMPLES = [sample(i) for i in range(1, 5)]


@pytest.mark.parametrize(
    "value,fmt",
    [
        ("2b30ee4f-62be-496a-9ccb-cb3d3f660fd2", "uuid"),
        ("2026-07-15", "date"),
        ("2026-07-15T14:05:00+00:00", "datetime"),
        ("a@b.example", "email"),
        ("https://x.test/a", "url"),
        ("41.5", "numeric"),
        ("NONE SEEN", "text"),
    ],
)
def test_string_formats(value: str, fmt: str) -> None:
    assert string_format(value) == fmt


@pytest.mark.parametrize("key", ["fname", "lastName", "email", "phoneNumber", "streetAddress", "zip", "patientId", "dateOfBirth", "confirmationCode", "display_name", "name", "physicianName", "preferredName", "latitude", "lat", "patientIdentifier", "phlebotomyProvider", "drawSite", "collection_site", "facility"])
def test_personal_keys_are_recognized(key: str) -> None:
    assert is_pii_key(key)


@pytest.mark.parametrize("key", ["status", "units", "analyteName", "withinRange", "value", "categoryName", "calculatedTotal", "patientSex", "template", "platform"])
def test_ordinary_keys_are_not_personal(key: str) -> None:
    assert not is_pii_key(key)


def test_schema_captures_shape() -> None:
    root = infer_schema(SAMPLES)["root"]
    results = root["fields"]["results"]
    item = results["items"]["fields"]
    assert (results["min_items"], results["max_items"]) == (3, 3)
    assert item["status"]["enum"] == ["final", "pending"]
    assert item["value"]["format"] == "numeric" and item["value"]["decimals"] == 1
    assert item["units"]["null_rate"] > 0
    assert item["draws"] == {"type": "number", "integer": True, "min": 1, "max": 3, "presence": 1.0}
    assert item["collectedOn"]["format"] == "date"
    assert root["fields"]["notes"]["null_rate"] == 0.5 and "enum" not in root["fields"]["notes"]


@pytest.mark.parametrize(("times", "zone"), [(["2026-07-15T23:50:00Z", "2026-07-16T14:05:00Z"], "Z"), (["2026-07-15T23:50:00+02:00", "2026-07-16T14:05:00+02:00"], "+02:00"), (["2026-07-15T23:50:00", "2026-07-16T14:05"], "")])
def test_a_time_is_generated_with_the_zone_every_sample_writes(times: list[str], zone: str) -> None:
    schema = infer_schema([{"at": time} for time in times])
    assert schema["root"]["fields"]["at"]["zone"] == zone
    assert all(document["at"][16:] == ":00" + zone for document in generate_documents(schema, 5, seed=1))


def test_times_written_with_different_zones_keep_no_zone_and_are_generated_in_utc() -> None:
    schema = infer_schema([{"at": "2026-07-15T23:50:00Z"}, {"at": "2026-07-16T14:05:00-05:00"}])
    assert "zone" not in schema["root"]["fields"]["at"]
    assert all(document["at"].endswith(":00+00:00") for document in generate_documents(schema, 5, seed=1))


def test_schema_stores_no_personal_values() -> None:
    text = json.dumps(infer_schema(SAMPLES))
    for leaked in ("Realname", "Privateperson", "private.example", "402555", "P-0000"):
        assert leaked not in text


def test_generated_documents_conform_and_do_not_leak() -> None:
    schema = infer_schema(SAMPLES)
    docs = generate_documents(schema, 25, seed=3)
    problems = [p for d in docs for p in conforms(d, schema["root"])]
    assert problems == []
    assert copied(SAMPLES, docs, declared_values(schema)) == []
    assert all(d["patient"]["email"].endswith("@example.test") for d in docs)


def test_generation_is_deterministic() -> None:
    schema = infer_schema(SAMPLES)
    assert generate_documents(schema, 3, seed=9) == generate_documents(schema, 3, seed=9)
    assert generate_documents(schema, 3, seed=9) != generate_documents(schema, 3, seed=10)


def test_hints_override_a_path() -> None:
    schema = infer_schema(SAMPLES)
    hints: dict[str, dict[str, Any]] = {"$.results[].status": {"type": "string", "enum": ["corrected"]}, "$.results[].value": {"type": "string", "format": "numeric", "min": 500, "max": 501, "decimals": 0}}
    docs = generate_documents(schema, 5, seed=1, hints=hints)
    assert {r["status"] for d in docs for r in d["results"]} == {"corrected"}
    assert all(500 <= float(r["value"]) <= 501 for d in docs for r in d["results"])


def test_conforms_reports_each_kind_of_break() -> None:
    schema = infer_schema(SAMPLES)["root"]
    doc = generate_documents({"root": schema}, 1, seed=2)[0]
    doc["results"][0]["status"] = "bogus"
    doc["results"][0]["draws"] = 99
    doc["results"][0]["withinRange"] = "yes"
    doc["extra"] = 1
    del doc["reportHash"]
    text = " | ".join(conforms(doc, schema))
    for needle in ("not in enum", "outside 1-3", "string where schema says boolean", "field not in schema", "required field missing"):
        assert needle in text


def test_leak_check_catches_a_copied_value() -> None:
    assert copied(SAMPLES, [{"anything": "contact real2@private.example now"}]) == ["real2@private.example"]


def test_bad_inputs() -> None:
    with pytest.raises(ValueError):
        infer_schema([])
    with pytest.raises(ValueError):
        generate_documents(infer_schema(SAMPLES), 0, seed=1)
    with pytest.raises(SchemaError):
        generate_documents({"nope": 1}, 1, seed=1)
    with pytest.raises(SchemaError):
        generate_documents({"root": {"type": "tuple"}}, 1, seed=1)


def test_the_command_line_check_reads_the_schema_with_the_hints_applied(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    schema, hints, out = tmp_path / "schema.json", tmp_path / "hints.json", tmp_path / "out.json"
    schema.write_text(json.dumps(infer_schema(SAMPLES)), encoding="utf-8")
    hints.write_text(json.dumps({"$.results[].status": {"enum": ["corrected"]}}), encoding="utf-8")
    assert cli(["generate", str(schema), "-n", "2", "--seed", "1", "--hints", str(hints), "--out", str(out)]) == 0
    capsys.readouterr()
    assert cli(["check", str(schema), str(out), "--hints", str(hints)]) == 0
    documents = json.loads(out.read_text(encoding="utf-8"))
    documents[0]["results"][0]["status"] = "final"
    out.write_text(json.dumps(documents), encoding="utf-8")
    assert cli(["check", str(schema), str(out), "--hints", str(hints)]) == 1
    assert "schema: $.results[].status: 'final' not in enum" in capsys.readouterr().out


def test_cli_round_trip(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    files = []
    for i, s in enumerate(SAMPLES):
        f = tmp_path / f"s{i}.json"
        f.write_text(json.dumps(s))
        files.append(str(f))
    schema, out = tmp_path / "schema.json", tmp_path / "out.json"
    assert cli(["infer", *files, "--out", str(schema)]) == 0
    assert cli(["generate", str(schema), "-n", "4", "--seed", "5", "--out", str(out)]) == 0
    assert cli(["check", str(schema), str(out), "--samples", *files]) == 0
    assert "0 schema problem(s), 0 copied sample value(s)" in capsys.readouterr().out
    assert cli(["generate", str(tmp_path / "missing.json"), "--out", str(out)]) == 2


json_scalars = st.one_of(st.none(), st.booleans(), st.integers(-1000, 1000), st.text(max_size=12))
json_docs = st.recursive(json_scalars, lambda c: st.one_of(st.lists(c, max_size=4), st.dictionaries(st.text(min_size=1, max_size=6), c, max_size=4)), max_leaves=15)


@settings(max_examples=60, deadline=None)
@given(docs=st.lists(json_docs, min_size=1, max_size=4), seed=st.integers(0, 10_000))
def test_any_json_can_be_inferred_and_regenerated(docs: list, seed: int) -> None:
    schema = infer_schema(docs)
    for d in generate_documents(schema, 3, seed):
        json.dumps(d)


def test_a_bare_name_every_sample_holds_alike_is_drawn_as_written_and_a_hint_still_replaces_it() -> None:
    schema = infer_schema(SAMPLES)
    assert schema["root"]["fields"]["results"]["items"]["fields"]["name"]["enum"] == ["LDL"]
    docs = generate_documents(schema, 2, seed=1, hints={"$.results[].name": {"type": "string", "enum": ["HDL"]}})
    assert {r["name"] for d in docs for r in d["results"]} == {"HDL"}


# Regressions found by running the tool on an actual export (kept local, never committed).
def test_leak_check_ignores_a_personal_value_that_is_part_of_a_declared_one() -> None:
    # The site name is an enum value in the schema, so the generator may emit it. A physician
    # entered as "Synthetic" is part of it, and finding the word in the output proves no copy.
    samples = [{"fname": "Synthetic", "site": "Synthetic Patient Service Center", "lname": "Secretname"}]
    declared = ["Synthetic Patient Service Center"]
    assert copied(samples, [{"site": "Synthetic Patient Service Center"}], declared) == []
    assert copied(samples, [{"site": "Synthetic Patient Service Center", "note": "ask Secretname"}], declared) == ["Secretname"]
    # Not declared and in one sample only: the site name and the first name inside it are sample values like any other.
    assert copied(samples, [{"site": "Synthetic Patient Service Center"}]) == ["Synthetic", "Synthetic Patient Service Center"]


def test_generated_names_never_come_from_the_pools_of_the_repo_members() -> None:
    from datagen.generate import FAMILY, GIVEN
    from generator.answer_key import FAMILY_NAMES, GIVEN_NAMES

    assert not set(GIVEN) & set(GIVEN_NAMES) and not set(FAMILY) & set(FAMILY_NAMES)


def test_value_seen_once_is_never_stored_in_the_schema() -> None:
    schema = infer_schema([{"nickname": "Uniquevalue", "kind": "a"}])
    assert "Uniquevalue" not in json.dumps(schema)


def test_leak_check_ignores_values_shared_by_samples_under_ordinary_keys() -> None:
    samples = [{"analyteName": "Cortisol", "fname": "Secretname"}, {"analyteName": "Cortisol", "fname": "Othername"}]
    assert copied(samples, [{"x": "Cortisol"}]) == []
    assert copied(samples, [{"x": "Secretname"}]) == ["Secretname"]
