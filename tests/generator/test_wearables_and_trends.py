"""Wearable series and multi-draw trends, checked against the AI-answer oracles."""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

from contracts.member_app import validate_requisitions
from contracts.results_record import validate_results_record
from generator.__main__ import main as cli
from generator.catalog import Biomarker, Sex
from generator.member_app import trend
from generator.wearables import daily_series
from oracles.llm_checks import check_numbers, check_window_freshness

AS_OF = date(2026, 11, 11)


def test_stale_days_are_empty_and_last_reading_is_before_them() -> None:
    s = daily_series(seed=5, metric="hrv_sdnn", as_of=AS_OF, days=40, stale_days=9, missing_rate=0.0)
    assert all(v is None for d, v in s.points if d > AS_OF - timedelta(days=9))
    assert s.last_reading == AS_OF - timedelta(days=9)
    assert s.window_average(AS_OF, 7) is None


def test_ai_answer_built_on_stale_series_is_caught() -> None:
    s = daily_series(seed=5, metric="hrv_sdnn", as_of=AS_OF, stale_days=9)
    last = s.last_reading
    assert last is not None
    avg7 = s.window_average(last, 7)
    assert avg7 is not None
    answer = f"Last 7 days: {avg7:.1f} ms."
    readings = [v for _, v in s.points if v is not None]
    assert check_numbers(answer, readings + [avg7], source_unit=s.unit) == []
    assert [f.rule for f in check_window_freshness(answer, list(s.points), as_of=AS_OF)] == ["stale_window"]


def test_fresh_series_passes_freshness() -> None:
    s = daily_series(seed=6, metric="resting_hr", as_of=AS_OF, stale_days=0, missing_rate=0.0)
    avg7 = s.window_average(AS_OF, 7)
    assert check_window_freshness(f"Last 7 days: {avg7:.1f} bpm", list(s.points), as_of=AS_OF) == []


def test_series_is_deterministic() -> None:
    assert daily_series(1, "steps", AS_OF) == daily_series(1, "steps", AS_OF)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"metric": "nope"},
        {"metric": "steps", "days": 0},
        {"metric": "steps", "stale_days": 40},
        {"metric": "steps", "missing_rate": 1.0},
    ],
)
def test_series_rejects_bad_settings(kwargs: dict) -> None:
    with pytest.raises((KeyError, ValueError)):
        daily_series(seed=1, as_of=AS_OF, **kwargs)


def test_window_average_rejects_zero_days() -> None:
    with pytest.raises(ValueError):
        daily_series(1, "steps", AS_OF).window_average(AS_OF, 0)


def test_trend_with_same_day_duplicate() -> None:
    m = trend(seed=2, sex=Sex.MALE, biomarker="ldl_c", values=[90, 110, 130], start=date(2025, 6, 1), same_day_duplicate=True)
    dates = [r["dateOfService"][:10] for r in m.results]
    assert len(dates) == 3 and dates[1] == dates[2]
    assert len(m.requisitions) == 3 and [e.display for e in m.expectations] == ["90", "110", "130"]


def test_trend_needs_two_values() -> None:
    with pytest.raises(ValueError):
        trend(seed=2, sex=Sex.MALE, biomarker="ldl_c", values=[90], start=date(2025, 6, 1))


def test_unknown_biomarker_names_the_known_ones() -> None:
    with pytest.raises(KeyError, match="ldl_c"):
        trend(seed=2, sex=Sex.MALE, biomarker="unobtainium", values=[1, 2], start=date(2025, 6, 1))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"key": "bad key", "loinc": "1-1", "range_text": "1 - 2"},
        {"key": "x", "loinc": "nodash", "range_text": "1 - 2"},
        {"key": "x", "loinc": "1-1", "range_text": "not a range"},
    ],
)
def test_catalog_rejects_bad_fixtures(kwargs: dict) -> None:
    with pytest.raises(ValueError):
        Biomarker(name="X", unit="u", **kwargs)


def test_cli_writes_the_payloads_and_answer_key(tmp_path) -> None:
    assert cli(["--seed", "9", "--sex", "female", "--out", str(tmp_path)]) == 0
    requisitions = json.loads((tmp_path / "requisitions.json").read_text())
    record = json.loads((tmp_path / "results-record.json").read_text())
    bundle = json.loads((tmp_path / "bundle.json").read_text())
    key = json.loads((tmp_path / "expectations.json").read_text())
    validate_requisitions(requisitions)
    validate_results_record(record)
    assert bundle["resourceType"] == "Bundle"
    observations = [e for e in bundle["entry"] if e["resource"]["resourceType"] == "Observation"]
    assert len(key) == len(observations) == sum(len(v["biomarkerResults"]) for r in requisitions for v in r["visits"])
