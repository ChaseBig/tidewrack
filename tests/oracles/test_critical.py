"""The answer key's critical placement (oracles/critical.py), and critical_tier, the tier a result is in for a reader with only
the row's critical object: the clinical rule, one case per test, expected values typed here."""

from __future__ import annotations

from typing import Optional

import pytest

from contracts.member_app import Critical, validate_details
from generator.catalog import CATALOG, Biomarker, Sex
from generator.member_app import details
from oracles.critical import INDETERMINATE, CriticalRule, Placement, Priority, critical_tier, placement, placement_by_code, rule_for
from oracles.results import ResultParseError
from tests.critical_cases import MISSED_ALERT_CASES, P1, P2, SEEDED_CASES, TIER_BOUND_CASES, WORD_ANSWER_CASES, Case, SeededCase, TierCase

# Goes to a clinician as an answer nobody can place, against tiers that list words at priority 2 only.
UNEXPECTED = Placement(2, "unexpected_answer")


def _rule(p1: Optional[list[str]], p2: Optional[list[str]], unit: Optional[str] = "mg/dL", reference_range: Optional[str] = None) -> CriticalRule:
    critical = Critical(id="c", sexSpecificId="s", isPriority1=p1 is not None, priority1Range=p1, isPriority2=p2 is not None, priority2Range=p2)
    return CriticalRule.from_critical("1", "X", unit, critical, reference_range)


def _range_of_row(b: Biomarker, row_sex: str) -> str:
    """The catalog range for a details row's sex label: the biomarker's own for "All", else that sex's."""
    return b.range_text if row_sex == "All" else b.range_text_for(Sex(row_sex.lower()))


def _catalog_rules() -> dict[str, dict[str, CriticalRule]]:
    """The rules the generated details payload states, by lab code and the sex label of the row."""
    by_id = {b.catalog_id: b for b in CATALOG.values()}
    rules: dict[str, dict[str, CriticalRule]] = {}
    for row in validate_details(details()):
        if row.critical is not None:
            b = by_id[row.biomarkerId]
            rules.setdefault(b.quest_code, {})[row.sex] = CriticalRule.from_critical(b.quest_code, b.name, b.unit, row.critical, _range_of_row(b, row.sex),
                                                                                     b.accepted_answers)
    return rules


@pytest.mark.parametrize("case", MISSED_ALERT_CASES, ids=lambda case: case.why)
def test_every_row_of_the_missed_alert_table_is_placed_as_a_clinician_expects(case: Case) -> None:
    placed = placement_by_code(case.code, case.name, case.text, case.unit, "Male", _catalog_rules(), {b.quest_code: b.name for b in CATALOG.values()})
    assert (None if placed is None else (placed.tier, placed.cause)) == case.placed


@pytest.mark.parametrize("sex", ["Male", "Female"])
@pytest.mark.parametrize("case", WORD_ANSWER_CASES, ids=lambda case: case.why)
def test_every_row_of_the_word_answer_table_is_placed_as_a_clinician_expects_for_either_sex(case: Case, sex: str) -> None:
    placed = placement_by_code(case.code, case.name, case.text, case.unit, sex, _catalog_rules(), {b.quest_code: b.name for b in CATALOG.values()})
    assert (None if placed is None else (placed.tier, placed.cause)) == case.placed


@pytest.mark.parametrize("case", SEEDED_CASES, ids=lambda case: f"{case.biomarker} {case.text} {case.unit}: {case.why}")
def test_every_seeded_result_is_placed_against_the_critical_object_typed_in_its_row(case: SeededCase) -> None:
    biomarker = CATALOG[case.biomarker]
    if case.critical is None:
        assert case.placed is None, "a row with no critical object makes nothing critical"
        return
    rule = CriticalRule.from_critical(biomarker.quest_code, biomarker.name, biomarker.unit, case.critical, biomarker.range_text, biomarker.accepted_answers)
    placed = placement(case.text, case.unit, rule)
    assert (None if placed is None else (placed.tier, placed.cause)) == case.placed


