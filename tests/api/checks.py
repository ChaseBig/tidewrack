"""Reusable API checks. Each returns a list of violations; empty means the check passed.

The fault-injection tests run these same checks against an app with a bug
planted, so every check is proven able to fail. A check takes either a FastAPI
TestClient or a tests.api.target.HttpTarget for a running server; the ports it
needs beyond GET and POST are in tests/api/target.py.

Expected values come from the data the generator holds (the member's FHIR
bundle, wearable series, requisitions, the lab list and the store's AS_OF
date), never from another call to the API under test. A value read back from
the API is only ever the thing being checked.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from app.scheduling import LABS
from app.store import AS_OF, MemberRecord, RequisitionState
from generator.answer_key import Expectation
from generator.feed import message
from oracles.llm_checks import check_window_freshness, extract_numbers
from tests.api.target import feed_token_of, now_of, partner_of

AWAITING = {"awaiting_results", "awaiting_clinician_review"}


def _get(client: TestClient, record: MemberRecord, path: str) -> Any:
    return client.get(f"/members/{record.id}{path}", headers={"X-Member-Id": record.id})


# Where every field of a /results row comes from. "feed:<key>" fields are copied from the lab
# feed and must equal it; "answer_key:<attr>" fields are graded against the generator's answer
# key; the one "flag_and_feed" field is graded against the row's own flag and the feed's range
# (_unjudged_reason_problems). A field the response carries that is not listed here fails the check, so a new field
# cannot ship ungraded. Once, lab_out_of_range read a mistyped feed key and was null on
# every result, and nothing failed, because no check compared pass-through fields with the feed.
RESULT_FIELD_SOURCES: dict[str, str] = {
    "id": "feed:id",
    "quest_code": "feed:questBiomarkerId",
    "name": "feed:biomarkerName",
    "date_of_service": "feed:dateOfService",
    "lab_out_of_range": "feed:testResultOutOfRange",
    "display": "answer_key:display",
    "unit": "answer_key:unit",
    "reference_range": "answer_key:reference_range",
    "flag": "answer_key:expected",
    "unjudged_reason": "flag_and_feed:questReferenceRange",
    # Graded against the answer key's held. A held row is the placeholder (HELD_ROW_NULLS) and is graded
    # by _held_row_problems; tests/api/critical_checks.py grades what happens to it after release.
    "held": "answer_key:held",
}
# The fields a held row carries as null: everything that would say something about its value.
HELD_ROW_NULLS = ("display", "unit", "reference_range", "flag", "lab_out_of_range", "unjudged_reason")
UNJUDGED_FLAGS = ("no_range", "indeterminate")
UNJUDGED_REASONS = ("no_range", "mark_conflict", "not_placed")
# Range text that only says the lab gave no range, in lower case. Written out here a second time,
# apart from the app's own list in app/flagging.py, so that a text dropped from the app's list
# fails the check. tests/api/test_result_fields.py compares the two readings text by text.
NO_RANGE_TEXTS = ("none given", "none", "not estab.", "not established", "n/a", "na", "-", "--", ".")
_INVISIBLE = "".join(chr(code) for code in (0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF))
_EDGES = re.compile(rf"^[\s{_INVISIBLE}]+|[\s{_INVISIBLE}]+$")


def no_range_sent(text: Any) -> bool:
    """True when the feed's range text is missing, blank, or only says there is no range."""
    said = _EDGES.sub("", text or "")
    return said == "" or (said.isascii() and said.lower() in NO_RANGE_TEXTS)
# Null only while the result is pending, and never null once it is finished.
NULL_WHILE_PENDING = ("flag", "display", "lab_out_of_range")


def _held_row_problems(where: str, got: dict[str, Any]) -> list[str]:
    """A held row says which test it is and when it was drawn, and nothing about its value."""
    problems = [] if got.get("held") is True else [f"{where}: held is {got.get('held', 'missing')!r}; the answer key holds this result for a clinician"]
    return problems + [f"{where}: {name} is {got[name]!r} on a held result; it must be null" for name in HELD_ROW_NULLS if got.get(name) is not None]


