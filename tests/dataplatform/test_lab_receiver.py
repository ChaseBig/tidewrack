"""The lab integration: what of each ORU^R01 it files as bronze_results rows, how it numbers versions, and what it acknowledges."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from dataplatform.faults import READER_PLANTS, lab_integration
from dataplatform.hl7 import DEFAULT_ENCODING, segments
from dataplatform.lab_receiver import STATUS_RULES, Ack, Disposal, FilingReason, Held, OrderBook, ProcessMemory, Receipt, Receiver, Sender
from dataplatform.oru import Header, Location, Reason, Refusal, acknowledgement

ARRIVED = datetime(2026, 8, 11, 8, 20, tzinfo=timezone.utc)
LATER = datetime(2026, 8, 11, 9, 20, tzinfo=timezone.utc)
ORDERS = OrderBook(
    members={"req-1": "member-1", "req-2": "member-2"},
    results={
        ("req-1", "98750603", "1"): "result-alt-1", ("req-1", "98750603", "2"): "result-alt-2", ("req-1", "91234567", "1"): "result-protein",
        ("req-2", "98750603", "1"): "result-alt-of-member-2",
    },
)
PID = "PID|1||0601995158^^^SYNLAB^PI~member-1^^^FH^PT||Dummond^Morgan|||F"


def msh(control_id: str = "SL0000000001-1", facility: str = "SYNLAB-A", written: str = "20260811081500+0000") -> str:
    # The lab writes the message ten minutes after it reports the order (OBR-22), so the two times are told apart.
    return f"MSH|^~\\&|SYNLAB-RESULTS|{facility}|FH-RESULTS|FH|{written}||ORU^R01^ORU_R01|{control_id}|P|2.5.1"


NO_OFFSET_IN_MSH_7 = "20260811081500"  # a message that names no zone of its own, so a local time in it is the facility's


def obr(status: str = "F", reported: str = "20260811080500+0000") -> str:
    return f"OBR|1|req-1|SL0000000001|SL-LIVER^Liver^L|||20260810140500+0000|||||||||||||||{reported}|||{status}"


def obx(value: str = "17.5", status: str = "F", flags: str = "N", value_type: str = "NM", sub_id: str = "1", code: str = "98750603^ALT^L") -> str:
    return f"OBX|1|{value_type}|{code}|{sub_id}|{value}|U/L|6 - 29|{flags}|||{status}"


def message(*lines: str) -> bytes:
    return "".join(line + "\r" for line in lines).encode()


def receive(*lines: str, receiver: Receiver | None = None, at: datetime = ARRIVED) -> Receipt:
    return (receiver or Receiver(ORDERS)).receive(message(*lines), at)


def on_file(receiver: Receiver) -> tuple[list[str], list[str]]:
    """The control ids the receiver's memory holds as applied, and the results it holds a final or a correction for."""
    memory = receiver.memory
    assert isinstance(memory, ProcessMemory)
    return [control_id for _, control_id in memory.messages], [result_id for result_id, state in memory.results.items() if state.final or state.corrections]


NOTHING_ON_FILE: tuple[list[str], list[str]] = ([], [])


def refusal(receipt: Receipt) -> Refusal:
    """The refusal of a message that filed nothing."""
    assert receipt.refusal is not None and receipt.rows == () and receipt.held == () and receipt.outcome is receipt.refusal.reason.ack
    return receipt.refusal


def test_a_final_is_filed_as_the_bronze_record_the_pipeline_takes() -> None:
    receipt = receive(msh(), PID, obr(), obx())
    assert (receipt.outcome, receipt.refusal, receipt.held, receipt.resend) == (Ack.ACCEPTED, None, (), False)
    assert [list(row.items()) for row in receipt.rows] == [[
        ("message_id", "SL0000000001-1"), ("result_id", "result-alt-1"), ("requisition_id", "req-1"), ("member_id", "member-1"),
        ("biomarker_code", "98750603"), ("biomarker_name", "ALT"), ("biomarker_name_as_sent", None), ("observation_sub_id", "1"), ("result_version", 1),
        ("result_status", "final"), ("result_text", "17.5"), ("unit", "U/L"), ("lab_out_of_range", False), ("reference_range", "6 - 29"),
        ("drawn_at", "2026-08-10T14:05:00Z"), ("drawn_utc_offset_minutes", 0), ("lab_reported_at", "2026-08-11T08:05:00Z"), ("ingested_at", "2026-08-11T08:20:00Z"), ("source", "lab_a"),
        ("added_by_lab", False),
    ]]
    assert receipt.ack.decode().split("\r")[1] == "MSA|AA|SL0000000001-1"


@pytest.mark.parametrize("status, filed_as, text, out_of_range, version", [
    ("F", "final", "17.5", True, 1),
    ("C", "corrected", "17.5", True, 2),
    ("P", "partial", None, None, 0),  # a preliminary value and flag are never filed
])
def test_each_observation_status_is_filed_as_its_bronze_status(status: str, filed_as: str, text: str | None, out_of_range: bool | None, version: int) -> None:
    (row,) = receive(msh(), PID, obr("P" if status == "P" else status), obx(status=status, flags="H")).rows
    assert (row["result_status"], row["result_text"], row["lab_out_of_range"], row["result_version"]) == (filed_as, text, out_of_range, version)
    assert (row["unit"], row["reference_range"]) == ("U/L", "6 - 29")


def test_a_result_still_in_the_lab_is_a_partial_with_no_value_and_one_with_a_value_is_refused() -> None:
    (row,) = receive(msh(), PID, obr("I"), obx(value="", status="I", flags="", value_type="")).rows
    assert (row["result_status"], row["result_text"], row["lab_out_of_range"], row["result_version"]) == ("partial", None, None, 0)
    assert refusal(receive(msh(), PID, obr("I"), obx(status="I"))) == Refusal(
        FilingReason.VALUE_IN_PROCESS, "OBX-11 is I, a result with no value yet, and OBX-5 holds a value", Location("OBX", 1, 5))


@pytest.mark.parametrize("status, filed_as", [("F", "final"), ("C", "corrected")])
@pytest.mark.parametrize("empty", ["", '""'])
def test_a_final_or_a_correction_with_no_value_is_refused(status: str, filed_as: str, empty: str) -> None:
    receipt = receive(msh(), PID, obr(status), obx(sub_id="2", status=status), obx(value=empty, status=status, flags=""))
    assert refusal(receipt) == Refusal(
        FilingReason.FINAL_WITHOUT_A_VALUE, f"OBX-11 is {status} and OBX-5 is empty; a {filed_as} result is filed with its value", Location("OBX", 2, 5))


def test_the_hl7_null_is_filed_as_no_value_and_never_as_two_quote_characters() -> None:
    line = 'OBX|1|ST|98750603^ALT^L|1|""|""|""|""|||P'
    (row,) = receive(msh(), PID, obr("P"), line).rows
    assert (row["result_text"], row["unit"], row["reference_range"], row["lab_out_of_range"]) == (None, None, None, None)
    (final,) = receive(msh(), PID, obr(), 'OBX|1|NM|91234567^Protein, Urine^L|""|17.5|""|""||||F').rows
    assert (final["result_id"], final["result_text"], final["unit"], final["reference_range"]) == ("result-protein", "17.5", None, None)


def test_a_null_where_a_value_is_required_is_a_missing_field() -> None:
    receipt = receive(msh(), PID, obr().replace("OBR|1|req-1|", 'OBR|1|""|'), obx())
    assert refusal(receipt) == Refusal(Reason.MISSING_FIELD, "neither ORC-2 nor OBR-2 (placer order number) is given", Location("OBR", 1, 2))


@pytest.mark.parametrize("statuses", [("F", "F"), ("C", "C"), ("C", "F"), ("F", "X"), ("P", "P")])
def test_one_message_reports_one_result_once(statuses: tuple[str, str]) -> None:
    receiver = Receiver(ORDERS)
    first, second = (obx(value="17.5" if status != "X" else "", status=status, value_type="NM" if status != "X" else "") for status in statuses)
    receipt = receive(msh(), PID, obr("A"), obx(sub_id="2"), first, second.replace("17.5", "99.9"), receiver=receiver)
    assert refusal(receipt) == Refusal(
        FilingReason.RESULT_REPORTED_TWICE, "order req-1 reports result 98750603 sub-id 1 more than once; one message says one thing about a result",
        Location("OBX", 3, 3))
    assert on_file(receiver) == NOTHING_ON_FILE


def test_the_same_code_under_two_sub_ids_is_two_results() -> None:
    receipt = receive(msh(), PID, obr(), obx(), obx(value="99.9", sub_id="2", flags="H"))
    assert [(row["result_id"], row["result_text"]) for row in receipt.rows] == [("result-alt-1", "17.5"), ("result-alt-2", "99.9")]


# A test the order does not list and the catalog knows as `Antibody Index`; the lab writes it in capitals.
REFLEX = "OBX|2|NM|92896511^ANTIBODY INDEX^L|1|1.3||< 1.0|H|||F"
# uuid5 of `req-1:92896511:1` and of `req-1:92896511:2` in the integration's namespace for results the lab added.
REFLEX_ID, SECOND_REFLEX_ID = "d386a9d9-a0cd-5e75-baa8-dac8f6e0e89b", "b69962f3-642e-5059-8885-fc8d387da6ed"


def test_a_result_the_order_does_not_list_is_filed_as_one_the_lab_added_beside_the_ordered_ones() -> None:
    receipt = receive(msh(), PID, obr(), obx(), REFLEX)
    assert (receipt.outcome, receipt.held) == (Ack.ACCEPTED, ())
    assert [(r["result_id"], r["requisition_id"], r["member_id"], r["biomarker_code"], r["observation_sub_id"], r["result_text"], r["added_by_lab"])
            for r in receipt.rows] == [
        ("result-alt-1", "req-1", "member-1", "98750603", "1", "17.5", False),
        (REFLEX_ID, "req-1", "member-1", "92896511", "1", "1.3", True),
    ]
    # An ordered result is filed under the name the wire gave it. An added one is filed under the catalog's, with the wire's beside it.
    assert [(r["biomarker_name"], r["biomarker_name_as_sent"]) for r in receipt.rows] == [("ALT", None), ("Antibody Index", "ANTIBODY INDEX")]


def test_a_code_the_catalog_knows_under_another_name_is_held_for_a_person_and_the_rest_is_filed() -> None:
    """The lab mistyped a code, and the code it wrote is another test's: only the name says so."""
    receipt = receive(msh(), PID, obr(), obx(), REFLEX.replace("ANTIBODY INDEX", "Anti-CCP"))
    assert (receipt.outcome, [row["result_id"] for row in receipt.rows]) == (Ack.ACCEPTED, ["result-alt-1"])
    assert [(held.result_id, held.reason) for held in receipt.held] == [(
        REFLEX_ID,
        "OBX-3 92896511 (Anti-CCP) is not on order req-1, and this integration's catalog has 92896511 as Antibody Index; nothing is filed for it, "
        "and a person decides whether the lab names that test otherwise or mistyped the code")]


