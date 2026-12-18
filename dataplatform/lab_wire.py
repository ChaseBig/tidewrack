"""The synthetic lab's side of the wire: the ORU^R01 messages and batch files it writes, in code of its own.

This module is a second implementation of HL7 v2.5.1, written for the sender. It imports nothing
from the reader (dataplatform/hl7.py, oru.py) or the integration (lab_receiver.py): its delimiters,
its escape letters, its status letters, its facility codes and its timestamps are written out
here. A message it writes is therefore evidence about the reader from other code, and a bug in one
side's helper cannot hide behind the same bug in the other's.

`oru` writes one message from typed parts, with any delimiters. `typed` gives a result text the
OBX-2 type this lab sends it as: a plain number is NM, a censored number SN (`<^0.2`), a ratio SN
(`^0^/^1`), a category SN (`^3^+`), a word from its coded answer list CWE with the text as written
beside the code, and any other text ST (`RH(D) POSITIVE`, `<1.0 NEG`). An order given a specimen
is written with its SPM between the OBR and the first OBX. `batch_file` wraps messages in the
FHS/BHS ... BTS/FTS envelope a file drop uses.
"""

from __future__ import annotations

import re
import zlib
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Callable, Optional, Sequence, Union

from dataplatform.lab_catalog import FIRST_LAB, SECOND_LAB
from generator.catalog import CATALOG

VERSION = "2.5.1"
LAB_APPLICATION, PARTNER_APPLICATION = "SYNLAB-RESULTS", "FH-RESULTS"
# MSH-6, the facility the lab sends to, and the assigning authority (PID-3.4) under which the partner's member ids were
# issued. Two different things; this partner's happen to be spelt alike.
PARTNER_FACILITY = "FH"
PARTNER_AUTHORITY = "FH"
LAB_AUTHORITY = "SYNLAB"
LAB_CODES = "L"  # HL7 table 0396: the lab's local codes
SPECIMEN_TYPES = "HL70487"  # the coding system of SPM-4
# The lab's facility code (MSH-4) for each bronze `source`.
FACILITY_OF = {FIRST_LAB: "SYNLAB-A", SECOND_LAB: "SYNLAB-B"}
# OBX-11 and OBR-25 as this lab sends them.
FINAL, CORRECTED, PRELIMINARY, IN_PROCESS = "F", "C", "P", "I"
SENT_STATUS = {"final": FINAL, "corrected": CORRECTED}
# The answers this lab sends coded (CWE), by their spelling in capitals with single spaces. The text beside the code is the
# lab's own spelling of the moment (`NOT  DETECTED`, `Detected`), which is what the member is shown.
CODED_ANSWERS = {
    "NEGATIVE": "NEG", "POSITIVE": "POS", "NONE SEEN": "NONESEEN", "DETECTED": "DET", "NOT DETECTED": "ND",
    "REACTIVE": "R", "NON-REACTIVE": "NR", "REPEATEDLY REACTIVE": "RR", "EQUIVOCAL": "EQV",
}
LOINC = {b.quest_code: b.loinc for b in CATALOG.values()}
LINE_BREAK = "\n"
# A plain number as this lab prints one: ASCII digits, and a point only between digits. Written here and not imported from
# the module the reader's NM check is built on, so "is this a number" is decided twice, once on each side of the wire.
NUMBER = r"[0-9]+(?:\.[0-9]+)?"
NUMBER_IN_TEXT = re.compile(NUMBER)


class Clock(Enum):
    """How a facility's system writes a time: to the second with its UTC offset, or to the minute in local time with none."""

    WITH_OFFSET = "%Y%m%d%H%M%S%z"
    LOCAL_TO_THE_MINUTE = "%Y%m%d%H%M"


@dataclass(frozen=True)
class Delimiters:
    """The five characters a message declares in MSH-1 and MSH-2, and the escapes that let a value hold them."""

    field: str = "|"
    component: str = "^"
    repetition: str = "~"
    escape: str = "\\"
    subcomponent: str = "&"

    def text(self, value: str) -> str:
        """`value` with each delimiter sent as its escape and a line break as `.br`."""
        letters = {self.field: "F", self.component: "S", self.subcomponent: "T", self.repetition: "R", self.escape: "E", LINE_BREAK: ".br"}
        return "".join(f"{self.escape}{letters[c]}{self.escape}" if c in letters else c for c in value)

    def components(self, *parts: str) -> str:
        """One field from its components, each escaped, with no empty component left at its end."""
        return self.component.join(self.text(part) for part in parts).rstrip(self.component)

    def segment(self, name: str, fields: dict[int, str]) -> str:
        """One segment from its fields by HL7 field number; a field not given is empty, and no empty field is left at its end."""
        return self.field.join([name, *(fields.get(n, "") for n in range(1, max(fields) + 1))]).rstrip(self.field)


