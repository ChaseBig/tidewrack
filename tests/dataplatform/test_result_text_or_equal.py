"""The data pipeline's result patterns read Quest's "OR =" in a result as the app and the answer key do.

Three readers judge the same result text: the app's (app/flagging.py), the answer key's (oracles/results.py) and the
data pipeline's, whose patterns live in dataplatform/result_text.py and run as RE2 inside DuckDB. "> OR = 400" is a
censored value that may be the bound itself, the same as ">=400". "<= OR = 5" says "or equal" twice; the app and the
answer key refuse it as garbled, and the pipeline reads no censored value in it.

A reading here is (side, reaches the bound) for a censored value, or None for text that is not one. The pipeline's
side is the CASE in silver_results (dataplatform/pipeline.py) restated over the same patterns: numeric first, then "<"
and ">" before CENSORED_TEXT. Its bound is BOUND_REACHED_TEXT after the sign, as silver's `reaches_bound` reads it.
These tests hold the patterns to the other two readers; tests/dataplatform/test_pipeline.py runs silver_results itself
on "OR =" results against their ranges.
"""

from __future__ import annotations

from collections import Counter
from itertools import product
from typing import Optional

import duckdb
import pytest

from app.flagging import HIGHEST, LOWEST, UnreadableText, read_result, under
from dataplatform.result_text import BOUND_REACHED_TEXT, CENSORED_TEXT, NUMBER_TEXT
from oracles.results import Censor, ResultParseError, parse_result

Reading = Optional[tuple[str, bool]]

_KEY_CENSORS: dict[Censor, Reading] = {
    Censor.NONE: None,
    Censor.BELOW: ("<", False),
    Censor.BELOW_OR_EQUAL: ("<", True),
    Censor.ABOVE: (">", False),
    Censor.ABOVE_OR_EQUAL: (">", True),
}


def pipeline_reads(texts: list[str]) -> list[Reading]:
    """Each text's side as silver_results reads its kind, and whether BOUND_REACHED_TEXT follows its sign."""
    rows = duckdb.connect().execute(
        f"""
        SELECT CASE WHEN regexp_full_match(t, '{NUMBER_TEXT}') THEN NULL
                    WHEN regexp_full_match(t, '<{CENSORED_TEXT}') THEN '<'
                    WHEN regexp_full_match(t, '>{CENSORED_TEXT}') THEN '>' END,
               regexp_matches(t, '^[<>]{BOUND_REACHED_TEXT}')
        FROM unnest(?::VARCHAR[]) WITH ORDINALITY AS u(t, n) ORDER BY n
        """,
        [texts],
    ).fetchall()
    return [None if side is None else (side, reached) for side, reached in rows]


def app_reads(text: str) -> Reading:
    try:
        span = read_result(text).span
    except UnreadableText:
        return None
    if span is None:
        return None
    if span.start == LOWEST:
        return ("<", span.end != under(span.end[1]))
    if span.end == HIGHEST:
        return (">", span.start == under(span.start[1]))
    return None


def key_reads(text: str) -> Reading:
    try:
        return _KEY_CENSORS[parse_result(text).censor]
    except ResultParseError:
        return None


@pytest.mark.parametrize(
    ("text", "reading"),
    [
        ("> OR = 400", (">", True)),
        ("<OR=0.5", ("<", True)),
        ("> or = 60", (">", True)),
        ("< Or = 5", ("<", True)),
        (">OR= 60", (">", True)),
        ("< OR = 20 NEG", ("<", True)),
        ("> OR = 400 H", (">", True)),
        ("<=5", ("<", True)),
        (">= 300", (">", True)),
        ("<5", ("<", False)),
        ("> 300", (">", False)),
        ("<1.0 NEG", ("<", False)),
        ("<= OR = 5", None),
        (">= OR = 400", None),
        ("<=OR=5", None),
        (">=or=400", None),
        ("> OR 400", None),
        ("OR = 5", None),
        ("400", None),
        ("NEGATIVE", None),
    ],
)
def test_the_pipeline_patterns_read_or_equal_as_a_reached_bound_and_no_censored_value_after_a_sign_with_its_own_equals(
    text: str, reading: Reading
) -> None:
    assert pipeline_reads([text]) == [reading]


# Every result sign, with and without a space after it, then nothing or "OR" in four spellings with "=" spaced four
# ways, then a number and a tail. Counted by hand per side: "<" with nothing after it gives 2 gaps x 4 numbers x 4 tails
# = 32 censored values that leave the bound out; "<" with the words gives 2 x 16 x 4 x 4 = 512 that take it in, and
# "<=" with nothing after it 32 more, so 544; "<=" with the words (512) and "=<" with anything (2 x 17 x 16 = 544) are
# not censored values. The same on ">", so 2 x (512 + 544) = 2112 texts are not censored values.
SIGNS = ["<", ">", "<=", ">=", "=<", "=>"]
WORDS = [""] + [f"{spelling}{before}={after}" for spelling in ["OR", "or", "Or", "oR"] for before in ["", " "] for after in ["", " "]]
NUMBERS = ["5", "0.5", "400", "12.25"]
TAILS = ["", " NEG", " H", " DETECTED"]
TEXTS = [f"{sign}{gap}{words}{number}{tail}" for sign, gap, words, number, tail in product(SIGNS, ["", " "], WORDS, NUMBERS, TAILS)]


def test_the_three_readers_agree_on_side_and_bound_for_every_sign_and_spelling() -> None:
    pipeline = pipeline_reads(TEXTS)
    readings = [(text, app_reads(text), key_reads(text), piped) for text, piped in zip(TEXTS, pipeline, strict=True)]
    assert [(text, app, key, piped) for text, app, key, piped in readings if not app == key == piped] == []
    assert len(TEXTS) == 3264
    assert Counter(pipeline) == {("<", True): 544, ("<", False): 32, (">", True): 544, (">", False): 32, None: 2112}