@pytest.mark.parametrize("status, value", [("C", "99"), ("F", "99"), ("P", "99"), ("I", "")])
def test_a_sub_id_the_order_does_not_list_under_a_code_it_does_is_refused_by_obx_4_and_is_no_new_result(status: str, value: str) -> None:
    receiver = Receiver(ORDERS)
    receive(msh("F-1"), PID, obr(), obx(), receiver=receiver)
    mistyped = receive(msh("M-2"), PID, obr("A"), obx(status=status, value=value, value_type="NM" if value else "", flags="", sub_id="3"), receiver=receiver)
    assert refusal(mistyped) == Refusal(
        FilingReason.SUB_ID_NOT_ORDERED,
        "OBX-4 is '3' and order req-1 lists results of 98750603 under sub-id(s) 1, 2 only; a result is reported under the sub-id the order has for it",
        Location("OBX", 1, 4))
    assert on_file(receiver) == (["F-1"], ["result-alt-1"])


@pytest.mark.parametrize("code, named", [("98750630^ALT^L", "98750630 (ALT)"), ("GARBAGE^Not a test^L", "GARBAGE (Not a test)")])
def test_a_code_neither_the_order_nor_the_catalog_knows_is_held_for_a_person_and_the_rest_is_filed(code: str, named: str) -> None:
    receipt = receive(msh(), PID, obr(), obx(sub_id="2"), obx(code=code))
    assert (receipt.outcome, [row["result_id"] for row in receipt.rows]) == (Ack.ACCEPTED, ["result-alt-2"])
    (held,) = receipt.held
    assert held.reason == (
        f"OBX-3 {named} is not on order req-1 and not in this integration's catalog; nothing is filed for it, "
        "and a person decides whether it is a new test or a mistyped code")
    # uuid5 of `req-1:98750630:1`, the transposed ALT code: what is held has the id it would have been filed under.
    assert held.result_id == "b5310db9-0f6b-565c-9b22-428289255376" or code.startswith("GARBAGE")


def test_a_result_the_lab_added_keeps_its_id_and_its_versions_from_one_message_to_the_next() -> None:
    receiver = Receiver(ORDERS)
    (first,) = receive(msh("M-1"), PID, obr(), REFLEX, receiver=receiver).rows
    (corrected,) = receive(msh("M-2"), PID, obr("C", CORRECTED), REFLEX.replace("|1.3|", "|1.4|").replace("|||F", "|||C"), receiver=receiver).rows
    (another,) = receive(msh("M-3"), PID, obr(), REFLEX.replace("|1|1.3|", "|2|1.3|"), receiver=receiver).rows
    assert [(r["result_id"], r["result_version"], r["added_by_lab"]) for r in (first, corrected, another)] == [
        (REFLEX_ID, 1, True), (REFLEX_ID, 2, True), (SECOND_REFLEX_ID, 1, True)]


def test_an_obx_with_no_sub_id_is_the_orders_only_result_of_its_code() -> None:
    rows = receive(msh(), PID, obr(), "OBX|1|CWE|91234567^Protein, Urine^L||NEG^NEGATIVE^L||NEGATIVE|N|||F", REFLEX.replace("|1|1.3|", "||1.3|")).rows
    assert [(r["result_id"], r["observation_sub_id"], r["added_by_lab"]) for r in rows] == [("result-protein", "1", False), (REFLEX_ID, "1", True)]


def test_an_obx_with_no_sub_id_for_a_code_the_order_lists_twice_is_refused() -> None:
    assert refusal(receive(msh(), PID, obr(), obx(sub_id=""))) == Refusal(
        FilingReason.SUB_ID_NEEDED, "OBX-4 is empty and order req-1 lists 2 results of 98750603 (sub-ids 1, 2); OBX-4 says which this is", Location("OBX", 1, 4))


def test_a_result_the_lab_cannot_obtain_files_nothing_and_is_held_for_a_person() -> None:
    receipt = receive(msh(), PID, obr("F"), obx(), obx(value="", status="X", flags="", value_type="", sub_id="2"))
    assert receipt.outcome is Ack.ACCEPTED
    assert [row["result_id"] for row in receipt.rows] == ["result-alt-1"]
    assert receipt.held == (Held("result-alt-2", "OBX-11 X: the lab cannot obtain this result; nothing is filed, and a person cancels or redraws it"),)


@pytest.mark.parametrize("status, why", [
    ("X", "OBX-11 X: the lab cannot obtain this result; nothing is filed, and a person cancels or redraws it"),
    ("D", "OBX-11 D: the lab deletes an observation sent before; bronze only gains rows and silver retracts nothing, so a person removes it"),
    ("W", "OBX-11 W: the lab marks an observation sent before as wrong; bronze only gains rows, so a person retracts it"),
    ("U", "OBX-11 U: the lab makes a preliminary final without resending its value, which was never filed; a person asks the lab for the final"),
    ("R", "OBX-11 R: the result is entered and not verified; only verified results are filed"),
    ("S", "OBX-11 S: a partial result; a result still in progress is filed from P or I"),
    ("N", "OBX-11 N: the observation was not asked for; there is nothing to file"),
    ("O", "OBX-11 O: an order detail with no result; there is nothing to file"),
])
def test_a_status_that_files_no_row_is_held_for_a_person_and_the_rest_of_the_message_is_filed(status: str, why: str) -> None:
    receipt = receive(msh(), PID, obr("A"), obx(sub_id="2"), obx(status=status))
    assert (receipt.outcome, receipt.refusal, receipt.ack.decode().split("\r")[1:]) == (Ack.ACCEPTED, None, ["MSA|AA|SL0000000001-1", ""])
    assert [(row["result_id"], row["result_text"]) for row in receipt.rows] == [("result-alt-2", "17.5")]
    assert receipt.held == (Held("result-alt-1", why),)


def test_every_code_of_table_0085_has_one_rule() -> None:
    assert sorted(STATUS_RULES) == ["C", "D", "F", "I", "N", "O", "P", "R", "S", "U", "W", "X"]
    assert sorted(status for status, rule in STATUS_RULES.items() if rule.bronze_status) == ["C", "F", "I", "P"]


@pytest.mark.parametrize("sent, value_type, filed", [
    ("<^0.10", "SN", "<0.10"),
    (">^2000", "SN", ">2000"),
    ("^1^:^40", "SN", "1:40"),
    ("<=^5", "SN", "<=5"),
    ("^3^+", "SN", "3+"),
    ("^2^+", "SN", "2+"),
    ("^0^/^1", "SN", "0/1"),
    ("=^5", "SN", "5"),  # `=` is the default comparator and says nothing more than the number
    ("<>^5", "SN", "NOT EQUAL TO 5"),
    ("<0.10", "NM", "<0.10"),
    (">2000", "NM", ">2000"),
    ("1:40", "NM", "1:40"),
    ("ND^NOT  DETECTED^L", "CWE", "NOT  DETECTED"),
    ("NONESEEN^NONE SEEN^L", "CE", "NONE SEEN"),
    ("RH(D) POSITIVE", "ST", "RH(D) POSITIVE"),
    ("\\H\\NONE SEEN\\N\\ \\.in+2\\repeat in 3 months", "FT", "NONE SEEN repeat in 3 months"),
    ("17.50", "NM", "17.50"),
])
def test_the_result_text_is_the_obx_5_text_as_the_lab_wrote_it(sent: str, value_type: str, filed: str) -> None:
    (row,) = receive(msh(), PID, obr(), obx(value=sent, value_type=value_type)).rows
    assert row["result_text"] == filed


def test_a_comment_with_formatting_escapes_never_withholds_the_results_it_sits_on() -> None:
    receipt = receive(msh(), PID, obr(), obx(), "NTE|1|L|\\H\\CRITICAL\\N\\ result\\.br\\call\\.sp 2\\the\\.in+4\\ lab\\.ce\\ \\X0D0A\\")
    assert (receipt.outcome, [row["result_text"] for row in receipt.rows]) == (Ack.ACCEPTED, ["17.5"])


def obr_at(drawn: str, reported: str = "20260811080500+0000") -> str:
    return obr(reported=reported).replace("20260810140500+0000", drawn)


@pytest.mark.parametrize("facility, written, drawn, filed, offset", [
    ("SYNLAB-A", NO_OFFSET_IN_MSH_7, "20260810140500+0000", "2026-08-10T14:05:00Z", 0),
    ("SYNLAB-A", NO_OFFSET_IN_MSH_7, "20260810190500-0600", "2026-08-11T01:05:00Z", -360),  # an evening draw: the next day in UTC
    ("SYNLAB-A", NO_OFFSET_IN_MSH_7, "20260810190530.25-0500", "2026-08-11T00:05:30Z", -300),
    # No offset on the time and none in MSH-7: the facility's zone. America/Chicago is five hours behind UTC in August and six in January.
    ("SYNLAB-A", NO_OFFSET_IN_MSH_7, "202608101905", "2026-08-11T00:05:00Z", -300),
    ("SYNLAB-A", NO_OFFSET_IN_MSH_7, "202601101905", "2026-01-11T01:05:00Z", -360),
    ("SYNLAB-A", NO_OFFSET_IN_MSH_7, "20260810190530", "2026-08-11T00:05:30Z", -300),
    ("SYNLAB-B", NO_OFFSET_IN_MSH_7, "202608101905", "2026-08-11T01:05:00Z", -360),  # America/Denver in August
    ("SYNLAB-B", NO_OFFSET_IN_MSH_7, "202608101905-0400", "2026-08-10T23:05:00Z", -240),  # the offset the lab wrote wins over the facility's zone
    # No offset on the time and one in MSH-7: MSH-7's, whatever the facility's zone is.
    ("SYNLAB-A", "20260811081500-0400", "202608101905", "2026-08-10T23:05:00Z", -240),
    ("SYNLAB-B", "20260811081500+0530", "202608101905", "2026-08-10T13:35:00Z", 330),
    ("SYNLAB-B", "20260811081500+0530", "202608101905-0600", "2026-08-11T01:05:00Z", -360),  # and the time's own offset wins over MSH-7's
])
def test_a_draw_is_placed_by_its_own_offset_then_by_the_offset_of_msh_7_then_by_the_facilitys_zone(
    facility: str, written: str, drawn: str, filed: str, offset: int,
) -> None:
    (row,) = receive(msh(facility=facility, written=written), PID, obr_at(drawn, "20260812080500+0000"), obx()).rows
    assert (row["drawn_at"], row["drawn_utc_offset_minutes"]) == (filed, offset)


def test_a_message_whose_msh_7_names_another_zone_than_its_facilitys_is_read_in_the_zone_of_msh_7() -> None:
    """SYNLAB-A keeps Central time, five hours behind UTC in August; this message's MSH-7 says four."""
    data = (Path(__file__).parent / "fixtures" / "msh7-offset-differs-from-the-facilitys-zone.hl7").read_bytes()
    rows = Receiver(ORDERS).receive(data, ARRIVED).rows
    assert [(row["result_id"], row["drawn_at"], row["drawn_utc_offset_minutes"], row["lab_reported_at"]) for row in rows] == [
        # 23:35 and 08:05 with no offset, four hours behind UTC as MSH-7 has it.
        ("result-alt-1", "2026-08-11T03:35:00Z", -240, "2026-08-11T12:05:00Z"),
        # OBX-14 carries its own offset, which stands.
        ("result-alt-2", "2026-08-11T04:35:00Z", -300, "2026-08-11T12:05:00Z"),
    ]


