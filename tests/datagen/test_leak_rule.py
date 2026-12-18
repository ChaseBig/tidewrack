"""The leak rule in datagen/check.py, on hand-written samples and on a changed copy of the seeded members."""

from __future__ import annotations

import copy
import json
from collections import Counter
from pathlib import Path
from typing import Any, Optional

import pytest

from datagen.__main__ import main as cli
from datagen.check import (
    Leak,
    SampleRow,
    Unprotected,
    date_forms,
    declared_values,
    describe,
    find_leaks,
    member_specific,
    normalize,
    protect,
    serial_day,
    whole_number_forms,
)
from datagen.generate import generate_documents
from datagen.infer import infer_schema
from tests.datagen.support import copied

# Two members. Units and the lab name repeat under ordinary keys; codes, notes and personal fields do not.
SAMPLES = [
    {"code": "ABCD-1234", "unit": "mg/dL", "lab": "quest", "fname": "Realname", "streetAddress": "100 Example   Way", "short": "XYZ", "count": 12345, "small": 12, "flag": True},
    {"code": "WXYZ-9876", "unit": "mg/dL", "lab": "quest", "fname": "Othername", "streetAddress": "100 Example Way", "short": "QRS", "count": 777, "small": 13, "flag": False},
]


@pytest.mark.parametrize(
    ("text", "normalized"),
    [
        ("  100 Example\t  Way \n", "100exampleway"),
        ("MG/DL", "mgdl"),
        ("ＣＡＳＥＹ", "casey"),
        ("test\N{ZERO WIDTH SPACE}well", "testwell"),
        ("07/08/2026", "20260708"),
        ("7/8/2026", "20260708"),
        ("27.50", "275"),
        ("4.00", "4"),
        ("42071323.0", "42071323"),
        ("1.05", "105"),
        ("42,071,323", "42071323"),
        ("SYN-4207-1323", "syn42071323"),
        ("2026-07-15T23:50:00Z", "20260715t235000z"),
        ("2026-07-16T01:50:00+02:00", "20260715t235000z"),
        ("2026-07-15 18:50-0500", "20260715t235000z"),
        ("2026-07-15T23:50:00.000Z", "20260715t235000z"),
        ("2026-07-15T23:50:00", "20260715t235000"),
        ("Jul 15, 2026 6:50 PM", "20260715650pm"),
        ("July 15 2026", "20260715"),
        ("15 July 2026", "20260715"),
        ("15-Jul-2026", "20260715"),
        ("2026-13-01T00:00:00Z", "20261301t000000z"),
    ],
)
def test_normalize_keeps_letters_and_digits_after_nfkc_case_zones_dates_and_decimals(text: str, normalized: str) -> None:
    assert normalize(text) == normalized


@pytest.mark.parametrize(
    ("text", "forms"),
    [
        ("2026-07-15T23:50:00Z", ["20260715", "20261507", "1784159400"]),
        ("2026-07-16T01:50:00+02:00", ["20260715", "20261507", "1784159400"]),
        ("2026-07-08", ["20260708", "20260807"]),
        ("2026-07-15T23:50:00", ["20260715", "20261507"]),
        ("2026-01-05", ["20260105", "20260501"]),
        ("not a date", []),
    ],
)
def test_date_forms_are_the_day_the_day_first_digits_and_the_unix_seconds(text: str, forms: list[str]) -> None:
    assert date_forms(text) == forms


@pytest.mark.parametrize(
    ("text", "forms"),
    [
        ("2026-07-15T23:50:00Z", ["46218", "2026196"]),
        ("2026-07-16T01:50:00+02:00", ["46218", "2026196"]),
        ("2026-01-05", ["46027", "2026005"]),
        ("not a date", []),
    ],
)
def test_whole_number_forms_are_the_serial_day_and_the_year_and_day_of_the_year(text: str, forms: list[str]) -> None:
    assert whole_number_forms(text) == forms


@pytest.mark.parametrize(("text", "day"), [("2026-07-15T23:50:00Z", "46218"), ("2026-07-16T01:50:00+02:00", "46218"), ("1900-01-01", "2"), ("not a date", None)])
def test_the_serial_day_counts_days_from_the_end_of_1899(text: str, day: Optional[str]) -> None:
    assert serial_day(text) == day


