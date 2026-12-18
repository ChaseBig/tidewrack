"""The five-day delivery replayed through the integration and the pipeline, against the generator's answer key.

Two orders of 28 tests with one result each, and one more result each that the lab added. Of each
order, the two blood-count results go preliminary on day one and the two infection results go in
process. All four are finalled on day two, and the added one is reported with them. One more result of
each order, her TSH and his testosterone, stays in process throughout.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

import duckdb
import pytest

from dataplatform.checks import Built, gold_matches_oracle, silver_matches_oracle
from dataplatform.contract import load_contracts
from dataplatform.contract_checks import generate, run_all
from dataplatform.feed import (
    Feed,
    filed_over_hl7,
    lab_deliveries,
    members,
    order_book,
    second_day_members,
    send_over_hl7,
    single_result_message,
)
from dataplatform.hl7_delivery import (
    FIXTURES,
    LATE,
    Arrival,
    arrivals,
    category_of,
    delivery_feed,
    delivery_members,
    filed_feed,
    filed_with_a_restart_before_each,
    plans,
    replay,
)
from dataplatform.lab_memory import WarehouseMemory
from dataplatform.lab_receiver import Ack, FilingReason, OrderBook, Receipt, Receiver
from dataplatform.oru import Coded, Location, Parsed, PatientId, Refusal, StructuredNumeric, read_oru
from dataplatform.pipeline import GOLD, SILVER, build, json_rows
from dataplatform.tracking import load_registry
from generator.member_app import MemberAppMember
from tests.dataplatform.support import with_bronze, with_results

REUSED_ON_DAY_ONE = 50  # the finals of day one that the lab follows with a correction under the final's own control id
WOMAN_DAY_ONE, WOMAN_DAY_TWO, MAN_DAY_TWO, WOMAN_RESEND, MAN_DAY_ONE, BATCH, STALE_CORRECTION = (
    "01-SL0827820509-1.hl7", "02-SL0827820509-2.hl7", "03-SL2981314416-2.hl7", "04-SL0827820509-2.hl7", "05-SL2981314416-1.hl7",
    "06-SL0827820509-batch.hl7", "07-SL0827820509-3.hl7")
WOMAN, MAN = "ce89d36c-a3a8-4575-bdad-1bd35a898d6a", "cea2b63d-baec-4f8b-9a13-3a94a154d3d2"
# The ids the integration gives the antibody index the lab added to each order: uuid5 of requisition, lab code and sub-id.
ADDED_FOR_THE_WOMAN, ADDED_FOR_THE_MAN = "53a6ecd8-0b60-5348-86d7-113bc22066b2", "9bf0cfc2-2ee9-51f8-a958-49584bcc66fe"


@pytest.fixture(scope="module")
def people() -> list[MemberAppMember]:
    return delivery_members()


@pytest.fixture(scope="module")
def delivered() -> list[Arrival]:
    return arrivals()


def _built(feed: Feed) -> Built:
    return Built(frozenset(), feed, build(feed=feed), load_registry())


@pytest.fixture(scope="module")
def whole() -> Iterator[Built]:
    b = _built(delivery_feed())
    yield b
    b.con.close()


def _parsed(data: bytes) -> Parsed:
    read = read_oru(data)
    assert isinstance(read, Parsed), read
    return read


def _query(con: duckdb.DuckDBPyConnection, sql: str) -> list[tuple[Any, ...]]:
    return con.execute(sql).fetchall()


def _contract_problems(b: Built) -> dict[str, list[str]]:
    return run_all(b.con, generate(load_contracts(), now=b.feed.as_of), "contract")


def _alt(people: list[MemberAppMember]) -> str:
    (alt,) = [e.result_id for e in people[0].expectations if e.biomarker == "alt" and e.scenario == "normal"]
    return alt


def test_the_fixtures_on_disk_are_the_delivery_the_generator_writes(delivered: list[Arrival]) -> None:
    # A drift pin: it says the files are what the lab's writer writes today. The tests below say the bytes are right.
    on_disk = {path.name: path.read_bytes() for path in sorted(FIXTURES.glob("*.hl7"))}
    assert list(on_disk) == [WOMAN_DAY_ONE, WOMAN_DAY_TWO, MAN_DAY_TWO, WOMAN_RESEND, MAN_DAY_ONE, BATCH, STALE_CORRECTION]
    assert on_disk == {a.name: a.data for a in delivered}, "rewrite them with python -m dataplatform.hl7_delivery --write"


def test_the_first_segments_of_each_facilitys_message_are_these_bytes(delivered: list[Arrival]) -> None:
    woman = delivered[0].data.split(b"\r")
    assert woman[:2] == [
        b"MSH|^~\\&|SYNLAB-RESULTS|SYNLAB-A|FH-RESULTS|FH|20260811031200-0500||ORU^R01^ORU_R01|SL0827820509-1|P|2.5.1",
        b"PID|1||A0984532228^^^SYNLAB^AN~0601995158^^^SYNLAB^PI~ce89d36c-a3a8-4575-bdad-1bd35a898d6a^^^FH^PT||Dummond^Morgan|||F",
    ]
    # Central time, to the second with its offset: drawn 09:05, reported 03:05 the next morning, written seven minutes later.
    assert woman[3] == b"OBR|1|e8a89fb3-432d-45f4-8b5b-6d7dae51f414|SL0827820509|SL-LIVER^Liver^L|||20260810090500-0500|||||||||||||||20260811030500-0500|||F"
    man = delivered[4].data.split(b"\r\n")
    assert man[0] == b"MSH|^~\\&|SYNLAB-RESULTS|SYNLAB-B|FH-RESULTS|FH|20260811044200-0600||ORU^R01^ORU_R01|SL2981314416-1|P|2.5.1"
    # Mountain time, to the minute with no offset: an evening draw at 18:35.
    assert man[3] == b"OBR|1|cf949e07-3394-4bab-a299-8ae6bdc0bed1|SL2981314416|SL-LIVER^Liver^L|||202608101835|||||||||||||||202608110435|||F"
    # His facility lists the specimen first: the SPM stands between the order's comment and its first result.
    assert [line.split(b"|")[0] for line in man[3:7]] == [b"OBR", b"NTE", b"SPM", b"OBX"]
    assert man[5] == b"SPM|1|SL2981314416-S1||BLD^Whole blood^HL70487"
    assert [line for line in man if line.startswith(b"SPM")][11] == b"SPM|1|SL2981314416-S12||UR^Urine^HL70487"
    assert not [a.name for a in delivered if b"SPM|" in a.data and b"SYNLAB-A" in a.data]


def test_the_womans_messages_end_segments_in_cr_and_the_mans_in_crlf(delivered: list[Arrival]) -> None:
    by_name = {a.name: a.data for a in delivered}
    assert b"\n" not in by_name[WOMAN_DAY_ONE] and by_name[WOMAN_DAY_ONE].count(b"\r") == 60
    # MSH and PID, an ORC and an OBR for each of 13 categories, 28 OBX and 4 NTE. The man's facility writes one SPM more in each of his 13 orders.
    assert by_name[MAN_DAY_ONE].count(b"\r\n") == by_name[MAN_DAY_ONE].count(b"\r") == 73


def test_the_batch_file_is_an_envelope_around_the_correction_and_its_training_copy(delivered: list[Arrival]) -> None:
    lines = delivered[5].data.decode().split("\r")
    assert [line[:3] for line in lines] == ["FHS", "BHS", "MSH", "PID", "ORC", "OBR", "OBX", "NTE", "NTE", "MSH", "PID", "ORC", "OBR", "OBX", "NTE", "NTE", "BTS", "FTS", ""]
    # Written at 06:20 Central time, a quarter of an hour after the correction was reported at 06:05.
    assert (lines[0], lines[1], lines[16], lines[17]) == (
        "FHS|^~\\&|SYNLAB-RESULTS|SYNLAB-A|FH-RESULTS|FH|20260814062000-0500||||SL0827820509-F1",
        "BHS|^~\\&|SYNLAB-RESULTS|SYNLAB-A|FH-RESULTS|FH|20260814062000-0500||||SL0827820509-F1-1", "BTS|2", "FTS|1")
    assert (lines[2].split("|")[9:11], lines[9].split("|")[9:11]) == (["SL0827820509-4", "P"], ["SL0827820509-4T", "T"])
    assert (lines[6].split("|")[5], lines[13].split("|")[5]) == ("17.5", "99.0")


def test_every_delivery_is_answered_as_what_it_is(people: list[MemberAppMember], delivered: list[Arrival]) -> None:
    receipts = replay(delivered, Receiver(order_book(people)))
    assert [(a.name, [(r.outcome, len(r.rows), r.resend) for r in given]) for a, given in zip(delivered, receipts, strict=True)] == [
        (WOMAN_DAY_ONE, [(Ack.ACCEPTED, 28, False)]),
        (WOMAN_DAY_TWO, [(Ack.ACCEPTED, 5, False)]),
        (MAN_DAY_TWO, [(Ack.ACCEPTED, 5, False)]),
        (WOMAN_RESEND, [(Ack.ACCEPTED, 5, True)]),
        (MAN_DAY_ONE, [(Ack.ACCEPTED, 28, False)]),
        (BATCH, [(Ack.ACCEPTED, 1, False), (Ack.REJECTED, 0, False)]),
        # The earlier correction, and the later-reported one it moves from version 2 to 3, restated.
        (STALE_CORRECTION, [(Ack.ACCEPTED, 2, False)]),
    ]
    assert [r.ack.decode().split("\r")[1] for given in receipts for r in given] == [
        "MSA|AA|SL0827820509-1", "MSA|AA|SL0827820509-2", "MSA|AA|SL2981314416-2", "MSA|AA|SL0827820509-2", "MSA|AA|SL2981314416-1",
        "MSA|AA|SL0827820509-4", "MSA|AR|SL0827820509-4T", "MSA|AA|SL0827820509-3"]
    training, late = receipts[5][1], receipts[6][0]
    assert training.refusal == Refusal(
        FilingReason.PROCESSING_ID, "MSH-11 is T (training); this interface is configured for P (production) and files nothing else", Location("MSH", 1, 11))
    assert training.ack.decode().split("\r")[0].split("|")[10] == "T"
    assert late.held == ()
    assert [(row["result_id"], row["message_id"], row["result_version"], row["result_text"], row["ingested_at"]) for row in late.rows] == [
        (_alt(people), "SL0827820509-3", 2, "18.0", "2026-08-15T09:00:00Z"), (_alt(people), "SL0827820509-4", 3, "17.5", "2026-08-15T09:00:00Z")]


def test_day_one_carries_an_order_per_category_and_three_identifiers_with_the_members_last(delivered: list[Arrival]) -> None:
    message = _parsed(delivered[0].data).message
    assert [o.service for o in message.orders] == [
        "Liver", "Autoimmunity", "Heart", "Kidney", "Blood", "Nutrients", "Metabolic", "Infection", "Inflammation", "Hormones", "Thyroid", "Urinalysis", "Blood Bank"]
    # The blood count is preliminary, and the infection tests and her TSH are in process.
    assert [o.service for o in message.orders if o.status == "P"] == ["Blood", "Infection", "Thyroid"]
    assert {o.status for o in message.orders} == {"F", "P"} and message.orders[0].comments == ("Fasting: YES",)
    assert message.patient_ids == (PatientId("A0984532228", "SYNLAB", "AN"), PatientId("0601995158", "SYNLAB", "PI"), PatientId(WOMAN, "FH", "PT"))
    blood = next(o for o in message.orders if o.service == "Blood").observations
    assert [(o.status, o.value) for o in blood] == [("P", "12.6"), ("P", "401")]  # the finals read 12.5 and 400
    hs_crp = [o.value for o in next(o for o in message.orders if o.service == "Inflammation").observations]
    assert hs_crp == [StructuredNumeric("<", "0.2", "", "")]


def test_an_order_reports_each_test_once_as_one_draw_does(delivered: list[Arrival]) -> None:
    for day_one in (delivered[0], delivered[4]):
        sent = [(o.code, o.sub_id) for order in _parsed(day_one.data).message.orders for o in order.observations]
        assert (len(sent), len({code for code, _ in sent}), {sub_id for _, sub_id in sent}) == (28, 28, {"1"})


def test_a_ratio_a_category_a_coded_answer_and_a_trend_flag_are_on_the_wire(delivered: list[Arrival]) -> None:
    def urine(arrival: Arrival) -> dict[str, object]:
        orders = _parsed(arrival.data).message.orders
        return {o.name: o.value for o in next(o for o in orders if o.service == "Urinalysis").observations[-4:]}

    assert urine(delivered[0]) == {
        "Color, Urine": "AMBER", "Appearance, Urine": "CLEAR", "Protein, Urine": StructuredNumeric("", "3", "+", ""),
        "Hyaline Casts, Urine": Coded("NONESEEN", "NONE SEEN", "L")}
    assert urine(delivered[4]) == {
        "Color, Urine": "DARK YELLOW", "Appearance, Urine": "CLOUDY", "Protein, Urine": "TRACE", "Hyaline Casts, Urine": StructuredNumeric("", "0", "/", "1")}
    assert b"|^3^+||NEGATIVE|A|||F|" in delivered[0].data and b"|^0^/^1||NONE SEEN|A|||F|" in delivered[4].data
    heart = next(o for o in _parsed(delivered[0].data).message.orders if o.service == "Heart").observations
    assert [(o.name, o.sub_id, o.value, o.abnormal_flags) for o in heart if len(o.abnormal_flags) > 1] == [
        ("Apolipoprotein B", "1", "91.8", ("H", "U")), ("HDL Cholesterol", "1", "49", ("L", "D")), ("Triglycerides", "1", "153", ("H", "U"))]
    assert b"|49|mg/dL|> OR = 50 mg/dL|L~D|||F|" in delivered[0].data


def test_comments_carry_escaped_delimiters_and_formatting_and_stay_on_their_observation(delivered: list[Arrival]) -> None:
    assert b"(H-index 2+) \\T\\ potassium" in delivered[0].data and b"Repeat within \\R\\2%" in delivered[0].data
    assert b"NTE|3|L|\\H\\Recollection advised.\\N\\\\.br\\Call the lab with questions.\r" in delivered[0].data
    potassium = [o for order in _parsed(delivered[0].data).message.orders for o in order.observations if o.comments]
    assert [(o.name, o.sub_id, o.comments) for o in potassium] == [("Potassium", "1", (
        "Specimen slightly hemolyzed (H-index 2+) & potassium was repeated.", "Repeat within ~2% of the first run.",
        "Recollection advised.\nCall the lab with questions."))]
    assert b"Synthetic Lab A \\F\\ 100 Example Way" in delivered[6].data
    (correction,) = _parsed(delivered[6].data).message.orders[0].observations
    assert (correction.status, correction.value, correction.comments) == (
        "C", "18.0", ("Corrected result: previously reported as 18.5 U/L.", "Performing site: Synthetic Lab A | 100 Example Way, Anytown"))


def test_the_message_is_written_after_the_order_is_reported_and_the_two_times_are_filed_apart(delivered: list[Arrival], whole: Built) -> None:
    message = _parsed(delivered[0].data).message
    assert message.sent_at - message.orders[0].reported_at == timedelta(minutes=7)
    assert _query(whole.con, "SELECT DISTINCT strftime(lab_reported_at, '%Y-%m-%d %H:%M') FROM silver_results WHERE message_id = 'SL0827820509-1'") == [
        ("2026-08-11 08:05",)]


def test_each_facilitys_times_are_filed_in_utc_with_the_offset_of_the_draw(whole: Built) -> None:
    rows = _query(whole.con, """SELECT message_id, source, drawn_at, drawn_utc_offset_minutes, lab_reported_at, ingested_at
                                FROM bronze_results WHERE message_id IN ('SL0827820509-1', 'SL2981314416-1', 'SL2981314416-2')
                                GROUP BY ALL ORDER BY message_id""")
    assert rows == [
        ("SL0827820509-1", "lab_a", "2026-08-10T14:05:00Z", -300, "2026-08-11T08:05:00Z", "2026-08-11T08:20:00Z"),
        # 18:35 Mountain time on the 10th, sent with no offset, is 00:35 UTC on the 11th.
        ("SL2981314416-1", "lab_b", "2026-08-11T00:35:00Z", -360, "2026-08-11T10:35:00Z", "2026-08-12T12:00:00Z"),
        ("SL2981314416-2", "lab_b", "2026-08-11T00:35:00Z", -360, "2026-08-12T08:35:00Z", "2026-08-12T09:40:00Z"),
    ]


def test_the_whole_delivery_files_exactly_what_the_answer_key_says(whole: Built) -> None:
    assert _contract_problems(whole) == {}
    assert silver_matches_oracle(whole) == []
    assert gold_matches_oracle(whole) == []
    counts = {t: _query(whole.con, f"SELECT count(*) FROM {t}")[0][0] for t in ("bronze_results", "silver_results", "silver_results_history", "quarantine_results")}
    # 74 rows filed: 28 + 5 + 5 + 5 + 28 + 1 + 2. 58 results: 28 ordered and one added, twice. 10 lower versions: the 8
    # day-one partials finalled on day two, and the woman's first ALT and its earlier correction. The training copy filed nothing.
    assert counts == {"bronze_results": 74, "silver_results": 58, "silver_results_history": 10, "quarantine_results": 0}


def test_the_result_the_lab_added_reaches_silver_under_the_id_the_integration_gave_it(whole: Built) -> None:
    added = _query(whole.con, "SELECT result_id, requisition_id, result_text, observation_sub_id, message_id FROM silver_results WHERE added_by_lab ORDER BY message_id")
    assert added == [
        (ADDED_FOR_THE_WOMAN, "e8a89fb3-432d-45f4-8b5b-6d7dae51f414", "<1.0 NEG", "1", "SL0827820509-2"),
        (ADDED_FOR_THE_MAN, "cf949e07-3394-4bab-a299-8ae6bdc0bed1", "<1.0 NEG", "1", "SL2981314416-2"),
    ]
    assert _query(whole.con, "SELECT requisition_id, ordered_results FROM silver_requisitions ORDER BY ordered_results, requisition_id") == [
        ("cf949e07-3394-4bab-a299-8ae6bdc0bed1", 28), ("e8a89fb3-432d-45f4-8b5b-6d7dae51f414", 28)]


def test_an_added_result_filed_as_if_ordered_leaves_its_order_one_over(whole: Built) -> None:
    def as_ordered(rows: list[dict[str, Any]]) -> None:
        for row in rows:
            row["added_by_lab"] = False

    b = _built(with_results(whole.feed, as_ordered))
    try:
        # Bronze sees it first: a row that keeps the wire's name beside the catalog's says it was added. Then the order is one over.
        assert sorted(_contract_problems(b)) == [
            "bronze_results::rule_name_as_sent_is_kept_for_an_added_result_alone", "silver_requisitions::reconciles_with_every_ordered_result_arrived"]
    finally:
        b.con.close()


def test_a_result_the_lab_added_is_filed_under_the_catalogs_name_with_the_wires_beside_it(whole: Built) -> None:
    assert _query(whole.con, "SELECT DISTINCT biomarker_code, biomarker_name, biomarker_name_as_sent FROM bronze_results WHERE added_by_lab") == [
        ("92896511", "Antibody Index", "Antibody Index")]
    assert _query(whole.con, "SELECT count(*) FROM bronze_results WHERE NOT added_by_lab AND biomarker_name_as_sent IS NOT NULL") == [(0,)]


def test_the_evening_draw_is_on_the_day_of_its_visit_where_it_was_drawn_and_not_in_utc(whole: Built) -> None:
    # He checked in at 17:50 Mountain time and was drawn at 18:35: one calendar day there, two in UTC.
    assert _query(whole.con, """SELECT DISTINCT CAST(q.visit_at AS VARCHAR), CAST(r.drawn_at AS VARCHAR), r.drawn_utc_offset_minutes
                                FROM silver_results r JOIN silver_requisitions q USING (requisition_id) WHERE r.drawn_utc_offset_minutes = -360""") == [
        ("2026-08-10 23:50:00", "2026-08-11 00:35:00", -360)]

    def booked_in_utc(rows: list[dict[str, Any]]) -> None:
        for row in rows:
            row["visit_utc_offset_minutes"] = 0

    b = _built(with_bronze(whole.feed, "bronze_requisitions", booked_in_utc))
    try:
        # Read as UTC days the man's visit and draw are a day apart. The instants did not move, so no rule that reads them is red.
        assert {check: problems[0].split(" break ")[0] for check, problems in _contract_problems(b).items()} == {
            "silver_results::consistent_with_drawn_on_the_day_of_the_visit": "silver_results: 29 row(s)"}
    finally:
        b.con.close()


def test_the_day_of_a_draw_is_read_with_the_bookings_zone_and_never_with_the_offset_the_integration_filed(whole: Built) -> None:
    def offsets_lost(rows: list[dict[str, Any]]) -> None:
        for row in rows:
            row["drawn_utc_offset_minutes"] = 0

    b = _built(with_results(whole.feed, offsets_lost))
    try:
        # No rule reads the offset filed with a draw: a lab may write the same instant in UTC, and that is right.
        assert _contract_problems(b) == {}
    finally:
        b.con.close()


AT_THE_LABS_OFFSET = re.compile(rb"([0-9]{12}(?:[0-9]{2})?)-0500")


def _in_utc(match: re.Match[bytes]) -> bytes:
    """A DTM of the woman's facility at -0500 as the same instant written at +0000, to the same precision."""
    written = match.group(1).decode()
    shape = "%Y%m%d%H%M%S" if len(written) == 14 else "%Y%m%d%H%M"
    moment = datetime.strptime(written, shape).replace(tzinfo=timezone(timedelta(hours=-5)))
    return (moment.astimezone(timezone.utc).strftime(shape) + "+0000").encode()