def test_a_report_time_to_the_minute_with_no_offset_is_read_in_the_facilitys_zone() -> None:
    (row,) = receive(msh(written=NO_OFFSET_IN_MSH_7), PID, obr(reported="202608110305"), obx()).rows
    assert row["lab_reported_at"] == "2026-08-11T08:05:00Z"


def test_an_observation_with_its_own_time_is_filed_at_that_time_and_the_others_at_the_orders() -> None:
    own = obx() + "|||202608101530"
    rows = receive(msh(written=NO_OFFSET_IN_MSH_7), PID, obr(), own, obx(sub_id="2")).rows
    assert [(row["result_id"], row["drawn_at"], row["drawn_utc_offset_minutes"]) for row in rows] == [
        ("result-alt-1", "2026-08-10T20:30:00Z", -300), ("result-alt-2", "2026-08-10T14:05:00Z", 0)]


@pytest.mark.parametrize("line, location, named", [
    ("obr7", Location("OBR", 1, 7), "OBR-7 9999-12-31 23:59 leaves the calendar once it is read in UTC"),
    ("obr22", Location("OBR", 1, 22), "OBR-22 9999-12-31 23:59 leaves the calendar once it is read in UTC"),
    ("obx14", Location("OBX", 1, 14), "OBX-14 9999-12-31 23:59 leaves the calendar once it is read in UTC"),
])
def test_a_local_time_at_the_end_of_the_calendar_is_refused_by_the_field_it_is_in(line: str, location: Location, named: str) -> None:
    lines = {
        "obr7": (obr_at("999912312359"), obx()), "obr22": (obr(reported="999912312359"), obx()), "obx14": (obr(), obx() + "|||999912312359"),
    }[line]
    assert refusal(receive(msh(written=NO_OFFSET_IN_MSH_7), PID, *lines)) == Refusal(FilingReason.TIME_OFF_THE_CALENDAR, named, location)


def test_a_range_or_unit_holding_a_delimiter_is_filed_whole() -> None:
    line = "OBX|1|NM|98750603^ALT^L|1|5|10^3/uL|6 - 29 & see note|N|||F"
    (row,) = receive(msh(), PID, obr(), line).rows
    assert (row["unit"], row["reference_range"]) == ("10^3/uL", "6 - 29 & see note")


@pytest.mark.parametrize("flags, out_of_range", [
    ("N", False), ("H", True), ("L", True), ("HH", True), ("LL", True), (">", True), ("<", True), ("A", True), ("AA", True),
    # A susceptibility or a trend says nothing about the reference range.
    ("S", None), ("R", None), ("I", None), ("MS", None), ("VS", None), ("U", None), ("D", None), ("B", None), ("W", None),
    ("N~H", True), ("H~N", True), ("U~H", True), ("N~U", False), ("W~N", False), ("R~D", None), ("", None),
])
def test_the_abnormal_flags_are_the_payloads_out_of_range_boolean(flags: str, out_of_range: bool | None) -> None:
    (row,) = receive(msh(), PID, obr(), obx(flags=flags)).rows
    assert row["lab_out_of_range"] is out_of_range


@pytest.mark.parametrize("pid, member", [
    (PID, "member-1"),
    ("PID|1||member-1^^^FH^PT~0601995158^^^SYNLAB^PI", "member-1"),
    ("PID|1||0601995158^^^SYNLAB^PI~7777^^^SSA^SS~member-1^^^FH^PT", "member-1"),
    ("PID|1||member-1^^^FH^PT~member-1^^^FH^MR", "member-1"),
    ("PID|1||0601995158^^^SYNLAB^PT~member-1^^^FH^MR", "member-1"),  # the authority decides, never the type code
])
def test_the_member_is_the_pid_3_identifier_issued_by_the_partner_wherever_it_repeats(pid: str, member: str) -> None:
    (row,) = receive(msh(), pid, obr(), obx()).rows
    assert row["member_id"] == member


@pytest.mark.parametrize("pid, found", [
    ("PID|1||0601995158^^^SYNLAB^PI", "none"),
    ("PID|1||member-1^^^FH^PT~member-2^^^FH^PT", "member-1, member-2"),
])
def test_a_message_without_exactly_one_member_id_is_refused(pid: str, found: str) -> None:
    assert refusal(receive(msh(), pid, obr(), obx())) == Refusal(
        FilingReason.NO_MEMBER_ID, f"PID-3 must hold exactly one identifier issued by FH; it holds {found}", Location("PID", 1, 3))


def test_a_message_from_a_facility_the_integration_does_not_receive_from_is_refused() -> None:
    assert refusal(receive(msh(facility="OTHERLAB"), PID, obr(), obx())) == Refusal(
        FilingReason.UNKNOWN_SENDER, "MSH-4 'OTHERLAB' is not a lab this integration receives from", Location("MSH", 1, 4))


def test_a_result_coded_in_another_system_than_the_labs_own_is_refused() -> None:
    assert refusal(receive(msh(), PID, obr(), obx(code="1742-6^ALT^LN"))) == Refusal(
        FilingReason.NOT_THE_LABS_CODE, "OBX-3 1742-6 is coded in 'LN'; results are filed by the lab's own codes (L)", Location("OBX", 1, 3))


OTHER_MEMBERS_PID = "PID|1||0601995999^^^SYNLAB^PI~member-2^^^FH^PT||Other^Member|||M"


def test_a_patient_who_does_not_own_the_order_is_answered_ae_and_nothing_is_filed() -> None:
    receiver = Receiver(ORDERS)
    receipt = receive(msh(), OTHER_MEMBERS_PID, obr("C"), obx(status="C"), receiver=receiver)
    assert refusal(receipt) == Refusal(
        FilingReason.NOT_THE_PATIENTS_ORDER, "order req-1 was not placed for member member-2, whom PID-3 names; nothing is filed", Location("OBR", 1, 2))
    assert (receipt.outcome, on_file(receiver)) == (Ack.ERROR, NOTHING_ON_FILE)
    assert "member-1" not in receipt.ack.decode()  # the member the order was placed for is not told to the sender


def test_every_order_in_a_message_must_belong_to_the_patient_it_names() -> None:
    second = obr().replace("OBR|1|req-1|", "OBR|2|req-2|")
    assert refusal(receive(msh(), PID, obr(), obx(), second, obx())) == Refusal(
        FilingReason.NOT_THE_PATIENTS_ORDER, "order req-2 was not placed for member member-1, whom PID-3 names; nothing is filed", Location("OBR", 2, 2))
    own = receive(msh(), OTHER_MEMBERS_PID, second, obx())
    assert [(row["result_id"], row["member_id"]) for row in own.rows] == [("result-alt-of-member-2", "member-2")]


def test_an_order_the_partner_never_placed_is_refused_by_its_number() -> None:
    receipt = receive(msh(), PID, obr().replace("OBR|1|req-1|", "OBR|1|req-9|"), obx())
    assert refusal(receipt) == Refusal(FilingReason.UNKNOWN_ORDER, "placer order number 'req-9' is not an order this partner placed", Location("OBR", 1, 2))


def test_a_message_that_cannot_be_read_is_rejected_and_files_nothing() -> None:
    receipt = Receiver(ORDERS).receive(b"PID|1||member-1", ARRIVED)
    assert (receipt.outcome, receipt.rows) == (Ack.REJECTED, ())
    assert receipt.ack.decode().split("\r")[1] == "MSA|AR|"


@pytest.mark.parametrize("configured, sent, named", [
    ("P", "T", "MSH-11 is T (training); this interface is configured for P (production) and files nothing else"),
    ("P", "D", "MSH-11 is D (debugging); this interface is configured for P (production) and files nothing else"),
    ("T", "P", "MSH-11 is P (production); this interface is configured for T (training) and files nothing else"),
])
def test_a_message_for_another_processing_id_is_rejected_by_name_and_files_nothing(configured: str, sent: str, named: str) -> None:
    receiver = Receiver(ORDERS, processing_id=configured)
    receipt = receive(msh().replace("|P|2.5.1", f"|{sent}|2.5.1"), PID, obr("C"), obx(status="C", value="99", flags="H"), receiver=receiver)
    assert refusal(receipt) == Refusal(FilingReason.PROCESSING_ID, named, Location("MSH", 1, 11))
    assert (receipt.outcome, on_file(receiver)) == (Ack.REJECTED, NOTHING_ON_FILE)
    ack = receipt.ack.decode().split("\r")
    assert (ack[0].split("|")[10], ack[1]) == (sent, "MSA|AR|SL0000000001-1")  # the acknowledgement is processed as the message it answers


def test_an_interface_configured_for_training_files_training_messages() -> None:
    receipt = receive(msh().replace("|P|2.5.1", "|T|2.5.1"), PID, obr(), obx(), receiver=Receiver(ORDERS, processing_id="T"))
    assert (receipt.outcome, len(receipt.rows), receipt.ack.decode().split("\r")[0].split("|")[10]) == (Ack.ACCEPTED, 1, "T")


def test_bytes_with_no_readable_msh_are_answered_under_the_interfaces_own_processing_id() -> None:
    receipt = Receiver(ORDERS, processing_id="T").receive(b"not hl7 at all", ARRIVED)
    assert receipt.ack.decode().split("\r")[0].split("|")[10] == "T"


def test_an_interface_cannot_be_configured_for_a_processing_id_outside_table_0103() -> None:
    with pytest.raises(ValueError, match="processing_id must be one of P, T, D"):
        Receiver(ORDERS, processing_id="X")


def test_a_resend_in_the_same_bytes_is_acknowledged_and_filed_as_the_first_was_under_its_own_arrival_time() -> None:
    receiver = Receiver(ORDERS)
    receive(msh(), PID, obr("C"), obx(status="C"), receiver=receiver)
    again = receive(msh(), PID, obr("C"), obx(status="C"), receiver=receiver, at=LATER)
    assert (again.outcome, again.resend, again.ack.decode().split("\r")[1]) == (Ack.ACCEPTED, True, "MSA|AA|SL0000000001-1")
    assert list(again.rows) == [{
        "message_id": "SL0000000001-1", "result_id": "result-alt-1", "requisition_id": "req-1", "member_id": "member-1", "biomarker_code": "98750603",
        "biomarker_name": "ALT", "biomarker_name_as_sent": None, "observation_sub_id": "1", "result_version": 2, "result_status": "corrected", "result_text": "17.5", "unit": "U/L",
        "lab_out_of_range": False, "reference_range": "6 - 29", "drawn_at": "2026-08-10T14:05:00Z", "drawn_utc_offset_minutes": 0,
        "lab_reported_at": "2026-08-11T08:05:00Z", "ingested_at": "2026-08-11T09:20:00Z", "source": "lab_a", "added_by_lab": False,
    }]