def test_a_serial_day_is_found_as_a_whole_word_only() -> None:
    samples = [{"visitDate": "2026-07-15T23:50:00Z"}]
    assert copied(samples, [{"n": 46218}]) == ["2026-07-15T23:50:00Z"]
    assert copied(samples, [{"note": "day 46,218 of the sheet"}]) == ["2026-07-15T23:50:00Z"]
    # Inside a drawn id: "8e5c-4621-8f52" holds 46218 across its dash.
    assert copied(samples, [{"id": "8e5c-4621-8f52"}, {"id": "fad46218"}, {"n": 462180}]) == []


def test_a_personal_identifier_one_character_off_is_reported() -> None:
    samples = [{"patientIdentifier": "SYN42071323", "phoneNumber": "555-0100"}]
    changed, added, dropped = {"x": "SYN42071324"}, {"x": "SYN4207X1323"}, {"x": "SYN-4207132"}
    for planted in (changed, added, dropped):
        assert find_leaks(samples, [planted]) == [Leak(("SYN42071323",), ("patientIdentifier",), 0, "$.x", near=True)]
    assert find_leaks(samples, [{"x": "call 555-0101"}]) == [Leak(("555-0100",), ("phoneNumber",), 0, "$.x", near=True)]


def test_a_sample_value_or_a_copy_holding_it_whole_is_not_reported_again_as_one_character_off() -> None:
    samples = [{"patientIdentifier": "SYN42071323"}, {"patientIdentifier": "SYN42071324"}]
    assert copied(samples, [{"x": "SYN42071324"}]) == ["SYN42071324"]
    assert [(leak.values, leak.near) for leak in find_leaks(samples, [{"x": "SYN420713235"}])] == [(("SYN42071323",), False)]


def test_only_personal_identifiers_of_seven_characters_or_more_are_found_one_character_off() -> None:
    samples = [{"patientIdentifier": "SYN42071323", "zip": "68508", "code": "ABC1234567", "lname": "Testwell"}, {"code": "XYZ7654321"}]
    # Two characters off; inside a longer word; a zip of 5 digits; a code under an ordinary key; a name with no digit.
    for planted in ("SYN42071334", "refSYN42071324x", "68509", "ABC1234568", "Testwel1"):
        assert find_leaks(samples, [{"x": planted}]) == []


def test_a_value_under_an_ordinary_key_is_found() -> None:
    assert copied(SAMPLES, [{"anything": "ABCD-1234"}]) == ["ABCD-1234"]


def test_a_personal_value_is_found_under_any_key() -> None:
    assert copied(SAMPLES, [{"notes": "Realname"}]) == ["Realname"]


def test_case_and_surrounding_whitespace_do_not_hide_a_copy() -> None:
    assert copied(SAMPLES, [{"x": "   abcd-1234  "}]) == ["ABCD-1234"]
    assert copied(SAMPLES, [{"x": "REALNAME"}]) == ["Realname"]


def test_a_value_inside_a_longer_string_is_found() -> None:
    assert copied(SAMPLES, [{"x": "please call ABCD-1234 today"}]) == ["ABCD-1234"]
    assert copied(SAMPLES, [{"x": "prefixABCD-1234suffix"}]) == ["ABCD-1234"]


def test_whitespace_and_punctuation_inside_a_value_do_not_hide_a_copy() -> None:
    # The first sample wrote "100 Example   Way"; the copies change spacing, case and punctuation.
    assert copied(SAMPLES, [{"x": "lives at 100 EXAMPLE WAY"}]) == ["100 Example   Way"]
    assert copied(SAMPLES, [{"x": "ABCD 1234"}]) == ["ABCD-1234"]
    assert copied(SAMPLES, [{"x": "a.b.c.d.1.2.3.4"}]) == ["ABCD-1234"]


def test_a_personal_value_shared_by_two_samples_stays_protected() -> None:
    # One street address for a household: in both samples, under a personal-looking key.
    assert copied(SAMPLES, [{"x": "100 Example Way"}]) == ["100 Example   Way"]