def test_a_lab_that_writes_every_time_in_utc_is_filed_with_every_check_green(delivered: list[Arrival]) -> None:
    """Every -0500 time in the woman's five files written as the same instant at +0000, a restart before each."""
    hers = {WOMAN_DAY_ONE, WOMAN_DAY_TWO, WOMAN_RESEND, BATCH, STALE_CORRECTION}
    in_utc = [replace(a, data=AT_THE_LABS_OFFSET.sub(_in_utc, a.data)) if a.name in hers else a for a in delivered]
    assert [a.name for a in in_utc if b"-0500" in a.data] == [] and in_utc[0].data != delivered[0].data
    assert b"|20260810140500+0000|" in in_utc[0].data  # her 09:05 draw at -0500
    b = _built(filed_feed(filed_with_a_restart_before_each(in_utc), delivered[-1].arrives))
    try:
        assert _contract_problems(b) == {}
        assert silver_matches_oracle(b) == []
        assert gold_matches_oracle(b) == []
        assert _query(b.con, "SELECT DISTINCT drawn_utc_offset_minutes FROM silver_results ORDER BY 1") == [(-360,), (0,)]
    finally:
        b.con.close()


def test_a_local_time_read_as_utc_is_a_draw_before_its_visit_with_no_answer_key() -> None:
    b = _built(delivery_feed(frozenset({"hl7_facility_zone_ignored"})))
    try:
        problems = _contract_problems(b)
        drawn = _query(b.con, "SELECT DISTINCT CAST(drawn_at AS VARCHAR), drawn_utc_offset_minutes FROM silver_results ORDER BY 1")
    finally:
        b.con.close()
    # The woman's times carry their offset and are read alike. The man's 18:35 Mountain time is filed as 18:35 UTC.
    assert drawn == [("2026-08-10 14:05:00", -300), ("2026-08-10 18:35:00", 0)]
    assert problems["silver_results::consistent_with_drawn_no_earlier_than_the_visit"][0].startswith(
        "silver_results: 29 row(s) break drawn_no_earlier_than_the_visit against silver_requisitions (this.drawn_at >= other.visit_at)")
    assert sorted(problems) == [
        "silver_results::consistent_with_drawn_no_earlier_than_the_visit", "silver_results::consistent_with_drawn_within_two_hours_of_the_visit"]


