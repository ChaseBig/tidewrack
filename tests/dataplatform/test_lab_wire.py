"""The synthetic lab's writer: the bytes it writes, by hand, and that the reader reads back what the lab meant.

The lab (dataplatform/lab_wire.py) and the reader (dataplatform/hl7.py, oru.py) share no code. The
first tests here pin the lab's bytes against values written out by hand, so a bug in the lab is
caught without the reader. The last ones send what the lab writes through the reader, which is two
implementations agreeing.
"""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from dataplatform import lab_wire
from dataplatform.lab_wire import (
    Clock,
    Delimiters,
    SentCoded,
    SentId,
    SentNumeric,
    SentObservation,
    SentOrder,
    SentPatient,
    SentSpecimen,
    accession,
    batch_file,
    flags,
    lab_account_number,
    lab_patient_id,
    oru,
    partner_member_id,
    typed,
)
from dataplatform.oru import Parsed, read_oru

CENTRAL = timezone(timedelta(hours=-5))
DRAWN = datetime(2026, 8, 10, 9, 5, tzinfo=CENTRAL)
REPORTED = datetime(2026, 8, 11, 3, 5, tzinfo=CENTRAL)
WRITTEN = datetime(2026, 8, 11, 3, 12, tzinfo=CENTRAL)
HASH_BANG = Delimiters(field="#", component="!", repetition="@", escape="%", subcomponent="$")
PATIENT = SentPatient((SentId("0601995158", "SYNLAB", "PI"), SentId("member-1", "FH", "PT")), "Dummond", "Morgan", "F")


