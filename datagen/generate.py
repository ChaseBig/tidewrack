"""Generate synthetic documents from an inferred schema, plus optional hints.

Hints are where judgment goes. An agent (or a person) reads the schema and
writes rules the inference cannot know, keyed by JSON path:

    {"$.results[].status": {"enum": ["final", "pending"]},
     "$.results[].value":  {"type": "string", "format": "numeric", "min": 0, "max": 400, "decimals": 1}}

A hint replaces the inferred node at that path. Two hint keys relate a field to the rest
of its document (datagen/refs.py): ``ref`` copies a value from another path, and
``shared_within`` gives a field one value everywhere under an enclosing element.

A text field with inferred ``shapes`` (datagen/shapes.py) gets a number, a censored number,
an interval or a word at the rates the samples show. Once the document exists, an object's
``out_of_range`` rules move each drawn number inside or outside its drawn range as the drawn
flag says, within the spread its samples show (SPREAD_MARGIN), and set the flag from the value
wherever the call is certain. A rule's exceptions then give a row an exception applies to the
exception's flag, at its share of the sample rows it applies to (datagen/infer._share).

An object with a ``catalog`` (datagen/infer.py) takes one catalog combination as a unit: a
real biomarker's name, code, unit and range, copied as the samples show them, and only one
seen beside the document's values of the catalog's ``given`` fields. Its result is then drawn
the way that combination's samples show: a number in their decimals and spread, out of range
as often as theirs, a censored value placed against the bound the way a sample's was, or one
of the words that biomarker is reported with.
"""

from __future__ import annotations

import math
import random
import uuid
from datetime import date, timedelta
from typing import Any, Optional

from datagen.refs import Ancestors, HintError, leaves, reference_hints, relative, scope_of, shared_hints, values_at
from datagen.shapes import (
    CENSORED,
    INTERVAL,
    NUMBER,
    RULE_PARTS,
    SIDES,
    TEXT,
    WORD,
    Interval,
    decimals,
    exception_for,
    out_of_range,
    parse_range,
    shape_of,
    split_censored,
)

WORDS = ("amber", "birch", "cedar", "delta", "ember", "fjord", "grove", "harbor", "iris", "juniper", "kelp", "lumen")
# Kept apart from the name pools in generator/answer_key.py: this repo's own synthetic members
# serve as samples in scripts/datagen_demo.py, and a shared name would read as a copied one.
GIVEN = ("Harper", "Emery", "Finley", "Reese", "Dakota", "Skyler")
FAMILY = ("Fakewell", "Demoson", "Trialby", "Shamford")
# A drawn number stays within this share of its own size beyond the lowest and the highest
# number its samples show: HbA1c samples from 4.56 to 5.81 give draws from 4.11 to 6.39.
SPREAD_MARGIN = 0.1


class SchemaError(ValueError):
    pass


class _Pending:
    """Stands where a ``ref`` field will be, until the whole document exists and the target can be read."""

    __slots__ = ()


_PENDING = _Pending()


def _text(rng: random.Random, lo: int, hi: int) -> str:
    target = rng.randint(max(lo, 1), max(hi, lo, 1))
    out = rng.choice(WORDS)
    while len(out) < target:
        out += " " + rng.choice(WORDS)
    return out[:target].rstrip() or "x"


def _date_between(rng: random.Random, lo: str, hi: str) -> date:
    a, b = date.fromisoformat(lo), date.fromisoformat(hi)
    return a + timedelta(days=rng.randint(0, max((b - a).days, 0)))


def _pii_string(rng: random.Random, key: str, node: dict[str, Any]) -> str:
    k = key.lower()
    if node.get("format") == "email" or "email" in k:
        return f"{rng.choice(GIVEN).lower()}.{rng.choice(FAMILY).lower()}@example.test"
    if node.get("format") == "uuid":
        return str(uuid.UUID(int=rng.getrandbits(128), version=4))
    if "phone" in k or "mobile" in k:
        return f"+1555{rng.randint(0, 9_999_999):07d}"  # 555 numbers are reserved for fiction
    if "zip" in k or "postal" in k:
        return "00000"
    if k in ("fname", "firstname", "first_name", "givenname"):
        return rng.choice(GIVEN)
    if k in ("lname", "lastname", "last_name", "familyname"):
        return rng.choice(FAMILY)
    if "name" in k:
        return f"{rng.choice(GIVEN)} {rng.choice(FAMILY)}"
    return f"anon-{rng.getrandbits(32):08x}"