@pytest.mark.parametrize("case", SEEDED_CASES, ids=lambda case: f"{case.biomarker} {case.text} {case.unit}: {case.why}")
def test_every_seeded_result_is_placed_by_its_code_and_its_members_sex(case: SeededCase) -> None:
    biomarker = CATALOG[case.biomarker]
    names = {b.quest_code: b.name for b in CATALOG.values()}
    for sex in case.sexes:
        placed = placement_by_code(biomarker.quest_code, biomarker.name, case.text, case.unit, sex, _catalog_rules(), names)
        assert (None if placed is None else (placed.tier, placed.cause)) == case.placed, sex


@pytest.mark.parametrize("case", TIER_BOUND_CASES, ids=lambda case: f"{case.text} in {case.priority1 + case.priority2}: {case.why}")
def test_every_row_of_the_tier_bound_table_is_placed_as_a_clinician_expects(case: TierCase) -> None:
    placed = placement(case.text, "ng/mL", CriticalRule.from_critical("1", "X", "ng/mL", case.critical, None))
    assert (None if placed is None else (placed.tier, placed.cause)) == case.placed


@pytest.mark.parametrize(
    ("text", "tier"),
    [("400", 1), ("1000", 1), ("399.9", 2), ("250", 2), ("249", None), ("90", None), (">400", 1), (">=399", 1), (">250", 1), ("<250", None), (">249", None)],
)
def test_a_value_is_critical_when_every_value_it_allows_lies_in_a_tier(text: str, tier: Optional[int]) -> None:
    placed = placement(text, "mg/dL", _rule(["[400,]"], ["[250,400)"]))
    assert (None if placed is None else placed.tier) == tier


@pytest.mark.parametrize(("text", "tier"), [("39", 1), ("<20", 1), ("<=39.9", 1), ("40", None), ("<41", None), ("400", 1)])
def test_a_low_tier_holds_every_value_below_its_cutoff(text: str, tier: Optional[int]) -> None:
    # Open at 40, where the catalog's glucose entry "[,40]" is closed.
    placed = placement(text, "mg/dL", _rule(["(,40)", "[400,]"], None))
    assert (None if placed is None else placed.tier) == tier


def test_priority_1_wins_where_the_tiers_overlap() -> None:
    # Catalog tiers never overlap, so trying priority 2 first passed.
    numeric = _rule(["[300,]"], ["[250,]"])
    assert [placement(t, "mg/dL", numeric) for t in ("350", "275", ">260")] == [Placement(1, "critical"), Placement(2, "critical"), Placement(1, "critical")]
    assert placement("Positive", None, _rule(["POSITIVE"], ["positive"])) == Placement(1, "critical")


def test_an_answer_in_words_matches_regardless_of_case_and_a_number_is_no_answer_the_tier_or_range_names() -> None:
    words = _rule(["Signal Detected"], ["POSITIVE"], unit=None, reference_range="NEGATIVE")
    assert [placement(t, None, words) for t in ("signal detected", "POSITIVE", "NEGATIVE", "450")] == [
        Placement(1, "critical"), Placement(2, "critical"), None, Placement(1, "unexpected_answer"),
    ]


@pytest.mark.parametrize(("priority1", "priority2", "tier"), [(None, ["DETECTED"], 2), (["DETECTED"], None, 1), (["DETECTED"], ["POSITIVE"], 1)])
def test_an_answer_nobody_can_place_goes_to_a_clinician_at_the_most_urgent_priority_its_words_reach_and_no_higher(
    priority1: Optional[list[str]], priority2: Optional[list[str]], tier: Priority
) -> None:
    rule = _rule(priority1, priority2, unit=None, reference_range="NOT DETECTED")
    assert placement("INDETERMINATE", None, rule) == Placement(tier, "unexpected_answer")