def test_values_in_two_samples_under_ordinary_keys_are_shared() -> None:
    assert copied(SAMPLES, [{"u": "mg/dL", "l": "QUEST", "both": "mg/dL from quest"}]) == []


def test_four_characters_are_protected_and_three_are_not() -> None:
    samples = [{"code": "ABCD"}, {"code": "XYZ"}]
    assert copied(samples, [{"x": "abcd"}]) == ["ABCD"]
    assert copied(samples, [{"x": "XYZ"}]) == []
    assert copied(SAMPLES, [{"x": "WXYZ"}]) == []  # only part of the code "WXYZ-9876", never a sample value on its own


def test_generated_numbers_are_checked_and_booleans_are_not() -> None:
    samples = [{"patientId": "SYN42071323", "zip": "68508"}]
    assert copied(samples, [{"y": 42071323}]) == ["SYN42071323"]
    assert copied(samples, [{"y": 42071323.0}]) == ["SYN42071323"]
    assert copied(samples, [{"y": 68508}]) == ["68508"]
    assert copied(samples, [{"y": True, "z": False}]) == []


def test_a_number_under_an_ordinary_key_is_protected_only_with_its_row() -> None:
    # 12345 and 13 are numbers under keys that do not look personal: a generator drawing
    # numbers writes them by chance, so alone they are not reported.
    assert copied(SAMPLES, [{"y": 12345}, {"count": 12345, "small": 13}]) == []
    assert find_leaks(SAMPLES, [{"count": 12345, "code": "ZZZZ-0000", "small": 12, "short": "XYZ"}]) == [
        Leak(("XYZ", "12345", "12"), ("short", "count", "small"), 0, "$", row=True)
    ]


def test_a_declared_value_is_not_reported() -> None:
    assert copied(SAMPLES, [{"x": "ABCD-1234"}], declared=["abcd-1234"]) == []


def test_a_personal_value_is_reported_alone_and_not_inside_a_copy_of_a_shared_value() -> None:
    samples = [{"fname": "Synthetic", "site": "Synthetic Lab Partner"}, {"fname": "Other", "site": "Synthetic Lab Partner"}]
    assert copied(samples, [{"x": "Synthetic"}]) == ["Synthetic"]
    assert copied(samples, [{"x": "sent to Synthetic Lab Partner"}]) == []
    assert copied(samples, [{"x": "Synthetic Lab Partner, Synthetic"}]) == ["Synthetic"]
    assert copied(samples, [{"x": "Other"}]) == ["Other"]


def test_a_value_inside_a_copy_of_a_declared_value_is_not_reported() -> None:
    samples = [{"fname": "Synthetic"}]
    assert copied(samples, [{"x": "synthetic-lab-partner"}], declared=["synthetic-lab-partner"]) == []
    assert copied(samples, [{"x": "synthetic-lab"}], declared=["synthetic-lab-partner"]) == ["Synthetic"]


def test_a_catalog_name_is_shared_and_a_person_name_stays_protected() -> None:
    samples = [{"patient": {"name": "Jo Real"}, "packages": [{"code": "P-77", "name": "Annual Panel"}]}] * 2
    assert copied(samples, [{"x": "Annual Panel"}]) == []
    assert copied(samples, [{"x": "Jo Real"}]) == ["Jo Real"]
    # The package's code and name appear together in both samples, so neither is member-specific.
    assert member_specific(samples, set()) == [SampleRow("$", {}), SampleRow("$.patient", {"joreal": ("Jo Real", "name")}), SampleRow("$.packages[0]", {})] * 2


def test_a_date_is_protected_however_many_samples_share_it_and_so_is_its_day() -> None:
    samples = [{"reviewedAt": "2026-08-30T15:00:00Z"}, {"reviewedAt": "2026-08-30T15:00:00Z"}]
    assert copied(samples, [{"x": "2026-08-30T15:00:00Z"}]) == ["2026-08-30T15:00:00Z"]
    assert copied(samples, [{"x": "reviewed 08/30/2026"}]) == ["2026-08-30T15:00:00Z"]
    assert copied(samples, [{"x": "20260830150000"}]) == ["2026-08-30T15:00:00Z"]
    assert copied(samples, [{"x": "2026-08-31"}]) == []


