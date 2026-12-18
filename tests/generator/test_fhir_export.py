"""The FHIR R4 export (generator/fhir.py) as a specification: what each payload field becomes, with values typed by hand.

The round trip reads every Bundle back into the member app's result shape with a reader written here, apart from
the export, and requires the payload it came from: the export may not lose the lab's text, unit, range text or flag.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import subprocess
import sys
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any, Iterator, Mapping

import pytest

from app.logic import shown_results
from app.member_view import MemberView, ShownRow
from app.store import seeded_store
from generator.catalog import Sex
from generator.fhir import bundles, dumps, export, export_requisition, generated_reference, lab_reference
from generator.member_app import catalog, details, member, trend
from generator.scenarios import Scenario
from oracles.results import Classification, place
from quality.fhir_validate import replay_reference
from tests.generator import fhir_golden as golden

ROOT = Path(__file__).resolve().parents[2]
REPLAY = ROOT / "tests" / "target" / "replay_ranges_on_details"
BASE = "https://fhir.tidewrack.example"
QUEST_CODES = f"{BASE}/CodeSystem/quest-result-code"
OUT_OF_RANGE_CODES = {"H", "L", "A", "HH", "LL", "AA"}

Bundle = dict[str, Any]


def _golden_bundle(**changes: Any) -> Bundle:
    requisition = copy.deepcopy(golden.REQUISITION_PAYLOAD)
    requisition.update(changes)
    reference = lab_reference(golden.CATALOG_PAYLOAD, golden.DETAILS_PAYLOAD, golden.LOINC_BY_CODE)
    return export_requisition(requisition, reference, {golden.TSH: [golden.TSH_BEFORE]})


def _replay_requisitions() -> list[dict[str, Any]]:
    loaded: list[dict[str, Any]] = json.loads((REPLAY / "requisitions.json").read_text(encoding="utf-8"))
    return loaded


def _generated_pairs() -> Iterator[tuple[str, dict[str, Any], Bundle]]:
    """(label, requisition, its Bundle) for members of every scenario, both sexes, every status, and a trend."""
    members = [member(seed, sex, list(Scenario)) for seed in (1, 7, 42) for sex in Sex]
    members += [member(3, sex, list(Scenario), status=status) for sex in Sex for status in ("PENDING", "IN_PROGRESS", "RESULTED")]
    members += [trend(2, Sex.MALE, "ldl_c", [90, 110, 130], start=date(2025, 6, 1))]
    for m in members:
        for requisition, bundle in zip(m.requisitions, bundles(m), strict=True):
            yield f"member {m.patient_id[:8]} requisition {requisition['id'][:8]}", requisition, bundle


def _replay_pairs() -> Iterator[tuple[str, dict[str, Any], Bundle]]:
    reference = replay_reference()
    for number, requisition in enumerate(_replay_requisitions(), start=1):
        yield f"replay requisition {number}", requisition, export_requisition(requisition, reference)


def _all_pairs() -> list[tuple[str, dict[str, Any], Bundle]]:
    return [*_generated_pairs(), *_replay_pairs()]


def _resources(bundle: Bundle, kind: str) -> list[dict[str, Any]]:
    return [e["resource"] for e in bundle["entry"] if e["resource"]["resourceType"] == kind]


def _extension(node: Mapping[str, Any], name: str) -> Any:
    found = [e["valueString"] for e in node.get("extension", []) if e["url"] == f"{BASE}/StructureDefinition/{name}"]
    return found[0] if found else None


def _text_and_unit(obs: Mapping[str, Any]) -> tuple[str | None, str | None]:
    if "valueQuantity" in obs:
        return _extension(obs["valueQuantity"], "lab-result-text"), obs["valueQuantity"].get("unit")
    if "valueCodeableConcept" in obs:
        return obs["valueCodeableConcept"]["text"], _extension(obs["valueCodeableConcept"], "lab-result-unit")
    if "valueString" in obs:
        return obs["valueString"], _extension(obs.get("_valueString", {}), "lab-result-unit")
    return None, None


def _rebuilt(obs: Mapping[str, Any], by_url: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """One result in the member app's shape, read from its Observation and the lab Organization it names."""
    quest = [c["code"] for c in obs["code"]["coding"] if c["system"] == QUEST_CODES]
    [lab] = [by_url[p["reference"]] for p in obs["performer"]]
    text, unit = _text_and_unit(obs)
    codes = {c["code"] for i in obs.get("interpretation", []) for c in i["coding"]}
    lab_ranges = [r["text"] for r in obs.get("referenceRange", []) if r["type"]["text"] == "Quest reference range"]
    return {
        "id": obs["id"],
        "questBiomarkerId": quest[0],
        "biomarkerLabCodes": [{"externalCode": c, "labName": lab["alias"][0], "providerId": lab["identifier"][0]["value"]} for c in quest],
        "biomarkerName": obs["code"]["text"],
        "dateOfService": obs["effectiveDateTime"],
        "testResult": text,
        "measurementUnits": unit,
        "testResultOutOfRange": None if text is None else bool(codes & OUT_OF_RANGE_CODES),
        "questReferenceRange": lab_ranges[0] if lab_ranges else None,
        "createdAt": obs.get("issued"),
    }


