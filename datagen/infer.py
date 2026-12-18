"""Infer a generation schema from sample JSON documents.

The schema records shape, not content: types, optional fields, array lengths,
numeric ranges, string formats, small sets of repeated values (enums), the shapes a
lab value takes (datagen/shapes.py), fields that are null together, the rule that ties a
result's flag to its value and range, and a result object's catalog: the combinations of
name, code, unit and range that two or more samples show.
Values in fields that look personal are never stored. Neither is a sample's date:
every date window is moved back by whole weeks past the samples' own window, so a
generated date never falls on a day a sample shows. A bare "name" key is treated as
personal because it often is, except where catalog_name_paths finds a catalog value (a
package every sample names alike); a hint can open up any other.
"""

from __future__ import annotations

import itertools
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Callable, Collection, Iterator, Mapping, Optional

from datagen.refs import leaves
from datagen.shapes import (
    NUMBER,
    RULE_PARTS,
    WORD,
    against_bound,
    decimals,
    fits_exception,
    infer_shapes,
    is_number,
    is_word,
    out_of_range,
    repeated_words,
    shape_of,
    shape_specs,
    side_of,
    single_spaced,
)

# A draw site counts as personal: with a visit date it says where a member was that day.
PII_KEY = re.compile(
    r"^name$|(^|_)(f|l|first|last|full|display|given|family|middle|preferred|nick|legal|maiden|user|patient|member|physician|doctor)_?name$|"
    r"email|phone|mobile|address|street|city|zip|postal|dob|birth_?(date|day)|date_of_birth|ssn|"
    r"(patient|member|user)_?id(entifier)?$|confirmation|token|password|secret|(^|_)(lat|lng|lon)($|_)|latitude|longitude|"
    r"phlebotomy|(draw|collection)_?site|facility",
    re.IGNORECASE,
)
# An object whose key says it holds a person: a bare "name" inside it is that person's.
PERSON = re.compile(
    r"patient|member|user|person|people|customer|client|physician|doctor|clinician|practitioner|nurse|staff|employee|"
    r"contact|guardian|spouse|relative|caregiver|owner|author|reviewer|subscriber|(^|_)by$",
    re.IGNORECASE,
)
_ARRAY_INDEX = re.compile(r"\[\d+\]")
_UUID =re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?(\.\d+)?(?P<zone>Z|[+-]\d{2}:?\d{2})?$")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_URL = re.compile(r"^https?://", re.IGNORECASE)
_IDS_AND_DATES = ("uuid", "date", "datetime")

MAX_ENUM = 12
# A flag is learned to follow a value and a range only when this many sample rows with a
# plain number show it. Plain numbers are required because a range field read as a censored
# value ("<20" against "<30.6") agrees by coincidence.
MIN_FLAG_ROWS = 10
# A rule is kept while at most one row in this many, of the rows where the call is certain,
# disagrees with it. Each disagreeing kind is kept as an exception (_exceptions). A lab that
# reports "NEGATIVE" against the range "NOT DETECTED" without a flag is one row a dropped rule
# would turn into random catalog text for every biomarker.
ROWS_PER_EXCEPTION = 100


def _snake(key: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key)


def is_pii_key(key: str) -> bool:
    return bool(PII_KEY.search(_snake(key)))


def _key_at(path: str, depth: int = 1) -> str:
    """The key ``depth`` steps up a schema path, without its array marks: 1 is the field's own key, 2 its object's ("$" at the top)."""
    return path.split(".")[-depth].replace("[]", "")


def _values_by_path(document: Any) -> dict[str, set[Any]]:
    """Every value of the document that is not an object or an array, by its schema path."""
    found: dict[str, set[Any]] = defaultdict(set)
    for _, _, path, value, _ in leaves(document):
        found[path].add(value)
    return found


