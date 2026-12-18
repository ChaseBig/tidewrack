"""Critical-value placement, the answer key's own reading of the clinical rule.

The rule: a result is critical when every value its text allows lies in a critical tier. A plain
number allows one value. A censored number allows a stretch: ">512" allows every value above 512,
so for glucose, whose priority 1 tier starts at 400, it is critical. "<20" allows every value
from zero up to 20, all of it in glucose's low priority 1 entry "[,40]", so it is critical too;
"<41" may be 40.5, which no tier covers, so it is not. When the values a text allows lie in more
than one tier, the result takes the most urgent tier any of them reaches: ">297" for glucose
allows 300 (priority 2) and 450 (priority 1), so it is priority 1.

A span of counts ("6-10") reports every count from its bottom to its top, so it is not one value
the lab could not pin down. It goes to a clinician at the most urgent tier any of its counts
reaches, on whichever side: "30-60" against glucose's low entry "[,40]" is priority 1, though 41
to 60 lies in no tier. This is the flag rule's reading of a span (oracles/results.py
_span_of_counts_side), where one count past a bound is enough.

A tiered quantity is an amount of something in a sample, and no amount is below zero
(_NO_AMOUNT_BELOW). So a text allows only values from zero up: "<0.10" allows zero up to 0.10, all
of it in a tier "[0,1)". The same fact makes a number below zero a corrupt text. A quantity that
can be negative is not modelled.

Details carry two tiers per biomarker and sex (contracts.member_app.Critical). Each tier is a flag
and a list of interval strings ("[400,]", "[,40]", "(1000,]") or answers in words ("DETECTED"). A
tier whose flag is off is empty, whatever its list still holds. An answer in words is critical
when it is the whole of a tier's word, whatever its letter case and spacing: "NOT DETECTED" is not
"DETECTED". When a biomarker's tiers list words and no interval, every other answer goes to a
clinician too, at the most urgent priority among those words and never above it, unless it is the
answer the reference range prints or a spelling of it the catalog accepts, either with or without
one closing period, or a code that says the lab has no result. The range and the accepted spellings
are the rule's own, given with it from the catalog, never the result row's. A
result is read against the details row for the member's sex when the biomarker has
one, else against the row for every sex; a row with no critical object makes nothing critical.

Where the rule cannot be applied the result still goes to a clinician, at priority 1 unless said otherwise:

- the text cannot be read ("1,437.25"), is a word or a dilution where the tiers are numbers
  ("CRITICAL", "1:80"), is a number below zero ("-500"), or allows no value from zero up ("<0"):
  cause "unreadable". A code that says the lab has no result ("TNP") holds no value and is not
  placed.
- the unit differs from the unit the tiers are written in, a missing unit included: cause
  "other_unit". No conversion is applied: none is stated.
- the code is not one the tiers are keyed by, while the name is a tiered biomarker's name, or
  while neither the code nor the name belongs to any biomarker in the catalog, so the result could
  be a tiered one renamed by the lab: cause "unknown_code". A result named by an untiered catalog
  biomarker's code or name is not placed.
- the tiers list only words, and the answer is not one of them, not an expected answer and not a
  no-result code: cause "unexpected_answer", at the most urgent priority the words are listed under.

critical_tier answers a narrower question for a reader that has only a row's critical object, such
as the results chat evaluation: which tier the values a text allows lie
in. It reads words and stretches as placement does. Where placement shows a result that only some
of its values put in a tier, critical_tier says INDETERMINATE, which its reader holds to priority 1:
"<130" against "[,120]" may be 100 or 125. With no unit, code, reference range or catalog it holds
nothing: a word no tier names, and a text that allows no amount ("<0", "-5"), are in no tier, though
placement holds the last as unreadable; a text parse_result cannot read raises ResultParseError.

This module is written apart from app/critical_tiers.py and shares no code with it. It reads text
with oracles/results.py, reads intervals with oracles/ranges.py, and decides coverage by taking
each tier away from the stretch of allowed values until nothing or something is left. The app
merges its tier spans and compares cut points.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Final, Literal, Mapping, Optional

from contracts.member_app import Critical
from oracles.ranges import Range, RangeKind, RangeParseError, parse_interval
from oracles.results import Measure, ResultParseError, is_no_result_code, parse_result

Priority = Literal[1, 2]
Cause = Literal["critical", "unreadable", "other_unit", "unknown_code", "unexpected_answer", "desk_error"]
PRIORITIES: tuple[Priority, ...] = (1, 2)
# critical_tier's answer for a result some of whose values lie in a tier and some in none.
INDETERMINATE: Final = "indeterminate"
# A tier's entries by priority; a tier whose flag is off has none.
TierEntries = Mapping[Priority, tuple[str, ...]]
# The label of the details row that serves a member of either sex.
EVERY_SEX = "All"

# (low, high, low inclusive, high inclusive): a stretch of values, as oracles.results.Result.interval gives it.
Stretch = tuple[float, float, bool, bool]
# No amount of a substance in a sample is below this.
_NO_AMOUNT_BELOW = 0.0


@dataclass(frozen=True)
class Placement:
    tier: Priority
    cause: Cause


@dataclass(frozen=True)
class CriticalRule:
    """One biomarker's critical tiers, with the unit the interval entries are written in, the reference range's text and the
    other spellings of the range's answer the catalog accepts."""

    code: str
    name: str
    unit: Optional[str]
    priority1: tuple[str, ...]
    priority2: tuple[str, ...]
    reference_range: Optional[str] = None
    accepted_answers: tuple[str, ...] = ()

    @classmethod
    def from_critical(cls, code: str, name: str, unit: Optional[str], critical: Critical, reference_range: Optional[str],
                      accepted_answers: tuple[str, ...] = ()) -> CriticalRule:
        tiers = _enabled_entries(critical)
        return cls(code, name, unit, tiers[1], tiers[2], reference_range, accepted_answers)

    def entries(self, tier: Priority) -> tuple[str, ...]:
        return self.priority1 if tier == 1 else self.priority2

    @property
    def tiers(self) -> TierEntries:
        return {tier: self.entries(tier) for tier in PRIORITIES}

    @property
    def has_a_tier(self) -> bool:
        return bool(self.priority1 or self.priority2)


