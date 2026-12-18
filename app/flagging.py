"""The app's own reading of a lab result against its reference range.

This module decides the flag the results API returns. It is written apart from the
answer key in oracles/, and it imports nothing from oracles/ or generator/. The answer
key matches text with regular expressions and compares floats. This module walks the
text one character at a time and compares exact decimals, and it places every bound as
a cut between numbers so that one comparison covers inclusive and exclusive ends. A
mistake in one of the two is then a disagreement a test can see
(tests/api/test_flag_differential.py).

Range text this module reads:

- nothing at all (None, "" or spaces): the lab printed no range
- an expected word: NEGATIVE, NONE SEEN, NOT DETECTED, NON-REACTIVE, NONREACTIVE, ABSENT, NORMAL,
  and Quest's expected urine color, urine appearance and LDL pattern (YELLOW, CLEAR, A), in any
  spelling that differs only in case, spaces, hyphens and one trailing period
- two numbers: "65 - 99", "0.40-4.50", "4.6 - 20.6 mcg/dL", "-3.7 - + 3.7 SD"
- one cutoff: "<20", "<= 5", "> 59", ">= 40", "=< 5", "> OR = 40 mg/dL". Quest's "OR =" is read after a bare "<" or
  ">" only: after a sign with its own "=" ("<= OR = 5", "=> OR = 5") the text says "or equal" twice, no range or
  result in the sample data this repo was built from has such a form, and it is refused as garbled
- a titer: "1:40" (up to and including 1:40), "<1:40", ">=1:160"
- brackets: "[5,17]", "(,20)", "[200,]", where a missing end is open
- any numeric form above followed by one expected word: "<1.0 NEGATIVE"
- any form above followed by Quest's mark for a calculated result: "2.0 - 5.0 (calc)"

Result text this module reads: a number ("15", "5.40"), a number with the lab's own
abnormal mark after a space ("450 H", "3.1 L", "450 HH", "2.0 LL", "7.2 A", "450 *"), a
censored number ("<20", ">300", "300+", "> OR = 400"), a span of counts ("0-2", "6 - 10" cells per field),
a titer ("1:80", "<1:40"), a dipstick grade ("1+" to "4+"), an allergy class ("0/1", read as
words) or words ("NEGATIVE"). After a censored number one of three things may follow a space:
a lab mark ("<5 H"), a word that says nothing was found ("<1.0 NEG") or a word that says
something was found ("<20 DETECTED"). "OR =" after a sign with its own "=" (">= OR = 400") is refused in a result as
it is in a range.

The number is judged against the range and the lab's mark is kept beside it. When the two
disagree the flag is "indeterminate": H or HH beside a number that is not above its range,
L or LL beside one that is not below, A or * beside one in range. A review on 2026-12-08
found "5.4 H" against "4 - 6" flagged in range while the mark was thrown away. The same
review found "<20 DETECTED" against "<20 NOT DETECTED" flagged in range: a word after a
censored number that says something was found is now a mismatch when the range carries
an expected word and indeterminate when it does not.

Anything else raises UnreadableText, which is a ValueError. app.logic.shown_flag turns
that into the flag "indeterminate" for the one result, so text this module cannot read
never takes a member's other results down with it. That covers a number above 1e12,
words after a range that are not a unit ("65 - 99 OR HIGHER") and a range with two
expected words ("<1.0 NEGATIVE NEGATIVE").

Three kinds of readable result get the flag "indeterminate" from judge below: a code
that says there is no result ("TNP"), a result on another scale than its range (a titer
or a grade against plain numbers, a plain number against a titer) and a word this module
cannot place against a numeric range. A review on 2026-12-07 found the earlier rule
guessing in those places.

Two more kinds of result are judged where the sample data shows the lab's own flag on
them (review of 2026-12-12). A word that says nothing was found ("NONE SEEN") against a cutoff
with no lower end that takes in zero ("< OR = 5 /HPF") is a count of zero, so "in_range".
A dipstick grade ("3+") against a word that says nothing was found ("NEGATIVE") is a mismatch.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from typing import Optional

IN_RANGE = "in_range"
ABOVE = "above"
BELOW = "below"
QUALITATIVE_MATCH = "qualitative_match"
QUALITATIVE_MISMATCH = "qualitative_mismatch"
NO_RANGE = "no_range"
INDETERMINATE = "indeterminate"

# Words a lab prints after a numeric cutoff to name the answer it expects: "<1.0 NEGATIVE".
EXPECTED_WORDS = ("NEGATIVE", "NONE SEEN", "NOT DETECTED", "NON-REACTIVE", "NONREACTIVE", "ABSENT", "NORMAL")
# The lists below are compared by spelling (see spelling): capitals, no spaces, no hyphens.
# A range that is one of these words alone is the answer the lab expects. YELLOW, CLEAR and A
# are Quest's for urine color, urine appearance and LDL pattern, and never follow a cutoff.
EXPECTED_SPELLINGS = frozenset({"NEGATIVE", "NONESEEN", "NOTDETECTED", "NONREACTIVE", "ABSENT", "NORMAL", "YELLOW", "CLEAR", "A"})
# Words that all say nothing was found, so each of them answers a range that names another.
NOTHING_FOUND = frozenset({"NEG", "NEGATIVE", "NONESEEN", "NOTDETECTED", "NONEDETECTED", "NONREACTIVE", "ABSENT"})
# Words that say something was found. Against "<1.0 NEGATIVE" each of them is a mismatch.
SOMETHING_FOUND = frozenset({"POSITIVE", "DETECTED", "REACTIVE", "PRESENT", "ABNORMAL"})
# What a lab prints where a result would be when there is none. Compared in capitals with
# single spaces and without one trailing period.
NO_RESULT_CODES = frozenset(
    {
        "TNP",
        "QNS",
        "DNR",
        "SEE NOTE",
        "SEE COMMENT",
        "PENDING",
        "CANCELLED",
        "CANCELED",
        "NOT PERFORMED",
        "TEST NOT PERFORMED",
        "QUANTITY NOT SUFFICIENT",
        "SPECIMEN REJECTED",
        "HEMOLYZED",
        "INVALID",
    }
)
# Words that describe a range and are never a unit: "65 - 99 OR HIGHER", "> 3 x upper limit".
NOT_A_UNIT = frozenset(
    {"OR", "AND", "TO", "X", "IF", "THAN", "ABOVE", "BELOW", "HIGHER", "LOWER", "MORE", "LESS", "UPPER", "LIMIT", "LIMITS", "NORMAL", "RANGE", "OVER", "UNDER", "GREATER", "NOT"}
)
UNIT_WORD_ENDINGS = ".,;:"
# Quest prints this after the range of a result it calculated from others. Compared in capitals.
CALCULATED_MARK = " (CALC)"
# No lab reports a number above this. A larger one is a broken feed, and it is not judged.
LARGEST_NUMBER = Decimal("1e12")
GRADES = ("1", "2", "3", "4")
# The lab's own abnormal marks: high, low, critically high, critically low, abnormal.
LAB_MARKS = ("H", "L", "HH", "LL", "A", "*")
MARKED_HIGH = ("H", "HH")
MARKED_LOW = ("L", "LL")

# What a lab prints in the range field to say it gives no range. Compared in capitals after
# spaces and zero-width characters are taken off both ends. says_no_range below is the one place
# that reads this list. The reader still refuses each of these as a range, as the answer key does,
# so the flag for such a result is "indeterminate" and only the reason for it says "no range".
NO_RANGE_TEXTS = frozenset({"NONE GIVEN", "NONE", "NOT ESTAB.", "NOT ESTABLISHED", "N/A", "NA", "-", "--", "."})
# Zero-width space, non-joiner, joiner, word joiner and no-break space. None of them shows on a page.
ZERO_WIDTH = "".join(chr(code) for code in (0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF))

PLAIN = "plain"
TITER = "titer"
GRADE = "grade"

RANGE_SIGNS = ("<=", ">=", "=<", "=>", "<", ">")
RESULT_SIGNS = ("<=", ">=", "<", ">")
RESULT_WORD_MARKS = " ()/+-:."


class UnreadableText(ValueError):
    """The range or result text is in no form this module reads."""


# A cut is a place between numbers. (0, n, -1) lies just under n and (0, n, 1) just over
# it, so "65 or more" starts at the cut under 65 and "more than 65" at the cut over 65.
Cut = tuple[int, Decimal, int]
LOWEST: Cut = (-1, Decimal(0), 0)
HIGHEST: Cut = (1, Decimal(0), 0)


def under(number: Decimal) -> Cut:
    return (0, number, -1)


def over(number: Decimal) -> Cut:
    return (0, number, 1)


@dataclass(frozen=True)
class Span:
    """Every number between two cuts."""

    start: Cut
    end: Cut

    def __post_init__(self) -> None:
        if not self.start < self.end:
            raise UnreadableText("a range must leave room for at least one number")


def one_sided(sign: str, number: Decimal) -> Span:
    """The numbers a comparison sign allows: "<" stops under the number, "<=" over it."""
    if sign == "<":
        return Span(LOWEST, under(number))
    if sign == "<=":
        return Span(LOWEST, over(number))
    if sign == ">":
        return Span(over(number), HIGHEST)
    if sign == ">=":
        return Span(under(number), HIGHEST)
    raise UnreadableText(f"unknown comparison sign {sign!r}")


@dataclass(frozen=True)
class Reference:
    """A reference range: "none", "words", "numeric" or "titer"."""

    kind: str
    span: Optional[Span] = None
    words: Optional[str] = None  # the expected word, or the word printed after a numeric cutoff


@dataclass(frozen=True)
class Reading:
    """A result: the numbers its true value may be, or the words the lab printed."""

    span: Optional[Span] = None
    number: Optional[Decimal] = None
    words: Optional[str] = None
    scale: str = PLAIN  # what the number counts: PLAIN, TITER (a dilution) or GRADE (a dipstick step)
    no_result: bool = False  # the words are a code that says the lab has no result
    mark: Optional[str] = None  # the lab's own abnormal mark beside a number, one of LAB_MARKS
    found: bool = False  # a word after a censored number says something was found ("<20 DETECTED")
    counted: bool = False  # the span is a span of counts ("0-2"), placed by _place_counts and not as a censored value

    def as_bare_number(self) -> Reading:
        """The printed number with its "<" or ">" dropped. Only the naive_censor fault calls this."""
        if self.number is None:
            raise TypeError("a result in words has no number")
        return Reading(span=Span(under(self.number), over(self.number)), number=self.number, scale=self.scale, mark=self.mark, found=self.found)


class Scanner:
    """Walks text from left to right. Every take_ method moves on only when it finds its part."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.at = 0

    def done(self) -> bool:
        return self.at >= len(self.text)

    def peek(self) -> str:
        return self.text[self.at : self.at + 1]

    def take(self, part: str) -> bool:
        if self.text.startswith(part, self.at):
            self.at += len(part)
            return True
        return False

    def take_space(self) -> bool:
        return self.take(" ")

    def take_sign(self, signs: tuple[str, ...]) -> Optional[str]:
        for sign in signs:
            if self.take(sign):
                return sign
        return None

    def take_or_equal(self) -> bool:
        """Quest's words for an inclusive bound: "OR" in either case, then "=", with or without a space on each side of it.

        False with the place unchanged when the next two letters are not "OR". Raises UnreadableText with the place
        unchanged when they are and no "=" follows.
        """
        start = self.at
        if self.text[start : start + 2].upper() != "OR":
            return False
        self.at += 2
        self.take_space()
        if not self.take("="):
            self.at = start
            raise UnreadableText('the letters "OR" after a comparison sign must be followed by "="')
        self.take_space()
        return True

    def take_digits(self) -> str:
        start = self.at
        while self.peek().isdecimal():
            self.at += 1
        return self.text[start : self.at]

    def take_number(self, sign_apart: bool = False) -> Optional[Decimal]:
        """A number such as 12, -0.5, .25, 5. or 2.5E3, or None with the place unchanged.

        With sign_apart, one space may stand between the sign and the digits, as Quest prints
        the bounds of a Z score: "-3.7 - + 3.7 SD".
        """
        start = self.at
        if self.peek() in ("+", "-"):
            self.at += 1
            if sign_apart:
                self.take_space()
        whole = self.take_digits()
        if whole:
            if self.take("."):
                self.take_digits()
        elif not (self.take(".") and self.take_digits()):
            self.at = start
            return None
        before_exponent = self.at
        if self.peek() in ("e", "E"):
            self.at += 1
            if self.peek() in ("+", "-"):
                self.at += 1
            if not self.take_digits():
                self.at = before_exponent
        try:
            number = Decimal(self.text[start : self.at].replace(" ", ""))
        except InvalidOperation as exc:
            raise UnreadableText("a number is too large to read") from exc
        return reportable(number)

    def take_count(self) -> Optional[Decimal]:
        """A count such as 6 or 0.5: digits, with a point only between digits. None with the place unchanged."""
        start = self.at
        if not self.take_digits():
            return None
        before_point = self.at
        if self.take(".") and not self.take_digits():
            self.at = before_point
        return reportable(Decimal(self.text[start : self.at]))

    def take_titer(self) -> Optional[Decimal]:
        """The dilution of a titer that runs to the end of the text ("1:80" gives 80), or None."""
        start = self.at
        self.take_space()
        if self.take("1"):
            self.take_space()
            if self.take(":"):
                self.take_space()
                dilution = self.take_digits()
                if dilution and self.done():
                    return reportable(Decimal(dilution))
        self.at = start
        return None

    def take_unit(self) -> None:
        """A unit after a range, such as "mg/dL" or "% by wt". Raises unless it runs to the end.

        A word that describes the range, as in "65 - 99 OR HIGHER", is not a unit. Reading it
        as one judged 150 as above a range that has no upper end.
        """
        first = True
        while not self.done():
            if not self.take_space():
                raise UnreadableText("text runs on after the number")
            opening = self.peek()
            if not (opening.isalpha() or (first and opening in ("%", "/"))):
                raise UnreadableText("a unit must start with a letter, % or /")
            start = self.at
            while not self.done() and self.peek() != " ":
                self.at += 1
            if self.text[start : self.at].upper().rstrip(UNIT_WORD_ENDINGS) in NOT_A_UNIT:
                raise UnreadableText("words after a range that are not a unit")
            first = False


