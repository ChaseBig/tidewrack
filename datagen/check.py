"""Checks on generated data: it must fit the schema and must not copy sample values."""

from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from enum import Enum
from functools import lru_cache
from itertools import combinations
from typing import Any, Callable, Iterable, Iterator, Mapping, Optional

from datagen.infer import catalog_name_paths, is_personal, json_type, string_format
from datagen.shapes import CENSORED, NUMBER, WORD, exception_for, out_of_range, shape_of


def conforms(value: Any, node: dict[str, Any], path: str = "$") -> list[str]:
    """Ways a value breaks its schema node. Empty means it conforms."""
    problems: list[str] = []
    kind = json_type(value)
    if kind == "null":
        if node.get("type") != "null" and "null_rate" not in node:
            problems.append(f"{path}: null where the samples never had null")
        return problems
    if kind != node.get("type"):
        return [f"{path}: {kind} where schema says {node.get('type')}"]
    if kind == "object":
        problems += _object_problems(value, node, path)
    elif kind == "array":
        if not node.get("min_items", 0) <= len(value) <= node.get("max_items", len(value)):
            problems.append(f"{path}: {len(value)} items outside {node.get('min_items')}-{node.get('max_items')}")
        for item in value:
            problems += conforms(item, node.get("items", {}), path + "[]")
    elif kind == "string" and not node.get("pii"):
        problems += _string_problems(value, node, path)
    elif kind == "number" and not node.get("pii"):
        if not node.get("min", value) <= value <= node.get("max", value):
            problems.append(f"{path}: {value} outside {node.get('min')}-{node.get('max')}")
    return problems


def _object_problems(value: dict[str, Any], node: dict[str, Any], path: str) -> list[str]:
    problems: list[str] = []
    fields = node.get("fields", {})
    for name in value:
        if name not in fields:
            problems.append(f"{path}.{name}: field not in schema")
    for name, child in fields.items():
        if name in value:
            problems += conforms(value[name], child, f"{path}.{name}")
        elif child.get("presence", 1) >= 1:
            problems.append(f"{path}.{name}: required field missing")
    for group in node.get("null_together", []):
        nulls = {value[name] is None for name in group if name in value}
        if len(nulls) > 1:
            problems.append(f"{path}: {', '.join(group)} must be null together, and only some are")
    for rule in node.get("out_of_range", []):
        problems += _flag_problems(value, rule, path)
    catalog = node.get("catalog")
    if catalog and not _in_catalog(value, catalog):
        problems.append(f"{path}: {', '.join(catalog['fields'])} together are not a combination the samples show")
    return problems


def _flag_problems(row: dict[str, Any], rule: dict[str, Any], path: str) -> list[str]:
    """A flag that disagrees with the rule where no exception with that flag fits the row, or that follows the rule where an
    exception fits the row and every sample row it applies to carries its flag: the samples never show the rule's flag there."""
    flag = row.get(rule["flag"])
    call = out_of_range(row.get(rule["value"]), row.get(rule["range"]))
    if call is None or not isinstance(flag, bool):
        return []
    side = "outside" if call else "inside"
    if flag != call and exception_for(row, rule, flag) is None:
        return [f"{path}: {rule['flag']} is {flag} while {rule['value']} is {side} {rule['range']}"]
    always = exception_for(row, rule, not flag) if flag == call else None
    if always is not None and always["rows"] == always["of"]:
        judged = always.get("side") or side
        return [f"{path}: {rule['flag']} is {flag}, where every sample row of this kind with {rule['value']} {judged} {rule['range']} has {not flag}"]
    return []


def _in_catalog(value: dict[str, Any], catalog: dict[str, Any]) -> bool:
    held = {name: value.get(name) for name in catalog["fields"]}
    return any(entry["values"] == held for entry in catalog["entries"])


def _string_problems(value: str, node: dict[str, Any], path: str) -> list[str]:
    if "enum" in node:
        return [] if value in node["enum"] else [f"{path}: {value!r} not in enum"]
    if "shapes" in node:
        shape = shape_of(value, set(node["shapes"].get(WORD, {}).get("words", [])))
        return [] if shape in node["shapes"] else [f"{path}: {value!r} is a {shape}, a shape the samples never show"]
    if node.get("format") not in (None, "text") and string_format(value) != node["format"]:
        return [f"{path}: {value!r} is not {node['format']}"]
    return []