@pytest.mark.parametrize(("text", "placed"), [("NOT DETECTED.", None), ("Not Detected .", None), ("NOT DETECTED..", UNEXPECTED), ("NOT DETECTED!", UNEXPECTED)])
def test_the_ranges_answer_is_shown_with_one_closing_period_and_goes_to_a_clinician_with_any_other_ending(text: str, placed: Optional[Placement]) -> None:
    assert placement(text, None, _rule(None, ["DETECTED"], unit=None, reference_range="NOT DETECTED")) == placed


def test_an_answer_the_catalog_accepts_is_shown_like_the_ranges_own_with_or_without_a_closing_period() -> None:
    critical = Critical(id="c", sexSpecificId="s", isPriority1=False, priority1Range=None, isPriority2=True, priority2Range=["REACTIVE"])
    rule = CriticalRule.from_critical("1", "X", None, critical, "NON-REACTIVE", ("NON REACTIVE", "NONREACTIVE"))
    assert [placement(t, None, rule) for t in ("non reactive", "NONREACTIVE.", "NON-REACTIVE", "NEGATIVE")] == [None, None, None, UNEXPECTED]


@pytest.mark.parametrize(
    ("text", "placed"),
    [("NOT DETECTED", None), ("DETECTED BELOW THE LIMIT", UNEXPECTED), ("UNDETECTED", UNEXPECTED), ("DETECTE", UNEXPECTED), ("DETECTED.", UNEXPECTED)],
)
def test_an_answer_that_only_contains_a_tiers_word_is_not_that_word_and_goes_to_a_clinician_unless_the_range_prints_it(text: str, placed: Optional[Placement]) -> None:
    assert placement(text, None, _rule(None, ["DETECTED"], unit=None, reference_range="NOT DETECTED")) == placed


def test_with_no_range_every_answer_a_word_tier_does_not_name_goes_to_a_clinician_but_a_no_result_code() -> None:
    words = _rule(None, ["DETECTED"], unit=None)
    assert [placement(t, None, words) for t in ("NOT DETECTED", "", "See note.")] == [UNEXPECTED, UNEXPECTED, None]
    assert placement("NOT DETECTED", None, _rule(None, ["DETECTED"], unit=None, reference_range="  ")) == UNEXPECTED


def test_each_of_three_words_in_one_tier_is_matched_whatever_the_case_and_spacing() -> None:
    words = _rule(None, ["REACTIVE", "REPEATEDLY REACTIVE", "POSITIVE"], unit=None, reference_range="NON-REACTIVE")
    assert [placement(t, None, words) for t in ("reactive", "Repeatedly  Reactive", " POSITIVE ", "NON-REACTIVE")] == [
        Placement(2, "critical"), Placement(2, "critical"), Placement(2, "critical"), None,
    ]


def test_a_member_is_read_against_the_row_for_their_sex_and_never_against_the_other_sexs_row() -> None:
    male = CriticalRule("1", "X", "ng/mL", (), ("(1000,]",))
    every = CriticalRule("2", "Y", "ng/mL", ("[5,]",), ())
    female_of_y = CriticalRule("2", "Y", "ng/mL", ("[50,]",), ())
    rules = {"1": {"Male": male}, "2": {"All": every, "Female": female_of_y}}
    assert (rule_for("1", "Male", rules), rule_for("1", "Female", rules)) == (male, None)
    assert (rule_for("2", "Male", rules), rule_for("2", "Female", rules)) == (every, female_of_y)
    assert placement_by_code("1", "X", "1500", "ng/mL", "Female", rules, {"1": "X", "2": "Y"}) is None
    assert placement_by_code("1", "X", "1500", "ng/mL", "Male", rules, {"1": "X", "2": "Y"}) == Placement(2, "critical")


