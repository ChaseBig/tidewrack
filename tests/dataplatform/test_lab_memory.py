"""The lab integration's memory in the warehouse: one row for every delivery, and what a restart or a second integration must not forget."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import duckdb
import pytest

from dataplatform.lab_memory import WarehouseMemory, filed_rows
from dataplatform.lab_receiver import Ack, Disposal, FilingReason, Held, MemoryMoved, OrderBook, ProcessMemory, Receipt, Receiver, Sender

ARRIVED = datetime(2026, 8, 11, 8, 20, tzinfo=timezone.utc)
LATER = datetime(2026, 8, 12, 9, 20, tzinfo=timezone.utc)
ORDERS = OrderBook(members={"req-1": "member-1"}, results={("req-1", "98750603", "1"): "result-alt-1", ("req-1", "98750603", "2"): "result-alt-2"})
PID = "PID|1||0601995158^^^SYNLAB^PI~member-1^^^FH^PT||Dummond^Morgan|||F"
CANNOT_OBTAIN = "OBX-11 X: the lab cannot obtain this result; nothing is filed, and a person cancels or redraws it"
FINAL, CORRECTED, CORRECTED_LATER = "20260811080500+0000", "20260812080500+0000", "20260813080500+0000"


def message(control_id: str, status: str, reported: str, value: str, held_too: bool = False, processing_id: str = "P") -> bytes:
    lines = [
        f"MSH|^~\\&|SYNLAB-RESULTS|SYNLAB-A|FH-RESULTS|FH|20260811081500+0000||ORU^R01^ORU_R01|{control_id}|{processing_id}|2.5.1",
        PID,
        f"OBR|1|req-1|SL0000000001|SL-LIVER^Liver^L|||20260810140500+0000|||||||||||||||{reported}|||{'A' if held_too else status}",
        f"OBX|1|NM|98750603^ALT^L|1|{value}|U/L|6 - 29|N|||{status}",
    ]
    if held_too:
        lines.append("OBX|2||98750603^ALT^L|2|||||||X")
    return "".join(line + "\r" for line in lines).encode()


class Restarts:
    """An integration that is a new process for every message: each `receive` opens the warehouse file, files one message and closes it."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def receive(self, data: bytes, at: datetime) -> Receipt:
        con = duckdb.connect(str(self.path))
        try:
            return Receiver(ORDERS, memory=WarehouseMemory(con)).receive(data, at)
        finally:
            con.close()


@pytest.fixture
def restarting(tmp_path: Path) -> Restarts:
    return Restarts(tmp_path / "warehouse.duckdb")


def versions(receipt: Receipt) -> list[tuple[str, int, str | None]]:
    return [(row["message_id"], row["result_version"], row["result_text"]) for row in receipt.rows]


def test_a_resend_after_a_restart_is_still_a_resend_and_carries_what_the_first_held(restarting: Restarts) -> None:
    first = restarting.receive(message("M-1", "F", FINAL, "17.5", held_too=True), ARRIVED)
    again = restarting.receive(message("M-1", "F", FINAL, "17.5", held_too=True), LATER)
    assert (first.resend, again.resend, again.outcome) == (False, True, Ack.ACCEPTED)
    assert first.held == again.held == (Held("result-alt-2", CANNOT_OBTAIN),)
    assert [(row["result_id"], row["result_text"], row["result_version"], row["ingested_at"]) for row in again.rows] == [
        ("result-alt-1", "17.5", 1, "2026-08-12T09:20:00Z")]


def test_a_control_id_reused_for_other_content_after_a_restart_is_still_refused(restarting: Restarts) -> None:
    restarting.receive(message("M-1", "F", FINAL, "17.5"), ARRIVED)
    reused = restarting.receive(message("M-1", "C", CORRECTED, "19.0"), LATER)
    assert (reused.outcome, reused.refusal and reused.refusal.reason, reused.rows) == (Ack.ERROR, FilingReason.CONTROL_ID_REUSED, ())