@pytest.mark.parametrize(
    "rewritten",
    [
        "2026-07-16T01:50:00+02:00",
        "2026-07-15T18:50:00-05:00",
        1784159400,
        "1784159400",
        1784159400000,
        "15/07/2026",
        "Jul 15, 2026 6:50 PM CDT",
        "15 July 2026",
    ],
)
def test_a_time_rewritten_in_another_zone_or_form_is_reported_as_that_time(rewritten: Any) -> None:
    samples = [{"visitDate": "2026-07-15T23:50:00Z", "createdAt": "2026-07-16T05:00:00Z"}]
    found = find_leaks(samples, [{"x": rewritten}])
    assert [(leak.values, leak.sample_fields) for leak in found] == [(("2026-07-15T23:50:00Z",), ("visitDate",))]


def test_a_day_is_reported_with_every_field_whose_dates_fall_on_it() -> None:
    samples = [{"visitDate": "2026-07-15T23:50:00Z"}, {"createdAt": "2026-07-15T08:00:00Z"}]
    assert [leak.sample_fields for leak in find_leaks(samples, [{"x": "2026-07-15"}])] == [("createdAt", "visitDate")]


def test_the_digits_of_a_prefixed_id_are_protected_when_seven_or_more() -> None:
    samples = [{"memberCode": "SYN-4207132"}, {"memberCode": "ABC-464608"}]
    assert copied(samples, [{"x": "4207132"}]) == ["SYN-4207132"]
    assert copied(samples, [{"x": "464608"}]) == []
    assert copied(samples, [{"x": "abc464608"}]) == ["ABC-464608"]


# One result each for two members. ALT, its code and its range are what every member with ALT
# shares; the id, the value 27.5 and the lot number are member 0's own. None of them is
# protected alone (under 4 characters, or a number), so only the row rule can find them.
ROWS = [
    [{"id": "r-1", "biomarker": "ALT", "code": "111", "range": "9 - 46", "value": "27.5", "lot": "4417"}],
    [{"id": "r-2", "biomarker": "ALT", "code": "111", "range": "9 - 46", "value": "31.9", "lot": "5129"}],
]
ROW_COPY = Leak(("r-1", "27.5", "4417"), ("id", "value", "lot"), 0, "$", row=True)


def test_a_row_is_found_by_its_member_specific_values_under_any_keys() -> None:
    assert find_leaks(ROWS, [{"id": "r-1", "value": "27.50", "lot": 4417, "biomarker": "Glucose"}]) == [ROW_COPY]
    assert find_leaks(ROWS, [{"a": "r-1", "b": "27.5", "c": "4417"}]) == [ROW_COPY]
    assert find_leaks(ROWS, [{"a": "r-1", "b": "27.5", "c": "4418"}]) == []


def test_a_row_written_as_json_inside_a_string_is_found() -> None:
    planted = {"note": json.dumps({"x": "r-1", "y": "27.5", "z": 4417})}
    assert find_leaks(ROWS, [planted]) == [Leak(("r-1", "27.5", "4417"), ("id", "value", "lot"), 0, "$.note(json)", row=True)]
    assert find_leaks(ROWS, [{"note": "{not json r-1 27.5 4417"}]) == []


def test_catalog_agreement_is_never_a_copy() -> None:
    assert find_leaks(ROWS, [{"biomarker": "ALT", "code": "111", "range": "9 - 46", "value": "27.5", "lot": "9999"}]) == []


def test_each_sample_row_and_each_generated_object_is_reported_once() -> None:
    row = {"name": "ALT", "value": "27.5", "range": "9 - 46"}
    samples = [{"a": dict(row), "b": dict(row)}]
    found = find_leaks(samples, [{"x": dict(row), "y": dict(row)}, {"z": dict(row)}])
    assert [(leak.document, leak.path, leak.row) for leak in found] == [(0, "$.x", True), (0, "$.y", True)]