def single_spaced(text: str) -> str:
    return " ".join(text.split())


def reportable(number: Decimal) -> Decimal:
    """The number, or UnreadableText when it is larger than any lab reports."""
    # copy_abs and not abs(): abs() is arithmetic, and on 1e1000000 it raises decimal.Overflow,
    # which is not a ValueError. Until 2026-12-08 that took the member's whole results page down.
    if number.copy_abs() > LARGEST_NUMBER:
        raise UnreadableText("a number is too large to read")
    return number


def spelling(words: str) -> str:
    """Words in capitals with spaces and hyphens taken out and one trailing period dropped.

    "Non Reactive", "NON-REACTIVE" and "Nonreactive." all give "NONREACTIVE".
    """
    letters = "".join(character for character in words.upper() if character not in " -")
    return letters[:-1] if letters.endswith(".") else letters


def says_no_range(text: Optional[str]) -> bool:
    """True when the lab sent no range: no text, blank text, or text that only says there is none.

    "None given", "Not Estab." and "N/A" are such texts. A review on 2026-12-09 found the page
    saying "the range printed here" beside a Reference cell that read "None given".
    """
    if text is None:
        return True
    if not isinstance(text, str):
        raise TypeError(f"a range is text or None, not {type(text).__name__}")
    start, end = 0, len(text)
    while start < end and (text[start].isspace() or text[start] in ZERO_WIDTH):
        start += 1
    while end > start and (text[end - 1].isspace() or text[end - 1] in ZERO_WIDTH):
        end -= 1
    said = text[start:end]
    return not said or (said.isascii() and said.upper() in NO_RANGE_TEXTS)


