"""The app's own placement of a lab result in a critical tier: the rule that decides what is held.

The clinical rule: a result is critical when every value its text allows lies in a critical tier.
A plain number allows one value. A censored number allows a stretch: ">512" allows every value
above 512, which for glucose (priority 1 from 400) is all critical, so it is held. "<20" allows
every value from zero up to 20, all of it in the low side of glucose's priority 1 ("[,40]"), so it
is held too; "<41" may be 40.5, which no tier covers, so it is shown. When the values allowed
reach more than one tier, the result takes the most urgent of them: ">297" for glucose allows 300
(priority 2) and 450 (priority 1), so it is priority 1.

A span of counts ("0-2", "6 - 10") is not one unknown value: it reports counts from its low end to
its high end. It is held at the most urgent tier any of its counts lies in, on either side, so
"30-60" against glucose's "[,40]" is priority 1 though 41 to 60 is in no tier. The flag rule in
app/flagging.py reads a span the same way: any count past a bound counts.

Every tiered quantity is taken to be a concentration, which is never below LEAST_CONCENTRATION
(zero). Two rules rest on that one value, both in possible_values: a printed number below it is a
corrupt text, and a censored text allows nothing below it, so "<0.10" allows zero up to 0.10 and
lies wholly in a tier "[0,1)". A quantity that can be negative (a base excess) is not modelled:
given a tier that starts below zero, its negative results are held as unreadable.

The tiers come from the biomarker details payload: per biomarker and sex, a priority 1 and a
priority 2 flag, each with a list of bracketed intervals ("[400,]", "[250,400)", "[,40]" for a low
side, "(1000,]" for an open end) or answers in words ("DETECTED"). A list beside a flag that is off
states nothing. An answer in words is critical when it is the whole of a tier's word, in any letter
case and spacing: "NOT DETECTED" is not "DETECTED". Where the tiers are words only, any other answer
is held too, at the most urgent priority the biomarker's word tiers reach and never above it, unless
it is an expected answer with or without one closing period, or a code that says the lab has no
result: an infectious-disease answer nobody can place must not reach a member unreviewed. The
expected answers are the catalog range's for the member's sex and the spellings of it the catalog
accepts (Biomarker.accepted_answers), never the feed row's range, so a row cannot make its own
answer expected by printing it as the range. A member is read against the row for their sex
when the biomarker has one, else against the row for every sex; a biomarker whose only critical
object is on the other sex's row holds nothing for them. PRIORITIES below is the one place the set
of priorities is written.
The unit the intervals are written in is the catalog's unit for the biomarker. The biomarker is
found by its lab code (questBiomarkerId, the key the details rows use) or by its name. A code
is compared with spaces trimmed, and a name single-spaced and casefolded, as the tier entries are.

Where the rule cannot be applied, the result is still held, at priority 1 unless said otherwise, with the cause:

- unreadable: the reader refuses the text ("1,437.25", "450 mg/dL"), the text is a word, a titer
  or a dipstick grade where the tiers are numbers ("CRITICAL", "1:80", "inf"), the number is below
  zero ("-500"), or the text allows no value from zero up ("<0"): no concentration is negative, so
  such a text is a corrupt value. A code that says the lab has no result ("TNP") carries no value
  and is not held.
- other_unit: the unit differs from the catalog's unit, a missing unit included. No conversion is
  applied, because none is stated with a source here.
- unknown_code: the code is not one the tiers are keyed by, and either the name is a tiered
  biomarker's, or neither the code nor the name is any catalog biomarker's. A result the app
  cannot name could be a tiered biomarker under a code and a name the lab changed ("Glucose,
  Serum" under code 483), so it is held. A code or a name of an untiered catalog biomarker is shown.
- unexpected_answer: the tiers are words only, and the answer is none of them, not an expected
  answer and not a no-result code ("POSITIVE" or "DETECTED." against the tier "DETECTED" and the
  range "NOT DETECTED"). It may be any of the tier's words written another way, so it waits as long
  as the most urgent of them would, and no longer: priority 2 for a biomarker whose words are all
  priority 2.

app/escalation.py adds a fourth, desk_error, when placing the result raises.

This module imports nothing from oracles/. Here a value is read by app.flagging's reader into a
span between two cuts, the tier spans are merged, and the result span must fit inside one merged
span. The answer key, oracles/critical.py, reads floats with its own parser and takes each tier
away from the result's interval until nothing is left.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
from typing import Any, Collection, Iterable, Literal, Mapping, Optional, Union

from app.flagging import PLAIN, Span, UnreadableText, over, read_range, read_result, single_spaced, under
from contracts.member_app import BiomarkerDetail, Critical
from generator.catalog import Biomarker, Sex

Priority = Literal[1, 2]
PRIORITIES: tuple[Priority, ...] = (1, 2)
Cause = Literal["critical", "unreadable", "other_unit", "unknown_code", "unexpected_answer", "desk_error"]
CRITICAL: Cause = "critical"
UNREADABLE: Cause = "unreadable"
OTHER_UNIT: Cause = "other_unit"
UNKNOWN_CODE: Cause = "unknown_code"
UNEXPECTED_ANSWER: Cause = "unexpected_answer"
DESK_ERROR: Cause = "desk_error"
ALL_SEXES = "All"
# Every tiered quantity is a concentration, and no concentration is below this.
LEAST_CONCENTRATION = Decimal(0)
# One tier entry as the app keeps it: the numbers of an interval, or an answer in words, single-spaced and casefolded.
Entry = Union[Span, str]


def interval_span(entry: str) -> Span:
    """The numbers a bracketed tier entry covers. Raises ValueError naming the entry when it is not one."""
    try:
        reference = read_range(entry)
    except UnreadableText as exc:
        raise ValueError(f"critical tier entry {entry!r} is not an interval: {exc}") from exc
    if reference.kind != "numeric" or reference.span is None:
        raise ValueError(f"critical tier entry {entry!r} is not a numeric interval")
    return reference.span


def code_key(code: str) -> str:
    return code.strip()


def name_key(name: str) -> str:
    return single_spaced(name).casefold()


def read_entry(entry: str) -> Entry:
    """An interval is read once, when the tiers load, so a broken one fails there and not when a critical value arrives."""
    tidy = single_spaced(entry)
    return interval_span(tidy) if tidy.startswith(("[", "(")) else tidy.casefold()


@dataclass(frozen=True)
class Tiers:
    """One biomarker's critical entries for one sex, read. A disabled tier has no entries."""

    priority1: tuple[Entry, ...]
    priority2: tuple[Entry, ...]

    @classmethod
    def read(cls, priority1: Iterable[str], priority2: Iterable[str]) -> Tiers:
        return cls(tuple(map(read_entry, priority1)), tuple(map(read_entry, priority2)))

    def entries(self, tier: Priority) -> tuple[Entry, ...]:
        return self.priority1 if tier == 1 else self.priority2

    def spans(self, tier: Priority) -> list[Span]:
        return [entry for entry in self.entries(tier) if isinstance(entry, Span)]

    @property
    def numeric(self) -> bool:
        return any(self.spans(tier) for tier in PRIORITIES)

    @property
    def in_words(self) -> bool:
        """Every entry is an answer in words, and there is at least one."""
        entries = self.priority1 + self.priority2
        return bool(entries) and not any(isinstance(entry, Span) for entry in entries)