def _number(rng: random.Random, spec: dict[str, Any]) -> str:
    return f"{rng.uniform(float(spec['min']), float(spec['max'])):.{rng.choice(spec['decimals'])}f}"


def _interval(rng: random.Random, spec: dict[str, Any]) -> str:
    places = rng.choice(spec["decimals"])
    low, high = sorted(rng.uniform(float(spec["min"]), float(spec["max"])) for _ in range(2))
    return f"{low:.{places}f}{rng.choice(spec['separators'])}{high:.{places}f}"


def _draw_shape(rng: random.Random, shapes: dict[str, dict[str, Any]]) -> str:
    """One shape, drawn at the rates the samples show."""
    return rng.choices(list(shapes), weights=[float(spec["rate"]) for spec in shapes.values()])[0]


def _of_shape(rng: random.Random, shape: str, spec: dict[str, Any], key: str) -> str:
    """One value of the given shape."""
    if shape == NUMBER:
        return _number(rng, spec)
    if shape == CENSORED:
        return f"{rng.choice(spec['operators'])}{_number(rng, spec)}{rng.choice(spec['units'])}"
    if shape == INTERVAL:
        return _interval(rng, spec)
    if shape == WORD:
        return str(rng.choice(spec["words"]))
    if shape == TEXT:
        return _text(rng, int(spec["min_length"]), int(spec["max_length"]))
    raise SchemaError(f"unknown shape {shape!r} at {key!r}")


def _string(rng: random.Random, node: dict[str, Any], key: str) -> str:
    if node.get("pii"):
        return _pii_string(rng, key, node)
    if "enum" in node:
        if not node["enum"]:
            raise SchemaError(f"empty enum at {key!r}")
        return rng.choice(node["enum"])
    if "shapes" in node:
        shape = _draw_shape(rng, node["shapes"])
        return _of_shape(rng, shape, node["shapes"][shape], key)
    fmt = node.get("format", "text")
    if fmt == "uuid":
        return str(uuid.UUID(int=rng.getrandbits(128), version=4))
    if fmt == "date":
        return _date_between(rng, node.get("min", "2025-01-01"), node.get("max", "2026-12-31")).isoformat()
    if fmt == "datetime":
        d = _date_between(rng, node.get("min", "2025-01-01"), node.get("max", "2026-12-31"))
        return f"{d.isoformat()}T{rng.randint(0, 23):02d}:{rng.randint(0, 59):02d}:00{node.get('zone', '+00:00')}"
    if fmt == "email":
        return f"user{rng.randint(1, 9999)}@example.test"
    if fmt == "url":
        return f"https://example.test/{rng.choice(WORDS)}"
    if fmt == "numeric":
        value = rng.uniform(float(node.get("min", 0)), float(node.get("max", 100)))
        return f"{value:.{int(node.get('decimals', 0))}f}"
    return _text(rng, int(node.get("min_length", 3)), int(node.get("max_length", 12)))


def apply_hints(node: dict[str, Any], hints: dict[str, dict[str, Any]] | None, path: str = "$") -> dict[str, Any]:
    """The schema node as generation and the schema check see it: each hint in place of the node at its path.

    A hint keeps the inferred presence, and a hint with an enum and no type is a string. A
    ``ref`` hint keeps the inferred node, marked with the reference: the value it copies has
    the target's shape, which the inferred node describes. A hinted field leaves its object's
    catalog: the hint is the user's judgment and draws that field on its own.
    """
    hints = hints or {}
    hint = hints.get(path)
    if hint is not None:
        if not isinstance(hint, dict):
            raise SchemaError(f"the hint for {path} must be an object, got {type(hint).__name__}")
        if "ref" in hint:
            return {**node, "ref": hint["ref"]}
        replaced = {**hint, "presence": node.get("presence", 1)}
        if "enum" in hint:
            replaced.setdefault("type", "string")
        return replaced
    out = dict(node)
    if isinstance(node.get("fields"), dict):
        out["fields"] = {name: apply_hints(child, hints, f"{path}.{name}") for name, child in node["fields"].items()}
        if isinstance(node.get("catalog"), dict):
            hinted = {name for name in node["fields"] if f"{path}.{name}" in hints}
            catalog = _without_fields(node["catalog"], hinted)
            if catalog is None:
                del out["catalog"]
            else:
                out["catalog"] = catalog
    if isinstance(node.get("items"), dict):
        out["items"] = apply_hints(node["items"], hints, path + "[]")
    return out