def without_calculated_mark(tidy: str) -> str:
    """The range with Quest's " (calc)" taken off its end. The mark alone is not a range, so it stays."""
    head, tail = tidy[: -len(CALCULATED_MARK)], tidy[-len(CALCULATED_MARK) :]
    return head if tail.upper() == CALCULATED_MARK else tidy


def read_range(text: Optional[str]) -> Reference:
    """Read the reference range a lab printed. No text means the lab gave no range."""
    if text is None:
        return Reference("none")
    if not isinstance(text, str):
        raise TypeError(f"a range is text or None, not {type(text).__name__}")
    tidy = without_calculated_mark(single_spaced(text))
    if not tidy:
        return Reference("none")
    if spelling(tidy) in EXPECTED_SPELLINGS:
        return Reference("words", words=tidy.upper())
    # "<1.0 NEGATIVE": a numeric cutoff with the word the lab expects beside it. Trailing
    # expected words are stepped over in a loop and counted. This used to be one call per
    # word, and a range with about a thousand of them raised RecursionError.
    end = len(tidy)
    label: Optional[str] = None
    count = 0
    while True:
        word = _expected_word_ending(tidy, end)
        if word is None:
            break
        if label is None:
            label = word
        count += 1
        end -= len(word) + 1
    if label is None:
        return _numbers(tidy)
    if spelling(tidy[:end]) in EXPECTED_SPELLINGS:
        raise UnreadableText("an expected word may only follow a numeric range")
    reference = _numbers(without_calculated_mark(tidy[:end]))
    if reference.kind != "numeric":
        raise UnreadableText("an expected word may only follow a numeric range")
    if count > 1:
        # "<1.0 NEGATIVE NEGATIVE" and "<1.0 NEGATIVE NORMAL": which word the lab meant is a guess.
        raise UnreadableText("a range carries one expected word at most")
    return Reference("numeric", reference.span, label)