def _result_row_problems(where: str, got: dict[str, Any], feed: dict[str, Any], held: bool) -> list[str]:
    problems = [f"{where}: field {name!r} has no source in RESULT_FIELD_SOURCES" for name in sorted(set(got) - set(RESULT_FIELD_SOURCES))]
    problems += [f"{where}: field {name!r} missing from the response" for name in sorted(set(RESULT_FIELD_SOURCES) - set(got))]
    if held:
        return problems + _held_row_problems(where, got)
    for name, source in RESULT_FIELD_SOURCES.items():
        kind, _, key = source.partition(":")
        if kind != "feed" or name not in got:
            continue
        if got[name] != feed.get(key):
            problems.append(f"{where}: {name} {got[name]!r}, the lab feed's {key} is {feed.get(key)!r}")
    pending = feed.get("testResult") is None
    for name in NULL_WHILE_PENDING:
        if name not in got:
            continue
        if pending and got[name] is not None:
            problems.append(f"{where}: {name} is {got[name]!r} on a pending result; it must be null")
        elif not pending and got[name] is None:
            problems.append(f"{where}: {name} is null on a finished result")
    if got.get("held", "missing") is not False:
        problems.append(f"{where}: held is {got.get('held', 'missing')!r}; the answer key shows this result at once")
    return problems + _unjudged_reason_problems(where, got, feed)


def _unjudged_reason_problems(where: str, got: dict[str, Any], feed: dict[str, Any]) -> list[str]:
    """unjudged_reason is set exactly when the flag is no_range or indeterminate, and it is
    "no_range" exactly when the feed carries no range text for the result, or range text that
    only says there is none ("None given", "N/A"; NO_RANGE_TEXTS above).

    The page and the AI summary pick the sentence for the lab's call from this field. A row that
    said "no_range" beside a printed range, or anything else beside a missing one, would put a
    false sentence in front of the member. Which of the other two reasons applies is not graded
    here: tests/api/test_flag_rule_cases.py states it case by case.
    """
    if "unjudged_reason" not in got or "flag" not in got:
        return []
    reason, flag = got["unjudged_reason"], got["flag"]
    if flag not in UNJUDGED_FLAGS:
        return [] if reason is None else [f"{where}: unjudged_reason is {reason!r} on a result flagged {flag!r}; it must be null"]
    if reason not in UNJUDGED_REASONS:
        return [f"{where}: unjudged_reason is {reason!r} on a result flagged {flag!r}"]
    if (reason == "no_range") != no_range_sent(feed.get("questReferenceRange")):
        return [f"{where}: unjudged_reason is {reason!r}, the lab feed's questReferenceRange is {feed.get('questReferenceRange')!r}"]
    return []


def results_match_answer_key(client: TestClient, record: MemberRecord) -> list[str]:
    """Every result the API returns must match its source: shown fields against the answer key,
    pass-through fields against the lab feed, and null fields only while pending.

    Grading the flag alone let a dropped ">" (">300" shown as "300"), a "<=" shown as "<"
    and a missing unit filled in as "mg/dL" through, because the flag stayed right.
    """
    resp = _get(client, record, "/results")
    if resp.status_code != 200:
        return [f"results returned {resp.status_code}"]
    by_id = {r["id"]: r for r in resp.json()}
    problems = [f"hidden result {rid} is in the response" for rid in sorted(record.hidden_result_ids & set(by_id))]
    for exp in member_visible(record):
        got = by_id.get(exp.result_id)
        where = f"{exp.biomarker}/{exp.scenario} {exp.result_id}"
        if got is None:
            problems.append(f"{where}: missing from response")
            continue
        problems += _result_row_problems(where, got, record.result(exp.result_id), exp.held)
        if exp.held:
            continue
        if got.get("flag") != exp.expected:
            problems.append(f"{where}: flag {got.get('flag')} != expected {exp.expected} (shown {got.get('display')!r})")
        if got.get("display") != exp.display:
            problems.append(f"{where}: shown {got.get('display')!r}, the result is {exp.display!r}")
        if got.get("unit") != exp.unit:
            problems.append(f"{where}: unit {got.get('unit')!r}, the result's unit is {exp.unit!r}")
        if got.get("reference_range") != exp.reference_range:
            problems.append(f"{where}: range {got.get('reference_range')!r}, the lab's range is {exp.reference_range!r}")
    return problems


