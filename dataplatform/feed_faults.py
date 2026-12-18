"""Faults that arrive in the data. The pipeline's code is right and what a lab, an integration or a client sent is not.

Each fault edits the bronze records of an otherwise clean feed in place and leaves the answer key
alone. `dataplatform.feed.build_feed` applies the ones it is asked for. A lab feed has no answer
key, so tests/dataplatform/test_feed_faults.py requires each fault to turn named generated checks
red with the oracle switched off.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable

from dataplatform.lab_catalog import ASSAYS, SECOND_LAB
from dataplatform.result_text import is_number
from dataplatform.stamps import STAMP

Record = dict[str, Any]
Bronze = dict[str, list[Record]]


@dataclass(frozen=True)
class FeedFault:
    what: str
    plant: Callable[[Bronze], None]


def _later(stamp: str, **by: float) -> str:
    return (datetime.strptime(stamp, STAMP) + timedelta(**by)).strftime(STAMP)


def _of(results: list[Record], biomarker: str) -> list[Record]:
    return [r for r in results if r["biomarker_code"] == ASSAYS[biomarker].code]


def _sole_finals(results: list[Record], biomarker: str) -> list[Record]:
    """The deliveries of `biomarker` that are their result's only message: a final with a plain number in the catalogue unit."""
    deliveries: dict[str, list[Record]] = defaultdict(list)
    for r in results:
        deliveries[r["result_id"]].append(r)
    return [
        r for r in _of(results, biomarker)
        if len(deliveries[r["result_id"]]) == 1 and r["result_status"] == "final" and is_number(r["result_text"]) and r["unit"] == ASSAYS[biomarker].unit
    ]


def _resent(row: Record, suffix: str, hours_later: float = 2, **changes: Any) -> Record:
    """A second message about the same result, under its own message id, arriving later."""
    return {**row, "message_id": f"{row['message_id']}-{suffix}", "ingested_at": _later(row["ingested_at"], hours=hours_later), **changes}


def _final_resent_with_another_unit(b: Bronze) -> None:
    b["bronze_results"] += [_resent(r, "resend", unit="mg/L") for r in _sole_finals(b["bronze_results"], "creatinine")[:5]]


def _two_corrections_claim_one_version(b: Bronze) -> None:
    for r in _sole_finals(b["bronze_results"], "glucose")[:3]:
        for suffix, text, flagged, hours in (("c0", "140", True, 24), ("c1", "71", False, 25)):
            b["bronze_results"].append(_resent(r, suffix, 1, result_version=2, result_status="corrected", result_text=text, lab_out_of_range=flagged,
                                               lab_reported_at=_later(r["lab_reported_at"], hours=hours)))


def _order_reopened_with_results(b: Bronze) -> None:
    for requisition in b["bronze_requisitions"][:2]:
        requisition["status"] = "PENDING"


def _draw_time_a_day_early(b: Bronze) -> None:
    for r in b["bronze_results"]:
        if r["source"] == SECOND_LAB or r["biomarker_code"] == ASSAYS["tsh"].code:
            r["drawn_at"] = _later(r["drawn_at"], days=-1)


def _range_of_the_other_sex(b: Bronze) -> None:
    for r in _of(b["bronze_results"], "alt"):
        r["reference_range"] = "9 - 46"


def _ldl_under_the_hdl_code(b: Bronze) -> None:
    for r in _of(b["bronze_results"], "ldl_c"):
        r["biomarker_code"] = ASSAYS["hdl_c"].code


def _order_duplicated_under_another_member(b: Bronze) -> None:
    b["bronze_requisitions"].append({**b["bronze_requisitions"][0], "member_id": b["bronze_members"][3]["member_id"]})


def _member_updated_beside_its_old_row(b: Bronze) -> None:
    member = b["bronze_members"][3]
    b["bronze_members"].append({**member, "email": f"updated.{member['email']}"})


def _catalog_range_for_all_beside_one_per_sex(b: Bronze) -> None:
    female = next(d for d in b["bronze_biomarker_details"] if d["sex"] == "Female")
    b["bronze_biomarker_details"].append({**female, "detail_id": "00000000-0000-4000-8000-00000000d001", "sex": "All"})


def _censored_bounds_times_ten(b: Bronze) -> None:
    for r in b["bronze_results"]:
        if m := re.fullmatch(r"([<>]=?)([0-9.]+)", r["result_text"] or ""):
            r["result_text"] = f"{m[1]}{float(m[2]) * 10:g}"


def _positive_read_as_negative(b: Bronze) -> None:
    for r in b["bronze_results"]:
        if r["result_text"] == "POSITIVE":
            r["result_text"] = "NEGATIVE"


