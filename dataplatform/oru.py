"""HL7 v2.5.1 ORU^R01, unsolicited observation results, read into typed values, and the ACK^R01 that answers each message.

    read_oru(data) -> Parsed(message, header) or Refused(refusal, header)
    acknowledgement(header, digest, refusal, at) -> the ACK^R01 bytes

The reader takes one message as bytes and returns its content or a `Refusal` naming why. Nothing in
the bytes makes it raise: a message from a lab is input, and every way it can be wrong is a typed
reason the acknowledgement carries back. A refusal says how the lab should act on it. `AR`
(rejected) means the receiver could not take the bytes as an ORU^R01 at all: not UTF-8, another
character set declared, no MSH, another message type or version, no control id, a piece of a batch
file. Bytes that are not UTF-8 are still answered to their sender: the MSH is read byte for byte
to find who sent them and under which control id. `AE` (application error) means it read the message and will not file its content: a required
field empty, a value that is not its declared type, an order that contradicts itself. The same
bytes sent again get the same answer, so the lab must not resend them unchanged.

The structure read is ORU_R01 with one patient: MSH, then PID with its optional NTEs, then one or
more orders, each an optional ORC, an OBR, its NTEs, and its OBX segments each followed by their
NTEs. Segments ORU_R01 allows that nothing here files are skipped, each for the same reason: SFT,
PD1, NK1, PV1, PV2, TQ1, TQ2, CTD, FT1, CTI, every Z segment (the lab's own extension), and SPM,
the specimen. A second PID (several patients in one message) and DSC (a message continued in
another) are refused by name, since filing one would file part of something.

ORU_R01 puts the specimen group, an SPM and the OBX segments that describe the specimen, after an
order's results. So an OBX after an SPM of its order is read as the grammar places it, in the
specimen group, and the reader marks it so (`Observation.in_specimen_group`); when the order's first
SPM follows an OBX of the order, the group stands where a lab that writes results first puts it, and
the reader marks that too (`Observation.in_specimen_group_after_results`). A later SPM of the order
does not move it: a lab that writes its first SPM ahead of the results writes one ahead of each
tube's results, so an OBX after its second SPM may still be a result. Every such OBX is still
read whole and returned with the order's observations, because a lab whose system writes SPM ahead
of the results puts every result in the specimen group, and a reader that dropped what follows an
SPM would answer such a lab AA and file none of its results. Which observation is a result of the
order is decided by its code, which is the integration's knowledge and not the reader's: the
integration files one whose code the order or its catalog knows wherever it stands, skips any other
as the specimen's own only after the results, and holds it for a person anywhere else.

No value read here holds a control character (C0, DEL, C1, a NUL or a line break among them) or a
character that reorders the text around it, whether it was sent raw or as an `\\X..\\` escape: a
field that holds one is refused with AE by its name. An NTE comment is the one exception for the
line break, which formatted text carries.

This module knows nothing of who receives a message. Its `Reason`s are the reader's own; a receiver
has its own, and `acknowledgement` writes either, since all it needs of a reason is `RefusalReason`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Mapping, Optional, Protocol, Union

from dataplatform.hl7 import (
    BATCH_HEADERS,
    BATCH_TRAILERS,
    DEFAULT_ENCODING,
    LINE_BREAK,
    NULL,
    SEGMENT_END,
    Encoding,
    Hl7SyntaxError,
    Segment,
    code_point,
    encoding_of,
    parse_dtm,
    segments,
    timestamp,
    unwanted_character,
)
from dataplatform.result_text import NUMBER_TEXT

VERSION = "2.5.1"
# HL7 table 0103, MSH-11. The reader takes any of the three; which one an interface files is the receiver's configuration.
PROCESSING_IDS: Mapping[str, str] = {"P": "production", "T": "training", "D": "debugging"}
# HL7 table 0211, MSH-18. The bytes are decoded as UTF-8, which every ASCII message also is; an empty MSH-18 declares nothing.
CHARACTER_SETS = frozenset({"", "ASCII", "UNICODE UTF-8"})
# What ORU_R01 allows and nothing here files, wherever each stands.
SKIPPED_SEGMENTS = frozenset({"SFT", "PD1", "NK1", "PV1", "PV2", "TQ1", "TQ2", "CTD", "FT1", "CTI"})
SPECIMEN = "SPM"
# Segments ORU_R01 allows whose content would be part of something this reader cannot file whole.
NOT_READ: Mapping[str, str] = {"DSC": "a message continued in another"}
VALUE_TYPES = frozenset({"NM", "SN", "ST", "TX", "FT", "CWE", "CE"})
TEXT_TYPES = frozenset({"ST", "TX", "FT"})
NM = re.compile(rf"[+-]?{NUMBER_TEXT}")
# What labs send under NM that is not a number and still says one thing: a censored value (`<0.10`, `>= 40`) or a titre (`1:40`).
NM_AS_WRITTEN = re.compile(rf"[<>]=?\s*{NUMBER_TEXT}|{NUMBER_TEXT}:{NUMBER_TEXT}")
SN_COMPARATORS = frozenset({"", ">", "<", ">=", "<=", "=", "<>"})
SN_SEPARATORS = frozenset({"", "-", "+", "/", ".", ":"})
# `^2^+` is a category (two plus) and complete; every other separator stands between two numbers.
SN_SEPARATOR_ALONE = "+"
# HL7 table 0078, abnormal flags, every code of the v2.5.1 table except the null entry (an empty OBX-8 is no flag).
# Written out from memory of the standard: no copy of its text was on the machine this was written on.
#   H, L        above and below the lab's reference range
#   HH, LL      above and below its panic limits
#   >, <        above and below the instrument's scale
#   A, AA       abnormal and very abnormal, for a result with no direction
#   N           normal
#   S, R, I, MS, VS   susceptible, resistant, intermediate, moderately and very susceptible: a microbiology call on an organism
#   U, D, B, W  significant change up or down, better, worse: a call against the patient's last result
OUT_OF_RANGE_FLAGS = frozenset({"H", "L", "HH", "LL", ">", "<", "A", "AA"})
NORMAL_FLAG = "N"
# These say nothing about the reference range, so a result that carries only these has no in-range call.
SUSCEPTIBILITY_FLAGS = frozenset({"S", "R", "I", "MS", "VS"})
TREND_FLAGS = frozenset({"U", "D", "B", "W"})
ABNORMAL_FLAGS = OUT_OF_RANGE_FLAGS | {NORMAL_FLAG} | SUSCEPTIBILITY_FLAGS | TREND_FLAGS
# HL7 table 0085, observation result status, and table 0123, the order's result status.
OBSERVATION_STATUSES = frozenset({"C", "D", "F", "I", "N", "O", "P", "R", "S", "U", "W", "X"})
ORDER_STATUSES = frozenset({"A", "C", "F", "I", "O", "P", "R", "S", "X", "Y", "Z"})
# OBR-25 to the OBX-11 statuses an order of that status cannot hold: one the lab reports as final or corrected holds no
# observation it is still working on, and one it reports as having no results holds none with a value.
UNFINISHED_OBSERVATION = frozenset({"P", "I"})
REPORTED_OBSERVATION = frozenset({"F", "C", "P"})
CONTRADICTS_THE_ORDER: Mapping[str, frozenset[str]] = {"F": UNFINISHED_OBSERVATION, "C": UNFINISHED_OBSERVATION, "X": REPORTED_OBSERVATION}
# A unit that is a power of ten with its caret sent unescaped, `10^3/uL` or `x10^3/uL`: component 1 is the base, 10 with an optional
# multiplication sign (x, X or *), and component 2 the exponent and the rest. The exponent is digits, and a minus sign before them.
POWER_OF_TEN_BASE = re.compile(r"[xX*]?10")
POWER_OF_TEN_REST = re.compile(r"-?[0-9]+(?:/.+)?")
# HL7 table 0357, message error condition codes, for ERR-3. The texts are the table's, from memory of the standard.
ERROR_CONDITIONS: Mapping[str, str] = {
    "100": "Segment sequence error", "101": "Required field missing", "102": "Data type error", "103": "Table value not found",
    "200": "Unsupported message type", "201": "Unsupported event code", "202": "Unsupported processing id", "203": "Unsupported version id",
    "204": "Unknown key identifier", "205": "Duplicate key identifier", "207": "Application internal error",
}


class Ack(Enum):
    """MSA-1 in original acknowledgement mode."""

    ACCEPTED = "AA"
    ERROR = "AE"
    REJECTED = "AR"


# ERR-8, the user message: what whoever reads the acknowledgement at the lab does next.
WHAT_THE_LAB_DOES: Mapping[Ack, str] = {
    Ack.ACCEPTED: "This message was filed. A person here reads what ERR-7 names; if this reading stands, send it as a correction with a later OBR-22.",
    Ack.ERROR: "Nothing in this message was filed. Send it corrected under a new message control id; the same bytes will be refused again.",
    Ack.REJECTED: "This interface does not take this message. Send what the interface agreement describes.",
}


class RefusalReason(Protocol):
    """What an acknowledgement needs of a reason, whichever module the reason belongs to."""

    @property
    def slug(self) -> str: ...

    @property
    def ack(self) -> Ack: ...

    @property
    def hl7_code(self) -> str: ...


class Reason(Enum):
    """Why the reader refuses a message. Each carries the acknowledgement it earns and its HL7 table 0357 code for ERR-3."""

    NOT_UTF8 = ("not_utf8", Ack.REJECTED, "102")
    CHARACTER_SET = ("character_set", Ack.REJECTED, "103")
    NOT_A_MESSAGE = ("not_a_message", Ack.REJECTED, "100")
    NOT_ORU = ("not_oru", Ack.REJECTED, "200")
    NOT_R01 = ("not_r01", Ack.REJECTED, "201")
    PROCESSING_ID = ("processing_id", Ack.REJECTED, "202")
    VERSION = ("version", Ack.REJECTED, "203")
    NO_CONTROL_ID = ("no_control_id", Ack.REJECTED, "101")
    MISSING_FIELD = ("missing_field", Ack.ERROR, "101")
    BAD_ESCAPE = ("bad_escape", Ack.ERROR, "102")
    BAD_TIMESTAMP = ("bad_timestamp", Ack.ERROR, "102")
    BAD_VALUE = ("bad_value", Ack.ERROR, "102")
    UNKNOWN_CODE = ("unknown_code", Ack.ERROR, "103")
    SEGMENT_OUT_OF_PLACE = ("segment_out_of_place", Ack.ERROR, "100")
    SEGMENT_NOT_READ = ("segment_not_read", Ack.ERROR, "100")
    ORDER_NUMBERS_DISAGREE = ("order_numbers_disagree", Ack.ERROR, "204")
    ORDER_CONTRADICTS_ITSELF = ("order_contradicts_itself", Ack.ERROR, "207")

    def __init__(self, slug: str, ack: Ack, hl7_code: str) -> None:
        self.slug = slug
        self.ack = ack
        self.hl7_code = hl7_code


@dataclass(frozen=True)
class Location:
    """HL7 ERL, where a fault is: which segment of its name, and which field of it when the fault is one field's."""

    segment: str
    sequence: int
    field: Optional[int] = None

    def __str__(self) -> str:
        return f"{self.segment}^{self.sequence}" if self.field is None else f"{self.segment}^{self.sequence}^{self.field}"


