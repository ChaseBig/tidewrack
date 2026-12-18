"""HL7 v2 encoding: each escape, the message's own delimiters, segment ends and timestamps, and values that survive the wire."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest
from hypothesis import assume, given
from hypothesis import strategies as st

from dataplatform.hl7 import DEFAULT_ENCODING, Encoding, Hl7SyntaxError, encoding_of, parse_dtm, segments, timestamp, unwanted_character

PIPE_HAT = DEFAULT_ENCODING
# A lab may declare other delimiters in MSH-1 and MSH-2; every split must read the message's own.
HASH_BANG = Encoding(field="#", component="!", repetition="@", escape="%", subcomponent="$")


@pytest.mark.parametrize("text, sent", [
    ("A|B", r"A\F\B"),
    ("A^B", r"A\S\B"),
    ("A&B", r"A\T\B"),
    ("A~B", r"A\R\B"),
    ("A\\B", r"A\E\B"),
    ("|^&~\\", "\\F\\\\S\\\\T\\\\R\\\\E\\"),
    ("no delimiter", "no delimiter"),
])
def test_each_delimiter_is_sent_as_its_escape_and_read_back(text: str, sent: str) -> None:
    assert PIPE_HAT.escape_text(text) == sent
    assert PIPE_HAT.unescape(sent) == text


def test_escapes_use_the_messages_own_escape_character() -> None:
    assert HASH_BANG.escape_text("50% of #1 ! @home $5") == "50%E% of %F%1 %S% %R%home %T%5"
    assert HASH_BANG.unescape("50%E% of %F%1 %S% %R%home %T%5") == "50% of #1 ! @home $5"
    # A backslash is ordinary text when the escape character is another.
    assert HASH_BANG.unescape(r"C:\LAB") == r"C:\LAB"


def test_a_line_break_in_text_is_sent_and_read_as_the_br_escape() -> None:
    assert PIPE_HAT.unescape(r"line one\.br\line two") == "line one\nline two"
    assert PIPE_HAT.escape_text("line one\nline two") == r"line one\.br\line two"
    assert HASH_BANG.escape_text("line one\nline two") == "line one%.br%line two"


@pytest.mark.parametrize("broken", ["one\rtwo", "one\r\ntwo", "one\ntwo"])
def test_a_carriage_return_never_reaches_the_wire_inside_a_value(broken: str) -> None:
    # A raw CR or LF inside a value would end the segment, so each kind of line break is one `.br`.
    assert PIPE_HAT.escape_text(broken) == r"one\.br\two"


@pytest.mark.parametrize("sent, read", [
    ("\\H\\bold\\N\\ text", "bold text"),  # highlighting is a mark on the text, not text
    ("one\\.br\\two", "one\ntwo"),
    ("one\\.sp\\two", "one\ntwo"),
    ("one\\.sp 3\\two", "one\ntwo"),  # one line break: how many lines to skip is not kept
    ("one\\.sp+2\\two", "one\ntwo"),
    ("\\.ce\\Title", "\nTitle"),
    ("\\.in+4\\x\\.ti-2\\y\\.sk 3\\z\\.fi\\\\.nf\\", "xyz"),
    ("caf\\XC3A9\\", "café"),
    ("a\\X0D\\b\\X0A\\c\\X0D0A\\d", "a\nb\nc\nd"),  # a carriage return or line feed in hex is a line break
    ("\\X7C\\", "|"),
])
def test_formatted_text_is_read_as_plain_text_by_one_rule(sent: str, read: str) -> None:
    assert PIPE_HAT.unescape(sent) == read


@pytest.mark.parametrize("sent, named", [
    ("caf\\XE9\\", "the escape \\XE9\\ gives bytes that are not UTF-8"),
    ("\\XE\\", "the escape \\XE\\ has no reading here"),
    ("\\XZZ\\", "the escape \\XZZ\\ has no reading here"),
    ("\\C2842\\", "the escape \\C2842\\ has no reading here"),
    ("\\M242421\\", "the escape \\M242421\\ has no reading here"),
    ("\\Zxx\\", "the escape \\Zxx\\ has no reading here"),
    ("\\.xx\\", "the escape \\.xx\\ has no reading here"),
    ("\\\\", "the escape \\\\ has no reading here"),
    ("open \\F", "opened and never closed"),
])
def test_an_escape_with_no_reading_is_refused_by_name(sent: str, named: str) -> None:
    with pytest.raises(Hl7SyntaxError, match=re.escape(named)):
        PIPE_HAT.unescape(sent)


def test_a_field_splits_into_repetitions_components_and_subcomponents_before_it_is_unescaped() -> None:
    raw = r"0601995158^^^SYNLAB&2.16.840.1&ISO^PI~M\S\1^^^FH^PT"
    first, second = PIPE_HAT.repetitions(raw)
    assert PIPE_HAT.part(first, 1) == "0601995158"
    assert PIPE_HAT.part(first, 4) == "SYNLAB"
    assert PIPE_HAT.part(first, 4, sub=2) == "2.16.840.1"
    assert PIPE_HAT.part(second, 1) == "M^1"  # an escaped ^ is text, never a component break
    assert PIPE_HAT.part(second, 9) == ""
    assert PIPE_HAT.repetitions("") == []


def test_compose_escapes_each_component_and_joins_subcomponents() -> None:
    assert PIPE_HAT.compose("98750603", "ALT & AST", "L") == r"98750603^ALT \T\ AST^L"
    assert PIPE_HAT.compose("ID", "", "", ("SYNLAB", "2.16.840.1", "ISO")) == "ID^^^SYNLAB&2.16.840.1&ISO"


def test_msh_declares_the_encoding() -> None:
    assert encoding_of("MSH|^~\\&|LAB") == PIPE_HAT
    assert encoding_of("MSH#!@%$#LAB") == HASH_BANG


@pytest.mark.parametrize("text, named", [
    ("\x0bMSH|^~\\&|LAB", "MLLP start byte"),
    ("\N{ZERO WIDTH NO-BREAK SPACE}MSH|^~\\&|LAB", "byte order mark"),
    ("FHS|^~\\&|LAB", "batch header FHS"),
    ("BHS|^~\\&|LAB", "batch header BHS"),
    ("PID|1||X", "starts with MSH"),
    ("MSH|^~\\|LAB|FAC", "four encoding characters"),
    ("MSH|^^\\&|LAB|FAC", "five different characters"),
    ("MSH|^~a&|LAB|FAC", "not letters, digits or spaces"),
])
def test_an_envelope_the_reader_cannot_split_is_refused_by_name(text: str, named: str) -> None:
    with pytest.raises(Hl7SyntaxError, match=named):
        encoding_of(text)


@pytest.mark.parametrize("end", ["\r", "\n", "\r\n"])
def test_segments_end_in_cr_lf_or_crlf_and_blank_lines_are_skipped(end: str) -> None:
    text = f"MSH|^~\\&|LAB{end}PID|1||X{end}{end}OBX|1|NM{end}OBX|2|ST"
    found = segments(text, PIPE_HAT)
    assert [(s.name, s.sequence) for s in found] == [("MSH", 1), ("PID", 1), ("OBX", 1), ("OBX", 2)]
    assert found[0].raw(1) == "|" and found[0].raw(2) == "^~\\&" and found[0].raw(3) == "LAB"
    assert found[3].raw(2) == "ST" and found[3].raw(5) == ""


@pytest.mark.parametrize("line, named", [
    ("obx|1", "segment 2 is not a segment: 'obx|1'"),
    ("OBXX|1|NM", "segment 2 is not a segment: 'OBXX|1|NM'"),  # a fourth character that is not the field separator
    ("OB|1", "segment 2 is not a segment: 'OB|1'"),
    ("1BX|1", "segment 2 is not a segment: '1BX|1'"),
    ("\x1c", "the message still has its MLLP end bytes"),
])
def test_a_line_that_is_not_a_segment_is_refused(line: str, named: str) -> None:
    with pytest.raises(Hl7SyntaxError, match=re.escape(named)):
        segments(f"MSH|^~\\&|LAB\r{line}", PIPE_HAT)


def test_a_segment_name_alone_on_its_line_is_a_segment_with_no_fields() -> None:
    assert [(s.name, s.fields) for s in segments("MSH|^~\\&|LAB\rOBX", PIPE_HAT)][1] == ("OBX", ("OBX",))


CENTRAL_DAYLIGHT, MOUNTAIN_DAYLIGHT = timezone(timedelta(hours=-5)), timezone(timedelta(hours=-6))


@pytest.mark.parametrize("text, read", [
    ("20260810140500+0000", datetime(2026, 8, 10, 14, 5, tzinfo=timezone.utc)),
    ("20260810190500-0600", datetime(2026, 8, 10, 19, 5, tzinfo=MOUNTAIN_DAYLIGHT)),
    ("202608101905-0500", datetime(2026, 8, 10, 19, 5, tzinfo=CENTRAL_DAYLIGHT)),
    ("20260810190530.1234-0500", datetime(2026, 8, 10, 19, 5, 30, tzinfo=CENTRAL_DAYLIGHT)),
    ("20260811033500+0530", datetime(2026, 8, 11, 3, 35, tzinfo=timezone(timedelta(hours=5, minutes=30)))),
])
def test_a_dtm_with_an_offset_is_read_as_that_moment_and_keeps_the_offset_it_was_written_in(text: str, read: datetime) -> None:
    found = parse_dtm(text)
    assert (found, found.utcoffset(), found.replace(tzinfo=None)) == (read, read.utcoffset(), read.replace(tzinfo=None))


@pytest.mark.parametrize("text, read", [
    ("202608101905", datetime(2026, 8, 10, 19, 5)),
    ("20260810190530", datetime(2026, 8, 10, 19, 5, 30)),
    ("20260810190530.5", datetime(2026, 8, 10, 19, 5, 30)),
])
def test_a_dtm_without_an_offset_is_local_time_left_for_whoever_knows_the_senders_zone(text: str, read: datetime) -> None:
    found = parse_dtm(text)
    assert found == read and found.tzinfo is None


@pytest.mark.parametrize("text", [
    "20260810", "2026081019", "2026", "", "20260810190500Z", "20260810190500.+0000", "20260810190500.12345", "20260810190500+060", "2026-08-10T19:05",
    "202608101405.5",  # a fraction of a second with no seconds before it
    "\u0662\u0660\u0662\u0666\u0660\u0668\u0661\u0660\u0661\u0664\u0660\u0665\u0660\u0660+\u0660\u0660\u0660\u0660",  # 20260810140500+0000 in Arabic-Indic digits
])
def test_a_time_with_no_minute_or_in_another_shape_or_script_is_refused(text: str) -> None:
    with pytest.raises(Hl7SyntaxError, match="is not a time to the minute or finer"):
        parse_dtm(text)


@pytest.mark.parametrize("beyond", [
    "20260230140500+0000", "202613011405", "202608102460", "00010101000000+1400", "99991231235959-1200", "00000101000000+0000",
])
def test_a_time_that_is_not_on_the_calendar_or_leaves_it_is_refused_and_raises_nothing_else(beyond: str) -> None:
    with pytest.raises(Hl7SyntaxError, match="not a calendar time"):
        parse_dtm(beyond)


@pytest.mark.parametrize("offset", ["+2400", "+0060", "+0599", "+2359", "-1900", "+1401", "-1401"])
def test_an_offset_no_zone_keeps_is_refused(offset: str) -> None:
    with pytest.raises(Hl7SyntaxError) as refused:
        parse_dtm(f"202608101405{offset}")
    assert str(refused.value) == f"'202608101405{offset}' carries the UTC offset {offset}, which no zone keeps"


@pytest.mark.parametrize("offset, minutes", [("+1400", 840), ("-1200", -720), ("+0545", 345), ("-0930", -570)])
def test_the_furthest_and_the_odd_offsets_zones_do_keep_are_read(offset: str, minutes: int) -> None:
    assert parse_dtm(f"202608101405{offset}").utcoffset() == timedelta(minutes=minutes)


@pytest.mark.parametrize("text, found", [
    ("17.5", None), ("NONE SEEN & more", None), ("caf\u00e9", None), ("a\N{ZERO WIDTH JOINER}b", None),  # a zero-width joiner is part of some scripts' words
    ("17\x00.5", "\x00"), ("a\nb", "\n"), ("a\x1cb", "\x1c"), ("a\x7fb", "\x7f"), ("a\u0085b", "\u0085"), ("a\u009fb", "\u009f"),
    ("a\N{RIGHT-TO-LEFT OVERRIDE}b", "\N{RIGHT-TO-LEFT OVERRIDE}"), ("a\N{LEFT-TO-RIGHT ISOLATE}b", "\N{LEFT-TO-RIGHT ISOLATE}"), ("a\N{RIGHT-TO-LEFT MARK}b", "\N{RIGHT-TO-LEFT MARK}"), ("a\N{LINE SEPARATOR}b", "\N{LINE SEPARATOR}"),
])
def test_the_first_control_or_text_reordering_character_of_a_text_is_found(text: str, found: str | None) -> None:
    assert unwanted_character(text) == found


def test_a_control_character_is_written_as_the_hex_escape_of_its_bytes_and_read_back() -> None:
    sent = DEFAULT_ENCODING.escape_text("A\x1cB\x00C\N{RIGHT-TO-LEFT OVERRIDE}D\x7fE\nF")
    assert sent == "A\\X1C\\B\\X00\\C\\XE280AE\\D\\X7F\\E\\.br\\F"
    assert DEFAULT_ENCODING.unescape(sent) == "A\x1cB\x00C\N{RIGHT-TO-LEFT OVERRIDE}D\x7fE\nF"


def test_a_time_is_written_in_utc_to_the_second() -> None:
    assert timestamp(datetime(2026, 8, 10, 19, 5, tzinfo=MOUNTAIN_DAYLIGHT)) == "20260811010500+0000"


DELIMITERS = "|^~\\&#!@%$"
ANY_TEXT = st.text(alphabet=st.characters(codec="utf-8", exclude_characters="\r\n") | st.sampled_from(DELIMITERS), max_size=40)
ENCODINGS = st.permutations(list("|^~\\&#!@%$")).map(lambda c: Encoding(*c[:5]))


@given(ENCODINGS, ANY_TEXT)
def test_any_text_survives_its_escape_under_any_encoding(encoding: Encoding, text: str) -> None:
    sent = encoding.escape_text(text)
    assert not set(sent) & {encoding.field, encoding.component, encoding.repetition, encoding.subcomponent}
    assert encoding.unescape(sent) == text


@given(ENCODINGS, st.lists(st.lists(ANY_TEXT, min_size=1, max_size=4), min_size=1, max_size=4))
def test_any_field_survives_composing_and_splitting(encoding: Encoding, repetitions: list[list[str]]) -> None:
    raw = encoding.repetition.join(encoding.compose(*components) for components in repetitions)
    assume(raw)  # an empty field holds no repetition at all, which test_a_field_splits_... pins
    split = encoding.repetitions(raw)
    assert [[encoding.part(rep, n) for n in range(1, len(components) + 1)] for rep, components in zip(split, repetitions, strict=True)] == repetitions
