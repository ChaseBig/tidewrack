"""Distribution rules compare a candidate with the live version. Nothing here reads the answer key."""

from __future__ import annotations

import itertools
import json
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any

import duckdb
import pytest

from dataplatform import drift_limits
from dataplatform.contract import Contract, load_contracts, parse
from dataplatform.drift_limits import (
    SHIFTS,
    Baseline,
    ScaleLimits,
    Scaling,
    baseline_of,
    drifted,
    halves,
    judged,
    scale_table,
    scaled,
    scalings,
    shifted,
    smallest_red,
)
from dataplatform.feed import Feed, build_feed
from dataplatform.lab_catalog import SECOND_LAB
from dataplatform.profile import Categories, Numbers, TableProfile, _chi_square_quantile, drift, main, paired_drift, profile, psi
from dataplatform.result_text import is_number, with_the_digits_of
from tests.dataplatform.support import with_results
from tests.dataplatform.test_contracts import GOOD


@pytest.fixture(scope="module")
def baseline(feed: Feed) -> Baseline:
    return baseline_of(feed)


def test_psi_is_zero_for_equal_bins_and_matches_the_formula_worked_by_hand() -> None:
    assert psi((50, 50), (50, 50)) == 0.0
    # Shares with half a row per bin: baseline 90.5/101 and 10.5/101, candidate 50.5/101 each.
    # (0.5 - 0.89604) * ln(0.5 / 0.89604) + (0.5 - 0.10396) * ln(0.5 / 0.10396) = 0.23104 + 0.62202
    assert psi((90, 10), (50, 50)) == pytest.approx(0.85306, abs=1e-4)
    assert psi((90, 10), (50, 50)) == pytest.approx(psi((50, 50), (90, 10)))
    assert psi((10, 0), (0, 10)) < float("inf")


def test_the_chi_square_approximation_is_close_to_the_table_values() -> None:
    assert _chi_square_quantile(3, 1.6449) == pytest.approx(7.815, abs=0.1)   # 95th percentile, 3 degrees of freedom
    assert _chi_square_quantile(1, 1.9600) == pytest.approx(5.024, abs=0.15)  # 97.5th percentile, 1 degree of freedom


def _contract(kind: str, **limits: float) -> Contract:
    column = {"type": "VARCHAR", "nullable": True, "phi": "none", "distribution": {"as": kind, **limits}}
    return parse({**GOOD, "columns": {**GOOD["columns"], "x": column}})


def _numbers(rows: int, n: int, mean: float, sd: float) -> TableProfile:
    return TableProfile(rows, {"x": {"*": {"value": Numbers(rows, n, mean, sd)}}})


def _categories(rows: int, nulls: int, **counts: int) -> TableProfile:
    return TableProfile(rows, {"x": {"*": {"value": Categories(rows, nulls, counts)}}})


def test_a_null_share_fires_above_its_limit_and_above_sampling_noise() -> None:
    contract = _contract("category", max_null_share_delta=0.05)
    steady, moved = _categories(1000, 10, a=990), _categories(1000, 100, a=900)
    assert drift(contract, steady, steady) == []
    assert drift(contract, steady, moved) == ["t.x: null share went from 0.01 to 0.1 (limit 0.05 at these row counts)"]
    # 4 points is under the limit of 5.
    assert drift(contract, steady, _categories(1000, 50, a=950)) == []
    # 1 of 10 against 3 of 10 is a 20 point change that ten rows produce by chance: 4 * sqrt(0.2 * 0.8 * 0.2) = 0.72.
    assert drift(contract, _categories(10, 1, a=9), _categories(10, 3, a=7)) == []