# The leak rule's numbers. Each was measured on seeds 0 to 30 of `make datagen-demo` (20
# documents each), the samples being this repo's five seeded members.
#
# A sample value shorter than this, once normalized, is never reported: values of 1 to 3
# characters ("100", "16") turn up inside drawn numbers and ids by chance.
MIN_LEAK_LENGTH = 4
# A sample value of digits only, shorter than this, counts only where no other digit
# touches it: a zip code "68508" inside a drawn lab code "92568508" is chance, not a copy.
# Seven digits is a phone number without its area code, so "+15550100" still holds one.
DIGITS_ANYWHERE = 7
# A generated object holding this many of one sample object's member-specific values, under
# any keys, is a copied row. Counting every value of a row, 3 gave 94,493 false reports once
# generation copied catalog values; counting member-specific values, 2 and 3 gave none. 3 is
# kept from an earlier rule (every value counted, keys matched), where 2 matched a drawn result
# and its drawn range to a sample row's pair 14 times.
ROW_FIELDS = 3

# Day 0 of a spreadsheet's serial days: Excel and Google Sheets count from it.
SERIAL_DAY_ZERO = date(1899, 12, 30)
# A personal identifier of this many characters or more, once normalized and holding a digit,
# is also found one character off: changed, added or dropped. The patient id and the
# confirmation code with a digit changed were missed (attempts 75 and 76).
NEAR_LENGTH = 7

COMPARED_AS = "letters and digits after NFKC and case folding; a zoned time in UTC; 07/08/2026 and Jul 8, 2026 as 2026-07-08; 27.50 as 27.5"

_ZONED_TIME = re.compile(r"\d{4}-\d{2}-\d{2}[t ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:z|[+-]\d{2}:?\d{2})")
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_MONTH = rf"({'|'.join(_MONTHS)})[a-z]*\.?"
_MONTH_NAME_FIRST = re.compile(rf"\b{_MONTH}\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})\b")
_DAY_BEFORE_MONTH_NAME = re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?[\s-]+{_MONTH},?[\s-]+(\d{{4}})\b")
_US_DATE = re.compile(r"(?<!\d)(\d{1,2})/(\d{1,2})/(\d{4})(?!\d)")
_TRAILING_ZEROS = re.compile(r"(?<=\d)\.(\d*?)0+(?!\d)")
_PREFIXED_ID = re.compile(r"^[^\W\d_]+(\d+)$")


@dataclass(frozen=True)
class Leak:
    """Sample values found in the output: one value protected alone, the member-specific values of one sample row, or a personal identifier one character off.

    ``values`` holds them as the sample wrote them, ``sample_fields`` the fields they sat
    under, ``path`` where in generated document ``document`` they turned up.
    """

    values: tuple[str, ...]
    sample_fields: tuple[str, ...]
    document: int
    path: str
    row: bool = False
    near: bool = False


@dataclass(frozen=True)
class _Letters:
    """Text reduced to its letters and digits, with the places a separator, and among them a decimal point, was dropped."""

    chars: str
    breaks: frozenset[int]
    decimal_points: frozenset[int]


def _in_utc(match: re.Match[str]) -> str:
    """A time with a zone rewritten in UTC; left as written when it is not a real time (month 13)."""
    try:
        moment = datetime.fromisoformat(match[0].upper())
    except ValueError:
        return match[0]
    return f"{moment.astimezone(timezone.utc):%Y-%m-%dt%H:%M:%Sz}"


def _digits_of_day(year: str, month: int, day: str) -> str:
    return f"{year}{month:02d}{int(day):02d}"


def _canonical(text: str) -> str:
    """The text as the leak check compares it, before separators go: see COMPARED_AS."""
    text = unicodedata.normalize("NFKC", text).casefold()
    text = _ZONED_TIME.sub(_in_utc, text)
    text = _MONTH_NAME_FIRST.sub(lambda m: _digits_of_day(m[3], _MONTHS.index(m[1]) + 1, m[2]), text)
    text = _DAY_BEFORE_MONTH_NAME.sub(lambda m: _digits_of_day(m[3], _MONTHS.index(m[2]) + 1, m[1]), text)
    text = _US_DATE.sub(lambda m: _digits_of_day(m[3], int(m[1]), m[2]), text)
    return _TRAILING_ZEROS.sub(lambda m: f".{m[1]}" if m[1] else "", text)