@dataclass(frozen=True)
class Placement:
    tier: Priority
    cause: Cause


def _merged(spans: Iterable[Span]) -> list[Span]:
    """The spans joined wherever they touch or overlap, lowest first."""
    merged: list[Span] = []
    for span in sorted(spans, key=lambda s: s.start):
        if merged and span.start <= merged[-1].end:
            merged[-1] = Span(merged[-1].start, max(merged[-1].end, span.end))
        else:
            merged.append(span)
    return merged


def _overlap(a: Span, b: Span) -> bool:
    return a.start < b.end and b.start < a.end


def _most_urgent_reached(values: Span, tiers: Tiers) -> Optional[Priority]:
    """The most urgent tier any of the values lies in, or None when none does."""
    return next((tier for tier in PRIORITIES if any(_overlap(values, span) for span in tiers.spans(tier))), None)


def tier_of(allowed: Span, tiers: Tiers) -> Optional[Priority]:
    """The most urgent tier the allowed values reach, when every one of them lies in some tier; else None."""
    every = [span for tier in PRIORITIES for span in tiers.spans(tier)]
    if not any(whole.start <= allowed.start and allowed.end <= whole.end for whole in _merged(every)):
        return None
    return _most_urgent_reached(allowed, tiers)


def possible_values(number: Decimal, printed: Span) -> Optional[Span]:
    """The values the text allows that a concentration can take: `printed` from LEAST_CONCENTRATION up.

    None for a corrupt text: its number is below LEAST_CONCENTRATION ("-500", ">-5"), or nothing it allows is at or above it ("<0")."""
    if number < LEAST_CONCENTRATION:
        return None
    start = max(printed.start, under(LEAST_CONCENTRATION))
    return Span(start, printed.end) if start < printed.end else None


