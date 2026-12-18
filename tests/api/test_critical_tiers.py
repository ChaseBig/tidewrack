"""The app's own tier reading (app/critical_tiers.py), one rule per test. Every expected placement is typed here."""

from __future__ import annotations

import json
from typing import Optional

import pytest

from app.critical_tiers import CRITICAL, UNEXPECTED_ANSWER, UNREADABLE, Placement, Priority, TierBook, Tiers, place
from app.store import seeded_store
from contracts.member_app import BiomarkerDetail, Critical, SexDetail, validate_details
from generator import feed
from generator.catalog import CATALOG, Biomarker, CriticalTiers, Sex, on
from generator.member_app import details
from tests.critical_cases import MISSED_ALERT_CASES, SEEDED_CASES, TIER_BOUND_CASES, WORD_ANSWER_CASES, Case, SeededCase, TierCase

BOOK = TierBook(validate_details(details()), CATALOG.values())


@pytest.mark.parametrize("case", MISSED_ALERT_CASES, ids=lambda case: case.why)
def test_every_row_of_the_missed_alert_table_is_placed_as_a_clinician_expects(case: Case) -> None:
    values = {"questBiomarkerId": case.code, "biomarkerName": case.name, "testResult": case.text, "measurementUnits": case.unit}
    placed = BOOK.place(values, "Male")
    assert (None if placed is None else (placed.tier, placed.cause)) == case.placed


@pytest.mark.parametrize("sex", ["Male", "Female"])
@pytest.mark.parametrize("case", WORD_ANSWER_CASES, ids=lambda case: case.why)
def test_every_row_of_the_word_answer_table_is_placed_as_a_clinician_expects_for_either_sex(case: Case, sex: str) -> None:
    values = {"questBiomarkerId": case.code, "biomarkerName": case.name, "testResult": case.text, "measurementUnits": case.unit}
    placed = BOOK.place(values, sex)
    assert (None if placed is None else (placed.tier, placed.cause)) == case.placed


@pytest.mark.parametrize("case", TIER_BOUND_CASES, ids=lambda case: f"{case.text} in {case.priority1 + case.priority2}: {case.why}")
def test_every_row_of_the_tier_bound_table_is_placed_as_a_clinician_expects(case: TierCase) -> None:
    placed = place(case.text, "ng/mL", Tiers.read(case.priority1, case.priority2), "ng/mL")
    assert (None if placed is None else (placed.tier, placed.cause)) == case.placed


@pytest.mark.parametrize("case", SEEDED_CASES, ids=lambda case: f"{case.biomarker} {case.text} {case.unit}: {case.why}")
def test_every_seeded_result_is_placed_against_its_members_own_row_as_a_clinician_expects(case: SeededCase) -> None:
    biomarker = CATALOG[case.biomarker]
    values = {"questBiomarkerId": biomarker.quest_code, "biomarkerName": biomarker.name, "testResult": case.text, "measurementUnits": case.unit}
    for sex in case.sexes:
        placed = BOOK.place(values, sex)
        assert (None if placed is None else (placed.tier, placed.cause)) == case.placed, sex


def test_a_pending_result_is_not_placed() -> None:
    assert BOOK.place({"questBiomarkerId": "97339417", "biomarkerName": "Glucose", "testResult": None, "measurementUnits": "mg/dL"}, "Female") is None


@pytest.mark.parametrize(("text", "placed"), [("39", Placement(1, CRITICAL)), ("<20", Placement(1, CRITICAL)), ("40", None), ("<45", None), ("450", Placement(1, CRITICAL))])
def test_a_low_tier_holds_low_values_when_the_table_carries_one(text: str, placed: Optional[Placement]) -> None:
    # Open at 40, where the catalog's glucose entry "[,40]" is closed.
    low_and_high = Tiers.read(("(,40)", "[400,]"), ())
    assert place(text, "mg/dL", low_and_high, "mg/dL") == placed


@pytest.mark.parametrize(("text", "tier"), [("350", 1), ("275", 2), (">260", 1), (">=300", 1)])
def test_priority_1_wins_where_the_tiers_overlap(text: str, tier: Priority) -> None:
    # Catalog tiers never overlap, so trying priority 2 first passed every other test.
    overlapping = Tiers.read(("[300,]",), ("[250,]",))
    assert place(text, "mg/dL", overlapping, "mg/dL") == Placement(tier, CRITICAL)