# Generated documents repeat most of their strings (names, units, enum values), so each is reduced once.
@lru_cache(maxsize=1 << 16)
def _letters(text: str) -> _Letters:
    canonical = _canonical(text)
    kept: list[str] = []
    breaks: set[int] = set()
    decimal_points: set[int] = set()
    for at, char in enumerate(canonical):
        if char.isalnum():
            kept.append(char)
            continue
        breaks.add(len(kept))
        if char == "." and 0 < at < len(canonical) - 1 and canonical[at - 1].isdigit() and canonical[at + 1].isdigit():
            decimal_points.add(len(kept))
    return _Letters("".join(kept), frozenset(breaks), frozenset(decimal_points))


def normalize(text: str) -> str:
    """The text as the leak check compares it: see COMPARED_AS."""
    return _letters(text).chars


def declared_values(schema: Mapping[str, Any], hints: Optional[Mapping[str, Mapping[str, Any]]] = None) -> set[str]:
    """Every enum value and inferred result word in a schema and its hints: values the generator is told it may emit."""
    found: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, Mapping):
            for listed in (node.get("enum"), node.get("words")):
                if isinstance(listed, list):
                    found.update(str(v) for v in listed if v is not None and not isinstance(v, (dict, list)))
            for child in node.values():
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(schema)
    walk(hints)
    return found


def _is_scalar(value: Any) -> bool:
    """A string or a number. Booleans and nulls carry nothing to copy."""
    return value is not None and not isinstance(value, (bool, dict, list))


def _scalars(value: Any, path: str = "$", key: str = "") -> Iterator[tuple[str, str, Any]]:
    """(path, key, value) for every string or number."""
    if isinstance(value, dict):
        for k, v in value.items():
            yield from _scalars(v, f"{path}.{k}", k)
    elif isinstance(value, list):
        for i, item in enumerate(value):
            yield from _scalars(item, f"{path}[{i}]", key)
    elif _is_scalar(value):
        yield path, key, value


def _embedded_json(text: str) -> Any:
    """The object or array a string holds as JSON, or None."""
    stripped = text.strip()
    if not stripped.startswith(("{", "[")):
        return None
    try:
        return json.loads(stripped)
    except ValueError:
        return None


def _objects(value: Any, path: str = "$") -> Iterator[tuple[str, dict[str, Any]]]:
    """(path, object) for every object, outermost first, including objects written as JSON inside a string."""
    if isinstance(value, dict):
        yield path, value
        for k, v in value.items():
            yield from _objects(v, f"{path}.{k}")
    elif isinstance(value, list):
        for i, item in enumerate(value):
            yield from _objects(item, f"{path}[{i}]")
    elif isinstance(value, str):
        embedded = _embedded_json(value)
        if embedded is not None:
            yield from _objects(embedded, f"{path}(json)")


def _is_number(value: Any) -> bool:
    """A JSON number, or text that is a number or a censored number ("<20"): what a generator drawing in a range writes."""
    return isinstance(value, (int, float)) or shape_of(str(value)) in (NUMBER, CENSORED)


def _moment(text: str) -> Optional[datetime]:
    """A sample date or time as a datetime, in UTC when it has a zone; None when it does not parse."""
    try:
        moment = datetime.fromisoformat(text.strip())
    except ValueError:
        return None
    return moment.astimezone(timezone.utc) if moment.tzinfo else moment


def date_forms(text: str) -> list[str]:
    """Other ways a sample date is written, normalized and found anywhere: its day, its day written day first, and for a time with a zone, its Unix seconds.

    "2026-07-15T23:50:00Z" -> ["20260715", "20261507", "1784159400"]. Day first, "15/07/2026"
    normalizes as if month first, to "20261507". Unix milliseconds hold the seconds' digits. A
    copied timestamp "202607152350" holds the day's eight digits.
    """
    moment = _moment(text)
    if moment is None:
        return []
    forms = [f"{moment:%Y%m%d}", f"{moment:%Y%d%m}"]
    if moment.tzinfo is not None:
        forms.append(str(int(moment.timestamp())))
    return forms


