"""The expected silver results and gold tables, computed in Python from what the generator built.

Nothing here reads a bronze, silver or gold row or runs SQL. Counts and flags come from the
generator's answer key (generator.answer_key.Expectation), values from the result text a member
must see in the catalog unit, the lab's own text and arrival time from what the feed sent, and
events from the list members meant to send. A bug in the pipeline SQL therefore shows up as a disagreement with these
rows.

The silver expectation covers the columns the answer key knows (EXPECTED_SILVER_COLUMNS), the
lab's range text and where the result lies against it among them. The gold
expectations cover every column, so a gold column the oracle does not expect is a difference.
"""

from __future__ import annotations

import math
import statistics
from collections import Counter, defaultdict
from datetime import date, datetime
from typing import Any

from dataplatform.feed import Truth
from dataplatform.lab_catalog import SI_UNITS, range_in_si_units
from dataplatform.tracking import member_key
from generator.answer_key import Expectation
from generator.member_app import LAB_FLAGS_OUT_OF_RANGE
from oracles.results import Classification

OUT_OF_RANGE = {c.value for c in LAB_FLAGS_OUT_OF_RANGE}
# Where a correct reader places a result against the lab's range, by the generator's classification of it.
RANGE_CALL = {
    Classification.IN_RANGE.value: "inside", Classification.QUALITATIVE_MATCH.value: "inside",
    Classification.ABOVE.value: "outside", Classification.BELOW.value: "outside", Classification.QUALITATIVE_MISMATCH.value: "outside",
    Classification.NO_RANGE.value: "unknown", Classification.INDETERMINATE.value: "unknown",
}
FUNNEL = (("viewed_result", 1, "result_viewed"), ("opened_ai_summary", 2, "ai_summary_opened"), ("started_booking", 3, "booking_started"), ("completed_booking", 4, "booking_completed"))
EXPECTED_SILVER_COLUMNS = ("result_id", "member_key", "biomarker", "result_text", "result_kind", "unit", "value", "out_of_range", "pending", "reference_range", "range_call")
TOLERANCE = 1e-6


def _number(text: Any) -> float | None:
    """The value of a plain number as the lab wrote it; None for censored, qualitative or pending text."""
    if not isinstance(text, str) or not text or not (text[0].isdigit()):
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _kind(display: Any) -> str:
    """What a member is shown: a number, a value below or above what the lab can report, words, or nothing yet."""
    if display is None:
        return "pending"
    if _number(display) is not None:
        return "numeric"
    return {"<": "censored_low", ">": "censored_high"}.get(display[:1], "qualitative")


def _sent_in_si_units(truth: Truth, e: Expectation) -> bool:
    """Whether the lab sent the newest version of this result in the biomarker's SI unit, as the second lab does."""
    return e.biomarker in SI_UNITS and truth.sent[e.result_id][1] == SI_UNITS[e.biomarker][0]


def _value(truth: Truth, e: Expectation) -> float | None:
    """The number a member must see in the catalog unit. A number the second lab printed in SI units is that number converted, not the one it was rounded from."""
    if not _sent_in_si_units(truth, e):
        return _number(e.display)
    printed = _number(truth.sent[e.result_id][0])
    return None if printed is None else round(printed * SI_UNITS[e.biomarker][1], 6)


def _reference_range(truth: Truth, e: Expectation) -> str | None:
    """The range printed beside the newest version: the second lab prints it in its SI unit."""
    if e.reference_range is None or not _sent_in_si_units(truth, e):
        return e.reference_range
    return range_in_si_units(e.reference_range, e.biomarker)


