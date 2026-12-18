"""HL7 v2 encoding: the delimiters a message declares, the escapes that let a value carry them, segments and timestamps.

A message names its own delimiters. MSH-1 is the field separator, the character right after `MSH`,
and MSH-2 the next four: component, repetition, escape and subcomponent, in that order. `|^~\\&` is
usual and not required, so every split here reads the message's own `Encoding`.

A value that holds a delimiter is sent escaped: `\\F\\` field, `\\S\\` component, `\\T\\`
subcomponent, `\\R\\` repetition, `\\E\\` the escape character itself, each written with the
message's escape character. A field is split into repetitions, components and subcomponents first
and unescaped last, so an escaped `^` is never read as a component break.

Formatted text carries more escapes, and a value is read as plain text by one rule:

| Escape | Read as |
|---|---|
| `\\.br\\`, `\\.sp\\` and `\\.sp 2\\`, `\\.ce\\` | one line break. Each begins a new line; how many lines `.sp` skips and the centring of `.ce` are not kept |
| `\\H\\`, `\\N\\`, `\\.in+4\\`, `\\.ti-2\\`, `\\.sk 3\\`, `\\.fi\\`, `\\.nf\\` | nothing. Highlighting, indents, spaces to skip and wrap modes are marks on the text, not text |
| `\\X0D\\`, `\\XC3A9\\` | the bytes the hex digits give, as UTF-8, the only character set this reader takes. A carriage return or line feed among them is a line break. Bytes that are not UTF-8 are refused by name |
| `\\Cxxyy\\`, `\\Mxxyyzz\\`, `\\Zxx\\`, anything else | refused by name: a switch to another character set, or a sender's own escape, has no reading here |

A line break inside a value is the one character LF, and `escape_text` writes it back as
`\\.br\\`. Any other control character, and a character that reorders the text around it, is
written back as the `\\X..\\` escape of its bytes, so whatever a message carried can be echoed in
an acknowledgement without a raw control byte in it. `unwanted_character` finds the first such
character of a text, for a reader that will not file one.

HL7 v2 ends a segment with a carriage return. A file drop that passed through an editor or a Unix
tool ends them with `\\n` or `\\r\\n` instead, and `segments` accepts all three. A raw CR or LF is
always a segment end.

MLLP framing (the 0x0B start and 0x1C 0x0D end bytes of a TCP connection), a byte order mark and
the FHS/BHS batch headers of a file of messages are not part of a message, and each is refused here
by name.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional, Sequence, Union

SEGMENT_END = "\r"
LINE_BREAK = re.compile(r"\r\n|\r|\n")
SEGMENT_NAME = re.compile(r"[A-Z][A-Z0-9]{2}")
# HL7 DTM to the minute or finer: seconds, then a fraction of them, and the UTC offset are each optional, as the standard
# has them. ASCII digits only: `\d` alone also matches the digits of other scripts.
DTM = re.compile(r"(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(?:(\d{2})(?:\.\d{1,4})?)?(?:([+-])(\d{2})(\d{2}))?", re.ASCII)
# No zone keeps a clock further from UTC than fourteen hours, the Line Islands'.
FURTHEST_OFFSET = timedelta(hours=14)
# The HL7 null: two double quotes as the whole of a field or component say it has no value, which is not the text `""`.
NULL = '""'
MLLP_START = "\x0b"
MLLP_END = "\x1c"
BYTE_ORDER_MARK = "\N{ZERO WIDTH NO-BREAK SPACE}"
BATCH_HEADERS = ("FHS", "BHS")
BATCH_TRAILERS = ("BTS", "FTS")
# Characters that reorder or re-embed the text around them (the bidirectional marks, embeddings, overrides and isolates), and the
# two separators Unicode gives a line and a paragraph. None is a control character by category, and none belongs in a value.
REORDERING_AND_SEPARATING = frozenset("\N{ARABIC LETTER MARK}\N{LEFT-TO-RIGHT MARK}\N{RIGHT-TO-LEFT MARK}\N{LEFT-TO-RIGHT EMBEDDING}\N{RIGHT-TO-LEFT EMBEDDING}\N{POP DIRECTIONAL FORMATTING}\N{LEFT-TO-RIGHT OVERRIDE}\N{RIGHT-TO-LEFT OVERRIDE}\N{LEFT-TO-RIGHT ISOLATE}\N{RIGHT-TO-LEFT ISOLATE}\N{FIRST STRONG ISOLATE}\N{POP DIRECTIONAL ISOLATE}\N{LINE SEPARATOR}\N{PARAGRAPH SEPARATOR}")
# Formatted-text commands, each with its optional count or indent. The first three begin a new line; the rest are marks.
NEW_LINE_COMMAND = re.compile(r"\.(?:br|sp|ce)\s*[+-]?[0-9]*")
MARK = re.compile(r"H|N|\.(?:in|ti|sk|fi|nf)\s*[+-]?[0-9]*")
HEX_BYTES = re.compile(r"X((?:[0-9A-Fa-f]{2})+)")

# A component given as a sequence is its subcomponents.
Component = Union[str, Sequence[str]]


def unwanted_character(text: str) -> Optional[str]:
    """The first character of `text` no value holds: a control character (C0, DEL or C1, a line break included) or one of
    REORDERING_AND_SEPARATING. Nothing when the text has none."""
    return next((c for c in text if unicodedata.category(c) == "Cc" or c in REORDERING_AND_SEPARATING), None)


def code_point(character: str) -> str:
    return f"U+{ord(character):04X}"


class Hl7SyntaxError(ValueError):
    """The text is not HL7 v2 this reader can split: an unknown escape, a malformed segment or timestamp."""


@dataclass(frozen=True)
class Encoding:
    """The five delimiters of one message, as MSH-1 and MSH-2 declare them."""

    field: str = "|"
    component: str = "^"
    repetition: str = "~"
    escape: str = "\\"
    subcomponent: str = "&"

    def __post_init__(self) -> None:
        chosen = (self.field, self.component, self.repetition, self.escape, self.subcomponent)
        if any(len(c) != 1 or c.isalnum() or c.isspace() for c in chosen) or len(set(chosen)) != 5:
            raise Hl7SyntaxError(f"MSH-1 and MSH-2 must name five different characters that are not letters, digits or spaces; got {''.join(chosen)!r}")

    @property
    def msh2(self) -> str:
        return f"{self.component}{self.repetition}{self.escape}{self.subcomponent}"

    def _escapes(self) -> dict[str, str]:
        """Each delimiter to the letter that stands for it inside an escape."""
        return {self.escape: "E", self.field: "F", self.component: "S", self.subcomponent: "T", self.repetition: "R"}

    def escape_text(self, text: str) -> str:
        """`text` with every delimiter escaped, every line break (LF, CR or CRLF) sent as `.br`, and any other character
        `unwanted_character` names sent as the hex escape of its UTF-8 bytes, so any text can be sent with no raw control byte."""
        names = self._escapes() | {"\n": ".br"}
        lines = LINE_BREAK.sub("\n", text)
        return "".join(f"{self.escape}{names.get(c) or self._as_hex(c)}{self.escape}" if c in names or unwanted_character(c) else c for c in lines)

    @staticmethod
    def _as_hex(character: str) -> str:
        return f"X{character.encode('utf-8').hex().upper()}"

    def unescape(self, text: str) -> str:
        """`text` as plain text, by the rule in the module docstring. Raises Hl7SyntaxError on an escape with no reading, or one left open."""
        out, i = [], 0
        while i < len(text):
            if text[i] != self.escape:
                out.append(text[i])
                i += 1
                continue
            end = text.find(self.escape, i + 1)
            if end < 0:
                raise Hl7SyntaxError(f"an escape is opened and never closed in {text!r}")
            out.append(self._escaped(text[i + 1:end]))
            i = end + 1
        return LINE_BREAK.sub("\n", "".join(out))

    def _escaped(self, name: str) -> str:
        """What the escape `name` stands for."""
        delimiters = {letter: c for c, letter in self._escapes().items()}
        if name in delimiters:
            return delimiters[name]
        if NEW_LINE_COMMAND.fullmatch(name):
            return "\n"
        if MARK.fullmatch(name):
            return ""
        hexadecimal = HEX_BYTES.fullmatch(name)
        if hexadecimal is None:
            raise Hl7SyntaxError(f"the escape {self.escape}{name}{self.escape} has no reading here (F, S, T, R, E, formatting commands and X hex are read)")
        try:
            return bytes.fromhex(hexadecimal[1]).decode("utf-8")
        except UnicodeDecodeError as not_utf8:
            raise Hl7SyntaxError(f"the escape {self.escape}{name}{self.escape} gives bytes that are not UTF-8, the character set this reader takes") from not_utf8

    def repetitions(self, raw: str) -> list[str]:
        """The repetitions of one raw field; none for an empty field."""
        return raw.split(self.repetition) if raw else []

    def part(self, raw: str, n: int, sub: int = 1) -> str:
        """Component `n`, subcomponent `sub` (both from 1) of one raw repetition, unescaped; empty when it is absent."""
        components = raw.split(self.component)
        if n > len(components):
            return ""
        subcomponents = components[n - 1].split(self.subcomponent)
        return self.unescape(subcomponents[sub - 1]) if sub <= len(subcomponents) else ""

    def compose(self, *components: Component) -> str:
        """One field from its components, each escaped. A component given as a sequence is joined from its subcomponents."""
        return self.component.join(
            self.escape_text(c) if isinstance(c, str) else self.subcomponent.join(self.escape_text(s) for s in c) for c in components
        )

    def segment(self, name: str, *fields: str) -> str:
        """One segment from fields already composed. For MSH, `fields` start at MSH-3: MSH-1 and MSH-2 are the encoding."""
        if name == "MSH":
            return self.field.join(["MSH", self.msh2, *fields])
        return self.field.join([name, *fields])


DEFAULT_ENCODING = Encoding()


@dataclass(frozen=True)
class Segment:
    """One segment: its name, its raw fields indexed by HL7 field number, and which segment of that name it is."""

    name: str
    fields: tuple[str, ...]  # fields[n] is field n; fields[0] is the name, and for MSH fields[1] is MSH-1
    sequence: int

    def raw(self, n: int) -> str:
        return self.fields[n] if n < len(self.fields) else ""


def encoding_of(text: str) -> Encoding:
    """The delimiters a message's MSH declares. Raises Hl7SyntaxError when the text does not start with an MSH this reader reads."""
    if text.startswith(BYTE_ORDER_MARK):
        raise Hl7SyntaxError("the text starts with a byte order mark (U+FEFF); a message starts with MSH, and the sender or the transport removes the mark")
    if text.startswith(MLLP_START):
        raise Hl7SyntaxError("the message still has its MLLP start byte (0x0B); the transport strips the frame before the reader")
    if text[:3] in BATCH_HEADERS:
        raise Hl7SyntaxError(f"the text starts with the batch header {text[:3]}; this is a batch file, and a message starts with MSH")
    if not text.startswith("MSH") or len(text) < 9:
        raise Hl7SyntaxError(f"a message starts with MSH and its encoding characters; this starts with {text[:12]!r}")
    field = text[3]
    end = text.find(field, 4)
    msh2 = text[4:end] if end > 0 else ""
    if len(msh2) != 4:
        raise Hl7SyntaxError(f"MSH-2 must hold four encoding characters (component, repetition, escape, subcomponent); it holds {msh2!r}")
    return Encoding(field, *msh2)