def serial_day(text: str) -> Optional[str]:
    """A sample date's day as a spreadsheet writes it, the days since SERIAL_DAY_ZERO: "2026-07-15T23:50:00Z" -> "46218". None when it does not parse.

    A copy in serial form is that whole number of days in any generated string or number: a run of
    whole words (_whole_number_runs) with no decimal point inside it and none just before it. A
    thousands separator may split it ("46,218") and a fraction may follow it, as a spreadsheet writes
    a time of day ("46218.5"). The fraction of another number is not one: "4621.9" holds 46219 only
    with its decimal point dropped. Five digits turn up inside drawn ids, and seeds 0 to 30 gave 10
    false reports when the form was found anywhere.
    """
    moment = _moment(text)
    return None if moment is None else str((moment.date() - SERIAL_DAY_ZERO).days)


def whole_number_forms(text: str) -> list[str]:
    """A sample date's forms that count as a copy only as a whole number (_whole_number_runs): its serial day (serial_day) and its year and day of the year.

    "2026-07-15T23:50:00Z" -> ["46218", "2026196"]. Seven digits turn up inside drawn lab codes:
    seed 32 of the neutrophil fixture in tests/datagen/test_serial_day.py drew "92026196".
    """
    serial = serial_day(text)
    moment = _moment(text)
    return [] if serial is None or moment is None else [serial, f"{moment:%Y%j}"]


@dataclass
class _Seen:
    """What the samples show about one normalized value."""

    text: str
    documents: set[int] = field(default_factory=set)
    fields: set[str] = field(default_factory=set)
    personal: bool = False
    dated: bool = False
    number: bool = False

    @property
    def sensitive(self) -> bool:
        """Personal or a date: protected alone however many samples share it."""
        return self.personal or self.dated

    def derived(self, norm: str) -> list[str]:
        """Other forms a copy takes: the forms of a date (date_forms), the digits of an id behind its letters."""
        forms = date_forms(self.text) if self.dated else []
        prefixed = _PREFIXED_ID.match(norm)
        # Fewer digits turn up in drawn hex ids: from 4 digits, seeds 0 to 30 gave 1 false report.
        if prefixed and len(prefixed[1]) >= DIGITS_ANYWHERE:
            forms.append(prefixed[1])
        return forms


class Unprotected(str, Enum):
    """Why a sample value is not protected on its own. The value is the text the demo prints after a count."""

    SHORT = f"under {MIN_LEAK_LENGTH} characters"
    DECLARED = "enum values"
    ROW_ONLY = "numbers (only with their row)"
    SHARED = "in 2+ samples, not personal"


def _too_short(norm: str, seen: _Seen, declared: set[str]) -> bool:
    """See MIN_LEAK_LENGTH."""
    return len(norm) < MIN_LEAK_LENGTH


def _declared(norm: str, seen: _Seen, declared: set[str]) -> bool:
    """The generator is told it may emit an enum value. A personal value or a date stays protected."""
    return not seen.sensitive and norm in declared


def _drawn_number(norm: str, seen: _Seen, declared: set[str]) -> bool:
    """A number, which a generator drawing in the same range writes by chance. ROW_FIELDS protects it with its row.

    Protected alone, numbers gave 917 reports of values that are not member data, on every
    one of seeds 0 to 30. Numbers in one sample only as well: with each member's results
    made unique, drawn numbers repeated such values at every count of significant digits
    the values had (3 to 5).
    """
    return not seen.sensitive and seen.number


def _shared(norm: str, seen: _Seen, declared: set[str]) -> bool:
    """A unit, a lab or biomarker name: in two or more samples, never under a personal-looking key."""
    return not seen.sensitive and len(seen.documents) >= 2


# The leak rule. The first exemption that applies says why a value is not protected alone;
# a value no exemption covers is protected alone, found anywhere in any generated string or number.
EXEMPTIONS: tuple[tuple[Unprotected, Callable[[str, _Seen, set[str]], bool]], ...] = (
    (Unprotected.SHORT, _too_short),
    (Unprotected.DECLARED, _declared),
    (Unprotected.ROW_ONLY, _drawn_number),
    (Unprotected.SHARED, _shared),
)


def _exemption(norm: str, seen: _Seen, declared: set[str]) -> Optional[Unprotected]:
    """Why the value is not protected on its own, or None when it is."""
    return next((reason for reason, applies in EXEMPTIONS if applies(norm, seen, declared)), None)


