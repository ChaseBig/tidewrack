"""A batch file of messages: split by its envelope, refused whole when it was cut, each message answered on its own."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone

import duckdb
import pytest
from hypothesis import given
from hypothesis import strategies as st

from dataplatform.hl7 import DEFAULT_ENCODING
from dataplatform.hl7_batch import BatchSyntaxError, FileReceipt, receive_file, split
from dataplatform.lab_memory import WarehouseMemory
from dataplatform.lab_receiver import Ack, Disposal, OrderBook, ProcessMemory, Receiver

ARRIVED = datetime(2026, 8, 11, 8, 20, tzinfo=timezone.utc)
ORDERS = OrderBook(members={"req-1": "member-1"}, results={("req-1", "98750603", "1"): "result-alt-1", ("req-1", "98750603", "2"): "result-alt-2"})
FHS = "FHS|^~\\&|SYNLAB-RESULTS|SYNLAB-A|FH-RESULTS|FH|20260811081000+0000||||FILE-7"
BHS = "BHS|^~\\&|SYNLAB-RESULTS|SYNLAB-A|FH-RESULTS|FH|20260811081000+0000||||FILE-7-1"


def oru(control_id: str, status: str = "F", sub_id: str = "1") -> list[str]:
    return [
        f"MSH|^~\\&|SYNLAB-RESULTS|SYNLAB-A|FH-RESULTS|FH|20260811081500+0000||ORU^R01^ORU_R01|{control_id}|P|2.5.1",
        "PID|1||0601995158^^^SYNLAB^PI~member-1^^^FH^PT||Dummond^Morgan|||F",
        "OBR|1|req-1|SL0000000001|SL-LIVER^Liver^L|||20260810140500+0000|||||||||||||||20260811080500+0000|||A",
        f"OBX|1|NM|98750603^ALT^L|{sub_id}|17.5|U/L|6 - 29|N|||{status}",
    ]


def file_of(*lines: str, end: str = "\r") -> bytes:
    return "".join(line + end for line in lines).encode()


def received(*lines: str, receiver: Receiver | None = None) -> FileReceipt:
    return receive_file(file_of(*lines), receiver or Receiver(ORDERS), ARRIVED)


def test_each_message_of_a_whole_file_is_received_and_one_bad_message_withholds_no_other() -> None:
    receipt = received(FHS, BHS, *oru("M-1"), *oru("M-2", status="I"), *oru("M-3", sub_id="2"), "BTS|3", "FTS|1")
    assert (receipt.refusal, [r.outcome for r in receipt.receipts]) == (None, [Ack.ACCEPTED, Ack.ERROR, Ack.ACCEPTED])
    assert [[row["result_id"] for row in r.rows] for r in receipt.receipts] == [["result-alt-1"], [], ["result-alt-2"]]
    ack = receipt.acks.decode().split("\r")
    assert [line[:3] for line in ack] == ["FHS", "BHS", "MSH", "MSA", "MSH", "MSA", "ERR", "MSH", "MSA", "BTS", "FTS", ""]
    assert (ack[3], ack[5], ack[8], ack[9], ack[10]) == ("MSA|AA|M-1", "MSA|AE|M-2", "MSA|AA|M-3", "BTS|3", "FTS|1")
    assert ack[6].startswith("ERR||OBX^1^5|102^Data type error^HL70357|E|value_in_process^^L||OBX-11 is I, a result with no value yet, and OBX-5 holds a value")


def test_the_ack_file_is_itself_a_whole_batch_file_of_one_acknowledgement_per_message() -> None:
    acks = received(FHS, BHS, *oru("M-1"), *oru("M-2", sub_id="2"), "BTS|2", "FTS|1").acks.decode()
    assert [message.split("\r")[1] for message in split(acks)] == ["MSA|AA|M-1", "MSA|AA|M-2"]


def test_the_ack_file_names_the_file_and_the_batch_it_answers() -> None:
    data = file_of(FHS, BHS, *oru("M-1"), "BTS|1", "FTS|1")
    own = hashlib.sha256(data).hexdigest()[:16]
    # The parties swapped, the arrival time, the ACK file's own control id from the digest of the file, and the control id answered.
    assert receive_file(data, Receiver(ORDERS), ARRIVED).acks.decode().split("\r")[:2] == [
        f"FHS|^~\\&|FH-RESULTS|FH|SYNLAB-RESULTS|SYNLAB-A|20260811082000+0000||||ACKF{own}|FILE-7",
        f"BHS|^~\\&|FH-RESULTS|FH|SYNLAB-RESULTS|SYNLAB-A|20260811082000+0000||||ACKB{own}|FILE-7-1",
    ]


def test_a_refused_file_and_a_file_with_no_envelope_are_answered_with_what_their_headers_give() -> None:
    cut = file_of(FHS, BHS, *oru("M-1"))
    assert receive_file(cut, Receiver(ORDERS), ARRIVED).acks.decode().split("\r")[:2] == [
        f"FHS|^~\\&|FH-RESULTS|FH|SYNLAB-RESULTS|SYNLAB-A|20260811082000+0000||||ACKF{hashlib.sha256(cut).hexdigest()[:16]}|FILE-7",
        f"BHS|^~\\&|FH-RESULTS|FH|SYNLAB-RESULTS|SYNLAB-A|20260811082000+0000||||ACKB{hashlib.sha256(cut).hexdigest()[:16]}|FILE-7-1",
    ]
    bare = file_of(*oru("M-1"))
    assert receive_file(bare, Receiver(ORDERS), ARRIVED).acks.decode().split("\r")[:2] == [
        f"FHS|^~\\&|||||20260811082000+0000||||ACKF{hashlib.sha256(bare).hexdigest()[:16]}",
        f"BHS|^~\\&|||||20260811082000+0000||||ACKB{hashlib.sha256(bare).hexdigest()[:16]}",
    ]


@pytest.mark.parametrize("lines, named", [
    # Cut on a message boundary: every message left is whole, and only the envelope shows it.
    ((FHS, BHS, *oru("M-1"), *oru("M-2")), "the last batch has no BTS: the file was cut short"),
    ((FHS, BHS, *oru("M-1"), *oru("M-2"), "BTS|3", "FTS|1"), "BTS-1 says 3 message(s) and the file holds 2: the file was cut short or put together wrongly"),
    ((FHS, BHS, *oru("M-1"), "BTS|1"), "the file has an FHS and no FTS: the file was cut short"),
    ((FHS, BHS, *oru("M-1"), "BTS|1", "FTS|2"), "FTS-1 says 2 batch(es) and the file holds 1: the file was cut short or put together wrongly"),
    # A count below what the file holds is as wrong as one above it: two files joined, or a trailer left from an earlier write.
    ((FHS, BHS, *oru("M-1"), *oru("M-2"), "BTS|1", "FTS|1"), "BTS-1 says 1 message(s) and the file holds 2: the file was cut short or put together wrongly"),
    ((FHS, BHS, *oru("M-1"), "BTS|0", "FTS|1"), "BTS-1 says 0 message(s) and the file holds 1: the file was cut short or put together wrongly"),
    ((FHS, BHS, *oru("M-1"), "BTS|1", BHS, *oru("M-2"), "BTS|1", "FTS|1"), "FTS-1 says 1 batch(es) and the file holds 2: the file was cut short or put together wrongly"),
    ((FHS, BHS, *oru("M-1"), "BTS|1", "FTS|0"), "FTS-1 says 0 batch(es) and the file holds 1: the file was cut short or put together wrongly"),
    ((FHS, BHS, *oru("M-1"), "BTS|1", BHS, *oru("M-2"), "BTS|1", "FTS|3"), "FTS-1 says 3 batch(es) and the file holds 2: the file was cut short or put together wrongly"),
    ((FHS, BHS, *oru("M-1"), "BTS|one", "FTS|1"), "BTS-1 is 'one', which is not a count"),
    ((FHS, BHS, *oru("M-1"), "BTS|1", "FTS|-1"), "FTS-1 is '-1', which is not a count"),
    # A trailer is read with the separator of its own header: the file's for FTS, the batch's for BTS.
    (("FHS|^~\\&|SYNLAB", "BHS#^~\\&#SYNLAB", *oru("M-1"), "BTS#1", "FTS|5"), "FTS-1 says 5 batch(es) and the file holds 1: the file was cut short or put together wrongly"),
    (("FHS#^~\\&#SYNLAB", "BHS|^~\\&|SYNLAB", *oru("M-1"), "BTS|1", "FTS#5"), "FTS-1 says 5 batch(es) and the file holds 1: the file was cut short or put together wrongly"),
    (("FHS#^~\\&#SYNLAB", "BHS|^~\\&|SYNLAB", *oru("M-1"), "BTS|1", "FTS|1"), "FTS is not followed by '#', the field separator its FHS declared"),
    ((FHS, BHS, *oru("M-1"), "BTS#1", "FTS|1"), "BTS is not followed by '|', the field separator its BHS declared"),
    ((FHS, "BHS", *oru("M-1"), "BTS|1", "FTS|1"), "BHS declares no field separator, so its trailer cannot be read"),
    # A message between two batches is in no batch, so no trailer counts it.
    ((FHS, BHS, *oru("M-1"), "BTS|1", *oru("M-2"), "FTS|1"), "MSH after a BTS and outside any batch: no trailer counts this message, so a cut after it could not be seen"),
    ((FHS, BHS, *oru("M-1"), "FTS|1"), "FTS inside a batch that has no BTS: the batch was cut short"),
    ((*oru("M-1"), "BTS|1"), "BTS with no BHS before it: a batch trailer closes a batch"),
    ((BHS, *oru("M-1"), "BTS|1", "FTS|1"), "FTS with no FHS before it: a file trailer closes a file"),
    ((FHS, BHS, BHS, *oru("M-1"), "BTS|1", "FTS|1"), "a BHS inside a batch that has no BTS yet"),
    ((BHS, FHS, *oru("M-1"), "BTS|1", "FTS|1"), "FHS is not the first segment of the file"),
    ((FHS, BHS, *oru("M-1"), "BTS|1", "FTS|1", *oru("M-2")), "MSH after FTS: the file trailer is the last segment of a file"),
    ((FHS, BHS, "PID|1||member-1", *oru("M-1"), "BTS|1", "FTS|1"), "'PID' outside any message: a file holds FHS, BHS, messages that each start with MSH, BTS and FTS"),
    ((FHS, BHS, "BTS|0", "FTS|1"), "the file holds no message"),
    ((), "the file holds no message"),
    (("\N{ZERO WIDTH NO-BREAK SPACE}" + FHS, BHS, *oru("M-1"), "BTS|1", "FTS|1"), "the file starts with a byte order mark (U+FEFF); the sender or the transport removes it"),
    (("\x0b" + FHS, BHS, *oru("M-1"), "BTS|1", "FTS|1"), "the file starts with an MLLP start byte (0x0B); MLLP frames a message on a connection, not a file"),
])
def test_a_file_that_is_not_whole_is_refused_by_name_and_no_message_of_it_is_received(lines: tuple[str, ...], named: str) -> None:
    memory = ProcessMemory()
    receipt = received(*lines, receiver=Receiver(ORDERS, memory=memory))
    assert (receipt.refusal, receipt.receipts) == (named, ())
    # The file is kept as one refused delivery, and no message of it is: nothing is filed and no control id is applied.
    assert [(kept.disposal, kept.message, kept.ack, kept.rows) for kept in memory.landed] == [(Disposal.REFUSED, file_of(*lines), receipt.acks, ())]
    assert (memory.messages, memory.results) == ({}, {})
    trailer, *rest = receipt.acks.decode().split("\r")[2:]
    # BTS-2 carries the reason with any delimiter in it escaped, as every field is.
    assert (trailer[:6], DEFAULT_ENCODING.unescape(trailer[6:]), rest) == ("BTS|0|", named, ["FTS|1", ""])


def test_a_file_that_is_not_utf_8_is_refused_by_the_byte() -> None:
    receipt = receive_file(b"FHS|^~\\&|SYN\xffLAB\r", Receiver(ORDERS), ARRIVED)
    assert receipt.refusal == "the file is not UTF-8: byte 12 is b'\\xff'"


LAB_MESSAGES_ROW = "seq, received_at, sending_application, sending_facility, control_id, digest, disposal, ack_code, reason, err_code, err_location, err_detail"


def test_a_file_refused_by_its_envelope_leaves_a_row_with_its_bytes_and_its_ack_in_the_warehouse() -> None:
    """One message under a BTS that counts three."""
    cut = file_of(FHS, BHS, *oru("M-1"), "BTS|3", "FTS|1")
    con = duckdb.connect(":memory:")
    try:
        receipt = receive_file(cut, Receiver(ORDERS, memory=WarehouseMemory(con)), ARRIVED)
        rows = con.execute(f"SELECT {LAB_MESSAGES_ROW}, message, ack, bronze_rows, held, notices FROM lab_messages").fetchall()
    finally:
        con.close()
    why = "BTS-1 says 3 message(s) and the file holds 1: the file was cut short or put together wrongly"
    assert receipt.refusal == why
    assert rows == [(
        1, "2026-08-11T08:20:00Z", "SYNLAB-RESULTS", "SYNLAB-A", "FILE-7", hashlib.sha256(cut).hexdigest(), "refused", "AR",
        "batch_file_not_whole", "100", None, why, cut, receipt.acks, "[]", "[]", "[]")]


def test_a_file_that_is_not_utf_8_leaves_a_row_that_names_no_sender() -> None:
    data = b"FHS|^~\\&|SYN\xffLAB\r"
    con = duckdb.connect(":memory:")
    try:
        receive_file(data, Receiver(ORDERS, memory=WarehouseMemory(con)), ARRIVED)
        rows = con.execute(f"SELECT {LAB_MESSAGES_ROW}, message FROM lab_messages").fetchall()
    finally:
        con.close()
    assert rows == [(
        1, "2026-08-11T08:20:00Z", "", "", "", hashlib.sha256(data).hexdigest(), "refused", "AR", "batch_file_not_utf8", "102", None,
        "the file is not UTF-8: byte 12 is b'\\xff'", data)]


@pytest.mark.parametrize("end", ["\r", "\n", "\r\n"], ids=["CR", "LF", "CRLF"])
@pytest.mark.parametrize("spoiled", [b"Dummond", b"FILE-7-1"], ids=["in PID-5", "in the BHS"])
def test_a_file_that_is_not_utf_8_after_a_clean_fhs_is_kept_and_answered_under_the_sender_and_control_id_its_fhs_names(
    end: str, spoiled: bytes,
) -> None:
    """The bad byte stands after the FHS line, which is read as the file's header all the same."""
    data = file_of(FHS, BHS, *oru("M-1"), "BTS|1", "FTS|1", end=end).replace(spoiled, spoiled[:4] + b"\xff" + spoiled[5:], 1)
    con = duckdb.connect(":memory:")
    try:
        receipt = receive_file(data, Receiver(ORDERS, memory=WarehouseMemory(con)), ARRIVED)
        rows = con.execute("SELECT sending_application, sending_facility, control_id, reason FROM lab_messages").fetchall()
    finally:
        con.close()
    assert rows == [("SYNLAB-RESULTS", "SYNLAB-A", "FILE-7", "batch_file_not_utf8")]
    assert receipt.acks.split(b"\r")[0].endswith(b"|FILE-7")  # FHS-12, the file control id the ACK file answers