def _when(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", ""))


def expected_gold(truth: Truth) -> dict[str, list[dict[str, Any]]]:
    biomarker: dict[str, dict[str, Any]] = defaultdict(lambda: {"results": 0, "members": set(), "out_of_range": 0, "kinds": Counter(), "values": [], "arrived": []})
    people: list[dict[str, Any]] = []
    for m in truth.members:
        shown = {e.result_id: e for e in m.expectations}
        drawn: list[datetime] = []
        out = pending = 0
        for r in m.results:
            e = shown[r["id"]]
            agg = biomarker[e.biomarker]
            agg["results"] += 1
            agg["members"].add(m.patient_id)
            flagged = e.expected in OUT_OF_RANGE
            agg["out_of_range"] += flagged
            agg["kinds"][_kind(e.display)] += 1
            out += flagged
            pending += e.pending
            value = _value(truth, e)
            if value is not None:
                agg["values"].append(value)
            drawn.append(_when(r["dateOfService"]))
            agg["arrived"].append(_when(truth.arrived[r["id"]]))
        people.append({
            "member_key": member_key(m.patient_id),
            "sex": m.sex.value,
            "requisitions": len(m.requisitions),
            "results": len(m.results),
            "out_of_range": out,
            "pending": pending,
            "last_drawn_at": max(drawn),
            "data_through": max(_when(truth.arrived[r["id"]]) for r in m.results),
        })
    summary = [
        {
            "biomarker": key,
            "results": a["results"],
            "members": len(a["members"]),
            "out_of_range": a["out_of_range"],
            "pending": a["kinds"]["pending"],
            "numeric_results": a["kinds"]["numeric"],
            "censored_low": a["kinds"]["censored_low"],
            "censored_high": a["kinds"]["censored_high"],
            "qualitative": a["kinds"]["qualitative"],
            "mean_of_numeric": round(sum(a["values"]) / len(a["values"]), 6) if a["values"] else None,
            "median_of_numeric": round(statistics.median(a["values"]), 6) if a["values"] else None,
            "data_through": max(a["arrived"]),
        }
        for key, a in biomarker.items()
    ]
    funnel = []
    for stage, step, event in FUNNEL:
        sent = [ev for ev in truth.events if ev["event"] == event]
        through = max((_when(ev["occurred_at"]) for ev in sent), default=None)
        funnel.append({"stage": stage, "step": step, "members": len({ev["member_id"] for ev in sent}), "events": len(sent), "data_through": through})
    daily: dict[date, int] = defaultdict(int)
    for ev in truth.events:
        if ev["event"] == "ai_summary_opened":
            daily[_when(ev["occurred_at"]).date()] += 1
    return {
        "gold_biomarker_summary": summary,
        "gold_member_summary": people,
        "gold_booking_funnel": funnel,
        "gold_ai_summary_daily": [{"day": d, "opens": n} for d, n in daily.items()],
    }


def expected_silver_results(truth: Truth) -> list[dict[str, Any]]:
    """One row per result: the lab's own text, and the unit, value and flags a member must be shown."""
    rows: list[dict[str, Any]] = []
    for m in truth.members:
        for e in m.expectations:
            rows.append({
                "result_id": e.result_id,
                "member_key": member_key(m.patient_id),
                "biomarker": e.biomarker,
                "result_text": truth.sent[e.result_id][0],
                "result_kind": _kind(e.display),
                "unit": e.unit,
                "value": _value(truth, e),
                "out_of_range": None if e.pending else e.expected in OUT_OF_RANGE,
                "pending": e.pending,
                "reference_range": _reference_range(truth, e),
                "range_call": None if e.pending else RANGE_CALL[e.expected or ""],
            })
    return rows


def expected_tables(truth: Truth) -> dict[str, list[dict[str, Any]]]:
    """Every table the answer key can speak for."""
    return {"silver_results": expected_silver_results(truth), **expected_gold(truth)}


def _same(a: Any, b: Any) -> bool:
    if isinstance(a, float) or isinstance(b, float):
        return a is not None and b is not None and math.isclose(float(a), float(b), rel_tol=0, abs_tol=TOLERANCE)
    return bool(a == b)


def compare(table: str, key: tuple[str, ...], actual: list[dict[str, Any]], expected: list[dict[str, Any]]) -> list[str]:
    """Differences between a built table and its oracle rows, matched on `key`, the contract's key."""
    partial = table == "silver_results"
    want = {tuple(r[k] for k in key): r for r in expected}
    got = {tuple(r.get(k) for k in key): r for r in actual}
    problems = [f"{table}: {len(actual) - len(got)} duplicate key(s)"] if len(got) != len(actual) else []
    problems += [f"{table} {k}: missing" for k in sorted(set(want) - set(got), key=str)]
    problems += [f"{table} {k}: not expected" for k in sorted(set(got) - set(want), key=str)]
    for k in sorted(set(want) & set(got), key=str):
        for column, value in want[k].items():
            if column not in got[k]:
                problems.append(f"{table} {k}: column {column} missing")
            elif not _same(got[k][column], value):
                problems.append(f"{table} {k}: {column} is {got[k][column]!r}, expected {value!r}")
        extra = sorted(set(got[k]) - set(want[k]))
        if extra and not partial:
            problems.append(f"{table} {k}: unexpected column(s) {', '.join(extra)}")
    return problems