def test_a_mean_shift_is_measured_in_welchs_standard_errors() -> None:
    contract = _contract("number", max_mean_shift_se=4)
    steady = _numbers(100, 100, 10.0, 2.0)
    # One standard error is sqrt(2^2/100 + 2^2/100) = 0.2828, so the limit of 4 is a shift of 1.131.
    assert drift(contract, steady, _numbers(100, 100, 11.1, 2.0)) == []
    assert drift(contract, steady, _numbers(100, 100, 11.2, 2.0)) == ["t.x: mean went from 10 to 11.2 (limit 1.131 at these row counts)"]
    # The candidate's spread counts too: sqrt(2^2/100 + 9^2/100) = 0.922, so the limit is 3.688.
    assert drift(contract, steady, _numbers(100, 100, 8.8, 9.0)) == []
    assert drift(contract, steady, _numbers(100, 100, 6.0, 9.0)) == ["t.x: mean went from 10 to 6 (limit 3.688 at these row counts)"]
    # A baseline whose values all sit on one point does not shrink the limit to nothing.
    assert drift(contract, _numbers(100, 100, 10.0, 0.0), _numbers(100, 100, 10.5, 2.0)) == []


def test_a_statistic_over_fewer_than_thirty_values_on_either_side_is_not_judged() -> None:
    contract = _contract("number", max_mean_shift_se=4)
    assert drift(contract, _numbers(29, 29, 10.0, 2.0), _numbers(100, 100, 50.0, 2.0)) == []
    assert drift(contract, _numbers(30, 30, 10.0, 2.0), _numbers(30, 30, 50.0, 2.0)) == ["t.x: mean went from 10 to 50 (limit 2.066 at these row counts)"]
    nulls = _contract("category", max_null_share_delta=0.05)
    assert drift(nulls, _categories(29, 0, a=29), _categories(29, 29)) == []
    # A null share is judged on rows, so values that all went null are still seen.
    assert drift(nulls, _categories(30, 0, a=30), _categories(30, 30)) == ["t.x: null share went from 0 to 1 (limit 0.5164 at these row counts)"]


def test_psi_over_categories_counts_a_category_only_one_side_has() -> None:
    contract = _contract("category", max_psi=0.1)
    steady = _categories(1000, 0, a=500, b=500)
    assert drift(contract, steady, _categories(1000, 0, a=510, b=490)) == []
    (problem,) = drift(contract, steady, _categories(1000, 0, a=500, b=300, c=200))
    assert problem.startswith("t.x: PSI went from 0 to ") and problem.endswith("(limit 0.1 at these row counts)")


def test_a_group_on_one_side_only_is_reported() -> None:
    contract = _contract("category", max_psi=0.1)
    whole = {"value": Categories(10, 0, {"a": 10})}
    with_alt = TableProfile(10, {"x": {"*": whole, "alt": whole}})
    with_ldl = TableProfile(10, {"x": {"*": whole, "ldl": whole}})
    assert drift(contract, with_alt, with_ldl) == [
        "t.x: group alt is in the baseline and has no rows now",
        "t.x: group ldl has no baseline to compare with",
    ]
    assert drift(contract, TableProfile(10, {}), with_alt) == ["t.x: the baseline holds no profile of this column"]


def test_a_small_group_on_one_side_only_is_within_sampling_noise() -> None:
    """8 rows of 1000 is a share of 0.008; with a pooled share of 0.004 the floor is 4 * sqrt(0.004 * 0.996 * 2 / 1000) = 0.0113."""
    contract = _contract("category", max_psi=0.1)
    table = {"value": Categories(1000, 0, {"a": 1000})}
    with_abo = TableProfile(1000, {"x": {"*": table, "abo": {"value": Categories(8, 0, {"a": 8})}}})
    without = TableProfile(1000, {"x": {"*": table}})
    assert drift(contract, with_abo, without) == []
    with_alt = TableProfile(1000, {"x": {"*": table, "alt": {"value": Categories(60, 0, {"a": 60})}}})
    assert drift(contract, with_alt, without) == ["t.x: group alt is in the baseline and has no rows now"]
    assert drift(contract, without, with_alt) == ["t.x: group alt has no baseline to compare with"]