def _read_back(bundle: Bundle) -> list[dict[str, Any]]:
    """The requisition's results, in the order the DiagnosticReport lists them."""
    by_url = {e["fullUrl"]: e["resource"] for e in bundle["entry"]}
    [report] = _resources(bundle, "DiagnosticReport")
    return [_rebuilt(by_url[ref["reference"]], by_url) for ref in report["result"]]


def _comparable(result: Mapping[str, Any]) -> dict[str, Any]:
    """A pending result's createdAt is not carried: Observation.issued would say the lab reported it (docs/fhir-export.md)."""
    return {k: v for k, v in result.items() if not (k == "createdAt" and result["testResult"] is None)}


# The golden requisition


def test_the_golden_requisition_exports_to_the_hand_written_bundle() -> None:
    got = _golden_bundle()
    assert [e["fullUrl"] for e in got["entry"]] == [e["fullUrl"] for e in golden.EXPECTED_BUNDLE["entry"]]
    for got_entry, want_entry in zip(got["entry"], golden.EXPECTED_BUNDLE["entry"], strict=True):
        assert got_entry == want_entry, want_entry["fullUrl"]
    assert got == golden.EXPECTED_BUNDLE


def test_the_golden_bundle_reads_back_to_the_requisition_it_came_from() -> None:
    results = golden.REQUISITION_PAYLOAD["visits"][0]["biomarkerResults"]
    assert _read_back(_golden_bundle()) == results


# Every Bundle: references, bytes and the round trip


def _references(node: Any) -> Iterator[str]:
    if isinstance(node, Mapping):
        if isinstance(node.get("reference"), str):
            yield node["reference"]
        for value in node.values():
            yield from _references(value)
    elif isinstance(node, list):
        for value in node:
            yield from _references(value)


def test_every_reference_resolves_inside_its_bundle() -> None:
    unresolved = []
    checked = 0
    for label, _, bundle in [*_all_pairs(), ("golden", {}, _golden_bundle())]:
        urls = [e["fullUrl"] for e in bundle["entry"]]
        assert len(urls) == len(set(urls)), f"{label}: a fullUrl is used twice"
        assert all(url == f"urn:uuid:{e['resource']['id']}" for url, e in zip(urls, bundle["entry"], strict=True)), label
        for ref in _references(bundle):
            checked += 1
            if ref not in urls:
                unresolved.append((label, ref))
    assert checked > 10_000
    assert unresolved == []


def test_every_result_round_trips_to_the_member_app_shape() -> None:
    """The lab's text, unit, range text, flag, codes, provider, name and both times survive for every result, generated
    and saved. A disagreement names the result and the field."""
    lost = []
    count = 0
    for label, requisition, bundle in _all_pairs():
        sent = [r for v in requisition["visits"] for r in v["biomarkerResults"]]
        back = _read_back(bundle)
        assert [r["id"] for r in back] == [r["id"] for r in sent], label
        for original, rebuilt in zip(sent, back, strict=True):
            count += 1
            want, got = _comparable(original), _comparable(rebuilt)
            lost += [(label, original["id"], key, want[key], got.get(key)) for key in want if want[key] != got.get(key)]
    assert count > 2_000
    assert lost == []


def test_the_688_saved_results_all_round_trip() -> None:
    back = [r for _, _, bundle in _replay_pairs() for r in _read_back(bundle)]
    sent = [r for req in _replay_requisitions() for v in req["visits"] for r in v["biomarkerResults"]]
    assert len(back) == len(sent) == 688
    assert back == sent


_DIGEST = (
    "import hashlib, json, sys\n"
    "from generator.catalog import Sex\n"
    "from generator.fhir import dumps, export, export_requisition\n"
    "from generator.member_app import member\n"
    "from generator.scenarios import Scenario\n"
    "from quality.fhir_validate import replay_reference\n"
    "requisition = json.load(open('tests/target/replay_ranges_on_details/requisitions.json'))[0]\n"
    "text = dumps(export(member(7, Sex.FEMALE, list(Scenario)))) + dumps(export_requisition(requisition, replay_reference()))\n"
    "print(hashlib.sha256(text.encode()).hexdigest())\n"
)