def flags_agree_with_lab_call(client: TestClient, record: MemberRecord) -> list[str]:
    """The app's flag must agree with the lab's own call, testResultOutOfRange.

    The lab's call is read from the feed the generator produced, not from the response.
    The lab flags only what it can judge, so an unjudged result (no range, or a censored
    value that straddles a bound) must carry a lab call of false.

    One state is accepted since a review on 2026-12-07: the flag is indeterminate or no_range,
    the lab's call is true and the row passes that call on in lab_out_of_range. The app could
    not read or place the result, or the lab sent no range, and calling it above or below
    would be a guess. What this check protects is that the member is not told less than the
    lab said, and the page and the AI summary word the lab's call from that field for exactly
    these two flags. A row that drops the call still fails, and so does every other flag that
    disagrees with the lab.
    """
    resp = _get(client, record, "/results")
    if resp.status_code != 200:
        return [f"results returned {resp.status_code}"]
    problems = []
    for got in resp.json():
        if got["flag"] is None:
            continue
        try:
            lab = record.result(got["id"])["testResultOutOfRange"]
        except KeyError:
            problems.append(f"{got['name']}: result {got['id']} is not in the member's feed")
            continue
        if got["flag"] in ("indeterminate", "no_range") and lab is True and got.get("lab_out_of_range") is True:
            continue
        app_says_out = got["flag"] in ABNORMAL
        if app_says_out != lab:
            problems.append(f"{got['name']} {got['display']!r}: app flag {got['flag']} but the lab's out-of-range call is {lab}")
    return problems


def _not_reviewed_as_read(record: MemberRecord) -> list[str]:
    """The requisitions the member reads as not reviewed: stored so, or with a result the answer key holds for a clinician."""
    held = {e.result_id for e in record.expectations if e.held}
    holding = {req["id"] for req in record.payload for visit in req["visits"] for row in visit["biomarkerResults"] if row["id"] in held}
    return [r.id for r in record.requisitions if r.state is not RequisitionState.REVIEWED or r.id in holding]


def plan_consistent_with_requisitions(client: TestClient, record: MemberRecord) -> list[str]:
    """The plan must always explain itself and must agree with the requisition review state."""
    plan = _get(client, record, "/action-plan")
    if plan.status_code != 200 or not plan.content:
        return [f"action-plan returned {plan.status_code} with no body; the client cannot tell why there is no plan"]
    body = plan.json()
    pending = _not_reviewed_as_read(record)
    problems = []
    if record.requisitions and not pending and body["status"] in AWAITING:
        problems.append(f"plan says {body['status']} but every requisition is reviewed")
    if pending and body["status"] in {"ready", "blocked"}:
        problems.append(f"plan says {body['status']} while requisition(s) {', '.join(pending)} await results or review")
    if body["status"] == "blocked" and not body.get("reason"):
        problems.append("plan is blocked but gives no reason")
    return problems


def _seven_day_average(series: Any) -> tuple[date, float] | None:
    """(last reading date, average of the readings in the 7 days ending there), from the generator's own points."""
    readings = [(d, v) for d, v in series.points if v is not None]
    if not readings:
        return None
    last = max(d for d, _ in readings)
    window = [v for d, v in readings if last - timedelta(days=6) <= d <= last]
    return last, sum(window) / len(window)


def wearable_summaries_not_blank(client: TestClient, record: MemberRecord) -> list[str]:
    """A metric with readings must show its 7-day average and say how old its newest reading is, as the series says."""
    problems = []
    for metric, series in record.wearables.items():
        body = _get(client, record, f"/wearables/{metric}").json()
        expected = _seven_day_average(series)
        if expected is None:
            continue
        last, average = expected
        want = f"{average:.0f}" if metric == "steps" else f"{average:.1f}"
        readings = sum(v is not None for _, v in series.points)
        if not body["display_value"]:
            problems.append(f"{metric}: {readings} readings but display_value is empty")
        elif body["display_value"] != want:
            problems.append(f"{metric}: display_value {body['display_value']!r}, the 7-day average is {want!r}")
        if body["days_since_last_reading"] is None:
            problems.append(f"{metric}: has readings but no days_since_last_reading")
        elif body["days_since_last_reading"] != (AS_OF - last).days:
            problems.append(f"{metric}: days_since_last_reading {body['days_since_last_reading']}, the series is {(AS_OF - last).days} days old")
    return problems