def test_a_value_on_the_open_end_of_a_priority_1_tier_takes_the_priority_2_tier_it_is_in() -> None:
    # Code review 2, T3: counting spans that only touch as overlapping put 40 in the priority 1 tier "(,40)", which excludes 40.
    touching = Tiers.read(("(,40)",), ("[40,100)",))
    assert [place(text, "mg/dL", touching, "mg/dL") for text in ("40", "39.99", "<40")] == [Placement(2, CRITICAL), Placement(1, CRITICAL), Placement(1, CRITICAL)]


# Held as an answer nobody can place, against tiers that list words at priority 2 only.
UNEXPECTED = Placement(2, UNEXPECTED_ANSWER)
NOT_DETECTED = frozenset({"not detected"})


def test_an_answer_in_words_matches_its_tier_whatever_the_case_and_spacing() -> None:
    tiers = Tiers.read(("Signal Detected",), ("POSITIVE",))
    assert [place(text, None, tiers, None, expected_answers=frozenset({"negative"})) for text in ("signal  detected", " positive", "NEGATIVE", "450")] == [
        Placement(1, CRITICAL), Placement(2, CRITICAL), None, Placement(1, UNEXPECTED_ANSWER),
    ]


@pytest.mark.parametrize(
    ("priority1", "priority2", "tier"),
    [((), ("DETECTED",), 2), (("DETECTED",), (), 1), (("DETECTED",), ("POSITIVE",), 1)],
)
def test_an_answer_nobody_can_place_waits_at_the_most_urgent_priority_the_biomarkers_words_reach_and_no_higher(
    priority1: tuple[str, ...], priority2: tuple[str, ...], tier: Priority
) -> None:
    assert place("INDETERMINATE", None, Tiers.read(priority1, priority2), None, expected_answers=NOT_DETECTED) == Placement(tier, UNEXPECTED_ANSWER)


@pytest.mark.parametrize(("text", "placed"), [("NOT DETECTED.", None), ("Not Detected .", None), ("NOT DETECTED..", UNEXPECTED), ("NOT DETECTED!", UNEXPECTED)])
def test_an_expected_answer_is_shown_with_one_closing_period_and_held_with_any_other_ending(text: str, placed: Optional[Placement]) -> None:
    assert place(text, None, Tiers.read((), ("DETECTED",)), None, expected_answers=NOT_DETECTED) == placed


def test_every_expected_answer_is_shown_and_no_other() -> None:
    expected = frozenset({"non-reactive", "non reactive", "nonreactive"})
    tiers = Tiers.read((), ("REACTIVE",))
    assert [place(text, None, tiers, None, expected_answers=expected) for text in ("NON-REACTIVE", "Non Reactive", "NONREACTIVE", "NEGATIVE")] == [
        None, None, None, UNEXPECTED,
    ]


@pytest.mark.parametrize(
    ("text", "placed"),
    [("NOT DETECTED", None), ("DETECTED BELOW THE LIMIT", UNEXPECTED), ("UNDETECTED", UNEXPECTED), ("DETECTE", UNEXPECTED), ("DETECTED.", UNEXPECTED)],
)
def test_an_answer_that_only_contains_a_tiers_word_is_not_that_word_and_is_held_unless_the_range_prints_it(text: str, placed: Optional[Placement]) -> None:
    assert place(text, None, Tiers.read((), ("DETECTED",)), None, expected_answers=NOT_DETECTED) == placed


def test_each_of_three_words_in_one_tier_is_matched() -> None:
    tiers = Tiers.read((), ("REACTIVE", "REPEATEDLY REACTIVE", "POSITIVE"))
    assert [place(text, None, tiers, None, expected_answers=frozenset({"non-reactive"})) for text in ("reactive", "Repeatedly Reactive", "POSITIVE", "NON-REACTIVE")] == [
        Placement(2, CRITICAL), Placement(2, CRITICAL), Placement(2, CRITICAL), None,
    ]


def test_with_no_range_answer_every_answer_no_word_tier_names_is_held_and_tiers_with_no_entry_hold_nothing() -> None:
    assert place("NOT DETECTED", None, Tiers.read((), ("DETECTED",)), None) == UNEXPECTED
    assert place("TNP", None, Tiers.read((), ("DETECTED",)), None) is None
    assert place("", None, Tiers.read((), ("DETECTED",)), None, expected_answers=NOT_DETECTED) == UNEXPECTED
    assert place("NOT DETECTED", None, Tiers.read((), ()), None) is None