def test_a_profile_counts_shapes_decimals_and_the_mean_of_lab_text() -> None:
    contract = parse({**GOOD, "columns": {**GOOD["columns"], "x": {"type": "VARCHAR", "nullable": True, "phi": "none", "distribution": {"as": "lab_text", "by": "a", "max_psi": 0.1}}}})
    db = duckdb.connect()
    db.execute("CREATE TABLE t (a VARCHAR, x VARCHAR)")
    db.execute("INSERT INTO t VALUES ('g', '1.0'), ('g', '2.50'), ('g', '3'), ('g', '4'), ('g', '<5'), ('g', '>= 200'), ('g', 'NEGATIVE'), ('g', '17.5 H'), ('g', 'nan'), ('g', NULL), ('h', '9')")
    found = profile(db, contract)
    assert found.rows == 11
    g = found.columns["x"]["g"]
    assert g["shape"] == Categories(10, 1, {"censored": 2, "non_numeric": 3, "number": 4})
    assert g["decimals"] == Categories(10, 6, {"0": 2, "1": 1, "2": 1})
    assert g["value"] == Numbers(10, 4, 2.625, pytest.approx(1.25))
    assert found.columns["x"]["*"]["shape"] == Categories(11, 1, {"censored": 2, "non_numeric": 3, "number": 5})
    assert TableProfile.from_json(found.to_json()) == found


PAIRED = parse({
    **GOOD,
    "revision": ["m"],
    "columns": {
        **GOOD["columns"],
        "m": {"type": "VARCHAR", "nullable": False, "phi": "none"},
        "g": {"type": "VARCHAR", "nullable": False, "phi": "none"},
        "x": {"type": "DOUBLE", "nullable": True, "phi": "none", "distribution": {"as": "number", "by": "g", "max_paired_shift": 0.05, "max_paired_moved_share": 0.1}},
    },
})


def _row(key: str, x: Any, group: str = "glucose", message: str = "m1") -> dict[str, Any]:
    return {"a": key, "m": message, "g": group, "x": x}


ALLOWS = "the rule allows one, or 10% of them"


def _hundreds(count: int, moved: dict[int, float] | None = None) -> list[dict[str, Any]]:
    """`count` glucose rows keyed 1, 2, ... of value 100, with the values `moved` gives by key."""
    return [_row(str(key), (moved or {}).get(key, 100.0)) for key in range(1, count + 1)]


def test_the_paired_rule_refuses_a_group_once_more_than_a_tenth_of_its_values_moved_beyond_the_limit() -> None:
    live = _hundreds(20)
    assert paired_drift(PAIRED, live, _hundreds(20, {1: 150.0, 2: 150.0})) == {}  # two of twenty is a tenth
    assert paired_drift(PAIRED, live, _hundreds(20, {1: 106.0, 2: 106.0, 3: 94.0})) == {
        "x": [f"t.x where g = glucose: 3 of the 20 values both versions hold moved by more than 5%, by +6.0% at the median; {ALLOWS}"],
    }


def test_a_shift_on_one_labs_half_of_a_biomarker_is_seen_whatever_the_other_half_does() -> None:
    """Nine of twenty values read 10% high, as one lab of two would: the median change is 0, and nine moved."""
    second_lab = {key: 110.0 for key in range(2, 20, 2)}
    assert paired_drift(PAIRED, _hundreds(20), _hundreds(20, second_lab)) == {
        "x": [f"t.x where g = glucose: 9 of the 20 values both versions hold moved by more than 5%, by +10.0% at the median; {ALLOWS}"],
    }


def test_one_value_that_moved_never_trips_the_paired_rule_however_small_its_group() -> None:
    assert paired_drift(PAIRED, _hundreds(3), _hundreds(3, {1: 1000.0})) == {}
    assert paired_drift(PAIRED, _hundreds(3), _hundreds(3, {1: 110.0, 2: 80.0})) == {
        "x": [f"t.x where g = glucose: 2 of the 3 values both versions hold moved by more than 5%, by -5.0% at the median; {ALLOWS}"],
    }


def test_a_value_that_moved_by_exactly_the_limit_has_not_moved_beyond_it() -> None:
    assert paired_drift(PAIRED, _hundreds(3), _hundreds(3, {1: 105.0, 2: 95.0, 3: 105.0})) == {}