def segments(text: str, encoding: Encoding) -> list[Segment]:
    """Every segment of a message, split at CR, LF or CRLF. Blank lines are skipped. Raises Hl7SyntaxError on a line that is not a segment."""
    out: list[Segment] = []
    seen: dict[str, int] = {}
    for line in LINE_BREAK.split(text):
        if not line:
            continue
        name = line[:3]
        if line.startswith(MLLP_END):
            raise Hl7SyntaxError("the message still has its MLLP end bytes (0x1C 0x0D); the transport strips the frame before the reader")
        if not SEGMENT_NAME.fullmatch(name) or line[3:4] not in ("", encoding.field):
            raise Hl7SyntaxError(f"segment {len(out) + 1} is not a segment: {line[:20]!r}")
        fields = line.split(encoding.field)
        if name == "MSH":
            fields = ["MSH", encoding.field, *fields[1:]]
        seen[name] = seen.get(name, 0) + 1
        out.append(Segment(name, tuple(fields), seen[name]))
    return out


def parse_dtm(text: str) -> datetime:
    """An HL7 DTM read to the minute or finer. Aware, in its own offset, when it carries one; naive when it carries none.

    A DTM with no offset is the sender's local time, which only whoever knows the sender's zone can
    place, so it comes back naive for the caller to place. Seconds are zero when absent and a
    fraction of a second is dropped. Raises Hl7SyntaxError for a time with no minute, for a date
    that does not exist, for an offset no zone keeps (minutes past 59, or more than fourteen
    hours), and for a time that leaves the calendar once its offset is applied.
    """
    found = DTM.fullmatch(text)
    if not found:
        raise Hl7SyntaxError(f"{text!r} is not a time to the minute or finer (YYYYMMDDHHMM[SS[.S]][+/-ZZZZ], in ASCII digits)")
    year, month, day, hour, minute, second, sign, off_hours, off_minutes = found.groups()
    offset = timedelta(hours=int(off_hours or 0), minutes=int(off_minutes or 0))
    if int(off_minutes or 0) > 59 or offset > FURTHEST_OFFSET:
        raise Hl7SyntaxError(f"{text!r} carries the UTC offset {sign}{off_hours}{off_minutes}, which no zone keeps")
    try:
        local = datetime(int(year), int(month), int(day), int(hour), int(minute), int(second or 0))
        if sign is None:
            return local
        placed = local.replace(tzinfo=timezone(offset if sign == "+" else -offset))
        # The first and last days of the calendar leave it once an offset is applied, which is an OverflowError.
        placed.astimezone(timezone.utc)
        return placed
    except (ValueError, OverflowError) as invalid:
        raise Hl7SyntaxError(f"{text!r} is not a calendar time: {invalid}") from invalid


def timestamp(when: datetime) -> str:
    """An aware datetime as HL7 DTM in UTC, to the second."""
    return when.astimezone(timezone.utc).strftime("%Y%m%d%H%M%S+0000")