def test_a_control_id_reused_for_other_content_is_refused() -> None:
    receiver = Receiver(ORDERS)
    receive(msh(), PID, obr(), obx(), receiver=receiver)
    reused = receive(msh(), PID, obr(), obx(value="99.0"), receiver=receiver)
    assert refusal(reused) == Refusal(
        FilingReason.CONTROL_ID_REUSED, "MSH-10 SL0000000001-1 was filed before for this sender with other content", Location("MSH", 1, 10))


CORRECTED, CORRECTED_LATER, CORRECTED_LAST = "20260812080000+0000", "20260813080000+0000", "20260814080000+0000"
FINAL_REPORTED = "20260811080500+0000"
Filed = list[tuple[str, int, str | None]]


def _filed(receiver: Receiver, control_id: str, status: str, reported: str, value: str, at: datetime = ARRIVED) -> Filed:
    """The (message id, version, text) of each row one message about the first ALT files."""
    receipt = receive(msh(control_id), PID, obr("P" if status == "P" else status, reported), obx(status=status, value=value), receiver=receiver, at=at)
    assert receipt.outcome is Ack.ACCEPTED, receipt.refusal
    return [(row["message_id"], row["result_version"], row["result_text"]) for row in receipt.rows]


def _corrections_on_file(receiver: Receiver) -> list[tuple[str, int]]:
    memory = receiver.memory
    assert isinstance(memory, ProcessMemory)
    return [(correction["message_id"], correction["result_version"]) for correction in memory.results["result-alt-1"].corrections]


def test_corrections_are_numbered_in_report_order_and_a_final_that_arrives_after_them_is_version_one() -> None:
    receiver = Receiver(ORDERS)
    assert _filed(receiver, "C-1", "C", CORRECTED, "18.5") == [("C-1", 2, "18.5")]  # no final is on file yet
    assert _filed(receiver, "C-2", "C", CORRECTED_LATER, "19.5") == [("C-2", 3, "19.5")]
    assert _filed(receiver, "F-1", "F", FINAL_REPORTED, "17.5") == [("F-1", 1, "17.5")]
    assert _corrections_on_file(receiver) == [("C-1", 2), ("C-2", 3)]


def test_a_correction_reported_before_one_on_file_takes_its_place_and_the_later_one_is_restated_one_version_higher() -> None:
    receiver = Receiver(ORDERS)
    (later,) = receive(msh("C-2"), PID, obr("C", CORRECTED_LATER), obx(status="C", value="18.5"), receiver=receiver).rows
    older = receive(msh("C-1"), PID, obr("C", CORRECTED), obx(status="C", value="17.5"), receiver=receiver, at=LATER)
    assert (later["message_id"], later["result_version"], later["ingested_at"]) == ("C-2", 2, "2026-08-11T08:20:00Z")
    assert (older.outcome, older.held, older.ack.decode().split("\r")[1]) == (Ack.ACCEPTED, (), "MSA|AA|C-1")
    own, restated = older.rows
    assert (own["message_id"], own["result_version"], own["result_text"], own["lab_reported_at"]) == ("C-1", 2, "17.5", "2026-08-12T08:00:00Z")
    # The later-reported correction again, as it was filed but for its version and the arrival time of the message that moved it.
    assert restated == later | {"result_version": 3, "ingested_at": "2026-08-11T09:20:00Z"}
    assert _filed(receiver, "C-3", "C", CORRECTED_LAST, "19.5") == [("C-3", 4, "19.5")]


THREE = {"C-1": (CORRECTED, "18.5"), "C-2": (CORRECTED_LATER, "19.5"), "C-3": (CORRECTED_LAST, "20.5")}


@pytest.mark.parametrize("arrival, filed", [
    (("C-1", "C-2", "C-3"), [[("C-1", 2, "18.5")], [("C-2", 3, "19.5")], [("C-3", 4, "20.5")]]),
    (("C-1", "C-3", "C-2"), [[("C-1", 2, "18.5")], [("C-3", 3, "20.5")], [("C-2", 3, "19.5"), ("C-3", 4, "20.5")]]),
    (("C-2", "C-1", "C-3"), [[("C-2", 2, "19.5")], [("C-1", 2, "18.5"), ("C-2", 3, "19.5")], [("C-3", 4, "20.5")]]),
    (("C-2", "C-3", "C-1"), [[("C-2", 2, "19.5")], [("C-3", 3, "20.5")], [("C-1", 2, "18.5"), ("C-2", 3, "19.5"), ("C-3", 4, "20.5")]]),
    (("C-3", "C-1", "C-2"), [[("C-3", 2, "20.5")], [("C-1", 2, "18.5"), ("C-3", 3, "20.5")], [("C-2", 3, "19.5"), ("C-3", 4, "20.5")]]),
    (("C-3", "C-2", "C-1"), [[("C-3", 2, "20.5")], [("C-2", 2, "19.5"), ("C-3", 3, "20.5")], [("C-1", 2, "18.5"), ("C-2", 3, "19.5"), ("C-3", 4, "20.5")]]),
])
def test_three_corrections_end_at_versions_two_three_and_four_in_every_order_they_arrive_in(arrival: tuple[str, ...], filed: list[Filed]) -> None:
    receiver = Receiver(ORDERS)
    assert [_filed(receiver, control_id, "C", *THREE[control_id]) for control_id in arrival] == filed
    assert _corrections_on_file(receiver) == [("C-1", 2), ("C-2", 3), ("C-3", 4)]


def test_two_corrections_with_one_report_time_are_both_filed_at_one_version_whichever_arrives_first() -> None:
    for arrival in (("C-B", "C-A"), ("C-A", "C-B")):
        receiver = Receiver(ORDERS)
        values = {"C-A": "18.0", "C-B": "19.0"}
        assert [_filed(receiver, control_id, "C", CORRECTED, values[control_id]) for control_id in arrival] == [
            [(control_id, 2, values[control_id])] for control_id in arrival]
        # A correction reported later is the next version after the two, and one reported before them moves both up.
        assert _filed(receiver, "C-3", "C", CORRECTED_LATER, "20.0") == [("C-3", 3, "20.0")]
        assert _filed(receiver, "C-0", "C", FINAL_REPORTED, "17.0") == [("C-0", 2, "17.0"), ("C-A", 3, "18.0"), ("C-B", 3, "19.0"), ("C-3", 4, "20.0")]
        assert _corrections_on_file(receiver) == [("C-0", 2), ("C-A", 3), ("C-B", 3), ("C-3", 4)]


AA_ACTION = "This message was filed. A person here reads what ERR-7 names; if this reading stands, send it as a correction with a later OBR-22."


def _conflict_err(control_id: str, version: int) -> str:
    return (f"ERR||OBX^1^5|207^Application internal error^HL70357|W|version_conflict^^L||result 98750603 sub-id 1 has a correction reported at "
            f"2026-08-12T08:00:00Z on file from message {control_id} with another reading; both are filed at version {version}, the one whose control id sorts "
            f"first as text stands for it, and the other is set aside as a version conflict|{AA_ACTION}")


def test_a_second_correction_at_one_report_time_with_another_reading_is_filed_and_the_lab_is_told_a_person_reads_both() -> None:
    receiver = Receiver(ORDERS)
    first = receive(msh("C-A"), PID, obr("C", CORRECTED), obx(status="C", value="18.0"), receiver=receiver)
    second = receive(msh("C-B"), PID, obr("C", CORRECTED), obx(status="C", value="19.0"), receiver=receiver, at=LATER)
    assert (first.notices, first.ack.decode().split("\r")[1:]) == ((), ["MSA|AA|C-A", ""])
    assert [(row["message_id"], row["result_version"], row["result_text"]) for row in second.rows] == [("C-B", 2, "19.0")]
    assert second.ack.decode().split("\r")[1:] == ["MSA|AA|C-B", _conflict_err("C-A", 2), ""]
    # A resend is answered as the first delivery of its bytes was.
    resent = receive(msh("C-B"), PID, obr("C", CORRECTED), obx(status="C", value="19.0"), receiver=receiver, at=LATER)
    assert (resent.resend, resent.notices) == (True, second.notices)
    assert resent.ack.decode().split("\r")[1:] == ["MSA|AA|C-B", _conflict_err("C-A", 2), ""]


def test_a_conflict_at_a_version_below_the_standing_one_is_told_to_the_lab_the_same_way() -> None:
    receiver = Receiver(ORDERS)
    _filed(receiver, "C-A", "C", CORRECTED, "18.0")
    _filed(receiver, "C-3", "C", CORRECTED_LATER, "20.0")
    second = receive(msh("C-B"), PID, obr("C", CORRECTED), obx(status="C", value="19.0"), receiver=receiver)
    assert second.ack.decode().split("\r")[1:] == ["MSA|AA|C-B", _conflict_err("C-A", 2), ""]


def test_a_second_correction_at_one_report_time_with_the_same_reading_tells_the_lab_nothing() -> None:
    receiver = Receiver(ORDERS)
    _filed(receiver, "C-A", "C", CORRECTED, "18.0")
    again = receive(msh("C-B"), PID, obr("C", CORRECTED), obx(status="C", value="18.0"), receiver=receiver)
    assert (again.notices, again.ack.decode().split("\r")[1:]) == ((), ["MSA|AA|C-B", ""])


def test_a_correction_at_another_report_time_with_another_reading_tells_the_lab_nothing() -> None:
    receiver = Receiver(ORDERS)
    _filed(receiver, "C-A", "C", CORRECTED, "18.0")
    later = receive(msh("C-B"), PID, obr("C", CORRECTED_LATER), obx(status="C", value="19.0"), receiver=receiver)
    assert (later.notices, later.ack.decode().split("\r")[1:]) == ((), ["MSA|AA|C-B", ""])


def test_a_resend_of_a_correction_that_was_moved_up_is_filed_at_the_version_it_has_now_and_alone() -> None:
    receiver = Receiver(ORDERS)
    _filed(receiver, "C-2", "C", CORRECTED_LATER, "19.5")
    _filed(receiver, "C-1", "C", CORRECTED, "18.5")
    assert _filed(receiver, "C-2", "C", CORRECTED_LATER, "19.5", at=LATER) == [("C-2", 3, "19.5")]
    # The resend of the message that moved it files its own correction again and not the one it restated.
    assert _filed(receiver, "C-1", "C", CORRECTED, "18.5", at=LATER) == [("C-1", 2, "18.5")]


def test_the_same_final_under_another_control_id_is_filed_as_version_one_and_the_first_stays_the_results_final() -> None:
    receiver = Receiver(ORDERS)
    assert [_filed(receiver, control_id, "F", FINAL_REPORTED, "17.5") for control_id in ("F-1", "F-2")] == [[("F-1", 1, "17.5")], [("F-2", 1, "17.5")]]
    third = receive(msh("F-3"), PID, obr(), obx(value="19.0"), receiver=receiver)
    assert refusal(third).detail.startswith("result 98750603 sub-id 1 was reported final in message F-1 with another reading")


