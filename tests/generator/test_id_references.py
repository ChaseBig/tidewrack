"""Id references: every id the generator writes that names another record must find that record.

Before these tests, a critical tier's ``sexSpecificId`` was drawn from the seeded stream on its
own and matched no detail, the catalog listed no ``sexDetails`` at all, and a package got a new
id at every visit. Each payload passed its shape check. `contracts.references` is the check
that reads the payloads together, and the second half of this file proves each of its rules
fires on a payload broken in that one way.
"""

from __future__ import annotations

import copy
import json
from datetime import date
from typing import Any, Callable

import pytest

from contracts.member_app import validate_catalog, validate_details
from contracts.references import reference_problems
from dataplatform.feed import build_feed
from generator.catalog import CATALOG, Sex
from generator.feed import cases
from generator.fhir import export
from generator.member_app import PACKAGE_BY_TYPE, MemberAppMember, _shared_id, catalog, details, member, package, trend
from generator.results_record import results_record
from generator.scenarios import Scenario


def _trend() -> MemberAppMember:
    return trend(seed=2, sex=Sex.MALE, biomarker="ldl_c", values=[90, 110, 130], start=date(2025, 6, 1))


@pytest.mark.parametrize("seed", [1, 7, 42])
@pytest.mark.parametrize("sex", list(Sex))
def test_every_reference_of_a_generated_member_resolves(seed: int, sex: Sex) -> None:
    m = member(seed, sex, list(Scenario))
    assert reference_problems(m.requisitions, catalog(), details(seed), results_record(m)) == []


def test_every_reference_of_a_member_with_several_requisitions_resolves() -> None:
    m = _trend()
    assert len(m.requisitions) == 3
    assert reference_problems(m.requisitions, catalog(), details(), results_record(m)) == []


def test_a_package_has_one_id_at_every_visit_and_for_every_member() -> None:
    visits = [v for m in (_trend(), trend(seed=9, sex=Sex.FEMALE, biomarker="glucose", values=[88, 91], start=date(2025, 6, 1))) for r in m.requisitions for v in r["visits"]]
    follow_ups = [p["id"] for v in visits for p in v["packages"] if p["name"] == PACKAGE_BY_TYPE["FOLLOW_UP"]]
    assert len(follow_ups) == 3 and len(set(follow_ups)) == 1
    assert len({package(t)["id"] for t in PACKAGE_BY_TYPE}) == len(PACKAGE_BY_TYPE)


def test_package_refuses_an_unknown_requisition_type() -> None:
    with pytest.raises(ValueError, match="requisition_type"):
        package("WEEKLY")


@pytest.mark.parametrize("parts", [("", "ldl_c"), ("sex-detail",), ("sex-detail", "ldl_c", "")])
def test_a_shared_id_needs_a_kind_and_every_part(parts: tuple[str, ...]) -> None:
    with pytest.raises(ValueError, match="shared id"):
        _shared_id(*parts)


def test_a_shared_id_is_the_same_for_the_same_parts_and_differs_otherwise() -> None:
    assert _shared_id("sex-detail", "ldl_c", "All") == _shared_id("sex-detail", "ldl_c", "All")
    assert len({_shared_id("sex-detail", "ldl_c", "All"), _shared_id("sex-detail", "ldl_c", "Male"), _shared_id("package", "ldl_c", "All")}) == 3


def test_the_catalog_lists_each_detail_row_under_its_biomarker_with_the_same_values() -> None:
    rows = {row["id"]: (entry["id"], row) for entry in catalog() for row in entry["sexDetails"]}
    listed = details()
    assert len(rows) == len(listed) == sum(2 if b.sex_ranges else 1 for b in CATALOG.values())
    for detail in listed:
        owner, row = rows[detail["id"]]
        assert owner == detail["biomarkerId"]
        assert row == {k: detail[k] for k in row}
    assert len(validate_catalog(catalog())) == len(CATALOG) and len(validate_details(listed)) == len(listed)


def test_detail_ids_do_not_depend_on_the_seed_and_a_critical_tier_names_its_own_row() -> None:
    first, second = details(0), details(1)
    assert [d["id"] for d in first] == [d["id"] for d in second]
    tiers = [d for d in first if d["critical"] is not None]
    assert len(tiers) == 9  # tests/critical_cases.CATALOG_CRITICAL types each one
    assert all(d["critical"]["sexSpecificId"] == d["id"] for d in tiers)
    assert len({d["critical"]["id"] for d in tiers}) == len(tiers)
    assert [d["critical"]["id"] for d in tiers] != [d["critical"]["id"] for d in second if d["critical"] is not None]


