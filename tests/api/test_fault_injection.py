"""Plant each known bug and prove the matching checks catch it, and only those checks.

This is the evidence that the suite can fail: a check that never goes red
under an actual bug is not a check. Most faults reach one surface and turn one
check red. naive_censor reaches two: the results page shows the wrong flag and
the AI summary repeats it, so the results check and both AI checks go red.
"""

from __future__ import annotations

from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from app.logic import KNOWN_FAULTS, active_faults
from app.main import create_app
from app.store import Store, seeded_store
from generator.wearables import Series
from tests.api.checks import ALL_CHECKS

CATCHES: dict[str, tuple[str, ...]] = {
    "plan_no_content": ("plan_consistent_with_requisitions",),
    "blank_summary": ("wearable_summaries_not_blank",),
    "wearable_unit_swapped": ("wearable_units_match",),
    "display_reformatted": ("results_match_answer_key",),
    "naive_censor": ("results_match_answer_key", "ai_numbers_match_source", "ai_findings_match_answer_key", "flags_agree_with_lab_call"),
    # stale_slot books without asking the partner, so a partner response cannot be lost either.
    "stale_slot": ("booking_never_double_books", "booking_retry_is_idempotent"),
    "tz_shift": ("slot_labels_match_lab_time",),
    "ai_wrong_number": ("ai_numbers_match_source",),
    "ai_stale_window": ("ai_window_is_anchored",),
    "ingest_last_write_wins": ("ingestion_keeps_newest_version",),
    "booking_retry_not_idempotent": ("booking_retry_is_idempotent",),
}


def test_every_fault_has_a_catching_check() -> None:
    assert set(CATCHES) == set(KNOWN_FAULTS)
    assert all(set(checks) <= set(ALL_CHECKS) for checks in CATCHES.values())


def test_every_check_is_proven_by_a_fault() -> None:
    assert {c for checks in CATCHES.values() for c in checks} == set(ALL_CHECKS)


@pytest.fixture(scope="module")
def store() -> Store:
    return seeded_store()


@pytest.mark.parametrize("fault", sorted(KNOWN_FAULTS))
def test_fault_turns_exactly_its_check_red(fault: str) -> None:
    # A fresh store per fault: the ingestion check writes to the feed, and a planted fault
    # can leave a result changed for the next fault's run.
    store = seeded_store()
    client = TestClient(create_app(store, faults=frozenset({fault})))
    red: dict[str, list[str]] = {}
    for name, check in ALL_CHECKS.items():
        problems = [p for mid in store.ids() for p in check(client, store.get(mid))]  # type: ignore[arg-type]
        if problems:
            red[name] = problems
    assert sorted(red) == sorted(CATCHES[fault]), {k: v[:3] for k, v in red.items()}


CENSORED_SCENARIOS = (
    "censored_at_cutoff", "below_detection", "above_reportable",
    "censored_le_at_cutoff", "censored_ge_at_low_edge", "above_near_upper", "below_on_two_sided",
)


def test_naive_censor_breaks_the_censored_cases_specifically(store: Store) -> None:
    client = TestClient(create_app(store, faults=frozenset({"naive_censor"})))
    problems = [p for mid in store.ids() for p in ALL_CHECKS["results_match_answer_key"](client, store.get(mid))]  # type: ignore[arg-type]
    assert "glucose/below_on_two_sided b555a37a-27cd-4777-98d2-2445c86f23ab: flag in_range != expected indeterminate (shown '<66.3')" in problems
    # Each problem names a censored scenario and then the result's id.
    assert all(any(f"/{s} " in p.split(": ")[0] for s in CENSORED_SCENARIOS) for p in problems), problems
    # Only the flag moves. The value, unit and range text are still shown as stored.
    assert all(": flag " in p for p in problems), problems


def test_env_faults_are_ignored_unless_lrd_env_is_local(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LRD_FAULTS", "stale_slot")
    for env in (None, "", "dev", "staging", "preprod", "prod", "LOCAL"):
        if env is None:
            monkeypatch.delenv("LRD_ENV", raising=False)
        else:
            monkeypatch.setenv("LRD_ENV", env)
        with pytest.warns(RuntimeWarning, match="LRD_FAULTS ignored"):
            assert active_faults() == frozenset(), env
    monkeypatch.setenv("LRD_ENV", "local")
    assert active_faults() == frozenset({"stale_slot"})


def test_an_empty_lrd_faults_needs_no_lrd_env_and_does_not_warn(monkeypatch: pytest.MonkeyPatch, recwarn: pytest.WarningsRecorder) -> None:
    monkeypatch.setenv("LRD_FAULTS", " ")
    monkeypatch.delenv("LRD_ENV", raising=False)
    assert active_faults() == frozenset()
    assert not recwarn.list


def test_explicit_fault_names_do_not_depend_on_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LRD_ENV", raising=False)
    assert active_faults("tz_shift") == frozenset({"tz_shift"})
    with pytest.raises(ValueError, match="unknown fault"):
        active_faults("nope")


def test_a_deployed_app_started_with_faults_runs_clean(monkeypatch: pytest.MonkeyPatch, store: Store) -> None:
    monkeypatch.setenv("LRD_FAULTS", ",".join(sorted(KNOWN_FAULTS)))
    monkeypatch.setenv("LRD_ENV", "staging")
    with pytest.warns(RuntimeWarning):
        client = TestClient(create_app(store))
    for name, check in ALL_CHECKS.items():
        assert [p for mid in store.ids() for p in check(client, store.get(mid))] == [], name  # type: ignore[arg-type]


def _shifted(record, delta: float):
    """The same member with every wearable reading moved by delta, as the generator would store it."""
    wearables = {
        m: Series(s.metric, s.unit, tuple((d, None if v is None else v + delta) for d, v in s.points))
        for m, s in record.wearables.items()
    }
    return replace(record, wearables=wearables)


def test_wearable_check_compares_with_the_generator_not_the_api(store: Store) -> None:
    """The clean app serves the original series; the check is handed a record whose series differ."""
    client = TestClient(create_app(store, faults=frozenset()))
    record = store.get(store.ids()[0])
    assert ALL_CHECKS["wearable_summaries_not_blank"](client, record) == []  # type: ignore[arg-type]
    problems = ALL_CHECKS["wearable_summaries_not_blank"](client, _shifted(record, 3.0))
    assert problems and all("the 7-day average is" in p for p in problems), problems


def test_ai_number_check_uses_the_generator_series(store: Store) -> None:
    client = TestClient(create_app(store, faults=frozenset()))
    record = next(store.get(i) for i in store.ids() if store.get(i).label == "reviewed")  # type: ignore[union-attr]
    assert ALL_CHECKS["ai_numbers_match_source"](client, record) == []  # type: ignore[arg-type]
    assert ALL_CHECKS["ai_numbers_match_source"](client, _shifted(record, 3.0)), "an HRV average that the data no longer supports must be flagged"