def test_a_draw_on_another_day_than_its_visit_is_still_caught(whole: Built) -> None:
    def visit_a_day_early(rows: list[dict[str, Any]]) -> None:
        rows[1]["visit_at"] = "2026-08-09T23:50:00Z"

    b = _built(with_bronze(whole.feed, "bronze_requisitions", visit_a_day_early))
    try:
        # A day apart is also more than two hours apart.
        assert sorted(_contract_problems(b)) == [
            "silver_results::consistent_with_drawn_on_the_day_of_the_visit", "silver_results::consistent_with_drawn_within_two_hours_of_the_visit"]
    finally:
        b.con.close()


def _blood_and_infection() -> dict[str, str]:
    """Result id to the final text of every result the lab sends preliminary or in process on day one and finals on day two."""
    return {r["id"]: r["testResult"] for plan in plans() for r in plan.ordered.results if category_of(r) in LATE and r["testResult"] is not None}


def test_the_member_never_sees_a_preliminary_value_after_any_delivery(delivered: list[Arrival]) -> None:
    finals = _blood_and_infection()
    assert len(finals) == 8
    shown_per_cut = []
    for cut in delivered:
        b = _built(delivery_feed(until=cut.arrives))
        try:
            shown = dict(_query(b.con, "SELECT result_id, result_text FROM silver_results"))
        finally:
            b.con.close()
        assert [rid for rid in finals if rid in shown and shown[rid] not in (None, finals[rid])] == [], cut.name
        shown_per_cut.append(sum(1 for rid in finals if shown.get(rid) is not None))
    # Nothing until the woman's day two, her 4 then, the man's 4 at 09:40; his day one at 12:00 leaves his finals standing.
    assert shown_per_cut == [0, 4, 8, 8, 8, 8, 8]