@dataclass(frozen=True)
class Refusal:
    reason: RefusalReason
    detail: str
    location: Optional[Location] = None  # nothing for the message as a whole


@dataclass(frozen=True)
class Notice:
    """Something about a message the receiver filed that a person must read, told to the sender as an ERR of severity W in its AA."""

    reason: RefusalReason
    detail: str
    location: Optional[Location] = None


class _RefusalFound(Exception):
    """Carries a refusal up from where it is found to `read_oru`, which returns it. Never leaves this module."""

    def __init__(self, refusal: Refusal) -> None:
        super().__init__(refusal.detail)
        self.refusal = refusal


@dataclass(frozen=True)
class PatientId:
    """One repetition of PID-3: the identifier and the namespace of its assigning authority."""

    id: str
    authority: str
    type_code: str


@dataclass(frozen=True)
class Coded:
    """CWE or CE: the lab's code for the answer, the answer as the lab wrote it, and the coding system."""

    code: str
    text: str
    system: str


@dataclass(frozen=True)
class StructuredNumeric:
    """SN: `<^0.10` is a comparator and a number, `^1^:^40` a ratio, `^2^+` a category."""

    comparator: str
    first: str
    separator: str
    second: str


Value = Union[str, Coded, StructuredNumeric]  # NM, ST, TX and FT are text as written