def test_a_name_tiered_for_one_sex_is_held_under_an_unknown_code_for_a_member_of_either_sex() -> None:
    rules = {"1": {"Male": CriticalRule("1", "Ferritin", "ng/mL", (), ("(1000,]",))}}
    held = [placement_by_code("483", "Ferritin", "20", "ng/mL", sex, rules, {"1": "Ferritin"}) for sex in ("Male", "Female")]
    assert held == [Placement(1, "unknown_code"), Placement(1, "unknown_code")]


def test_a_name_whose_only_rule_has_every_flag_off_is_not_a_tiered_name() -> None:
    off = CriticalRule.from_critical("1", "X", "%", Critical(id="c", sexSpecificId="s", isPriority1=False, priority1Range=None, isPriority2=False, priority2Range=["[9,]"]), None)
    assert placement_by_code("483", "X", "12.5", "%", "Male", {"1": {"All": off}}, {"1": "X"}) is None


def test_a_disabled_tier_is_ignored_even_with_a_range() -> None:
    critical = Critical(id="c", sexSpecificId="s", isPriority1=True, priority1Range=["[400,]"], isPriority2=False, priority2Range=["[250,400)"])
    rule = CriticalRule.from_critical("1", "X", "mg/dL", critical, None)
    assert (placement("300", "mg/dL", rule), placement("450", "mg/dL", rule)) == (None, Placement(1, "critical"))


@pytest.mark.parametrize(("text", "tier"), [("250", None), ("250.1", 1), ("400", 1), ("400.1", None), ("249", None)])
def test_an_exclusive_low_bound_and_an_inclusive_high_bound(text: str, tier: Optional[int]) -> None:
    # (250,400]: 250 is outside, 400 is inside, and nothing above 400 is in the tier.
    placed = placement(text, "mg/dL", _rule(["(250,400]"], None))
    assert (None if placed is None else placed.tier) == tier


@pytest.mark.parametrize("ranges", [None, []])
def test_an_enabled_tier_with_no_entries_places_nothing(ranges: Optional[list[str]]) -> None:
    critical = Critical(id="c", sexSpecificId="s", isPriority1=True, priority1Range=ranges, isPriority2=False, priority2Range=None)
    rule = CriticalRule.from_critical("1", "X", "mg/dL", critical, None)
    assert (placement("500", "mg/dL", rule), placement("1,500", "mg/dL", rule)) == (None, None)


def test_every_entry_in_a_tier_is_tried() -> None:
    # A word entry that does not match must not end the search.
    assert placement("detected", None, _rule(["POSITIVE", "DETECTED"], None)) == Placement(1, "critical")
    assert placement("450", "mg/dL", _rule(["POSITIVE", "[400,]"], None)) == Placement(1, "critical")


def test_the_type_error_names_the_argument_and_the_type() -> None:
    with pytest.raises(TypeError, match=r"^text must be a str, got int$"):
        placement(500, "mg/dL", _rule(["[400,]"], None))  # type: ignore[arg-type]


def test_generated_details_carry_both_tiers_of_the_three_high_cutoffs() -> None:
    rules = _catalog_rules()
    for key, high, low in (("glucose", "400", "250"), ("triglycerides", "500", "300"), ("ldl_c", "190", "160")):
        rule = rules[CATALOG[key].quest_code]["All"]
        assert placement(high, "mg/dL", rule) == Placement(1, "critical"), key
        assert placement(low, "mg/dL", rule) == Placement(2, "critical"), key


def test_a_value_on_the_open_end_of_a_priority_1_tier_takes_the_priority_2_tier_it_is_in() -> None:
    touching = _rule(["(,40)"], ["[40,100)"])
    assert [placement(text, "mg/dL", touching) for text in ("40", "39.99", "<40")] == [Placement(2, "critical"), Placement(1, "critical"), Placement(1, "critical")]


# --- critical_tier: the tier the values a result allows lie in, read from the critical object alone ---------------------