def _without_fields(catalog: dict[str, Any], dropped: set[str]) -> Optional[dict[str, Any]]:
    """The catalog without the dropped fields; None when no field is left."""
    fields = [name for name in catalog["fields"] if name not in dropped]
    if not fields:
        return None
    entries = [{**entry, "values": {name: entry["values"][name] for name in fields}} for entry in catalog["entries"]]
    return {**catalog, "fields": fields, "entries": entries}


def generate(node: dict[str, Any], rng: random.Random, path: str = "$", key: str = "") -> Any:
    """One synthetic value for a schema node that already has its hints applied (apply_hints) and has been checked (check_node).

    Objects come out with their fields drawn on their own: catalogs and flags are settled once
    the whole document exists (_settle), because a catalog may be drawn given another field.
    """
    if "ref" in node:
        return _PENDING
    kind = node.get("type")
    if kind != "null" and rng.random() < float(node.get("null_rate", 0)):
        return None
    if kind == "null":
        return None
    if kind == "boolean":
        return rng.random() < float(node.get("true_rate", 0.5))
    if kind == "number":
        lo, hi = node.get("min", 0), node.get("max", 100)
        if node.get("pii"):
            return rng.randint(1, 10**6)
        return rng.randint(int(lo), int(hi)) if node.get("integer") else round(rng.uniform(float(lo), float(hi)), 4)
    if kind == "string":
        return _string(rng, node, key)
    if kind == "array":
        n = rng.randint(int(node.get("min_items", 0)), int(node.get("max_items", 3)))
        return [generate(node.get("items", {"type": "null"}), rng, path + "[]", key) for _ in range(n)]
    if kind == "object":
        return _object(node, rng, path)
    raise SchemaError(f"unknown node type {kind!r} at {path}")


def _object(node: dict[str, Any], rng: random.Random, path: str) -> dict[str, Any]:
    """An object's fields, the fields of each null group null together or not at all."""
    fields = node.get("fields", {})
    nulled, grouped = _null_groups(node.get("null_together", []), fields, rng)
    out: dict[str, Any] = {}
    for name, child in fields.items():
        if rng.random() <= float(child.get("presence", 1)):
            if name in nulled:
                out[name] = None
            elif name in grouped:
                out[name] = generate({k: v for k, v in child.items() if k != "null_rate"}, rng, f"{path}.{name}", name)
            else:
                out[name] = generate(child, rng, f"{path}.{name}", name)
    return out


def _settle(value: Any, node: dict[str, Any], rng: random.Random, path: str = "$", ancestors: Ancestors = ()) -> None:
    """Give every object of a generated document its catalog combination and flags that agree with its values."""
    here = ancestors + ((path, value),)
    if isinstance(value, dict) and node.get("type") == "object":
        for name, child in node.get("fields", {}).items():
            if name in value:
                _settle(value[name], child, rng, f"{path}.{name}", here)
        _settle_object(value, node, rng, path, here)
    elif isinstance(value, list) and node.get("type") == "array":
        for item in value:
            _settle(item, node.get("items", {}), rng, path + "[]", here)


def _settle_object(row: dict[str, Any], node: dict[str, Any], rng: random.Random, path: str, ancestors: Ancestors) -> None:
    """The object's catalog combination, drawn given the document's values, then each flag rule."""
    catalog = node.get("catalog")
    if catalog:
        _from_catalog(row, catalog, rng, _given(catalog, path, ancestors))
    for rule in node.get("out_of_range", []):
        if catalog and rule["value"] == catalog["rule"]["value"]:
            # The catalog placed this value against its own range; redrawing it for another range would undo that.
            _flag_from_value(row, rule)
        else:
            _keep_flag(row, rule, rng, node["fields"][rule["value"]].get("shapes", {}))
        _as_exception(row, rule, rng)