def test_corrections_are_numbered_across_restarts_and_one_that_arrives_late_moves_the_later_one_up(restarting: Restarts) -> None:
    sent = (("F-1", "F", FINAL, "17.5"), ("C-2", "C", CORRECTED_LATER, "19.5"), ("C-1", "C", CORRECTED, "18.5"), ("C-2", "C", CORRECTED_LATER, "19.5"))
    assert [versions(restarting.receive(message(*one), ARRIVED)) for one in sent] == [
        [("F-1", 1, "17.5")], [("C-2", 2, "19.5")], [("C-1", 2, "18.5"), ("C-2", 3, "19.5")], [("C-2", 3, "19.5")]]


def test_every_correction_filed_before_a_restart_is_numbered_among_when_an_earlier_one_arrives_after_it(restarting: Restarts) -> None:
    sent = (("C-1", "C", CORRECTED, "18.5"), ("C-2", "C", CORRECTED_LATER, "19.5"), ("C-0", "C", FINAL, "18.0"))
    assert [versions(restarting.receive(message(*one), ARRIVED)) for one in sent] == [
        [("C-1", 2, "18.5")], [("C-2", 3, "19.5")], [("C-0", 2, "18.0"), ("C-1", 3, "18.5"), ("C-2", 4, "19.5")]]


def test_a_version_conflict_filed_before_a_restart_is_told_again_with_its_resend_and_kept_in_its_row(restarting: Restarts) -> None:
    restarting.receive(message("C-A", "C", CORRECTED, "18.0"), ARRIVED)
    told = restarting.receive(message("C-B", "C", CORRECTED, "19.0"), ARRIVED)
    again = restarting.receive(message("C-B", "C", CORRECTED, "19.0"), LATER)
    def said(receipt: Receipt) -> list[tuple[str, str, str, str]]:
        return [(n.reason.slug, n.reason.hl7_code, str(n.location), n.detail) for n in receipt.notices]

    assert said(told) == [(
        "version_conflict", "207", "OBX^1^5",
        "result 98750603 sub-id 1 has a correction reported at 2026-08-12T08:05:00Z on file from message C-A with another reading; both are filed "
        "at version 2, the one whose control id sorts first as text stands for it, and the other is set aside as a version conflict")]
    assert (again.resend, said(again)) == (True, said(told))
    assert again.ack.split(b"\r")[2:] == told.ack.split(b"\r")[2:]
    con = duckdb.connect(str(restarting.path))
    try:
        stored = con.execute("SELECT control_id, notices FROM lab_messages ORDER BY seq").fetchall()
    finally:
        con.close()
    assert [(control_id, [notice[:3] for notice in json.loads(notices)]) for control_id, notices in stored] == [
        ("C-A", []), ("C-B", [["version_conflict", "207", "OBX^1^5"]]), ("C-B", [["version_conflict", "207", "OBX^1^5"]])]


def test_a_second_final_that_contradicts_one_filed_before_a_restart_is_refused(restarting: Restarts) -> None:
    restarting.receive(message("F-1", "F", FINAL, "17.5"), ARRIVED)
    second = restarting.receive(message("F-2", "F", "20260811090500+0000", "19.0"), LATER)
    assert (second.outcome, second.refusal and second.refusal.reason) == (Ack.ERROR, FilingReason.FINAL_CONTRADICTS_THE_FIRST)


def _columns(con: duckdb.DuckDBPyConnection, columns: str) -> list[tuple[Any, ...]]:
    return con.execute(f"SELECT {columns} FROM lab_messages ORDER BY seq").fetchall()


