"""quality/fault_table.py: the lines it prints for each planted fault, and what it returns."""

from __future__ import annotations

import random
import re

import pytest

from quality.fault_table import caught_label, checks_text, columns, fault_table, shorten

LONG_PROBLEM = (
    "m-000001: the gateway shows 9 of the 9 results the answer key holds, first '400', and the page shows every one of them"
    " to the member before the clinician has reviewed them"
)
RED = {
    "caught_as_listed": {"check_b": [LONG_PROBLEM, "second problem"], "check_a": ["a problem"]},
    "caught_by_another": {"check_c": ["the wrong check went red"]},
    "missed": {},
}
CATCHES = {"caught_as_listed": ("check_b", "check_a"), "caught_by_another": ("check_a",), "missed": ("check_a",)}


def test_each_fault_prints_its_red_checks_then_the_first_problem_of_the_first_check(capsys: pytest.CaptureFixture[str]) -> None:
    ok, results = fault_table(frozenset(RED), CATCHES, lambda faults: RED[next(iter(faults))])
    assert capsys.readouterr().out.splitlines() == [
        "Planted fault      Caught by, then the first problem it reported",
        "caught_as_listed   check_a, check_b",
        "                     a problem",
        "caught_by_another  check_c   <-- expected check_a",
        "                     the wrong check went red",
        "missed             -   <-- expected check_a",
        "                     NOT CAUGHT",
        "",
        "3 faults planted one at a time; some were not caught as listed.",
    ]
    assert ok is False
    assert results == [
        {"fault": "caught_as_listed", "expected": ["check_a", "check_b"], "caught_by": ["check_a", "check_b"]},
        {"fault": "caught_by_another", "expected": ["check_a"], "caught_by": ["check_c"]},
        {"fault": "missed", "expected": ["check_a"], "caught_by": []},
    ]


def test_a_long_problem_is_cut_where_its_line_reaches_160_columns_and_a_clean_table_says_so(capsys: pytest.CaptureFixture[str]) -> None:
    ok, _ = fault_table(frozenset({"gateway_leaks_value"}), {"gateway_leaks_value": ("check_b",)}, lambda faults: {"check_b": [LONG_PROBLEM]})
    # The fault column is 21 wide and the problem is indented 23, which leaves 137 columns: 133 for words and 4 for " ...".
    assert capsys.readouterr().out.splitlines() == [
        "Planted fault        Caught by, then the first problem it reported",
        "gateway_leaks_value  check_b",
        "                       m-000001: the gateway shows 9 of the 9 results the answer key holds, first '400', and the page shows every one of"
        " them to the member ...",
        "",
        "1 faults planted one at a time; each was caught by exactly its listed checks.",
    ]
    assert ok is True


# "gateway_leaks_value" is 19 characters, so its column is 21 wide and a row leaves 139 columns for the checks.
NAME_68 = "check_" + "a" * 62
NAME_69 = "check_" + "b" * 63
NAME_70 = "check_" + "b" * 64


def one_row(caught: tuple[str, ...], capsys: pytest.CaptureFixture[str]) -> str:
    """The row fault_table prints for one fault that turned exactly `caught` red, as listed."""
    ok, _ = fault_table(frozenset({"gateway_leaks_value"}), {"gateway_leaks_value": caught}, lambda faults: {name: [f"{name} problem"] for name in caught})
    assert ok is True
    return capsys.readouterr().out.splitlines()[1]


def test_checks_that_fill_the_row_to_exactly_160_columns_are_all_named(capsys: pytest.CaptureFixture[str]) -> None:
    row = one_row((NAME_68, NAME_69), capsys)
    assert row == f"gateway_leaks_value  {NAME_68}, {NAME_69}"
    assert len(row) == 160


def test_one_column_more_and_the_row_names_the_count_the_first_check_and_how_many_more(capsys: pytest.CaptureFixture[str]) -> None:
    row = one_row((NAME_68, NAME_70), capsys)
    assert row == f"gateway_leaks_value  2 checks: {NAME_68} and 1 more"
    assert len(row) == 110


def test_a_row_names_as_many_checks_as_fit_in_160_columns_then_how_many_more(capsys: pytest.CaptureFixture[str]) -> None:
    names = tuple(f"check_{letter * 34}" for letter in "abcde")  # 40 characters each
    row = one_row(names, capsys)
    assert row == f"gateway_leaks_value  5 checks: check_{'a' * 34}, check_{'b' * 34} and 3 more"
    assert len(row) == 124  # a third name would take it to 166