def test_nothing_has_arrived_before_the_first_delivery() -> None:
    with pytest.raises(ValueError, match="no delivery has arrived by 2026-08-11 08:00.*the first arrives at 2026-08-11 08:20"):
        delivery_feed(until=datetime(2026, 8, 11, 8, 0, tzinfo=timezone.utc))


def test_a_final_that_arrives_before_its_preliminary_stands(whole: Built) -> None:
    finals = {rid for rid in _blood_and_infection() if any(r["id"] == rid for r in plans()[1].ordered.results)}
    rows = _query(whole.con, "SELECT result_id, result_status, message_id FROM silver_results")
    assert {(status, message) for rid, status, message in rows if rid in finals} == {("final", "SL2981314416-2")}
    late = _query(whole.con, "SELECT result_id, result_status, result_version, ingested_at FROM silver_results_history")
    assert {(status, version, str(at)) for rid, status, version, at in late if rid in finals} == {("partial", 0, "2026-08-12 12:00:00")}


ALT_SHOWN = [("17.5", 3, 3, "corrected", "SL0827820509-4")]
ALT_HISTORY = [
    ("18.5", 1, 1, "final", "SL0827820509-1", "2026-08-11 08:05:00", "SL0827820509-3"),
    ("18.0", 2, 2, "corrected", "SL0827820509-3", "2026-08-14 10:05:00", "SL0827820509-4"),
]