def test_the_paired_rule_skips_restated_new_and_non_numeric_keys() -> None:
    live = [_row("1", 100.0), _row("2", 0.0), _row("3", None), _row("4", 40.0)]
    candidate = [
        _row("1", 150.0, message="m2"),  # restated by the source: a correction, not drift
        _row("2", 5.0),                  # a baseline of zero has no relative change
        _row("3", 7.0),                  # nothing to pair with
        _row("4", 60.0),
        _row("5", 900.0),                # a key the live version lacks
    ]
    assert paired_drift(PAIRED, live, candidate) == {}  # one value, 4, moved
    assert paired_drift(PAIRED, live, [*candidate[1:], _row("1", 150.0)]) == {
        "x": [f"t.x where g = glucose: 2 of the 2 values both versions hold moved by more than 5%, by +50.0% at the median; {ALLOWS}"],
    }


def test_the_paired_rule_judges_each_group_on_its_own() -> None:
    live = [_row("1", 100.0), _row("2", 100.0), _row("3", 10.0, group="ldl"), _row("4", 10.0, group="ldl")]
    candidate = [_row("1", 150.0), _row("2", 100.0), _row("3", 12.0, group="ldl"), _row("4", 12.0, group="ldl")]
    assert paired_drift(PAIRED, live, candidate) == {
        "x": [f"t.x where g = ldl: 2 of the 2 values both versions hold moved by more than 5%, by +20.0% at the median; {ALLOWS}"],
    }


def test_the_clean_feed_profiles_the_same_in_every_cohort_because_the_generator_seed_moves_ids_only(feed: Feed, baseline: Baseline) -> None:
    def to_nine_digits(found: TableProfile) -> Any:
        """The profile with floats rounded, since a sum over other row ids can differ in its last digit."""
        return json.loads(found.to_json(), parse_float=lambda text: round(float(text), 9))

    for cohort in (1, 2):
        other = build_feed(cohort=cohort)
        assert {m.patient_id for m in other.truth.members}.isdisjoint(m.patient_id for m in feed.truth.members)
        assert {table: to_nine_digits(found) for table, found in baseline_of(other).profiles.items()} == {
            table: to_nine_digits(found) for table, found in baseline.profiles.items()
        }


@pytest.mark.parametrize("seed", range(5))
def test_one_half_of_the_clean_results_judged_against_the_other_breaks_no_rule(seed: int, feed: Feed) -> None:
    first, second = halves(feed, seed)
    ids = [{row["result_id"] for row in half.bronze["bronze_results"]} for half in (first, second)]
    assert (len(ids[0]), len(ids[1])) == (916, 917)  # 1833 results
    assert ids[0].isdisjoint(ids[1])
    assert drifted(second, baseline_of(first)) == []


def test_si_values_labelled_as_conventional_units_break_the_unit_rules_and_the_glucose_and_ldl_means(feed: Feed, baseline: Baseline) -> None:
    """The second lab's 88 rows in mmol/L, LDL's (93961144) and glucose's (97339417). Potassium's mmol/L is its own unit and stays."""
    assert drifted(shifted(feed, SHIFTS["si_labelled_conventional"]), baseline) == [
        "bronze_results.unit where biomarker_code = 93961144: PSI went from 0 to 1.493 (limit 0.4783 at these row counts)",
        "bronze_results.unit where biomarker_code = 97339417: PSI went from 0 to 1.699 (limit 0.2032 at these row counts)",
        "silver_results.value where biomarker = glucose: mean went from 148.9 to 81.87 (limit 64.51 at these row counts)",
        "silver_results.value where biomarker = ldl_c: mean went from 105.9 to 59.39 (limit 38.52 at these row counts)",
    ]


def test_ninety_five_values_with_a_flag_suffix_break_the_non_numeric_share(feed: Feed, baseline: Baseline) -> None:
    # 212 of 2286 rows are words; 95 more is 307. The limit is 4 * sqrt(p * (1 - p) * 2 / 2286) with p = 519 / 4572. Sixteen of
    # the 95 are among glucose's 204 rows, which held no words, so that group's share and shape move past their floors too.
    assert drifted(shifted(feed, SHIFTS["flag_suffix"], 95), baseline) == [
        "bronze_results.result_text: non_numeric share went from 0.09274 to 0.1343 (limit 0.03753 at these row counts)",
        "bronze_results.result_text where biomarker_code = 97339417: non_numeric share went from 0 to 0.07843 (limit 0.07688 at these row counts)",
        "bronze_results.result_text where biomarker_code = 97339417: PSI of shape went from 0 to 0.3213 (limit 0.2452 at these row counts)",
    ]
    # 262 of 2286 is 2.2 points up, inside the noise of a share this size, and glucose's group moves past its floor from 55 rows.
    assert drifted(shifted(feed, SHIFTS["flag_suffix"], 50), baseline) == []