def test_every_check_that_fits_is_named_and_a_wrong_row_lists_every_expected_check(capsys: pytest.CaptureFixture[str]) -> None:
    red = {"three_caught": {"a": ["a problem"], "b": ["b problem"], "c": ["c problem"]},
           "one_missed": {"a": ["a problem"], "b": ["b problem"], "c": ["c problem"], "d": ["d problem"]}}
    catches = {"three_caught": ("a", "b", "c"), "one_missed": ("a", "b", "c", "d", "e")}
    ok, results = fault_table(frozenset(red), catches, lambda faults: red[next(iter(faults))])
    assert capsys.readouterr().out.splitlines() == [
        "Planted fault Caught by, then the first problem it reported",
        "one_missed    a, b, c, d   <-- expected e, a, b, c, d",  # the listed check that stopped catching is named first
        "                a problem",
        "three_caught  a, b, c",
        "                a problem",
        "",
        "2 faults planted one at a time; some were not caught as listed.",
    ]
    assert ok is False
    assert results[0] == {"fault": "one_missed", "expected": ["a", "b", "c", "d", "e"], "caught_by": ["a", "b", "c", "d"]}


def test_the_answer_key_check_is_named_first_and_its_problem_is_the_one_shown(capsys: pytest.CaptureFixture[str]) -> None:
    red = {
        "ai_findings_match_answer_key": ["the AI finding problem"],
        "flags_agree_with_lab_call": ["the flag problem"],
        "results_match_answer_key": ["alt/reported_precision: shown '27.5', the result is '27.50'"],
    }
    ok, results = fault_table(frozenset({"naive_censor"}), {"naive_censor": tuple(red)}, lambda faults: red)
    assert capsys.readouterr().out.splitlines()[1:3] == [
        "naive_censor  results_match_answer_key, ai_findings_match_answer_key, flags_agree_with_lab_call",
        "                alt/reported_precision: shown '27.5', the result is '27.50'",
    ]
    assert ok is True
    assert results[0]["caught_by"] == ["ai_findings_match_answer_key", "flags_agree_with_lab_call", "results_match_answer_key"]


def test_the_answer_key_check_is_never_folded_into_and_n_more() -> None:
    caught = ["ai_findings_match_answer_key", "ai_numbers_match_source", "flags_agree_with_lab_call", "results_match_answer_key"]
    assert caught_label(caught, 80) == "4 checks: results_match_answer_key, ai_findings_match_answer_key and 2 more"
    assert caught_label(caught, 60) == "4 checks: results_match_answer_key and 3 more"
    # 30 columns less "4 checks: " and " and 3 more" leave 9, but a first name of at most 27 columns (23 and " ...") is kept whole.
    assert caught_label(caught, 30) == "4 checks: results_match_answer_key and 3 more"


def test_no_check_caught_is_a_dash() -> None:
    assert caught_label([], 160) == "-"


def test_each_fault_is_planted_alone_in_name_order() -> None:
    planted: list[frozenset[str]] = []

    def run(faults: frozenset[str]) -> dict[str, list[str]]:
        planted.append(faults)
        return RED[next(iter(faults))]

    fault_table(frozenset(RED), CATCHES, run)
    assert planted == [frozenset({"caught_as_listed"}), frozenset({"caught_by_another"}), frozenset({"missed"})]


# The row budget of a wrong row (review F1): the "<-- expected" marker is counted inside ROW_WIDTH, and the marker's own list is cut
# the way the caught list is. The two tables below are the real catalogs with a run that answers by hand.