@dataclass(frozen=True)
class Observation:
    sequence: int  # which OBX of the message this is, for the location an acknowledgement names
    set_id: str
    value_type: str
    code: str
    name: str
    coding_system: str
    sub_id: str  # OBX-4 as sent; empty when the lab sends none
    value: Optional[Value]
    units: Optional[str]  # OBX-6.1, the unit's identifier, or its text when the lab sends no identifier
    units_text: Optional[str]  # OBX-6.2 when the lab sends it beside an identifier; nothing downstream files it
    reference_range: Optional[str]
    abnormal_flags: tuple[str, ...]
    status: str
    observed_at: Optional[datetime]  # OBX-14, this observation's own time when it is not the order's
    comments: tuple[str, ...]
    in_specimen_group: bool = False  # it follows an SPM of its order, where ORU_R01 puts the specimen's own observations
    # in_specimen_group, and the order's first SPM follows an OBX of the order: the group where ORU_R01 places it, after the results
    in_specimen_group_after_results: bool = False


@dataclass(frozen=True)
class Order:
    sequence: int  # which OBR of the message this is, for the location an acknowledgement names
    placer: str  # ORC-2 and OBR-2: the order number the ordering partner gave the requisition
    filler: str  # ORC-3 and OBR-3: the lab's accession
    service: str  # OBR-4, the text of what was ordered, or its identifier when the lab sends no text
    # A time is aware when the lab wrote its UTC offset and naive when it did not; whoever knows the sender's zone places a naive one.
    observed_at: datetime  # OBR-7, when the specimen was drawn
    reported_at: datetime  # OBR-22, when the lab reported this status of the order
    status: str  # OBR-25
    observations: tuple[Observation, ...]
    comments: tuple[str, ...]


@dataclass(frozen=True)
class OruMessage:
    control_id: str
    processing_id: str
    sent_at: datetime
    sending_application: str
    sending_facility: str
    patient_ids: tuple[PatientId, ...]
    orders: tuple[Order, ...]
    comments: tuple[str, ...]


@dataclass(frozen=True)
class Header:
    """The MSH fields an acknowledgement echoes, each as far as the bytes let it be read and empty otherwise."""

    sending_application: str = ""
    sending_facility: str = ""
    receiving_application: str = ""
    receiving_facility: str = ""
    control_id: str = ""
    processing_id: str = ""  # MSH-11 when it is in table 0103