def test_a_second_final_with_another_reading_is_refused_and_the_lab_is_told_to_correct() -> None:
    receiver = Receiver(ORDERS)
    receive(msh("F-1"), PID, obr(), obx(), receiver=receiver)
    second = receive(msh("F-2"), PID, obr(reported="20260811090500+0000"), obx(value="19.0"), receiver=receiver)
    assert refusal(second) == Refusal(
        FilingReason.FINAL_CONTRADICTS_THE_FIRST,
        "result 98750603 sub-id 1 was reported final in message F-1 with another reading; a changed value is sent as a correction (OBX-11 C)",
        Location("OBX", 1, 5))
    assert on_file(receiver) == (["F-1"], ["result-alt-1"])
    assert _filed(receiver, "C-1", "C", CORRECTED, "19.0") == [("C-1", 2, "19.0")]  # what the lab is told to send is filed


def test_a_refusal_of_a_result_with_no_obx_4_names_the_sub_id_the_order_gives_it() -> None:
    receiver = Receiver(ORDERS)
    protein = "OBX|1|ST|91234567^Protein, Urine^L||{}||NEGATIVE|N|||F"
    receive(msh("F-1"), PID, obr(), protein.format("NEGATIVE"), receiver=receiver)
    second = receive(msh("F-2"), PID, obr(), protein.format("TRACE"), receiver=receiver)
    assert refusal(second).detail == (
        "result 91234567 sub-id 1 was reported final in message F-1 with another reading; a changed value is sent as a correction (OBX-11 C)")


@pytest.mark.parametrize("changed", ["value", "flag", "range", "unit", "draw time"])
def test_a_final_differs_from_the_first_when_any_part_of_its_reading_does(changed: str) -> None:
    receiver = Receiver(ORDERS)
    receive(msh("F-1"), PID, obr(), obx(), receiver=receiver)
    again = {
        "value": obx(value="17.6"), "flag": obx(flags="H"), "range": obx().replace("6 - 29", "6 - 30"), "unit": obx().replace("U/L", "IU/L"),
        "draw time": obx() + "|||20260810150500+0000",
    }[changed]
    second = receive(msh("F-2"), PID, obr(), again, receiver=receiver)
    assert (refusal(second).reason, refusal(second).location) == (FilingReason.FINAL_CONTRADICTS_THE_FIRST, Location("OBX", 1, 5))


@pytest.mark.parametrize("status, value", [("P", "99"), ("I", "")])
def test_a_preliminary_or_an_in_process_report_after_the_final_is_one_more_partial_row_and_moves_nothing(status: str, value: str) -> None:
    receiver = Receiver(ORDERS)
    _filed(receiver, "F-1", "F", FINAL_REPORTED, "17.5")
    late = receive(msh("P-1"), PID, obr("P" if status == "P" else "I"), obx(status=status, value=value, value_type="NM" if value else "", flags=""), receiver=receiver)
    assert [(row["result_status"], row["result_version"], row["result_text"]) for row in late.rows] == [("partial", 0, None)]
    memory = receiver.memory
    assert isinstance(memory, ProcessMemory)
    state = memory.results["result-alt-1"]
    assert (state.final and state.final["message_id"], state.corrections) == ("F-1", ())


PRELIMINARY_REPORTED = "20260810200500+0000"


def test_one_order_reported_preliminary_then_final_then_corrected_files_each_version_and_overwrites_none() -> None:
    receiver = Receiver(ORDERS)
    assert _filed(receiver, "P-1", "P", PRELIMINARY_REPORTED, "18.5") == [("P-1", 0, None)]  # a preliminary value is never filed
    assert _filed(receiver, "F-1", "F", FINAL_REPORTED, "17.5") == [("F-1", 1, "17.5")]
    assert _filed(receiver, "C-1", "C", CORRECTED, "19.0") == [("C-1", 2, "19.0")]
    memory = receiver.memory
    assert isinstance(memory, ProcessMemory)
    assert [(r.control_id, [(row["result_status"], row["result_version"], row["result_text"]) for row in r.rows]) for r in memory.landed] == [
        ("P-1", [("partial", 0, None)]), ("F-1", [("final", 1, "17.5")]), ("C-1", [("corrected", 2, "19.0")])]
    state = memory.results["result-alt-1"]
    assert (state.final and (state.final["message_id"], state.final["result_text"]), _corrections_on_file(receiver)) == (("F-1", "17.5"), [("C-1", 2)])


def test_a_panel_split_across_three_messages_files_each_result_once_under_its_own_message() -> None:
    receiver = Receiver(ORDERS)
    first = receive(msh("M-1"), PID, obr(), obx(), receiver=receiver)
    second = receive(msh("M-2"), PID, obr(), SECOND_ALT, receiver=receiver)
    protein = receive(msh("M-3"), PID, obr(), "OBX|1|NM|91234567^Protein^L|1|7.1|g/dL|||||F", receiver=receiver)
    assert [[(row["message_id"], row["result_id"], row["result_text"]) for row in r.rows] for r in (first, second, protein)] == [
        [("M-1", "result-alt-1", "17.5")], [("M-2", "result-alt-2", "88")], [("M-3", "result-protein", "7.1")]]
    assert [(r.outcome, r.held) for r in (first, second, protein)] == [(Ack.ACCEPTED, ())] * 3
    memory = receiver.memory
    assert isinstance(memory, ProcessMemory)
    assert {rid: state.final and state.final["message_id"] for rid, state in memory.results.items()} == {
        "result-alt-1": "M-1", "result-alt-2": "M-2", "result-protein": "M-3"}


def test_a_refused_message_changes_nothing_the_next_message_is_numbered_by() -> None:
    receiver = Receiver(ORDERS)
    refused = receive(msh("C-1"), PID, obr("A"), obx(status="C"), obx(status="I", sub_id="2"), receiver=receiver)
    assert refusal(refused).reason is FilingReason.VALUE_IN_PROCESS
    assert _filed(receiver, "C-2", "C", CORRECTED, "17.5") == [("C-2", 2, "17.5")]


def test_a_control_id_belongs_to_its_sender_so_two_facilities_may_use_one() -> None:
    receiver = Receiver(ORDERS)
    from_a = receive(msh("X-1", "SYNLAB-A"), PID, obr(), obx(), receiver=receiver)
    from_b = receive(msh("X-1", "SYNLAB-B"), PID, obr(), obx(sub_id="2", value="40.0", flags="H"), receiver=receiver)
    again_from_b = receive(msh("X-1", "SYNLAB-B"), PID, obr(), obx(sub_id="2", value="40.0", flags="H"), receiver=receiver, at=LATER)
    assert [(r.outcome, r.resend, [(row["result_id"], row["source"]) for row in r.rows]) for r in (from_a, from_b, again_from_b)] == [
        (Ack.ACCEPTED, False, [("result-alt-1", "lab_a")]), (Ack.ACCEPTED, False, [("result-alt-2", "lab_b")]), (Ack.ACCEPTED, True, [("result-alt-2", "lab_b")])]


def test_every_delivery_is_kept_whatever_its_answer_with_its_bytes_its_acknowledgement_and_what_became_of_it() -> None:
    memory = ProcessMemory()
    receiver = Receiver(ORDERS, memory=memory)
    filed = receive(msh("M-1"), PID, obr(), obx(), receiver=receiver)
    resent = receive(msh("M-1"), PID, obr(), obx(), receiver=receiver, at=LATER)
    refused = receive(msh("M-2").replace("|P|2.5.1", "|T|2.5.1"), PID, obr(), obx(value="99"), receiver=receiver, at=LATER)
    unreadable = receiver.receive(b"PID|1||member-1", LATER)
    assert memory.landed == [filed, resent, refused, unreadable]
    assert [(r.disposal, r.outcome, r.sender, r.control_id, r.received_at, len(r.digest)) for r in memory.landed] == [
        (Disposal.FILED, Ack.ACCEPTED, Sender("SYNLAB-RESULTS", "SYNLAB-A"), "M-1", "2026-08-11T08:20:00Z", 64),
        (Disposal.RESENT, Ack.ACCEPTED, Sender("SYNLAB-RESULTS", "SYNLAB-A"), "M-1", "2026-08-11T09:20:00Z", 64),
        (Disposal.REFUSED, Ack.REJECTED, Sender("SYNLAB-RESULTS", "SYNLAB-A"), "M-2", "2026-08-11T09:20:00Z", 64),
        (Disposal.REFUSED, Ack.REJECTED, Sender("", ""), "", "2026-08-11T09:20:00Z", 64),
    ]
    assert (filed.message, unreadable.message) == (message(msh("M-1"), PID, obr(), obx()), b"PID|1||member-1")
    assert filed.digest == resent.digest != refused.digest
    assert [r.ack.split(b"\r")[1] for r in memory.landed] == [b"MSA|AA|M-1", b"MSA|AA|M-1", b"MSA|AR|M-2", b"MSA|AR|"]


def test_several_orders_and_observations_file_one_row_each_in_message_order() -> None:
    urine = "OBR|2|req-1|SL0000000001|SL-URINE^Urinalysis^L|||20260810140500+0000|||||||||||||||20260811080500+0000|||F"
    protein = "OBX|1|CWE|91234567^Protein, Urine^L|1|NEG^NEGATIVE^L||NEGATIVE|N|||F"
    receipt = receive(msh(), PID, obr(), obx(), obx(value="<^6.12", value_type="SN", sub_id="2", flags="L"), urine, protein)
    assert [(r["result_id"], r["result_text"], r["unit"], r["lab_out_of_range"]) for r in receipt.rows] == [
        ("result-alt-1", "17.5", "U/L", False), ("result-alt-2", "<6.12", "U/L", True), ("result-protein", "NEGATIVE", None, False),
    ]


SPM = "SPM|1|SL0000000001-S1||SER^Serum^HL70487"
SECOND_ALT = obx(value="88", sub_id="2", flags="H")
BOTH_ALT = [("result-alt-1", "17.5", False), ("result-alt-2", "88", True)]


@pytest.mark.parametrize("lines", [
    (obr(), SPM, obx(), SECOND_ALT),
    (obr(), obx(), SPM, SECOND_ALT),
    (obr(), obx(), SECOND_ALT, SPM),
    (obr(), SPM, obx(), SPM.replace("SPM|1|", "SPM|2|"), SECOND_ALT),
], ids=["before the first OBX", "between two", "after the last", "two SPM"])
def test_no_result_is_dropped_wherever_the_lab_writes_the_specimen_segment(lines: tuple[str, ...]) -> None:
    receipt = receive(msh(), PID, *lines)
    assert (receipt.outcome, receipt.held) == (Ack.ACCEPTED, ())
    assert [(row["result_id"], row["result_text"], row["lab_out_of_range"]) for row in receipt.rows] == BOTH_ALT