# Rules by lab code, then by the sex label of the details row each was read from ("All", "Male", "Female").
Rules = Mapping[str, Mapping[str, CriticalRule]]


def _enabled_entries(critical: Critical) -> TierEntries:
    """The entries of each tier. A tier whose flag is off is empty, whatever entries it lists."""
    return {1: tuple(critical.priority1Range or ()) if critical.isPriority1 else (),
            2: tuple(critical.priority2Range or ()) if critical.isPriority2 else ()}


def _interval(entry: str) -> Optional[Range]:
    """The entry as an interval, or None when it is an answer in words."""
    try:
        return parse_interval(entry)
    except RangeParseError:
        return None


def _stretch_of(rng: Range) -> Stretch:
    return rng.low, rng.high, rng.low_inclusive, rng.high_inclusive


def _is_empty(piece: Stretch) -> bool:
    low, high, low_in, high_in = piece
    return low > high or (low == high and not (low_in and high_in))


def _both(piece: Stretch, other: Stretch) -> Stretch:
    """The values in both stretches, possibly none (see _is_empty)."""
    low, high, low_in, high_in = piece
    o_low, o_high, o_low_in, o_high_in = other
    lowest = max(low, o_low)
    highest = min(high, o_high)
    lowest_in = (low_in or lowest != low) and (o_low_in or lowest != o_low)
    highest_in = (high_in or highest != high) and (o_high_in or highest != o_high)
    return lowest, highest, lowest_in, highest_in


def _minus(piece: Stretch, cut: Stretch) -> list[Stretch]:
    """What is left of `piece` once the values of `cut` are taken out: the part below it and the part above it."""
    c_low, c_high, c_low_in, c_high_in = cut
    below = _both(piece, (-math.inf, c_low, False, not c_low_in))
    above = _both(piece, (c_high, math.inf, not c_high_in, False))
    return [part for part in (below, above) if not _is_empty(part)]


def _covered(allowed: Stretch, tiers: list[Stretch]) -> bool:
    """True when every value of `allowed` lies in one of `tiers`."""
    left = [allowed]
    for tier in tiers:
        left = [rest for piece in left for rest in _minus(piece, tier)]
    return not left


def _meets(allowed: Stretch, tier: Stretch) -> bool:
    """True when some value lies in both."""
    return not _is_empty(_both(allowed, tier))


def _possible_amounts(allowed: Stretch) -> Stretch:
    """The values of `allowed` that an amount can be: those from _NO_AMOUNT_BELOW up, possibly none (see _is_empty)."""
    low, high, _, high_in = allowed
    return allowed if low >= _NO_AMOUNT_BELOW else (_NO_AMOUNT_BELOW, high, True, high_in)


def _numeric_tiers(entries: TierEntries) -> dict[Priority, list[Stretch]]:
    tiers: dict[Priority, list[Stretch]] = {}
    for tier in PRIORITIES:
        tiers[tier] = [_stretch_of(rng) for rng in map(_interval, entries[tier]) if rng is not None and rng.kind is RangeKind.NUMERIC]
    return tiers


def _said(text: str) -> str:
    return " ".join(text.split()).casefold()


def _word_tier(text: str, entries: TierEntries) -> Optional[Priority]:
    for tier in PRIORITIES:
        if any(_interval(entry) is None and _said(entry) == _said(text) for entry in entries[tier]):
            return tier
    return None


def _only_words(rule: CriticalRule) -> bool:
    entries = rule.priority1 + rule.priority2
    return bool(entries) and all(_interval(entry) is None for entry in entries)