def _expected_word_ending(tidy: str, end: int) -> Optional[str]:
    """The expected word that tidy[:end] ends with after a space, or None."""
    head = tidy[:end].upper()
    for word in EXPECTED_WORDS:
        if head.endswith(" " + word):
            return word
    return None


def _numbers(tidy: str) -> Reference:
    """A range with no expected word after it: brackets, a titer, two numbers or one cutoff."""
    scan = Scanner(tidy)
    if scan.peek() in ("[", "("):
        return Reference("numeric", _bracketed(scan))
    sign = scan.take_sign(RANGE_SIGNS)
    if sign is None:
        dilution = scan.take_titer()
        if dilution is not None:
            return Reference(TITER, one_sided("<=", dilution))
        return Reference("numeric", _between(scan))
    if sign in RESULT_SIGNS:
        dilution = scan.take_titer()
        if dilution is not None:
            return Reference(TITER, one_sided(sign, dilution))
    return Reference("numeric", _cutoff(scan, sign))


def _bracketed(scan: Scanner) -> Span:
    """ "[5,17]", "(,20)" or "[200,]". A square bracket takes its end in; a missing end is open."""
    square_start = scan.take("[")
    if not square_start:
        scan.take("(")
    scan.take_space()
    low = scan.take_number(sign_apart=True)
    scan.take_space()
    if not scan.take(","):
        raise UnreadableText("a bracketed range needs a comma")
    scan.take_space()
    high = scan.take_number(sign_apart=True)
    scan.take_space()
    square_end = scan.take("]")
    if not (square_end or scan.take(")")) or not scan.done():
        raise UnreadableText("a bracketed range must close and then stop")
    if low is None and high is None:
        raise UnreadableText("a bracketed range needs at least one end")
    start = LOWEST if low is None else (under(low) if square_start else over(low))
    end = HIGHEST if high is None else (over(high) if square_end else under(high))
    return Span(start, end)


