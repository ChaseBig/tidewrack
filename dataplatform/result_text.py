"""What a lab's result text is, defined once for the pipeline's SQL, the profiles, the feed and its faults.

dataplatform/oracle.py reads a number its own way on purpose: it is the independent answer the
pipeline is checked against. tests/dataplatform/test_pipeline.py pins that the two readings agree
on every text the synthetic feed carries. A word is judged against its range the way the answer
key's classification (oracles/results.py) judges it, stated here in SQL, and the silver oracle
compares the two on every word the feed carries.
"""

from __future__ import annotations

import re

from dataplatform.sql import literal

# Digits only: `nan`, `1e5` and `17.5 H` are not numbers.
NUMBER_TEXT = r"[0-9]+(?:\.[0-9]+)?"
# What stands between `<` or `>` and the number when the result may be the bound itself: `=` (`<=5`) or Quest's words
# (`> OR = 400`, `<OR=0.5`, `> or = 60`), as app/flagging.py and oracles/results.py read them. Never both: `<= OR = 5`
# says "or equal" twice, and the other two readers refuse it as garbled, so it is no censored value here either.
BOUND_REACHED_TEXT = r"(?:=|\s*[Oo][Rr]\s*=)"
# A censored value after its `<` or `>`: the bound reached or not, a number, and at most the lab's one-word label, as in
# `<1.0 NEG`, `<=5` or `> OR = 400`.
CENSORED_TEXT = rf"{BOUND_REACHED_TEXT}?\s*{NUMBER_TEXT}(?: [A-Z]+)?"
NUMBER_PATTERN = re.compile(NUMBER_TEXT)
# The words a lab writes for "nothing was found", spelled as `_spelling_sql` spells them. Any two of them are one answer:
# `NEGATIVE` against a range of `NOT DETECTED` is the answer the range expects, and the lab flags it in range. Written
# here and not imported from oracles/results.py, so the pipeline and the answer key it is checked against each keep their
# own definition, and one mistake cannot move both.
NOTHING_FOUND = ("ABSENT", "NEG", "NEGATIVE", "NONEDETECTED", "NONESEEN", "NONREACTIVE", "NOTDETECTED")


# What Python's `\s` matches, which `parse_result` collapses before classify spells a word. RE2's `\s` alone is only tab,
# newline, form feed, carriage return and space, so without the rest a no-break space would be outside in silver and a
# match in classify.
_WHITESPACE_OR_HYPHEN = r"[\s\v\x1c-\x1f\x85\pZ-]"


def _spelling_sql(column: str) -> str:
    """SQL for the word in `column` as a lab means it: capitals, with whitespace (what Python's `\\s` matches) and hyphens removed and one closing period dropped.

    `NOT  DETECTED`, `Not Detected`, `NOT DETECTED.` and the words with a tab or a no-break space between them are one word.
    """
    return rf"regexp_replace(regexp_replace(upper({column}), '{_WHITESPACE_OR_HYPHEN}', '', 'g'), '\.$', '')"


def same_answer_sql(said: str, expected: str) -> str:
    """SQL that is true when the word in `said` is the answer the word in `expected` names."""
    nothing_found = ", ".join(map(literal, NOTHING_FOUND))
    said_spelling, expected_spelling = _spelling_sql(said), _spelling_sql(expected)
    return f"({said_spelling} = {expected_spelling} OR ({said_spelling} IN ({nothing_found}) AND {expected_spelling} IN ({nothing_found})))"


def is_number(text: object) -> bool:
    """Whether `text` is a plain number as a lab writes one."""
    return isinstance(text, str) and NUMBER_PATTERN.fullmatch(text) is not None


def with_the_digits_of(text: str, number: float) -> str:
    """`number` printed with as many decimal places as the lab printed `text` with."""
    return f"{number:.{len(text.partition('.')[2])}f}"