@dataclass(frozen=True)
class Parsed:
    message: OruMessage
    header: Header


@dataclass(frozen=True)
class Refused:
    refusal: Refusal
    header: Header


Reading = Union[Parsed, Refused]


def _at(seg: Segment, n: Optional[int] = None) -> Location:
    return Location(seg.name, seg.sequence, n)


def _refuse(reason: Reason, detail: str, where: Optional[Location] = None) -> _RefusalFound:
    return _RefusalFound(Refusal(reason, detail, where))


def _no_null(text: str) -> str:
    """`text`, or nothing when it is the HL7 null: a null is read as no value and never as two quote characters."""
    return "" if text == NULL else text


class _Fields:
    """Field access on one message, every miss turned into a refusal that names the field."""

    def __init__(self, encoding: Encoding) -> None:
        self.encoding = encoding

    def text(self, seg: Segment, n: int, component: int = 1, sub: int = 1) -> str:
        """Component `component`, subcomponent `sub` of the first repetition of field `n`."""
        return self.part(seg, n, seg.raw(n).split(self.encoding.repetition)[0], component, sub)

    def part(self, seg: Segment, n: int, raw: str, component: int, sub: int = 1) -> str:
        """Component `component`, subcomponent `sub` of `raw`, one repetition of field `n`."""
        try:
            return self.value(seg, n, _no_null(self.encoding.part(raw, component, sub)))
        except Hl7SyntaxError as bad:
            raise _refuse(Reason.BAD_ESCAPE, str(bad), _at(seg, n)) from bad

    def value(self, seg: Segment, n: int, text: str) -> str:
        """`text` as read from field `n`, refused when it holds a character no value holds."""
        unwanted = unwanted_character(text)
        if unwanted is not None:
            raise _refuse(
                Reason.BAD_VALUE, f"{seg.name}-{n} holds {code_point(unwanted)}, a control character or one that reorders text, which no value holds",
                _at(seg, n))
        return text

    def required(self, seg: Segment, n: int, what: str, component: int = 1) -> str:
        value = self.text(seg, n, component)
        if not value:
            raise _refuse(Reason.MISSING_FIELD, f"{seg.name}-{n} ({what}) is empty", _at(seg, n))
        return value

    def time(self, seg: Segment, n: int, what: str) -> datetime:
        raw = self.required(seg, n, what)
        try:
            return parse_dtm(raw)
        except Hl7SyntaxError as bad:
            raise _refuse(Reason.BAD_TIMESTAMP, f"{seg.name}-{n} ({what}): {bad}", _at(seg, n)) from bad

    def whole(self, seg: Segment, n: int) -> Optional[str]:
        """Field `n` as one text, for a field whose data type has no components: an unescaped delimiter in it is text, never a cut."""
        return self.value(seg, n, _no_null(self.unescape(seg, n, seg.raw(n)))) or None

    def component(self, seg: Segment, n: int, component: int) -> str:
        """Component `component` of field `n` as one text, for a data type whose components have no subcomponents and do not repeat."""
        components = seg.raw(n).split(self.encoding.component)
        return self.value(seg, n, _no_null(self.unescape(seg, n, components[component - 1]))) if component <= len(components) else ""

    def repetitions(self, seg: Segment, n: int) -> list[str]:
        return self.encoding.repetitions(seg.raw(n))

    def unescape(self, seg: Segment, n: int, raw: str) -> str:
        try:
            return self.encoding.unescape(raw)
        except Hl7SyntaxError as bad:
            raise _refuse(Reason.BAD_ESCAPE, str(bad), _at(seg, n)) from bad


def _split(text: str) -> tuple[Encoding, list[Segment]]:
    """The message's own encoding and its segments, when the text is one message and no piece of a batch."""
    try:
        encoding = encoding_of(text)
        found = segments(text, encoding)
    except Hl7SyntaxError as bad:
        raise _refuse(Reason.NOT_A_MESSAGE, str(bad)) from bad
    if any(s.name == "MSH" for s in found[1:]):
        raise _refuse(Reason.NOT_A_MESSAGE, "a second MSH: this is several messages, and one delivery to this interface is one message or one batch file")
    batch = next((s for s in found if s.name in BATCH_HEADERS + BATCH_TRAILERS), None)
    if batch is not None:
        raise _refuse(
            Reason.NOT_A_MESSAGE, f"{batch.name} belongs to a batch file, not to a message; a batch file is delivered whole, with its FHS first",
            _at(batch))
    return encoding, found