def test_a_refused_file_then_the_file_sent_whole_files_its_message_once() -> None:
    con = duckdb.connect(":memory:")
    try:
        receive_file(file_of(FHS, BHS, *oru("M-1"), "BTS|3", "FTS|1"), Receiver(ORDERS, memory=WarehouseMemory(con)), ARRIVED)
        whole = receive_file(file_of(FHS, BHS, *oru("M-1"), "BTS|1", "FTS|1"), Receiver(ORDERS, memory=WarehouseMemory(con)), ARRIVED)
        kept = con.execute("SELECT disposal, control_id FROM lab_messages ORDER BY seq").fetchall()
    finally:
        con.close()
    assert [(r.outcome, r.resend, len(r.rows)) for r in whole.receipts] == [(Ack.ACCEPTED, False, 1)]
    assert kept == [("refused", "FILE-7"), ("filed", "M-1")]


def test_a_reason_that_holds_a_delimiter_is_escaped_in_the_batch_comment() -> None:
    acks = received(FHS, BHS, "Z|1", "BTS|0", "FTS|1").acks.decode()
    assert acks.split("\r")[2] == "BTS|0|'Z\\F\\1' outside any message: a file holds FHS, BHS, messages that each start with MSH, BTS and FTS"


def test_a_trailer_that_states_no_count_is_taken() -> None:
    receipt = received(FHS, BHS, *oru("M-1"), "BTS", "FTS")
    assert (receipt.refusal, [r.outcome for r in receipt.receipts]) == (None, [Ack.ACCEPTED])