def _as_exception(row: dict[str, Any], rule: dict[str, Any], rng: random.Random) -> None:
    """Give a row an exception fits the exception's flag, at the share of the sample rows it applies to that carry it. No draw is
    made for a row no exception fits, so a schema with none generates what it did before exceptions existed."""
    flag = row.get(rule["flag"])
    if not isinstance(flag, bool):
        return
    exception = exception_for(row, rule, not flag)
    if exception is not None and rng.random() < int(exception["rows"]) / int(exception["of"]):
        row[rule["flag"]] = not flag


def _given(catalog: dict[str, Any], path: str, ancestors: Ancestors) -> dict[str, Any]:
    """The value of each field the catalog is drawn given, read in the nearest element that holds both it and the object; None where there is not one value."""
    values: dict[str, Any] = {}
    for field in catalog.get("given", []):
        within = _enclosing(path, field)
        found = [v for v in values_at(scope_of(ancestors, within, path), relative(field, within)) if not isinstance(v, _Pending)]
        values[field] = found[0] if len(found) == 1 else None
    return values


def _enclosing(path: str, other: str) -> str:
    """The deepest element both schema paths run through: "$[].visits[].results[]" and "$[].patient.sex" give "$[]"."""
    common: list[str] = []
    for mine, theirs in zip(path.split("."), other.split("."), strict=False):
        if mine != theirs:
            break
        common.append(mine)
    return ".".join(common)


def _same_rule(rule: dict[str, Any], other: dict[str, Any]) -> bool:
    """The two name the same value, range and flag fields. An inferred rule also carries its row count, so the dicts differ."""
    return all(rule[part] == other[part] for part in RULE_PARTS)


def _null_groups(groups: list[list[str]], fields: dict[str, Any], rng: random.Random) -> tuple[set[str], set[str]]:
    """For an object's ``null_together`` groups: the fields drawn null this time, and every field in a group.

    One draw per group, at the first field's null rate, so the fields of a group are null
    together or not at all.
    """
    nulled: set[str] = set()
    grouped: set[str] = set()
    for group in groups:
        grouped.update(group)
        if rng.random() < float(fields[group[0]].get("null_rate", 0)):
            nulled.update(group)
    return nulled, grouped


def check_node(node: dict[str, Any], path: str = "$") -> None:
    """Raise SchemaError where an object's null groups, flag rules or catalog name fields it does not have. Checked once, before any draw."""
    if not isinstance(node, dict):
        raise SchemaError(f"the schema node at {path} must be an object, got {type(node).__name__}")
    fields = node.get("fields", {})
    if node.get("type") == "object":
        _check_object(node, fields, path)
    for name, child in fields.items():
        check_node(child, f"{path}.{name}")
    if "items" in node:
        check_node(node["items"], path + "[]")


def _check_object(node: dict[str, Any], fields: dict[str, Any], path: str) -> None:
    _check_null_groups(node.get("null_together", []), fields, path)
    rules = node.get("out_of_range", [])
    _check_rules(rules, fields, path)
    if node.get("catalog") is not None:
        _check_catalog(node["catalog"], rules, fields, path)


def _names_fields(names: Any, fields: dict[str, Any]) -> bool:
    return isinstance(names, list) and all(isinstance(name, str) and name in fields for name in names)


def _check_null_groups(groups: Any, fields: dict[str, Any], path: str) -> None:
    if not isinstance(groups, list) or not all(group and _names_fields(group, fields) for group in groups):
        raise SchemaError(f"null_together at {path} must list groups of this object's field names")


def _check_rules(rules: Any, fields: dict[str, Any], path: str) -> None:
    if not isinstance(rules, list) or not all(isinstance(rule, dict) and _names_fields([rule.get(part) for part in RULE_PARTS], fields) for rule in rules):
        raise SchemaError(f"out_of_range at {path} must list rules naming this object's value, range and flag fields")
    for rule in rules:
        if not isinstance(rule.get("exceptions", []), list) or not all(map(_is_exception, rule.get("exceptions", []))):
            raise SchemaError(f"the exceptions of an out_of_range rule at {path} must each name a value and a range kind, a side of {SIDES} or none, "
                              "a flag, and rows of of rows")