def _alt_versions(con: duckdb.DuckDBPyConnection, alt: str) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    """What a member is shown of the woman's ALT, and what an auditor reads of the values before it."""
    shown = _query(con, f"SELECT result_text, result_version, integration_version, result_status, message_id FROM silver_results WHERE result_id = '{alt}'")
    history = _query(con, f"""SELECT result_text, result_version, integration_version, result_status, message_id, CAST(lab_reported_at AS VARCHAR), superseded_by
                              FROM silver_results_history WHERE result_id = '{alt}' ORDER BY result_version""")
    return shown, history


def test_the_later_reported_correction_stands_and_the_one_that_arrived_after_it_is_kept_as_the_version_before_it(
    people: list[MemberAppMember], whole: Built,
) -> None:
    alt = _alt(people)
    assert _alt_versions(whole.con, alt) == (ALT_SHOWN, ALT_HISTORY)
    # Bronze holds the standing correction twice: as version 2 when it arrived, and restated as version 3 when the earlier one did.
    assert _query(whole.con, f"""SELECT message_id, result_version, result_text, ingested_at FROM bronze_results
                                 WHERE result_id = '{alt}' AND result_status = 'corrected' ORDER BY ingested_at, message_id""") == [
        ("SL0827820509-4", 2, "17.5", "2026-08-14T11:15:00Z"), ("SL0827820509-3", 2, "18.0", "2026-08-15T09:00:00Z"),
        ("SL0827820509-4", 3, "17.5", "2026-08-15T09:00:00Z")]
    assert _query(whole.con, f"SELECT count(*) FROM bronze_results WHERE result_id = '{alt}' AND result_text = '99.0'") == [(0,)]