def _negative_in_another_case(b: Bronze) -> None:
    for r in b["bronze_results"]:
        if r["result_text"] == "NEGATIVE":
            r["result_text"] = "Negative"


def _vitamin_d_lost_for_half_the_members(b: Bronze) -> None:
    unlucky = sorted({r["member_id"] for r in b["bronze_results"]})[::2]
    lost = ASSAYS["vitamin_d"].code
    b["bronze_results"] = [r for r in b["bronze_results"] if not (r["biomarker_code"] == lost and r["member_id"] in unlucky)]


def _decimal_read_through_a_float(b: Bronze) -> None:
    with_decimals = [r for r in b["bronze_results"] if is_number(r["result_text"]) and "." in r["result_text"]]
    unlucky = {r["message_id"] for r in with_decimals[11::12]}
    for r in with_decimals:
        if r["message_id"] in unlucky:  # every copy of a message reads the same
            r["result_text"] = repr(float(r["result_text"]) + 1e-13)


def _ios_clock_an_hour_ahead(b: Bronze) -> None:
    for e in b["bronze_events"]:
        if '"surface": "ios"' in e["properties"]:
            e["occurred_at"] = _later(e["occurred_at"], hours=1)


def _event_id_reused_for_another_event(b: Bronze) -> None:
    """A client that numbers events per session gives a booking start the id of the member's first result view."""
    first = b["bronze_events"][0]
    started = next(e for e in b["bronze_events"] if e["event"] == "booking_started" and e["member_key"] == first["member_key"])
    started["event_id"] = first["event_id"]


def _booking_completed_by_a_member_who_never_started(b: Bronze) -> None:
    """A client sends three booking completions, under new event ids a minute apart, for a member who never started a booking."""
    events = b["bronze_events"]
    started = {e["member_key"] for e in events if e["event"] == "booking_started"}
    member_key = next(e["member_key"] for e in events if e["member_key"] not in started)
    last = max(e["occurred_at"] for e in events if e["member_key"] == member_key)
    completed = next(e for e in events if e["event"] == "booking_completed")
    for n in range(1, 4):
        at = _later(last, minutes=n)
        events.append({**completed, "event_id": f"ev-completed-{n}", "member_key": member_key, "occurred_at": at, "received_at": _later(at, seconds=3)})


def _last_members_events_filed_under_the_first(b: Bronze) -> list[Record]:
    """The last member's events, moved under the first member's key."""
    keys = list(dict.fromkeys(e["member_key"] for e in b["bronze_events"]))
    moved = [e for e in b["bronze_events"] if e["member_key"] == keys[-1]]
    for e in moved:
        e["member_key"] = keys[0]
    return moved


def _events_filed_under_another_member(b: Bronze) -> None:
    """A shared device whose session was not reset files the last member's events under the first member's key."""
    _last_members_events_filed_under_the_first(b)


def _views_name_results_the_platform_never_received(b: Bronze) -> None:
    """The last member's events filed under the first member's key, each view naming a result id from another environment, so none joins a result whose member could be compared."""
    views = [e for e in _last_members_events_filed_under_the_first(b) if e["event"] == "result_viewed"]
    for n, e in enumerate(views, start=1):
        properties = json.loads(e["properties"])
        properties["result_id"] = f"00000000-0000-4000-8000-{n:012d}"
        e["properties"] = json.dumps(properties)


def _finals_stamped_three_days_late(b: Bronze) -> None:
    for r in b["bronze_results"]:
        if r["result_status"] == "final":
            r["lab_reported_at"] = _later(r["lab_reported_at"], days=3)


def _correction_numbered_below_its_final(b: Bronze) -> None:
    b["bronze_results"] += [
        _resent(r, "corr", 1, result_version=0, result_status="corrected", result_text="9.9", lab_out_of_range=True, lab_reported_at=_later(r["lab_reported_at"], hours=30))
        for r in _sole_finals(b["bronze_results"], "tsh")[:5]
    ]


def _message_id_replayed_with_another_body(b: Bronze) -> None:
    b["bronze_results"] += [
        {**r, "result_text": "999", "lab_out_of_range": True, "ingested_at": _later(r["ingested_at"], minutes=-30)}
        for r in _sole_finals(b["bronze_results"], "ferritin")[:5]
    ]


def _crp_labelled_mg_dl(b: Bronze) -> None:
    for r in _sole_finals(b["bronze_results"], "hs_crp")[:6]:
        r["unit"] = "mg/dL"