def test_a_wrong_row_in_the_app_table_names_both_lists_within_160_columns(capsys: pytest.CaptureFixture[str]) -> None:
    """naive_censor turns red every check it lists but ai_numbers_match_source; every other fault turns red exactly its own."""
    from tests.api.test_fault_injection import CATCHES as APP_CATCHES

    def run(faults: frozenset[str]) -> dict[str, list[str]]:
        [fault] = faults
        return {check: [f"{check} problem"] for check in APP_CATCHES[fault] if (fault, check) != ("naive_censor", "ai_numbers_match_source")}

    ok, _ = fault_table(frozenset(APP_CATCHES), APP_CATCHES, run)
    lines = capsys.readouterr().out.splitlines()
    row = next(i for i, line in enumerate(lines) if line.startswith("naive_censor "))
    # The fault column is 30 wide (booking_retry_not_idempotent and two spaces), which leaves 114 columns beside the marker's
    # 16. The expected list names ai_numbers_match_source first, the check that stopped catching: cut to that one name it is
    # 44, so the red list may take 70. "3 checks: results_match_answer_key and 2 more" is 45 and one more name would make it 75.
    # The expected list gets the 69 left, where two names would take 70. The red list then gets 70 and stays at 45.
    assert lines[row : row + 2] == [
        "naive_censor                  3 checks: results_match_answer_key and 2 more   <-- expected 4 checks: ai_numbers_match_source and 3 more",
        "                                results_match_answer_key problem",
    ]
    assert len(lines[row]) == 135
    assert [line for line in lines if len(line) > 160] == []
    assert ok is False


def test_the_critical_table_caught_by_nothing_stays_within_160_columns(capsys: pytest.CaptureFixture[str]) -> None:
    from tests.api.test_critical_faults import CATCHES as CRITICAL_CATCHES

    ok, results = fault_table(frozenset(CRITICAL_CATCHES), CRITICAL_CATCHES, lambda faults: {})
    lines = capsys.readouterr().out.splitlines()
    # The fault column is 42 wide (critical_requisition_reviewed_while_held and two spaces): "-" and the marker's arrow leave
    # 101 columns for the expected list. Sixteen names cut to one are 82 columns; the two names of
    # critical_summary_shows_held_value are 98 together, so both are written and the row is 157.
    assert "critical_requisition_reviewed_while_held  -   <-- expected 16 checks: a_release_reviews_the_requisition_when_nothing_else_is_held and 15 more" in lines
    assert (
        "critical_summary_shows_held_value         -   <-- expected"
        " a_released_row_rewritten_outside_the_feed_is_held_and_alerted, held_value_reaches_no_member_surface"
    ) in lines
    assert lines.count("                                            NOT CAUGHT") == 17
    assert [line for line in lines if len(line) > 160] == []
    assert ok is False and len(results) == 17


def test_a_wrong_row_names_the_answer_key_check_first_in_the_marker_when_it_was_expected_and_did_not_go_red() -> None:
    assert checks_text(["flags_agree_with_lab_call"], ["flags_agree_with_lab_call", "results_match_answer_key"], 130) == (
        "flags_agree_with_lab_call   <-- expected results_match_answer_key, flags_agree_with_lab_call"
    )


# The three hand edits the review found surviving (F3): the cut label's "<=" boundary, the marker left out of the budget (the two
# table tests above), and the fit loop stopping one name early.
TEN = ["check_aaaa", "check_bbbb", "check_cccc", "check_dddd"]


def test_a_cut_label_exactly_as_wide_as_the_room_is_used() -> None:
    # Five names of 10: all of them take 58 columns. Two named take 10 + 22 + 11 = 43, and three would take 55.
    assert caught_label([*TEN, "check_eeee"], 43) == "5 checks: check_aaaa, check_bbbb and 3 more"
    assert caught_label([*TEN, "check_eeee"], 42) == "5 checks: check_aaaa and 4 more"


def test_a_label_names_every_check_but_the_last_when_only_that_one_does_not_fit() -> None:
    last = "check_" + "z" * 40  # 46 columns: all five take 94, four named and "and 1 more" take 10 + 46 + 11 = 67
    assert caught_label([*TEN, last], 67) == "5 checks: check_aaaa, check_bbbb, check_cccc, check_dddd and 1 more"
    assert caught_label([*TEN, last], 66) == "5 checks: check_aaaa, check_bbbb, check_cccc and 2 more"


# Widths in terminal columns (review N5): a wide or full-width character takes two.


def test_a_wide_or_full_width_character_takes_two_columns() -> None:
    assert (columns("ab"), columns("名前"), columns("ＡＢ"), columns("a名")) == (2, 4, 4, 3)