def test_the_export_is_byte_stable_across_processes() -> None:
    """Two interpreters with different hash seeds write the same bytes as this one, so no set or dict order leaks in."""
    here = dumps(export(member(7, Sex.FEMALE, list(Scenario)))) + dumps(export_requisition(_replay_requisitions()[0], replay_reference()))
    digests = set()
    for seed in ("0", "4242"):
        env = {**os.environ, "PYTHONHASHSEED": seed, "PYTHONPATH": str(ROOT)}
        run = subprocess.run([sys.executable, "-c", _DIGEST], cwd=ROOT, env=env, capture_output=True, text=True, check=True)
        digests.add(run.stdout.strip())
    assert digests == {hashlib.sha256(here.encode()).hexdigest()}


def test_dumps_writes_two_space_json_with_unescaped_text_and_one_final_newline() -> None:
    assert dumps({"a": ["µg/L"]}) == '{\n  "a": [\n    "µg/L"\n  ]\n}\n'


# What each field becomes


@pytest.mark.parametrize(
    ("text", "unit", "element", "value"),
    [
        ("94", "mg/dL", "valueQuantity", {"value": 94, "unit": "mg/dL", "system": "http://unitsofmeasure.org", "code": "mg/dL"}),
        ("<0.2", "mg/L", "valueQuantity", {"value": 0.2, "comparator": "<", "unit": "mg/L", "system": "http://unitsofmeasure.org", "code": "mg/L"}),
        ("> OR = 60", "mL/min/1.73m2", "valueQuantity",
         {"value": 60, "comparator": ">=", "unit": "mL/min/1.73m2", "system": "http://unitsofmeasure.org", "code": "mL/min/{1.73_m2}"}),
        ("<=5", "/HPF", "valueQuantity", {"value": 5, "comparator": "<=", "unit": "/HPF", "system": "http://unitsofmeasure.org", "code": "/[HPF]"}),
        (">3689", "nmol/L", "valueQuantity", {"value": 3689, "comparator": ">", "unit": "nmol/L", "system": "http://unitsofmeasure.org", "code": "nmol/L"}),
        ("<0.8 NEG", "U/mL", "valueQuantity", {"value": 0.8, "comparator": "<", "unit": "U/mL"}),
        ("300+", "mg/dL", "valueQuantity", {"value": 300, "comparator": ">=", "unit": "mg/dL", "system": "http://unitsofmeasure.org", "code": "mg/dL"}),
        ("2.10", "mIU/L", "valueQuantity", {"value": 2.1, "unit": "mIU/L", "system": "http://unitsofmeasure.org", "code": "m[IU]/L"}),
        ("12.5", None, "valueQuantity", {"value": 12.5}),
        ("NOT  DETECTED", None, "valueCodeableConcept",
         {"coding": [{"system": "http://snomed.info/sct", "code": "260415000", "display": "Not detected"}], "text": "NOT  DETECTED"}),
        ("Non-Reactive", None, "valueCodeableConcept",
         {"coding": [{"system": "http://snomed.info/sct", "code": "131194007", "display": "Non-Reactive"}], "text": "Non-Reactive"}),
        ("RH(D) POSITIVE", None, "valueCodeableConcept", {"text": "RH(D) POSITIVE"}),
        ("NONE SEEN", "/HPF", "valueCodeableConcept",
         {"extension": [{"url": f"{BASE}/StructureDefinition/lab-result-unit", "valueString": "/HPF"}], "text": "NONE SEEN"}),
        ("A", "Pattern", "valueCodeableConcept",
         {"extension": [{"url": f"{BASE}/StructureDefinition/lab-result-unit", "valueString": "Pattern"}], "text": "A"}),
        ("3+", None, "valueString", "3+"),
        ("1/2", None, "valueString", "1/2"),
        ("450 H", "mg/dL", "valueString", "450 H"),
        ("0-2", "/HPF", "valueString", "0-2"),    # a span: no one number says it
    ],
)
def test_a_result_text_becomes_its_value_element(text: str, unit: str | None, element: str, value: Any) -> None:
    result = {**golden.REQUISITION_PAYLOAD["visits"][0]["biomarkerResults"][1], "testResult": text, "measurementUnits": unit}
    obs = _observation_of(result)
    written = {k: v for k, v in obs.items() if k.startswith("value") or k == "_valueString"}
    if element == "valueQuantity":
        value = {"extension": [{"url": f"{BASE}/StructureDefinition/lab-result-text", "valueString": text}], **value}
    expected = {element: value}
    if element == "valueString" and unit:
        expected["_valueString"] = {"extension": [{"url": f"{BASE}/StructureDefinition/lab-result-unit", "valueString": unit}]}
    assert written == expected


def _observation_of(result: dict[str, Any], sex: str = "male", **requisition_changes: Any) -> dict[str, Any]:
    requisition = copy.deepcopy(golden.REQUISITION_PAYLOAD)
    requisition["patient"]["biologicalSex"] = sex
    requisition["visits"][0]["biomarkerResults"] = [result]
    requisition.update(requisition_changes)
    reference = lab_reference(golden.CATALOG_PAYLOAD, golden.DETAILS_PAYLOAD, golden.LOINC_BY_CODE)
    [obs] = _resources(export_requisition(requisition, reference), "Observation")
    return obs