def _critical(p1: list[str] | None, p2: list[str] | None) -> Critical:
    return Critical(id="c", sexSpecificId="s", isPriority1=p1 is not None, priority1Range=p1, isPriority2=p2 is not None, priority2Range=p2)


@pytest.mark.parametrize(
    ("text", "tier"),
    # >400 and >600 stand only for values in tier 1. >399 and >300 stand for values in tier 2 and in tier 1, and for nothing
    # outside both, so they are in tier 1, the most urgent they can reach. <250 stands for 0 up to 250, all below tier 2.
    # <260 stands for 90 and for 255: it may be critical.
    [("400", 1), ("1000", 1), ("399.9", 2), ("250", 2), ("249", None), ("90", None), (">400", 1), (">600", 1), (">= 400", 1),
     (">399", 1), (">300", 1), ("<250", None), ("<260", INDETERMINATE)],
)
def test_numeric_tiers(text: str, tier: int | str | None) -> None:
    assert critical_tier(text, _critical(["[400,]"], ["[250,400)"])) == tier


@pytest.mark.parametrize(
    ("text", "tier"),
    # A span of counts reports each count, so it takes the most urgent tier any count reaches and is never "may be critical":
    # 200-260 reaches 250 to 260 in tier 2, 200-450 reaches tier 1, 200-249 reaches no tier.
    [("200-249", None), ("200-250", 2), ("200 - 260", 2), ("260-300", 2), ("200-450", 1), ("399.9-400", 1)],
)
def test_a_span_of_counts_takes_the_most_urgent_tier_any_count_reaches(text: str, tier: int | None) -> None:
    assert critical_tier(text, _critical(["[400,]"], ["[250,400)"])) == tier


def test_a_span_with_its_ends_out_of_order_is_not_read() -> None:
    with pytest.raises(ResultParseError, match="a span whose bottom is above its top"):
        critical_tier("300-200", _critical(["[400,]"], ["[250,400)"]))


def test_low_side_interval() -> None:
    crit = _critical(["(,40)"], None)
    assert critical_tier("39", crit) == 1
    assert critical_tier("40", crit) is None
    assert critical_tier("<20", crit) == 1  # every value below 20 is below 40
    assert critical_tier("<40", crit) == 1
    assert critical_tier("<=40", crit) == INDETERMINATE  # it can stand for 40, which is not in (,40), and for 39, which is


def test_qualitative_entry_matches_regardless_of_case() -> None:
    crit = _critical(["Signal Detected"], ["POSITIVE"])
    assert critical_tier("signal detected", crit) == 1
    assert critical_tier("POSITIVE", crit) == 2
    assert critical_tier("NEGATIVE", crit) is None


def test_pending_or_no_tiers_is_none() -> None:
    assert critical_tier(None, _critical(["[400,]"], None)) is None
    assert critical_tier("500", None) is None


def test_a_disabled_tier_is_ignored() -> None:
    crit = Critical(id="c", sexSpecificId="s", isPriority1=False, priority1Range=["[400,]"], isPriority2=False, priority2Range=None)
    assert critical_tier("500", crit) is None


def test_priority_1_wins_when_both_tiers_match() -> None:
    # Catalog tiers never overlap, so checking priority 2 first passed.
    numeric = _critical(["[300,]"], ["[250,]"])
    assert critical_tier("350", numeric) == 1
    assert critical_tier("275", numeric) == 2
    qualitative = _critical(["POSITIVE"], ["positive"])
    assert critical_tier("Positive", qualitative) == 1


def test_a_disabled_priority_2_tier_is_ignored_even_with_a_range() -> None:
    # The flag was never false with a range present, so ignoring it passed.
    crit = Critical(id="c", sexSpecificId="s", isPriority1=True, priority1Range=["[400,]"], isPriority2=False, priority2Range=["[250,400)"])
    assert critical_tier("300", crit) is None
    assert critical_tier("450", crit) == 1


