"""The imaging stand-in's synthetic data: committed files match the generator, and the answer key follows the member rules."""

from __future__ import annotations

import json

from services import imaging_data


def test_committed_data_matches_the_generator() -> None:
    assert imaging_data.main(["--check"]) == 0, "run python -m services.imaging_data"


def test_check_reports_a_stale_file(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(imaging_data, "DATA_DIR", tmp_path)
    assert imaging_data.main(["--check"]) == 1
    assert "stale" in capsys.readouterr().err
    assert imaging_data.main([]) == 0
    assert imaging_data.main(["--check"]) == 0


def test_studies_belong_to_the_lab_apps_members() -> None:
    ids = imaging_data.member_ids()
    stored = imaging_data.stored(ids)["studies"]
    assert {s["memberId"] for s in stored} <= set(ids.values())
    assert len({s["id"] for s in stored}) == len(stored)


def test_answer_key_hides_cancelled_studies_and_unsigned_findings() -> None:
    ids = imaging_data.member_ids()
    key = imaging_data.answer_key(ids)
    listed = [s for m in key["members"].values() for s in m["studies"]]
    assert key["not_listed"] and not set(key["not_listed"]) & {s["id"] for s in listed}
    for s in listed:
        assert (s["findingsSummary"] is not None) == (s["status"] == "final"), s
        report = key["reports"][s["id"]]
        assert ("conclusion" in report) == (s["status"] == "final")
        assert report["subject"]["reference"] == f"Patient/{s['memberId']}"
    # Preliminary dictation exists in the store; the key must not carry it.
    preliminary = next(s for s in imaging_data.STUDIES if s.status == "preliminary")
    assert preliminary.dictation and preliminary.dictation not in json.dumps(key)


def test_every_member_state_is_covered() -> None:
    key = imaging_data.answer_key(imaging_data.member_ids())
    counts = {m["label"]: len(m["studies"]) for m in key["members"].values()}
    assert counts["awaiting"] == 0 and counts["reviewed"] >= 2
    statuses = {s.status for s in imaging_data.STUDIES}
    assert statuses == {"final", "preliminary", "registered", "cancelled"}
