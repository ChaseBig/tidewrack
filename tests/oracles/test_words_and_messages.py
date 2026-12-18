"""Checks the nightly mutation run and review 57 showed were missing: each expected word after a
cutoff, and that a parse error names the text it refused."""

from __future__ import annotations

import pytest

from oracles.ranges import RangeKind, RangeParseError, parse_range
from oracles.results import ResultParseError, parse_result


# The words the module docstring of oracles/ranges.py lists as readable after a cutoff. "<1.0 NEGATIVE" is in
# test_ranges.py already. NORMAL is left out on purpose: BR-RANGE-007 names it as a word that makes a range
# unreadable while the parser takes "<1.0 NORMAL" as an expected word, and which one is right is an open question.
@pytest.mark.parametrize("word", ["NONE SEEN", "NOT DETECTED", "NON-REACTIVE", "NONREACTIVE", "ABSENT"])
def test_a_cutoff_keeps_each_expected_word_that_follows_it(word: str) -> None:
    got = parse_range(f"<1.0 {word}")
    assert (got.kind, got.high, got.high_inclusive, got.unit, got.expected_text) == (RangeKind.NUMERIC, 1.0, False, None, word)


@pytest.mark.parametrize("text", ["0 - 1e13", "65 - 99 OR HIGHER", "<1.0 NEGATIVE NORMAL"])
def test_a_refused_range_names_the_whole_text_it_refused(text: str) -> None:
    # The part of the text that tripped the rule ("OR HIGHER", "<1.0 NEGATIVE") is not enough to find the row.
    with pytest.raises(RangeParseError) as caught:
        parse_range(text)
    assert str(caught.value).endswith(f": {text!r}")


# In each display the number the parser matched ("1e13", "20") differs from the whole display. ">1e13" and "1e13+"
# end at the same raise through two different callers (a censored number and a count the lab stopped at), and each
# caller has to pass the display on.
@pytest.mark.parametrize("display", ["<20 MAYBE", ">1e13", "1e13+"])
def test_a_refused_result_names_the_whole_display_it_refused(display: str) -> None:
    with pytest.raises(ResultParseError) as caught:
        parse_result(display)
    assert str(caught.value).endswith(f": {display!r}")