def test_a_label_is_measured_in_columns_not_characters() -> None:
    # "名前名前名前名前名前, check_b" is 19 characters but 29 columns, so in 28 columns it is cut.
    assert caught_label(["名前" * 5, "check_b"], 28) == "2 checks: check_b and 1 more"
    assert caught_label(["名前" * 5, "check_b"], 29) == "check_b, 名前名前名前名前名前"


def test_a_cjk_problem_is_cut_between_characters_where_its_line_reaches_160_columns(capsys: pytest.CaptureFixture[str]) -> None:
    fault_table(frozenset({"naive_censor"}), {"naive_censor": ("check_a",)}, lambda faults: {"check_a": ["名前" * 80]})
    # 160 characters, 320 columns, indented 16, which leaves 144: 70 characters (140 columns) and " ...".
    assert capsys.readouterr().out.splitlines()[2] == "                " + "名前" * 35 + " ..."


def test_a_300_character_word_keeps_its_first_96_characters() -> None:
    word = "sha256:" + "0123456789" * 29 + "abc"  # 300 characters, no space
    assert shorten(word, 100) == "sha256:" + "0123456789" * 8 + "012345678 ..."
    assert shorten("ok " + word, 100) == "ok " + "sha256:" + "0123456789" * 8 + "012345 ..."
    assert shorten("a  b\nc", 100) == "a b c"


def test_a_word_that_ends_exactly_where_the_room_does_is_kept() -> None:
    assert shorten("x " + "a" * 94 + " bbbbbbbbb", 100) == "x " + "a" * 94 + " ..."


def test_a_word_exactly_as_wide_as_the_room_before_the_cut_moves_whole_and_one_column_wider_is_cut_inside() -> None:
    # Ten columns leave 6 before " ...". "abcdef" is 6 wide, so it fits on its own and the cut falls at the space before it;
    # "abcdefg" is 7, so it is cut between its characters.
    assert shorten("x abcdef ghi", 10) == "x ..."
    assert shorten("x abcdefg hi", 10) == "x abcd ..."


# Review 2: a list of one check printed "1 checks: X and 0 more", and a cut label could pass its room by its count text.


def test_one_check_is_its_name_and_is_cut_only_when_wider_than_the_room() -> None:
    assert caught_label(["abcdef"], 6) == "abcdef"
    assert caught_label(["abcdefgh"], 7) == "abcdefgh"  # 8 columns: cut, it would keep fewer than 23
    assert caught_label(["n" * 28], 7) == "n" * 23 + " ..."
    # Both names take 47 columns; in 45 the label counts two checks.
    assert caught_label(["abcdefghijklmnopqrstu", "results_match_answer_key"], 45) == "2 checks: results_match_answer_key and 1 more"


def test_a_row_where_one_listed_check_stopped_catching_names_it_within_160_columns(capsys: pytest.CaptureFixture[str]) -> None:
    """critical_summary_shows_held_value turns red only the first of its two checks; every other fault turns red exactly its own."""
    from tests.api.test_critical_faults import CATCHES as CRITICAL_CATCHES

    def run(faults: frozenset[str]) -> dict[str, list[str]]:
        [fault] = faults
        checks = CRITICAL_CATCHES[fault]
        if fault == "critical_summary_shows_held_value":
            checks = ("a_released_row_rewritten_outside_the_feed_is_held_and_alerted",)
        return {check: [f"{check} problem"] for check in checks}

    ok, _ = fault_table(frozenset(CRITICAL_CATCHES), CRITICAL_CATCHES, run)
    lines = capsys.readouterr().out.splitlines()
    # The fault column is 42 wide, which leaves 102 beside the marker. The expected list names the missing check first; that
    # one name with its count is 57 columns, so the red list may take 45, and its one 61-column name is cut to 41 and " ...".
    row = (
        "critical_summary_shows_held_value         a_released_row_rewritten_outside_the_feed ..."
        "   <-- expected 2 checks: held_value_reaches_no_member_surface and 1 more"
    )
    assert row in lines
    assert len(row) == 160
    assert ok is False