def _flags_swapped_pairwise(b: Bronze) -> None:
    glucose = _sole_finals(b["bronze_results"], "glucose")
    for r in [r for r in glucose if r["lab_out_of_range"]][:4] + [r for r in glucose if not r["lab_out_of_range"]][:4]:
        r["lab_out_of_range"] = not r["lab_out_of_range"]


def _glucose_ten_times_too_large(b: Bronze) -> None:
    first = _sole_finals(b["bronze_results"], "glucose")[0]
    first["result_text"] = f"{float(first['result_text']) * 10:g}"


def _drawn_after_reported(b: Bronze) -> None:
    for r in _sole_finals(b["bronze_results"], "alt")[:20]:
        r["drawn_at"] = _later(r["lab_reported_at"], days=2)


def _sex_swapped_on_two_members(b: Bronze) -> None:
    for m in b["bronze_members"][:2]:
        m["sex"] = "male" if m["sex"] == "female" else "female"


def _result_filed_under_the_members_other_order(b: Bronze) -> None:
    orders: dict[str, list[str]] = defaultdict(list)
    for requisition in b["bronze_requisitions"]:
        orders[requisition["member_id"]].append(requisition["requisition_id"])
    moved = next(r for r in b["bronze_results"] if len(orders[r["member_id"]]) > 1)
    moved["requisition_id"] = next(o for o in orders[moved["member_id"]] if o != moved["requisition_id"])


def _flag_dropped_on_finished_results(b: Bronze) -> None:
    for r in _sole_finals(b["bronze_results"], "apob")[:12]:
        r["lab_out_of_range"] = None


def _range_text_cut_short(b: Bronze) -> None:
    for r in _of(b["bronze_results"], "hdl_c"):
        r["reference_range"] = r["reference_range"][:6]


def _partial_carries_a_value(b: Bronze) -> None:
    for r in [r for r in b["bronze_results"] if r["result_status"] == "partial"][:8]:
        r.update(result_text="4.2", lab_out_of_range=False)


def _mg_dl_labelled_mmol(b: Bronze) -> None:
    for r in _sole_finals(b["bronze_results"], "glucose")[:6]:
        r["unit"] = "mmol/L"


def _name_of_another_biomarker(b: Bronze) -> None:
    for r in _of(b["bronze_results"], "ferritin"):
        r["biomarker_name"] = ASSAYS["ldl_c"].name


def _observation_sent_twice_under_two_result_ids(b: Bronze) -> None:
    first = _sole_finals(b["bronze_results"], "triglycerides")[0]
    b["bronze_results"].append({**first, "message_id": f"{first['message_id']}-twin", "result_id": "00000000-0000-4000-8000-0000000000aa", "observation_sub_id": "2"})


def _catalog_factor_a_tenth(b: Bronze) -> None:
    glucose = next(a for a in b["bronze_biomarkers"] if a["biomarker"] == "glucose")
    glucose["si_factor"] = 1.8


def _lab_clock_weeks_fast(b: Bronze) -> None:
    for r in b["bronze_results"]:
        if r["result_status"] == "corrected":
            r["lab_reported_at"] = _later(r["lab_reported_at"], days=40)


def _correction_sent_as_a_final(b: Bronze) -> None:
    b["bronze_results"] += [
        _resent(r, "again", 1, result_version=2, result_text="1.31", lab_out_of_range=True, lab_reported_at=_later(r["lab_reported_at"], hours=20))
        for r in _sole_finals(b["bronze_results"], "creatinine")[:4]
    ]