# The unit each wearable metric must report, declared here as a second source so a
# swap in the app (resting heart rate shown in "ms") is caught without reading the
# app's own value. Before this, no API check asserted the unit at all.
EXPECTED_WEARABLE_UNITS = {"hrv_sdnn": "ms", "resting_hr": "bpm", "steps": "steps"}


def wearable_units_match(client: TestClient, record: MemberRecord) -> list[str]:
    """Every wearable metric reports its own unit, whatever its readings say."""
    problems = []
    for metric in record.wearables:
        body = _get(client, record, f"/wearables/{metric}").json()
        want = EXPECTED_WEARABLE_UNITS.get(metric)
        if want is None:
            problems.append(f"{metric}: no expected unit on record; add it to EXPECTED_WEARABLE_UNITS")
        elif body["unit"] != want:
            problems.append(f"{metric}: unit {body['unit']!r}, should be {want!r}")
    return problems


def next_weekday(after: date) -> date:
    day = after + timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


def _booking_day(client: TestClient) -> date:
    return next_weekday(now_of(client).date())


def slot_labels_match_lab_time(client: TestClient, record: MemberRecord) -> list[str]:
    """Every slot's label is its start time on the lab's wall clock, inside morning draw hours, on the 10-minute grid."""
    problems = []
    day = _booking_day(client)
    for source_lab in LABS:
        resp = _get(client, record, f"/slots?lab_id={source_lab.id}&date={day.isoformat()}")
        if resp.status_code != 200:
            problems.append(f"{source_lab.id}: slots returned {resp.status_code}")
            continue
        if resp.json()["timezone"] != source_lab.timezone:
            problems.append(f"{source_lab.id}: timezone {resp.json()['timezone']!r}, the lab is in {source_lab.timezone!r}")
        tz = ZoneInfo(source_lab.timezone)
        starts = []
        for slot in resp.json()["slots"]:
            start = datetime.fromisoformat(slot["start"])
            local = start.astimezone(tz)
            starts.append(start)
            want = local.strftime("%I:%M %p").lstrip("0")
            if slot["label"] != want:
                problems.append(f"{source_lab.id} {slot['start']}: label {slot['label']!r}, lab time is {want!r}")
            if start.utcoffset() != local.utcoffset():
                problems.append(f"{source_lab.id} {slot['start']}: offset is not the lab's")
            if not (7 <= local.hour < 11) or local.minute % 10 or local.date() != day:
                problems.append(f"{source_lab.id} {slot['start']}: outside 7-11 AM lab time or off the grid")
        if starts != sorted(set(starts)):
            problems.append(f"{source_lab.id}: slots are duplicated or out of order")
    return problems


def booking_never_double_books(client: TestClient, record: MemberRecord) -> list[str]:
    """A slot another patient takes after it was listed must be refused, and a good booking must be confirmed by the partner."""
    partner = partner_of(client)
    day = _booking_day(client)
    lab_id = "lab-lincoln"
    path = f"/slots?lab_id={lab_id}&date={day.isoformat()}"
    listed = _get(client, record, path).json()["slots"]
    if len(listed) < 2:
        return [f"{lab_id} {day}: only {len(listed)} open slots, cannot run the check"]
    taken, free = listed[0]["start"], listed[1]["start"]
    partner.take(lab_id, datetime.fromisoformat(taken))
    headers = {"X-Member-Id": record.id}
    problems = []
    resp = client.post(f"/members/{record.id}/appointments", json={"lab_id": lab_id, "start": taken}, headers=headers)
    if resp.status_code != 409:
        problems.append(f"slot taken after listing: booking returned {resp.status_code}, expected 409")
    if partner.holder_of(lab_id, datetime.fromisoformat(taken)) != "other-patient":
        problems.append("slot taken after listing: partner holder changed")
    resp = client.post(f"/members/{record.id}/appointments", json={"lab_id": lab_id, "start": free}, headers=headers)
    if resp.status_code != 201:
        return problems + [f"free slot: booking returned {resp.status_code}"]
    if resp.json()["confirmation"] is None:
        problems.append("free slot: booked without a partner confirmation")
    if partner.holder_of(lab_id, datetime.fromisoformat(free)) != record.id:
        problems.append("free slot: partner does not show this member as the holder")
    still_listed = {s["start"] for s in _get(client, record, path).json()["slots"]}
    if free in still_listed or taken in still_listed:
        problems.append("booked or taken slot is still offered")
    return problems