def test_member_specific_values_leave_out_what_another_sample_shows_with_them() -> None:
    samples = [
        [{"id": "r-1", "biomarker": "ALT", "range": "9 - 46", "value": "27.5", "comment": "hemolyzed"}],
        [
            {"id": "r-2", "biomarker": "ALT", "range": "9 - 46", "value": "27.5", "comment": "lipemic"},
            {"id": "r-3", "biomarker": "Glucose", "range": "65 - 99", "value": "27.5", "comment": "fasting"},
        ],
    ]
    # ALT, its range and 27.5 appear together in both samples, so they are shared. Glucose at
    # 27.5 shares only the number with member 0's ALT, a single field, so it stays member 1's own.
    assert member_specific(samples, set()) == [
        SampleRow("$[0]", {"r1": ("r-1", "id"), "hemolyzed": ("hemolyzed", "comment")}),
        SampleRow("$[0]", {"r2": ("r-2", "id"), "lipemic": ("lipemic", "comment")}),
        SampleRow("$[1]", {"r3": ("r-3", "id"), "glucose": ("Glucose", "biomarker"), "6599": ("65 - 99", "range"), "275": ("27.5", "value"), "fasting": ("fasting", "comment")}),
    ]


def test_a_personal_value_is_member_specific_however_many_samples_share_it() -> None:
    samples = [[{"streetAddress": "100 Example Way", "unit": "mg/dL", "lab": "quest"}], [{"streetAddress": "100 Example Way", "unit": "mg/dL", "lab": "quest"}]]
    assert member_specific(samples, set()) == [
        SampleRow("$[0]", {"100exampleway": ("100 Example Way", "streetAddress")}),
        SampleRow("$[0]", {"100exampleway": ("100 Example Way", "streetAddress")}),
    ]


def test_protect_counts_what_it_leaves_unprotected_by_reason_and_field() -> None:
    protection = protect(SAMPLES, declared=["quest"])
    assert protection.not_alone == {
        Unprotected.DECLARED: Counter({"lab": 1}),
        Unprotected.SHORT: Counter({"short": 2, "small": 2, "count": 1}),
        Unprotected.ROW_ONLY: Counter({"count": 1}),
        Unprotected.SHARED: Counter({"unit": 1}),
    }
    assert set(protection.alone) == {"abcd1234", "wxyz9876", "realname", "othername", "100exampleway"}
    assert len(protection.objects) == 2 and len(protection.rows) == 2


def test_describe_names_the_place_and_the_sample_field_never_the_value() -> None:
    assert describe(Leak(("Realname",), ("fname",), 1, "$.note")) == "document 1 $.note holds a value from sample field fname"
    assert describe(ROW_COPY) == "document 0 $ holds a sample row (fields id, value, lot)"
    assert describe(Leak(("SYN42071323",), ("patientIdentifier",), 0, "$.x", near=True)) == "document 0 $.x holds a value one character off sample field patientIdentifier"


def test_find_leaks_names_the_sample_field_and_where_the_copy_is() -> None:
    found = find_leaks(SAMPLES, [{"a": 1}, {"visits": [{"notes": ["ok", "see REALNAME"]}], "id": "ABCD-1234"}])
    assert found == [
        Leak(values=("ABCD-1234",), sample_fields=("code",), document=1, path="$.id"),
        Leak(values=("Realname",), sample_fields=("fname",), document=1, path="$.visits[0].notes[1]"),
    ]


def test_declared_values_are_the_enums_and_words_of_the_schema_and_the_hints() -> None:
    schema = {"root": {"type": "object", "fields": {"s": {"type": "string", "enum": ["final", "pending"]}, "r": {"type": "string", "shapes": {"word": {"words": ["NEGATIVE"]}}}}}}
    hints = {"$.u": {"type": "string", "enum": ["mg/dL", None]}}
    assert declared_values(schema, hints) == {"final", "pending", "NEGATIVE", "mg/dL"}
    assert declared_values(schema) == {"final", "pending", "NEGATIVE"}