def _same_unit(unit: Optional[str], tier_unit: Optional[str]) -> bool:
    return (unit or "").strip() == (tier_unit or "").strip()


def _says_no_result(text: str) -> bool:
    try:
        return read_result(text).no_result
    except UnreadableText:
        return False


def _unlisted_answer(text: str, said: str, expected_answers: Collection[str], tiers: Tiers, faults: frozenset[str]) -> Optional[Placement]:
    """Where an answer goes that no word tier names: shown when it is an expected answer, with or without one closing period,
    or a no-result code; else held at the most urgent priority the biomarker's words reach."""
    if said.removesuffix(".").rstrip() in expected_answers or _says_no_result(text):
        return None
    if "critical_unexpected_answer_shown" in faults:
        return None  # variant selected by LRD_FAULTS: an answer no tier names is shown, as the list is all the app knows
    return Placement(min(tier for tier in PRIORITIES if tiers.entries(tier)), UNEXPECTED_ANSWER)


def place(
    text: str, unit: Optional[str], tiers: Tiers, tier_unit: Optional[str], faults: frozenset[str] = frozenset(), expected_answers: Collection[str] = frozenset()
) -> Optional[Placement]:
    """The result's critical tier and why, or None when the member may see it at once.

    `expected_answers` are the reference range's own answer and the spellings of it the catalog accepts, single-spaced and
    casefolded; with none, every answer word tiers do not name is held."""
    said = single_spaced(text).casefold()
    for word_tier in PRIORITIES:
        if said in tiers.entries(word_tier):
            return Placement(word_tier, CRITICAL)
    if tiers.in_words:
        return _unlisted_answer(text, said, expected_answers, tiers, faults)
    if not tiers.numeric:
        return None
    try:
        reading = read_result(text)
    except UnreadableText:
        return Placement(1, UNREADABLE)
    if reading.no_result:
        return None
    if reading.span is None or reading.number is None or reading.scale != PLAIN:
        return Placement(1, UNREADABLE)
    allowed = possible_values(reading.number, reading.span)
    if allowed is None:
        return Placement(1, UNREADABLE)
    if not _same_unit(unit, tier_unit):
        return Placement(1, OTHER_UNIT)
    # A plain number reads as the one-point span from just under it to just over it; a span that is neither it nor counts is censored.
    censored = not reading.counted and reading.span != Span(under(reading.number), over(reading.number))
    if "critical_censored_not_placed" in faults and censored:
        return None  # variant selected by LRD_FAULTS: a censored value is in no tier
    # A span reports each of its counts, so its most severe count decides; a censored text is one value, held only when all it allows is critical.
    reached = _most_urgent_reached(allowed, tiers) if reading.counted else tier_of(allowed, tiers)
    return None if reached is None else Placement(reached, CRITICAL)