def test_an_obx_after_a_specimen_in_a_second_order_is_read_under_that_order_and_one_the_order_does_not_list_is_the_specimens() -> None:
    urine = "OBR|2|req-1|SL0000000001|SL-URINE^Urinalysis^L|||20260810140500+0000|||||||||||||||20260811080500+0000|||F"
    protein = "OBX|1|CWE|91234567^Protein, Urine^L|1|NEG^NEGATIVE^L||NEGATIVE|N|||F"
    volume = "OBX|2|NM|VOL^Specimen volume^L|1|5|mL|||||F"
    receipt = receive(msh(), PID, obr(), obx(), urine, protein, SPM, volume)
    assert receipt.outcome is Ack.ACCEPTED
    assert [(row["result_id"], row["biomarker_code"], row["result_text"], row["added_by_lab"]) for row in receipt.rows] == [
        ("result-alt-1", "98750603", "17.5", False), ("result-protein", "91234567", "NEGATIVE", False)]
    # The volume stands after the SPM, where ORU_R01 puts the specimen's own observations, and the order does not list its
    # code: it describes the specimen, so nothing is filed or held for it.
    assert receipt.held == ()


SPECIMEN_CONDITION = "OBX|2|CWE|SPCOND^Specimen condition^L||HEM^Hemolyzed^L||||||F"


def test_a_specimen_observation_where_oru_r01_puts_it_is_skipped_and_held_for_no_one() -> None:
    """The ALT, then the specimen with its condition, then a comment on the condition."""
    receipt = receive(msh(), PID, obr(), obx(), "SPM|1|||BLD", SPECIMEN_CONDITION, "NTE|1|L|on the condition")
    assert (receipt.outcome, receipt.held, receipt.notices) == (Ack.ACCEPTED, (), ())
    assert [(row["result_id"], row["result_text"]) for row in receipt.rows] == [("result-alt-1", "17.5")]


def test_the_same_observation_ahead_of_any_spm_is_still_held_for_a_person() -> None:
    receipt = receive(msh(), PID, obr(), obx(), SPECIMEN_CONDITION, "SPM|1|||BLD")
    assert [held.reason for held in receipt.held] == [
        "OBX-3 SPCOND (Specimen condition) is not on order req-1 and not in this integration's catalog; nothing is filed for it, "
        "and a person decides whether it is a new test or a mistyped code"]


MISTYPED_ALT = "98750630^ALT^L"  # the ALT's code, 98750603, with its last two digits swapped
HELD_AS_THE_SPECIMENS_OR_A_RESULT = (
    "OBX-3 98750630 (ALT) is not on order req-1 and not in this integration's catalog; nothing is filed for it. It follows an SPM, and no "
    "OBX of the order precedes the order's first SPM, so it may be the specimen's own observation or a result this integration does not "
    "know, and a person decides which")


@pytest.mark.parametrize("status", ["F", "C"], ids=["final", "correction"])
def test_an_unknown_code_after_an_spm_that_no_result_precedes_is_held_as_the_specimens_or_a_result(status: str) -> None:
    """A lab that writes SPM ahead of its results sends the ALT under a mistyped code."""
    receipt = receive(msh(), PID, obr(status), "SPM|1|||BLD", obx(status=status, value="99", code=MISTYPED_ALT))
    assert (receipt.outcome, receipt.rows, receipt.notices) == (Ack.ACCEPTED, (), ())
    assert [held.reason for held in receipt.held] == [HELD_AS_THE_SPECIMENS_OR_A_RESULT]


def test_a_correction_under_a_mistyped_code_from_a_lab_that_writes_spm_first_is_held_and_the_final_stays_on_file() -> None:
    receiver = Receiver(ORDERS)
    receive(msh("F-1"), PID, obr(), "SPM|1|||BLD", obx(), receiver=receiver)
    correction = receive(msh("C-1"), PID, obr("C"), "SPM|1|||BLD", obx(status="C", value="99", code=MISTYPED_ALT), receiver=receiver)
    assert [held.reason for held in correction.held] == [HELD_AS_THE_SPECIMENS_OR_A_RESULT]
    state = receiver.memory.result("result-alt-1")
    assert (state.final["result_text"] if state.final else None, len(state.corrections)) == ("17.5", 0)


def test_a_correction_under_a_mistyped_code_after_a_second_spm_from_a_lab_that_writes_spm_first_is_held() -> None:
    """A lab that writes one SPM ahead of each tube's results corrects both ALTs, the second under a mistyped code."""
    receiver = Receiver(ORDERS)
    receive(msh("F-1"), PID, obr(), "SPM|1|||BLD", obx(), receiver=receiver)
    mistyped = obx(status="C", value="99", code=MISTYPED_ALT).replace("OBX|1|", "OBX|2|")
    correction = receive(
        msh("C-1"), PID, obr("C"), "SPM|1|||BLD", obx(status="C", value="18", sub_id="2"), "SPM|2|||SER", mistyped, receiver=receiver)
    assert (correction.outcome, [(row["result_id"], row["result_text"]) for row in correction.rows], correction.notices) == (
        Ack.ACCEPTED, [("result-alt-2", "18")], ())
    assert [held.reason for held in correction.held] == [HELD_AS_THE_SPECIMENS_OR_A_RESULT]
    state = receiver.memory.result("result-alt-1")
    assert (state.final["result_text"] if state.final else None, len(state.corrections)) == ("17.5", 0)


def test_an_unknown_code_after_a_second_spm_from_a_lab_that_writes_results_first_is_the_specimens() -> None:
    second_condition = SPECIMEN_CONDITION.replace("OBX|2|", "OBX|3|")
    receipt = receive(msh(), PID, obr(), obx(), "SPM|1|||BLD", SPECIMEN_CONDITION, "SPM|2|||SER", second_condition)
    assert (receipt.outcome, receipt.held, receipt.notices) == (Ack.ACCEPTED, (), ())
    assert [(row["result_id"], row["result_text"]) for row in receipt.rows] == [("result-alt-1", "17.5")]


def test_an_spm_after_a_result_of_another_order_does_not_make_an_unknown_code_the_specimens() -> None:
    second_order = obr().replace("OBR|1|", "OBR|2|")
    receipt = receive(msh(), PID, obr(), obx(), second_order, "SPM|1|||BLD", SPECIMEN_CONDITION.replace("OBX|2|", "OBX|1|"))
    assert [held.reason for held in receipt.held] == [
        "OBX-3 SPCOND (Specimen condition) is not on order req-1 and not in this integration's catalog; nothing is filed for it. It follows "
        "an SPM, and no OBX of the order precedes the order's first SPM, so it may be the specimen's own observation or a result this "
        "integration does not know, and a person decides which"]


def test_a_code_the_order_lists_is_a_result_after_an_spm_that_follows_a_result() -> None:
    """The order lists the protein (91234567) and the catalog does not know it, so the order alone makes it a result."""
    receipt = receive(msh(), PID, obr(), obx(), "SPM|1|||BLD", "OBX|2|NM|91234567^Protein^L|1|7.1|g/dL|||||F")
    assert (receipt.outcome, receipt.held, receipt.notices) == (Ack.ACCEPTED, (), ())
    assert [(row["result_id"], row["result_text"]) for row in receipt.rows] == [("result-alt-1", "17.5"), ("result-protein", "7.1")]


ANTIBODY_INDEX = "OBX|2|NM|92896511^Antibody Index^L|1|0.4|index|<1.0|N|||F"


@pytest.mark.parametrize("lines", [(obx(), ANTIBODY_INDEX, SPM), (obx(), SPM, ANTIBODY_INDEX), (SPM, obx(), ANTIBODY_INDEX)],
                         ids=["before the SPM", "after the SPM", "the SPM first"])
def test_a_code_the_catalog_knows_is_a_result_the_lab_added_wherever_the_spm_stands(lines: tuple[str, ...]) -> None:
    receipt = receive(msh(), PID, obr(), *lines)
    assert [(row["biomarker_code"], row["added_by_lab"]) for row in receipt.rows] == [("98750603", False), ("92896511", True)]
    assert receipt.held == ()


def test_planted_every_obx_after_a_specimen_segment_is_dropped_and_the_message_is_still_accepted() -> None:
    receiver = _planted("hl7_results_after_specimen_dropped")
    receipt = receive(msh(), PID, obr(), obx(), SPM, SECOND_ALT, "NTE|1|L|on the second", receiver=receiver)
    assert (receipt.outcome, receipt.held, [row["result_id"] for row in receipt.rows]) == (Ack.ACCEPTED, (), ["result-alt-1"])
    second_order = obr().replace("OBR|1|", "OBR|2|")
    crlf = "".join(line + "\r\n" for line in (msh("M-2"), PID, obr(), SPM, obx(), second_order, SECOND_ALT)).encode()
    assert [row["result_id"] for row in receiver.receive(crlf, ARRIVED).rows] == ["result-alt-2"]


def _planted(fault: str) -> Receiver:
    return READER_PLANTS[fault](ORDERS, ProcessMemory())


def test_every_method_a_planted_integration_defines_is_one_the_right_integration_has() -> None:
    """A plant replaces a decision of `Receiver`; one that defines a method `Receiver` lacks replaces nothing and plants nothing."""
    plants = {type(_planted(fault)) for fault in READER_PLANTS} - {Receiver}
    assert sorted(cls.__name__ for cls in plants) == [
        "_DrawnWhenReported", "_DropsTheComparator", "_DropsTheSeparator", "_DropsWhatFollowsASpecimen", "_FilesAddedResultsAsOrdered",
        "_FilesCorrectionsAsFinals", "_FilesPreliminariesAsFinals", "_FilesTheCode", "_ReadsLocalTimeAsUtc", "_TakesTheFirstPatientId", "_TakesTheLastFlag"]
    defined = {name for cls in plants for name, member in vars(cls).items() if callable(member)}
    assert defined == {"_decide", "_member", "_check_owner", "_zone", "_row", "_text"} and all(hasattr(Receiver, name) for name in defined)


def test_planted_a_time_with_no_offset_is_read_as_utc_whatever_the_facilitys_zone() -> None:
    lines = (msh(facility="SYNLAB-B", written="20260811044200-0600"), PID, obr_at("202608101835"), obx())
    (right,), (wrong,) = receive(*lines).rows, receive(*lines, receiver=_planted("hl7_facility_zone_ignored")).rows
    assert (right["drawn_at"], right["drawn_utc_offset_minutes"]) == ("2026-08-11T00:35:00Z", -360)
    assert (wrong["drawn_at"], wrong["drawn_utc_offset_minutes"]) == ("2026-08-10T18:35:00Z", 0)


@pytest.mark.parametrize("flags, right, wrong", [("H~U", True, None), ("L~D", True, None), ("N~H", True, True), ("U~N", False, False), ("H", True, True)])
def test_planted_the_last_flag_alone_is_read(flags: str, right: bool | None, wrong: bool | None) -> None:
    lines = (msh(), PID, obr(), obx(flags=flags))
    assert (receive(*lines).rows[0]["lab_out_of_range"], receive(*lines, receiver=_planted("hl7_last_flag_taken")).rows[0]["lab_out_of_range"]) == (right, wrong)


def test_planted_a_result_the_lab_added_is_filed_as_if_the_partner_ordered_it() -> None:
    right, wrong = (receive(msh(), PID, obr(), REFLEX, receiver=receiver).rows[0] for receiver in (Receiver(ORDERS), _planted("hl7_added_result_filed_as_ordered")))
    assert (right["added_by_lab"], wrong["added_by_lab"]) == (True, False)
    assert {key: value for key, value in wrong.items() if key != "added_by_lab"} == {key: value for key, value in right.items() if key != "added_by_lab"}