def _check_header(f: _Fields, msh: Segment) -> None:
    """Refuse a message whose MSH names another type, event, processing id, version or character set, or no control id."""
    kind, event, structure = f.text(msh, 9, 1), f.text(msh, 9, 2), f.text(msh, 9, 3)
    if kind != "ORU":
        raise _refuse(Reason.NOT_ORU, f"MSH-9 is {kind or 'empty'}^{event}; this receiver takes ORU^R01 only", _at(msh, 9))
    if event != "R01" or structure not in ("", "ORU_R01"):
        raise _refuse(Reason.NOT_R01, f"MSH-9 is ORU^{event}^{structure}; this receiver takes ORU^R01 only", _at(msh, 9))
    if f.text(msh, 11) not in PROCESSING_IDS:
        raise _refuse(Reason.PROCESSING_ID, f"MSH-11 is {f.text(msh, 11)!r}, which is not in HL7 table 0103 ({', '.join(PROCESSING_IDS)})", _at(msh, 11))
    if f.text(msh, 12) != VERSION:
        raise _refuse(Reason.VERSION, f"MSH-12 is {f.text(msh, 12)!r}; this receiver reads HL7 v{VERSION}", _at(msh, 12))
    if not f.text(msh, 10):
        raise _refuse(Reason.NO_CONTROL_ID, "MSH-10, the message control id, is empty, so the message cannot be acknowledged", _at(msh, 10))
    declared = [f.part(msh, 18, raw, 1) for raw in f.repetitions(msh, 18)]
    other = [name for name in declared if name not in CHARACTER_SETS]
    if other:
        raise _refuse(Reason.CHARACTER_SET, f"MSH-18 declares {', '.join(other)}; this receiver reads UNICODE UTF-8 only", _at(msh, 18))


def _sn(f: _Fields, seg: Segment, raw: str) -> StructuredNumeric:
    """OBX-5 as SN: an optional comparator, a number, and either nothing more, a separator and a second number, or `+` alone."""
    not_one = _refuse(Reason.BAD_VALUE, f"OBX-5 {raw!r} is not a structured numeric (comparator^number^separator^number)", _at(seg, 5))
    if len(raw.split(f.encoding.component)) > 4 or f.encoding.subcomponent in raw:
        raise not_one
    comparator, first, separator, second = (f.text(seg, 5, n) for n in range(1, 5))
    if comparator not in SN_COMPARATORS or separator not in SN_SEPARATORS or not NM.fullmatch(first):
        raise not_one
    if second and not (separator and NM.fullmatch(second)):
        raise not_one
    if separator and not second and separator != SN_SEPARATOR_ALONE:
        raise not_one
    return StructuredNumeric(comparator, first, separator, second)


def _coded(f: _Fields, seg: Segment, raw: str) -> Coded:
    coded = Coded(f.text(seg, 5, 1), f.text(seg, 5, 2), f.text(seg, 5, 3))
    if not coded.text:
        raise _refuse(Reason.BAD_VALUE, f"OBX-5 {raw!r} is coded with no text; a member is shown the lab's words, never a bare code", _at(seg, 5))
    return coded


def _text(f: _Fields, seg: Segment, raw: str, value_type: str) -> str:
    """OBX-5 as NM, ST, TX or FT: one text. Under NM it is a number, or a censored value or titre, which labs send as NM."""
    if f.encoding.component in raw or f.encoding.subcomponent in raw:
        raise _refuse(Reason.BAD_VALUE, f"OBX-5 {raw!r} is {value_type} and holds an unescaped component or subcomponent separator", _at(seg, 5))
    text = f.value(seg, 5, f.unescape(seg, 5, raw))
    if value_type == "NM" and not (NM.fullmatch(text) or NM_AS_WRITTEN.fullmatch(text)):
        raise _refuse(Reason.BAD_VALUE, f"OBX-5 {text!r} is declared NM and is not a number, a censored number or a titre", _at(seg, 5))
    return text


def _value(f: _Fields, seg: Segment, value_type: str) -> Optional[Value]:
    """OBX-5 read as OBX-2 declares it. An empty or null OBX-5 is no value; a repeated one is refused, since a result is one value."""
    reps = f.repetitions(seg, 5)
    if not reps or reps == [NULL]:
        return None
    if len(reps) > 1:
        raise _refuse(Reason.BAD_VALUE, f"OBX-5 repeats {len(reps)} times; one result is one value", _at(seg, 5))
    if value_type not in VALUE_TYPES:
        raise _refuse(Reason.UNKNOWN_CODE, f"OBX-2 is {value_type or 'empty'}; this receiver reads {', '.join(sorted(VALUE_TYPES))}", _at(seg, 2))
    if value_type == "SN":
        return _sn(f, seg, reps[0])
    if value_type in TEXT_TYPES or value_type == "NM":
        return _text(f, seg, reps[0], value_type)
    return _coded(f, seg, reps[0])


def _units(f: _Fields, seg: Segment) -> tuple[Optional[str], Optional[str]]:
    """OBX-6, a CE (identifier^text^coding system): the unit the payload's `measurementUnits` holds, and the unit's text beside it.

    The unit is the CE's identifier, whether or not a coding system is named (`mg/dL^milligrams per
    deciliter` is `mg/dL`), and its text when the lab sends no identifier. One shape is read
    otherwise: a power of ten with its caret sent unescaped, `10^3/uL` or `x10^3/uL`, whose first
    component is the base and whose second is the exponent and the rest. Cut as a CE it would file
    the unit `10` or `x10`, so the two components are the unit and whatever follows them is the CE's text.
    """
    first, second, third = (f.component(seg, 6, n) for n in (1, 2, 3))
    if POWER_OF_TEN_BASE.fullmatch(first) and POWER_OF_TEN_REST.fullmatch(second):
        return f"{first}{f.encoding.component}{second}", third or None
    if first:
        return first, second or None
    return second or None, None


