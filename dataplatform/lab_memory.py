"""The lab integration's memory kept in the warehouse: one row for every delivery it answers, written before the answer leaves.

    memory = WarehouseMemory(duckdb.connect("warehouse.duckdb"))
    receiver = Receiver(orders, memory=memory)
    ...
    filed_rows(con)     # every bronze_results record the integration filed, in the order it filed them

One table, `lab_messages`, beside the bronze tables in the DuckDB database that stands in here for
the lakehouse. It is the landing table of the interface: a delivery that was filed, one that was a
resend and one that was refused each leave a row, and so does a batch file refused whole, whose
row is the file's bytes and the ACK file that answered it.

| Column | Holds |
|---|---|
| `seq` | the delivery's place in the order the integration answered them |
| `received_at` | the arrival time the transport gave |
| `sending_application`, `sending_facility`, `control_id` | MSH-3, MSH-4 and MSH-10, as far as the bytes let them be read |
| `digest` | SHA-256 of the bytes |
| `disposal` | `filed`, `resend` or `refused` |
| `ack_code` | MSA-1 of the answer: AA, AE or AR |
| `reason`, `err_code`, `err_location`, `err_detail` | of a refusal: the integration's reason (ERR-5), the HL7 table 0357 code (ERR-3), the ERL (ERR-2) and the diagnostic (ERR-7) |
| `message`, `ack` | the bytes received and the bytes answered |
| `bronze_rows` | the bronze_results records the delivery gave, as JSON; a renumbered correction is among the rows of the delivery that moved it |
| `held` | the observations it named for a person, as JSON |
| `notices` | what its acknowledgement told the lab a person will read, each as its reason, table 0357 code, ERL and diagnostic, as JSON |

Nothing else is stored. Which control ids are applied and what is on file for each result follow
from the rows, by `ProcessMemory.absorb`, the same fold the in-process memory uses, so there is no
second copy of a bronze row and no state table that can disagree with the rows.

A delivery is kept by one INSERT, so it is kept whole or not at all and no transaction is left
open by a failure. The statement inserts only when the table holds exactly the deliveries this
memory has read. When it holds more, another integration has landed one in between: nothing is
inserted, `land` raises MemoryMoved, and the integration reads the new rows and decides the
delivery again. So two integrations on one warehouse see each other's control ids and versions,
and a resend that reaches the second is still a resend.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Optional

import duckdb

from dataplatform.lab_receiver import Disposal, Held, MemoryMoved, ProcessMemory, Receipt, Sender
from dataplatform.oru import Ack, Location, Notice, Refusal

LAB_MESSAGES = "lab_messages"
TABLE = f"""CREATE TABLE IF NOT EXISTS {LAB_MESSAGES} (
    seq BIGINT PRIMARY KEY, received_at VARCHAR NOT NULL, sending_application VARCHAR NOT NULL, sending_facility VARCHAR NOT NULL,
    control_id VARCHAR NOT NULL, digest VARCHAR NOT NULL, disposal VARCHAR NOT NULL, ack_code VARCHAR NOT NULL,
    reason VARCHAR, err_code VARCHAR, err_location VARCHAR, err_detail VARCHAR,
    message BLOB NOT NULL, ack BLOB NOT NULL, bronze_rows VARCHAR NOT NULL, held VARCHAR NOT NULL, notices VARCHAR NOT NULL)"""
COLUMNS = ("seq, received_at, sending_application, sending_facility, control_id, digest, disposal, ack_code, "
           "reason, err_code, err_location, err_detail, message, ack, bronze_rows, held, notices")
# Inserts the delivery only while the table holds exactly the deliveries this memory has read; the last parameter is their count.
LAND = f"INSERT INTO {LAB_MESSAGES} SELECT {', '.join('?' * 17)} WHERE (SELECT count(*) FROM {LAB_MESSAGES}) = ? RETURNING seq"
LANDED_SINCE = f"SELECT {COLUMNS} FROM {LAB_MESSAGES} WHERE seq > ? ORDER BY seq"


@dataclass(frozen=True)
class StoredReason:
    """A refusal's reason as the table holds it: what an acknowledgement needs of a reason, read back."""

    slug: str
    ack: Ack
    hl7_code: str


def _location(erl: Optional[str]) -> Optional[Location]:
    """The ERL the table holds (`OBX^2^5`, `PID^1`), or nothing for a refusal of the message as a whole."""
    if erl is None:
        return None
    segment, sequence, *field = erl.split("^")
    return Location(segment, int(sequence), int(field[0]) if field else None)


def _stored(seq: int, receipt: Receipt) -> list[Any]:
    """One answered delivery as the values of its `lab_messages` row."""
    refusal = receipt.refusal
    refused = [None, None, None, None] if refusal is None else [
        refusal.reason.slug, refusal.reason.hl7_code, str(refusal.location) if refusal.location else None, refusal.detail]
    return [
        seq, receipt.received_at, receipt.sender.application, receipt.sender.facility, receipt.control_id, receipt.digest, receipt.disposal.value,
        receipt.outcome.value, *refused, receipt.message, receipt.ack, json.dumps(receipt.rows), json.dumps([[h.result_id, h.reason] for h in receipt.held]),
        json.dumps([[n.reason.slug, n.reason.hl7_code, str(n.location) if n.location else None, n.detail] for n in receipt.notices]),
    ]


def _receipt(stored: tuple[Any, ...]) -> Receipt:
    """The receipt a `lab_messages` row was written from."""
    (_, received_at, application, facility, control_id, digest, disposal, ack_code, reason, err_code, err_location, err_detail, message, ack, rows, held,
     notices) = stored
    outcome = Ack(ack_code)
    refusal = None if reason is None else Refusal(StoredReason(reason, outcome, err_code), err_detail, _location(err_location))
    told = tuple(Notice(StoredReason(slug, Ack.ACCEPTED, code), detail, _location(erl)) for slug, code, erl, detail in json.loads(notices))
    return Receipt(
        outcome, bytes(ack), tuple(json.loads(rows)), tuple(Held(*h) for h in json.loads(held)), refusal, disposal == Disposal.RESENT.value, told,
        Sender(application, facility), control_id, digest, received_at, bytes(message))


class WarehouseMemory(ProcessMemory):
    """`Memory` over the `lab_messages` table of `con`. Opening it creates the table when it is missing and reads what it holds."""

    def __init__(self, con: duckdb.DuckDBPyConnection) -> None:
        super().__init__()
        self.con = con
        con.execute(TABLE)
        self.refresh()

    def land(self, receipt: Receipt) -> None:
        read = len(self.landed)
        try:
            kept = self.con.execute(LAND, [*_stored(read + 1, receipt), read]).fetchone()
        except duckdb.ConstraintException as taken:
            raise MemoryMoved(f"{LAB_MESSAGES} row {read + 1} was written by another integration while this one decided") from taken
        if kept is None:
            raise MemoryMoved(f"{LAB_MESSAGES} holds more than the {read} deliveries this integration has read")
        self.absorb(receipt)

    def refresh(self) -> None:
        for stored in self.con.execute(LANDED_SINCE, [len(self.landed)]).fetchall():
            self.absorb(_receipt(stored))


def filed_rows(con: duckdb.DuckDBPyConnection) -> list[dict[str, Any]]:
    """Every bronze_results record the integration has filed into `con`, in the order it filed them: what the pipeline loads as bronze."""
    return [row for (rows,) in con.execute(f"SELECT bronze_rows FROM {LAB_MESSAGES} ORDER BY seq").fetchall() for row in json.loads(rows)]
