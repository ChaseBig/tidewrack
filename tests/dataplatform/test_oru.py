"""The ORU^R01 reader, segment by segment, every refusal with the acknowledgement it earns, and the ACK^R01 it answers with."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from dataplatform.oru import (
    Ack,
    Coded,
    Header,
    Location,
    Parsed,
    PatientId,
    Reason,
    Refusal,
    Refused,
    StructuredNumeric,
    acknowledgement,
    read_oru,
)

DRAWN = datetime(2026, 8, 10, 14, 5, tzinfo=timezone.utc)
REPORTED = datetime(2026, 8, 11, 8, 5, tzinfo=timezone.utc)
WRITTEN = datetime(2026, 8, 11, 8, 15, tzinfo=timezone.utc)  # MSH-7, ten minutes after the order's report time
MSH = "MSH|^~\\&|SYNLAB-RESULTS|SYNLAB-A|FH-RESULTS|FH|20260811081500+0000||ORU^R01^ORU_R01|SL0000000001-1|P|2.5.1"
PID = "PID|1||0601995158^^^SYNLAB^PI~member-1^^^FH^PT||Dummond^Morgan|||F"
ORC = "ORC|RE|req-1|SL0000000001"
OBR = "OBR|1|req-1|SL0000000001|SL-LIVER^Liver^L|||20260810140500+0000|||||||||||||||20260811080500+0000|||F"
ALT = "OBX|1|NM|98750603^ALT^L^1742-6^ALT^LN|1|17.5|U/L|6 - 29|N|||F|||20260810140500+0000"
IN_THE_LAB = "OBX|2||98750603^ALT^L|2|||||||I"


def message(*lines: str) -> bytes:
    return "".join(line + "\r" for line in lines).encode()


def parsed(*lines: str) -> Parsed:
    read = read_oru(message(*lines))
    assert isinstance(read, Parsed), read
    return read


def refused(*lines: str) -> Refused:
    read = read_oru(message(*lines))
    assert isinstance(read, Refused), read
    return read


def refusal(*lines: str) -> Refusal:
    return refused(*lines).refusal


def obx(value_type: str, value: str, flags: str = "N", status: str = "F", units: str = "", reference_range: str = "") -> str:
    return f"OBX|1|{value_type}|98750603^ALT^L|1|{value}|{units}|{reference_range}|{flags}|||{status}"


def obr(status: str) -> str:
    return OBR.replace("|||F", f"|||{status}")


def test_a_full_message_is_read_into_its_patient_orders_observations_and_comments() -> None:
    read = parsed(
        MSH, PID, "NTE|1|L|Patient comment", ORC, OBR, "NTE|1|L|Fasting: YES", ALT, "NTE|1|L|Hemolyzed \\T\\ repeated~second line",
        "OBX|2|SN|98750603^ALT^L|2|<^6.12|U/L|6 - 29|L|||F",
        "OBR|2|req-1|SL0000000001|SL-URINE^Urinalysis^L|||20260810140500+0000|||||||||||||||20260811080500+0000|||P",
        "OBX|1|CWE|91234567^Protein, Urine^L||NEG^NEGATIVE^L||NEGATIVE|N|||F",
        "OBX|2|ST|97654321^Casts^L|1|0/1||NONE SEEN|A|||F",
        "OBX|3||95555555^Rh Type^L|1|||||||I",
    ).message
    assert (read.control_id, read.sent_at, read.sending_application, read.sending_facility) == ("SL0000000001-1", WRITTEN, "SYNLAB-RESULTS", "SYNLAB-A")
    assert read.patient_ids == (PatientId("0601995158", "SYNLAB", "PI"), PatientId("member-1", "FH", "PT"))
    assert read.comments == ("Patient comment",)
    liver, urine = read.orders
    assert (liver.sequence, liver.placer, liver.filler, liver.service, liver.observed_at, liver.reported_at, liver.status) == (
        1, "req-1", "SL0000000001", "Liver", DRAWN, REPORTED, "F")
    assert (urine.sequence, liver.comments) == (2, ("Fasting: YES",))
    alt, censored = liver.observations
    assert (alt.code, alt.name, alt.coding_system, alt.sub_id, alt.value_type, alt.value) == ("98750603", "ALT", "L", "1", "NM", "17.5")
    assert (alt.units, alt.reference_range, alt.abnormal_flags, alt.status, alt.observed_at) == ("U/L", "6 - 29", ("N",), "F", DRAWN)
    assert alt.comments == ("Hemolyzed & repeated", "second line")
    assert (censored.sub_id, censored.value, censored.abnormal_flags, censored.comments, censored.observed_at) == ("2", StructuredNumeric("<", "6.12", "", ""), ("L",), (), None)
    protein, casts, pending = urine.observations
    assert (protein.value, protein.units, protein.reference_range, protein.sub_id) == (Coded("NEG", "NEGATIVE", "L"), None, "NEGATIVE", "")  # no OBX-4 was sent
    assert (casts.value_type, casts.value, casts.abnormal_flags) == ("ST", "0/1", ("A",))
    assert (pending.value_type, pending.value, pending.abnormal_flags, pending.status) == ("", None, (), "I")
    assert [o.sequence for o in (alt, censored, protein, casts, pending)] == [1, 2, 3, 4, 5]


@pytest.mark.parametrize("sent, read", [
    ("<^0.10", StructuredNumeric("<", "0.10", "", "")),
    (">^2000", StructuredNumeric(">", "2000", "", "")),
    ("<=^5", StructuredNumeric("<=", "5", "", "")),
    (">=^40", StructuredNumeric(">=", "40", "", "")),
    ("=^5", StructuredNumeric("=", "5", "", "")),
    ("<>^5", StructuredNumeric("<>", "5", "", "")),
    ("^1^:^40", StructuredNumeric("", "1", ":", "40")),
    ("^2^-^5", StructuredNumeric("", "2", "-", "5")),
    ("^0^/^1", StructuredNumeric("", "0", "/", "1")),
    ("^1^.^5", StructuredNumeric("", "1", ".", "5")),
    ("^3^+", StructuredNumeric("", "3", "+", "")),  # a category, three plus: the separator stands alone
    ("^2^+", StructuredNumeric("", "2", "+", "")),
    ("^-1.5", StructuredNumeric("", "-1.5", "", "")),
])
def test_a_structured_numeric_is_read_into_its_comparator_numbers_and_separator(sent: str, read: StructuredNumeric) -> None:
    (observation,) = parsed(MSH, PID, OBR, obx("SN", sent)).message.orders[0].observations
    assert observation.value == read


@pytest.mark.parametrize("sent", [
    "<^abc",
    "^1^:",  # a ratio needs its second number; only + stands alone
    "^1^-",
    "<<^5",
    "^1^\\R\\^2",  # a tilde, sent escaped, is no separator of the SN type
    "^1^^2",
    "<^5^^^7",  # SN has four components
    "<&x^5",  # and none has subcomponents
])
def test_a_structured_numeric_that_is_not_one_is_refused(sent: str) -> None:
    found = refused(MSH, PID, OBR, obx("SN", sent))
    assert (found.refusal.reason, found.refusal.location, found.header.control_id) == (Reason.BAD_VALUE, Location("OBX", 1, 5), "SL0000000001-1")
    assert found.refusal.detail.endswith("is not a structured numeric (comparator^number^separator^number)")


@pytest.mark.parametrize("value_type, sent, read", [
    ("NM", "17.50", "17.50"),
    ("NM", "-0.4", "-0.4"),
    ("NM", "<0.10", "<0.10"),  # labs send a censored value and a titre under NM; each is filed as written
    ("NM", ">2000", ">2000"),
    ("NM", ">= 40", ">= 40"),
    ("NM", "1:40", "1:40"),
    ("ST", "RH(D) POSITIVE", "RH(D) POSITIVE"),
    ("ST", "<1.0 NEG", "<1.0 NEG"),
    ("ST", "3+", "3+"),
    ("TX", "SEE NOTE \\T\\ CALL LAB", "SEE NOTE & CALL LAB"),
    ("FT", "\\H\\NONE SEEN\\N\\ \\.in+2\\repeat in 3 months", "NONE SEEN repeat in 3 months"),
    ("CE", "NONESEEN^NONE SEEN^L", Coded("NONESEEN", "NONE SEEN", "L")),
    ("CWE", "ND^NOT  DETECTED^L", Coded("ND", "NOT  DETECTED", "L")),
])
def test_each_value_type_is_read_as_the_lab_wrote_it(value_type: str, sent: str, read: object) -> None:
    (observation,) = parsed(MSH, PID, OBR, obx(value_type, sent)).message.orders[0].observations
    assert observation.value == read


@pytest.mark.parametrize("value_type, sent, reason, field, detail", [
    ("NM", "17.5 H", Reason.BAD_VALUE, 5, "OBX-5 '17.5 H' is declared NM and is not a number, a censored number or a titre"),
    ("NM", "1e5", Reason.BAD_VALUE, 5, "OBX-5 '1e5' is declared NM and is not a number, a censored number or a titre"),
    ("NM", "NEGATIVE", Reason.BAD_VALUE, 5, "OBX-5 'NEGATIVE' is declared NM and is not a number, a censored number or a titre"),
    ("NM", "<1.0 NEG", Reason.BAD_VALUE, 5, "OBX-5 '<1.0 NEG' is declared NM and is not a number, a censored number or a titre"),
    ("NM", "1:", Reason.BAD_VALUE, 5, "OBX-5 '1:' is declared NM and is not a number, a censored number or a titre"),
    ("CWE", "NEG^^L", Reason.BAD_VALUE, 5, "OBX-5 'NEG^^L' is coded with no text; a member is shown the lab's words, never a bare code"),
    ("ST", "3+^extra", Reason.BAD_VALUE, 5, "OBX-5 '3+^extra' is ST and holds an unescaped component or subcomponent separator"),
    ("FT", "A & B", Reason.BAD_VALUE, 5, "OBX-5 'A & B' is FT and holds an unescaped component or subcomponent separator"),
    ("ST", "17.5~18.0", Reason.BAD_VALUE, 5, "OBX-5 repeats 2 times; one result is one value"),
    ("ST", "17\x00.5", Reason.BAD_VALUE, 5, "OBX-5 holds U+0000, a control character or one that reorders text, which no value holds"),
    # A result this interface files is one line: formatted text that breaks the line is refused, in FT as in ST.
    ("FT", "NONE SEEN\\.br\\repeat in 3 months", Reason.BAD_VALUE, 5, "OBX-5 holds U+000A, a control character or one that reorders text, which no value holds"),
    ("ED", "^TEXT^PDF^Base64^AAAA", Reason.UNKNOWN_CODE, 2, "OBX-2 is ED; this receiver reads CE, CWE, FT, NM, SN, ST, TX"),
    ("", "17.5", Reason.UNKNOWN_CODE, 2, "OBX-2 is empty; this receiver reads CE, CWE, FT, NM, SN, ST, TX"),
    ("ST", "bad \\Zxx\\", Reason.BAD_ESCAPE, 5, "the escape \\Zxx\\ has no reading here (F, S, T, R, E, formatting commands and X hex are read)"),
    ("ST", "caf\\XE9\\", Reason.BAD_ESCAPE, 5, "the escape \\XE9\\ gives bytes that are not UTF-8, the character set this reader takes"),
])
def test_a_value_that_is_not_its_declared_type_is_refused_with_ae(value_type: str, sent: str, reason: Reason, field: int, detail: str) -> None:
    assert refusal(MSH, PID, OBR, obx(value_type, sent)) == Refusal(reason, detail, Location("OBX", 1, field))
    assert reason.ack is Ack.ERROR


@pytest.mark.parametrize("value_type, sent", [
    ("NM", "١٧"), ("NM", "1²"), ("NM", "²"), ("NM", "1."), ("NM", ".5"), ("NM", "+"), ("SN", "<^١٧"), ("SN", "^1^:^٤٠"),
])
def test_a_number_is_ascii_digits_with_a_point_only_between_digits(value_type: str, sent: str) -> None:
    found = refusal(MSH, PID, OBR, obx(value_type, sent))
    assert (found.reason, found.location) == (Reason.BAD_VALUE, Location("OBX", 1, 5))


@pytest.mark.parametrize("sent, read", [
    ("6 - 29", "6 - 29"),
    ("A & B", "A & B"),
    ("6^29", "6^29"),
    ("6 - 29 & see note", "6 - 29 & see note"),
    ("<1:40~>1:80", "<1:40~>1:80"),
    ("> OR = 40 mg/dL", "> OR = 40 mg/dL"),
    ("NEG \\T\\ NONE SEEN", "NEG & NONE SEEN"),
    ('""', None),
    ("", None),
])
def test_the_reference_range_is_string_data_kept_whole_whatever_delimiter_it_holds(sent: str, read: str | None) -> None:
    # OBX-7 is ST: it has no components to split, so nothing in it is a cut.
    (observation,) = parsed(MSH, PID, OBR, obx("NM", "17.5", reference_range=sent)).message.orders[0].observations
    assert observation.reference_range == read


@pytest.mark.parametrize("sent, read", [
    ("U/L", "U/L"),
    ("mg/dL^milligrams per deciliter^UCUM", "mg/dL"),
    ("^milligrams per deciliter^UCUM", "milligrams per deciliter"),
    ("^U/L", "U/L"),
    ("U/L^", "U/L"),
    ("10\\S\\3/uL", "10^3/uL"),
    # A power of ten with its caret sent unescaped: component 1 is 10 and component 2 its exponent and the rest. Read as a CE it
    # would be the unit `10`.
    ("10^3/uL", "10^3/uL"),
    ("10^3/uL^UCUM", "10^3/uL"),
    ("10^6/uL", "10^6/uL"),
    # The base written with a multiplication sign, as many analysers print it, and a negative exponent.
    ("x10^3/uL", "x10^3/uL"),
    ("X10^9/L", "X10^9/L"),
    ("*10^3/uL", "*10^3/uL"),
    ("x10^12/L^per liter^UCUM", "x10^12/L"),
    ("10^-3", "10^-3"),
    ("10^thousand", "10"),  # no exponent after the caret: an identifier and its text
    ("x10^thousand", "x10"),
    ("y10^3/uL", "y10"),  # a base that is not ten with a multiplication sign is an identifier
    ("x100^3/uL", "x100"),
    ("10^3x/uL", "10"),  # an exponent that is not digits
    ("U&L", "U&L"),  # a CE component has no subcomponents, so an unescaped & is text
    ("mg/dL & more^milligrams^UCUM", "mg/dL & more"),
    ("mg~dL", "mg~dL"),
    ('""', None),
    ("", None),
])
def test_the_unit_is_the_coded_elements_identifier_and_a_caret_sent_unescaped_is_not_a_cut(sent: str, read: str | None) -> None:
    (observation,) = parsed(MSH, PID, OBR, obx("NM", "17.5", units=sent)).message.orders[0].observations
    assert observation.units == read


@pytest.mark.parametrize("sent, unit, text", [
    ("mg/dL^milligrams per deciliter", "mg/dL", "milligrams per deciliter"),  # a CE needs no coding system to be an identifier and its text
    ("mg/dL^milligrams per deciliter^UCUM", "mg/dL", "milligrams per deciliter"),
    ("^milligrams per deciliter^UCUM", "milligrams per deciliter", None),
    ("U/L", "U/L", None),
    ("10^3/uL^thousand per microliter", "10^3/uL", "thousand per microliter"),
    ("x10^3/uL^thousand per microliter", "x10^3/uL", "thousand per microliter"),
])
def test_the_units_text_is_kept_beside_the_identifier_that_is_filed(sent: str, unit: str, text: str | None) -> None:
    (observation,) = parsed(MSH, PID, OBR, obx("NM", "17.5", units=sent)).message.orders[0].observations
    assert (observation.units, observation.units_text) == (unit, text)


def test_a_null_obx_14_is_no_time_of_its_own_as_an_empty_one_is() -> None:
    null, empty = ((parsed(MSH, PID, OBR, ALT.replace("|||20260810140500+0000", tail)).message.orders[0].observations[0].observed_at) for tail in ('|||""', ""))
    assert (null, empty) == (None, None)


@pytest.mark.parametrize("sent, read", [
    ("H", ("H",)), ("L", ("L",)), ("HH", ("HH",)), ("LL", ("LL",)), (">", (">",)), ("<", ("<",)), ("A", ("A",)), ("AA", ("AA",)), ("N", ("N",)),
    ("S", ("S",)), ("R", ("R",)), ("I", ("I",)), ("MS", ("MS",)), ("VS", ("VS",)), ("U", ("U",)), ("D", ("D",)), ("B", ("B",)), ("W", ("W",)),
    ("H~A", ("H", "A")), ("N~U", ("N", "U")), ('""', ()), ("", ()),
])
def test_every_abnormal_flag_of_table_0078_is_read_and_flags_repeat(sent: str, read: tuple[str, ...]) -> None:
    (observation,) = parsed(MSH, PID, OBR, obx("NM", "17.5", flags=sent)).message.orders[0].observations
    assert observation.abnormal_flags == read


@pytest.mark.parametrize("sent, named", [("X", "X"), ("HHH", "HHH"), ("h", "h"), ("H~Q~Z", "Q, Z"), ("NORMAL", "NORMAL")])
def test_only_a_flag_outside_table_0078_is_refused(sent: str, named: str) -> None:
    assert refusal(MSH, PID, OBR, obx("NM", "17.5", flags=sent)) == Refusal(
        Reason.UNKNOWN_CODE, f"OBX-8 holds {named}, which HL7 table 0078 does not", Location("OBX", 1, 8))


def test_an_observation_status_outside_table_0085_is_refused() -> None:
    assert refusal(MSH, PID, OBR, obx("NM", "17.5", status="Z")) == Refusal(
        Reason.UNKNOWN_CODE, "OBX-11 is 'Z', which is not in HL7 table 0085", Location("OBX", 1, 11))


@pytest.mark.parametrize("order_status, second_obx, detail", [
    ("F", IN_THE_LAB, "OBR-25 is F and OBX 2 is I"),
    ("F", ALT.replace("OBX|1|", "OBX|2|").replace("|1|17.5|", "|2|17.5|").replace("|||F|", "|||P|"), "OBR-25 is F and OBX 2 is P"),
    ("C", IN_THE_LAB, "OBR-25 is C and OBX 2 is I"),
    ("C", ALT.replace("OBX|1|", "OBX|2|").replace("|1|17.5|", "|2|17.5|").replace("|||F|", "|||P|"), "OBR-25 is C and OBX 2 is P"),
    ("X", ALT.replace("OBX|1|", "OBX|2|").replace("|1|17.5|", "|2|17.5|"), "OBR-25 is X and OBX 1 is F, OBX 2 is F"),
    # An order with no results holds no correction and no preliminary either; an observation still in the lab is no result.
    ("X", ALT.replace("OBX|1|", "OBX|2|").replace("|1|17.5|", "|2|17.5|").replace("|||F|", "|||C|"), "OBR-25 is X and OBX 1 is F, OBX 2 is C"),
    ("X", ALT.replace("OBX|1|", "OBX|2|").replace("|1|17.5|", "|2|17.5|").replace("|||F|", "|||P|"), "OBR-25 is X and OBX 1 is F, OBX 2 is P"),
])
def test_an_order_whose_status_contradicts_an_observation_under_it_is_refused(order_status: str, second_obx: str, detail: str) -> None:
    assert refusal(MSH, PID, obr(order_status), ALT, second_obx) == Refusal(Reason.ORDER_CONTRADICTS_ITSELF, detail, Location("OBR", 1, 25))


@pytest.mark.parametrize("order_status, statuses", [("P", ["F", "I"]), ("A", ["F", "I"]), ("I", ["F", "I"])])
def test_an_order_still_in_progress_holds_finished_and_unfinished_observations(order_status: str, statuses: list[str]) -> None:
    assert [o.status for o in parsed(MSH, PID, obr(order_status), ALT, IN_THE_LAB).message.orders[0].observations] == statuses


@pytest.mark.parametrize("status, value", [("P", "18.5"), ("F", "17.5"), ("C", "19.0")], ids=["preliminary", "final", "corrected"])
def test_each_report_of_one_order_is_read_with_the_status_its_obr_25_and_obx_11_carry(status: str, value: str) -> None:
    (order,) = parsed(MSH, PID, obr(status), ALT.replace("|1|17.5|", f"|1|{value}|").replace("|||F|", f"|||{status}|")).message.orders
    (obs,) = order.observations
    assert (order.placer, order.filler, order.status, obs.sub_id, obs.status, obs.value) == ("req-1", "SL0000000001", status, "1", status, value)


def test_an_order_with_no_results_holds_observations_the_lab_could_not_obtain() -> None:
    (cancelled,) = parsed(MSH, PID, obr("X"), "OBX|1||98750603^ALT^L|1|||||||X").message.orders[0].observations
    assert (cancelled.status, cancelled.value) == ("X", None)


def test_an_observation_carries_its_own_time_when_obx_14_gives_one_and_the_orders_when_it_gives_none() -> None:
    own = ALT.replace("|||20260810140500+0000", "|||20260810150500+0000")
    first, second = parsed(MSH, PID, OBR, own, "OBX|2|NM|98750603^ALT^L|2|9|U/L|6 - 29|N|||F").message.orders[0].observations
    assert (first.observed_at, second.observed_at) == (datetime(2026, 8, 10, 15, 5, tzinfo=timezone.utc), None)


def test_a_time_without_an_offset_is_read_as_local_time_and_not_placed_by_the_reader() -> None:
    order = parsed(MSH, PID, OBR.replace("20260810140500+0000", "202608101905").replace("20260811080500+0000", "20260811080530"), ALT).message.orders[0]
    assert (order.observed_at, order.reported_at) == (datetime(2026, 8, 10, 19, 5), datetime(2026, 8, 11, 8, 5, 30))


def test_the_order_numbers_are_read_from_obr_or_orc() -> None:
    assert (parsed(MSH, PID, OBR, ALT).message.orders[0].placer, parsed(MSH, PID, OBR, ALT).message.orders[0].filler) == ("req-1", "SL0000000001")
    from_orc = parsed(MSH, PID, ORC, OBR.replace("OBR|1|req-1|SL0000000001|", "OBR|1|||"), ALT).message.orders[0]
    assert (from_orc.placer, from_orc.filler) == ("req-1", "SL0000000001")
    assert parsed(MSH, PID, OBR.replace("|SL0000000001|", "||"), ALT).message.orders[0].filler == ""  # the accession is optional


@pytest.mark.parametrize("orc, detail, field", [
    ("ORC|RE|req-2|SL0000000001", "ORC-2 'req-2' and OBR-2 'req-1' name two placer order numbers", 2),
    ("ORC|RE|req-1|SL0000000002", "ORC-3 'SL0000000002' and OBR-3 'SL0000000001' name two filler order numbers", 3),
])
def test_an_orc_and_its_obr_that_name_two_orders_or_two_accessions_are_refused(orc: str, detail: str, field: int) -> None:
    assert refusal(MSH, PID, orc, OBR, ALT) == Refusal(Reason.ORDER_NUMBERS_DISAGREE, detail, Location("OBR", 1, field))


@pytest.mark.parametrize("lines, detail, location", [
    ((MSH.replace("20260811081500+0000", ""), PID, OBR, ALT), "MSH-7 (message time) is empty", Location("MSH", 1, 7)),
    ((MSH, "PID|1||", OBR, ALT), "PID-3, the patient identifier list, is empty", Location("PID", 1, 3)),
    ((MSH, PID, OBR.replace("OBR|1|req-1|", "OBR|1||"), ALT), "neither ORC-2 nor OBR-2 (placer order number) is given", Location("OBR", 1, 2)),
    ((MSH, PID, OBR.replace("SL-LIVER^Liver^L", ""), ALT), "OBR-4 (universal service identifier) is empty", Location("OBR", 1, 4)),
    ((MSH, PID, OBR.replace("|||20260810140500+0000|", "||||"), ALT), "OBR-7 (observation time) is empty", Location("OBR", 1, 7)),
    ((MSH, PID, OBR.replace("20260811080500+0000|||F", "|||F"), ALT), "OBR-22 (results report time) is empty", Location("OBR", 1, 22)),
    ((MSH, PID, OBR.replace("|||F", "|||"), ALT), "OBR-25 (result status) is empty", Location("OBR", 1, 25)),
    ((MSH, PID, OBR, ALT.replace("98750603^ALT^L^1742-6^ALT^LN", "^ALT^L")), "OBX-3 (observation identifier) is empty", Location("OBX", 1, 3)),
    ((MSH, PID, OBR, ALT.replace("98750603^ALT^L^1742-6^ALT^LN", "98750603^^L")), "OBX-3 (observation text) is empty", Location("OBX", 1, 3)),
    ((MSH, PID, OBR, ALT.replace("|N|||F|", "|N||||")), "OBX-11 (observation result status) is empty", Location("OBX", 1, 11)),
])
def test_each_required_field_that_is_empty_is_refused_by_its_name(lines: tuple[str, ...], detail: str, location: Location) -> None:
    assert refusal(*lines) == Refusal(Reason.MISSING_FIELD, detail, location)


def test_an_order_named_only_by_its_service_identifier_is_read() -> None:
    assert parsed(MSH, PID, OBR.replace("SL-LIVER^Liver^L", "SL-LIVER"), ALT).message.orders[0].service == "SL-LIVER"


@pytest.mark.parametrize("line, reason, detail, location", [
    (OBR.replace("|||F", "|||Q"), Reason.UNKNOWN_CODE, "OBR-25 is 'Q', which is not in HL7 table 0123", Location("OBR", 1, 25)),
    (OBR.replace("20260810140500+0000", "20260810"), Reason.BAD_TIMESTAMP,
     "OBR-7 (observation time): '20260810' is not a time to the minute or finer (YYYYMMDDHHMM[SS[.S]][+/-ZZZZ], in ASCII digits)", Location("OBR", 1, 7)),
    (OBR.replace("20260811080500+0000", "20260811080500Z"), Reason.BAD_TIMESTAMP,
     "OBR-22 (results report time): '20260811080500Z' is not a time to the minute or finer (YYYYMMDDHHMM[SS[.S]][+/-ZZZZ], in ASCII digits)",
     Location("OBR", 1, 22)),
    (OBR.replace("20260811080500+0000", "99991231235959-1200"), Reason.BAD_TIMESTAMP,
     "OBR-22 (results report time): '99991231235959-1200' is not a calendar time: date value out of range", Location("OBR", 1, 22)),
    (OBR.replace("20260811080500+0000", "20260811080500+0599"), Reason.BAD_TIMESTAMP,
     "OBR-22 (results report time): '20260811080500+0599' carries the UTC offset +0599, which no zone keeps", Location("OBR", 1, 22)),
])
def test_an_order_status_or_time_that_cannot_be_read_is_refused(line: str, reason: Reason, detail: str, location: Location) -> None:
    assert refusal(MSH, PID, line, ALT) == Refusal(reason, detail, location)


@pytest.mark.parametrize("msh, reason, detail, field", [
    (MSH.replace("ORU^R01^ORU_R01", "ADT^A01^ADT_A01"), Reason.NOT_ORU, "MSH-9 is ADT^A01; this receiver takes ORU^R01 only", 9),
    (MSH.replace("ORU^R01^ORU_R01", "ORU^R30^ORU_R30"), Reason.NOT_R01, "MSH-9 is ORU^R30^ORU_R30; this receiver takes ORU^R01 only", 9),
    (MSH.replace("ORU^R01^ORU_R01", "ORU^R30"), Reason.NOT_R01, "MSH-9 is ORU^R30^; this receiver takes ORU^R01 only", 9),  # no structure to give the event away
    (MSH.replace("ORU^R01^ORU_R01", "ORU^R01^ORU_R30"), Reason.NOT_R01, "MSH-9 is ORU^R01^ORU_R30; this receiver takes ORU^R01 only", 9),
    (MSH.replace("|P|2.5.1", "|Q|2.5.1"), Reason.PROCESSING_ID, "MSH-11 is 'Q', which is not in HL7 table 0103 (P, T, D)", 11),
    (MSH.replace("|P|2.5.1", "||2.5.1"), Reason.PROCESSING_ID, "MSH-11 is '', which is not in HL7 table 0103 (P, T, D)", 11),
    (MSH.replace("2.5.1", "2.3"), Reason.VERSION, "MSH-12 is '2.3'; this receiver reads HL7 v2.5.1", 12),
    (MSH.replace("SL0000000001-1", ""), Reason.NO_CONTROL_ID, "MSH-10, the message control id, is empty, so the message cannot be acknowledged", 10),
    (MSH + "||||||8859/1", Reason.CHARACTER_SET, "MSH-18 declares 8859/1; this receiver reads UNICODE UTF-8 only", 18),
    (MSH + "||||||UNICODE UTF-8~ISO IR87", Reason.CHARACTER_SET, "MSH-18 declares ISO IR87; this receiver reads UNICODE UTF-8 only", 18),
])
def test_a_message_this_receiver_does_not_take_is_rejected_with_ar(msh: str, reason: Reason, detail: str, field: int) -> None:
    assert refusal(msh, PID, OBR, ALT) == Refusal(reason, detail, Location("MSH", 1, field))
    assert reason.ack is Ack.REJECTED


@pytest.mark.parametrize("declared", ["", "UNICODE UTF-8", "ASCII"])
def test_a_message_that_declares_utf_8_ascii_or_no_character_set_is_read(declared: str) -> None:
    assert parsed(MSH + "||||||" + declared, PID, OBR, ALT).message.control_id == "SL0000000001-1"


def test_bytes_that_are_not_utf_8_are_rejected_naming_what_msh_18_declares() -> None:
    latin = message(MSH + "||||||8859/1", PID.replace("Dummond", "Dummönd"), OBR, ALT).decode().encode("latin-1")
    found = read_oru(latin)
    assert isinstance(found, Refused)
    assert found.refusal == Refusal(
        Reason.NOT_UTF8, "the message is not UTF-8: byte 171 is b'\\xf6'; MSH-18 declares 8859/1, and this receiver reads UNICODE UTF-8 only",
        Location("MSH", 1, 18))
    undeclared = read_oru(message(MSH, PID.replace("Dummond", "Dummönd"), OBR, ALT).decode().encode("latin-1"))
    assert isinstance(undeclared, Refused) and undeclared.refusal.detail.endswith("MSH-18 declares no character set, and this receiver reads UNICODE UTF-8 only")
    # Both are answered to the sender and the control id their MSH names, read byte for byte, so the lab can tell which message it was.
    assert found.header == undeclared.header == Header("SYNLAB-RESULTS", "SYNLAB-A", "FH-RESULTS", "FH", "SL0000000001-1", "P")
    assert acknowledgement(found.header, "0" * 64, found.refusal, WRITTEN).decode().split("\r")[:2] == [
        "MSH|^~\\&|FH-RESULTS|FH|SYNLAB-RESULTS|SYNLAB-A|20260811081500+0000||ACK^R01^ACK|ACK00000000000000000|P|2.5.1", "MSA|AR|SL0000000001-1"]
    assert read_oru(b"\xff\xfeMSH") == Refused(Refusal(Reason.NOT_UTF8, "the message is not UTF-8: byte 0 is b'\\xff'"), Header())


@pytest.mark.parametrize("data, detail, location, control_id", [
    (b"not hl7 at all", "a message starts with MSH and its encoding characters; this starts with 'not hl7 at a'", None, ""),
    (b"\x0b" + message(MSH, PID, OBR, ALT) + b"\x1c\r",
     "the message still has its MLLP start byte (0x0B); the transport strips the frame before the reader", None, ""),
    (message(MSH, PID, OBR, ALT) + b"\x1c\r",
     "the message still has its MLLP end bytes (0x1C 0x0D); the transport strips the frame before the reader", None, "SL0000000001-1"),
    ("\N{ZERO WIDTH NO-BREAK SPACE}".encode() + message(MSH, PID, OBR, ALT),
     "the text starts with a byte order mark (U+FEFF); a message starts with MSH, and the sender or the transport removes the mark", None, ""),
    (message("FHS|^~\\&|SYNLAB", "BHS|^~\\&|SYNLAB", MSH, PID, OBR, ALT, "BTS|1", "FTS|1"),
     "the text starts with the batch header FHS; this is a batch file, and a message starts with MSH", None, ""),
    (message(MSH, PID, OBR, ALT, MSH, PID, OBR, ALT),
     "a second MSH: this is several messages, and one delivery to this interface is one message or one batch file", None, "SL0000000001-1"),
    (message(MSH, PID, OBR, ALT, "BTS|1", "FTS|1"),
     "BTS belongs to a batch file, not to a message; a batch file is delivered whole, with its FHS first", Location("BTS", 1), "SL0000000001-1"),
    (message(MSH, PID, OBR, ALT, "FTS|1"),
     "FTS belongs to a batch file, not to a message; a batch file is delivered whole, with its FHS first", Location("FTS", 1), "SL0000000001-1"),
    (message(MSH, PID, OBR, "OBXX|1|NM"), "segment 4 is not a segment: 'OBXX|1|NM'", None, "SL0000000001-1"),
])
def test_bytes_that_are_not_one_message_are_rejected_by_name(data: bytes, detail: str, location: Location | None, control_id: str) -> None:
    found = read_oru(data)
    assert isinstance(found, Refused)
    assert (found.refusal, found.header.control_id) == (Refusal(Reason.NOT_A_MESSAGE, detail, location), control_id)
    assert Reason.NOT_A_MESSAGE.ack is Ack.REJECTED


@pytest.mark.parametrize("lines, reason, detail, location", [
    ((MSH, OBR, ALT), Reason.SEGMENT_OUT_OF_PLACE, "OBR before PID: every result is filed under the patient PID names", Location("OBR", 1)),
    ((MSH, PID, ALT), Reason.SEGMENT_OUT_OF_PLACE, "OBX before any OBR: an observation belongs to an order", Location("OBX", 1)),
    ((MSH, PID, "SPM|1|SPEC-1", OBR, ALT), Reason.SEGMENT_OUT_OF_PLACE, "SPM before any OBR: a specimen belongs to an order", Location("SPM", 1)),
    ((MSH, PID, OBR, ALT, PID), Reason.SEGMENT_NOT_READ, "a second PID: this receiver reads one patient per message", Location("PID", 2)),
    ((MSH, PID, OBR, ALT, "DSC|continue-2"), Reason.SEGMENT_NOT_READ,
     "DSC, a message continued in another, is not read: filing this message would file part of one", Location("DSC", 1)),
    ((MSH, PID, OBR, ALT, "EVN|R01"), Reason.SEGMENT_OUT_OF_PLACE, "EVN has no place in an ORU^R01", Location("EVN", 1)),
    ((MSH, PID), Reason.SEGMENT_OUT_OF_PLACE, "an ORU^R01 needs at least one OBR", None),
    ((MSH, PID, OBR, ALT, ORC), Reason.SEGMENT_OUT_OF_PLACE, "the last ORC has no OBR after it", Location("ORC", 1)),
    ((MSH, PID, ORC, "NTE|1|L|between", OBR, ALT), Reason.SEGMENT_OUT_OF_PLACE, "NTE between an ORC and its OBR: an ORC is followed by its OBR", Location("NTE", 1)),
    ((MSH, PID, "ORC|RE|req-9|SL9", ORC, OBR, ALT), Reason.SEGMENT_OUT_OF_PLACE, "ORC between an ORC and its OBR: an ORC is followed by its OBR", Location("ORC", 2)),
    ((MSH, PID, ORC, ALT), Reason.SEGMENT_OUT_OF_PLACE, "OBX between an ORC and its OBR: an ORC is followed by its OBR", Location("OBX", 1)),
    ((MSH,), Reason.SEGMENT_OUT_OF_PLACE, "no PID: a result is filed under a patient", None),
])
def test_a_message_out_of_the_oru_r01_structure_is_refused_with_ae(lines: tuple[str, ...], reason: Reason, detail: str, location: Location | None) -> None:
    assert refusal(*lines) == Refusal(reason, detail, location)
    assert (reason.ack, reason.hl7_code) == (Ack.ERROR, "100")


def test_a_fault_of_a_whole_segment_is_located_without_a_field_and_one_of_a_field_with_it() -> None:
    assert (str(Location("PID", 2)), str(Location("OBX", 3, 11))) == ("PID^2", "OBX^3^11")


def test_skipped_and_lab_extension_segments_change_nothing() -> None:
    plain = parsed(MSH, PID, OBR, ALT).message
    padded = parsed(MSH, "SFT|SynLab|1.0", PID, "PD1|1", "NK1|1", "PV1|1|O", "ZPS|1|SYNTHETIC LAB A", OBR, "TQ1|1", ALT, "ZEF|1|PDF").message
    assert padded == plain


SPM = "SPM|1|SL0000000001-S1||SER^Serum^HL70487"
SECOND_ALT = "OBX|2|NM|98750603^ALT^L|2|88|U/L|6 - 29|H|||F"


@pytest.mark.parametrize("lines, read", [
    ((OBR, SPM, ALT, SECOND_ALT), [("1", "17.5"), ("2", "88")]),
    ((OBR, ALT, SPM, SECOND_ALT), [("1", "17.5"), ("2", "88")]),
    ((OBR, ALT, SECOND_ALT, SPM), [("1", "17.5"), ("2", "88")]),
    ((OBR, SPM, ALT, SPM.replace("SPM|1|", "SPM|2|"), SECOND_ALT), [("1", "17.5"), ("2", "88")]),
])
def test_every_obx_of_an_order_is_read_wherever_an_spm_stands_among_them(lines: tuple[str, ...], read: list[tuple[str, str]]) -> None:
    (order,) = parsed(MSH, PID, *lines).message.orders
    assert [(o.sub_id, o.value) for o in order.observations] == read


def test_an_obx_after_an_spm_belongs_to_the_order_the_spm_stands_in_and_to_no_other() -> None:
    second = "OBR|2|req-1|SL0000000001|SL-URINE^Urinalysis^L|||20260810140500+0000|||||||||||||||20260811080500+0000|||F"
    casts = "OBX|1|ST|97654321^Casts^L|1|0/1||NONE SEEN|A|||F"
    volume = "OBX|2|NM|VOL^Specimen volume^L|1|5|mL|||||F"
    read = parsed(MSH, PID, OBR, ALT, second, casts, SPM, volume, "NTE|1|L|Slightly hemolyzed").message
    assert [[(o.code, o.value, o.comments) for o in order.observations] for order in read.orders] == [
        [("98750603", "17.5", ())], [("97654321", "0/1", ()), ("VOL", "5", ("Slightly hemolyzed",))]]
    assert [[o.in_specimen_group for o in order.observations] for order in read.orders] == [[False], [False, True]]


@pytest.mark.parametrize("lines, in_specimen_group", [
    ((OBR, SPM, ALT, SECOND_ALT), [True, True]),
    ((OBR, ALT, SPM, SECOND_ALT), [False, True]),
    ((OBR, ALT, SECOND_ALT, SPM), [False, False]),
    ((OBR, ALT, SECOND_ALT), [False, False]),
], ids=["before the first OBX", "between two", "after the last", "none"])
def test_an_obx_is_marked_as_in_the_specimen_group_once_an_spm_of_its_order_stands_before_it(
    lines: tuple[str, ...], in_specimen_group: list[bool],
) -> None:
    (order,) = parsed(MSH, PID, *lines).message.orders
    assert [o.in_specimen_group for o in order.observations] == in_specimen_group


@pytest.mark.parametrize("lines, after_results", [
    ((OBR, SPM, ALT, SECOND_ALT), [False, False]),
    ((OBR, ALT, SPM, SECOND_ALT), [False, True]),
    ((OBR, SPM, ALT, SPM.replace("SPM|1|", "SPM|2|"), SECOND_ALT), [False, False]),
    ((OBR, ALT, SPM, SECOND_ALT, SPM.replace("SPM|1|", "SPM|2|"), "OBX|3|NM|VOL^Specimen volume^L|1|5|mL|||||F"), [False, True, True]),
    ((OBR, ALT, SECOND_ALT, SPM), [False, False]),
], ids=["the SPM first", "between two", "a second SPM after a result, the first ahead of them", "a second SPM, the first after a result",
        "after the last"])
def test_an_obx_is_in_the_specimen_group_after_the_results_only_when_its_orders_first_spm_follows_an_obx_of_the_order(
    lines: tuple[str, ...], after_results: list[bool],
) -> None:
    (order,) = parsed(MSH, PID, *lines).message.orders
    assert [o.in_specimen_group_after_results for o in order.observations] == after_results


def test_an_obx_of_an_earlier_order_does_not_put_an_spm_after_the_results() -> None:
    second = "OBR|2|req-1|SL0000000001|SL-URINE^Urinalysis^L|||20260810140500+0000|||||||||||||||20260811080500+0000|||F"
    read = parsed(MSH, PID, OBR, ALT, second, SPM, "OBX|1|NM|VOL^Specimen volume^L|1|5|mL|||||F").message
    assert [[(o.in_specimen_group, o.in_specimen_group_after_results) for o in order.observations] for order in read.orders] == [
        [(False, False)], [(True, False)]]


def test_a_comment_belongs_to_the_observation_before_it_or_its_order_or_the_patient() -> None:
    second = "OBR|2|req-1|SL0000000001|SL-URINE^Urinalysis^L|||20260810140500+0000|||||||||||||||20260811080500+0000|||F"
    read = parsed(MSH, PID, "NTE|1|L|patient", OBR, "NTE|1|L|first order", ALT, "NTE|1|L|on alt", second, "NTE|1|L|second order", ALT).message
    assert (read.comments, read.orders[0].comments, read.orders[0].observations[0].comments) == (("patient",), ("first order",), ("on alt",))
    assert (read.orders[1].comments, read.orders[1].observations[0].comments) == (("second order",), ())


@pytest.mark.parametrize("sent, read", [
    ("\\H\\CRITICAL\\N\\ result", ("CRITICAL result",)),
    ("line one\\.br\\line two", ("line one\nline two",)),
    ("skip\\.sp\\one\\.sp 2\\two", ("skip\none\ntwo",)),
    ("\\.in+4\\indented\\.ti-2\\ and\\.sk 3\\ spaced", ("indented and spaced",)),
    ("\\.ce\\Centred\\.fi\\\\.nf\\", ("\nCentred",)),
    ("first\\X0D0A\\second \\XC3A9\\", ("first\nsecond é",)),
    ("first rep~second rep", ("first rep", "second rep")),
])
def test_formatting_in_a_comment_is_read_as_plain_text_and_refuses_nothing(sent: str, read: tuple[str, ...]) -> None:
    (observation,) = parsed(MSH, PID, OBR, ALT, f"NTE|1|L|{sent}").message.orders[0].observations
    assert observation.comments == read


AT = datetime(2026, 8, 11, 8, 20, tzinfo=timezone.utc)
ANSWERED = Header("SYNLAB-RESULTS", "SYNLAB-A", "FH-RESULTS", "FH", "SL0000000001-1", "P")
DIGEST = "b4a337348380f3944e1c0f6a2d5c7b8091a2b3c4d5e6f708192a3b4c5d6e7f80"
AE_ACTION = "Nothing in this message was filed. Send it corrected under a new message control id; the same bytes will be refused again."
AR_ACTION = "This interface does not take this message. Send what the interface agreement describes."


@pytest.mark.parametrize("processing_id", ["P", "T", "D"])
def test_the_reader_takes_each_processing_id_of_table_0103_and_says_which_it_read(processing_id: str) -> None:
    read = parsed(MSH.replace("|P|2.5.1", f"|{processing_id}|2.5.1"), PID, OBR, ALT)
    assert (read.message.processing_id, read.header.processing_id) == (processing_id, processing_id)


def test_the_header_is_what_the_msh_says_as_far_as_it_can_be_read() -> None:
    assert parsed(MSH, PID, OBR, ALT).header == ANSWERED
    # One field with an escape that cannot be decoded is echoed empty; the others still are.
    assert refused(MSH.replace("SYNLAB-RESULTS", "SYN\\Zxx\\"), PID, OBR, ALT).header == Header("", "SYNLAB-A", "FH-RESULTS", "FH", "SL0000000001-1", "P")
    assert refused(MSH.replace("|P|2.5.1", "|Q|2.5.1"), PID, OBR, ALT).header.processing_id == ""
    assert refused("PID|1||member-1").header == Header()


def test_the_acknowledgement_of_an_accepted_message_swaps_the_parties_and_echoes_the_control_id() -> None:
    ack = acknowledgement(ANSWERED, DIGEST, None, AT).decode()
    assert ack == "MSH|^~\\&|FH-RESULTS|FH|SYNLAB-RESULTS|SYNLAB-A|20260811082000+0000||ACK^R01^ACK|ACKb4a337348380f3944|P|2.5.1\rMSA|AA|SL0000000001-1\r"


@pytest.mark.parametrize("answered, own, written", [("T", "P", "T"), ("D", "P", "D"), ("P", "T", "P"), ("", "P", "P"), ("", "T", "T")])
def test_the_acknowledgement_carries_the_processing_id_of_the_message_it_answers(answered: str, own: str, written: str) -> None:
    header = Header("SYNLAB-RESULTS", "SYNLAB-A", "FH-RESULTS", "FH", "SL0000000001-1", answered)
    assert acknowledgement(header, DIGEST, None, AT, own).decode().split("\r")[0].split("|")[10] == written


def test_the_acknowledgement_of_unreadable_bytes_rejects_them_and_names_no_party_and_no_place() -> None:
    ack = acknowledgement(Header(), DIGEST, Refusal(Reason.NOT_A_MESSAGE, "a message starts with MSH"), AT).decode()
    assert ack.split("\r") == [
        "MSH|^~\\&|||||20260811082000+0000||ACK^R01^ACK|ACKb4a337348380f3944|P|2.5.1",
        "MSA|AR|", f"ERR|||100^Segment sequence error^HL70357|E|not_a_message^^L||a message starts with MSH|{AR_ACTION}", "",
    ]


def test_the_acknowledgements_control_id_is_the_first_seventeen_characters_of_the_digest_it_is_given() -> None:
    assert acknowledgement(ANSWERED, "0" * 64, None, AT).decode().split("\r")[0].split("|")[9] == "ACK00000000000000000"


def test_a_fault_of_a_whole_segment_is_written_in_err_2_without_a_field() -> None:
    ack = acknowledgement(ANSWERED, DIGEST, Refusal(Reason.SEGMENT_NOT_READ, "a second PID", Location("PID", 2)), AT).decode()
    assert ack.split("\r")[2] == f"ERR||PID^2|100^Segment sequence error^HL70357|E|segment_not_read^^L||a second PID|{AE_ACTION}"


# Every reason the reader gives, with the MSA-1 it earns and its ERR segment: where (ERR-2), the HL7 table 0357 code and text
# (ERR-3), severity (ERR-4), the reader's own reason (ERR-5), what was found (ERR-7) and what the lab does (ERR-8).
ERR_OF_EACH_REASON = {
    Reason.NOT_UTF8: ("AR", f"ERR||OBX^2^5|102^Data type error^HL70357|E|not_utf8^^L||what was found|{AR_ACTION}"),
    Reason.CHARACTER_SET: ("AR", f"ERR||OBX^2^5|103^Table value not found^HL70357|E|character_set^^L||what was found|{AR_ACTION}"),
    Reason.NOT_A_MESSAGE: ("AR", f"ERR||OBX^2^5|100^Segment sequence error^HL70357|E|not_a_message^^L||what was found|{AR_ACTION}"),
    Reason.NOT_ORU: ("AR", f"ERR||OBX^2^5|200^Unsupported message type^HL70357|E|not_oru^^L||what was found|{AR_ACTION}"),
    Reason.NOT_R01: ("AR", f"ERR||OBX^2^5|201^Unsupported event code^HL70357|E|not_r01^^L||what was found|{AR_ACTION}"),
    Reason.PROCESSING_ID: ("AR", f"ERR||OBX^2^5|202^Unsupported processing id^HL70357|E|processing_id^^L||what was found|{AR_ACTION}"),
    Reason.VERSION: ("AR", f"ERR||OBX^2^5|203^Unsupported version id^HL70357|E|version^^L||what was found|{AR_ACTION}"),
    Reason.NO_CONTROL_ID: ("AR", f"ERR||OBX^2^5|101^Required field missing^HL70357|E|no_control_id^^L||what was found|{AR_ACTION}"),
    Reason.MISSING_FIELD: ("AE", f"ERR||OBX^2^5|101^Required field missing^HL70357|E|missing_field^^L||what was found|{AE_ACTION}"),
    Reason.BAD_ESCAPE: ("AE", f"ERR||OBX^2^5|102^Data type error^HL70357|E|bad_escape^^L||what was found|{AE_ACTION}"),
    Reason.BAD_TIMESTAMP: ("AE", f"ERR||OBX^2^5|102^Data type error^HL70357|E|bad_timestamp^^L||what was found|{AE_ACTION}"),
    Reason.BAD_VALUE: ("AE", f"ERR||OBX^2^5|102^Data type error^HL70357|E|bad_value^^L||what was found|{AE_ACTION}"),
    Reason.UNKNOWN_CODE: ("AE", f"ERR||OBX^2^5|103^Table value not found^HL70357|E|unknown_code^^L||what was found|{AE_ACTION}"),
    Reason.SEGMENT_OUT_OF_PLACE: ("AE", f"ERR||OBX^2^5|100^Segment sequence error^HL70357|E|segment_out_of_place^^L||what was found|{AE_ACTION}"),
    Reason.SEGMENT_NOT_READ: ("AE", f"ERR||OBX^2^5|100^Segment sequence error^HL70357|E|segment_not_read^^L||what was found|{AE_ACTION}"),
    Reason.ORDER_NUMBERS_DISAGREE: ("AE", f"ERR||OBX^2^5|204^Unknown key identifier^HL70357|E|order_numbers_disagree^^L||what was found|{AE_ACTION}"),
    Reason.ORDER_CONTRADICTS_ITSELF: ("AE", f"ERR||OBX^2^5|207^Application internal error^HL70357|E|order_contradicts_itself^^L||what was found|{AE_ACTION}"),
}


def test_every_reason_the_reader_gives_has_its_err_segment_written_down() -> None:
    assert set(ERR_OF_EACH_REASON) == set(Reason)


@pytest.mark.parametrize("reason", list(Reason))
def test_the_acknowledgement_of_each_reason_carries_its_code_and_what_to_do(reason: Reason) -> None:
    ack = acknowledgement(ANSWERED, DIGEST, Refusal(reason, "what was found", Location("OBX", 2, 5)), AT).decode().split("\r")
    msa_1, err = ERR_OF_EACH_REASON[reason]
    assert ack[1:] == [f"MSA|{msa_1}|SL0000000001-1", err, ""]


def test_a_detail_that_holds_a_delimiter_or_a_line_break_is_escaped_in_err_7() -> None:
    ack = acknowledgement(ANSWERED, DIGEST, Refusal(Reason.BAD_VALUE, "OBX-5 'A|B^C' is\nnot one value", Location("OBX", 1, 5)), AT).decode()
    assert ack.split("\r")[2].split("|")[7] == "OBX-5 'A\\F\\B\\S\\C' is\\.br\\not one value"