def booking_retry_is_idempotent(client: TestClient, record: MemberRecord) -> list[str]:
    """A booking whose partner response is lost, retried with the same Idempotency-Key, ends with
    one appointment the partner confirmed. A second retry returns that same appointment, and
    the key cannot be reused for another slot.
    """
    partner = partner_of(client)
    day = next_weekday(_booking_day(client))
    lab_id = "lab-omaha"
    listed = _get(client, record, f"/slots?lab_id={lab_id}&date={day.isoformat()}").json()["slots"]
    if len(listed) < 2:
        return [f"{lab_id} {day}: only {len(listed)} open slots, cannot run the check"]
    start, other = listed[0]["start"], listed[1]["start"]
    key = f"retry-{record.id[:8]}-{day:%Y%m%d}"
    headers = {"X-Member-Id": record.id, "Idempotency-Key": key}
    path = f"/members/{record.id}/appointments"
    partner.fail_next = "timeout_after_commit"
    lost = client.post(path, json={"lab_id": lab_id, "start": start}, headers=headers)
    if lost.status_code != 503:
        partner.fail_next = None  # the partner was never called; do not leave the failure armed for the next check
        return [f"lost partner response: booking returned {lost.status_code}, expected 503"]
    problems = []
    retry = client.post(path, json={"lab_id": lab_id, "start": start}, headers=headers)
    if retry.status_code != 201:
        return [f"retry with the same key after a lost response returned {retry.status_code}, expected 201"]
    if retry.json()["confirmation"] is None:
        problems.append("retry: booked without a partner confirmation")
    again = client.post(path, json={"lab_id": lab_id, "start": start}, headers=headers)
    if again.status_code != 201 or again.json().get("id") != retry.json()["id"]:
        problems.append(f"second retry returned {again.status_code} {again.json().get('id')!r}, expected the same appointment {retry.json()['id']!r}")
    held = [a for a in _get(client, record, "/appointments").json() if a["start"] == retry.json()["start"]]
    if len(held) != 1:
        problems.append(f"{len(held)} appointments at {start} after retries, expected 1")
    if partner.holder_of(lab_id, datetime.fromisoformat(start)) != record.id:
        problems.append("the partner does not show this member as the holder")
    reused = client.post(path, json={"lab_id": lab_id, "start": other}, headers=headers)
    if reused.status_code != 422:
        problems.append(f"the key reused for another slot returned {reused.status_code}, expected 422")
    if partner.holder_of(lab_id, datetime.fromisoformat(other)) is not None:
        problems.append("the reused key reserved a second slot")
    return problems


WEARABLE_UNITS = {"ms": "hrv_sdnn", "bpm": "resting_hr", "steps": "steps"}


@dataclass
class MemberFacts:
    """Numbers the member can see, grouped so a claim is compared with the right kind of fact."""

    by_unit: dict[str, list[float]]  # lab and wearable facts keyed by unit ("" for unitless)
    by_biomarker: dict[str, list[float]]  # every number shown for one biomarker name
    sync_days: list[float]  # days since each wearable last synced
    units_by_biomarker: dict[str, set[str]]  # lowercased units each biomarker is reported in
    result_counts: list[float]  # how many shown results are abnormal, unjudged or pending, and how many are held, from the answer key