def test_a_file_of_two_batches_and_one_of_messages_with_no_envelope_are_both_read() -> None:
    two_batches = received(FHS, BHS, *oru("M-1"), "BTS|1", BHS, *oru("M-2", sub_id="2"), "BTS|1", "FTS|2")
    assert [r.ack.decode().split("\r")[1] for r in two_batches.receipts] == ["MSA|AA|M-1", "MSA|AA|M-2"]
    bare = received(*oru("M-1"), *oru("M-2", sub_id="2"))
    assert (bare.refusal, [r.outcome for r in bare.receipts]) == (None, [Ack.ACCEPTED, Ack.ACCEPTED])


def test_a_trailer_is_read_with_the_field_separator_its_header_declares() -> None:
    receipt = received("FHS#!@%$#SYNLAB", "BHS#!@%$#SYNLAB", *oru("M-1"), "BTS#2", "FTS#1")
    assert receipt.refusal == "BTS-1 says 2 message(s) and the file holds 1: the file was cut short or put together wrongly"


@pytest.mark.parametrize("end", ["\r", "\n", "\r\n"])
def test_a_message_goes_to_the_integration_in_the_bytes_the_file_holds_so_its_resend_alone_is_a_resend(end: str) -> None:
    receiver = Receiver(ORDERS)
    in_file = receive_file(file_of(FHS, BHS, *oru("M-1"), "BTS|1", "FTS|1", end=end), receiver, ARRIVED)
    alone = receiver.receive(file_of(*oru("M-1"), end=end), ARRIVED)
    assert (in_file.receipts[0].outcome, alone.outcome, alone.resend) == (Ack.ACCEPTED, Ack.ACCEPTED, True)


