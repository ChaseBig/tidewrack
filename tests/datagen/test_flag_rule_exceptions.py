"""An inferred flag rule with a few disagreeing sample rows (datagen/infer.py, ROWS_PER_EXCEPTION).

The rule "the flag is True exactly when the value lies outside its range" is kept while at most one
row in a hundred of the rows where the call is certain disagrees, and each disagreeing kind is named
as an exception. Generation follows the rule and gives a row an exception applies to the exception's
flag at the samples' share; the schema check accepts that row and no other disagreement, and refuses
the rule's flag where every sample row an exception applies to carries the exception's. Every count
below is typed by hand from the fixture rows.
"""

from __future__ import annotations

import math
from typing import Any, Optional

import pytest

from datagen import generate
from datagen.check import conforms
from datagen.generate import SchemaError, generate_documents
from datagen.infer import ROWS_PER_EXCEPTION, flag_rules, infer_schema
from datagen.shapes import side_of

ALT = {"biomarkerName": "ALT", "measurementUnits": "U/L", "questReferenceRange": "9 - 46"}
HCV = {"biomarkerName": "Hepatitis C RNA", "measurementUnits": None, "questReferenceRange": "NOT DETECTED"}
# The lab's own call on a "NEGATIVE" against "NOT DETECTED": not out of range, though the two words differ.
NEGATIVE_UNFLAGGED = {"value": {"shape": "word", "text": "NEGATIVE"}, "range": {"shape": "word", "text": "NOT DETECTED"}, "flag": False}