def test_censored_values_that_lose_their_mark_break_the_censored_share(feed: Feed, baseline: Baseline) -> None:
    # 531 of 2286 rows are censored and 200 of those start with a bare <: 331 / 2286 = 0.1448. In silver they are 168 results,
    # which now hold a value: 824 of 1833 rows without one becomes 656. The antibody index, every one of which reads <1.0 NEG,
    # loses its only shape, but its 8 rows are below the 30 a group statistic needs.
    assert drifted(shifted(feed, SHIFTS["censor_mark_lost"]), baseline) == [
        "bronze_results.result_text: censored share went from 0.2323 to 0.1448 (limit 0.04628 at these row counts)",
        "silver_results.value: null share went from 0.4495 to 0.3579 (limit 0.06483 at these row counts)",
    ]


def test_a_nulled_lab_flag_breaks_the_null_share_in_bronze_and_silver(feed: Feed, baseline: Baseline) -> None:
    problems = drifted(shifted(feed, SHIFTS["flag_nulled"]), baseline)
    assert problems[0] == "bronze_results.lab_out_of_range: null share went from 0.1422 to 1 (limit 0.05856 at these row counts)"
    # 176 of 1833 silver rows are pending, 22 for each full order. The limit is 4 * sqrt(p * (1 - p) * 2 / 1833) with p = 2009 / 3666.
    assert "silver_results.out_of_range: null share went from 0.09602 to 1 (limit 0.06576 at these row counts)" in problems
    assert all("out_of_range" in p for p in problems)


def test_lost_trailing_zeros_break_the_decimals_rule(feed: Feed, baseline: Baseline) -> None:
    """Triglycerides (92880875) print a decimal only in their eight 120.00, so that group's count of decimal places moves past its floor."""
    assert drifted(shifted(feed, SHIFTS["trailing_zero_lost"]), baseline) == [
        "bronze_results.result_text: PSI of decimals went from 0 to 0.1199 (limit 0.1 at these row counts)",
        "bronze_results.result_text where biomarker_code = 92880875: PSI of decimals went from 0 to 1.041 (limit 0.7701 at these row counts)",
    ]


def test_a_tenth_of_a_percent_on_one_biomarker_is_below_every_distribution_rule(feed: Feed, baseline: Baseline) -> None:
    """ALT has 56 numbers with a standard deviation of 12.96, so 4 standard errors is 9.8 on a mean of 22.6.

    At the lab's own precision a 0.1% shift changes 30 printed values. The keyed diff against the
    live version sees each of them (tests/dataplatform/test_diff.py); no distribution rule does.
    """
    shifted_feed = scaled(feed, "ALT", 1.001)
    changed = sum(a != b for a, b in zip(feed.bronze["bronze_results"], shifted_feed.bronze["bronze_results"], strict=True))
    assert changed == 30
    assert judged(shifted_feed, baseline) == drift_limits.Reading([], [])


def test_alt_fifty_percent_high_is_seen_by_the_paired_rule_only_and_doubled_by_the_mean_too(feed: Feed, baseline: Baseline) -> None:
    """Welch's standard error grows with the candidate's spread: sqrt(12.96^2 / 56 + 19.44^2 / 56) = 3.12, so 4 of them is 12.5 against a shift of 11.3."""
    assert judged(scaled(feed, "ALT", 1.5), baseline) == drift_limits.Reading(
        [], [f"silver_results.value where biomarker = alt: 56 of the 56 values both versions hold moved by more than 5%, by +50.0% at the median; {ALLOWS}"],
    )
    assert drifted(scaled(feed, "ALT", 2.0), baseline) == ["silver_results.value where biomarker = alt: mean went from 22.59 to 45.17 (limit 15.49 at these row counts)"]