def test_every_delivery_leaves_one_row_whether_it_was_filed_resent_or_refused() -> None:
    con = duckdb.connect(":memory:")
    receiver = Receiver(ORDERS, memory=WarehouseMemory(con))
    filed = message("M-1", "F", FINAL, "17.5", held_too=True)
    training = message("M-2", "F", FINAL, "99.0", processing_id="T")
    contradicting = message("M-3", "F", FINAL, "19.0")
    for data, at in ((filed, ARRIVED), (filed, LATER), (training, LATER), (contradicting, LATER), (b"PID|1||member-1", LATER)):
        receiver.receive(data, at)
    assert _columns(con, "seq, received_at, sending_application, sending_facility, control_id, disposal, ack_code") == [
        (1, "2026-08-11T08:20:00Z", "SYNLAB-RESULTS", "SYNLAB-A", "M-1", "filed", "AA"),
        (2, "2026-08-12T09:20:00Z", "SYNLAB-RESULTS", "SYNLAB-A", "M-1", "resend", "AA"),
        (3, "2026-08-12T09:20:00Z", "SYNLAB-RESULTS", "SYNLAB-A", "M-2", "refused", "AR"),
        (4, "2026-08-12T09:20:00Z", "SYNLAB-RESULTS", "SYNLAB-A", "M-3", "refused", "AE"),
        (5, "2026-08-12T09:20:00Z", "", "", "", "refused", "AR"),
    ]
    assert _columns(con, "reason, err_code, err_location, err_detail") == [
        (None, None, None, None),
        (None, None, None, None),
        ("processing_id_not_filed", "202", "MSH^1^11", "MSH-11 is T (training); this interface is configured for P (production) and files nothing else"),
        ("final_contradicts_the_first", "207", "OBX^1^5",
         "result 98750603 sub-id 1 was reported final in message M-1 with another reading; a changed value is sent as a correction (OBX-11 C)"),
        ("not_a_message", "100", None, "a message starts with MSH and its encoding characters; this starts with 'PID|1||membe'"),
    ]
    # The bytes received, their SHA-256, and the acknowledgement that answered them.
    sent = [filed, filed, training, contradicting, b"PID|1||member-1"]
    assert _columns(con, "message, digest") == [(data, hashlib.sha256(data).hexdigest()) for data in sent]
    # `printf 'PID|1||member-1' | shasum -a 256`
    assert _columns(con, "digest")[4] == ("7d04dcdcd135893cec79bb74633925ec73250d50a320b58a2b4e0f7d7e21a484",)
    assert [bytes(ack).split(b"\r")[1] for (ack,) in _columns(con, "ack")] == [b"MSA|AA|M-1", b"MSA|AA|M-1", b"MSA|AR|M-2", b"MSA|AE|M-3", b"MSA|AR|"]
    stored = [(json.loads(rows), json.loads(held)) for rows, held in _columns(con, "bronze_rows, held")]
    assert [([(row["result_id"], row["result_text"], row["ingested_at"]) for row in rows], held) for rows, held in stored] == [
        ([("result-alt-1", "17.5", "2026-08-11T08:20:00Z")], [["result-alt-2", CANNOT_OBTAIN]]),
        ([("result-alt-1", "17.5", "2026-08-12T09:20:00Z")], [["result-alt-2", CANNOT_OBTAIN]]),
        ([], []), ([], []), ([], []),
    ]


def test_the_rows_the_pipeline_loads_are_read_from_the_table_in_the_order_they_were_filed() -> None:
    con = duckdb.connect(":memory:")
    receiver = Receiver(ORDERS, memory=WarehouseMemory(con))
    for one in (("C-2", "C", CORRECTED_LATER, "19.5"), ("C-1", "C", CORRECTED, "18.5")):
        receiver.receive(message(*one), ARRIVED)
    receiver.receive(message("M-9", "F", FINAL, "99.0", processing_id="T"), ARRIVED)
    assert [(row["message_id"], row["result_version"], row["result_text"]) for row in filed_rows(con)] == [("C-2", 2, "19.5"), ("C-1", 2, "18.5"), ("C-2", 3, "19.5")]


def test_what_a_reopened_memory_reads_is_what_was_landed() -> None:
    con = duckdb.connect(":memory:")
    first = WarehouseMemory(con)
    receiver = Receiver(ORDERS, memory=first)
    filed = receiver.receive(message("M-1", "F", FINAL, "17.5", held_too=True), ARRIVED)
    resent = receiver.receive(message("M-1", "F", FINAL, "17.5", held_too=True), LATER)
    refused = receiver.receive(message("M-2", "F", FINAL, "19.0"), LATER)
    reopened = WarehouseMemory(con)
    assert reopened.landed[:2] == [filed, resent] and reopened.applied(Sender("SYNLAB-RESULTS", "SYNLAB-A"), "M-1") == filed
    kept = reopened.landed[2]
    assert kept.refusal is not None and refused.refusal is not None
    assert (kept.disposal, kept.outcome, kept.ack, kept.message, kept.digest, kept.refusal.detail, kept.refusal.location) == (
        Disposal.REFUSED, Ack.ERROR, refused.ack, refused.message, refused.digest, refused.refusal.detail, refused.refusal.location)
    assert (kept.refusal.reason.slug, kept.refusal.reason.ack, kept.refusal.reason.hl7_code) == ("final_contradicts_the_first", Ack.ERROR, "207")
    assert (reopened.messages, reopened.results) == (first.messages, first.results)


