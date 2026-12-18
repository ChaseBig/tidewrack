"""Golden-data tests: a seeded member's answer key must be what the oracles say of its payload.

A member's expectations are the oracles' calls as generator/answer_table.json holds them. Here the
oracles parse the member-app payload from scratch, and again from the FHIR R4 export, and must
reach the same call for every biomarker, scenario and sex: a result built or exported with a
different text or range than the one the table's call was made on shows as a disagreement. The
class each scenario is built to reach comes from plain arithmetic, and
tests/generator/test_answer_table.py holds it to the oracles' call.
"""

from __future__ import annotations

import dataclasses
import re
from datetime import datetime
from typing import Any, Iterator

import pytest

from generator.answer_key import FAMILY_NAMES, GIVEN_NAMES
from generator.catalog import CATALOG, Sex
from generator.fhir import bundles, export
from generator.member_app import MemberAppMember, member
from generator.scenarios import Scenario
from oracles.ranges import parse_range
from oracles.results import Classification, classify, parse_result
from quality.fhir_validate import PriorVersions, members

ALL = list(Scenario)


def display_of(obs: dict[str, Any]) -> str:
    """Rebuild what the member sees from the FHIR resource alone."""
    if "valueString" in obs:
        return obs["valueString"]
    if "valueCodeableConcept" in obs:
        return obs["valueCodeableConcept"]["text"]
    q = obs["valueQuantity"]
    v = f"{q['value']:g}"
    return f"{q['comparator']}{v}" if "comparator" in q else v


def range_of(obs: dict[str, Any]) -> str | None:
    rr = obs.get("referenceRange")
    return rr[0]["text"] if rr else None


@pytest.fixture(params=[Sex.MALE, Sex.FEMALE], ids=lambda s: s.value)
def generated(request: pytest.FixtureRequest) -> tuple[Sex, dict[str, Any], list[Any]]:
    m = member(seed=7, sex=request.param, scenarios=ALL)
    return request.param, export(m), m.expectations