PIPE_AND_HAT = Delimiters()


@dataclass(frozen=True)
class SentId:
    """One repetition of PID-3 as the lab writes it."""

    id: str
    authority: str
    type_code: str


@dataclass(frozen=True)
class SentCoded:
    code: str
    text: str


@dataclass(frozen=True)
class SentNumeric:
    """An SN as the lab writes it: `<` and 0.2, or 1, `:` and 40, or 3 and `+`."""

    comparator: str
    first: str
    separator: str = ""
    second: str = ""


SentValue = Union[str, SentCoded, SentNumeric]
# Each text shape this lab sends as SN, with how its parts become the SN's.
STRUCTURED: tuple[tuple[re.Pattern[str], Callable[[re.Match[str]], SentNumeric]], ...] = (
    (re.compile(rf"(<=|>=|<|>)({NUMBER})"), lambda censored: SentNumeric(censored[1], censored[2])),
    (re.compile(rf"({NUMBER})([:/])({NUMBER})"), lambda ratio: SentNumeric("", ratio[1], ratio[2], ratio[3])),
    (re.compile(rf"({NUMBER})\+"), lambda category: SentNumeric("", category[1], "+")),
)


@dataclass(frozen=True)
class SentObservation:
    code: str
    name: str
    sub_id: str
    value_type: str
    value: Optional[SentValue]
    units: Optional[str]
    reference_range: Optional[str]
    flags: tuple[str, ...]
    status: str
    observed_at: Optional[datetime] = None
    comments: tuple[str, ...] = ()
    formatted_comment: str = ""  # one more NTE, written as given: formatted text already in HL7 escapes


@dataclass(frozen=True)
class SentSpecimen:
    """SPM as a facility's system writes it: its own id for the tube, and what the tube holds (HL7 table 0487)."""

    id: str
    type_code: str
    type_text: str


@dataclass(frozen=True)
class SentOrder:
    placer: str
    filler: str
    service: tuple[str, str]  # OBR-4 code and text
    drawn: datetime
    reported: datetime
    status: str
    observations: tuple[SentObservation, ...]
    comments: tuple[str, ...] = ()
    specimen: Optional[SentSpecimen] = None  # written ahead of the order's results, as a system that lists the tube first does


@dataclass(frozen=True)
class SentPatient:
    ids: tuple[SentId, ...]
    family_name: str = ""
    given_name: str = ""
    sex: str = ""


def typed(text: Optional[str]) -> tuple[str, Optional[SentValue]]:
    """OBX-2 and OBX-5 for a result text as this lab sends it."""
    if text is None:
        return "", None
    if NUMBER_IN_TEXT.fullmatch(text):
        return "NM", text
    for shape, numeric in STRUCTURED:
        found = shape.fullmatch(text)
        if found:
            return "SN", numeric(found)
    code = CODED_ANSWERS.get(" ".join(text.upper().split()))
    if code:
        return "CWE", SentCoded(code, text)
    return "ST", text


def flags(text: Optional[str], reference_range: Optional[str], out_of_range: Optional[bool]) -> tuple[str, ...]:
    """OBX-8 for a result the lab calls in or out of its range: N, or H or L by which side of the range a number is on, or A."""
    if out_of_range is None:
        return ()
    if not out_of_range:
        return ("N",)
    number = NUMBER_IN_TEXT.search(text or "")
    printed = (reference_range or "").lstrip()
    bounds = NUMBER_IN_TEXT.findall(printed)
    if number is None or not bounds:
        return ("A",)
    if printed.startswith("<"):
        return ("H",)
    if printed.startswith(">") or float(number.group()) < float(bounds[0]):
        return ("L",)
    return ("H",)


def _value_field(d: Delimiters, value: Optional[SentValue]) -> str:
    if value is None:
        return ""
    if isinstance(value, SentCoded):
        return d.components(value.code, value.text, LAB_CODES)
    if isinstance(value, SentNumeric):
        return d.components(value.comparator, value.first, value.separator, value.second)
    return d.text(value)


def _comments(d: Delimiters, lines: Sequence[str], formatted: str = "") -> list[str]:
    written = [d.text(line) for line in lines] + ([formatted] if formatted else [])
    return [d.segment("NTE", {1: str(n), 2: "L", 3: line}) for n, line in enumerate(written, start=1)]


def _obx(d: Delimiters, n: int, o: SentObservation, clock: Clock) -> list[str]:
    loinc = LOINC.get(o.code)
    identifier = d.components(o.code, o.name, LAB_CODES, loinc, o.name, "LN") if loinc else d.components(o.code, o.name, LAB_CODES)
    obx = d.segment("OBX", {
        1: str(n), 2: o.value_type, 3: identifier, 4: d.text(o.sub_id), 5: _value_field(d, o.value), 6: d.text(o.units or ""),
        7: d.text(o.reference_range or ""), 8: d.repetition.join(o.flags), 11: o.status, 14: o.observed_at.strftime(clock.value) if o.observed_at else "",
    })
    return [obx, *_comments(d, o.comments, o.formatted_comment)]