def test_glucose_twenty_percent_high_on_results_the_live_version_holds_breaks_the_paired_rule(feed: Feed, baseline: Baseline) -> None:
    found = judged(scaled(feed, "Glucose", 1.2), baseline)
    assert found.profile == []  # 107 values with a standard deviation of 124: the mean rule needs a larger shift
    assert found.paired == [f"silver_results.value where biomarker = glucose: 107 of the 107 values both versions hold moved by more than 5%, by +20.0% at the median; {ALLOWS}"]


def test_glucose_from_the_second_lab_ten_percent_high_is_seen_by_the_paired_rule_and_by_no_profile_rule(feed: Feed, baseline: Baseline) -> None:
    """The second lab sends 49 of the 107 glucose values both versions hold, so the median change is 0 and the mean barely moves."""
    assert judged(scaled(feed, "Glucose", 1.1, SECOND_LAB), baseline) == drift_limits.Reading([], [
        f"silver_results.value where biomarker = glucose: 49 of the 107 values both versions hold moved by more than 5%, by +10.0% at the median; {ALLOWS}",
    ])


def test_tsh_four_percent_high_moves_eight_printed_values_past_the_paired_limit(feed: Feed, baseline: Baseline) -> None:
    """0.39 times 1.04 is 0.4056, which the lab's two decimals print as 0.41: 5.1% up. Every other TSH value moves less than 5%."""
    assert judged(scaled(feed, "TSH", 1.04), baseline).paired == [
        f"silver_results.value where biomarker = tsh: 8 of the 56 values both versions hold moved by more than 5%, by +5.1% at the median; {ALLOWS}",
    ]


def test_glucose_two_percent_a_build_passes_every_promotion_and_eight_builds_of_it_fail_against_the_first(feed: Feed) -> None:
    """Each build is judged against the one before, so a slow drift passes each step; the paired limit of 5% sees the sum of eight."""
    builds = [scaled(feed, "Glucose", 1.02**step) for step in range(9)]
    for before, after in itertools.pairwise(builds):
        assert judged(after, baseline_of(before)) == drift_limits.Reading([], [])
    assert judged(builds[8], baseline_of(builds[0])).paired == [
        f"silver_results.value where biomarker = glucose: 107 of the 107 values both versions hold moved by more than 5%, by +17.1% at the median; {ALLOWS}",
    ]


def test_smallest_red_finds_the_first_dose_that_fails() -> None:
    assert smallest_red(1, 100, lambda dose: ["red"] if dose >= 37 else []) == (37, "red")
    assert smallest_red(1, 100, lambda dose: ["red"]) == (1, "red")
    assert smallest_red(1, 100, lambda dose: []) is None


def test_the_scale_table_prints_a_limit_or_the_largest_shift_tried() -> None:
    assert scale_table([ScaleLimits("ALT", 56, 30, 43, 6, 6), ScaleLimits("TSH", 56, None, 120, 6, None)]).splitlines()[2:] == [
        "| ALT | 56 | -30% | +43% | -6% | +6% |",
        "| TSH | 56 | not by -99% | +120% | -6% | not by +400% |",
    ]