def _is_exception(exception: Any) -> bool:
    if not isinstance(exception, dict) or not all(isinstance(exception.get(part), dict) and isinstance(exception[part].get("shape"), str) for part in ("value", "range")):
        return False
    rows, of = exception.get("rows"), exception.get("of")
    side_named = "side" not in exception or exception["side"] in SIDES
    return side_named and isinstance(exception.get("flag"), bool) and isinstance(rows, int) and isinstance(of, int) and 0 < rows <= of


def _check_catalog(catalog: Any, rules: list[dict[str, Any]], fields: dict[str, Any], path: str) -> None:
    if not isinstance(catalog, dict) or not isinstance(catalog.get("rule"), dict) or not any(_same_rule(rule, catalog["rule"]) for rule in rules):
        raise SchemaError(f"the catalog at {path} must name one of this object's out_of_range rules")
    if not _names_fields(catalog.get("fields"), fields):
        raise SchemaError(f"the catalog at {path} must list this object's field names under fields")
    entries = catalog.get("entries")
    if not isinstance(entries, list) or not entries:
        raise SchemaError(f"the catalog at {path} must hold at least one entry")
    if not all(isinstance(entry, dict) and isinstance(entry.get("values"), dict) and set(entry["values"]) == set(catalog["fields"]) for entry in entries):
        raise SchemaError(f"each catalog entry at {path} must give a value for every catalog field")
    given = catalog.get("given", [])
    if not isinstance(given, list) or not all(isinstance(field, str) and field.startswith("$") for field in given):
        raise SchemaError(f"the catalog at {path} must list paths such as $.patient.sex under given")
    if not all(isinstance(entry.get("seen_with"), dict) and all(isinstance(entry["seen_with"].get(field), list) for field in given) for entry in entries if given):
        raise SchemaError(f"each catalog entry at {path} must list the values of every given field it was seen with")


def _from_catalog(row: dict[str, Any], catalog: dict[str, Any], rng: random.Random, given: dict[str, Any]) -> None:
    """Give the row one catalog combination seen with the given values, then, unless it is pending, a result the way that combination's samples show."""
    rule = catalog["rule"]
    entry = _catalog_entry(catalog, row.get(rule["value"]) is None, given, rng)
    row.update(entry["values"])
    if row.get(rule["value"]) is not None:
        _result_like(row, entry["result"], rule, rng)


def _catalog_entry(catalog: dict[str, Any], pending: bool, given: dict[str, Any], rng: random.Random) -> dict[str, Any]:
    """One combination seen with the given values: a pending result at the share of pending rows the samples give it, any other at its share of the rows with a value.

    Beside a given value, that share is taken of the rows its samples hold beside the value
    (_beside). A given value of None (the document holds no single value there) leaves every
    combination open.
    """
    rate = "pending_rate" if pending else "rate"
    weighted = [(e, float(e[rate]) * _beside(e, given)) for e in catalog["entries"] if rate in e]
    entries = [(e, weight) for e, weight in weighted if weight > 0]
    if not entries:
        with_given = f" seen with {given}" if given else ""
        raise SchemaError(f"no catalog entry at {catalog['rule']['value']}{with_given} has a {rate} to draw from")
    return rng.choices([e for e, _ in entries], weights=[weight for _, weight in entries])[0]


def _beside(entry: dict[str, Any], given: dict[str, Any]) -> float:
    """The share of the entry's rows that sit beside each given value, multiplied over the given fields; 0 for a value it was never seen with."""
    share = 1.0
    for field, value in given.items():
        if value is not None:
            share *= next((float(n) for seen, n in entry["seen_with"][field] if seen == value), 0.0)
    return share


def _result_like(row: dict[str, Any], model: dict[str, Any], rule: dict[str, str], rng: random.Random) -> None:
    """A value of a shape the combination's samples show, and a flag that agrees with it.

    A censored value is placed against the bound the way a sample's was and keeps that
    sample's flag where it straddles the bound. A plain number is out of range as often as the
    combination's plain numbers are, then placed by _keep_flag; any other value goes through
    _keep_flag with the flag it was drawn with.
    """
    shape = _draw_shape(rng, model["shapes"])
    near = model.get("censored_near")
    bounds = parse_range(row.get(rule["range"]))
    if shape == CENSORED and near and bounds is not None:
        place = rng.choices(near, weights=[int(p["weight"]) for p in near])[0]
        bound = bounds.low if place["bound"] == "low" else bounds.high
        # A hinted range may be open on the side the sample's value sat by; then it is drawn like any other value.
        if math.isfinite(bound):
            row[rule["value"]] = _near_bound(rng, place, bound)
            row[rule["flag"]] = place["flag"]
            _flag_from_value(row, rule)
            return
    row[rule["value"]] = _of_shape(rng, shape, model["shapes"][shape], rule["value"])
    if shape == NUMBER and "outside_rate" in model:
        row[rule["flag"]] = rng.random() < float(model["outside_rate"])
    _keep_flag(row, rule, rng, model["shapes"])