def _row(value: str, flag: bool, catalog: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """A bare value, range and flag against "9 - 46", or a result row of the catalog values given."""
    return {"value": value, "range": "9 - 46", "flag": flag} if catalog is None else {**catalog, "testResult": value, "testResultOutOfRange": flag}


def _agreeing(count: int) -> list[dict[str, Any]]:
    """`count` plain numbers against "9 - 46", each flagged as it lies: 10 to 59 in turn, so 37 of every 50 are in range."""
    return [_row(str(10 + n % 50), 10 + n % 50 > 46) for n in range(count)]


def test_the_threshold_is_one_disagreeing_row_in_a_hundred() -> None:
    assert ROWS_PER_EXCEPTION == 100


@pytest.mark.parametrize(
    ("agreeing", "disagreeing", "kept"),
    [(99, 1, True), (98, 1, False), (198, 2, True), (197, 3, False), (100, 0, True)],
    ids=["1 of 100 kept", "1 of 99 dropped", "2 of 200 kept", "3 of 200 dropped", "none of 100 kept"],
)
def test_a_rule_is_kept_up_to_one_disagreeing_row_in_a_hundred_certain_rows_and_dropped_past_it(agreeing: int, disagreeing: int, kept: bool) -> None:
    # Each disagreeing row is 30, inside "9 - 46", flagged out of range.
    rows = _agreeing(agreeing) + [_row("30", True)] * disagreeing
    rules = flag_rules(rows)
    assert [rule["rows"] for rule in rules] == ([agreeing] if kept else [])


def test_a_kept_rule_names_each_disagreeing_kind_with_its_flag_and_how_many_of_its_kind_disagree() -> None:
    # One number and two NEGATIVE answers disagree. Three disagreeing rows need 300 certain rows: 293 agreeing numbers,
    # the one disagreeing number, two NEGATIVE and four POSITIVE answers. 297 rows agree.
    words = [{"value": "NEGATIVE", "range": "NOT DETECTED", "flag": False}] * 2 + [{"value": "POSITIVE", "range": "NOT DETECTED", "flag": True}] * 4
    rows = _agreeing(293) + [_row("30", True)] + words
    (rule,) = flag_rules(rows)
    assert rule["rows"] == 297
    # A number is named by its shape, as a sample's number may be a member's own value, and by its side of the range; "9 - 46"
    # by its text. Inside "9 - 46" lie 37 of every 50 agreeing numbers (10 to 46): 5 x 37 for the first 250 and 37 of the
    # last 43, and the disagreeing 30: 223. "NEGATIVE" and "NOT DETECTED" are repeated words, named by their text, with no side.
    assert rule["exceptions"] == [
        {"value": {"shape": "number"}, "range": {"shape": "interval", "text": "9 - 46"}, "side": "inside", "flag": True, "rows": 1, "of": 223},
        {**NEGATIVE_UNFLAGGED, "rows": 2, "of": 2},
    ]


@pytest.mark.parametrize(
    ("value", "range_text", "side"),
    [("5", "10 - 20", "below"), ("<5", "10 - 20", "below"), ("15", "10 - 20", "inside"), ("<=20", "10 - 20", None), (">900", "10 - 20", "above"),
     ("20.5", "<= 20", "above"), ("NEGATIVE", "NOT DETECTED", None), ("<15", "10 - 20", None),
     ("<10", "10 - 20", "below"), (">20", "10 - 20", "above")],
)
def test_the_side_of_a_range_a_value_lies_on(value: str, range_text: str, side: Optional[str]) -> None:
    assert side_of(value, range_text) == side


def test_an_exception_seen_below_a_range_exempts_no_value_above_it() -> None:
    # 150 agreeing numbers against "10 - 20" and one "<5" flagged in range: the exception is a censored value below the range.
    rows = [_row(str(10 + n % 20), 10 + n % 20 > 20) for n in range(150)] + [_row("<5", False)]
    for row in rows:
        row["range"] = "10 - 20"
    node = _result_node(infer_schema([rows]))
    (rule,) = node["out_of_range"]
    assert rule["exceptions"] == [{"value": {"shape": "censored"}, "range": {"shape": "interval", "text": "10 - 20"}, "side": "below", "flag": False, "rows": 1, "of": 1}]
    assert conforms({"value": "<3", "range": "10 - 20", "flag": False}, node) == []
    assert conforms({"value": ">900", "range": "10 - 20", "flag": False}, node) == ["$: flag is False while value is outside range"]


def _samples(negatives: int) -> list[list[dict[str, Any]]]:
    """Four members, each with 50 ALT results from 10 to 59 and three hepatitis C RNA answers; `negatives` unflagged NEGATIVE
    answers go one each to the first members. 4 x 53 = 212 certain rows, plus the NEGATIVE ones."""
    members = []
    for member in range(4):
        alt = [_row(str(10 + n), 10 + n > 46, ALT) for n in range(50)]
        hcv = [_row("NOT DETECTED", False, HCV), _row("NOT DETECTED", False, HCV), _row("POSITIVE", True, HCV)]
        extra = [_row("NEGATIVE", False, HCV)] if member < negatives else []
        members.append(alt + hcv + extra)
    return members


def _result_node(schema: dict[str, Any]) -> dict[str, Any]:
    node: dict[str, Any] = schema["root"]["items"]
    return node


def test_a_disagreeing_plain_number_does_not_count_toward_the_plain_numbers_a_rule_needs() -> None:
    # 90 word answers agree, so one disagreeing row in 100 certain rows keeps the rule and only the 10 agreeing plain numbers
    # a rule needs decide. Nine agree and one disagrees: too few. Ten agree and one disagrees: kept, with 99 agreeing rows.
    words = [{"value": "NOT DETECTED", "range": "NOT DETECTED", "flag": False}] * 90
    assert flag_rules(_agreeing(9) + [_row("30", True)] + words) == []
    assert [rule["rows"] for rule in flag_rules(_agreeing(10) + [_row("30", True)] + words[:89])] == [99]


def test_the_catalogue_survives_two_disagreeing_rows_and_names_them() -> None:
    # 214 certain rows, 2 disagreeing: 200 <= 214, so the rule and the catalog that follows it are kept.
    node = _result_node(infer_schema(_samples(negatives=2)))
    (rule,) = node["out_of_range"]
    assert (rule["value"], rule["range"], rule["flag"], rule["rows"]) == ("testResult", "questReferenceRange", "testResultOutOfRange", 212)
    assert rule["exceptions"] == [{**NEGATIVE_UNFLAGGED, "rows": 2, "of": 2}]
    assert sorted(entry["values"]["biomarkerName"] for entry in node["catalog"]["entries"]) == ["ALT", "Hepatitis C RNA"]


def test_past_the_threshold_the_rule_and_its_catalogue_are_dropped() -> None:
    # The same samples with two unflagged NEGATIVE answers each for the first two members: 4 disagreeing of 216, and 400 > 216.
    samples = _samples(negatives=2)
    for member in samples[:2]:
        member.append(_row("NEGATIVE", False, HCV))
    node = _result_node(infer_schema(samples))
    assert "out_of_range" not in node and "catalog" not in node


def _generated_hcv_rows(documents: list[Any]) -> list[dict[str, Any]]:
    return [row for document in documents for row in document if row["biomarkerName"] == "Hepatitis C RNA" and row["testResult"] is not None]


def test_generation_follows_the_rule_and_gives_every_negative_the_exceptions_flag() -> None:
    schema = infer_schema(_samples(negatives=2))
    rows = _generated_hcv_rows(generate_documents(schema, 60, seed=3, hints={}))
    by_answer = {answer: {row["testResultOutOfRange"] for row in rows if row["testResult"] == answer} for answer in ("NEGATIVE", "NOT DETECTED", "POSITIVE")}
    # Both sample NEGATIVE rows are unflagged (2 of 2), so every generated one is; the other answers follow the rule.
    assert by_answer == {"NEGATIVE": {False}, "NOT DETECTED": {False}, "POSITIVE": {True}}


def test_generation_gives_a_row_of_an_exceptions_kind_its_flag_at_the_samples_share_of_that_kind() -> None:
    # One unflagged NEGATIVE and two flagged: the exception is 1 of 3.
    samples = _samples(negatives=1)
    for member in samples[1:3]:
        member.append(_row("NEGATIVE", True, HCV))
    schema = infer_schema(samples)
    assert _result_node(schema)["out_of_range"][0]["exceptions"] == [{**NEGATIVE_UNFLAGGED, "rows": 1, "of": 3}]
    flags = [row["testResultOutOfRange"] for row in _generated_hcv_rows(generate_documents(schema, 300, seed=5, hints={})) if row["testResult"] == "NEGATIVE"]
    # Of n generated NEGATIVE rows, the unflagged count has mean n/3 and standard error sqrt(n x 1/3 x 2/3): within four of it.
    n = len(flags)
    assert n >= 300
    assert abs(flags.count(False) - n / 3) <= 4 * math.sqrt(n * 2 / 9)


def test_the_schema_check_accepts_the_named_exception_and_no_other_disagreement() -> None:
    node = _result_node(infer_schema(_samples(negatives=2)))
    assert conforms({**HCV, "testResult": "NEGATIVE", "testResultOutOfRange": False}, node) == []
    assert conforms({**HCV, "testResult": "POSITIVE", "testResultOutOfRange": False}, node) == [
        "$: testResultOutOfRange is False while testResult is outside questReferenceRange"
    ]


def test_where_every_sample_row_of_a_kind_carries_the_exceptions_flag_the_rules_flag_is_refused_for_that_kind() -> None:
    # Both sample NEGATIVE rows are unflagged (2 of 2): the samples never show a NEGATIVE against NOT DETECTED flagged.
    node = _result_node(infer_schema(_samples(negatives=2)))
    assert conforms({**HCV, "testResult": "NEGATIVE", "testResultOutOfRange": True}, node) == [
        "$: testResultOutOfRange is True, where every sample row of this kind with testResult outside questReferenceRange has False"
    ]


def test_where_the_samples_show_a_kind_with_both_flags_either_flag_is_accepted() -> None:
    # Two unflagged NEGATIVE rows and one flagged: the exception is 2 of 3, and 215 certain rows keep the rule (200 <= 215).
    samples = _samples(negatives=2)
    samples[2].append(_row("NEGATIVE", True, HCV))
    node = _result_node(infer_schema(samples))
    assert node["out_of_range"][0]["exceptions"] == [{**NEGATIVE_UNFLAGGED, "rows": 2, "of": 3}]
    assert [conforms({**HCV, "testResult": "NEGATIVE", "testResultOutOfRange": flag}, node) for flag in (False, True)] == [[], []]


def test_a_schema_whose_exception_names_a_side_that_is_none_of_the_three_is_refused() -> None:
    schema = infer_schema(_samples(negatives=2))
    _result_node(schema)["out_of_range"][0]["exceptions"][0]["side"] = "beside"
    with pytest.raises(SchemaError, match=r"must each name a value and a range kind, a side of \('below', 'inside', 'above'\) or none"):
        generate_documents(schema, 1, seed=1, hints={})


def test_a_schema_with_no_exception_generates_the_same_documents_with_the_exception_step_removed(monkeypatch: pytest.MonkeyPatch) -> None:
    # So the step makes no random draw for a row no exception fits, and output generated before exceptions existed stands.
    schema = infer_schema(_samples(negatives=0))
    assert "exceptions" not in _result_node(schema)["out_of_range"][0]
    with_step = generate_documents(schema, 5, seed=9, hints={})
    monkeypatch.setattr(generate, "_as_exception", lambda row, rule, rng: None)
    assert generate_documents(schema, 5, seed=9, hints={}) == with_step


def test_an_exception_whose_range_is_named_by_its_shape_counts_every_sample_row_it_fits() -> None:
    # 150 numbers against "9 - 46", 39 of them above it and flagged, and one "9" flagged in range against "3 - 7", a range seen
    # once: the exception names that range by its shape alone, so it fits the 39 rows above "9 - 46" as well (1 of 40).
    rows = _agreeing(150) + [{"value": "9", "range": "3 - 7", "flag": False}]
    node = _result_node(infer_schema([rows]))
    assert node["out_of_range"][0]["exceptions"] == [
        {"value": {"shape": "number"}, "range": {"shape": "interval"}, "side": "above", "flag": False, "rows": 1, "of": 40}
    ]
    assert [problem for row in rows for problem in conforms(row, node)] == []


def test_an_exception_named_by_shape_counts_the_disagreeing_rows_of_a_narrower_kind_it_also_fits() -> None:
    # 250 numbers against "9 - 46", 65 of them above it and flagged (13 of every 50: 47 to 59), one "50" above it unflagged,
    # and one "9" above the unique range "3 - 7" unflagged. The exception named by shape alone comes first and is the one
    # applied, and it fits both unflagged rows and all 67 above a range: 2 of 67. The narrower one fits the 66 above "9 - 46".
    rows = _agreeing(250) + [_row("50", False), {"value": "9", "range": "3 - 7", "flag": False}]
    (rule,) = flag_rules(rows)
    above = {"value": {"shape": "number"}, "side": "above", "flag": False}
    assert rule["exceptions"] == [
        {**above, "range": {"shape": "interval"}, "rows": 2, "of": 67},
        {**above, "range": {"shape": "interval", "text": "9 - 46"}, "rows": 1, "of": 66},
    ]


def test_an_exception_counts_only_the_rows_whose_rule_call_is_not_its_flag() -> None:
    # Three answers seen once each, against three ranges seen once each: an exception names them by shape alone. "NEGATIVE"
    # against "NOT DETECTED" is unflagged though the words differ. "POSITIVE" against "NEGATIVE" is flagged, as the rule says.
    # "NONREACTIVE" against "NONREACTIVE" is unflagged, as the rule says, and an unflagged exception never applies to a row the
    # rule already leaves unflagged: 1 of 2, not 2 of 3.
    answers = [("NEGATIVE", "NOT DETECTED", False), ("POSITIVE", "NEGATIVE", True), ("NONREACTIVE", "NONREACTIVE", False)]
    rows = _agreeing(100) + [{"value": value, "range": range_text, "flag": flag} for value, range_text, flag in answers]
    (rule,) = flag_rules(rows)
    assert rule["exceptions"] == [{"value": {"shape": "word"}, "range": {"shape": "word"}, "flag": False, "rows": 1, "of": 2}]


def test_an_exception_counts_no_sample_row_on_another_side_of_a_range() -> None:
    # 250 numbers against "9 - 46", 65 of them above it and flagged, "5" and "8" below it and flagged, and one "9" above the
    # unique range "3 - 7" unflagged. The exception is seen above a range, so it never applies to the two rows below
    # "9 - 46": 1 of 66, not 1 of 68.
    rows = _agreeing(250) + [_row("5", True), _row("8", True), {"value": "9", "range": "3 - 7", "flag": False}]
    (rule,) = flag_rules(rows)
    assert rule["exceptions"] == [{"value": {"shape": "number"}, "range": {"shape": "interval"}, "side": "above", "flag": False, "rows": 1, "of": 66}]


def test_where_every_sample_row_below_a_range_is_unflagged_the_refusal_names_the_side_below() -> None:
    # 250 ALT results against "9 - 46", 65 of them above it and flagged, and one "5" below it unflagged: the exception is seen
    # below the range (1 of 1). A "7" flagged follows the rule and is refused; the samples flag every row above the range, so
    # the refusal names the side the exception was counted on, not every side outside the range.
    rows = [_row(str(10 + n % 50), 10 + n % 50 > 46, ALT) for n in range(250)] + [_row("5", False, ALT)]
    node = _result_node(infer_schema([rows]))
    assert conforms(_row("7", True, ALT), node) == [
        "$: testResultOutOfRange is True, where every sample row of this kind with testResult below questReferenceRange has False"
    ]


def test_where_every_sample_word_matching_its_range_is_flagged_the_refusal_names_the_side_inside() -> None:
    # 100 numbers against "9 - 46" and one "NONREACTIVE" against "NONREACTIVE" flagged: words seen once are named by shape, with
    # no side, so the exception covers every word that matches its range (1 of 1). An unflagged match follows the rule and is
    # refused, and the refusal names the side the rule's call puts it on.
    rows = _agreeing(100) + [{"value": "NONREACTIVE", "range": "NONREACTIVE", "flag": True}]
    node = _result_node(infer_schema([rows]))
    assert conforms({"value": "REACTIVE", "range": "REACTIVE", "flag": False}, node) == [
        "$: flag is False, where every sample row of this kind with value inside range has True"
    ]