@pytest.mark.parametrize("seed", [True, "7", 1.0])
def test_details_refuses_a_seed_that_is_not_an_int(seed: Any) -> None:
    with pytest.raises(TypeError, match="seed must be an int"):
        details(seed)


def test_the_fhir_export_and_the_feed_carry_the_ids_of_the_member_payload() -> None:
    m = member(7, Sex.FEMALE, list(Scenario))
    resources = [e["resource"] for e in export(m)["entry"]]
    [patient] = [r for r in resources if r["resourceType"] == "Patient"]
    observations = [r for r in resources if r["resourceType"] == "Observation"]
    assert patient["id"] == m.patient_id == m.requisitions[0]["patient"]["id"]
    assert [o["id"] for o in observations] == [r["id"] for r in m.results]
    assert {o["subject"]["reference"] for o in observations} == {f"urn:uuid:{m.patient_id}"}
    finished = next(r for r in m.results if r["testResult"] is not None)
    pending = next(r for r in m.results if r["testResult"] is None)
    requisition_id = m.requisitions[0]["id"]
    sent = [json.loads(body) for case in cases(m.patient_id, requisition_id, finished, pending) for body in case.deliveries]
    assert sent and {s["member_id"] for s in sent} == {m.patient_id} and {s["requisition_id"] for s in sent} == {requisition_id}
    assert {s["result_id"] for s in sent} == {finished["id"], pending["id"]}


def test_every_bronze_row_names_a_member_and_a_requisition_that_exist() -> None:
    bronze = build_feed().bronze
    member_ids = {row["member_id"] for row in bronze["bronze_members"]}
    requisitions = {row["requisition_id"]: row["member_id"] for row in bronze["bronze_requisitions"]}
    assert len(member_ids) == len(bronze["bronze_members"]) and set(requisitions.values()) == member_ids
    assert bronze["bronze_results"]
    for row in bronze["bronze_results"]:
        assert requisitions[row["requisition_id"]] == row["member_id"]
    codes = {row["biomarker_code"] for row in bronze["bronze_biomarkers"]}
    assert {row["biomarker_code"] for row in bronze["bronze_results"]} <= codes


Payloads = tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]


def _payloads() -> Payloads:
    m = _trend()
    return copy.deepcopy(m.requisitions), catalog(), details(), results_record(m)


def _first_result(p: Payloads) -> dict[str, Any]:
    return p[0][0]["visits"][0]["biomarkerResults"][0]


def _first_critical(p: Payloads) -> dict[str, Any]:
    return next(d for d in p[2] if d["critical"] is not None)["critical"]


def _entry_of(p: Payloads, key: str) -> dict[str, Any]:
    return next(c for c in p[1] if c["id"] == CATALOG[key].catalog_id)


def _break_result_code(p: Payloads) -> None:
    _first_result(p)["questBiomarkerId"] = "90000000"


def _break_result_lab_code(p: Payloads) -> None:
    _first_result(p)["biomarkerLabCodes"].append({"externalCode": "90000000", "labName": "x", "providerId": _first_result(p)["biomarkerLabCodes"][0]["providerId"]})


def _break_result_own_code(p: Payloads) -> None:
    _first_result(p)["questBiomarkerId"] = CATALOG["glucose"].quest_code


def _break_detail_biomarker(p: Payloads) -> None:
    p[2][0]["biomarkerId"] = "0000000a-000b-4a00-8b00-0000c0000000"


def _break_detail_listed(p: Payloads) -> None:
    p[2][0]["biomarkerId"] = next(c["id"] for c in p[1] if c["id"] != p[2][0]["biomarkerId"])


def _break_detail_unlisted(p: Payloads) -> None:
    next(c for c in p[1] if c["id"] == p[2][0]["biomarkerId"])["sexDetails"].clear()


def _break_critical_self(p: Payloads) -> None:
    _first_critical(p)["sexSpecificId"] = "0000000a-000b-4a00-8b00-0000c0000000"