def _stands_alone(text: _Letters, start: int, length: int) -> bool:
    """A short run of digits must not continue into another digit, nor span a decimal point; any other match counts as it is.

    A separator other than a decimal point keeps two digits apart. The decimal point: a drawn
    result "685.08" holds the digits of the zip code 68508 by chance. Measured on seeds 0 to
    30 of `make datagen-demo`: 2 such reports when a decimal point counted as a separator.
    """
    end = start + length
    if length >= DIGITS_ANYWHERE or not text.chars[start:end].isdigit():
        return True
    apart = text.breaks - text.decimal_points
    before = start > 0 and start not in apart and text.chars[start - 1].isdigit()
    after = end < len(text.chars) and end not in apart and text.chars[end].isdigit()
    spans_a_decimal_point = any(start < at < end for at in text.decimal_points)
    return not before and not after and not spans_a_decimal_point


@dataclass(frozen=True)
class SampleRow:
    """One sample object's member-specific values (member_specific): normalized value -> (the sample's own text, the field it sat under).

    ``path`` is the object's place within its own sample, with no sample number.
    """

    path: str
    values: dict[str, tuple[str, str]]


@dataclass
class Protection:
    """What the leak check looks for in the output, and what it leaves out, from one set of samples.

    - alone: normalized value -> (the sample's own text, the fields it sat under). Found
      anywhere in any generated string or number.
    - objects: every sample object's member-specific values (member_specific).
    - rows: the objects with ROW_FIELDS or more of them. A generated object holding
      ROW_FIELDS of one row's values, under any keys, is a copy.
    - covers: values the output may hold (enum values, values shared by samples). A
      protected value found only inside one of them is not a copy.
    - not_alone: reason -> field -> how many distinct sample values are not protected alone.
    - words: forms found only as a whole number of whole words (_whole_number_runs): a date's whole_number_forms.
    - near: the personal identifiers (_identifies) also found one character off, as a run of
      whole words that is not itself a sample value.
    """

    alone: dict[str, tuple[str, tuple[str, ...]]]
    objects: list[SampleRow]
    covers: set[str]
    not_alone: dict[Unprotected, Counter[str]]
    words: dict[str, tuple[str, tuple[str, ...]]] = field(default_factory=dict)
    near: frozenset[str] = frozenset()
    rows: list[SampleRow] = field(init=False)
    _by_length: dict[int, set[str]] = field(init=False, repr=False)
    _row_index: dict[str, list[int]] = field(init=False, repr=False)
    _near_ends: dict[str, set[str]] = field(init=False, repr=False)
    _word_lengths: tuple[int, int] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self.rows = [row for row in self.objects if len(row.values) >= ROW_FIELDS]
        self._by_length = defaultdict(set)
        for norm in self.alone:
            self._by_length[len(norm)].add(norm)
        self._row_index = defaultdict(list)
        for number, row in enumerate(self.rows):
            for norm in row.values:
                self._row_index[norm].append(number)
        self._word_lengths = (min(map(len, self.words), default=0), max(map(len, self.words), default=-1))
        # One edit cannot touch both the first three and the last three characters of 7 or more.
        self._near_ends = defaultdict(set)
        for norm in self.near:
            self._near_ends["^" + norm[:3]].add(norm)
            self._near_ends[norm[-3:] + "$"].add(norm)

    def leaks_in(self, generated: list[Any]) -> list[Leak]:
        """Copied values, copied rows and identifiers one character off, each once, at the first place it turns up, sorted by value."""
        found = self._value_leaks(generated) + self._row_leaks(generated) + self._near_leaks(generated)
        return sorted(found, key=lambda leak: (leak.values, leak.document, leak.path))

    def _value_leaks(self, generated: list[Any]) -> list[Leak]:
        first: dict[str, Leak] = {}
        for n, document in enumerate(generated):
            for path, _, value in _scalars(document):
                for original, fields in self._copies_in(_letters(str(value))):
                    first.setdefault(original, Leak((original,), fields, n, path))
        return list(first.values())

    def _copies_in(self, text: _Letters) -> Iterator[tuple[str, tuple[str, ...]]]:
        """(the sample's own text, its fields) for each sample value the generated text holds: protected alone anywhere in it, or a whole-word form as a run of whole words."""
        for length, values in self._by_length.items():
            for start in range(len(text.chars) - length + 1):
                norm = text.chars[start : start + length]
                if norm in values and _stands_alone(text, start, length) and not self._covered(text.chars, start, length):
                    yield self.alone[norm]
        for words in _whole_number_runs(text, *self._word_lengths):
            if words in self.words:
                yield self.words[words]

    def _covered(self, chars: str, start: int, length: int) -> bool:
        """The match lies inside an occurrence of a value the output may hold."""
        for cover in self.covers:
            if len(cover) < length:
                continue
            # The first occurrence that could reach the match's end; any later one starts after it.
            at = chars.find(cover, max(0, start + length - len(cover)))
            if at != -1 and at <= start:
                return True
        return False

    def _near_leaks(self, generated: list[Any]) -> list[Leak]:
        first: dict[str, Leak] = {}
        longest = max(map(len, self.near), default=0) + 1
        for n, document in enumerate(generated):
            for path, _, value in _scalars(document):
                for words in _word_runs(_letters(str(value)), NEAR_LENGTH - 1, longest):
                    if words in self.alone:
                        continue
                    for norm in self._near_ends["^" + words[:3]] | self._near_ends[words[-3:] + "$"]:
                        # Holding the identifier whole is an exact copy, which _value_leaks reports.
                        if norm not in words and _one_edit_apart(words, norm):
                            original, fields = self.alone[norm]
                            first.setdefault(original, Leak((original,), fields, n, path, near=True))
        return list(first.values())

    def _row_leaks(self, generated: list[Any]) -> list[Leak]:
        """Each sample row once, at the first generated object holding ROW_FIELDS of its values; an object reports its best match only."""
        reported: set[int] = set()
        found: list[Leak] = []
        for n, document in enumerate(generated):
            for path, obj in _objects(document):
                held = {normalize(str(value)) for value in obj.values() if _is_scalar(value)}
                hits = Counter(number for norm in held for number in self._row_index.get(norm, ()))
                best = next((number for number, count in hits.most_common() if count >= ROW_FIELDS and number not in reported), None)
                if best is None:
                    continue
                reported.add(best)
                copied = [pair for norm, pair in self.rows[best].values.items() if norm in held]
                found.append(Leak(tuple(text for text, _ in copied), tuple(key for _, key in copied), n, path, row=True))
        return found


