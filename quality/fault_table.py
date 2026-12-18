"""The planted-fault table that scripts/fault_demo.py and services/fault_demo.py print and write for the release check,
and the line every fault demo ends with (scripts/data_fault_demo.py closes `make data-demo` with it).

Each fault is planted alone. The table names the checks that went red and the first problem the
first of them reported, so a reader sees a wrong value a check caught, not only the check's name.
Every width is in terminal columns, where a wide or full-width character (CJK, for one) takes two.
A row fits ROW_WIDTH columns, the `<-- expected` marker of a wrong row included: past that, each
list of checks names as many as fit and counts the rest, and a first name too wide to fit beside
the count is cut with " ...", keeping its first NAME_START columns (one fewer where a two-column
character would cross the last). A wrong row's lists name first the checks the other list lacks,
then the answer-key check; a right row's list names the answer-key check first. A row is wider
only when the fault's column and the marker leave the two lists less than their count text,
NAME_START columns and " ..." each: with fewer than 100 checks in a list, a fault name wider than
42 columns. The problem under a row is cut only where ROW_WIDTH ends its line, after its indent.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Callable, Mapping

# The check that compares what the member is shown with the answer key: when a fault turns it red,
# that is the most telling name in the row, so it is named first and never folded into "and N more".
ANSWER_KEY_CHECK = "results_match_answer_key"
ROW_WIDTH = 160
MARKER = "   <-- expected "
CUT = " ..."
# The fewest columns of a cut check name a row writes. The service catalog's checks need the most to tell apart:
# "dotnet:AnswerKeyTests." is 22 columns, and its three checks differ at the 23rd.
NAME_START = 23


def columns(text: str) -> int:
    """The terminal columns `text` takes: two for each wide or full-width character, one for any other."""
    if text.isascii():  # every check name in the catalogs: one column a character, without a lookup per character
        return len(text)
    return sum(2 if unicodedata.east_asian_width(char) in ("W", "F") else 1 for char in text)


def shorten(text: str, room: int) -> str:
    """`text` with its whitespace collapsed; when that is wider than `room` columns, cut to fit with " ..." at the end.

    A word that would fit in the room on its own is kept whole, so the cut falls at the space
    before it. A word wider than that is cut between two characters, so a problem written without
    spaces keeps its start instead of shrinking to the bare " ...".
    """
    line = " ".join(text.split())
    if columns(line) <= room:
        return line
    budget = room - len(CUT)
    left, kept = budget, 0
    for char in line:
        left -= columns(char)
        if left < 0:
            break
        kept += 1
    head = line[:kept]
    start = head.rfind(" ") + 1
    cut_word = line[start:].split(" ", 1)[0]
    if line[kept] != " " and start > 0 and columns(cut_word) <= budget:
        head = head[: start - 1]
    return head.rstrip() + CUT


def named_order(caught: list[str], first: frozenset[str] = frozenset()) -> list[str]:
    """The checks in `first` (what the other list of a wrong row lacks), then the answer-key check, then the rest, each part in name order."""
    return sorted(caught, key=lambda name: (name not in first, name != ANSWER_KEY_CHECK, name))


def caught_label(caught: list[str], room: int, first: frozenset[str] = frozenset()) -> str:
    """The checks a row names in `room` columns, in `named_order`: all of them when they fit, else the count, as many as
    fit, and how many more. One check is its name alone.

    When even the first name will not fit beside the count, that name is cut, but never below
    `name_room`, so the label is wider than `room` only when `room` cannot hold the count text and
    the name whole or cut to NAME_START columns, and then it is exactly that wide.
    """
    names = named_order(caught, first)
    if not names:
        return "-"
    every = ", ".join(names)
    if len(names) == 1 or columns(every) <= room:
        return shorten(every, name_room(every, room))
    shown = 1
    while shown + 1 < len(names) and columns(cut_label(names, shown + 1)) <= room:
        shown += 1
    label = cut_label(names, shown)
    if columns(label) <= room:
        return label
    return cut_label([shorten(names[0], name_room(names[0], room - count_text_width(names))), *names[1:]], 1)


def name_room(name: str, room: int) -> int:
    """`room`, widened where needed to keep `name` whole or its first NAME_START columns and " ..."."""
    return max(room, min(columns(name), NAME_START + len(CUT)))


def cut_label(names: list[str], shown: int) -> str:
    return f"{len(names)} checks: {', '.join(names[:shown])} and {len(names) - shown} more"


def count_text_width(names: list[str]) -> int:
    """The columns a cut label of two or more names takes besides the names it writes: "N checks: " and " and N more"."""
    return columns(cut_label(["", *names[1:]], 1))


def whole_first_name_width(names: list[str]) -> int:
    """The columns of the narrowest label of `names` (already in `named_order`) that writes its first name whole."""
    every = columns(", ".join(names)) if names else columns("-")
    return every if len(names) < 2 else min(every, columns(cut_label(names, 1)))


def checks_text(caught: list[str], expected: list[str], room: int) -> str:
    """What a row prints after the fault's name, in `room` columns: the checks that went red and, when they are not the
    expected ones, the marker naming those.

    On a wrong row each list names first the checks the other lacks, so a check that went red
    unlisted, or a listed check that stopped catching, is the first name in its list. The red
    checks are first offered `first_red_room`, the expected checks take what the red ones did not,
    and the red checks then take any room the expected ones left.
    """
    if caught == expected:
        return caught_label(caught, room)
    labels = room - columns(MARKER)
    unlisted, missing = frozenset(caught) - frozenset(expected), frozenset(expected) - frozenset(caught)
    first_pass = caught_label(caught, first_red_room(caught, unlisted, expected, missing, labels), unlisted)
    wanted = caught_label(expected, labels - columns(first_pass), missing)
    return f"{caught_label(caught, labels - columns(wanted), unlisted)}{MARKER}{wanted}"


def first_red_room(caught: list[str], unlisted: frozenset[str], expected: list[str], missing: frozenset[str], labels: int) -> int:
    """The room the red list of a wrong row is first offered, of the `labels` columns the marker's arrow leaves.

    The red list may take what the expected list does not need to write its first name whole. When
    that is less than half and a red check went unlisted, the red list is offered up to half, as much
    as its own first name needs whole: the check that went red unlisted is what the row exists to
    show, so it is not cut to make room for more of the expected list's first name.
    """
    share = min(whole_first_name_width(named_order(caught, unlisted)), labels // 2) if unlisted else 0
    return max(labels - whole_first_name_width(named_order(expected, missing)), share)


def padded(text: str, width: int) -> str:
    return text + " " * (width - columns(text))


def verdict(planted: int, ok: bool) -> str:
    """The line a fault demo ends with: how many faults were planted, and whether each turned exactly its listed checks red."""
    said = "each was caught by exactly its listed checks" if ok else "some were not caught as listed"
    return f"{planted} faults planted one at a time; {said}."


def fault_table(
    faults: frozenset[str], catches: Mapping[str, tuple[str, ...]], run: Callable[[frozenset[str]], dict[str, list[str]]]
) -> tuple[bool, list[dict[str, object]]]:
    """Plant each fault alone, print which checks caught it and its first problem; (all caught as listed, one result per fault)."""
    width = max(columns(f) for f in faults) + 2
    indent = width + 2  # the problem line sits two columns in from the checks it explains
    print(f"{padded('Planted fault', width)}Caught by, then the first problem it reported")
    ok = True
    results: list[dict[str, object]] = []
    for fault in sorted(faults):
        red = run(frozenset({fault}))
        caught = sorted(red)
        expected = sorted(catches[fault])
        ok &= caught == expected
        unlisted = frozenset(caught) - frozenset(expected)
        example = shorten(red[named_order(caught, unlisted)[0]][0], ROW_WIDTH - indent) if caught else "NOT CAUGHT"
        print(f"{padded(fault, width)}{checks_text(caught, expected, ROW_WIDTH - width)}")
        print(f"{'':<{indent}}{example}")
        results.append({"fault": fault, "expected": expected, "caught_by": caught})
    print(f"\n{verdict(len(faults), ok)}")
    return ok, results