def _member_facts(client: TestClient, record: MemberRecord) -> MemberFacts:
    """Numbers the member's data supports, taken from the generator's bundle and wearable series.

    A wearable claim is compared only with that metric's 7-day average, and a lab claim only
    with facts in its unit. One shared pool of every visible number let wrong values pass because
    some unrelated value happened to be equal.
    """
    by_unit: dict[str, list[float]] = {"": []}
    by_biomarker: dict[str, list[float]] = {}
    sync_days: list[float] = []
    units_by_biomarker: dict[str, set[str]] = {}
    shown_ids = {e.result_id for e in member_shown(record)}
    for result in (r for r in record.results if r["id"] in shown_ids):
        name = result["biomarkerName"]
        unit = (result.get("measurementUnits") or "").lower()
        if unit:
            units_by_biomarker.setdefault(name, set()).add(unit)
        own = [c.value for c in extract_numbers(name)]  # names like 25-Hydroxy
        by_unit[""] += own
        text = result.get("testResult")
        shown = [c.value for c in extract_numbers(text)] if text else []
        range_text = result.get("questReferenceRange")
        if range_text:
            shown += [c.value for c in extract_numbers(range_text)]
        by_unit.setdefault(unit, []).extend(shown)
        by_biomarker.setdefault(name, []).extend(own + shown)
    for unit, metric in WEARABLE_UNITS.items():
        series = record.wearables.get(metric)
        expected = _seven_day_average(series) if series is not None else None
        if expected is None:
            continue
        last, average = expected
        sync_days.append(float((AS_OF - last).days))
        by_unit[unit] = [average]
    shown_expectations = member_shown(record)
    counts = [
        float(sum(e.expected in ABNORMAL for e in shown_expectations)),
        float(sum(e.expected in ("no_range", "indeterminate") for e in shown_expectations)),
        float(sum(e.expected is None for e in shown_expectations)),
        float(sum(e.held for e in member_visible(record))),
    ]
    return MemberFacts(by_unit, by_biomarker, sync_days, units_by_biomarker, counts)


_SENTENCE = re.compile(r"[^.]+(?:\.(?=\d)[^.]*)*\.?")  # sentences, without splitting 29.58
_DAYS_AFTER = re.compile(r"\s*(?:days?|weeks?)\b", re.IGNORECASE)
_RESULTS_AFTER = re.compile(r"\s+(?:finished\s+|of\s+your\s+)?results?\b", re.IGNORECASE)
_ABOVE_WORDS = re.compile(r"\b(?:above|high|higher|elevated)\b", re.IGNORECASE)
_BELOW_WORDS = re.compile(r"\b(?:below|low|lower)\b", re.IGNORECASE)
_ALL_WITHIN = re.compile(r"\ball\b[^.]*\bwithin\b", re.IGNORECASE)

def member_visible(record: MemberRecord) -> list[Expectation]:
    """Answer-key rows for results the member may see, from the record's hidden set (the
    results record's visible: false), not from the app's filter, so a filter bug in the app
    cannot move the expectation with it. A held result is listed: the member sees its placeholder."""
    return [e for e in record.expectations if e.result_id not in record.hidden_result_ids]


def member_shown(record: MemberRecord) -> list[Expectation]:
    """The answer-key rows whose value the member may see: visible and not held for a clinician."""
    return [e for e in member_visible(record) if not e.held]


ABNORMAL = {"above", "below", "qualitative_mismatch"}
SETTLED = {"in_range", "qualitative_match"}


def _names_in(sentence: str, names: list[str]) -> list[str]:
    """Biomarker names a sentence contains, dropping a name found only inside a longer one ("ALT")."""
    named = [n for n in names if n in sentence]
    return [n for n in named if not any(n != o and n in o for o in named)]


def _states(sentence: str, display: str, ranges: set[str]) -> bool:
    """True when the sentence shows this result text whole, outside any quoted reference range.

    "20" is not inside "190", "<20" or the range text "< 20", so a sentence about the censored
    result "<20" cannot stand in for the abnormal result "20".
    """
    for text in sorted(ranges, key=len, reverse=True):
        sentence = sentence.replace(text, " ")
    return re.search(rf"(?<![\d.<>=]){re.escape(display)}(?!\.?\d)", sentence) is not None