def _flat(receipts: list[tuple[Receipt, ...]]) -> list[Receipt]:
    return [receipt for given in receipts for receipt in given]


def _rows(receipts: list[Receipt]) -> list[dict[str, Any]]:
    return [dict(row) for receipt in receipts for row in receipt.rows]


# The seven fixture files by their number, in each order they are replayed in, each file with its own arrival time.
EVERY_FILE: dict[str, tuple[int, ...]] = {
    "as committed": (1, 2, 3, 4, 5, 6, 7),
    "reversed": (7, 6, 5, 4, 3, 2, 1),
    "the resend copy first": (4, 2, 1, 3, 5, 6, 7),
    "both corrections before the final": (7, 6, 1, 2, 3, 4, 5),
    "the batch file first": (6, 1, 2, 3, 4, 5, 7),
    "the man's day one before his day two": (1, 2, 5, 3, 4, 6, 7),
    "the corrections in report order": (1, 2, 3, 4, 5, 7, 6),
    "corrections, day two, day one": (6, 7, 2, 4, 3, 1, 5),
    "every file dropped twice": (1, 2, 3, 4, 5, 6, 7, 1, 2, 3, 4, 5, 6, 7),
    "day two before day one for both": (2, 3, 4, 1, 5, 6, 7),
}
ONE_FACILITY: dict[str, tuple[tuple[int, ...], tuple[int, ...]]] = {
    "the woman's facility alone": ((1, 2, 4, 6, 7), (7, 6, 4, 2, 1)),
    "the man's facility alone": ((3, 5), (5, 3)),
}


def _silver_and_gold(delivered: list[Arrival], files: tuple[int, ...], restarted: bool) -> tuple[str, tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]]:
    """Every silver and gold table as JSON text once `files` are filed in that order, and the woman's ALT in silver and its history."""
    arrived = [delivered[n - 1] for n in files]
    if restarted:
        results = filed_with_a_restart_before_each(arrived)
    else:
        results = _rows(_flat(replay(arrived, Receiver(order_book(delivery_members())))))
    b = _built(filed_feed(results, delivered[-1].arrives))
    try:
        return json.dumps({table: json_rows(b.con, table) for table in (*SILVER, *GOLD)}), _alt_versions(b.con, _alt(delivery_members()))
    finally:
        b.con.close()


@pytest.fixture(scope="module")
def as_committed(delivered: list[Arrival]) -> str:
    return _silver_and_gold(delivered, EVERY_FILE["as committed"], restarted=True)[0]


@pytest.mark.parametrize("restarted", [False, True], ids=["one process", "a restart before every delivery"])
@pytest.mark.parametrize("order", list(EVERY_FILE))
def test_silver_and_gold_and_every_version_number_are_the_same_in_whatever_order_the_files_are_processed(
    delivered: list[Arrival], as_committed: str, order: str, restarted: bool,
) -> None:
    tables, alt = _silver_and_gold(delivered, EVERY_FILE[order], restarted)
    assert alt == (ALT_SHOWN, ALT_HISTORY)
    assert tables == as_committed


@pytest.mark.parametrize("restarted", [False, True], ids=["one process", "a restart before every delivery"])
@pytest.mark.parametrize("facility", list(ONE_FACILITY))
def test_one_facilitys_files_alone_give_the_same_tables_forwards_and_backwards(delivered: list[Arrival], facility: str, restarted: bool) -> None:
    forwards, backwards = (_silver_and_gold(delivered, files, restarted) for files in ONE_FACILITY[facility])
    assert forwards == backwards
    assert forwards[1] == ((ALT_SHOWN, ALT_HISTORY) if facility == "the woman's facility alone" else ([], []))


STANDING_CORRECTION_REPORTED = b"|20260814050500-0500|||C"  # OBR-22 and OBR-25 of file 07, the correction reported before the standing one


def _file_07_again(delivered: list[Arrival], control_id: str, value: str, reported: bytes, arrives: datetime) -> Arrival:
    """File 07, the woman's earlier ALT correction, under another control id with another value, OBR-22 and arrival time."""
    data = delivered[6].data
    assert data.count(b"SL0827820509-3") == 1 and data.count(b"|18.0|") == 1 and data.count(STANDING_CORRECTION_REPORTED) == 1
    again = data.replace(b"SL0827820509-3", control_id.encode()).replace(b"|18.0|", f"|{value}|".encode()).replace(STANDING_CORRECTION_REPORTED, reported)
    return Arrival(f"08-{control_id}.hl7", again, arrives, "file 07 again, changed")


def _built_from(delivered: list[Arrival], arrived: list[Arrival]) -> Built:
    return _built(filed_feed(filed_with_a_restart_before_each(arrived), max(a.arrives for a in delivered + arrived)))