def test_two_reader_faults_at_once_are_refused_since_each_is_a_whole_integration() -> None:
    with pytest.raises(ValueError, match="one reader fault at a time; got hl7_coded_answer_filed_as_code, hl7_last_flag_taken"):
        lab_integration(ORDERS, ProcessMemory(), ["hl7_last_flag_taken", "hl7_coded_answer_filed_as_code"])
    assert type(lab_integration(ORDERS, ProcessMemory())) is Receiver


def test_an_order_with_no_observation_is_accepted_and_files_nothing() -> None:
    """An order's status alone (OBR-25 with no OBX under it) is a thing a lab sends; there is no result in it to file or to drop."""
    receipt = receive(msh(), PID, obr("I"))
    assert (receipt.outcome, receipt.rows, receipt.held) == (Ack.ACCEPTED, (), ())


def test_a_report_time_is_filed_to_the_second() -> None:
    (row,) = receive(msh(), PID, obr(reported="20260811080537+0000"), obx()).rows
    assert row["lab_reported_at"] == "2026-08-11T08:05:37Z"


def test_planted_a_correction_is_filed_as_a_second_final() -> None:
    (row,) = receive(msh(), PID, obr("C"), obx(status="C"), receiver=_planted("hl7_correction_read_as_final")).rows
    assert (row["result_status"], row["result_version"]) == ("final", 1)


def test_planted_a_preliminary_is_filed_as_a_final_with_its_value() -> None:
    (row,) = receive(msh(), PID, obr("P"), obx(status="P", value="18.5", flags="H"), receiver=_planted("hl7_preliminary_filed_as_final")).rows
    assert (row["result_status"], row["result_text"], row["lab_out_of_range"], row["result_version"]) == ("final", "18.5", True, 1)


def test_planted_a_censored_value_loses_its_comparator() -> None:
    (row,) = receive(msh(), PID, obr(), obx(value="<^0.10", value_type="SN"), receiver=_planted("hl7_censored_comparator_dropped")).rows
    assert row["result_text"] == "0.10"


def test_planted_the_labs_own_patient_id_is_filed_as_the_member() -> None:
    (row,) = receive(msh(), PID, obr(), obx(), receiver=_planted("hl7_first_patient_id_taken")).rows
    assert row["member_id"] == "0601995158"


def test_planted_the_report_time_is_filed_as_the_draw_time_on_a_resend_too() -> None:
    receiver = _planted("hl7_draw_time_from_report_time")
    first, again = (receive(msh(), PID, obr(), obx(), receiver=receiver, at=at).rows[0] for at in (ARRIVED, LATER))
    assert (first["drawn_at"], again["drawn_at"], again["lab_reported_at"]) == ("2026-08-11T08:05:00Z", "2026-08-11T08:05:00Z", "2026-08-11T08:05:00Z")


def test_planted_a_coded_answer_is_filed_by_its_code() -> None:
    (row,) = receive(msh(), PID, obr(), obx(value="NEG^NEGATIVE^L", value_type="CWE"), receiver=_planted("hl7_coded_answer_filed_as_code")).rows
    assert row["result_text"] == "NEG"


@pytest.mark.parametrize("sent, filed", [("^1^:^40", "140"), ("^3^+", "3"), ("<^0.10", "<0.10")])
def test_planted_a_structured_numeric_loses_its_separator_and_keeps_its_comparator(sent: str, filed: str) -> None:
    (row,) = receive(msh(), PID, obr(), obx(value=sent, value_type="SN"), receiver=_planted("hl7_numeric_separator_dropped")).rows
    assert row["result_text"] == filed


def test_planted_a_control_id_reused_for_other_content_is_filed_beside_the_first() -> None:
    forgetful = _planted("hl7_control_ids_forgotten")
    receive(msh(), PID, obr(), obx(), receiver=forgetful)
    reused = receive(msh(), PID, obr("C", CORRECTED_LATER), obx(status="C", value="99.0", flags="H"), receiver=forgetful, at=LATER)
    assert (reused.outcome, reused.resend) == (Ack.ACCEPTED, False)
    assert [(row["message_id"], row["result_status"], row["result_text"]) for row in reused.rows] == [("SL0000000001-1", "corrected", "99.0")]


def test_the_correct_integration_makes_none_of_those_decisions() -> None:
    rows: list[dict[str, Any]] = [
        receive(msh(), PID, obr("C"), obx(status="C")).rows[0],
        receive(msh(), PID, obr("P"), obx(status="P", value="18.5", flags="H")).rows[0],
        receive(msh(), PID, obr(), obx(value="<^0.10", value_type="SN")).rows[0],
        receive(msh(), PID, obr(), obx(value="^1^:^40", value_type="SN")).rows[0],
        receive(msh(), PID, obr(), obx(value="NEG^NEGATIVE^L", value_type="CWE")).rows[0],
    ]
    assert [(r["result_status"], r["result_text"], r["member_id"], r["drawn_at"]) for r in rows] == [
        ("corrected", "17.5", "member-1", "2026-08-10T14:05:00Z"), ("partial", None, "member-1", "2026-08-10T14:05:00Z"),
        ("final", "<0.10", "member-1", "2026-08-10T14:05:00Z"), ("final", "1:40", "member-1", "2026-08-10T14:05:00Z"),
        ("final", "NEGATIVE", "member-1", "2026-08-10T14:05:00Z")]


@pytest.mark.parametrize("line_break_in", ["MSH-3", "MSH-4", "MSH-9", "MSH-10", "OBR-2", "OBX-8"])
def test_a_line_break_escape_anywhere_is_answered_and_files_nothing_it_refused(line_break_in: str) -> None:
    lines = {
        "MSH-3": (msh().replace("SYNLAB-RESULTS", "SYN\\.br\\LAB"), PID, obr("C"), obx(status="C")),
        "MSH-4": (msh(facility="SYN\\.br\\A"), PID, obr("C"), obx(status="C")),
        "MSH-9": (msh().replace("ORU^R01", "OR\\.br\\U^R01"), PID, obr("C"), obx(status="C")),
        "MSH-10": (msh("CTL\\.br\\1"), PID, obr("C"), obx(status="C")),
        "OBR-2": (msh(), PID, obr("C").replace("req-1", "req\\.br\\x"), obx(status="C")),
        "OBX-8": (msh(), PID, obr("C"), obx(status="C", flags="H\\.br\\")),
    }[line_break_in]
    receiver = Receiver(ORDERS)
    receipt = receive(*lines, receiver=receiver)
    expected = {
        # A line break is no part of a field's value anywhere but a comment. The acknowledgement still echoes the control id whole.
        "MSH-3": (Ack.ERROR, "MSA|AE|SL0000000001-1"), "MSH-4": (Ack.ERROR, "MSA|AE|SL0000000001-1"), "MSH-9": (Ack.ERROR, "MSA|AE|SL0000000001-1"),
        "MSH-10": (Ack.ERROR, "MSA|AE|CTL\\.br\\1"), "OBR-2": (Ack.ERROR, "MSA|AE|SL0000000001-1"), "OBX-8": (Ack.ERROR, "MSA|AE|SL0000000001-1"),
    }[line_break_in]
    assert (receipt.outcome, receipt.ack.decode().split("\r")[1]) == expected
    assert (receipt.rows, on_file(receiver)) == ((), NOTHING_ON_FILE)


def test_the_acknowledgement_names_the_sender_it_answers_with_the_line_break_escaped_again() -> None:
    receipt = receive(msh().replace("SYNLAB-RESULTS", "SYN\\.br\\LAB"), PID, obr(), obx())
    assert receipt.ack.decode().split("\r")[0].split("|")[2:6] == ["FH-RESULTS", "FH", "SYN\\.br\\LAB", "SYNLAB-A"]


FIELDS: dict[str, tuple[tuple[str, ...], Location]] = {
    "MSH-3": ((msh().replace("SYNLAB-RESULTS", "SYNLAB{}RESULTS"), PID, obr(), obx()), Location("MSH", 1, 3)),
    "MSH-4": ((msh(facility="SYNLAB{}A"), PID, obr(), obx()), Location("MSH", 1, 4)),
    "MSH-10": ((msh("CTL{}1"), PID, obr(), obx()), Location("MSH", 1, 10)),
    "PID-3": ((msh(), PID.replace("member-1", "member{}1"), obr(), obx()), Location("PID", 1, 3)),
    "OBR-2": ((msh(), PID, obr().replace("req-1", "req{}1"), obx()), Location("OBR", 1, 2)),
    "OBR-4": ((msh(), PID, obr().replace("^Liver^", "^Liv{}er^"), obx()), Location("OBR", 1, 4)),
    "OBX-3": ((msh(), PID, obr(), obx(code="98750603^AL{}T^L")), Location("OBX", 1, 3)),
    "OBX-4": ((msh(), PID, obr(), obx(sub_id="1{}")), Location("OBX", 1, 4)),
    "OBX-5": ((msh(), PID, obr(), obx(value="NONE{}SEEN", value_type="ST")), Location("OBX", 1, 5)),
    "OBX-6": ((msh(), PID, obr(), obx().replace("|U/L|", "|U/{}L|")), Location("OBX", 1, 6)),
    "OBX-7": ((msh(), PID, obr(), obx().replace("|6 - 29|", "|6{}29|")), Location("OBX", 1, 7)),
}
# Each character as a lab could send it, raw or escaped, and the code point the refusal names.
CHARACTERS: dict[str, tuple[str, str]] = {
    "a raw NUL": ("\x00", "U+0000"), "an escaped NUL": ("\\X00\\", "U+0000"), "the MLLP end byte, escaped": ("\\X1C\\", "U+001C"),
    "a bell": ("\x07", "U+0007"), "a line break": ("\\.br\\", "U+000A"), "an escaped carriage return": ("\\X0D\\", "U+000A"),
    "DEL": ("\x7f", "U+007F"), "the C1 next-line": ("\u0085", "U+0085"), "the last C1 control": ("\u009f", "U+009F"),
    "a right-to-left override": ("\N{RIGHT-TO-LEFT OVERRIDE}", "U+202E"), "an escaped right-to-left override": ("\\XE280AE\\", "U+202E"),
    "a right-to-left isolate": ("\N{RIGHT-TO-LEFT ISOLATE}", "U+2067"),
}


@pytest.mark.parametrize("character", list(CHARACTERS))
@pytest.mark.parametrize("field", list(FIELDS))
def test_no_control_or_text_reordering_character_reaches_bronze_in_any_field(field: str, character: str) -> None:
    (lines, location), (sent, named) = FIELDS[field], CHARACTERS[character]
    receiver = Receiver(ORDERS)
    receipt = receive(*(line.replace("{}", sent) for line in lines), receiver=receiver)
    assert refusal(receipt) == Refusal(Reason.BAD_VALUE, f"{field} holds {named}, a control character or one that reorders text, which no value holds", location)
    assert (receipt.outcome, on_file(receiver)) == (Ack.ERROR, NOTHING_ON_FILE)