def _order(d: Delimiters, n: int, o: SentOrder, clock: Clock) -> list[str]:
    lines = [
        d.segment("ORC", {1: "RE", 2: d.text(o.placer), 3: d.text(o.filler)}),
        d.segment("OBR", {
            1: str(n), 2: d.text(o.placer), 3: d.text(o.filler), 4: d.components(o.service[0], o.service[1], LAB_CODES),
            7: o.drawn.strftime(clock.value), 22: o.reported.strftime(clock.value), 25: o.status,
        }),
        *_comments(d, o.comments),
    ]
    if o.specimen is not None:
        lines.append(d.segment("SPM", {1: "1", 2: d.text(o.specimen.id), 4: d.components(o.specimen.type_code, o.specimen.type_text, SPECIMEN_TYPES)}))
    for i, observation in enumerate(o.observations, start=1):
        lines += _obx(d, i, observation, clock)
    return lines


def oru(control_id: str, facility: str, sent_at: datetime, patient: SentPatient, orders: Sequence[SentOrder],
        delimiters: Delimiters = PIPE_AND_HAT, segment_end: str = "\r", processing_id: str = "P", clock: Clock = Clock.WITH_OFFSET) -> bytes:
    """One ORU^R01 message, every value escaped for `delimiters`, each segment ended with `segment_end`.

    `clock` is how the facility's system writes the times of an order and its observations. MSH-7 is
    the interface engine's, and always carries its offset.
    """
    d = delimiters
    # MSH-1 and MSH-2 are the delimiters themselves, so the segment's first field after them is MSH-3: key n below is MSH-(n + 2).
    ids = d.repetition.join(d.components(i.id, "", "", i.authority, i.type_code) for i in patient.ids)
    lines = [
        d.segment(f"MSH{d.field}{d.component}{d.repetition}{d.escape}{d.subcomponent}", {
            1: d.text(LAB_APPLICATION), 2: d.text(facility), 3: d.text(PARTNER_APPLICATION), 4: d.text(PARTNER_FACILITY),
            5: sent_at.strftime(Clock.WITH_OFFSET.value), 7: d.components("ORU", "R01", "ORU_R01"), 8: d.text(control_id), 9: processing_id, 10: VERSION,
        }),
        d.segment("PID", {1: "1", 3: ids, 5: d.components(patient.family_name, patient.given_name), 8: patient.sex}),
    ]
    for n, order in enumerate(orders, start=1):
        lines += _order(d, n, order, clock)
    return "".join(line + segment_end for line in lines).encode("utf-8")


def batch_file(facility: str, messages: Sequence[bytes], written: datetime, control_id: str, segment_end: str = "\r") -> bytes:
    """The messages as one file: FHS and BHS before them, a BTS that counts them and an FTS that counts the one batch.

    Each header carries the two parties, when the file was written (field 7) and a control id
    (field 11): `control_id` for the file, and the same with `-1` for its one batch.
    """
    d = PIPE_AND_HAT
    parties = f"{LAB_APPLICATION}|{facility}|{PARTNER_APPLICATION}|{PARTNER_FACILITY}|{written.strftime(Clock.WITH_OFFSET.value)}"
    headers = [f"FHS|^~\\&|{parties}||||{d.text(control_id)}", f"BHS|^~\\&|{parties}||||{d.text(control_id)}-1"]
    trailers = [d.segment("BTS", {1: str(len(messages))}), d.segment("FTS", {1: "1"})]
    return "".join(line + segment_end for line in headers).encode() + b"".join(messages) + "".join(line + segment_end for line in trailers).encode()


def lab_patient_id(member: str) -> SentId:
    """The lab's own id for a member, under the lab's authority. It repeats in PID-3 before the member id."""
    return SentId(f"{zlib.crc32(member.encode()):010d}", LAB_AUTHORITY, "PI")


def lab_account_number(member: str) -> SentId:
    """The lab's billing account for a member: one more identifier in PID-3 that is not the member's."""
    return SentId(f"A{zlib.crc32(member.encode()[::-1]):010d}", LAB_AUTHORITY, "AN")


def partner_member_id(member: str) -> SentId:
    """The partner's own id for the member, under the partner's authority: the one identifier results are filed under."""
    return SentId(member, PARTNER_AUTHORITY, "PT")


def accession(requisition_id: str) -> str:
    """The lab's accession for an order, its filler order number."""
    return f"SL{zlib.crc32(requisition_id.encode()):010d}"