def test_a_message_is_filed_from_a_file_as_it_is_filed_alone() -> None:
    assert received(FHS, BHS, *oru("M-1"), "BTS|1", "FTS|1").receipts[0] == Receiver(ORDERS).receive(file_of(*oru("M-1")), ARRIVED)


def test_split_raises_its_own_error_for_a_batch_with_no_trailer() -> None:
    with pytest.raises(BatchSyntaxError, match="the last batch has no BTS"):
        split(BHS + "\r" + "\r".join(oru("M-1")))


PIECES = [FHS, BHS, "BTS|1", "BTS|2", "BTS", "FTS|1", "FTS", "PID|1", "\x0b", "\x1c", "\N{ZERO WIDTH NO-BREAK SPACE}", "", *oru("M-1")]


@given(st.lists(st.sampled_from(PIECES), max_size=14), st.sampled_from(["\r", "\n", "\r\n", ""]))
def test_whatever_a_file_holds_it_is_answered_with_an_ack_file_that_counts_its_acknowledgements(pieces: list[str], end: str) -> None:
    receipt = receive_file("".join(piece + end for piece in pieces).encode(), Receiver(ORDERS), ARRIVED)
    lines = receipt.acks.decode().split("\r")
    assert (lines[0][:9], lines[1][:9], lines[-2], lines[-1]) == ("FHS|^~\\&|", "BHS|^~\\&|", "FTS|1", "")
    assert lines[-3].split("|")[1] == str(len(receipt.receipts)) and (receipt.refusal is None) == bool(receipt.receipts)