def catalog_name_paths(documents: list[Any]) -> frozenset[str]:
    """The schema paths of bare ``name`` keys that hold a catalog value (a package's, a panel's, a lab's), not a person's name.

    Two things must hold. Where the key sits: under an object whose key names no person
    (PERSON), never at the top of a document. What the samples hold: two or more samples have
    the path, and every one of them holds the same values there. A name that differs between
    samples, or that sits under a patient, a physician or a contact, stays personal.
    """
    held: dict[str, list[frozenset[Any]]] = defaultdict(list)
    for document in documents:
        for path, values in _values_by_path(document).items():
            if _key_at(path).casefold() == "name":
                held[path].append(frozenset(values))
    return frozenset(
        path
        for path, per_sample in held.items()
        if len(per_sample) >= 2 and len(set(per_sample)) == 1 and _key_at(path, 2) != "$" and not PERSON.search(_snake(_key_at(path, 2)))
    )


def document_fields(documents: list[Any], catalog_names: frozenset[str]) -> dict[str, list[Any]]:
    """Fields that say something about a whole document, such as a patient's sex: path -> each sample's value.

    Every sample holds exactly one value there, a string or a boolean that is not an id or a
    date and not under a personal key. Two or more values are seen, each in two or more
    samples, so no value marks out one member.
    """
    per_sample = [_values_by_path(document) for document in documents]
    in_every = set.intersection(*(set(found) for found in per_sample)) if per_sample else set()
    fields: dict[str, list[Any]] = {}
    for path in sorted(in_every):
        if any(len(found[path]) != 1 for found in per_sample):
            continue
        values = [next(iter(found[path])) for found in per_sample]
        counts = Counter(values)
        if len(counts) >= 2 and min(counts.values()) >= 2 and all(_describes_a_document(value) for value in counts) and not is_personal(_key_at(path), path, catalog_names):
            fields[path] = values
    return fields


def _describes_a_document(value: Any) -> bool:
    return isinstance(value, bool) or (isinstance(value, str) and string_format(value) not in _IDS_AND_DATES)


def is_personal(key: str, path: str, catalog_names: Collection[str]) -> bool:
    """A personal-looking key (is_pii_key), unless the field is a bare name at one of catalog_names. ``path`` may hold array indexes."""
    return is_pii_key(key) and _ARRAY_INDEX.sub("[]", path) not in catalog_names


def string_format(value: str) -> str:
    if _UUID.match(value):
        return "uuid"
    if _DATETIME.match(value):
        return "datetime"
    if _DATE.match(value):
        return "date"
    if _EMAIL.match(value):
        return "email"
    if _URL.match(value):
        return "url"
    if is_number(value):
        return "numeric"
    return "text"