def test_two_integrations_on_one_warehouse_see_each_others_control_ids_and_versions() -> None:
    con = duckdb.connect(":memory:")
    first, second = Receiver(ORDERS, memory=WarehouseMemory(con)), Receiver(ORDERS, memory=WarehouseMemory(con.cursor()))
    assert versions(first.receive(message("C-2", "C", CORRECTED_LATER, "19.5"), ARRIVED)) == [("C-2", 2, "19.5")]
    # The second integration was opened before the first filed anything. A resend that reaches it is still a resend,
    resend = second.receive(message("C-2", "C", CORRECTED_LATER, "19.5"), LATER)
    assert (resend.outcome, resend.resend, versions(resend)) == (Ack.ACCEPTED, True, [("C-2", 2, "19.5")])
    # and a correction it files is numbered among the ones the first filed, and the first numbers among the second's in turn.
    assert versions(second.receive(message("C-1", "C", CORRECTED, "18.5"), LATER)) == [("C-1", 2, "18.5"), ("C-2", 3, "19.5")]
    assert versions(first.receive(message("C-0", "C", FINAL, "18.0"), LATER)) == [("C-0", 2, "18.0"), ("C-1", 3, "18.5"), ("C-2", 4, "19.5")]
    assert [seq for (seq,) in _columns(con, "seq")] == [1, 2, 3, 4]


class _FailsOnce:
    """A connection whose next statement raises `error`, as a warehouse that drops the connection mid-write does; later statements run."""

    def __init__(self, con: duckdb.DuckDBPyConnection, error: Exception) -> None:
        self.con = con
        self.error: Exception | None = error

    def execute(self, sql: str, parameters: object = None) -> duckdb.DuckDBPyConnection:
        if self.error is not None:
            error, self.error = self.error, None
            raise error
        return self.con.execute(sql, parameters)


@pytest.mark.parametrize("error", [duckdb.IOException("the disk is full"), OSError("the connection was reset")])
def test_a_write_that_fails_gives_no_receipt_keeps_nothing_and_leaves_the_memory_able_to_take_the_message_again(error: Exception) -> None:
    con = duckdb.connect(":memory:")
    memory = WarehouseMemory(con)
    memory.con = _FailsOnce(con, error)  # type: ignore[assignment]
    receiver = Receiver(ORDERS, memory=memory)
    with pytest.raises(type(error)):
        receiver.receive(message("F-1", "F", FINAL, "17.5"), ARRIVED)
    assert (_columns(con, "seq"), memory.landed, memory.messages, memory.results) == ([], [], {}, {})
    # The lab got no acknowledgement and sends the message again: it is filed once, as a first delivery.
    again = receiver.receive(message("F-1", "F", FINAL, "17.5"), LATER)
    assert (again.outcome, again.resend, versions(again), _columns(con, "seq, control_id, disposal")) == (
        Ack.ACCEPTED, False, [("F-1", 1, "17.5")], [(1, "F-1", "filed")])


class _AlwaysMoved(ProcessMemory):
    def __init__(self) -> None:
        super().__init__()
        self.refreshed = 0

    def land(self, receipt: Receipt) -> None:
        raise MemoryMoved("another integration wrote first")

    def refresh(self) -> None:
        self.refreshed += 1


def test_a_memory_that_moves_under_every_decision_raises_after_three_and_answers_nothing() -> None:
    memory = _AlwaysMoved()
    with pytest.raises(MemoryMoved, match="the memory moved under each of 3 decisions on this delivery"):
        Receiver(ORDERS, memory=memory).receive(message("F-1", "F", FINAL, "17.5"), ARRIVED)
    assert (memory.refreshed, memory.landed) == (3, [])