def ai_findings_match_answer_key(client: TestClient, record: MemberRecord) -> list[str]:
    """What the AI summary says about each result must agree with the generator's answer key.

    - Every abnormal result the member can see is named, with its shown value and the right direction.
    - A sentence that calls one biomarker above or below range must be about one of its abnormal results.
    - "All ... within range" is only allowed when every finished result the member sees is in range.

    The expected set comes from the bundle and the answer key, never from the app's summary input,
    so a result the app drops or leaks is caught.
    """
    resp = _get(client, record, "/ai-summary")
    if resp.status_code != 200:
        return [f"ai-summary returned {resp.status_code}"]
    sentences = _SENTENCE.findall(resp.json()["summary"])
    name_of = {r["id"]: r["biomarkerName"] for r in record.results}
    names = sorted(set(name_of.values()), key=len, reverse=True)
    visible = member_shown(record)
    abnormal = [e for e in visible if e.expected in ABNORMAL]
    ranges = {e.reference_range for e in record.expectations if e.reference_range}
    problems = []
    for exp in abnormal:
        name, shown = name_of[exp.result_id], exp.display or ""
        about = [s for s in sentences if _names_in(s, names) == [name] and _states(s, shown, ranges)]
        if not about:
            problems.append(f"{name} {shown} is {exp.expected} but the summary does not name it with its value")
            continue
        right, wrong = (_ABOVE_WORDS, _BELOW_WORDS) if exp.expected == "above" else (_BELOW_WORDS, _ABOVE_WORDS)
        if exp.expected != "qualitative_mismatch" and not any(right.search(s) and not wrong.search(s) for s in about):
            problems.append(f"{name} {shown} is {exp.expected} but the summary says {about[0].strip()[:60]!r}")
    for sentence in sentences:
        named = _names_in(sentence, names)
        direction = "above" if _ABOVE_WORDS.search(sentence) else "below" if _BELOW_WORDS.search(sentence) else None
        if len(named) != 1 or direction is None:
            continue
        backed = [e for e in abnormal if name_of[e.result_id] == named[0] and e.expected == direction and _states(sentence, e.display or "", ranges)]
        if not backed:
            problems.append(f"{sentence.strip()[:60]!r} calls {named[0]} {direction} range; no shown {named[0]} result is")
    unsettled = [e for e in visible if e.expected is not None and e.expected not in SETTLED]
    for sentence in sentences:
        if _ALL_WITHIN.search(sentence) and unsettled:
            problems.append(f"{sentence.strip()[:60]!r} but {len(unsettled)} finished result(s) are out of range or cannot be judged")
    return problems


def ai_numbers_match_source(client: TestClient, record: MemberRecord) -> list[str]:
    """Every number in the AI summary must be one the member's own data shows, of the right kind.

    - A sentence that names one biomarker may only state that biomarker's numbers, in a unit it is reported in.
    - A number of days must match how long ago a device synced.
    - Otherwise a number must match a fact in its unit, or any fact when it has no unit.
    """
    resp = _get(client, record, "/ai-summary")
    if resp.status_code != 200:
        return [f"ai-summary returned {resp.status_code}"]
    facts = _member_facts(client, record)
    everything = [v for vs in facts.by_unit.values() for v in vs]
    names = sorted(facts.by_biomarker, key=len, reverse=True)
    problems = []
    for sentence in _SENTENCE.findall(resp.json()["summary"]):
        named = _names_in(sentence, names)
        for claim in extract_numbers(sentence):
            unit = (claim.unit or "").lower()
            if _DAYS_AFTER.match(sentence, claim.end):
                pool, kind = facts.sync_days, "days since sync"
            elif not unit and _RESULTS_AFTER.match(sentence, claim.end):
                pool, kind = facts.result_counts, "count of abnormal, unjudged or pending results"
            elif len(named) == 1:
                pool, kind = facts.by_biomarker[named[0]], named[0]
                # The value alone used to be enough, so "ALT is above range at 29.58 mg/dL" passed.
                if unit and unit not in facts.units_by_biomarker.get(named[0], set()):
                    reported = ", ".join(sorted(facts.units_by_biomarker.get(named[0], set()))) or "no unit"
                    problems.append(f"{claim.value:g} {claim.unit} in {sentence.strip()[:60]!r}: {named[0]} is reported in {reported}")
            elif unit:
                pool, kind = facts.by_unit.get(unit, []), f"facts in {claim.unit}"
            else:
                pool, kind = everything, "any fact"
            if not any(round(v, claim.decimals) == claim.value for v in pool):
                label = f"{claim.value:g}{' ' + claim.unit if claim.unit else ''}"
                problems.append(f"{label} in {sentence.strip()[:60]!r} matches no {kind} the member's data shows")
    return problems


def ai_window_is_anchored(client: TestClient, record: MemberRecord) -> list[str]:
    """A "last 7 days" HRV statement must say when the data ends if the device stopped syncing."""
    summary = _get(client, record, "/ai-summary").json()["summary"]
    series = record.wearables.get("hrv_sdnn")
    if series is None or series.last_reading is None:
        return []
    return [f"{f.rule}: {f.message}" for f in check_window_freshness(summary, list(series.points), AS_OF)]