def json_type(value: Any) -> str:
    """The JSON type of a parsed value: null, boolean, number, string, array or object."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    raise TypeError(f"not a JSON value: {type(value).__name__}")


def _zone(value: str) -> str:
    """The zone a time is written with ("Z", "+02:00"); empty for a time written without one, or for anything else."""
    written = _DATETIME.match(value)
    return (written["zone"] or "") if written else ""


def _infer_strings(values: list[str], pii: bool) -> dict[str, Any]:
    formats = Counter(string_format(v) for v in values)
    fmt = formats.most_common(1)[0][0] if len(formats) == 1 else "text"
    node: dict[str, Any] = {"type": "string", "format": fmt, "min_length": min(map(len, values)), "max_length": max(map(len, values))}
    if pii:
        node["pii"] = True
        return node
    if fmt == "numeric":
        nums = [float(v) for v in values]
        node["min"], node["max"] = min(nums), max(nums)
        node["decimals"] = max(decimals(v) for v in values)
    elif fmt in ("date", "datetime"):
        node["min"], node["max"] = min(values)[:10], max(values)[:10]
        zones = {_zone(value) for value in values}
        if fmt == "datetime" and len(zones) == 1:
            node["zone"] = zones.pop()
    elif fmt == "text":
        counts = Counter(values)
        # A small set of values that repeat is an enum (status codes, units). Unique free text is not.
        # A value seen only once is never stored: it could be anything, including personal.
        if len(counts) <= MAX_ENUM and min(counts.values()) >= 2 and max(map(len, values)) <= 40:
            node["enum"] = sorted(counts)
        else:
            shapes = infer_shapes(values)
            if shapes:
                node["shapes"] = shapes
    return node


def null_together(objects: list[dict[str, Any]]) -> list[list[str]]:
    """Fields that are null in exactly the same objects: a pending result has no value and no out-of-range call.

    Only fields present in every object and null in some but not all of them count. Each
    group has two or more fields, listed in the order the samples first show them.
    """
    if not objects:
        return []
    patterns: dict[tuple[bool, ...], list[str]] = {}
    for name in _in_every(objects):
        pattern = tuple(obj[name] is None for obj in objects)
        if any(pattern) and not all(pattern):
            patterns.setdefault(pattern, []).append(name)
    return [group for group in patterns.values() if len(group) > 1]


def _in_every(objects: list[dict[str, Any]]) -> list[str]:
    """The fields every object has, in the order the first object shows them."""
    return [name for name in objects[0] if all(name in obj for obj in objects)]


Kind = tuple[str, ...]


def _kind(text: str, repeated: Collection[str]) -> Kind:
    """(shape,), or (shape, text) when the single-spaced text is a word or a range seen in two or more rows."""
    shape = WORD if is_word(text) else shape_of(text)
    said = single_spaced(text)
    return (shape, said) if said in repeated else (shape,)


def _named(kind: Kind) -> dict[str, str]:
    return dict(zip(("shape", "text"), kind, strict=False))


def _exceptions(certain: list[tuple[dict[str, Any], bool]], value: str, range_name: str, flag: str) -> list[dict[str, Any]]:
    """Each kind of row whose flag disagrees with the rule: its value and range by shape, and by text where that text is a
    repeated word or range (_kind), and the side of the range a numeric value lies on (side_of); the flag it carries; and its
    share of the rows it applies to (_share). A value named by its shape alone could be any number, and the side keeps an
    exception seen below a range from exempting the values above it."""
    words = repeated_words([obj[value] for obj, _ in certain])
    ranges = {text for text, n in Counter(single_spaced(obj[range_name]) for obj, _ in certain).items() if n >= 2}
    disagreeing = {
        (_kind(obj[value], words), _kind(obj[range_name], ranges), side_of(obj[value], obj[range_name]), obj[flag])
        for obj, call in certain
        if call != obj[flag]
    }
    # A certain row has a side exactly when its value is not a word, so two kinds with the same value never compare None with a side.
    found = [{"value": _named(v), "range": _named(r), **({} if side is None else {"side": side}), "flag": f} for v, r, side, f in sorted(disagreeing)]
    return [{**exception, **_share(exception, certain, value, range_name, flag)} for exception in found]


def _share(exception: Mapping[str, Any], certain: list[tuple[dict[str, Any], bool]], value: str, range_name: str, flag: str) -> dict[str, int]:
    """Of the rows the exception applies to, how many carry its flag ("rows") and how many there are ("of"). It applies as
    generation and the schema check apply it (datagen.shapes.exception_for): to a row it fits (fits_exception) whose rule call
    is not its flag. A kind named by its shape alone fits every text of that shape, so counting only the rows of the identical
    kind would draw the exception's flag too often and refuse sample rows that carry the rule's flag."""
    applies = [obj for obj, call in certain if call is not exception["flag"] and fits_exception(exception, obj[value], obj[range_name])]
    return {"rows": sum(1 for obj in applies if obj[flag] is exception["flag"]), "of": len(applies)}


def _agreeing_rows(objects: list[dict[str, Any]], value: str, range_name: str, flag: str) -> Optional[dict[str, Any]]:
    """How many rows show the flag following value and range, and the exceptions; None when too few hold a plain number or more
    than one row in ROWS_PER_EXCEPTION disagrees."""
    calls = [(obj, out_of_range(obj[value], obj[range_name])) for obj in objects if isinstance(obj[flag], bool)]
    certain = [(obj, call) for obj, call in calls if call is not None]
    plain = sum(1 for obj, call in certain if shape_of(obj[value]) == NUMBER and call == obj[flag])
    disagreeing = sum(1 for obj, call in certain if call != obj[flag])
    if plain < MIN_FLAG_ROWS or disagreeing * ROWS_PER_EXCEPTION > len(certain):
        return None
    exceptions = _exceptions(certain, value, range_name, flag) if disagreeing else []
    return {"rows": len(certain) - disagreeing, **({"exceptions": exceptions} if exceptions else {})}


def flag_rules(objects: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """(value, range, flag) field triples where the flag is True exactly when the value lies outside the range, but for its exceptions.

    Counted on the sample objects where the call is certain; a censored value that straddles
    a bound says nothing either way. "rows" counts the rows that agree.
    """
    if not objects:
        return []
    names = _in_every(objects)
    flags = [n for n in names if all(obj[n] is None or isinstance(obj[n], bool) for obj in objects) and any(isinstance(obj[n], bool) for obj in objects)]
    texts = [n for n in names if all(obj[n] is None or isinstance(obj[n], str) for obj in objects)]
    rules: list[dict[str, Any]] = []
    for flag, value, range_name in itertools.product(flags, texts, texts):
        if value == range_name:
            continue
        agreeing = _agreeing_rows(objects, value, range_name, flag)
        if agreeing is not None:
            rules.append({"value": value, "range": range_name, "flag": flag, **agreeing})
    return rules


def catalog_fields(objects: list[dict[str, Any]], rule: Mapping[str, str], personal: Callable[[str], bool] = is_pii_key) -> list[str]:
    """The fields that describe what was measured: text or null in every object, never under a personal key, never an id or a date, and not the rule's value or flag."""

    def describes(name: str) -> bool:
        texts = [obj[name] for obj in objects if obj[name] is not None]
        return bool(texts) and all(isinstance(t, str) and string_format(t) not in _IDS_AND_DATES for t in texts)

    return [name for name in _in_every(objects) if name not in (rule["value"], rule["flag"]) and not personal(name) and describes(name)]