def _between(scan: Scanner) -> Span:
    """ "65 - 99": both ends are in range."""
    low = scan.take_number(sign_apart=True)
    scan.take_space()
    if low is None or not scan.take("-"):
        raise UnreadableText("not a range this app reads")
    scan.take_space()
    high = scan.take_number(sign_apart=True)
    if high is None:
        raise UnreadableText("a two-sided range needs its upper number")
    scan.take_unit()
    return Span(under(low), over(high))


def _with_or_equal(scan: Scanner, sign: str) -> str:
    """The sign with Quest's "OR =" folded in when the words come next: "<" and "OR =" make "<=".

    Raises UnreadableText when the sign has its own "=". "<= OR = 5" says "or equal" twice, no range or result in the
    sample data this repo was built from has such a form, and a sign that arrived garbled is not a reading to flag a
    member's result by.
    """
    if not scan.take_or_equal():
        return sign
    if "=" in sign:
        raise UnreadableText(f'"OR =" after {sign!r}, which has its own "="')
    return sign + "="


def _cutoff(scan: Scanner, sign: str) -> Span:
    """ "< 20", ">= 40", "=< 5" or "> OR = 40 mg/dL", read after its comparison sign."""
    scan.take_space()
    sign = _with_or_equal(scan, sign)
    number = scan.take_number(sign_apart=True)
    if number is None:
        raise UnreadableText("a cutoff needs a number")
    scan.take_unit()
    direction = "<" if "<" in sign else ">"
    return one_sided(direction + "=" if "=" in sign else direction, number)