def _entries(critical: Critical, tier: Priority) -> list[str]:
    enabled = critical.isPriority1 if tier == 1 else critical.isPriority2
    listed = critical.priority1Range if tier == 1 else critical.priority2Range
    return list(listed or ()) if enabled else []


@dataclass(frozen=True)
class CriticalRule:
    """One biomarker's tiers by sex, the unit its intervals are written in, and its expected answers by member sex."""

    unit: Optional[str]
    by_sex: Mapping[str, Tiers]
    expected_answers: Mapping[str, frozenset[str]]

    def tiers_for(self, sex: str) -> Optional[Tiers]:
        """The tiers for a sex ("Male", "Female"), or the ones for every sex, or None."""
        return self.by_sex.get(sex) or self.by_sex.get(ALL_SEXES)


def expected_answers(biomarker: Biomarker) -> dict[str, frozenset[str]]:
    """For each member sex ("Male", "Female"): the catalog range for that sex and the catalog's accepted answers, single-spaced
    and casefolded. A blank range expects nothing."""
    accepted = {name_key(answer) for answer in biomarker.accepted_answers}
    return {sex.value.title(): frozenset({name_key(biomarker.range_text_for(sex)), *accepted} - {""}) for sex in Sex}


class TierBook:
    """Critical rules by lab code, read once from the details payload and the catalog."""

    def __init__(self, details: Iterable[BiomarkerDetail], catalog: Iterable[Biomarker]) -> None:
        biomarkers = list(catalog)
        by_id = {b.catalog_id: b for b in biomarkers}
        tiers: dict[str, dict[str, Tiers]] = {}
        tiered: dict[str, Biomarker] = {}
        names: set[str] = set()
        for row in details:
            if row.critical is None:
                continue
            biomarker = by_id.get(row.biomarkerId)
            if biomarker is None:
                raise ValueError(f"details row {row.id!r} names a biomarker the catalog does not list")
            read = Tiers.read(_entries(row.critical, 1), _entries(row.critical, 2))
            if read.priority1 or read.priority2:
                tiers.setdefault(biomarker.quest_code, {})[row.sex] = read
                tiered[biomarker.quest_code] = biomarker
                names.add(name_key(biomarker.name))
        self._rules = {code: CriticalRule(tiered[code].unit, by_sex, expected_answers(tiered[code])) for code, by_sex in tiers.items()}
        self._tiered_names = frozenset(names)
        self._catalog_codes = frozenset(code_key(b.quest_code) for b in biomarkers)
        self._catalog_names = frozenset(name_key(b.name) for b in biomarkers)
        # Every member read places every shown result. A placement depends only on these strings, so it is kept.
        self._placed = lru_cache(maxsize=4096)(self._place_text)

    def place(self, values: Mapping[str, Any], sex: str, faults: frozenset[str] = frozenset()) -> Optional[Placement]:
        """Where one version of a result goes, from its feed fields; None when the member may see it at once.

        A pending version (no text) is not placed."""
        text = values.get("testResult")
        if text is None:
            return None
        return self._placed(str(values.get("questBiomarkerId") or ""), str(values.get("biomarkerName") or ""), str(text), values.get("measurementUnits"), sex, faults)

    def _place_text(self, code: str, name: str, text: str, unit: Optional[str], sex: str, faults: frozenset[str]) -> Optional[Placement]:
        rule = self._rules.get(code_key(code))
        if rule is None:
            return Placement(1, UNKNOWN_CODE) if self._may_be_tiered(code, name) else None
        tiers = rule.tiers_for(sex)
        return None if tiers is None else place(text, unit, tiers, rule.unit, faults, rule.expected_answers.get(sex, frozenset()))

    def _may_be_tiered(self, code: str, name: str) -> bool:
        """For a code no tier is keyed by: the name is a tiered biomarker's, or nothing names the result as any catalog biomarker."""
        if name_key(name) in self._tiered_names:
            return True
        return code_key(code) not in self._catalog_codes and name_key(name) not in self._catalog_names