def _result_model(results: list[dict[str, Any]], rule: Mapping[str, str]) -> dict[str, Any]:
    """How one catalog combination's results look: the shapes, spread and decimals of its values, how often a plain number is out of range, and where its censored values sit against its range, each with the flag the sample gave it."""
    places: Counter[tuple[tuple[str, Any], ...]] = Counter()
    for row in results:
        placed = against_bound(row[rule["value"]], row[rule["range"]])
        if placed is not None:
            places[tuple(sorted({**placed, "flag": row[rule["flag"]]}.items()))] += 1
    model: dict[str, Any] = {"shapes": shape_specs([row[rule["value"]] for row in results])}
    flags = [row[rule["flag"]] for row in results if shape_of(row[rule["value"]]) == NUMBER and isinstance(row[rule["flag"]], bool)]
    if flags:
        model["outside_rate"] = round(sum(flags) / len(flags), 4)
    if places:
        # Sorted so that the same samples always give the same schema text.
        model["censored_near"] = [{**dict(place), "weight": n} for place, n in sorted(places.items(), key=repr)]
    return model


Held = list[tuple[int, dict[str, Any]]]


@dataclass(frozen=True)
class Corpus:
    """What inference knows about the whole set of samples while it reads one place in them.

    - catalog_names: where a bare name is a catalog value (catalog_name_paths).
    - document_fields: path -> each sample's one value there (document_fields).
    """

    catalog_names: frozenset[str] = frozenset()
    document_fields: Mapping[str, list[Any]] = field(default_factory=dict)

    def personal(self, key: str, path: str) -> bool:
        return is_personal(key, path, self.catalog_names)


def _combinations(objects: list[dict[str, Any]], sources: list[int], fields: list[str]) -> dict[tuple[Any, ...], Held]:
    """Each combination of the fields' values that two or more samples show, with its rows and the sample each came from. One sample alone could be one member."""
    held: dict[tuple[Any, ...], Held] = defaultdict(list)
    for source, obj in zip(sources, objects, strict=True):
        held[tuple(obj[name] for name in fields)].append((source, obj))
    return {values: rows for values, rows in held.items() if len({source for source, _ in rows}) >= 2}


def _one_value(held: Held, values_by_sample: list[Any]) -> Optional[Any]:
    """The value of a document field that every sample holding the combination shares; None when they differ."""
    seen = {values_by_sample[source] for source, _ in held}
    return next(iter(seen)) if len(seen) == 1 else None