SECOND_DAY_SIX = datetime(2026, 8, 16, 10, 0, tzinfo=timezone.utc)


def test_a_second_correction_at_an_earlier_versions_report_time_with_another_reading_is_set_aside_and_turns_a_check_red(
    people: list[MemberAppMember], delivered: list[Arrival],
) -> None:
    """File 07 again under SL0827820509-8 at its own OBR-22 reading 19.9, with a restart before every delivery."""
    again = _file_07_again(delivered, "SL0827820509-8", "19.9", STANDING_CORRECTION_REPORTED, SECOND_DAY_SIX)
    con = duckdb.connect(":memory:")
    try:
        orders = order_book(delivery_members())
        for arrival in [*delivered, again]:
            receipts = replay([arrival], Receiver(orders, memory=WarehouseMemory(con)))[0]
        assert receipts[0].ack.decode().split("\r")[2].startswith("ERR||OBX^1^5|207^Application internal error^HL70357|W|version_conflict^^L||")
    finally:
        con.close()
    b = _built_from(delivered, [*delivered, again])
    try:
        assert sorted(_contract_problems(b)) == ["silver_results::quarantine_empty"]
        assert _query(b.con, "SELECT message_id, reason FROM quarantine_results") == [("SL0827820509-8", "version_conflict")]
        assert _alt_versions(b.con, _alt(people)) == (ALT_SHOWN, ALT_HISTORY)
    finally:
        b.con.close()


def test_a_second_correction_at_an_earlier_versions_report_time_with_the_same_reading_is_kept_and_every_check_is_green(
    people: list[MemberAppMember], delivered: list[Arrival],
) -> None:
    """File 07 again under SL0827820509-8 at its own OBR-22 with its own reading."""
    again = _file_07_again(delivered, "SL0827820509-8", "18.0", STANDING_CORRECTION_REPORTED, SECOND_DAY_SIX)
    b = _built_from(delivered, [*delivered, again])
    try:
        assert _contract_problems(b) == {}
        assert _query(b.con, "SELECT count(*) FROM quarantine_results") == [(0,)]
        shown, history = _alt_versions(b.con, _alt(people))
        # Two rows hold version 2, and the helper orders by version alone.
        assert (shown, sorted(history)) == (ALT_SHOWN, [
            ("18.0", 2, 2, "corrected", "SL0827820509-3", "2026-08-14 10:05:00", "SL0827820509-4"),
            ("18.0", 2, 2, "corrected", "SL0827820509-8", "2026-08-14 10:05:00", "SL0827820509-4"),
            ("18.5", 1, 1, "final", "SL0827820509-1", "2026-08-11 08:05:00", "SL0827820509-3"),
        ])
    finally:
        b.con.close()


# The woman's ALT once a correction reading 18.2, reported a day before file 07's, is filed too.
ALT_WITH_AN_EARLIER_CORRECTION = (
    [("17.5", 4, 4, "corrected", "SL0827820509-4")],
    [
        ("18.5", 1, 1, "final", "SL0827820509-1", "2026-08-11 08:05:00", "SL0827820509-7"),
        ("18.2", 2, 2, "corrected", "SL0827820509-7", "2026-08-13 10:05:00", "SL0827820509-3"),
        ("18.0", 3, 3, "corrected", "SL0827820509-3", "2026-08-14 10:05:00", "SL0827820509-4"),
    ],
)


@pytest.mark.parametrize("scenario", ["the earlier correction last", "the earlier correction first of all", "every file reversed"])
def test_a_correction_reported_before_every_other_takes_version_two_in_whatever_order_it_arrives(
    people: list[MemberAppMember], delivered: list[Arrival], scenario: str,
) -> None:
    earlier = _file_07_again(delivered, "SL0827820509-7", "18.2", b"|20260813050500-0500|||C", SECOND_DAY_SIX)
    arrived = {
        "the earlier correction last": [*delivered, earlier],
        "the earlier correction first of all": [earlier, *delivered],
        "every file reversed": [earlier, *delivered][::-1],
    }[scenario]
    b = _built_from(delivered, arrived)
    try:
        assert _contract_problems(b) == {}
        assert _alt_versions(b.con, _alt(people)) == ALT_WITH_AN_EARLIER_CORRECTION
    finally:
        b.con.close()


def test_a_batch_resent_after_file_07_moved_its_correction_files_it_at_version_three(delivered: list[Arrival]) -> None:
    """The batch file again once file 07 has moved the correction it carries from version 2 to 3."""
    resent = Arrival("08-batch-again.hl7", delivered[5].data, SECOND_DAY_SIX, "the batch file again")
    con = duckdb.connect(":memory:")
    try:
        orders = order_book(delivery_members())
        for arrival in [*delivered, resent]:
            receipts = replay([arrival], Receiver(orders, memory=WarehouseMemory(con)))[0]
    finally:
        con.close()
    correction, training_copy = receipts
    assert (correction.resend, [(row["message_id"], row["result_version"], row["result_text"]) for row in correction.rows]) == (
        True, [("SL0827820509-4", 3, "17.5")])
    assert training_copy.outcome is Ack.REJECTED