def _flags(f: _Fields, seg: Segment) -> tuple[str, ...]:
    flags = tuple(flag for raw in f.repetitions(seg, 8) if (flag := _no_null(f.unescape(seg, 8, raw))))
    unknown = [flag for flag in flags if flag not in ABNORMAL_FLAGS]
    if unknown:
        raise _refuse(Reason.UNKNOWN_CODE, f"OBX-8 holds {', '.join(unknown)}, which HL7 table 0078 does not", _at(seg, 8))
    return flags


@dataclass
class _OpenObservation:
    obx: Segment
    in_specimen_group: bool
    in_specimen_group_after_results: bool
    comments: list[str] = field(default_factory=list)


@dataclass
class _OpenOrder:
    orc: Optional[Segment]
    obr: Segment
    comments: list[str] = field(default_factory=list)
    observations: list[_OpenObservation] = field(default_factory=list)
    specimen_seen: bool = False  # an SPM has opened the order's specimen group
    specimen_after_results: bool = False  # the order's first SPM follows an OBX of the order


@dataclass
class _Groups:
    """The ORU_R01 groups found so far, and the ORC still waiting for its OBR."""

    pid: Optional[Segment] = None
    patient_comments: list[str] = field(default_factory=list)
    orders: list[_OpenOrder] = field(default_factory=list)
    waiting_orc: Optional[Segment] = None

    def comments_here(self) -> list[str]:
        """Where an NTE at this point belongs: the last OBX, else its OBR, else the patient."""
        if not self.orders:
            return self.patient_comments
        order = self.orders[-1]
        return order.observations[-1].comments if order.observations else order.comments


def _comment(f: _Fields, seg: Segment) -> list[str]:
    """The lines of one NTE: each repetition of NTE-3 is a line."""
    return [f.unescape(seg, 3, raw) for raw in f.repetitions(seg, 3)]


def _out_of_place(seg: Segment, why: str) -> _RefusalFound:
    return _refuse(Reason.SEGMENT_OUT_OF_PLACE, why, _at(seg))


def _place_in_order(f: _Fields, groups: _Groups, seg: Segment) -> None:
    """Put an OBX or an NTE where the open order has it and open the order's specimen group at an SPM, or refuse the segment by name."""
    if seg.name == SPECIMEN:
        if not groups.orders:
            raise _out_of_place(seg, "SPM before any OBR: a specimen belongs to an order")
        order = groups.orders[-1]
        if not order.specimen_seen:
            order.specimen_after_results = bool(order.observations)
        order.specimen_seen = True
    elif seg.name == "OBX":
        if not groups.orders:
            raise _out_of_place(seg, "OBX before any OBR: an observation belongs to an order")
        order = groups.orders[-1]
        order.observations.append(
            _OpenObservation(seg, in_specimen_group=order.specimen_seen, in_specimen_group_after_results=order.specimen_after_results))
    elif seg.name == "NTE":
        groups.comments_here().extend(_comment(f, seg))
    else:
        raise _out_of_place(seg, f"{seg.name} has no place in an ORU^R01")


def _place(f: _Fields, groups: _Groups, seg: Segment) -> None:
    """Put one segment in its group, or refuse it by name."""
    if seg.name == "PID":
        if groups.pid is not None:
            raise _refuse(Reason.SEGMENT_NOT_READ, "a second PID: this receiver reads one patient per message", _at(seg))
        groups.pid = seg
    elif groups.pid is None:
        raise _out_of_place(seg, f"{seg.name} before PID: every result is filed under the patient PID names")
    elif groups.waiting_orc is not None and seg.name != "OBR":
        raise _out_of_place(seg, f"{seg.name} between an ORC and its OBR: an ORC is followed by its OBR")
    elif seg.name == "ORC":
        groups.waiting_orc = seg
    elif seg.name == "OBR":
        groups.orders.append(_OpenOrder(groups.waiting_orc, seg))
        groups.waiting_orc = None
    else:
        _place_in_order(f, groups, seg)


def _structure(f: _Fields, found: list[Segment]) -> tuple[Segment, _Groups]:
    """The PID, and the orders and every comment where ORU_R01 puts it."""
    groups = _Groups()
    for seg in found[1:]:
        if seg.name in SKIPPED_SEGMENTS or seg.name.startswith("Z"):
            continue
        if seg.name in NOT_READ:
            raise _refuse(Reason.SEGMENT_NOT_READ, f"{seg.name}, {NOT_READ[seg.name]}, is not read: filing this message would file part of one", _at(seg))
        _place(f, groups, seg)
    if groups.pid is None:
        raise _refuse(Reason.SEGMENT_OUT_OF_PLACE, "no PID: a result is filed under a patient")
    if groups.waiting_orc is not None:
        raise _out_of_place(groups.waiting_orc, "the last ORC has no OBR after it")
    if not groups.orders:
        raise _refuse(Reason.SEGMENT_OUT_OF_PLACE, "an ORU^R01 needs at least one OBR")
    return groups.pid, groups