def observations(bundle: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {e["resource"]["id"]: e["resource"] for e in bundle["entry"] if e["resource"]["resourceType"] == "Observation"}


@pytest.mark.parametrize("sex", [Sex.MALE, Sex.FEMALE], ids=lambda s: s.value)
def test_generator_and_oracles_agree_on_the_member_app_payload(sex: Sex) -> None:
    m = member(seed=7, sex=sex, scenarios=ALL)
    by_id = {r["id"]: r for r in m.results}
    disagreements = []
    for exp in m.expectations:
        if exp.pending:
            continue
        r = by_id[exp.result_id]
        got = classify(parse_result(r["testResult"]), parse_range(r["questReferenceRange"]))
        if got.value != exp.expected:
            disagreements.append((exp.biomarker, exp.scenario, r["testResult"], r["questReferenceRange"], exp.expected, got.value))
    assert disagreements == [], f"{sex.value}: {disagreements}"


def test_generator_and_oracles_agree_on_the_fhir_export(generated) -> None:
    sex, bundle, key = generated
    obs = observations(bundle)
    disagreements = []
    for exp in key:
        if exp.pending:
            continue
        o = obs[exp.result_id]
        got = classify(parse_result(display_of(o)), parse_range(range_of(o)))
        if got.value != exp.expected:
            disagreements.append((exp.biomarker, exp.scenario, display_of(o), range_of(o), exp.expected, got.value))
    assert disagreements == [], f"{sex.value}: {disagreements}"


def test_every_scenario_is_produced_somewhere() -> None:
    produced: set[str] = set()
    for sex in Sex:
        produced |= {e.scenario for e in member(seed=1, sex=sex, scenarios=ALL).expectations}
    assert produced == {s.value for s in Scenario}


def test_censored_results_use_fhir_comparator(generated) -> None:
    _, bundle, key = generated
    obs = observations(bundle)
    censored = [e for e in key if e.scenario in ("censored_at_cutoff", "below_detection", "above_reportable")]
    assert censored, "expected at least one censored case"
    for e in censored:
        q = obs[e.result_id]["valueQuantity"]
        assert q["comparator"] in ("<", ">")


def test_pending_results_have_no_value(generated) -> None:
    _, bundle, key = generated
    obs = observations(bundle)
    pending = [obs[e.result_id] for e in key if e.pending]
    assert pending
    for o in pending:
        assert o["status"] == "registered"
        assert "valueQuantity" not in o and "valueString" not in o and "issued" not in o


def test_only_the_missing_unit_scenario_drops_units(generated) -> None:
    _, bundle, key = generated
    obs = observations(bundle)
    for e in key:
        q = obs[e.result_id].get("valueQuantity")
        if q is None:
            continue
        has_unit = "unit" in q
        expect_unit = CATALOG[e.biomarker].unit is not None and e.scenario != "missing_unit"
        assert has_unit == expect_unit, (e.biomarker, e.scenario)


# The closed start of each priority 1 entry with no upper end, typed from the catalog.
HIGH_CUTOFFS = {"glucose": 400, "ldl_c": 190, "triglycerides": 500, "potassium": 6.5}


def test_critical_cases_are_at_or_above_threshold(generated) -> None:
    _, bundle, key = generated
    obs = observations(bundle)
    crit = [e for e in key if e.critical]
    assert crit
    for e in crit:
        assert obs[e.result_id]["valueQuantity"]["value"] >= HIGH_CUTOFFS[e.biomarker]
        assert e.expected == Classification.ABOVE.value


def test_sex_specific_ranges_change_the_answer() -> None:
    ferritin = CATALOG["ferritin"]
    value = parse_result("20")
    assert classify(value, parse_range(ferritin.range_text_for(Sex.FEMALE))) is Classification.IN_RANGE
    assert classify(value, parse_range(ferritin.range_text_for(Sex.MALE))) is Classification.BELOW


def test_same_seed_same_output_different_seed_different_ids() -> None:
    a = export(member(seed=3, sex=Sex.MALE, scenarios=ALL))
    b = export(member(seed=3, sex=Sex.MALE, scenarios=ALL))
    c = export(member(seed=4, sex=Sex.MALE, scenarios=ALL))
    assert a == b
    assert a["entry"][0]["resource"]["id"] != c["entry"][0]["resource"]["id"]


# The answer key's classification words, as it writes them in `expected`.
ANSWER_KEY_WORDS = ("in_range", "above", "below", "qualitative_match", "qualitative_mismatch", "no_range", "indeterminate")
# The answer key also names the scenario each result was built for, in the words generator/scenarios.py declares.
SCENARIO_WORDS = tuple(s.value for s in Scenario)
# Three HL7 codings the export must write as HL7 spells them, though their code or display spells a scenario word:
# the v3 interpretation codes N "Normal" and HH "Critical high", and the reference range meaning "normal" "Normal Range".
# Each is allowed only as that whole coding, so "Normal" or "Critical high" anywhere else is still refused.
HL7_CODINGS = (
    {"system": "http://terminology.hl7.org/CodeSystem/v3-ObservationInterpretation", "code": "N", "display": "Normal"},
    {"system": "http://terminology.hl7.org/CodeSystem/v3-ObservationInterpretation", "code": "HH", "display": "Critical high"},
    {"system": "http://terminology.hl7.org/CodeSystem/referencerange-meaning", "code": "normal", "display": "Normal Range"},
)


def _spelling(text: str) -> str:
    """`text` with each camel-case hump split, case-folded, and each run of spaces, underscores and hyphens made one
    underscore, so "In Range", "in-range" and "inRange" all read "in_range"."""
    return re.sub(r"[ _-]+", "_", re.sub(r"(?<=[a-z])(?=[A-Z])", "_", text).casefold())


REFUSED_WORDS = frozenset(_spelling(word) for word in ANSWER_KEY_WORDS + SCENARIO_WORDS)


def refused_words(text: str) -> list[str]:
    """The refused words `text` spells as whole words, sorted: in its _spelling, each bounded by an end of the text or
    by a character that is not a letter, so "just_above" and "above1" hold "above" and "abnormal" holds no "normal"."""
    spelt = _spelling(text)
    return sorted(word for word in REFUSED_WORDS if re.search(rf"(?<![a-z]){word}(?![a-z])", spelt))


def _beside_hl7_codings(node: Any) -> Any:
    """`node` with every coding of HL7_CODINGS taken out of the lists that hold it."""
    if isinstance(node, dict):
        return {key: _beside_hl7_codings(value) for key, value in node.items()}
    if isinstance(node, list):
        return [_beside_hl7_codings(value) for value in node if value not in HL7_CODINGS]
    return node


def test_the_forbidden_words_are_every_classification_the_answer_key_writes() -> None:
    """Both as the values it writes and, case-folded, as the Classification member names."""
    assert set(ANSWER_KEY_WORDS) == {c.value for c in Classification}
    assert set(ANSWER_KEY_WORDS) == {c.name.casefold() for c in Classification}


@pytest.mark.parametrize(
    ("text", "refused"),
    [
        ("in range", ["in_range"]),
        ("Result In-Range", ["in_range"]),
        ("inRange", ["in_range"]),
        ("QUALITATIVE  MISMATCH", ["qualitative_mismatch"]),
        ("qualitativeMismatch", ["qualitative_mismatch"]),
        ("no - range", ["no_range"]),
        ("Critical high", ["critical_high"]),
        ("Just Above", ["above", "just_above"]),
        ("belowDetection", ["below", "below_detection"]),
        ("at-high-edge", ["at_high_edge"]),
        ("Normal Range", ["normal"]),
        ("above1", ["above"]),
        ("IN_RANGE2", ["in_range"]),
        ("2below", ["below"]),
        ("within range", []),
        ("Abnormal", []),
        ("Critical abnormal", []),
        ("Quest reference range", []),
    ],
)
def test_a_refused_word_is_found_in_any_spelling_and_only_as_a_whole_word(text: str, refused: list[str]) -> None:
    assert refused_words(text) == refused


def test_the_refused_words_hold_the_scenario_names() -> None:
    assert {"critical_high", "just_above", "below_detection", "at_high_edge", "missing_unit", "pending"} <= REFUSED_WORDS


def test_an_hl7_coding_is_allowed_only_whole() -> None:
    """The HH coding goes. The same display with another code, HL7's code N with another display, and the
    interpretation's own text stay, and are refused."""
    interpretation = {
        "coding": [
            {"system": "http://terminology.hl7.org/CodeSystem/v3-ObservationInterpretation", "code": "HH", "display": "Critical high"},
            {"system": "http://terminology.hl7.org/CodeSystem/v3-ObservationInterpretation", "code": "H", "display": "Critical high"},
            {"system": "http://terminology.hl7.org/CodeSystem/v3-ObservationInterpretation", "code": "N", "display": "in range"},
        ],
        "text": "Normal",
    }
    left = _beside_hl7_codings(interpretation)
    assert left == {
        "coding": [
            {"system": "http://terminology.hl7.org/CodeSystem/v3-ObservationInterpretation", "code": "H", "display": "Critical high"},
            {"system": "http://terminology.hl7.org/CodeSystem/v3-ObservationInterpretation", "code": "N", "display": "in range"},
        ],
        "text": "Normal",
    }
    assert refused_words(repr(left)) == ["critical_high", "in_range", "normal"]


@pytest.mark.parametrize(("m", "priors"), [pytest.param(m, priors, id=label) for label, m, priors in members()])
def test_the_export_reads_nothing_of_the_answer_key(m: MemberAppMember, priors: PriorVersions) -> None:
    """Each synthetic member `make fhir-validate` exports writes the same Bundles with its answer key emptied. So the
    export reads nothing of `m.expectations`, and no spelling, abbreviation, split or absence (a field dropped where
    the key says something) can carry it. The word guards below are the second line: they name the word, and they
    read the Bundle whatever it was built from."""
    assert m.expectations, "a member with no answer key proves nothing here"
    assert bundles(m, priors) == bundles(dataclasses.replace(m, expectations=[]), priors)


def test_answer_key_is_not_inside_the_resources(generated) -> None:
    """The Bundle's repr, field names included and HL7_CODINGS taken out, read in its _spelling: it holds neither
    answer-key field name ("expected", "scenario") and spells no refused word."""
    _, bundle, _ = generated
    text = repr(_beside_hl7_codings(bundle))
    assert "expected" not in _spelling(text) and "scenario" not in _spelling(text)
    assert refused_words(text) == []


def _strings(node: Any) -> Iterator[str]:
    if isinstance(node, dict):
        for value in node.values():
            yield from _strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _strings(value)
    elif isinstance(node, str):
        yield node


def test_no_string_value_in_the_bundle_holds_an_answer_key_word(generated) -> None:
    """Each string value of the Bundle outside HL7_CODINGS, read one at a time (an interpretation's text, a note and an
    extension's value included): none spells a refused word. A sentence using "above" or "normal" in any case would
    be refused too: no such string of the 43 Bundles `make fhir-validate` exports spells one, so no prose collides."""
    _, bundle, _ = generated
    strings = list(_strings(_beside_hl7_codings(bundle)))
    assert len(strings) > 1_000
    assert [(value, refused_words(value)) for value in strings if refused_words(value)] == []


def test_no_real_looking_personal_data(generated) -> None:
    _, bundle, _ = generated
    pat = bundle["entry"][0]["resource"]
    name = pat["name"][0]
    assert name["given"][0] in GIVEN_NAMES and name["family"] in FAMILY_NAMES
    assert pat["telecom"][0]["value"].endswith("@example.test")
    # Remove UUIDs first: their hex groups can contain long digit runs.
    flat = re.sub(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "<id>", repr(bundle))
    assert not re.search(r"(?<![\d.])\+?1?\d{10}(?![\d.])", flat), "phone-number-like digits found"
    assert all("synthetic" in repr(e["resource"]["meta"]) for e in bundle["entry"])


def test_every_observation_has_required_fhir_fields(generated) -> None:
    _, bundle, _ = generated
    [patient_url] = [e["fullUrl"] for e in bundle["entry"] if e["resource"]["resourceType"] == "Patient"]
    for o in observations(bundle).values():
        assert o["status"] in ("final", "registered")
        assert o["code"]["coding"][0]["system"] == "http://loinc.org"
        assert re.fullmatch(r"\d{1,7}-\d", o["code"]["coding"][0]["code"])
        assert o["subject"]["reference"] == patient_url
        assert "effectiveDateTime" in o


def test_bad_seed_type_is_rejected() -> None:
    with pytest.raises(TypeError):
        member(seed="7", sex=Sex.MALE, scenarios=ALL)  # type: ignore[arg-type]


def test_export_rejects_anything_but_a_member() -> None:
    with pytest.raises(TypeError):
        export({"resourceType": "Bundle"})  # type: ignore[arg-type]


def test_a_finished_observation_is_issued_when_the_lab_reported_it(generated) -> None:
    """effectiveDateTime is the draw and issued is the report. They are different fields in the source and must stay so."""
    _, bundle, key = generated
    m = member(seed=7, sex=generated[0], scenarios=ALL)
    rows = {r["id"]: r for r in m.results}
    obs = observations(bundle)
    finished = [e.result_id for e in key if not e.pending]
    assert finished
    for result_id in finished:
        o, row = obs[result_id], rows[result_id]
        assert row["createdAt"] != row["dateOfService"]
        assert datetime.fromisoformat(o["issued"]) == datetime.fromisoformat(row["createdAt"].replace("Z", "+00:00"))
        assert datetime.fromisoformat(o["effectiveDateTime"]) == datetime.fromisoformat(row["dateOfService"].replace("Z", "+00:00"))
        assert datetime.fromisoformat(o["issued"]) > datetime.fromisoformat(o["effectiveDateTime"])


@pytest.mark.parametrize("sex", [Sex.MALE, Sex.FEMALE], ids=lambda s: s.value)
def test_all_results_available_is_false_while_any_result_is_pending(sex: Sex) -> None:
    mixed = member(seed=7, sex=sex, scenarios=ALL)
    states = [r["testResult"] is None for r in mixed.results]
    assert any(states) and not all(states), "the member needs both pending and finished results for this to mean anything"
    assert [req["allResultsAvailable"] for req in mixed.requisitions] == [False]
    done = member(seed=7, sex=sex, scenarios=[s for s in ALL if s is not Scenario.PENDING])
    assert all(r["testResult"] is not None for r in done.results)
    assert [req["allResultsAvailable"] for req in done.requisitions] == [True]