def test_a_list_beside_a_flag_that_is_off_places_nothing_while_the_other_tier_still_does() -> None:
    glucose = CATALOG["glucose"]
    critical = Critical(id="c1", sexSpecificId="d1", isPriority1=True, priority1Range=["[400,]"], isPriority2=False, priority2Range=["[250,400)"])
    row = BiomarkerDetail(id="d1", biomarkerId=glucose.catalog_id, sex="All", oneLineDescription=None, questRefRangeLow=None, questRefRangeHigh=None,
                          optimalRangeLow=None, optimalRangeHigh=None, critical=critical)
    book = TierBook([row], [glucose])
    values = {"questBiomarkerId": glucose.quest_code, "biomarkerName": "Glucose", "measurementUnits": "mg/dL"}
    assert (book.place({**values, "testResult": "300"}, "Male"), book.place({**values, "testResult": "450"}, "Male")) == (None, Placement(1, CRITICAL))


def test_a_titer_or_a_grade_against_numeric_tiers_is_unreadable() -> None:
    tiers = Tiers.read(("[400,]",), ())
    assert (place("1:80", "mg/dL", tiers, "mg/dL"), place("3+", "mg/dL", tiers, "mg/dL")) == (Placement(1, UNREADABLE), Placement(1, UNREADABLE))


def test_a_tier_entry_that_is_not_an_interval_is_refused_when_the_tiers_load() -> None:
    with pytest.raises(ValueError, match=r"critical tier entry '\[400' is not an interval"):
        Tiers.read(("[400",), ())


def test_the_tier_book_ignores_a_disabled_tier_and_refuses_a_biomarker_the_catalog_does_not_list() -> None:
    glucose = CATALOG["glucose"]
    critical = Critical(id="c1", sexSpecificId="d1", isPriority1=False, priority1Range=["[400,]"], isPriority2=True, priority2Range=["[250,400)"])
    row = BiomarkerDetail(id="d1", biomarkerId=glucose.catalog_id, sex="All", oneLineDescription=None, questRefRangeLow=None, questRefRangeHigh=None,
                          optimalRangeLow=None, optimalRangeHigh=None, critical=critical)
    book = TierBook([row], [glucose])
    values = {"questBiomarkerId": "97339417", "biomarkerName": "Glucose", "measurementUnits": "mg/dL"}
    assert (book.place({**values, "testResult": "450"}, "Male"), book.place({**values, "testResult": "300"}, "Male")) == (None, Placement(2, CRITICAL))
    with pytest.raises(ValueError, match="details row 'd1' names a biomarker the catalog does not list"):
        TierBook([row], [])


def test_the_tier_book_uses_the_row_for_the_sex_before_the_row_for_every_sex() -> None:
    biomarker = Biomarker("x", "X", "1-1", "U/L", "< 10")

    def row(sex: SexDetail, cutoff: str) -> BiomarkerDetail:
        critical = Critical(id=f"c-{sex}", sexSpecificId=sex, isPriority1=True, priority1Range=[cutoff], isPriority2=False, priority2Range=None)
        return BiomarkerDetail(id=f"d-{sex}", biomarkerId=biomarker.catalog_id, sex=sex, oneLineDescription=None, questRefRangeLow=None,
                               questRefRangeHigh=None, optimalRangeLow=None, optimalRangeHigh=None, critical=critical)

    book = TierBook([row("All", "[100,]"), row("Female", "[50,]")], [biomarker])
    values = {"questBiomarkerId": biomarker.quest_code, "biomarkerName": "X", "testResult": "60", "measurementUnits": "U/L"}
    assert (book.place(values, "Female"), book.place(values, "Male")) == (Placement(1, CRITICAL), None)


def test_a_word_answer_is_expected_against_the_catalog_range_for_the_members_sex() -> None:
    # A word biomarker whose Female range prints another answer than its range for every other member.
    biomarker = Biomarker("x_words", "X Words", "1-1", None, "NOT DETECTED", sex_ranges={Sex.FEMALE: "NEGATIVE"}, critical=CriticalTiers(priority2=on("DETECTED")))
    critical = Critical(id="c-x", sexSpecificId="All", isPriority1=False, priority1Range=None, isPriority2=True, priority2Range=["DETECTED"])
    row = BiomarkerDetail(id="d-x", biomarkerId=biomarker.catalog_id, sex="All", oneLineDescription=None, questRefRangeLow=None, questRefRangeHigh=None,
                          optimalRangeLow=None, optimalRangeHigh=None, critical=critical)
    book = TierBook([row], [biomarker])
    values = {"questBiomarkerId": biomarker.quest_code, "biomarkerName": "X Words", "measurementUnits": None}
    placed = {(text, sex): book.place({**values, "testResult": text}, sex) for text in ("NEGATIVE", "NOT DETECTED") for sex in ("Female", "Male")}
    assert placed == {
        ("NEGATIVE", "Female"): None, ("NEGATIVE", "Male"): UNEXPECTED,
        ("NOT DETECTED", "Female"): UNEXPECTED, ("NOT DETECTED", "Male"): None,
    }


