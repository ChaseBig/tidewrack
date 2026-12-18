"""A batch file of HL7 v2 messages: split, each message received and acknowledged on its own, and an ACK file written.

    receipt = receive_file(data, receiver, arrived_at)
    receipt.acks        # the ACK file that goes back to the lab
    receipt.receipts    # one Receipt per message, in file order

A lab that drops files sends many messages in one, inside the batch envelope of HL7 v2 chapter 2:

    [FHS]  { [BHS]  { MSH ... }  [BTS] }  [FTS]

FHS and FTS open and close the file, BHS and BTS a batch, and each trailer may count what it closes:
BTS-1 the messages of its batch, FTS-1 the batches of its file. A file with no envelope, only
messages one after another, is read too.

The envelope is what shows a file was cut. A file that ends on a message boundary looks complete
from its messages alone, so a batch with no BTS, a file with an FHS and no FTS, or a trailer whose
count is not what the file holds, more or fewer, refuses the whole file by name, and no message of
it is received: the lab sends the file again. A trailer that states no count is taken, as the
standard has the count optional; such a batch can still be seen cut by its missing BTS. A trailer
is read with the field separator its own header declared: one that cannot be cut with it is
refused, never read as stating no count. A message between two batches, which no trailer counts,
is refused too.

Inside a file that is whole, one bad message does not withhold the others. Each message goes to the
integration in the bytes the file holds for it, line ends included, so a message resent later on
its own is still the same bytes, and each gets its own ACK^R01: AA, AE or AR.

The ACK file is a batch of those acknowledgements in file order, with BTS-1 their count. Its FHS
and BHS name the file they answer: the parties of the file's own FHS and BHS swapped, the time, a
control id of the ACK file's own, and in field 12 the control id the file's header carried in field
11 (FHS-11 and BHS-11 the file and batch control ids, FHS-12 and BHS-12 the reference to the ones
answered; these field numbers are from memory of chapter 2 and unverified). A refused file is
answered with an empty batch whose BTS-2, the batch comment, says why, and the integration keeps it
as one delivery: its bytes, that answer, AR and the reason, under the sender and control id its FHS
names, so the memory holds every delivery answered, a file refused whole among them. A file that is
not UTF-8 is read that far too, from the whole lines ahead of its first bad byte; when that byte
stands in the FHS line itself, the header cannot be read, and the file is kept and answered under
an empty sender and control id.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Optional, Sequence

from dataplatform.hl7 import BYTE_ORDER_MARK, DEFAULT_ENCODING, MLLP_START, SEGMENT_END, Encoding, Hl7SyntaxError, timestamp
from dataplatform.lab_receiver import Receipt, Receiver, Sender
from dataplatform.oru import Ack, Refusal
from dataplatform.stamps import iso

FILE_HEADER = "FHS"
BATCH_HEADER = "BHS"
BATCH_TRAILER = "BTS"
FILE_TRAILER = "FTS"
MESSAGE_HEADER = "MSH"
# One segment with the line end the file gives it. A blank line is not a segment.
SEGMENT_AS_WRITTEN = re.compile(r"[^\r\n]+(?:\r\n|\r|\n|\Z)")
COUNT = re.compile(r"[0-9]+")
# Fields of FHS and BHS, which share their layout: the two parties, and the control id of the file or the batch.
SENDING_APPLICATION, SENDING_FACILITY, RECEIVING_APPLICATION, RECEIVING_FACILITY, CONTROL_ID = 3, 4, 5, 6, 11


class FileReason(Enum):
    """Why a whole file is refused, as the integration's memory keeps it: each carries AR and its HL7 table 0357 code."""

    NOT_UTF8 = ("batch_file_not_utf8", Ack.REJECTED, "102")
    NOT_WHOLE = ("batch_file_not_whole", Ack.REJECTED, "100")

    def __init__(self, slug: str, ack: Ack, hl7_code: str) -> None:
        self.slug = slug
        self.ack = ack
        self.hl7_code = hl7_code


class BatchSyntaxError(ValueError):
    """The file is not a whole batch file: its envelope is broken, or a trailer's count is not what the file holds."""


@dataclass(frozen=True)
class FileReceipt:
    receipts: tuple[Receipt, ...]  # one per message, in file order; none when the file is refused
    acks: bytes
    refusal: Optional[str] = None  # why the whole file was refused


@dataclass
class _Open:
    """A file or a batch a header opened: the header, the separator its trailer is read with, and how many it has held."""

    header: str
    separator: str
    held: int = 0


@dataclass
class _Envelope:
    """Where the walk through a file stands, and the first header of each kind it met."""

    file: Optional[_Open] = None
    batch: Optional[_Open] = None
    first_batch: Optional[_Open] = None
    file_closed: bool = False


def _opened(header: str) -> _Open:
    """What an FHS or a BHS opens. Raises BatchSyntaxError for a header that ends at its name, which declares no field separator."""
    separator = header[3:4]
    if separator in ("", "\r", "\n"):
        raise BatchSyntaxError(f"{header[:3]} declares no field separator, so its trailer cannot be read")
    return _Open(header, separator)