def read_result(text: str) -> Reading:
    """Read a result as the lab printed it."""
    if not isinstance(text, str):
        raise TypeError(f"a result is text, not {type(text).__name__}")
    tidy = single_spaced(text)
    if not tidy:
        raise UnreadableText("an empty result")
    scan = Scanner(tidy)
    sign = scan.take_sign(RESULT_SIGNS)
    if sign is not None:
        number = scan.take_titer()
        if number is not None:
            return Reading(span=one_sided(sign, number), number=number, scale=TITER)
        scan.take_space()
        sign = _with_or_equal(scan, sign)
        number = scan.take_number()
        if number is None:
            raise UnreadableText("a comparison sign needs a number")
        if scan.done():
            return Reading(span=one_sided(sign, number), number=number)
        if not scan.take_space():
            raise UnreadableText("only a word may follow a censored number")
        label = tidy[scan.at :]
        if label.upper() in LAB_MARKS:
            return Reading(span=one_sided(sign, number), number=number, mark=label.upper())
        if not _is_label(label):
            raise UnreadableText("only a word may follow a censored number")
        said = spelling(label)
        if said in SOMETHING_FOUND:
            # "<20 DETECTED": the word says more than the number does, and judge goes by the word.
            return Reading(span=one_sided(sign, number), number=number, found=True)
        if said in NOTHING_FOUND:
            return Reading(span=one_sided(sign, number), number=number)
        # Any other word may be a unit or may change what the number means. The reader cannot tell.
        raise UnreadableText("a word after a censored number that this app does not know")
    if _is_ascii_letter(scan.peek()):
        if not all(_is_ascii_letter(c) or (c.isascii() and c.isdigit()) or c in RESULT_WORD_MARKS for c in tidy):
            raise UnreadableText("a result in words uses letters, digits and ( ) / + - : . only")
        words = tidy.upper()
        code = words[:-1].rstrip() if words.endswith(".") else words
        return Reading(words=words, no_result=code in NO_RESULT_CODES)
    if _is_class(tidy):
        return Reading(words=tidy)
    counts = _span_of_counts(tidy)
    if counts is not None:
        return counts
    number = scan.take_titer()
    if number is not None:
        return Reading(span=Span(under(number), over(number)), number=number, scale=TITER)
    number = scan.take_number()
    if number is None:
        raise UnreadableText("not a result this app reads")
    if scan.done():
        return Reading(span=Span(under(number), over(number)), number=number)
    digits = tidy[: scan.at]
    if scan.take_space() and tidy[scan.at :].upper() in LAB_MARKS:
        # "450 H": the number with the lab's mark beside it. judge compares the two.
        return Reading(span=Span(under(number), over(number)), number=number, mark=tidy[scan.at :].upper())
    if scan.take("+") and scan.done():
        if digits in GRADES:
            # "3+" is a step on a dipstick scale. It is not "3 or more" of the range's unit.
            return Reading(span=one_sided(">=", number), number=number, scale=GRADE)
        # "300+": the lab stopped counting at 300.
        return Reading(span=one_sided(">=", number), number=number)
    raise UnreadableText("text runs on after the number")


def _is_ascii_letter(character: str) -> bool:
    return character.isascii() and character.isalpha()


def _is_ascii_digits(text: str) -> bool:
    return text.isascii() and text.isdecimal()


def _is_class(text: str) -> bool:
    """An allergy class such as "0/1": a name on the class scale, not a ratio of two numbers."""
    left, slash, right = text.partition("/")
    return bool(slash) and _is_ascii_digits(left) and _is_ascii_digits(right)


def _span_of_counts(tidy: str) -> Optional[Reading]:
    """ "0-2" or "6 - 10": every count from the low end to the high end, or None when the text is not two counts.

    The ends are counts, never signed, censored or written with an exponent, so "-1-2", "<0-1"
    and "1-2e1" are not spans; each is left to the rest of read_result, which refuses it.
    """
    scan = Scanner(tidy)
    low = scan.take_count()
    scan.take_space()
    if low is None or not scan.take("-"):
        return None
    scan.take_space()
    high = scan.take_count()
    if high is None or not scan.done():
        return None
    if high < low:
        raise UnreadableText("a span of counts must run from its lower count to its higher one")
    return Reading(span=Span(under(low), over(high)), number=low, counted=True)


def _is_label(text: str) -> bool:
    """A word or words after a censored number, as in "<1.0 NEG" or "<0.90 NON-REACTIVE.".

    Letters, spaces and hyphens, with one period allowed at the end, so every spelling that
    `spelling` treats as one word can stand here.
    """
    body = text[:-1] if text.endswith(".") else text
    return _is_ascii_letter(body[:1]) and all(_is_ascii_letter(c) or c in " -" for c in body)