@pytest.mark.parametrize(
    ("index", "text", "out_of_range", "range_text", "code"),
    [
        (0, "94", False, "65 - 99", "N"),
        (0, "94", False, None, None),
        (0, "120", True, "65 - 99", "H"),
        (0, "50", True, "65 - 99", "L"),
        (0, "94", True, "65 - 99", "A"),          # the flag wins where the number sits inside the printed range
        (0, "120", False, "65 - 99", "N"),        # and where it sits outside
        (0, "420", True, "65 - 99", "HH"),        # priority 1, "[400,]"
        (0, "260", True, "65 - 99", "HH"),        # priority 2, "[250,400)"
        (0, "35", True, "65 - 99", "LL"),         # priority 1, "[,40]"
        (0, "<41", True, "65 - 99", "L"),         # only partly in "[,40]", so no tier
        (0, "420", False, "65 - 99", "N"),        # in a tier, and the lab did not flag it: the flag stands
        (2, "POSITIVE", True, "NEGATIVE", "A"),
        (3, "2.4", True, "3.5 - 5.3", "LL"),      # "[,2.5)"
        (3, "2.5", True, "3.5 - 5.3", "LL"),      # priority 2, "[2.5,3]"
    ],
)
def test_interpretation_is_the_lab_flag_with_a_side_and_a_critical_tier(index: int, text: str, out_of_range: bool, range_text: str | None,
                                                                      code: str | None) -> None:
    result = {**golden.REQUISITION_PAYLOAD["visits"][0]["biomarkerResults"][index], "testResult": text, "testResultOutOfRange": out_of_range,
              "questReferenceRange": range_text}
    obs = _observation_of(result)
    assert [c["code"] for i in obs.get("interpretation", []) for c in i["coding"]] == ([code] if code else [])


@pytest.mark.parametrize(("text", "tier"), [("420", 1), ("260", 2), ("94", None), ("<41", None), ("TNP", None)])
def test_the_critical_priority_extension_names_the_tier_the_value_lies_in(text: str, tier: int | None) -> None:
    obs = _observation_of({**golden.REQUISITION_PAYLOAD["visits"][0]["biomarkerResults"][0], "testResult": text, "testResultOutOfRange": True})
    written = [e["valueInteger"] for e in obs.get("extension", []) if e["url"] == f"{BASE}/StructureDefinition/critical-priority"]
    assert written == ([tier] if tier else [])


@pytest.mark.parametrize(
    ("range_text", "unit", "low", "high"),
    [
        ("65 - 99", "mg/dL", 65, 99),
        ("< 100", "mg/dL", None, None),           # exclusive: FHIR's high is inclusive, so only the text says it
        ("<= 5", "/HPF", None, 5),
        ("> OR = 40 mg/dL", "mg/dL", 40, None),
        ("> 412.2 Angstrom", "Angstrom", None, None),
        ("< 1761 nmol/L", "nmol/L", None, None),
        ("NEGATIVE", None, None, None),
        ("<1.0 NEGATIVE", "U/mL", None, None),
        ("1:40", None, None, None),               # a titer is not an amount
        ("2.0 - 5.0 (calc)", "g/dL", 2, 5),
        ("see note", "mg/dL", None, None),        # no format the range reader knows: text only
    ],
)
def test_the_quest_range_keeps_its_text_and_states_only_inclusive_bounds(range_text: str, unit: str | None, low: float | None, high: float | None) -> None:
    obs = _observation_of({**golden.REQUISITION_PAYLOAD["visits"][0]["biomarkerResults"][1], "measurementUnits": unit, "questReferenceRange": range_text})
    [quest] = [r for r in obs["referenceRange"] if r["type"]["text"] == "Quest reference range"]
    assert quest["text"] == range_text
    assert quest.get("low", {}).get("value") == low and quest.get("high", {}).get("value") == high


@pytest.mark.parametrize(
    ("low", "high", "text", "bounds"),
    [("72", "85", "72-85", (72, 85)), ("", "90", "-90", (None, 90)), ("40", None, "40-", (40, None)), (None, "A", "-A", (None, None)),
     ("", "<= 6", "-<= 6", (None, None)), ("", "", None, None), (None, None, None, None)],
)
def test_the_optimal_range_is_function_s_details_row_as_served(low: str | None, high: str | None, text: str | None,
                                                                bounds: tuple[float | None, float | None] | None) -> None:
    details = copy.deepcopy(golden.DETAILS_PAYLOAD)
    details[0]["optimalRangeLow"], details[0]["optimalRangeHigh"] = low, high
    requisition = copy.deepcopy(golden.REQUISITION_PAYLOAD)
    requisition["visits"][0]["biomarkerResults"] = requisition["visits"][0]["biomarkerResults"][:1]
    [obs] = _resources(export_requisition(requisition, lab_reference(golden.CATALOG_PAYLOAD, details, {})), "Observation")
    optimal = [r for r in obs["referenceRange"] if r["type"]["text"] == "Provider optimal range"]
    if text is None:
        assert optimal == []
        return
    [entry] = optimal
    assert entry["text"] == text
    assert (entry.get("low", {}).get("value"), entry.get("high", {}).get("value")) == bounds