def test_the_limits_cli_prints_false_alarms_shifts_and_one_row_per_biomarker(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(drift_limits, "SHIFTS", {"flag_suffix": SHIFTS["flag_suffix"]})
    assert drift_limits.main(["--halves", "1", "--biomarker", "Hemoglobin A1c"]) == 0
    out = capsys.readouterr().out
    assert "False alarms: 0 of 1 random splits of the results into two halves (budget 5%)" in out
    assert "55 rows: bronze_results.result_text where biomarker_code = 97339417: PSI of shape went from 0 to 0.2698" in out
    assert out.endswith("|---|---|---|---|---|---|\n| Hemoglobin A1c | 66 | -28% | +39% | -5% | +5% |\n")
    assert drift_limits.main(["--halves", "0", "--biomarker", "Unobtainium"]) == 2
    monkeypatch.setattr(drift_limits, "halves", lambda feed, seed: (feed, shifted(feed, SHIFTS["flag_suffix"])))
    assert drift_limits.false_alarms(build_feed(), range(2)) == 2
    monkeypatch.setattr(drift_limits, "numbers_by_biomarker", lambda feed: {})
    monkeypatch.setattr(drift_limits, "false_alarms", lambda feed, seeds: 1)
    assert drift_limits.main(["--halves", "20"]) == 0  # 1 of 20 is the 5% budget
    monkeypatch.setattr(drift_limits, "false_alarms", lambda feed, seeds: 2)
    assert drift_limits.main(["--halves", "20"]) == 1


def test_the_profile_cli_prints_json_and_refuses_an_unknown_table(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--table", "silver_results"]) == 0
    assert '"rows": 1833' in capsys.readouterr().out
    assert main(["--table", "nope"]) == 2


def test_every_profiled_table_is_one_the_limits_run_measures() -> None:
    profiled = {c.table for c in load_contracts().values() if any(col.distribution for col in c.columns)}
    assert profiled == set(drift_limits.PROFILED)


@pytest.mark.parametrize(
    "spec,message",
    [
        ({"max_psi": 0.1}, "column a distribution needs `as`, one of category, lab_text, number"),
        ({"as": "category", "max_mean_shift_se": 4}, "column a distribution as category has no limit max_mean_shift_se"),
        # PSI over numbers needs bins, and a bin edge on a cluster of equal rounded values makes it step from 0 past any limit.
        ({"as": "number", "max_psi": 0.1}, "column a distribution as number has no limit max_psi"),
        ({"as": "number"}, "column a distribution declares no limit"),
        ({"as": "number", "by": "b", "max_mean_shift_se": 4}, "distribution of a: by names column\\(s\\) the contract does not declare: b"),
    ],
)
def test_a_malformed_distribution_is_refused(spec: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        parse({**GOOD, "columns": {"a": {**GOOD["columns"]["a"], "distribution": spec}}})


def test_a_paired_limit_needs_a_key_to_pair_on() -> None:
    with pytest.raises(ValueError, match="column a sets max_paired_shift, which needs the table to declare a key"):
        parse({**GOOD, "key": [], "columns": {"a": {**GOOD["columns"]["a"], "distribution": {"as": "number", "max_paired_shift": 0.05, "max_paired_moved_share": 0.1}}}})


@pytest.mark.parametrize("limit", ["max_paired_shift", "max_paired_moved_share"])
def test_the_paired_rule_needs_both_its_limit_and_the_share_that_may_move_beyond_it(limit: str) -> None:
    """A share left to a default in code would be a limit no contract line, and so no promotion term, shows."""
    with pytest.raises(ValueError, match="column a distribution sets one of max_paired_shift and max_paired_moved_share; the paired rule needs both"):
        parse({**GOOD, "columns": {"a": {**GOOD["columns"]["a"], "distribution": {"as": "number", limit: 0.05}}}})


def test_the_paired_share_is_the_contracts_and_decides_how_many_moved_values_a_group_may_hold() -> None:
    live, candidate = _hundreds(20), _hundreds(20, {1: 150.0, 2: 150.0, 3: 150.0, 4: 150.0})
    assert paired_drift(PAIRED, live, candidate) == {
        "x": [f"t.x where g = glucose: 4 of the 20 values both versions hold moved by more than 5%, by +50.0% at the median; {ALLOWS}"],
    }
    rule = replace(PAIRED.column("x").distribution, max_paired_moved_share=0.2)
    widened = replace(PAIRED, columns=tuple(replace(c, distribution=rule) if c.name == "x" else c for c in PAIRED.columns))
    assert paired_drift(widened, live, candidate) == {}


DOC = Path(__file__).resolve().parents[2] / "docs" / "data-platform.md"


def _glucose_run_read_high(feed: Feed, count: int) -> Feed:
    """The first `count` plain-number glucose finals the lab sent once in mg/dL, by message id, read 40% high and flagged against its 65 - 99: one analyser's run."""
    def read_high(results: list[dict[str, Any]]) -> None:
        sent = Counter(r["result_id"] for r in results)
        once = [r for r in results if r["biomarker_name"] == "Glucose" and r["unit"] == "mg/dL" and r["result_status"] == "final" and sent[r["result_id"]] == 1 and is_number(r["result_text"])]
        for r in sorted(once, key=lambda r: r["message_id"])[:count]:
            r["result_text"] = with_the_digits_of(r["result_text"], float(r["result_text"]) * 1.4)
            r["lab_out_of_range"] = not 65 <= float(r["result_text"]) <= 99
    return with_results(feed, read_high)


def test_a_run_on_a_tenth_or_fewer_of_a_biomarkers_paired_values_passes_the_paired_rule_at_any_size_as_the_doc_says(feed: Feed, baseline: Baseline) -> None:
    assert judged(_glucose_run_read_high(feed, 10), baseline).paired == []
    assert judged(_glucose_run_read_high(feed, 11), baseline).paired == [
        f"silver_results.value where biomarker = glucose: 11 of the 107 values both versions hold moved by more than 5%, by +40.0% at the median; {ALLOWS}",
    ]
    assert "Ten of the 107 glucose values both versions hold, read 40% high, pass it." in DOC.read_text(encoding="utf-8")


def _doc_rows(starting: str) -> list[str]:
    """The data rows of the doc's table whose header row starts with `starting`."""
    lines = DOC.read_text(encoding="utf-8").splitlines()
    first = next(i for i, line in enumerate(lines) if line.startswith(starting)) + 2
    return list(itertools.takewhile(lambda line: line.startswith("| "), lines[first:]))


def test_the_doc_quotes_the_size_of_day_one_and_the_false_alarms_two_hundred_splits_give(feed: Feed) -> None:
    results = feed.bronze["bronze_results"]
    assert (len(results), len({r["result_id"] for r in results})) == (2286, 1833)
    alarms = {seed: problems for seed in range(200) if (problems := drifted(halves(feed, seed)[1], baseline_of(halves(feed, seed)[0])))}
    assert sorted(alarms) == [11, 59, 80, 101, 128, 172, 195]
    assert all(len(problems) == 1 and problems[0].startswith("bronze_results.") for problems in alarms.values())
    whole_table = sorted(seed for seed, problems in alarms.items() if " where " not in problems[0])
    assert whole_table == [172, 195]
    text = DOC.read_text(encoding="utf-8")
    assert "2,286 bronze result rows for 1,833 results" in text
    assert "7 of 200 splits turn a rule red, each one share or PSI of bronze: five in one biomarker's rows and two over the whole table" in text


def test_the_doc_quotes_the_dose_each_shift_is_seen_from(feed: Feed, baseline: Baseline) -> None:
    quoted = [row.split(" | ")[1:] for row in _doc_rows("| Change | Rows it could touch")]
    eligible = [sum(map(shift.eligible, feed.bronze["bronze_results"])) for shift in SHIFTS.values()]
    found = [drift_limits.shift_limit(feed, baseline, shift) for shift in SHIFTS.values()]
    assert quoted == [[f"{rows:,}", f"{limit[0]} rows |"] for rows, limit in zip(eligible, found, strict=True) if limit]


def _quoted_scalings(feed: Feed) -> dict[str, tuple[Scaling, int]]:
    """The scaling rows the run prints, by the label the doc quotes them under."""
    return {scaling.label: (scaling, rows) for scaling, rows in scalings(feed, list(drift_limits.numbers_by_biomarker(feed))).items()}


def test_the_doc_quotes_one_scaling_row_per_biomarker_with_a_number_then_one_per_biomarker_the_second_lab_sends(feed: Feed) -> None:
    labels = [row.split(" | ")[0].removeprefix("| ") for row in _doc_rows("| Biomarker | Bronze rows")]
    assert labels == [*drift_limits.numbers_by_biomarker(feed), "Glucose, lab_b only", "LDL Cholesterol, lab_b only"]
    assert labels == list(_quoted_scalings(feed))


@pytest.mark.parametrize("row", range(20))
def test_the_doc_quotes_the_scaling_limits_the_run_prints(row: int, feed: Feed, baseline: Baseline) -> None:
    quoted = _doc_rows("| Biomarker | Bronze rows")[row]
    scaling, rows = _quoted_scalings(feed)[quoted.split(" | ")[0].removeprefix("| ")]
    assert scale_table([drift_limits.scale_limits(feed, baseline, scaling, rows)]).splitlines()[2] == quoted