def test_a_fault_that_also_turns_an_unlisted_check_red_is_not_caught_as_listed(capsys: pytest.CaptureFixture[str]) -> None:
    red = {"check_a": ["a problem"], "check_b": ["b problem"], "check_c": ["c problem"]}
    ok, results = fault_table(frozenset({"booking_stale_slot"}), {"booking_stale_slot": ("check_b",)}, lambda faults: red)
    assert capsys.readouterr().out.splitlines() == [
        "Planted fault       Caught by, then the first problem it reported",
        "booking_stale_slot  check_a, check_c, check_b   <-- expected check_b",  # the unlisted checks first
        "                      a problem",
        "",
        "1 faults planted one at a time; some were not caught as listed.",
    ]
    assert ok is False
    assert results == [{"fault": "booking_stale_slot", "expected": ["check_b"], "caught_by": ["check_a", "check_b", "check_c"]}]


# The width rule as fault_table.py states it, over random rows (review 2 R2-3). One name in four mixes in a two-column character.
ASCII = "abcdefghijklmnopqrstuvwxyz_"


def random_name(rng: random.Random, longest: int) -> str:
    letters = ASCII * 3 + "名" if rng.random() < 0.25 else ASCII
    return "".join(rng.choices(letters, k=rng.randint(1, longest)))


def first_name_written(label: str) -> str:
    """The first check a label writes, without the count before it, the count after it or the " ..." of a cut."""
    name = re.sub(r"^\d+ checks: ", "", label)
    name = re.sub(r" and \d+ more$", "", name).split(", ")[0]
    return name.removesuffix(" ...")


def test_every_row_fits_160_columns_while_the_fault_name_is_at_most_42_columns() -> None:
    rng = random.Random(20261216)
    for _ in range(20_000):
        width = rng.randint(1, 42) + 2
        # Names up to 100 columns, wider than a list's room beside a 44-column fault, so every way a label is cut is reached;
        # up to 12 checks, so a list's count text reaches two digits.
        pool = [random_name(rng, 100) for _ in range(rng.randint(1, 12))]
        caught = sorted(set(rng.sample(pool, rng.randint(0, len(pool)))))
        expected = sorted(set(rng.sample(pool, rng.randint(1, len(pool)))))
        text = checks_text(caught, expected, 160 - width)
        assert width + columns(text) <= 160, (width, caught, expected, text)
        assert re.search(r"(?<!\d)1 checks|and 0 more", text) is None, text


def test_on_the_critical_catalog_a_wrong_row_fits_and_names_first_a_check_the_other_list_lacks() -> None:
    from tests.api.critical_checks import CRITICAL_CHECKS
    from tests.api.test_critical_faults import CATCHES as CRITICAL_CATCHES

    rng = random.Random(20261216)
    checks = sorted(CRITICAL_CHECKS)
    for _ in range(20_000):
        fault = rng.choice(sorted(CRITICAL_CATCHES))
        expected = sorted(CRITICAL_CATCHES[fault])
        caught = sorted(rng.sample(checks, rng.randint(0, 6)))
        if caught == expected:
            continue
        text = checks_text(caught, expected, 160 - 42)  # 42: the critical table's fault column
        assert 42 + columns(text) <= 160, (fault, caught, text)
        red, wanted = text.split("   <-- expected ")
        missing, unlisted = set(expected) - set(caught), set(caught) - set(expected)
        for label, lacking in ((wanted, missing), (red, unlisted)):
            if lacking:
                written = first_name_written(label)
                assert written and any(name.startswith(written) for name in lacking), (label, lacking)


def test_a_row_too_narrow_for_both_lists_still_names_the_check_each_lacks() -> None:
    # 56 columns leave 40 beside the marker. The expected list cuts its missing check to 23 columns and " ...", 48 columns
    # with its count text, and the unlisted red check is kept whole at 20, so the row is 84 columns, not 56.
    text = checks_text(["x" * 20], ["b" * 30, "c" * 30], 56)
    assert text == "x" * 20 + "   <-- expected 2 checks: " + "b" * 23 + " ... and 1 more"
    assert columns(text) == 84


def test_in_a_narrow_wrong_row_the_unlisted_red_check_keeps_up_to_half_the_room() -> None:
    """Review 4 R4-1: the expected list alone needs 61 of the 80 columns beside the marker ("2 checks: " 10, its first name 40,
    " and 1 more" 11), which would leave the red list 19 and cut the unlisted check to 23 columns."""
    # The red list is offered half, 40: a 30-column name is written whole, and the expected list takes the 50 left,
    # 21 of count text and 29 for its first name, 25 of it and " ...".
    assert checks_text(["r" * 30], ["e" * 40, "f" * 40], 96) == (
        "r" * 30 + "   <-- expected 2 checks: " + "e" * 25 + " ... and 1 more"
    )
    # A 40-column name fills the half whole on the first pass. The expected list then cuts its first name to 23 columns, the
    # least it writes, which takes 48, so the red list ends with 32: its name cut to 28 and " ...".
    assert checks_text(["r" * 40], ["e" * 40, "f" * 40], 96) == (
        "r" * 28 + " ...   <-- expected 2 checks: " + "e" * 23 + " ... and 1 more"
    )


