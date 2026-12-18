"""The generator's output must keep the member app's shape (contracts.member_app).

If a change to the generator drifts from the shape, these tests fail before any doc or
suite builds on the drift.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from contracts.member_app import validate_catalog, validate_details, validate_requisitions
from generator.catalog import CATALOG, Sex
from generator.member_app import LAB_FLAGS_OUT_OF_RANGE, catalog, details, member
from generator.scenarios import Scenario
from oracles.results import Classification


@pytest.mark.parametrize("sex", list(Sex))
@pytest.mark.parametrize("status", ["REVIEWED", "RESULTED", "IN_PROGRESS"])
def test_requisitions_match_the_member_app_shape(sex: Sex, status: str) -> None:
    m = member(seed=7, sex=sex, scenarios=list(Scenario), status=status)
    [req] = validate_requisitions(m.requisitions)
    assert req.reviewed is (status == "REVIEWED")
    assert (req.dateTimeReviewed is None) is (status != "REVIEWED")


def test_catalog_and_details_match_the_member_app_shape() -> None:
    assert len(validate_catalog(catalog())) == len(CATALOG)
    ids = {b.catalog_id for b in CATALOG.values()}
    assert {d.biomarkerId for d in validate_details(details())} == ids


def test_every_result_is_text_or_pending() -> None:
    m = member(seed=3, sex=Sex.FEMALE, scenarios=list(Scenario))
    for r in m.results:
        assert r["testResult"] is None or isinstance(r["testResult"], str)
        assert (r["testResult"] is None) is (r["testResultOutOfRange"] is None)


def test_censored_and_qualitative_results_are_sent_as_the_lab_writes_them() -> None:
    m = member(seed=5, sex=Sex.MALE, scenarios=[Scenario.CENSORED_AT_CUTOFF, Scenario.QUALITATIVE_POSITIVE])
    texts = {e.scenario: r["testResult"] for e, r in zip(m.expectations, m.results, strict=True)}
    assert texts["censored_at_cutoff"].startswith("<")
    assert texts["qualitative_positive"] == "POSITIVE"


def test_lab_flag_follows_the_answer_key() -> None:
    m = member(seed=9, sex=Sex.MALE, scenarios=list(Scenario))
    assert len(m.results) == len(m.expectations)
    for e, r in zip(m.expectations, m.results, strict=True):
        assert r["id"] == e.result_id
        if e.pending:
            assert r["testResultOutOfRange"] is None
            continue
        assert r["testResultOutOfRange"] is (Classification(e.expected) in LAB_FLAGS_OUT_OF_RANGE), e


def test_missing_unit_and_missing_range_are_null() -> None:
    m = member(seed=2, sex=Sex.MALE, scenarios=[Scenario.MISSING_UNIT, Scenario.NO_RANGE])
    by_scenario = {e.scenario: r for e, r in zip(m.expectations, m.results, strict=True)}
    assert by_scenario["missing_unit"]["measurementUnits"] is None
    assert by_scenario["no_range"]["questReferenceRange"] is None


def test_synthetic_lab_codes_are_unique_and_marked() -> None:
    codes = [b.quest_code for b in CATALOG.values()]
    assert len(set(codes)) == len(codes)
    assert all(len(c) == 8 and c.startswith("9") and c.isdigit() for c in codes)


def test_the_contract_refuses_fhir() -> None:
    fhir_like = [{"resourceType": "Observation", "valueQuantity": {"value": 1.0}}]
    with pytest.raises(ValidationError):
        validate_requisitions(fhir_like)


def test_the_contract_refuses_a_numeric_test_result() -> None:
    m = member(seed=1, sex=Sex.MALE, scenarios=[Scenario.NORMAL], biomarkers=["glucose"])
    req = m.requisitions[0]
    req["visits"][0]["biomarkerResults"][0]["testResult"] = 82.0
    with pytest.raises(ValidationError):
        validate_requisitions(m.requisitions)


@pytest.mark.parametrize(
    "kwargs, error",
    [
        ({"status": "DONE"}, ValueError),
        ({"requisition_type": "WEEKLY"}, ValueError),
        ({"status": "RESULTED", "reviewed_at": None}, None),
    ],
)
def test_member_validates_its_inputs(kwargs: dict, error: type[Exception] | None) -> None:
    if error is None:
        member(seed=1, sex=Sex.MALE, scenarios=[Scenario.NORMAL], **kwargs)
        return
    with pytest.raises(error):
        member(seed=1, sex=Sex.MALE, scenarios=[Scenario.NORMAL], **kwargs)


def test_seed_must_be_an_int() -> None:
    with pytest.raises(TypeError):
        member(seed=True, sex=Sex.MALE, scenarios=[Scenario.NORMAL])


def test_the_generator_emits_no_field_the_contracts_do_not_name() -> None:
    # The contracts tolerate added fields from a provider. This repo's own
    # generator is the provider here, so it is held to the documented shape exactly.
    from contracts.drift import unknown_fields

    m = member(seed=3, sex=Sex.FEMALE, scenarios=list(Scenario))
    assert unknown_fields(validate_requisitions(m.requisitions)) == []
    assert unknown_fields(validate_catalog(catalog())) == []
    assert unknown_fields(validate_details(details())) == []