FEED_FAULTS: dict[str, FeedFault] = {
    "final_resent_with_another_unit": FeedFault("The lab resends five creatinine finals under new message ids with the unit changed to mg/L.", _final_resent_with_another_unit),
    "two_corrections_claim_one_version": FeedFault("Three glucose results each get two corrections an hour apart, and the integration numbers both 2.", _two_corrections_claim_one_version),
    "order_reopened_with_results": FeedFault("Two orders go back to PENDING while their results stay final.", _order_reopened_with_results),
    "draw_time_a_day_early": FeedFault("One lab's draw times lose a day, as when a time zone is applied twice.", _draw_time_a_day_early),
    "range_of_the_other_sex": FeedFault("Every ALT result carries the male reference range, whatever the member's sex.", _range_of_the_other_sex),
    "ldl_under_the_hdl_code": FeedFault("Every LDL result arrives under the HDL code.", _ldl_under_the_hdl_code),
    "order_duplicated_under_another_member": FeedFault("One order is delivered a second time under another member.", _order_duplicated_under_another_member),
    "member_updated_beside_its_old_row": FeedFault(
        "Change data capture delivers one member's new email address as a second row beside the old one.", _member_updated_beside_its_old_row,
    ),
    "catalog_range_for_all_beside_one_per_sex": FeedFault(
        "The catalogue adds a range for every member beside one biomarker's female range.", _catalog_range_for_all_beside_one_per_sex,
    ),
    "censored_bounds_times_ten": FeedFault("Every censored bound moves a decimal place: <0.2 reads <2 and >300 reads >3000.", _censored_bounds_times_ten),
    "positive_read_as_negative": FeedFault("Every POSITIVE reads NEGATIVE; the lab's flag is unchanged.", _positive_read_as_negative),
    "negative_in_another_case": FeedFault("NEGATIVE arrives as Negative.", _negative_in_another_case),
    "vitamin_d_lost_for_half_the_members": FeedFault("Every other member's vitamin D results never arrive.", _vitamin_d_lost_for_half_the_members),
    "decimal_read_through_a_float": FeedFault("One decimal value in twelve picks up a float's tail: 0.8 reads 0.8000000000001.", _decimal_read_through_a_float),
    "ios_clock_an_hour_ahead": FeedFault("The iOS client's clock runs an hour ahead of the collector's.", _ios_clock_an_hour_ahead),
    "finals_stamped_three_days_late": FeedFault("The lab stamps every final three days after it issued it, so some finals are dated after their own corrections.", _finals_stamped_three_days_late),
    "correction_numbered_below_its_final": FeedFault("Five TSH corrections, issued 30 hours after their finals, are numbered 0 by the integration.", _correction_numbered_below_its_final),
    "message_id_replayed_with_another_body": FeedFault("Five ferritin messages are replayed under their own message ids with the value 999, and the replay arrives first.", _message_id_replayed_with_another_body),
    "crp_labelled_mg_dl": FeedFault("Six hs-CRP results in mg/L are labelled mg/dL.", _crp_labelled_mg_dl),
    "flags_swapped_pairwise": FeedFault("Four flagged glucose results lose the lab's flag and four unflagged ones gain it, so the share of flags is unchanged.", _flags_swapped_pairwise),
    "glucose_ten_times_too_large": FeedFault("One glucose value loses its decimal point and reads ten times too large.", _glucose_ten_times_too_large),
    "drawn_after_reported": FeedFault("Twenty ALT results are drawn two days after the lab reported them.", _drawn_after_reported),
    "sex_swapped_on_two_members": FeedFault("Two members arrive with the other sex.", _sex_swapped_on_two_members),
    "result_filed_under_the_members_other_order": FeedFault("One result of a member with several draws is filed under another of their orders.", _result_filed_under_the_members_other_order),
    "flag_dropped_on_finished_results": FeedFault("Twelve finished ApoB results arrive with no out-of-range flag.", _flag_dropped_on_finished_results),
    "range_text_cut_short": FeedFault("Every HDL reference range is cut off after six characters: > OR = 40 mg/dL reads > OR =.", _range_text_cut_short),
    "partial_carries_a_value": FeedFault("Eight partial messages carry a value, so a preliminary number would be shown as a result.", _partial_carries_a_value),
    "mg_dl_labelled_mmol": FeedFault("Six glucose results in mg/dL are labelled mmol/L, so silver multiplies them by 18.", _mg_dl_labelled_mmol),
    "name_of_another_biomarker": FeedFault("Every ferritin result carries the name LDL Cholesterol beside the ferritin code.", _name_of_another_biomarker),
    "observation_sent_twice_under_two_result_ids": FeedFault("One triglycerides result arrives a second time as another observation with its own result id.", _observation_sent_twice_under_two_result_ids),
    "catalog_factor_a_tenth": FeedFault("The catalog's glucose factor reads 1.8 where it was 18.", _catalog_factor_a_tenth),
    "lab_clock_weeks_fast": FeedFault("The lab stamps every correction forty days late, which is after the platform received it.", _lab_clock_weeks_fast),
    "correction_sent_as_a_final": FeedFault("Four creatinine corrections are sent with the status final and the number 2.", _correction_sent_as_a_final),
    "booking_completed_by_a_member_who_never_started": FeedFault(
        "A client sends three booking completions under new event ids for a member who never started a booking.", _booking_completed_by_a_member_who_never_started,
    ),
    "events_filed_under_another_member": FeedFault(
        "A shared device whose session was not reset files the last member's events under the first member's key.", _events_filed_under_another_member,
    ),
    "views_name_results_the_platform_never_received": FeedFault(
        "A shared device files the last member's events under the first member's key, and its result views name result ids from another environment.",
        _views_name_results_the_platform_never_received,
    ),
    "event_id_reused_for_another_event": FeedFault("A booking start arrives under the event id of the same member's first result view.", _event_id_reused_for_another_event),
}