def _covaries(combinations: dict[tuple[Any, ...], Held], values_by_sample: list[Any]) -> bool:
    """Two combinations that differ in one catalog field only are each held by samples of one value of the document field, and the two values differ.

    ALT with "9 - 46" in male samples only and ALT with "6 - 29" in female samples only: the
    range co-varies with the sex. A combination held by samples of both values says nothing.
    """
    tied = {values: one for values, held in combinations.items() if (one := _one_value(held, values_by_sample)) is not None}
    return any(
        tied[a] != tied[b] and sum(x != y for x, y in zip(a, b, strict=True)) == 1 for a, b in itertools.combinations(tied, 2)
    )


def _has_value(row: dict[str, Any], rule: Mapping[str, str]) -> bool:
    return isinstance(row[rule["value"]], str)


def _entry(fields: list[str], values: tuple[Any, ...], held: Held, rule: Mapping[str, str], shares: tuple[int, int], given: Mapping[str, list[Any]]) -> dict[str, Any]:
    """One combination: its values, its share of all rows with a value and of all pending rows, how its results look, and the values of each given field its samples hold."""
    rows = [row for _, row in held]
    results = [row for row in rows if _has_value(row, rule)]
    valued, pending = shares
    entry: dict[str, Any] = {"values": dict(zip(fields, values, strict=True))}
    if results:
        entry["rate"] = round(len(results) / valued, 4)
        entry["result"] = _result_model(results, rule)
    if len(rows) > len(results):
        entry["pending_rate"] = round((len(rows) - len(results)) / pending, 4)
    if given:
        entry["seen_with"] = {path: _shares(held, by_sample) for path, by_sample in given.items()}
    return entry


def _shares(held: Held, values_by_sample: list[Any]) -> list[list[Any]]:
    """Each value of a document field the combination's rows sit beside, with its share of those rows: [["female", 0.4], ["male", 0.6]].

    Pairs, not an object: a value may be a boolean, which a JSON key cannot be. Sorted by repr
    so the schema text does not depend on set order.
    """
    counts = Counter(values_by_sample[source] for source, _ in held)
    return [[value, round(n / len(held), 4)] for value, n in sorted(counts.items(), key=lambda item: repr(item[0]))]


def infer_catalog(objects: list[dict[str, Any]], sources: list[int], rule: Mapping[str, str], corpus: Corpus = Corpus(), path: str = "$") -> Optional[dict[str, Any]]:
    """The catalog of the result objects at ``path``: its catalog fields, and each combination of their values seen in two or more samples.

    A combination seen in one sample only could describe one member, so it is not kept. Each
    kept combination has its share of the rows with a value ("rate") and of the pending rows
    ("pending_rate"): how often a biomarker is pending differs from one to the next. When its
    samples show values, it also has how they look ("result"). One catalog field alone is a
    shared value, not a combination, and its own node draws it.

    A document field the combinations co-vary with (_covaries) is listed under "given", and each
    combination records the values of it its rows sit beside, with their shares ("seen_with"):
    generation then draws a combination only beside a value its samples show it with, at its
    share of the rows beside that value.
    """
    fields = catalog_fields(objects, rule, lambda name: corpus.personal(name, f"{path}.{name}"))
    combinations = _combinations(objects, sources, fields) if len(fields) >= 2 else {}
    if not combinations:
        return None
    given = {field_path: by_sample for field_path, by_sample in corpus.document_fields.items() if _covaries(combinations, by_sample)}
    rows = [row for held in combinations.values() for _, row in held]
    valued = sum(1 for row in rows if _has_value(row, rule))
    entries = [_entry(fields, values, held, rule, (valued, len(rows) - valued), given) for values, held in combinations.items()]
    catalog: dict[str, Any] = {"rule": {part: rule[part] for part in RULE_PARTS}, "fields": fields, "entries": entries}
    if given:
        catalog["given"] = list(given)
    return catalog