def _break_critical_other_row(p: Payloads) -> None:
    _first_critical(p)["sexSpecificId"] = next(d["id"] for d in p[2] if d["critical"] is None)


def _break_one_patient(p: Payloads) -> None:
    p[0][1]["patient"] = {**p[0][1]["patient"], "id": "0000000a-000b-4a00-8b00-0000c0000000"}


def _break_one_provider(p: Payloads) -> None:
    _first_result(p)["biomarkerLabCodes"][0]["providerId"] = "another-lab"


def _break_package_id(p: Payloads) -> None:
    p[0][2]["visits"][0]["packages"][0]["id"] = "0000000a-000b-4a00-8b00-0000c0000000"


def _break_category_id(p: Payloads) -> None:
    _entry_of(p, "ldl_c")["categories"][0]["id"] = "cat-other"


def _break_unique_result(p: Payloads) -> None:
    p[0][1]["visits"][0]["biomarkerResults"][0]["id"] = _first_result(p)["id"]


def _break_unique_requisition(p: Payloads) -> None:
    p[0][1]["id"] = p[0][0]["id"]


def _break_record_result(p: Payloads) -> None:
    p[3]["data"]["biomarkerResultsRecord"][0]["currentResult"]["id"] = "0000000a-000b-4a00-8b00-0000c0000000"


def _break_record_requisition(p: Payloads) -> None:
    p[3]["data"]["biomarkerResultsRecord"][0]["currentResult"]["requisitionId"] = p[0][1]["id"]


def _break_record_biomarker(p: Payloads) -> None:
    p[3]["data"]["biomarkerResultsRecord"][0]["biomarker"]["id"] = CATALOG["glucose"].catalog_id


def _break_record_result_biomarker(p: Payloads) -> None:
    p[3]["data"]["biomarkerResultsRecord"][0]["biomarkerResults"][0]["biomarkerId"] = CATALOG["glucose"].catalog_id


@pytest.mark.parametrize(
    ("damage", "rules"),  # the rule that guards the reference first, then any rule the same damage must also trip
    [
        (_break_result_code, "result-code result-own-code"),
        (_break_result_lab_code, "result-lab-code"),
        (_break_result_own_code, "result-own-code"),
        (_break_detail_biomarker, "detail-biomarker"),
        (_break_detail_listed, "detail-listed"),
        (_break_detail_unlisted, "detail-listed"),
        (_break_critical_self, "critical-self"),
        (_break_critical_other_row, "critical-self"),
        (_break_one_patient, "one-patient"),
        (_break_one_provider, "one-provider"),
        (_break_package_id, "package-id"),
        (_break_category_id, "category-id"),
        (_break_unique_result, "unique-id record-requisition record-result"),
        (_break_unique_requisition, "unique-id record-requisition"),
        (_break_record_result, "record-result"),
        (_break_record_requisition, "record-requisition"),
        (_break_record_biomarker, "record-biomarker"),
        (_break_record_result_biomarker, "record-biomarker"),
    ],
)
def test_each_rule_reports_the_reference_it_guards(damage: Callable[[Payloads], None], rules: str) -> None:
    p = _payloads()
    assert reference_problems(*p) == []
    damage(p)
    found = reference_problems(*p)
    assert found and {line.split(":")[0] for line in found} == set(rules.split())


def test_a_problem_line_never_carries_an_id() -> None:
    p = _payloads()
    _break_critical_self(p)
    _break_record_result(p)
    ids = {r["id"] for req in p[0] for v in req["visits"] for r in v["biomarkerResults"]} | {d["id"] for d in p[2]} | {c["id"] for c in p[1]}
    found = reference_problems(*p)
    assert len(found) == 2
    assert not any(i in line for line in found for i in ids | {"0000000a-000b-4a00-8b00-0000c0000000"})


@pytest.mark.parametrize("position", [0, 1, 2])
def test_a_payload_that_is_not_a_list_is_refused(position: int) -> None:
    args: list[Any] = list(_payloads()[:3])
    args[position] = {"not": "a list"}
    with pytest.raises(TypeError, match="payload must be a list"):
        reference_problems(*args)


def test_a_results_record_without_its_entries_is_refused() -> None:
    requisitions, cat, det, _ = _payloads()
    with pytest.raises(TypeError, match="biomarkerResultsRecord"):
        reference_problems(requisitions, cat, det, {"data": {}})