def _word_runs(text: _Letters, shortest: int, longest: int) -> Iterator[str]:
    """Every run of whole words in the text, as compared, from ``shortest`` to ``longest`` characters: "SYN-464609" gives "syn", "464609" and "syn464609"."""
    edges = sorted({0, len(text.chars), *text.breaks})
    for i, start in enumerate(edges):
        for end in edges[i + 1 :]:
            if end - start > longest:
                break
            if end - start >= shortest:
                yield text.chars[start:end]


def _whole_number_runs(text: _Letters, shortest: int, longest: int) -> Iterator[str]:
    """The runs of whole words (_word_runs) that are not a number's fraction and do not cross its decimal point: "4621.9" gives
    "4621" and not "9" or "46219"; "46218.5" gives "46218"."""
    edges = sorted({0, len(text.chars), *text.breaks})
    for i, start in enumerate(edges):
        if start in text.decimal_points:
            continue
        for end in edges[i + 1 :]:
            if end - start > longest or any(start < point < end for point in text.decimal_points):
                break
            if end - start >= shortest:
                yield text.chars[start:end]


def _one_edit_apart(a: str, b: str) -> bool:
    """The two differ by one character changed, added or dropped, or not at all."""
    if abs(len(a) - len(b)) > 1:
        return False
    same = 0
    while same < min(len(a), len(b)) and a[same] == b[same]:
        same += 1
    return a[same + 1 :] == b[same + 1 :] or a[same + 1 :] == b[same:] or a[same:] == b[same + 1 :]


def _identifies(norm: str, seen: _Seen) -> bool:
    """A personal value of NEAR_LENGTH characters or more holding a digit, and not a date: a patient id, a confirmation code, a phone number, a street address."""
    return seen.personal and not seen.dated and len(norm) >= NEAR_LENGTH and any(char.isdigit() for char in norm)


def _seen_in(samples: list[Any]) -> dict[str, _Seen]:
    catalog_names = catalog_name_paths(samples)
    seen: dict[str, _Seen] = {}
    for n, document in enumerate(samples):
        for path, key, value in _scalars(document):
            text = str(value)
            entry = seen.setdefault(normalize(text), _Seen(text))
            entry.documents.add(n)
            entry.fields.add(key)
            entry.personal = entry.personal or is_personal(key, path, catalog_names)
            entry.dated = entry.dated or (isinstance(value, str) and string_format(value) in ("date", "datetime"))
            entry.number = entry.number or _is_number(value)
    return seen