def test_the_loinc_coding_has_no_display_and_the_lab_name_is_the_text_verbatim() -> None:
    result = {**golden.REQUISITION_PAYLOAD["visits"][0]["biomarkerResults"][0], "biomarkerName": "Glucose "}
    assert _observation_of(result)["code"] == {
        "coding": [
            {"system": "http://loinc.org", "code": "2345-7"},
            {"system": QUEST_CODES, "code": "90000001", "display": "Glucose "},
            {"system": QUEST_CODES, "code": "90000011", "display": "Glucose "},
        ],
        "text": "Glucose ",
    }


# Which details row a member is read against


def _critical_tier_and_optimal(obs: Mapping[str, Any]) -> tuple[list[int], list[tuple[str, Any, Any]]]:
    tiers = [e["valueInteger"] for e in obs.get("extension", []) if e["url"] == f"{BASE}/StructureDefinition/critical-priority"]
    optimal = [(r["text"], r.get("low", {}).get("value"), r.get("high", {}).get("value"))
               for r in obs.get("referenceRange", []) if r["type"]["text"] == "Provider optimal range"]
    return tiers, optimal


@pytest.mark.parametrize(
    ("sex", "text", "code", "tiers", "optimal"),
    [
        ("male", "7.8", "LL", [1], [("14.0-16.5", 14, 16.5)]),     # in the Male tier "[,8)"
        ("female", "7.8", "L", [], [("12.5-15.5", 12.5, 15.5)]),   # above the Female tier "[,7.5)"
        ("female", "7.2", "LL", [1], [("12.5-15.5", 12.5, 15.5)]),
        ("male", "7.2", "LL", [1], [("14.0-16.5", 14, 16.5)]),
    ],
)
def test_a_member_is_read_against_the_details_row_for_their_sex_before_the_row_for_every_sex(
    sex: str, text: str, code: str, tiers: list[int], optimal: list[tuple[str, Any, Any]]
) -> None:
    """Hemoglobin has a row for every sex (tier "[,7)", optimal 13.0-15.0) and a row for each sex. Neither 7.8 nor 7.2
    lies in "[,7)", so a man or woman read against the row for every sex gets a plain L and the 13.0-15.0 range."""
    obs = _observation_of({**golden.HEMOGLOBIN_RESULT, "testResult": text}, sex=sex)
    assert [c["code"] for i in obs["interpretation"] for c in i["coding"]] == [code]
    assert _critical_tier_and_optimal(obs) == (tiers, optimal)


@pytest.mark.parametrize("sex", ["male", "female"])
def test_a_biomarker_with_only_a_row_for_every_sex_is_read_against_it_for_both_sexes(sex: str) -> None:
    obs = _observation_of({**golden.REQUISITION_PAYLOAD["visits"][0]["biomarkerResults"][0], "testResult": "420", "testResultOutOfRange": True}, sex=sex)
    assert [c["code"] for i in obs["interpretation"] for c in i["coding"]] == ["HH"]
    assert _critical_tier_and_optimal(obs) == ([1], [("72-85", 72, 85)])