def test_bad_input_type_is_rejected() -> None:
    with pytest.raises(TypeError):
        critical_tier(500, _critical(["[400,]"], None))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("text", "tier"),
    [("250", None), ("250.1", 1), ("400", 1), ("400.1", None), ("401", None), ("249", None)],
)
def test_critical_tier_reads_an_exclusive_low_bound_and_an_inclusive_high_bound(text: str, tier: int | None) -> None:
    # (250,400]: 250 is outside, 400 is inside, and nothing above 400 is in the tier.
    assert critical_tier(text, _critical(["(250,400]"], None)) == tier


@pytest.mark.parametrize("ranges", [None, []])
def test_an_enabled_tier_with_no_entries_matches_nothing(ranges: list[str] | None) -> None:
    crit = Critical(id="c", sexSpecificId="s", isPriority1=True, priority1Range=ranges, isPriority2=False, priority2Range=None)
    assert critical_tier("500", crit) is None
    assert critical_tier("POSITIVE", crit) is None


def test_critical_tier_tries_every_entry_in_a_tier() -> None:
    # A qualitative entry that does not match must not end the search.
    assert critical_tier("detected", _critical(["POSITIVE", "DETECTED"], None)) == 1
    assert critical_tier("450", _critical(["POSITIVE", "[400,]"], None)) == 1


def test_the_type_error_of_critical_tier_names_the_argument_and_the_type() -> None:
    with pytest.raises(TypeError, match=r"^test_result must be a str or None, got int$"):
        critical_tier(500, _critical(["[400,]"], None))  # type: ignore[arg-type]


@pytest.mark.parametrize(("text", "first", "second", "tier"), [
    (">300", ["[400,]"], ["[250,400)"], 1),  # 300 to 400 in tier 2, the rest in tier 1: nothing outside both
    (">300", ["[400,]"], ["[250,399)"], INDETERMINATE),  # 399.5 is in neither tier
    (">300", ["(400,]"], ["[250,400)"], INDETERMINATE),  # 400 itself is in neither tier
    ("<0.10", ["[0,1)"], None, 1),  # a measured amount is never below 0, so every value is in [0,1)
    ("<130", ["[,120]"], None, INDETERMINATE),  # 100 is in tier 1, 125 in none
    ("<170", None, ["[160,190)"], INDETERMINATE),  # it may be in tier 2 only; still held as possibly critical
    ("<=1", ["[,1]"], None, 1),
    ("<0", ["[0,1)"], None, None),  # no amount is below 0, so "<0" allows none, and none lies in [0,1)
    ("> OR = 400", ["[400,]"], None, 1),  # 400 and above, every value in the tier
    ("< OR = 0.5", None, ["[0.4,]"], INDETERMINATE),  # 0.45 is in tier 2, 0.3 in none
])
def test_a_censored_result_is_placed_by_every_value_it_can_stand_for(text: str, first: list[str] | None, second: list[str] | None,
                                                                     tier: int | str | None) -> None:
    assert critical_tier(text, _critical(first, second)) == tier


@pytest.mark.parametrize("text", ["<0", "-5"])
def test_a_text_that_allows_no_amount_is_in_no_tier_and_placement_holds_it_as_unreadable(text: str) -> None:
    # Against a low tier from nothing up, "<0" and "-5" would be in it if a value below zero were an amount.
    assert critical_tier(text, _critical(["[,40]"], None)) is None
    assert placement(text, "mg/dL", _rule(["[,40]"], None)) == Placement(1, "unreadable")


@pytest.mark.parametrize("case", [case for case in SEEDED_CASES if case.placed in (P1, P2)], ids=lambda case: f"{case.biomarker} {case.text}")
def test_every_seeded_result_placed_as_critical_is_in_that_tier_by_critical_tier(case: SeededCase) -> None:
    assert critical_tier(case.text, case.critical) == (1 if case.placed == P1 else 2)