def judge(reading: Reading, reference: Reference) -> str:
    """The flag for one result. A result with no range to judge it by is never called in range."""
    if reading.no_result:
        # "TNP" is the lab saying it has no result, so no range can judge it.
        return INDETERMINATE
    if reference.kind == "none":
        return NO_RANGE
    if reading.found:
        # "<20 DETECTED": the lab's word says something was found, whatever the number is.
        return QUALITATIVE_MISMATCH if reference.words is not None else INDETERMINATE
    said = None if reading.words is None else spelling(reading.words)
    expected = None if reference.words is None else spelling(reference.words)
    if reference.kind == "words":
        if said is None:
            # "3+" against "NEGATIVE": any step on the dipstick says something was found.
            return QUALITATIVE_MISMATCH if reading.scale == GRADE and expected in NOTHING_FOUND else INDETERMINATE
        if said == expected or (said in NOTHING_FOUND and expected in NOTHING_FOUND):
            return QUALITATIVE_MATCH
        return QUALITATIVE_MISMATCH
    allowed = reference.span
    possible = reading.span
    if allowed is None:
        raise ValueError(f"a {reference.kind} range needs a span")
    if possible is None:
        # Words against a numeric cutoff. A cutoff that carries its own word ("<1.0 NEGATIVE")
        # says what a word result means. Without one, only "nothing found" has a number: zero.
        if expected is None:
            return IN_RANGE if said in NOTHING_FOUND and _zero_under_a_cutoff(reference) else INDETERMINATE
        if said in SOMETHING_FOUND:
            return QUALITATIVE_MISMATCH
        if said in NOTHING_FOUND and expected in NOTHING_FOUND:
            return QUALITATIVE_MATCH
        return INDETERMINATE
    if reading.scale != (TITER if reference.kind == TITER else PLAIN):
        # A dilution or a dipstick grade is not a number of the range's unit, and a plain
        # number is not a dilution.
        return INDETERMINATE
    if reading.counted:
        return _place_counts(possible, allowed)
    # A censored result is a stretch of possible values. It gets a flag only when the
    # whole stretch lies on one side of the range or inside it.
    if possible.end <= allowed.start:
        by_number = BELOW
    elif allowed.end <= possible.start:
        by_number = ABOVE
    elif allowed.start <= possible.start and possible.end <= allowed.end:
        by_number = IN_RANGE
    else:
        by_number = INDETERMINATE
    # The lab's own mark is never overruled by the number. Where the two disagree, the range
    # printed here may not be the one the lab judged by, so the answer is "can't tell".
    if reading.mark in MARKED_HIGH and by_number != ABOVE:
        return INDETERMINATE
    if reading.mark in MARKED_LOW and by_number != BELOW:
        return INDETERMINATE
    if reading.mark is not None and by_number == IN_RANGE:
        return INDETERMINATE
    return by_number


def _place_counts(counts: Span, allowed: Span) -> str:
    """Where a span of counts sits: above when any count is above the range, else below when any is below it.

    A span reaching past a bound reports counts past it, unlike a censored value, which is one
    unknown value and is judged only when every value it allows agrees. A span past both bounds
    is above, because a counted finding is judged by its upper limit ("< OR = 5 /HPF").
    """
    if allowed.end < counts.end:
        return ABOVE
    if counts.start < allowed.start:
        return BELOW
    return IN_RANGE


def _zero_under_a_cutoff(reference: Reference) -> bool:
    """True for a numeric range with no lower end that takes zero in: "< OR = 5 /HPF", "<20", "(,20]"."""
    span = reference.span
    return reference.kind == "numeric" and span is not None and span.start == LOWEST and over(Decimal(0)) <= span.end


def mark_disagrees(reading: Reading, reference: Reference) -> bool:
    """True when the number was placed against the range and only the lab's mark beside it disagrees.

    "5.4 H" against "4 - 6" and "450 L" against "9 - 46" are such results. "<5 H" against "4 - 6"
    is not: the censored number straddles a bound, so it was never placed.
    """
    if reading.mark is None or judge(reading, reference) != INDETERMINATE:
        return False
    return judge(replace(reading, mark=None), reference) in (ABOVE, BELOW, IN_RANGE)


def flag(result_text: str, range_text: Optional[str]) -> str:
    """The flag for a result text against a range text."""
    reference = read_range(range_text)
    return judge(read_result(result_text), reference)