def _ordinary_items(obj: dict[str, Any], path: str, catalog_names: frozenset[str]) -> list[tuple[str, str]]:
    """(key, normalized value) for each scalar field of the object at ``path`` not under a personal key (is_personal), sorted."""
    return sorted((key, normalize(str(value))) for key, value in obj.items() if _is_scalar(value) and not is_personal(key, f"{path}.{key}", catalog_names))


def member_specific(samples: list[Any], declared: set[str]) -> list[SampleRow]:
    """Per sample object, its member-specific values, compared normalized (``declared`` too).

    A value is shared, and so not member-specific, when an object of another sample holds the
    same value under the same key together with at least one more of the same key-value pairs,
    none under a personal-looking key: a biomarker's name, code, unit and range, or a result
    another member also has. Declared values (enum values) are never member-specific.
    """
    catalog_names = catalog_name_paths(samples)
    objects = [(n, path, obj, _ordinary_items(obj, path, catalog_names)) for n, document in enumerate(samples) for path, obj in _objects(document)]
    pairs_seen_in: dict[tuple[tuple[str, str], tuple[str, str]], set[int]] = defaultdict(set)
    for n, _, _, items in objects:
        for pair in combinations(items, 2):
            pairs_seen_in[pair].add(n)
    rows: list[SampleRow] = []
    for n, path, obj, items in objects:
        shared = {item for pair in combinations(items, 2) if pairs_seen_in[pair] - {n} for item in pair}
        values: dict[str, tuple[str, str]] = {}
        for key, value in obj.items():
            norm = normalize(str(value)) if _is_scalar(value) else ""
            if norm and norm not in declared and (key, norm) not in shared:
                values.setdefault(norm, (str(value), key))
        rows.append(SampleRow(path, values))
    return rows


def protect(samples: list[Any], declared: Iterable[str] = ()) -> Protection:
    """The leak rule, applied to the samples: every string or number is protected alone unless an exemption applies (EXEMPTIONS).

    A value protected alone is also protected in its derived forms (_Seen.derived). Every
    sample object with ROW_FIELDS or more member-specific values is protected as a row
    (member_specific).
    """
    declared_norm = {normalize(v) for v in declared}
    alone: dict[str, tuple[str, tuple[str, ...]]] = {}
    words: dict[str, tuple[str, tuple[str, ...]]] = {}
    near: set[str] = set()
    covers = {norm for norm in declared_norm if len(norm) >= MIN_LEAK_LENGTH}
    not_alone: dict[Unprotected, Counter[str]] = defaultdict(Counter)
    for norm, seen in _seen_in(samples).items():
        reason = _exemption(norm, seen, declared_norm)
        if reason is None:
            for form in [norm, *seen.derived(norm)]:
                _add_form(alone, form, seen)
            for form in whole_number_forms(seen.text) if seen.dated else []:
                _add_form(words, form, seen)
            if _identifies(norm, seen):
                near.add(norm)
            continue
        not_alone[reason].update(seen.fields)
        if reason is Unprotected.SHARED:
            covers.add(norm)
    return Protection(alone, member_specific(samples, declared_norm), covers, not_alone, words, frozenset(near))


def _add_form(table: dict[str, tuple[str, tuple[str, ...]]], form: str, seen: _Seen) -> None:
    """Protect the form as the first sample value that takes it, under every field of every value that does: a day is reported with each field whose dates fall on it."""
    text, fields = table.get(form, (seen.text, ()))
    table[form] = (text, tuple(sorted({*fields, *seen.fields})))


def describe(leak: Leak) -> str:
    """Where a copy is and what it copied from, never the value."""
    fields = ", ".join(leak.sample_fields)
    if leak.row:
        held = f"a sample row (fields {fields})"
    elif leak.near:
        held = f"a value one character off sample field {fields}"
    else:
        held = f"a value from sample field {fields}"
    return f"document {leak.document} {leak.path} holds {held}"


def find_leaks(samples: list[Any], generated: list[Any], declared: Iterable[str] = ()) -> list[Leak]:
    """Sample values and sample rows found in the output. See protect() for the rule."""
    return protect(samples, declared).leaks_in(generated)