def _near_bound(rng: random.Random, place: dict[str, Any], bound: float) -> str:
    """A censored value within SPREAD_MARGIN of the sample's number, on the sample's side of the bound (shapes.against_bound)."""
    number, places = bound * float(place["ratio"]), int(place["decimals"])
    step = 10.0**-places
    low, high = number * (1 - SPREAD_MARGIN), number * (1 + SPREAD_MARGIN)
    # Never written on the bound or across it: either would turn a value that straddles the bound into one the range places.
    if number < bound:
        high = min(high, bound - step)
    elif number > bound:
        low = max(low, bound + step)
    else:
        low = high = bound
    span = _written((low, high), places) or (number, number)
    return f"{place['operator']}{rng.uniform(*span):.{places}f}{place['unit']}"


Span = tuple[float, float]


def _written(span: Span, places: int) -> Optional[Span]:
    """The span with its ends moved inward to numbers written with ``places`` decimals, so rounding a draw never leaves it; None when it holds no such number."""
    scale = 10**places
    # Rounded before ceil and floor: 0.72 * 10 is 7.199999999999999 in floating point and must count as 7.2.
    low, high = math.ceil(round(span[0] * scale, 9)) / scale, math.floor(round(span[1] * scale, 9)) / scale
    return (low, high) if low <= high else None


def _spread(spec: dict[str, Any]) -> Span:
    """The numbers a shape's samples show, lowest to highest, widened at each end by SPREAD_MARGIN of the end's own size."""
    low, high = float(spec["min"]), float(spec["max"])
    return low - SPREAD_MARGIN * abs(low), high + SPREAD_MARGIN * abs(high)


def _sides(bounds: Interval, spread: Span, outside: bool, step: float) -> list[Span]:
    """The parts of the spread inside the range, or below and above it, each end ``step`` off a bound the other side holds; an empty part is left out."""
    low, high = spread
    if outside:
        below = bounds.low - step if bounds.low_closed else bounds.low
        above = bounds.high + step if bounds.high_closed else bounds.high
        parts = [(low, min(below, high)), (max(above, low), high)]
    else:
        first = bounds.low if bounds.low_closed else bounds.low + step
        last = bounds.high if bounds.high_closed else bounds.high - step
        parts = [(max(first, low), min(last, high))]
    return [(a, b) for a, b in parts if a <= b]


def _uniform_over(rng: random.Random, parts: list[Span]) -> float:
    """A number drawn evenly over the parts taken together; a part that is one point is drawn as that point."""
    widths = [high - low for low, high in parts]
    if sum(widths) == 0:
        return rng.choice(parts)[0]
    low, high = rng.choices(parts, weights=widths)[0]
    return rng.uniform(low, high)


def _number_for(rng: random.Random, bounds: Interval, outside: bool, places: int, spread: Span) -> str:
    """A number inside the range or outside it, as asked, within the spread its samples show, written in ``places`` decimals.

    When the spread holds no such number on the asked side, the number is drawn anywhere in the
    spread and the flag then follows it (_keep_flag). A spread narrower than one step of the
    decimals gives its middle.
    """
    parts = [written for part in _sides(bounds, spread, outside, 10.0**-places) if (written := _written(part, places))]
    if not parts:
        whole = _written(spread, places)
        if whole is None:
            return f"{sum(spread) / 2:.{places}f}"
        parts = [whole]
    return f"{_uniform_over(rng, parts):.{places}f}"