def _expected_or_no_result(text: str, rule: CriticalRule) -> bool:
    said = _said(text)
    expected = {_said(answer) for answer in (rule.reference_range or "", *rule.accepted_answers)} - {""}
    unpunctuated = said[:-1].rstrip() if said.endswith(".") else said
    return unpunctuated in expected or is_no_result_code(said.upper())


def _first_word_tier(rule: CriticalRule) -> Priority:
    """The most urgent priority the rule lists a word under."""
    return next(tier for tier in PRIORITIES if rule.entries(tier))


def _same_unit(unit: Optional[str], rule: CriticalRule) -> bool:
    return (unit or "").strip() == (rule.unit or "").strip()


def _most_urgent_met(allowed: Stretch, tiers: dict[Priority, list[Stretch]]) -> Optional[Priority]:
    """The most urgent tier any allowed value meets, or None when none does."""
    return next((tier for tier in PRIORITIES if any(_meets(allowed, piece) for piece in tiers[tier])), None)


def _numeric_tier(counted: bool, allowed: Stretch, tiers: dict[Priority, list[Stretch]]) -> Optional[Priority]:
    """A span of counts (`counted`) takes the most urgent tier any of its counts meets. Any other text is one value: it takes a
    tier only when every value it allows is covered."""
    if counted:
        return _most_urgent_met(allowed, tiers)
    if not _covered(allowed, [piece for pieces in tiers.values() for piece in pieces]):
        return None
    return _most_urgent_met(allowed, tiers)


def placement(text: str, unit: Optional[str], rule: CriticalRule) -> Optional[Placement]:
    """Where a finished result of a tiered biomarker goes: its tier and why, or None when it is shown at once."""
    if not isinstance(text, str):
        raise TypeError(f"text must be a str, got {type(text).__name__}")
    word = _word_tier(text, rule.tiers)
    if word is not None:
        return Placement(word, "critical")
    if _only_words(rule):
        return None if _expected_or_no_result(text, rule) else Placement(_first_word_tier(rule), "unexpected_answer")
    numeric = _numeric_tiers(rule.tiers)
    if not any(numeric.values()):
        return None
    try:
        parsed = parse_result(text)
    except ResultParseError:
        return Placement(1, "unreadable")
    if parsed.text is not None and is_no_result_code(parsed.text):
        return None
    if parsed.value is None or parsed.measure is not Measure.AMOUNT or parsed.value < _NO_AMOUNT_BELOW:
        return Placement(1, "unreadable")
    allowed = _possible_amounts(parsed.interval)
    if _is_empty(allowed):
        return Placement(1, "unreadable")
    if not _same_unit(unit, rule):
        return Placement(1, "other_unit")
    tier = _numeric_tier(parsed.span_top is not None, allowed, numeric)
    return None if tier is None else Placement(tier, "critical")


def critical_tier(test_result: Optional[str], critical: Optional[Critical]) -> Priority | Literal["indeterminate"] | None:
    """The tier the values the result allows lie in, INDETERMINATE when some lie in a tier and some in none, None when none
    does or the result is pending. Raises ResultParseError for a text that is no tier's word and no readable result."""
    if test_result is None or critical is None:
        return None
    if not isinstance(test_result, str):
        raise TypeError(f"test_result must be a str or None, got {type(test_result).__name__}")
    entries = _enabled_entries(critical)
    word = _word_tier(test_result, entries)
    if word is not None:
        return word
    parsed = parse_result(test_result)
    if parsed.value is None or parsed.measure is not Measure.AMOUNT:
        return None
    allowed, numeric = _possible_amounts(parsed.interval), _numeric_tiers(entries)
    if _is_empty(allowed):
        return None
    tier = _numeric_tier(parsed.span_top is not None, allowed, numeric)
    if tier is not None:
        return tier
    return INDETERMINATE if any(_meets(allowed, piece) for pieces in numeric.values() for piece in pieces) else None


def rule_for(code: str, sex: str, rules: Rules) -> Optional[CriticalRule]:
    """The rule a member of `sex` ("Male", "Female") is read against: the row for that sex, else the row for every sex, else None."""
    rows = rules.get(code.strip(), {})
    return rows[sex] if sex in rows else rows.get(EVERY_SEX)


def placement_by_code(code: str, name: str, text: str, unit: Optional[str], sex: str, rules: Rules, catalog: Mapping[str, str]) -> Optional[Placement]:
    """placement() for the rule the result's code and the member's sex name. `catalog` maps the code of every biomarker the catalog lists to its name.

    A code with a rule for another sex only is not placed. A code no rule has is held when the name is a tiered biomarker's
    for any sex, or when neither the code nor the name is in the catalog."""
    if code.strip() in rules:
        rule = rule_for(code, sex, rules)
        return None if rule is None else placement(text, unit, rule)
    tiered = {_said(rule.name) for rows in rules.values() for rule in rows.values() if rule.has_a_tier}
    if _said(name) in tiered:
        return Placement(1, "unknown_code")
    named = code.strip() in {known.strip() for known in catalog} or _said(name) in {_said(known) for known in catalog.values()}
    return None if named else Placement(1, "unknown_code")