def test_no_fault_name_in_the_app_critical_or_service_catalog_is_wider_than_42_columns() -> None:
    """Review 4 R4-3: the 160-column bound in fault_table.py holds for fault names up to 42 columns; a wider one lets a wrong row
    of two long lists reach 161 or more, whatever the exact rows other tests pin."""
    from tests.api.test_critical_faults import CATCHES as CRITICAL_CATCHES
    from tests.api.test_fault_injection import CATCHES as APP_CATCHES
    from tests.services.test_service_faults import CATCHES as SERVICE_CATCHES

    for catalog, catches in (("app", APP_CATCHES), ("critical-value", CRITICAL_CATCHES), ("service", SERVICE_CATCHES)):
        wider = {fault: columns(fault) for fault in catches if columns(fault) > 42}
        assert wider == {}, f"{catalog} faults wider than 42 columns, so a wrong row can pass 160: {wider}"


# Review 3: near the width bound a cut list named no check ("99 checks:  ... and 98 more"). Two lists of 99 checks of 63 columns,
# no check in both, so each list's first name is the one it must name.
RED_99 = [f"r{i:02d}" + "x" * 60 for i in range(99)]
EXPECTED_99 = [f"e{i:02d}" + "y" * 60 for i in range(99)]


def wrong_row_of_99(fault: str, capsys: pytest.CaptureFixture[str]) -> str:
    fault_table(frozenset({fault}), {fault: tuple(EXPECTED_99)}, lambda faults: {name: [f"{name} problem"] for name in RED_99})
    return capsys.readouterr().out.splitlines()[1]


@pytest.mark.parametrize(("name_width", "row_width"), [(42, 160), (43, 161)])
def test_two_lists_of_99_checks_fit_160_columns_up_to_a_fault_name_of_42(name_width: int, row_width: int, capsys: pytest.CaptureFixture[str]) -> None:
    # 160 less a 44-column fault column and the 16-column marker leaves 100: each list is "99 checks: ", 23 columns of its first
    # name, " ..." and " and 98 more", 50 columns.
    row = wrong_row_of_99("f" * name_width, capsys)
    assert row == (
        "f" * name_width + "  99 checks: r00" + "x" * 20 + " ... and 98 more   <-- expected 99 checks: e00" + "y" * 20 + " ... and 98 more"
    )
    assert len(row) == row_width


@pytest.mark.parametrize(("name_width", "row_width"), [(86, 204), (87, 205), (88, 206), (89, 207)])
def test_past_the_bound_each_list_still_writes_the_first_23_columns_of_the_check_it_lacks(
    name_width: int, row_width: int, capsys: pytest.CaptureFixture[str]
) -> None:
    row = wrong_row_of_99("f" * name_width, capsys)
    assert row.endswith("  99 checks: r00" + "x" * 20 + " ... and 98 more   <-- expected 99 checks: e00" + "y" * 20 + " ... and 98 more")
    assert len(row) == row_width


def test_23_columns_are_the_fewest_that_tell_apart_every_check_in_the_three_catalogs() -> None:
    """NAME_START: a cut first name still says which check it is, in the app, critical-value and service catalogs."""
    from tests.api.checks import ALL_CHECKS
    from tests.api.critical_checks import CRITICAL_CHECKS
    from tests.services.test_service_faults import CATCHES as SERVICE_CATCHES

    service_checks = {check for checks in SERVICE_CATCHES.values() for check in checks}
    for catalog in (set(ALL_CHECKS), set(CRITICAL_CHECKS), service_checks):
        assert len({name[:23] for name in catalog}) == len(catalog)
    # The three dotnet:AnswerKeyTests checks share their first 22 columns.
    assert len({name[:22] for name in service_checks}) == len(service_checks) - 2