def _held(text: str, sex: str) -> set[str]:
    """The catalog biomarkers under whose code `text`, sent with no unit, is held for a member of `sex`."""
    values = {"biomarkerName": "", "testResult": text, "measurementUnits": None}
    return {key for key, b in CATALOG.items() if BOOK.place({**values, "questBiomarkerId": b.quest_code}, sex) is not None}


def test_the_catalog_tiers_are_read_for_the_rows_that_state_one_and_no_other() -> None:
    # A number with no unit is held wherever the member's row has a numeric tier that is on, and as an unexpected answer where
    # the tiers are words. Hemoglobin A1c's list sits beside a flag that is off, and ferritin's critical object is on the Male row only.
    numeric = {"glucose", "triglycerides", "ldl_c", "potassium", "platelets"}
    in_words = {"hcv_rna", "hiv_screen"}
    assert (_held("1", "Male"), _held("1", "Female")) == (numeric | in_words | {"ferritin"}, numeric | in_words)
    # A word is held as unreadable where the tiers are numbers, so the word tiers are looked for among the biomarkers whose results
    # are words. Each word tier shows its own range's answer and holds the other's.
    words = {"ana_screen", "urine_bacteria", "hcv_rna", "hiv_screen"}
    assert (_held("NOT DETECTED", "Female") & words, _held("NON-REACTIVE", "Male") & words) == ({"hiv_screen"}, {"hcv_rna"})


def test_a_sex_with_no_critical_object_on_its_own_row_is_not_read_against_the_other_sexs_row() -> None:
    ferritin = CATALOG["ferritin"]
    values = {"questBiomarkerId": ferritin.quest_code, "biomarkerName": "Ferritin", "testResult": "1500", "measurementUnits": "ng/mL"}
    assert (BOOK.place(values, "Male"), BOOK.place(values, "Female")) == (Placement(2, CRITICAL), None)


def test_a_name_tiered_for_one_sex_is_held_under_an_unknown_code_for_a_member_of_either_sex() -> None:
    # The code is unknown, so no row can be chosen: the result is held for either sex, and a clinician reads it.
    values = {"questBiomarkerId": "483", "biomarkerName": "Ferritin", "testResult": "20", "measurementUnits": "ng/mL"}
    assert (BOOK.place(values, "Male"), BOOK.place(values, "Female")) == (Placement(1, "unknown_code"), Placement(1, "unknown_code"))


def _seeded_and_fed_results() -> list[tuple[dict[str, object], str]]:
    """Every finished seeded result and every result the generator's feed cases send, each with its member's sex."""
    store = seeded_store()
    out: list[tuple[dict[str, object], str]] = []
    for member_id in store.ids():
        record = store.get(member_id)
        assert record is not None
        sex = record.sex.value.title()
        finished = [r for r in record.results if r["testResult"] is not None]
        pending = next(r for r in record.results if r["testResult"] is None)
        out += [(r, sex) for r in finished]
        for case in feed.cases(member_id, str(record.payload[0]["id"]), finished[0], pending):
            out += [(json.loads(raw)["result"], sex) for raw in case.deliveries if raw.startswith(b"{") and b'"result"' in raw]
    return out


def test_no_seeded_or_generated_feed_result_is_held_for_a_code_and_name_the_catalog_does_not_list() -> None:
    # Measured on this data: holding every result not named as a tiered biomarker would hold 525 of the 925 finished seeded
    # results and all 45 feed results; holding only a result whose code and name are both outside the catalog holds none of
    # them. The second rule is the app's.
    results = _seeded_and_fed_results()
    # 199 finished results are seeded for a member; the two members with nothing held have 37 and 33 fewer: 5 x 199 - 70.
    assert len(results) == 925 + 45
    assert [r["id"] for r, sex in results if (placed := BOOK.place(r, sex)) is not None and placed.cause == "unknown_code"] == []