def _observation(f: _Fields, o: _OpenObservation) -> Observation:
    seg = o.obx
    status = f.required(seg, 11, "observation result status")
    if status not in OBSERVATION_STATUSES:
        raise _refuse(Reason.UNKNOWN_CODE, f"OBX-11 is {status!r}, which is not in HL7 table 0085", _at(seg, 11))
    value_type = f.text(seg, 2)
    units, units_text = _units(f, seg)
    return Observation(
        sequence=seg.sequence,
        set_id=f.text(seg, 1),
        value_type=value_type,
        code=f.required(seg, 3, "observation identifier", component=1),
        name=f.required(seg, 3, "observation text", component=2),
        coding_system=f.text(seg, 3, 3),
        sub_id=f.text(seg, 4),
        value=_value(f, seg, value_type),
        units=units,
        units_text=units_text,
        reference_range=f.whole(seg, 7),
        abnormal_flags=_flags(f, seg),
        status=status,
        observed_at=f.time(seg, 14, "observation time") if f.text(seg, 14) else None,
        comments=tuple(o.comments),
        in_specimen_group=o.in_specimen_group,
        in_specimen_group_after_results=o.in_specimen_group_after_results,
    )


def _one_number(f: _Fields, orc: Optional[Segment], obr: Segment, n: int, what: str, required: bool) -> str:
    """An order number OBR carries and ORC may repeat; the two must agree."""
    from_obr = f.text(obr, n)
    from_orc = f.text(orc, n) if orc else ""
    if from_orc and from_obr and from_orc != from_obr:
        raise _refuse(Reason.ORDER_NUMBERS_DISAGREE, f"ORC-{n} {from_orc!r} and OBR-{n} {from_obr!r} name two {what}s", _at(obr, n))
    number = from_obr or from_orc
    if required and not number:
        raise _refuse(Reason.MISSING_FIELD, f"neither ORC-{n} nor OBR-{n} ({what}) is given", _at(obr, n))
    return number


def _order_status(f: _Fields, obr: Segment, observations: tuple[Observation, ...]) -> str:
    """OBR-25, which must be in table 0123 and must not contradict the observations under it."""
    status = f.required(obr, 25, "result status")
    if status not in ORDER_STATUSES:
        raise _refuse(Reason.UNKNOWN_CODE, f"OBR-25 is {status!r}, which is not in HL7 table 0123", _at(obr, 25))
    contradicting = [f"OBX {obs.sequence} is {obs.status}" for obs in observations if obs.status in CONTRADICTS_THE_ORDER.get(status, ())]
    if contradicting:
        raise _refuse(Reason.ORDER_CONTRADICTS_ITSELF, f"OBR-25 is {status} and {', '.join(contradicting)}", _at(obr, 25))
    return status


def _order(f: _Fields, o: _OpenOrder) -> Order:
    observations = tuple(_observation(f, open_observation) for open_observation in o.observations)
    service = f.text(o.obr, 4, 2) or f.text(o.obr, 4, 1)
    if not service:
        raise _refuse(Reason.MISSING_FIELD, "OBR-4 (universal service identifier) is empty", _at(o.obr, 4))
    return Order(
        sequence=o.obr.sequence,
        placer=_one_number(f, o.orc, o.obr, 2, "placer order number", required=True),
        filler=_one_number(f, o.orc, o.obr, 3, "filler order number", required=False),
        service=service,
        observed_at=f.time(o.obr, 7, "observation time"),
        reported_at=f.time(o.obr, 22, "results report time"),
        status=_order_status(f, o.obr, observations),
        observations=observations,
        comments=tuple(o.comments),
    )


def _patient_ids(f: _Fields, pid: Segment) -> tuple[PatientId, ...]:
    ids = tuple(PatientId(f.part(pid, 3, raw, 1), f.part(pid, 3, raw, 4), f.part(pid, 3, raw, 5)) for raw in f.repetitions(pid, 3))
    if not any(i.id for i in ids):
        raise _refuse(Reason.MISSING_FIELD, "PID-3, the patient identifier list, is empty", _at(pid, 3))
    return ids


def _read(encoding: Encoding, found: list[Segment]) -> OruMessage:
    f, msh = _Fields(encoding), found[0]
    _check_header(f, msh)
    pid, groups = _structure(f, found)
    return OruMessage(
        control_id=f.text(msh, 10),
        processing_id=f.text(msh, 11),
        sent_at=f.time(msh, 7, "message time"),
        sending_application=f.text(msh, 3),
        sending_facility=f.text(msh, 4),
        patient_ids=_patient_ids(f, pid),
        orders=tuple(_order(f, o) for o in groups.orders),
        comments=tuple(groups.patient_comments),
    )


def _echoed(encoding: Encoding, msh: Segment, n: int) -> str:
    """The first component of MSH-`n` for an acknowledgement to echo; empty when its escapes cannot be decoded."""
    try:
        return encoding.part(msh.raw(n), 1)
    except Hl7SyntaxError:
        return ""