def _placed(rng: random.Random, value: str, bounds: Interval, outside: bool, shapes: dict[str, Any]) -> str:
    """The value with its number redrawn inside or outside the range, in its own decimals, within the spread of its shape's samples.

    A word, or a number whose shape the samples give no spread for, is left as it is.
    """
    if shape_of(value) == NUMBER and NUMBER in shapes:
        return _number_for(rng, bounds, outside, decimals(value), _spread(shapes[NUMBER]))
    censored = split_censored(value)
    if censored is None or CENSORED not in shapes:
        return value
    operator, number, unit = censored
    return f"{operator}{_number_for(rng, bounds, outside, decimals(number), _spread(shapes[CENSORED]))}{unit}"


def _flag_from_value(row: dict[str, Any], rule: dict[str, str]) -> None:
    """Set the flag from value and range wherever the call is certain."""
    call = out_of_range(row.get(rule["value"]), row.get(rule["range"]))
    if call is not None:
        row[rule["flag"]] = call


def _keep_flag(row: dict[str, Any], rule: dict[str, str], rng: random.Random, shapes: dict[str, Any]) -> None:
    """Make the row's flag agree with its value and range.

    The number of a result, plain or censored, is redrawn inside or outside a numeric range as
    the drawn flag says, within the spread ``shapes`` gives it (_placed). The spread may hold no
    number on the flag's side, and a censored number can straddle a bound, so the flag is then
    set from the value wherever the call is certain; that last step is what makes the two agree.
    A null value or flag leaves the row as drawn.
    """
    value, flag = row.get(rule["value"]), row.get(rule["flag"])
    if not isinstance(value, str) or not isinstance(flag, bool):
        return
    bounds = parse_range(row.get(rule["range"]))
    if bounds is not None:
        row[rule["value"]] = _placed(rng, value, bounds, flag, shapes)
    _flag_from_value(row, rule)


def generate_documents(schema: dict[str, Any], count: int, seed: int, hints: dict[str, dict[str, Any]] | None = None) -> list[Any]:
    if count < 1:
        raise ValueError("count must be at least 1")
    if not isinstance(schema, dict) or "root" not in schema:
        raise SchemaError("schema must be an object with a 'root' node")
    try:
        refs, shared = reference_hints(hints), shared_hints(hints)
    except HintError as exc:
        raise SchemaError(str(exc)) from exc
    # Salted, so the stream differs from random.Random(seed) elsewhere. This repo's member
    # generator draws its ids from random.Random(11) to (15); unsalted, datagen seeds 11 to 15
    # drew the same ids and the leak check found the seeded members' result ids in the output.
    rng = random.Random(f"datagen:{seed}")
    root = apply_hints(schema["root"], hints)
    check_node(root)
    return [_document(root, rng, refs, shared) for _ in range(count)]


def _document(root: dict[str, Any], rng: random.Random, refs: dict[str, tuple[str, Optional[str]]], shared: dict[str, str]) -> Any:
    """One document: its values drawn, shared values made one, catalogs and flags settled given those, then each ``ref`` copied from its target."""
    document = generate(root, rng)
    if isinstance(document, _Pending):
        raise SchemaError("a ref hint on the document itself has nothing to refer to")
    try:
        _share(document, shared)
        _settle(document, root, rng)
        _refer(document, rng, refs)
    except HintError as exc:
        raise SchemaError(str(exc)) from exc
    return document


def _share(document: Any, shared: dict[str, str]) -> None:
    """Give each ``shared_within`` field the first value drawn for it under its enclosing element."""
    first: dict[tuple[str, int], Any] = {}
    for container, key, path, value, ancestors in list(leaves(document)):
        if path in shared:
            container[key] = first.setdefault((path, id(scope_of(ancestors, shared[path], path))), value)


def _refer(document: Any, rng: random.Random, refs: dict[str, tuple[str, Optional[str]]]) -> None:
    """Fill each ``ref`` field with a value found at its target."""
    for container, key, path, value, ancestors in list(leaves(document)):
        if not isinstance(value, _Pending):
            continue
        target, within = refs[path]
        found = [v for v in values_at(scope_of(ancestors, within, path), relative(target, within)) if not isinstance(v, (_Pending, dict, list)) and v is not None]
        if not found:
            raise SchemaError(f"{path}: nothing to refer to at {target}" + (f" within {within}" if within else ""))
        container[key] = rng.choice(sorted(set(found), key=repr))