def test_a_short_digit_run_counts_only_where_no_digit_touches_it() -> None:
    samples = [{"zip": "68508"}, {"zip": "10001"}]
    assert copied(samples, [{"code": "92568508"}]) == []
    assert copied(samples, [{"code": "68508123"}]) == []
    assert copied(samples, [{"note": "zip 68508, ok"}]) == ["68508"]
    assert copied(samples, [{"note": "NE68508"}]) == ["68508"]


def test_seven_digits_or_more_match_inside_longer_digits() -> None:
    samples = [{"phoneNumber": "555-0100"}, {"phoneNumber": "4025550142"}]
    assert copied(samples, [{"x": "+15550100"}]) == ["555-0100"]
    assert copied(samples, [{"x": "+14025550142"}]) == ["4025550142"]


def test_a_separator_keeps_short_digits_apart() -> None:
    samples = [{"zip": "68508"}]
    assert copied(samples, [{"note": "+1 68508"}]) == ["68508"]
    assert copied(samples, [{"note": "68508-1234"}]) == ["68508"]
    assert copied(samples, [{"note": "168508"}]) == []


def test_a_short_digit_run_does_not_span_a_decimal_point() -> None:
    samples = [{"zip": "68508"}]
    assert copied(samples, [{"result": "685.08"}, {"result": "6.8508"}]) == []
    assert copied(samples, [{"result": "68508.5"}]) == []
    assert copied(samples, [{"note": "zip 68508."}]) == ["68508"]
    assert copied(samples, [{"note": "68-508"}]) == ["68508"]


def test_the_demo_seeds_of_the_member_generator_draw_no_sample_ids(seeded_samples: list[Any]) -> None:
    # The seeded members draw their ids from random.Random(11) to (15). Unsalted, datagen's
    # seeds 11 to 15 drew the same ids.
    schema = infer_schema(seeded_samples)
    for seed in (11, 12, 13, 14, 15):
        assert find_leaks(seeded_samples, generate_documents(schema, 5, seed), declared_values(schema)) == []


def test_a_result_value_one_member_alone_has_is_protected_only_with_its_row(seeded_samples: list[Any]) -> None:
    # Every seeded result value is in two or more samples. Give member 0's first result a value
    # no other member has: it is then member-specific, with that row's id and two dates.
    samples = copy.deepcopy(seeded_samples)
    row = samples[0][0]["visits"][0]["biomarkerResults"][0]
    shared_value, row["testResult"] = row["testResult"], "27.531"
    protection = protect(samples, declared_values(infer_schema(samples)))
    assert protection.leaks_in([{"note": "27.531"}]) == []
    found = protection.leaks_in([{"a": "27.531", "b": row["createdAt"], "c": row["id"]}])
    assert [(leak.values, leak.sample_fields, leak.row) for leak in found] == [
        ((row["createdAt"],), ("createdAt",), False),
        ((row["id"],), ("id",), False),
        ((row["id"], "27.531", row["createdAt"]), ("id", "testResult", "createdAt"), True),
    ]
    # The same plant with the value every member shares: the id and the date alone, no row.
    unchanged = protect(seeded_samples, declared_values(infer_schema(seeded_samples)))
    assert [leak.row for leak in unchanged.leaks_in([{"a": shared_value, "b": row["createdAt"], "c": row["id"]}])] == [False, False]


def test_the_command_line_check_names_where_a_copy_is_and_never_the_value(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    files = []
    for n, sample in enumerate(SAMPLES):
        path = tmp_path / f"s{n}.json"
        path.write_text(json.dumps(sample), encoding="utf-8")
        files.append(str(path))
    schema, out = tmp_path / "schema.json", tmp_path / "out.json"
    assert cli(["infer", *files, "--out", str(schema)]) == 0
    out.write_text(json.dumps([{"note": "ok"}, {"note": "see realname"}]), encoding="utf-8")
    capsys.readouterr()
    assert cli(["check", str(schema), str(out), "--samples", *files]) == 1
    printed = capsys.readouterr().out
    assert "copied: document 1 $.note holds a value from sample field fname\n" in printed
    assert printed.strip().endswith("1 copied sample value(s)")
    assert "realname" not in printed.lower()