def _header(encoding: Encoding, msh: Segment) -> Header:
    application, facility, to_application, to_facility, control_id, processing_id = (_echoed(encoding, msh, n) for n in (3, 4, 5, 6, 10, 11))
    return Header(application, facility, to_application, to_facility, control_id, processing_id if processing_id in PROCESSING_IDS else "")


def _first_segment(text: str) -> Optional[tuple[Encoding, Segment]]:
    """The MSH of a text and the encoding it declares, when its first line is an MSH this reader can split."""
    try:
        encoding = encoding_of(text)
        return encoding, segments(LINE_BREAK.split(text)[0], encoding)[0]
    except Hl7SyntaxError:
        return None


def _header_of_unsplit(text: str) -> Header:
    """The header of a text that is not one message, from its first line when that is an MSH; an empty header otherwise."""
    first = _first_segment(text)
    return _header(*first) if first else Header()


def _not_utf8(data: bytes, bad: UnicodeDecodeError) -> Refused:
    """The refusal of bytes that are not UTF-8, answered to the sender and control id their MSH names when it can be read byte for byte.

    Latin-1 gives every byte a character, so the MSH's delimiters and its ASCII fields read as they
    were sent whatever character set the sender wrote in.
    """
    detail = f"the message is not UTF-8: byte {bad.start} is {data[bad.start:bad.start + 1]!r}"
    first = _first_segment(data.decode("latin-1"))
    if first is None:
        return Refused(Refusal(Reason.NOT_UTF8, detail), Header())
    declared = _echoed(*first, 18)
    said = f"MSH-18 declares {declared}" if declared else "MSH-18 declares no character set"
    return Refused(Refusal(Reason.NOT_UTF8, f"{detail}; {said}, and this receiver reads UNICODE UTF-8 only", Location("MSH", 1, 18)), _header(*first))


def read_oru(data: bytes) -> Reading:
    """One delivered message, read. Nothing in `data` makes this raise: every way the bytes can be wrong comes back as a refusal."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as bad:
        return _not_utf8(data, bad)
    try:
        encoding, found = _split(text)
    except _RefusalFound as refused:
        return Refused(refused.refusal, _header_of_unsplit(text))
    header = _header(encoding, found[0])
    try:
        return Parsed(_read(encoding, found), header)
    except _RefusalFound as refused:
        return Refused(refused.refusal, header)


def _ack_header(e: Encoding, answered: Header, digest: str, at: datetime, own_processing_id: str) -> str:
    """MSH of the acknowledgement: the two parties swapped, the processing id of the message answered, and a control id from its bytes."""
    return e.segment(
        "MSH", e.compose(answered.receiving_application), e.compose(answered.receiving_facility), e.compose(answered.sending_application),
        e.compose(answered.sending_facility), timestamp(at), "", e.compose("ACK", "R01", "ACK"), f"ACK{digest[:17]}",
        answered.processing_id or own_processing_id, VERSION,
    )


def _err(e: Encoding, found: Union[Refusal, Notice]) -> str:
    """ERR-2 where, ERR-3 the table 0357 code and its text, ERR-4 severity (table 0516: E for a refusal, W for a notice),
    ERR-5 the receiver's own reason, ERR-7 what was found, ERR-8 what to do."""
    where = found.location
    erl = e.compose(where.segment, str(where.sequence), *([str(where.field)] if where.field is not None else [])) if where else ""
    code = found.reason.hl7_code
    severity = "W" if isinstance(found, Notice) else "E"
    return e.segment(
        "ERR", "", erl, e.compose(code, ERROR_CONDITIONS[code], "HL70357"), severity, e.compose(found.reason.slug, "", "L"), "",
        e.compose(found.detail), e.compose(WHAT_THE_LAB_DOES[found.reason.ack]),
    )


def acknowledgement(
        answered: Header, digest: str, refusal: Optional[Refusal], at: datetime, own_processing_id: str = "P", notices: tuple[Notice, ...] = ()) -> bytes:
    """The ACK^R01 for one delivered message: AA with no refusal, with an ERR of severity W for each notice; else the refusal's AE or AR with an ERR segment.

    MSA-2 echoes MSH-10 and MSH-11 echoes MSH-11: an acknowledgement is processed as the message it
    answers is. Bytes with no readable MSH-11 are answered under `own_processing_id`, the receiver's
    own. In ERR, the diagnostic an interface team reads (which field, what it held) is ERR-7 and
    what the lab does next is ERR-8. The acknowledgement's own control id is derived from `digest`,
    the digest of the bytes it answers, so the same delivery always gets the same one.
    """
    e = DEFAULT_ENCODING
    ack = refusal.reason.ack if refusal else Ack.ACCEPTED
    lines = [_ack_header(e, answered, digest, at, own_processing_id), e.segment("MSA", ack.value, e.compose(answered.control_id))]
    if refusal:
        lines.append(_err(e, refusal))
    lines.extend(_err(e, notice) for notice in notices)
    return "".join(line + SEGMENT_END for line in lines).encode("utf-8")