def _object_node(objects: list[dict[str, Any]], sources: list[int], corpus: Corpus, path: str) -> dict[str, Any]:
    fields: dict[str, tuple[list[Any], list[int]]] = {}
    for source, obj in zip(sources, objects, strict=True):
        for name, value in obj.items():
            values, origins = fields.setdefault(name, ([], []))
            values.append(value)
            origins.append(source)
    node: dict[str, Any] = {
        "type": "object",
        "fields": {
            name: {**infer(values, origins, corpus, name, f"{path}.{name}"), "presence": round(len(values) / len(objects), 3)} for name, (values, origins) in fields.items()
        },
    }
    groups = null_together(objects)
    if groups:
        node["null_together"] = groups
    rules = flag_rules(objects)
    if rules:
        node["out_of_range"] = rules
        # With two rules on one object, the catalog follows the one the most sample rows agree with; max keeps the first on a tie.
        catalog = infer_catalog(objects, sources, max(rules, key=lambda rule: int(rule["rows"])), corpus, path)
        if catalog:
            node["catalog"] = catalog
    return node


def infer(values: list[Any], sources: list[int], corpus: Corpus, key: str = "", path: str = "$") -> dict[str, Any]:
    """Schema for one position in the document, at ``path`` under ``key``, from every value seen there and the number of the sample each came from."""
    by_type: dict[str, list[tuple[Any, int]]] = {}
    for value, source in zip(values, sources, strict=True):
        by_type.setdefault(json_type(value), []).append((value, source))
    present = {t: pairs for t, pairs in by_type.items() if t != "null"}
    if not present:
        return {"type": "null"}
    # Mixed types are rare in production feeds; keep the most common and note the rest.
    main = max(present, key=lambda t: len(present[t]))
    vs = [value for value, _ in present[main]]
    origins = [source for _, source in present[main]]
    pii = corpus.personal(key, path)
    if main == "string":
        node = _infer_strings(vs, pii)
    elif main == "number":
        node = {"type": "number", "integer": all(isinstance(v, int) for v in vs), "min": min(vs), "max": max(vs)}
        if pii:
            node["pii"] = True
    elif main == "boolean":
        node = {"type": "boolean", "true_rate": round(sum(vs) / len(vs), 3)}
    elif main == "array":
        items = [(item, source) for array, source in zip(vs, origins, strict=True) for item in array]
        node = {"type": "array", "min_items": min(map(len, vs)), "max_items": max(map(len, vs)), "items": infer([i for i, _ in items], [s for _, s in items], corpus, key, path + "[]")}
    else:
        node = _object_node(vs, origins, corpus, path)
    if "null" in by_type:
        node["null_rate"] = round(len(by_type["null"]) / len(values), 3)
    if len(present) > 1:
        node["also_seen"] = sorted(t for t in present if t != main)
    return node


def _date_nodes(node: Any) -> Iterator[dict[str, Any]]:
    """Every schema node that holds a date window."""
    if isinstance(node, dict):
        if node.get("format") in ("date", "datetime") and "min" in node:
            yield node
        for child in node.values():
            yield from _date_nodes(child)
    elif isinstance(node, list):
        for child in node:
            yield from _date_nodes(child)


def move_dates_back(root: dict[str, Any]) -> None:
    """Move every date window back by whole weeks, past the first day any sample shows.

    Whole weeks keep each window's first and last day on their weekdays. A draw is uniform
    across its window, so it can land on any day of the week.
    """
    nodes = list(_date_nodes(root))
    if not nodes:
        return
    first = min(date.fromisoformat(n["min"]) for n in nodes)
    last = max(date.fromisoformat(n["max"]) for n in nodes)
    shift = timedelta(weeks=(last - first).days // 7 + 1)
    for n in nodes:
        n["min"] = (date.fromisoformat(n["min"]) - shift).isoformat()
        n["max"] = (date.fromisoformat(n["max"]) - shift).isoformat()


def infer_schema(documents: list[Any]) -> dict[str, Any]:
    if not documents:
        raise ValueError("need at least one sample document")
    catalog_names = catalog_name_paths(documents)
    root = infer(documents, list(range(len(documents))), Corpus(catalog_names, document_fields(documents, catalog_names)))
    move_dates_back(root)
    return {"version": 1, "root": root}