def test_the_lab_imports_nothing_from_the_reader_or_the_integration() -> None:
    tree = ast.parse(Path(lab_wire.__file__).read_text())
    imported = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)} | {
        alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    # Nothing from dataplatform.result_text either: the reader's NM check is built on its number pattern, and the lab has its own.
    assert imported == {"__future__", "re", "zlib", "dataclasses", "datetime", "enum", "typing", "dataplatform.lab_catalog", "generator.catalog"}


@pytest.mark.parametrize("text, sent", [("17", "NM"), ("17.5", "NM"), ("1.", "ST"), (".5", "ST"), ("17,5", "ST"), ("\u0661\u0667", "ST"), ("1e3", "ST")])
def test_the_lab_sends_only_ascii_digits_with_a_point_between_them_as_a_number(text: str, sent: str) -> None:
    assert typed(text)[0] == sent


@pytest.mark.parametrize("text, sent", [
    ("17.5", ("NM", "17.5")),
    ("<0.2", ("SN", SentNumeric("<", "0.2"))),
    (">=40", ("SN", SentNumeric(">=", "40"))),
    ("0/1", ("SN", SentNumeric("", "0", "/", "1"))),
    ("1:40", ("SN", SentNumeric("", "1", ":", "40"))),
    ("3+", ("SN", SentNumeric("", "3", "+"))),
    ("NOT  DETECTED", ("CWE", SentCoded("ND", "NOT  DETECTED"))),
    ("Repeatedly Reactive", ("CWE", SentCoded("RR", "Repeatedly Reactive"))),
    ("<1.0 NEG", ("ST", "<1.0 NEG")),
    ("RH(D) POSITIVE", ("ST", "RH(D) POSITIVE")),
    (None, ("", None)),
])
def test_the_lab_sends_each_text_as_its_value_type(text: str | None, sent: tuple[str, object]) -> None:
    assert typed(text) == sent


@pytest.mark.parametrize("text, reference_range, out_of_range, sent", [
    ("17.5", "6 - 29", False, ("N",)),
    ("35", "6 - 29", True, ("H",)),
    ("4", "6 - 29", True, ("L",)),
    ("130", "< 100", True, ("H",)),
    ("35", "> OR = 40 mg/dL", True, ("L",)),
    ("POSITIVE", "NEGATIVE", True, ("A",)),
    ("35", None, True, ("A",)),
    (None, "6 - 29", None, ()),
])
def test_the_lab_flags_a_result_by_the_side_of_the_range_it_is_on(text: str | None, reference_range: str | None, out_of_range: bool | None, sent: tuple[str, ...]) -> None:
    assert flags(text, reference_range, out_of_range) == sent


@pytest.mark.parametrize("value, sent", [
    ("A|B", "A\\F\\B"), ("A^B", "A\\S\\B"), ("A&B", "A\\T\\B"), ("A~B", "A\\R\\B"), ("A\\B", "A\\E\\B"), ("one\ntwo", "one\\.br\\two"), ("plain", "plain"),
])
def test_the_lab_escapes_each_delimiter_and_a_line_break_by_its_own_letters(value: str, sent: str) -> None:
    assert Delimiters().text(value) == sent


def test_the_lab_escapes_with_the_delimiters_a_message_declares() -> None:
    assert HASH_BANG.text("50% of #1 ! @home $5") == "50%E% of %F%1 %S% %R%home %T%5"
    assert HASH_BANG.components("ID", "", "", "SYNLAB", "PI") == "ID!!!SYNLAB!PI"
    assert Delimiters().components("3", "+", "", "") == "3^+"  # no empty component is left at the end
    assert Delimiters().segment("OBX", {1: "1", 3: "CODE", 5: "17.5"}) == "OBX|1||CODE||17.5"
    assert Delimiters().segment("OBX", {1: "1", 3: "CODE", 5: "", 14: ""}) == "OBX|1||CODE"  # nor an empty field at the end of a segment


def test_one_message_is_these_bytes() -> None:
    censored = SentObservation("98750603", "ALT", "2", "SN", SentNumeric("<", "6.12"), "U/L", "6 - 29", ("L", "D"), "F")
    alt = SentObservation("98750603", "ALT", "1", "NM", "17.5", "U/L", "6 - 29", ("N",), "F", DRAWN, ("Hemolyzed & repeated",), "\\H\\Recollect\\N\\")
    order = SentOrder("req-1", "SL0000000001", ("SL-LIVER", "Liver"), DRAWN, REPORTED, "F", (alt, censored), ("Fasting: YES",))
    assert oru("SL0000000001-1", "SYNLAB-A", WRITTEN, PATIENT, (order,)).decode().split("\r") == [
        "MSH|^~\\&|SYNLAB-RESULTS|SYNLAB-A|FH-RESULTS|FH|20260811031200-0500||ORU^R01^ORU_R01|SL0000000001-1|P|2.5.1",
        "PID|1||0601995158^^^SYNLAB^PI~member-1^^^FH^PT||Dummond^Morgan|||F",
        "ORC|RE|req-1|SL0000000001",
        "OBR|1|req-1|SL0000000001|SL-LIVER^Liver^L|||20260810090500-0500|||||||||||||||20260811030500-0500|||F",
        "NTE|1|L|Fasting: YES",
        "OBX|1|NM|98750603^ALT^L^1742-6^ALT^LN|1|17.5|U/L|6 - 29|N|||F|||20260810090500-0500",
        "NTE|1|L|Hemolyzed \\T\\ repeated",
        "NTE|2|L|\\H\\Recollect\\N\\",
        "OBX|2|SN|98750603^ALT^L^1742-6^ALT^LN|2|<^6.12|U/L|6 - 29|L~D|||F",
        "",
    ]


def test_a_facility_that_writes_local_time_to_the_minute_sends_no_seconds_and_no_offset_except_in_msh_7() -> None:
    mountain = timezone(timedelta(hours=-6))
    drawn, reported = datetime(2026, 8, 10, 18, 35, tzinfo=mountain), datetime(2026, 8, 11, 4, 35, tzinfo=mountain)
    coded = SentObservation("91234567", "Protein, Urine", "1", "CWE", SentCoded("NEG", "NEGATIVE"), None, "NEGATIVE", ("N",), "F", drawn)
    order = SentOrder("req-1", "SL0000000001", ("SL-URINE", "Urinalysis"), drawn, reported, "F", (coded,))
    lines = oru("M-1", "SYNLAB-B", reported + timedelta(minutes=7), PATIENT, (order,), segment_end="\r\n", processing_id="T", clock=Clock.LOCAL_TO_THE_MINUTE)
    assert lines.decode().split("\r\n") == [
        "MSH|^~\\&|SYNLAB-RESULTS|SYNLAB-B|FH-RESULTS|FH|20260811044200-0600||ORU^R01^ORU_R01|M-1|T|2.5.1",
        "PID|1||0601995158^^^SYNLAB^PI~member-1^^^FH^PT||Dummond^Morgan|||F",
        "ORC|RE|req-1|SL0000000001",
        "OBR|1|req-1|SL0000000001|SL-URINE^Urinalysis^L|||202608101835|||||||||||||||202608110435|||F",
        "OBX|1|CWE|91234567^Protein, Urine^L|1|NEG^NEGATIVE^L||NEGATIVE|N|||F|||202608101835",
        "",
    ]


def test_an_order_given_a_specimen_is_written_with_its_spm_between_the_obr_and_its_comments_and_the_first_obx() -> None:
    alt = SentObservation("98750603", "ALT", "1", "NM", "17.5", "U/L", "6 - 29", ("N",), "F")
    order = SentOrder("req-1", "SL0000000001", ("SL-LIVER", "Liver"), DRAWN, REPORTED, "F", (alt,), ("Fasting: YES",), SentSpecimen("SL0000000001-S1", "BLD", "Whole blood"))
    assert oru("SL0000000001-1", "SYNLAB-A", WRITTEN, PATIENT, (order,)).decode().split("\r")[3:] == [
        "OBR|1|req-1|SL0000000001|SL-LIVER^Liver^L|||20260810090500-0500|||||||||||||||20260811030500-0500|||F",
        "NTE|1|L|Fasting: YES",
        "SPM|1|SL0000000001-S1||BLD^Whole blood^HL70487",
        "OBX|1|NM|98750603^ALT^L^1742-6^ALT^LN|1|17.5|U/L|6 - 29|N|||F",
        "",
    ]


def test_a_batch_file_wraps_its_messages_and_counts_them() -> None:
    assert batch_file("SYNLAB-A", [b"MSH|a\r", b"MSH|b\rPID|1\r"], WRITTEN, "FILE-7") == (
        b"FHS|^~\\&|SYNLAB-RESULTS|SYNLAB-A|FH-RESULTS|FH|20260811031200-0500||||FILE-7\r"
        b"BHS|^~\\&|SYNLAB-RESULTS|SYNLAB-A|FH-RESULTS|FH|20260811031200-0500||||FILE-7-1\r"
        b"MSH|a\rMSH|b\rPID|1\rBTS|2\rFTS|1\r")


def test_the_labs_identifiers_for_a_member_and_an_order() -> None:
    # CRC-32 of `member-1`, of `member-1` reversed, and of `req-1`, each in ten decimal digits.
    assert lab_patient_id("member-1") == SentId("2325991474", "SYNLAB", "PI")
    assert lab_account_number("member-1") == SentId("A1874748893", "SYNLAB", "AN")
    assert partner_member_id("member-1") == SentId("member-1", "FH", "PT")
    assert accession("req-1") == "SL1829706545"


DELIMITERS = "|^~\\&#!@%$"
# Any text a value may hold: no control character, and none of the marks, embeddings, overrides and isolates that reorder text.
REORDERING = "\N{ARABIC LETTER MARK}\N{LEFT-TO-RIGHT MARK}\N{RIGHT-TO-LEFT MARK}\N{LEFT-TO-RIGHT EMBEDDING}\N{RIGHT-TO-LEFT EMBEDDING}\N{POP DIRECTIONAL FORMATTING}\N{LEFT-TO-RIGHT OVERRIDE}\N{RIGHT-TO-LEFT OVERRIDE}\N{LEFT-TO-RIGHT ISOLATE}\N{RIGHT-TO-LEFT ISOLATE}\N{FIRST STRONG ISOLATE}\N{POP DIRECTIONAL ISOLATE}\N{LINE SEPARATOR}\N{PARAGRAPH SEPARATOR}"
WORDS = st.text(
    alphabet=st.characters(codec="utf-8", exclude_categories=["Cc"], exclude_characters=REORDERING) | st.sampled_from(DELIMITERS), min_size=1, max_size=30,
).filter(str.strip)
ANY_DELIMITERS = st.permutations(list(DELIMITERS)).map(lambda c: Delimiters(*c[:5]))


@settings(max_examples=150)
@given(ANY_DELIMITERS, st.sampled_from(["\r", "\n", "\r\n"]), WORDS, WORDS, WORDS, st.lists(WORDS, max_size=3), WORDS)
def test_what_the_lab_writes_under_any_delimiters_the_reader_reads_as_the_lab_meant_it(
    delimiters: Delimiters, end: str, text: str, reference_range: str, name: str, comments: list[str], member: str,
) -> None:
    sent = SentObservation("98750603", name, "1", "ST", text, "U/L", reference_range, ("N",), "F", DRAWN, tuple(comments))
    order = SentOrder("req-1", "SL0000000001", ("SL-LIVER", "Liver"), DRAWN, REPORTED, "F", (sent,), ("order note",))
    patient = SentPatient((SentId("0601995158", "SYNLAB", "PI"), SentId(member, "FH", "PT")), "Dummond", "Morgan", "F")
    read = read_oru(oru("SL0000000001-1", "SYNLAB-A", WRITTEN, patient, (order,), delimiters, end))
    assert isinstance(read, Parsed), read
    (observation,) = read.message.orders[0].observations
    assert (observation.value, observation.reference_range, observation.name, observation.comments) == (text, reference_range, name, tuple(comments))
    assert read.message.patient_ids[1].id == member and read.message.orders[0].comments == ("order note",)
    assert (read.message.orders[0].observed_at, read.message.orders[0].reported_at, read.message.sent_at) == (DRAWN, REPORTED, WRITTEN)