def _stated_count(trailer: str, opened: _Open) -> Optional[int]:
    """Field 1 of a BTS or an FTS, read with the separator its own header declared; nothing when it states no count, which the standard allows."""
    name, rest = trailer[:3], trailer.rstrip("\r\n")[3:]
    if rest and not rest.startswith(opened.separator):
        raise BatchSyntaxError(f"{name} is not followed by {opened.separator!r}, the field separator its {opened.header[:3]} declared")
    stated = rest[1:].split(opened.separator)[0]
    if not stated:
        return None
    if not COUNT.fullmatch(stated):
        raise BatchSyntaxError(f"{name}-1 is {stated!r}, which is not a count")
    return int(stated)


def _check_count(trailer: str, opened: _Open, of_what: str) -> None:
    stated = _stated_count(trailer, opened)
    if stated is not None and stated != opened.held:
        raise BatchSyntaxError(f"{trailer[:3]}-1 says {stated} {of_what} and the file holds {opened.held}: the file was cut short or put together wrongly")


def _open(envelope: _Envelope, segment: str, first_segment: bool) -> None:
    """Open the file at an FHS or a batch at a BHS, or refuse the header by name."""
    if segment[:3] == FILE_HEADER:
        if not first_segment:
            raise BatchSyntaxError("FHS is not the first segment of the file")
        envelope.file = _opened(segment)
        return
    if envelope.batch is not None:
        raise BatchSyntaxError("a BHS inside a batch that has no BTS yet")
    envelope.batch = _opened(segment)
    envelope.first_batch = envelope.first_batch or envelope.batch


def _close(envelope: _Envelope, segment: str) -> None:
    """Close the batch at a BTS or the file at an FTS, or refuse the trailer by name."""
    if segment[:3] == BATCH_TRAILER:
        if envelope.batch is None:
            raise BatchSyntaxError("BTS with no BHS before it: a batch trailer closes a batch")
        _check_count(segment, envelope.batch, "message(s)")
        envelope.batch = None
        if envelope.file is not None:
            envelope.file.held += 1
        return
    if envelope.file is None:
        raise BatchSyntaxError("FTS with no FHS before it: a file trailer closes a file")
    if envelope.batch is not None:
        raise BatchSyntaxError("FTS inside a batch that has no BTS: the batch was cut short")
    _check_count(segment, envelope.file, "batch(es)")
    envelope.file_closed = True


def _count_message(envelope: _Envelope) -> None:
    """Count a message in the batch it is in, or refuse one that stands between two batches, where no trailer counts it."""
    if envelope.batch is not None:
        envelope.batch.held += 1
    elif envelope.first_batch is not None:
        raise BatchSyntaxError("MSH after a BTS and outside any batch: no trailer counts this message, so a cut after it could not be seen")


def _check_whole(envelope: _Envelope, messages: Sequence[str]) -> None:
    if envelope.batch is not None:
        raise BatchSyntaxError("the last batch has no BTS: the file was cut short")
    if envelope.file is not None and not envelope.file_closed:
        raise BatchSyntaxError("the file has an FHS and no FTS: the file was cut short")
    if not messages:
        raise BatchSyntaxError("the file holds no message")


def _walk(text: str) -> tuple[list[str], _Envelope]:
    """The messages of a batch file and the envelope around them. Raises BatchSyntaxError naming what is wrong with the file."""
    if text.startswith(BYTE_ORDER_MARK):
        raise BatchSyntaxError("the file starts with a byte order mark (U+FEFF); the sender or the transport removes it")
    if text.startswith(MLLP_START):
        raise BatchSyntaxError("the file starts with an MLLP start byte (0x0B); MLLP frames a message on a connection, not a file")
    envelope = _Envelope()
    messages: list[str] = []
    in_message = False
    for n, segment in enumerate(SEGMENT_AS_WRITTEN.findall(text)):
        name = segment[:3]
        if envelope.file_closed:
            raise BatchSyntaxError(f"{name} after FTS: the file trailer is the last segment of a file")
        if name in (FILE_HEADER, BATCH_HEADER):
            _open(envelope, segment, first_segment=n == 0)
            in_message = False
        elif name in (BATCH_TRAILER, FILE_TRAILER):
            _close(envelope, segment)
            in_message = False
        elif name == MESSAGE_HEADER:
            _count_message(envelope)
            messages.append(segment)
            in_message = True
        elif in_message:
            messages[-1] += segment
        else:
            raise BatchSyntaxError(f"{name!r} outside any message: a file holds FHS, BHS, messages that each start with MSH, BTS and FTS")
    _check_whole(envelope, messages)
    return messages, envelope


def split(text: str) -> list[str]:
    """The messages of a batch file, each as the text the file holds for it. Raises BatchSyntaxError naming what is wrong with the file."""
    return _walk(text)[0]


def _segments(*lines: str) -> bytes:
    return "".join(line + SEGMENT_END for line in lines).encode("utf-8")