def test_a_second_final_that_contradicts_the_first_is_answered_ae_and_moves_nothing(people: list[MemberAppMember], delivered: list[Arrival]) -> None:
    final_again = delivered[6].data.replace(b"SL0827820509-3", b"SL0827820509-5").replace(b"|||C", b"|||F").replace(b"|18.0|", b"|99|").replace(b"|N|||F", b"|H|||F")
    assert final_again.count(b"|||F") == 3 and b"|99|U/L|6 - 29|H|||F|" in final_again  # PID-8, OBR-25 and OBX-11; the value and its flag
    contradicting = Arrival("08-SL0827820509-5.hl7", final_again, datetime(2026, 8, 15, 12, 0, tzinfo=timezone.utc), "a second final")
    receipts = _flat(replay([*delivered, contradicting], Receiver(order_book(people))))
    assert (receipts[-1].outcome, receipts[-1].rows, receipts[-1].refusal and receipts[-1].refusal.reason) == (
        Ack.ERROR, (), FilingReason.FINAL_CONTRADICTS_THE_FIRST)
    b = _built(filed_feed(_rows(receipts), contradicting.arrives))
    try:
        assert _contract_problems(b) == {}
        assert _query(b.con, f"SELECT result_text, result_version FROM silver_results WHERE result_id = '{_alt(people)}'") == [("17.5", 3)]
    finally:
        b.con.close()


def test_a_preliminary_filed_as_a_final_reaches_the_member_and_the_answer_key_sees_it() -> None:
    b = _built(delivery_feed(frozenset({"hl7_preliminary_filed_as_final"})))
    try:
        problems = silver_matches_oracle(b)
    finally:
        b.con.close()
    shown = sorted(p.split(": ", 1)[1] for p in problems if "result_text is" in p)
    # Each member is shown both blood counts one step high, as the preliminary had them. The woman's day-two message is
    # refused whole, since its finals contradict the preliminaries this integration filed as finals, so her two send-out
    # results stay in process and the result the lab added is never filed. The man's day two arrived ahead of his day one,
    # so his were filed.
    assert shown == sorted([
        "result_text is '12.6', expected '12.5'", "result_text is '401', expected '400'",
        "result_text is '12.6', expected '12.5'", "result_text is '409', expected '408'",
        "result_text is None, expected 'NOT DETECTED'", "result_text is None, expected 'NON-REACTIVE'",
    ])
    assert [p for p in problems if "missing" in p] == [f"silver_results ('{ADDED_FOR_THE_WOMAN}',): missing"]


def test_the_two_day_feed_reads_back_off_the_wire_as_the_records_it_always_held() -> None:
    for day in (1, 2):
        people = second_day_members() if day == 2 else members()
        deliveries = lab_deliveries(day=day)
        filed = filed_over_hl7([deliveries], order_book(people))
        assert [json.dumps(row) for row in filed] == [json.dumps(d.record) for d in deliveries if not d.reuses_a_control_id]
        assert sum(1 for d in deliveries if d.preliminary) == {1: 125, 2: 141}[day]


def test_each_record_of_the_two_day_feed_goes_on_the_wire_under_its_status_letters() -> None:
    deliveries = lab_deliveries(day=1)

    def letters(d: Any) -> tuple[str, str, bool]:
        """OBR-25 and OBX-11 of the one-result message the lab writes for a delivery, and whether its OBX-5 holds a value."""
        lines = single_result_message(d).decode().split("\r")
        return lines[3].split("|")[25], lines[4].split("|")[11], lines[4].split("|")[5] != ""

    final = next(d for d in deliveries if d.record["result_status"] == "final")
    corrected = next(d for d in deliveries if d.record["result_status"] == "corrected" and not d.reuses_a_control_id)
    preliminary = next(d for d in deliveries if d.preliminary)
    in_process = next(d for d in deliveries if d.record["result_status"] == "partial" and not d.preliminary)
    assert [letters(d) for d in (final, corrected, preliminary, in_process)] == [("F", "F", True), ("C", "C", True), ("P", "P", True), ("P", "I", False)]


def test_the_two_day_feed_reuses_control_ids_and_the_integration_refuses_each_one() -> None:
    deliveries = lab_deliveries(day=1)
    receiver = Receiver(order_book(members()))
    refused = []
    for d in deliveries:
        receipt = receiver.receive(single_result_message(d), datetime.fromisoformat(d.record["ingested_at"].replace("Z", "+00:00")))
        if d.reuses_a_control_id:
            refused.append((receipt.outcome, receipt.refusal and receipt.refusal.reason, receipt.rows))
        else:
            assert receipt.outcome is Ack.ACCEPTED
    assert refused == REUSED_ON_DAY_ONE * [(Ack.ERROR, FilingReason.CONTROL_ID_REUSED, ())]


def test_the_preliminary_the_two_day_feed_sends_carries_its_finals_call() -> None:
    sent = [d for d in lab_deliveries(day=1) if d.preliminary]
    finals = {d.record["result_id"]: d.record for d in lab_deliveries(day=1) if d.record["result_status"] == "final"}
    assert len(sent) == 125
    assert all(d.preliminary.out_of_range is finals[d.record["result_id"]]["lab_out_of_range"] for d in sent if d.preliminary)
    # On the wire the call is OBX-8 of the P observation: the first preliminary of the feed is in range, the first flagged one is not.
    flagged = next(d for d in sent if d.preliminary and d.preliminary.out_of_range)
    in_range = next(d for d in sent if d.preliminary and not d.preliminary.out_of_range)
    assert [_parsed(single_result_message(d)).message.orders[0].observations[0].abnormal_flags[0] in ("H", "L", "A") for d in (flagged, in_range)] == [True, False]
    assert _parsed(single_result_message(in_range)).message.orders[0].observations[0].abnormal_flags == ("N",)


def test_a_rightly_sent_message_the_integration_refuses_stops_the_feed_by_the_messages_name() -> None:
    first = lab_deliveries(day=1)[0]
    knows_no_order = Receiver(OrderBook(members={}, results={}))
    with pytest.raises(ValueError, match=f"the integration refused the synthetic lab's message {first.record['message_id']}: .*is not an order this partner placed"):
        send_over_hl7([first], knows_no_order)