def _rows_by_code(catalog_payload: list[dict[str, Any]], details_payload: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    """(Quest code, sex label) to the details row, worked out here apart from generator/fhir.py: the sex's own row,
    else the row for every sex. A code two catalog entries share keeps the one entry that has a row."""
    rows = {(row["biomarkerId"], row["sex"]): row for row in details_payload}
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for entry in catalog_payload:
        for label in ("Male", "Female"):
            row = rows.get((entry["id"], label)) or rows.get((entry["id"], "All"))
            if row is not None and entry["questBiomarkerCode"] is not None:
                assert (entry["questBiomarkerCode"], label) not in out, entry["questBiomarkerCode"]
                out[(entry["questBiomarkerCode"], label)] = row
    return out


# A stretch of values: (low, high, low included, high included).
Stretch = tuple[float, float, bool, bool]
_INTERVAL = re.compile(r"([\[(])([^,]*),([^\])]*)([\])])")
_AMOUNT = re.compile(r"(<=|<|>=|>)?(\d+(?:\.\d+)?)")


def _interval(entry: str) -> Stretch | None:
    """A tier entry such as "[,40]", "[250,400)" or "(1000,]"; None for a word ("DETECTED")."""
    found = _INTERVAL.fullmatch(entry.replace(" ", ""))
    if found is None:
        return None
    opening, low, high, closing = found.groups()
    return (float(low) if low else -math.inf, float(high) if high else math.inf, opening == "[", closing == "]")


def _allowed(text: str) -> Stretch | None:
    """The values a result text allows, from zero up: "94" one value, "<41" zero up to 41, ">1140" all above."""
    found = _AMOUNT.fullmatch(text)
    if found is None:
        return None
    sign, number = found.group(1), float(found.group(2))
    return {None: (number, number, True, True), "<": (0.0, number, True, False), "<=": (0.0, number, True, True),
            ">": (number, math.inf, False, False), ">=": (number, math.inf, True, False)}[sign]


def _holds(stretch: Stretch, value: float) -> bool:
    low, high, low_in, high_in = stretch
    return (low < value or (low_in and value == low)) and (value < high or (high_in and value == high))


def _probes(stretches: list[Stretch]) -> list[float]:
    """Each finite end, a value between each two neighbouring ends and one past each outer end: whether a value lies in
    each stretch is the same for every value between two neighbouring ends, so these values decide coverage."""
    ends = sorted({end for stretch in stretches for end in stretch[:2] if math.isfinite(end)})
    return [*ends, *((a + b) / 2 for a, b in zip(ends[:-1], ends[1:], strict=True)), ends[0] - 1, ends[-1] + 1]


def _tier_of(text: str | None, row: Mapping[str, Any] | None) -> list[int]:
    """The tier the export must write: the tier whose word the text is (case and spaces folded), else, where every
    value the text allows lies in some tier, the most urgent tier one of them lies in. Read here from the row's
    interval strings, apart from generator/fhir.py and oracles.critical."""
    critical = None if row is None else row["critical"]
    if critical is None or text is None:
        return []
    tiers = {tier: (critical[f"priority{tier}Range"] or []) if critical[f"isPriority{tier}"] else [] for tier in (1, 2)}
    said = " ".join(text.split()).casefold()
    for tier, entries in tiers.items():
        if any(_interval(entry) is None and " ".join(entry.split()).casefold() == said for entry in entries):
            return [tier]
    allowed = _allowed(text)
    stretches = {tier: [s for s in map(_interval, entries) if s is not None] for tier, entries in tiers.items()}
    every = [s for tier_stretches in stretches.values() for s in tier_stretches]
    if allowed is None or not every:
        return []
    inside = [value for value in _probes([allowed, *every]) if _holds(allowed, value)]
    if not all(any(_holds(s, value) for s in every) for value in inside):
        return []
    return [next(tier for tier in (1, 2) if any(_holds(s, value) for s in stretches[tier] for value in inside))]


def test_every_result_of_the_corpus_carries_the_tier_and_optimal_range_of_its_own_sex_row() -> None:
    """Over every generated and saved result, the critical tier and the optimal range's text are those of the row this
    test picks, with the tier read by _tier_of, and SEX_ROW_COUNTS of them come from a sex row. TIER_COUNTS pins how
    many results take each tier, so a reader that finds no tier anywhere cannot agree by accident."""
    generated_rows = _rows_by_code(catalog(), details())
    replay_rows = _rows_by_code(json.loads((REPLAY / "biomarkers.json").read_text(encoding="utf-8")),
                                json.loads((REPLAY / "biomarker-details.json").read_text(encoding="utf-8")))
    wrong = []
    tiers_from_sex_rows = optimal_from_sex_rows = 0
    tier_counts: Counter[int] = Counter()
    for label, requisition, bundle in _all_pairs():
        rows = replay_rows if label.startswith("replay") else generated_rows
        sex_label = requisition["patient"]["biologicalSex"].strip().title()
        observations = {o["id"]: o for o in _resources(bundle, "Observation")}
        for result in (r for v in requisition["visits"] for r in v["biomarkerResults"]):
            row = rows.get((result["questBiomarkerId"], sex_label))
            bounds = [] if row is None else [(row[k] or "").strip() for k in ("optimalRangeLow", "optimalRangeHigh")]
            want_tiers, want_optimal = _tier_of(result["testResult"], row), [f"{bounds[0]}-{bounds[1]}"] if any(bounds) else []
            tier_counts.update(want_tiers)
            tiers, optimal = _critical_tier_and_optimal(observations[result["id"]])
            if (tiers, [text for text, _, _ in optimal]) != (want_tiers, want_optimal):
                wrong.append((label, result["biomarkerName"], result["testResult"], (want_tiers, want_optimal), (tiers, optimal)))
            if row is not None and row["sex"] != "All":
                tiers_from_sex_rows += len(want_tiers)
                optimal_from_sex_rows += len(want_optimal)
    assert wrong == []
    assert (tiers_from_sex_rows, optimal_from_sex_rows) == SEX_ROW_COUNTS
    assert tier_counts == TIER_COUNTS


# Results whose critical tier, and results whose optimal range, come from a sex row rather than a row for every sex.
# 18: each of the six male members of _generated_pairs has three ferritin results in "(1000,]" (">1140", "1000.01",
# ">1000"); "1000" is not in it. 35: the saved results the saved Male rows give an optimal range; the saved
# requisitions are all a man's.
SEX_ROW_COUNTS = (18, 35)
# Results of the corpus in each critical tier, by tier.
TIER_COUNTS = Counter({1: 144, 2: 186})


# The member view


@pytest.mark.parametrize(("label", "sex"), [("drawn_before_midnight", "male"), ("drawn_after_midnight", "female")])
def test_exporting_the_member_view_writes_no_withheld_result(label: str, sex: str) -> None:
    """The export writes what it is given, so it must be given what the member may see (docs/critical-values.md). A
    seeded member with results held for a clinician: the stored requisitions' Bundle carries each held result's id,
    and the member view's Bundle carries none of them, and one Observation for each result the view shows."""
    store = seeded_store()
    record = next(r for r in (store.get(i) for i in store.ids()) if r is not None and r.label == label)
    held = {e.result_id for e in record.expectations if e.held}
    view = MemberView.of(record, tuple(ShownRow(row, row["id"] in held, escalation_open=False) for row in shown_results(record)))
    assert [req["patient"]["biologicalSex"] for req in view.requisitions] == [sex]
    assert view.withheld_ids == held and held
    reference = generated_reference()
    stored = "".join(dumps(export_requisition(req, reference)) for req in record.payload)
    shown = "".join(dumps(export_requisition(req, reference)) for req in view.requisitions)
    assert sorted(i for i in held if i not in stored) == []
    assert sorted(i for i in held if i in shown) == []
    view_results = [r["id"] for req in view.requisitions for v in req["visits"] for r in v["biomarkerResults"]]
    exported = [o["id"] for req in view.requisitions for o in _resources(export_requisition(req, reference), "Observation")]
    assert exported == view_results and len(view_results) == len(shown_results(record)) - len(held)


# The report


def test_a_report_with_a_result_still_pending_is_partial_and_lists_the_pending_one() -> None:
    m = member(7, Sex.MALE, [Scenario.NORMAL, Scenario.PENDING], biomarkers=["glucose"])
    bundle = export(m)
    [report] = _resources(bundle, "DiagnosticReport")
    pending = [o for o in _resources(bundle, "Observation") if o["status"] == "registered"]
    assert report["status"] == "partial"
    assert len(pending) == 1 and {"reference": f"urn:uuid:{pending[0]['id']}"} in report["result"]
    assert {sr["status"] for sr in _resources(bundle, "ServiceRequest")} == {"active"}


def test_a_report_with_every_result_back_is_final_and_one_with_a_correction_is_corrected() -> None:
    m = member(7, Sex.MALE, [Scenario.NORMAL], biomarkers=["glucose", "tsh"])
    [glucose, tsh] = m.results
    earlier = {**tsh, "testResult": "21.0", "testResultOutOfRange": True, "createdAt": "2026-07-16T09:00:00Z"}
    assert [r["status"] for r in _resources(export(m), "DiagnosticReport")] == ["final"]
    corrected = export(m, {tsh["id"]: [earlier]})
    assert [r["status"] for r in _resources(corrected, "DiagnosticReport")] == ["corrected"]
    statuses = {o["id"]: o["status"] for o in _resources(corrected, "Observation")}
    assert statuses[glucose["id"]] == "final" and statuses[tsh["id"]] == "corrected" and len(statuses) == 3


def test_the_golden_report_is_partial_once_a_result_is_pending_even_with_a_correction() -> None:
    [report] = _resources(_golden_bundle(allResultsAvailable=False), "DiagnosticReport")
    assert report["status"] == "partial"


def test_a_requisition_of_several_visits_has_a_specimen_per_visit_and_an_effective_period() -> None:
    requisition = next(r for r in _replay_requisitions() if len(r["visits"]) == 2)
    bundle = export_requisition(requisition, replay_reference())
    specimens = _resources(bundle, "Specimen")
    [report] = _resources(bundle, "DiagnosticReport")
    visit_dates = sorted(v["visitDate"] for v in requisition["visits"])
    assert [s["collection"]["collectedDateTime"] for s in specimens] == [v["visitDate"] for v in requisition["visits"]]
    assert report["effectivePeriod"] == {"start": visit_dates[0], "end": visit_dates[1]}
    assert len(_resources(bundle, "ServiceRequest")) == sum(len(v["packages"]) for v in requisition["visits"])
    assert {sr["requisition"]["value"] for sr in _resources(bundle, "ServiceRequest")} == {f"urn:uuid:{requisition['id']}"}


# The mirror rule: the lab's flag is exported as served


def test_the_saved_flags_the_oracle_places_elsewhere_are_exported_as_served() -> None:
    """Where the oracle's place for a saved result disagrees with the lab's flag, the export follows the flag and this
    test names the result. On the saved responses the set is empty, as measured; a change to the saved data or to
    the oracle that opens a disagreement turns this red with the result's name, text, range, flag and code."""
    disagreements = []
    for _, requisition, bundle in _replay_pairs():
        observations = {o["id"]: o for o in _resources(bundle, "Observation")}
        for result in (r for v in requisition["visits"] for r in v["biomarkerResults"]):
            placed = place(result["testResult"], result["questReferenceRange"])
            out = placed in (Classification.ABOVE, Classification.BELOW, Classification.QUALITATIVE_MISMATCH)
            inside = placed in (Classification.IN_RANGE, Classification.QUALITATIVE_MATCH)
            if (result["testResultOutOfRange"] and inside) or (not result["testResultOutOfRange"] and out):
                codes = [c["code"] for i in observations[result["id"]].get("interpretation", []) for c in i["coding"]]
                disagreements.append((result["biomarkerName"].strip(), result["testResult"], result["questReferenceRange"],
                                      result["testResultOutOfRange"], codes))
    assert disagreements == SAVED_FLAG_DISAGREEMENTS, f"flag and oracle disagree on: {disagreements}"


# Each row: name, text, range, the lab's flag, the interpretation exported. Empty on the saved responses, as measured.
SAVED_FLAG_DISAGREEMENTS: list[tuple[str, str, str | None, bool, list[str]]] = []


# Refusals


def test_a_payload_id_that_is_not_a_uuid_is_refused_by_name() -> None:
    requisition = copy.deepcopy(golden.REQUISITION_PAYLOAD)
    requisition["patient"]["id"] = "patient-1"
    with pytest.raises(ValueError, match="'patient-1' is not a UUID"):
        export_requisition(requisition, lab_reference([], [], {}))


def test_a_result_whose_quest_id_is_not_its_first_lab_code_is_refused() -> None:
    result = {**golden.REQUISITION_PAYLOAD["visits"][0]["biomarkerResults"][0], "questBiomarkerId": "90000011"}
    with pytest.raises(ValueError, match="is not its first lab code"):
        _observation_of(result)


def test_an_earlier_version_for_a_result_the_requisition_does_not_hold_is_refused() -> None:
    reference = lab_reference(golden.CATALOG_PAYLOAD, golden.DETAILS_PAYLOAD, {})
    with pytest.raises(ValueError, match="does not hold"):
        export_requisition(golden.REQUISITION_PAYLOAD, reference, {"66666666-6666-4666-8666-000000000009": [golden.TSH_BEFORE]})


def test_an_earlier_version_with_another_id_is_refused() -> None:
    reference = lab_reference(golden.CATALOG_PAYLOAD, golden.DETAILS_PAYLOAD, {})
    with pytest.raises(ValueError, match="carries the id"):
        export_requisition(golden.REQUISITION_PAYLOAD, reference, {golden.TSH: [{**golden.TSH_BEFORE, "id": golden.CRP}]})


def test_a_timestamp_without_an_offset_cannot_be_an_instant() -> None:
    result = {**golden.REQUISITION_PAYLOAD["visits"][0]["biomarkerResults"][0], "createdAt": "2026-07-16T20:05:00"}
    with pytest.raises(ValueError, match="has no UTC offset"):
        _observation_of(result)


def test_a_lab_other_than_quest_is_refused() -> None:
    result = copy.deepcopy(golden.REQUISITION_PAYLOAD["visits"][0]["biomarkerResults"][0])
    result["biomarkerLabCodes"][0]["labName"] = "labcorp"
    with pytest.raises(ValueError, match="'labcorp' is not one of"):
        _observation_of(result)


def test_a_quest_code_that_reaches_two_details_rows_is_refused() -> None:
    catalog_payload = [*golden.CATALOG_PAYLOAD, {"id": golden.TSH_ENTRY, "questBiomarkerCode": "90000001"}]
    details = [*golden.DETAILS_PAYLOAD, {**golden.DETAILS_PAYLOAD[1], "id": "88888888-8888-4888-8888-000000000005", "biomarkerId": golden.TSH_ENTRY}]
    reference = lab_reference(catalog_payload, details, {})
    with pytest.raises(ValueError, match="reaches 2 details rows"):
        reference.row_for("90000001", "Male")


def test_export_writes_one_requisition_and_names_bundles_for_more() -> None:
    m = trend(2, Sex.MALE, "ldl_c", [90, 110, 130], start=date(2025, 6, 1))
    with pytest.raises(ValueError, match="use bundles"):
        export(m)
    assert [b["entry"][0]["resource"]["id"] for b in bundles(m)] == [m.patient_id] * 3