def _header_fields(opened: Optional[_Open]) -> dict[int, str]:
    """The fields of an FHS or a BHS by HL7 field number, unescaped; none when there is no header or its encoding characters cannot be read."""
    if opened is None:
        return {}
    raw = opened.header.rstrip("\r\n").split(opened.separator)
    try:
        encoding = Encoding(opened.separator, *raw[1]) if len(raw) > 1 and len(raw[1]) == 4 else None
        return {n: encoding.unescape(field) for n, field in enumerate(raw[2:], start=3)} if encoding else {}
    except Hl7SyntaxError:
        return {}


def _answering(name: str, opened: Optional[_Open], at: datetime, control_id: str) -> str:
    """The FHS or BHS of an ACK file: the parties of the header it answers swapped, the time, its own control id and the one it answers."""
    e, answered = DEFAULT_ENCODING, _header_fields(opened)
    parties = [answered.get(n, "") for n in (RECEIVING_APPLICATION, RECEIVING_FACILITY, SENDING_APPLICATION, SENDING_FACILITY)]
    fields = [*(e.escape_text(party) for party in parties), timestamp(at), "", "", "", control_id, e.escape_text(answered.get(CONTROL_ID, ""))]
    return e.field.join([name, e.msh2, *fields]).rstrip(e.field)


def _ack_file(acks: Sequence[bytes], envelope: _Envelope, digest: str, at: datetime, comment: str = "") -> bytes:
    """A batch of acknowledgements with their count in BTS-1, and `comment` in BTS-2 when there is one, answering the file `envelope` is of."""
    e = DEFAULT_ENCODING
    trailer = [str(len(acks)), e.escape_text(comment)] if comment else [str(len(acks))]
    headers = _segments(_answering(FILE_HEADER, envelope.file, at, f"ACKF{digest[:16]}"), _answering(BATCH_HEADER, envelope.first_batch, at, f"ACKB{digest[:16]}"))
    return headers + b"".join(acks) + _segments(e.segment(BATCH_TRAILER, *trailer), e.segment(FILE_TRAILER, "1"))


def _headers_of_a_refused_file(text: str) -> _Envelope:
    """The FHS and the first BHS of a file that was refused, as far as its first two segments give them, so the answer can still name it."""
    envelope = _Envelope()
    for segment in SEGMENT_AS_WRITTEN.findall(text)[:2]:
        try:
            if segment[:3] == FILE_HEADER and envelope.file is None:
                envelope.file = _opened(segment)
            elif segment[:3] == BATCH_HEADER and envelope.first_batch is None:
                envelope.first_batch = _opened(segment)
        except BatchSyntaxError:
            break
    return envelope


def _headers_ahead_of(data: bytes, bad_byte: int) -> _Envelope:
    """The FHS and the first BHS of a file that is not UTF-8, read from the whole lines ahead of its first bad byte.

    A line the bad byte stands in is cut short, and a header read from part of its line would name a
    sender that never sent the file.
    """
    ahead = data[:bad_byte]
    whole_lines = ahead[:max(ahead.rfind(b"\r"), ahead.rfind(b"\n")) + 1]
    return _headers_of_a_refused_file(whole_lines.decode("utf-8"))  # every byte ahead of the first bad one decodes


def _refused(data: bytes, digest: str, receiver: Receiver, arrived_at: datetime, reason: FileReason, why: str, envelope: _Envelope) -> FileReceipt:
    """The answer to a file refused whole, once the integration has kept the file as one delivery."""
    acks = _ack_file((), envelope, digest, arrived_at, why)
    header = _header_fields(envelope.file)
    receiver.keep_refused(Receipt(
        Ack.REJECTED, acks, refusal=Refusal(reason, why), sender=Sender(header.get(SENDING_APPLICATION, ""), header.get(SENDING_FACILITY, "")),
        control_id=header.get(CONTROL_ID, ""), digest=digest, received_at=iso(arrived_at), message=data))
    return FileReceipt((), acks, why)


def receive_file(data: bytes, receiver: Receiver, arrived_at: datetime) -> FileReceipt:
    """Every message of one delivered file received by `receiver` and acknowledged, or the whole file refused by name and kept.

    Nothing in `data` makes this raise; a memory that cannot keep the delivery raises, as `Receiver.receive` does.
    """
    digest = hashlib.sha256(data).hexdigest()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as bad:
        why = f"the file is not UTF-8: byte {bad.start} is {data[bad.start:bad.start + 1]!r}"
        return _refused(data, digest, receiver, arrived_at, FileReason.NOT_UTF8, why, _headers_ahead_of(data, bad.start))
    try:
        messages, envelope = _walk(text)
    except BatchSyntaxError as broken:
        return _refused(data, digest, receiver, arrived_at, FileReason.NOT_WHOLE, str(broken), _headers_of_a_refused_file(text))
    receipts = tuple(receiver.receive(message.encode("utf-8"), arrived_at) for message in messages)
    return FileReceipt(receipts, _ack_file([receipt.ack for receipt in receipts], envelope, digest, arrived_at))