def test_a_comment_may_break_its_line_and_holds_back_no_result() -> None:
    receipt = receive(msh(), PID, obr(), obx(), "NTE|1|L|first line\\.br\\second line")
    assert (receipt.outcome, [row["result_text"] for row in receipt.rows]) == (Ack.ACCEPTED, ["17.5"])


def test_the_acknowledgement_of_a_control_id_that_holds_control_bytes_echoes_it_with_none_of_them_raw() -> None:
    receipt = receive(msh("A\\X1C\\B\\X0B\\C\\X00\\"), PID, obr(), obx())
    assert refusal(receipt).location == Location("MSH", 1, 10)
    assert receipt.ack.decode().split("\r")[1] == "MSA|AE|A\\X1C\\B\\X0B\\C\\X00\\"
    assert not [byte for byte in receipt.ack if byte < 0x20 and byte != 0x0D]  # nothing an MLLP frame or a line reader would trip on


# A whole valid message, mutated: every field and every segment name can be replaced, so a draw reaches every reader function.
VALID = [
    msh(), PID, "NTE|1|L|Patient comment", "ORC|RE|req-1|SL0000000001", obr("C"), "NTE|1|L|Fasting: YES",
    obx(status="C") + "|||20260810140500+0000", "NTE|1|L|Hemolyzed \\T\\ repeated~second line", obx(value="<^6.12", value_type="SN", sub_id="2", flags="L", status="X"),
]
TIME_FIELDS = [(0, 6), (4, 7), (4, 22), (6, 14)]  # MSH-7, OBR-7, OBR-22 and OBX-14 as (line, index after splitting on the field separator)
PIECES = [
    "|", "^", "~", "\\", "&", "\\.br\\", "\\H\\", "\\N\\", "\\X0D\\", "\\F\\", "\\S\\", "\\E\\", "\\Zxx\\", "\\.sp\\", '""', "+", "-", ".", ":", "<", ">", "=",
    "0", "1", "9", "\u0661", "\u00b2", "\x00", "\x0b", "\x1c", "\N{ZERO WIDTH NO-BREAK SPACE}", " ", "F", "C", "P", "I", "X", "D", "T", "N", "H", "L", "A", "NM", "SN", "ST", "CWE", "FT",
    "2.5.1", "2.3", "ORU", "R01", "ORU_R01", "UNICODE UTF-8", "8859/1", "req-1", "98750603", "member-1", "FH", "SYNLAB-A",
]
HOSTILE = st.lists(st.sampled_from(PIECES), max_size=6).map("".join)
# Years, days and offsets at both ends of the calendar, where applying the offset leaves it.
TIMES = st.builds(
    "{}{}{}{}".format, st.sampled_from(["0001", "9999", "2026", "0000"]), st.sampled_from(["0101", "1231", "0810", "0230"]),
    st.sampled_from(["000000", "235959", "1405", ""]), st.sampled_from(["+2359", "-2359", "+0000", "-0600", "", "+9999"]),
)
NAMES = st.sampled_from(["MSH", "PID", "ORC", "OBR", "OBX", "NTE", "SPM", "DSC", "PV1", "ZPS", "EVN", "FHS", "BHS", "BTS", "FTS", "OBXX", "obx", ""])


def _with_field(lines: list[str], line: int, index: int, value: str) -> list[str]:
    fields = lines[line].split("|")
    fields += [""] * (index + 1 - len(fields))
    fields[index] = value
    return [*lines[:line], "|".join(fields), *lines[line + 1:]]


FIELD_MUTATION = st.tuples(st.integers(0, len(VALID) - 1), st.integers(1, 26), HOSTILE | TIMES)
# The last and first minutes of the calendar, with and without an offset: a local time there leaves the calendar when it is placed.
EDGE_TIMES = st.sampled_from(["999912312359", "99991231235959", "000101010000", "99991231235959-2359", "00010101000000+2359"])
TIME_MUTATION = st.tuples(st.sampled_from(TIME_FIELDS), TIMES | EDGE_TIMES).map(lambda m: (*m[0], m[1]))
NAME_MUTATION = st.tuples(st.integers(0, len(VALID) - 1), st.just(0), NAMES)
REPEATED_OR_DROPPED = st.lists(st.integers(0, len(VALID) - 1), max_size=3)


@settings(max_examples=600, deadline=None)
@given(st.lists(FIELD_MUTATION | TIME_MUTATION | NAME_MUTATION, min_size=1, max_size=4), REPEATED_OR_DROPPED, REPEATED_OR_DROPPED,
       st.sampled_from(["\r", "\n", "\r\n", ""]))
def test_whatever_a_sender_puts_in_a_message_it_is_answered_and_a_refusal_files_nothing(
    mutations: list[tuple[int, int, str]], repeated: list[int], dropped: list[int], end: str,
) -> None:
    lines = list(VALID)
    for line, index, value in mutations:
        lines = _with_field(lines, line, index, value)
    lines = [line for n, line in enumerate(lines) if n not in dropped] + [VALID[n] for n in repeated]
    receiver = Receiver(ORDERS)
    receipt = receiver.receive("".join(line + end for line in lines).encode("utf-8", errors="replace"), ARRIVED)
    answer = segments(receipt.ack.decode("utf-8"), DEFAULT_ENCODING)
    assert [s.name for s in answer] == (["MSH", "MSA"] if receipt.outcome is Ack.ACCEPTED else ["MSH", "MSA", "ERR"])
    assert answer[1].raw(1) == receipt.outcome.value
    if receipt.outcome is Ack.ACCEPTED:
        assert on_file(receiver)[0] == [DEFAULT_ENCODING.unescape(answer[1].raw(2))]
    else:
        assert on_file(receiver) == NOTHING_ON_FILE and not (receipt.rows or receipt.held)
    # Whatever the answer, the delivery is on record once, with the bytes it came in.
    assert isinstance(receiver.memory, ProcessMemory) and [landed.message for landed in receiver.memory.landed] == [receipt.message]


@given(st.binary(max_size=300))
def test_arbitrary_bytes_are_answered(data: bytes) -> None:
    receipt = Receiver(ORDERS).receive(data, ARRIVED)
    assert receipt.outcome in (Ack.REJECTED, Ack.ERROR) and receipt.ack.startswith(b"MSH|^~\\&|")


ANSWERED = Header("SYNLAB-RESULTS", "SYNLAB-A", "FH-RESULTS", "FH", "SL0000000001-1", "P")
AE_ACTION = "Nothing in this message was filed. Send it corrected under a new message control id; the same bytes will be refused again."
AR_ACTION = "This interface does not take this message. Send what the interface agreement describes."
# Every reason the integration gives, with the MSA-1 it earns and its ERR segment, as tests/dataplatform/test_oru.py has the reader's.
ERR_OF_EACH_FILING_REASON = {
    FilingReason.PROCESSING_ID: ("AR", f"ERR||OBX^2^5|202^Unsupported processing id^HL70357|E|processing_id_not_filed^^L||what was found|{AR_ACTION}"),
    FilingReason.CONTROL_ID_REUSED: ("AE", f"ERR||OBX^2^5|205^Duplicate key identifier^HL70357|E|control_id_reused^^L||what was found|{AE_ACTION}"),
    FilingReason.UNKNOWN_SENDER: ("AE", f"ERR||OBX^2^5|204^Unknown key identifier^HL70357|E|unknown_sender^^L||what was found|{AE_ACTION}"),
    FilingReason.NO_MEMBER_ID: ("AE", f"ERR||OBX^2^5|204^Unknown key identifier^HL70357|E|no_member_id^^L||what was found|{AE_ACTION}"),
    FilingReason.UNKNOWN_ORDER: ("AE", f"ERR||OBX^2^5|204^Unknown key identifier^HL70357|E|unknown_order^^L||what was found|{AE_ACTION}"),
    FilingReason.NOT_THE_PATIENTS_ORDER: ("AE", f"ERR||OBX^2^5|204^Unknown key identifier^HL70357|E|not_the_patients_order^^L||what was found|{AE_ACTION}"),
    FilingReason.NOT_THE_LABS_CODE: ("AE", f"ERR||OBX^2^5|103^Table value not found^HL70357|E|not_the_labs_code^^L||what was found|{AE_ACTION}"),
    FilingReason.SUB_ID_NEEDED: ("AE", f"ERR||OBX^2^5|101^Required field missing^HL70357|E|sub_id_needed^^L||what was found|{AE_ACTION}"),
    FilingReason.SUB_ID_NOT_ORDERED: ("AE", f"ERR||OBX^2^5|204^Unknown key identifier^HL70357|E|sub_id_not_ordered^^L||what was found|{AE_ACTION}"),
    FilingReason.RESULT_REPORTED_TWICE: ("AE", f"ERR||OBX^2^5|205^Duplicate key identifier^HL70357|E|result_reported_twice^^L||what was found|{AE_ACTION}"),
    FilingReason.VALUE_IN_PROCESS: ("AE", f"ERR||OBX^2^5|102^Data type error^HL70357|E|value_in_process^^L||what was found|{AE_ACTION}"),
    FilingReason.FINAL_WITHOUT_A_VALUE: ("AE", f"ERR||OBX^2^5|101^Required field missing^HL70357|E|final_without_a_value^^L||what was found|{AE_ACTION}"),
    FilingReason.TIME_OFF_THE_CALENDAR: ("AE", f"ERR||OBX^2^5|102^Data type error^HL70357|E|time_off_the_calendar^^L||what was found|{AE_ACTION}"),
    FilingReason.FINAL_CONTRADICTS_THE_FIRST: (
        "AE", f"ERR||OBX^2^5|207^Application internal error^HL70357|E|final_contradicts_the_first^^L||what was found|{AE_ACTION}"),
}


def test_every_reason_the_integration_gives_has_its_err_segment_written_down() -> None:
    assert set(ERR_OF_EACH_FILING_REASON) == set(FilingReason)


@pytest.mark.parametrize("reason", list(FilingReason))
def test_the_acknowledgement_of_each_filing_reason_carries_its_code_and_what_to_do(reason: FilingReason) -> None:
    refused = Refusal(reason, "what was found", Location("OBX", 2, 5))
    ack = acknowledgement(ANSWERED, "0" * 64, refused, ARRIVED).decode().split("\r")
    msa_1, err = ERR_OF_EACH_FILING_REASON[reason]
    assert ack[1:] == [f"MSA|{msa_1}|SL0000000001-1", err, ""]


def test_a_refusal_reaches_the_lab_whole_in_the_acknowledgement() -> None:
    receipt = receive(msh(), PID, obr("A"), obx(sub_id="2"), obx(status="I"))
    assert receipt.ack.decode().split("\r")[1:3] == [
        "MSA|AE|SL0000000001-1",
        f"ERR||OBX^2^5|102^Data type error^HL70357|E|value_in_process^^L||OBX-11 is I, a result with no value yet, and OBX-5 holds a value|{AE_ACTION}",
    ]