def ingestion_keeps_newest_version(client: TestClient, record: MemberRecord) -> list[str]:
    """A redelivered message changes nothing, an older version delivered late never overwrites a
    newer one, the replaced version is kept in history, and a poison message is dead-lettered.

    The check ends by restoring the result's answer-key text as the newest version, so on a
    correct app the member's results read the same afterwards as before.
    """
    exp = next((e for e in member_shown(record) if e.display and not e.pending), None)
    if exp is None:
        return []
    token = {"X-Feed-Token": feed_token_of(client), "Content-Type": "application/json"}
    feed = record.result(exp.result_id)
    requisition = next(str(q["id"]) for q in record.payload for v in q.get("visits") or [] for r in v.get("biomarkerResults") or [] if r["id"] == exp.result_id)
    history_path = f"/results/{exp.result_id}/history"
    resp = _get(client, record, history_path)
    if resp.status_code != 200:
        return [f"history returned {resp.status_code}"]
    base = resp.json()["current"]["version"]
    original = {"testResult": exp.display, "measurementUnits": exp.unit, "questReferenceRange": exp.reference_range,
                "testResultOutOfRange": exp.expected in ABNORMAL}
    tag = f"{exp.result_id[:8]}-{base}"

    def send(mid: str, version: int, **changes: Any) -> str:
        body = message(record.id, requisition, feed, message_id=f"{tag}-{mid}", version=version, **changes)
        got = client.post("/feed/lab-results", content=body, headers=token)
        return got.json().get("outcome", f"HTTP {got.status_code}") if got.status_code == 202 else f"HTTP {got.status_code}"

    def shown() -> Any:
        rows = _get(client, record, "/results").json()
        return next((r["display"] for r in rows if r["id"] == exp.result_id), "missing")

    problems = []
    steps: list[tuple[str, str, int, dict[str, Any], str, Any]] = [
        ("first correction", "a", base + 1, {"testResult": "111.5", "testResultOutOfRange": False}, "applied", "111.5"),
        ("same message again", "a", base + 1, {"testResult": "111.5", "testResultOutOfRange": False}, "duplicate", "111.5"),
        ("newest version", "c", base + 3, original, "applied", exp.display),
        ("older version delivered late", "b", base + 2, {"testResult": "222.5", "testResultOutOfRange": False}, "stale", exp.display),
    ]
    for label, mid, version, changes, want_outcome, want_shown in steps:
        outcome = send(mid, version, **changes)
        if outcome != want_outcome:
            problems.append(f"{exp.biomarker}: {label}: outcome {outcome}, expected {want_outcome}")
        if shown() != want_shown:
            problems.append(f"{exp.biomarker}: after {label}, shows {shown()!r}; the newest version says {want_shown!r}")
    earlier = _get(client, record, history_path).json().get("earlier", [])
    if not earlier or (earlier[-1]["version"], earlier[-1]["display"]) != (base + 1, "111.5"):
        problems.append(f"{exp.biomarker}: history does not keep the replaced version {base + 1}")
    letters = client.get("/feed/dead-letters", headers=token)
    before = len(letters.json()) if letters.status_code == 200 else 0
    poisoned = client.post("/feed/lab-results", content=b"{not json", headers=token)
    after = client.get("/feed/dead-letters", headers=token).json()
    if poisoned.status_code != 202 or poisoned.json().get("outcome") != "dead_lettered" or len(after) != before + 1:
        problems.append("a message that is not JSON was not dead-lettered")
    return problems


ALL_CHECKS = {
    "results_match_answer_key": results_match_answer_key,
    "plan_consistent_with_requisitions": plan_consistent_with_requisitions,
    "wearable_summaries_not_blank": wearable_summaries_not_blank,
    "wearable_units_match": wearable_units_match,
    "slot_labels_match_lab_time": slot_labels_match_lab_time,
    "booking_never_double_books": booking_never_double_books,
    "booking_retry_is_idempotent": booking_retry_is_idempotent,
    "ai_numbers_match_source": ai_numbers_match_source,
    "ai_window_is_anchored": ai_window_is_anchored,
    "ai_findings_match_answer_key": ai_findings_match_answer_key,
    "flags_agree_with_lab_call": flags_agree_with_lab_call,
    # Last: it writes to the feed. On a correct app it leaves the results as it found them.
    "ingestion_keeps_newest_version": ingestion_keeps_newest_version,
}
