"""Product event tracking with the schema checked at emit time.

Every event names a schema in dataplatform/registry/<event>/<major>.<minor>.json. The client
validates the envelope and the properties before anything is written. An invalid event is
counted and dropped, so this client never writes a bad event. Bronze is not validated on load:
an event another writer put there is found by `stored_event_problems` in dataplatform/checks.py,
which the fault matrix and promotion both run.

Events carry a salted hash of the member id (`member_key`), never the id itself.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

import jsonschema_rs

from dataplatform.faults import plant_registry

REGISTRY = Path(__file__).resolve().parent / "registry"
# Synthetic salt. A deployment would read it from a secret store.
MEMBER_KEY_SALT = "tidewrack-synthetic-salt:"


def member_key(member_id: str) -> str:
    """The pseudonymous key events and gold tables use. The pipeline computes the same value in SQL."""
    return hashlib.sha256((MEMBER_KEY_SALT + member_id).encode("utf-8")).hexdigest()


def parse_version(text: str) -> tuple[int, int]:
    major, _, minor = text.partition(".")
    if not (major.isdigit() and minor.isdigit()):
        raise ValueError(f"version must be <major>.<minor>, got {text!r}")
    return int(major), int(minor)


@dataclass(frozen=True)
class Registry:
    """Event name to {version: JSON Schema of the properties}, plus the shared envelope schema."""

    schemas: dict[str, dict[str, dict[str, Any]]]
    envelope: dict[str, Any]

    def versions(self, event: str) -> list[str]:
        if event not in self.schemas:
            raise KeyError(f"unknown event {event!r}; registered: {', '.join(sorted(self.schemas))}")
        return sorted(self.schemas[event], key=parse_version)

    def latest(self, event: str) -> str:
        return self.versions(event)[-1]

    def schema(self, event: str, version: str) -> dict[str, Any]:
        if version not in self.schemas.get(event, {}):
            raise KeyError(f"{event} has no version {version}; registered: {', '.join(self.versions(event))}")
        return self.schemas[event][version]


def load_registry(root: Path = REGISTRY, faults: frozenset[str] = frozenset()) -> Registry:
    """Read every schema file under root, with any planted registry fault applied. Raises ValueError on a misnamed file or an unknown fault."""
    schemas: dict[str, dict[str, dict[str, Any]]] = {}
    for path in sorted(root.glob("*/*.json")):
        parse_version(path.stem)
        schemas.setdefault(path.parent.name, {})[path.stem] = json.loads(path.read_text(encoding="utf-8"))
    plant_registry(schemas, faults)
    envelope = json.loads((root / "_envelope.json").read_text(encoding="utf-8"))
    return Registry(schemas, envelope)


@dataclass
class Tracker:
    """Validates and writes events. `sink` receives each accepted event as a dict.

    `pinned` maps an event to the schema version this client ships with; without a pin the
    client uses the latest registered version.
    """

    registry: Registry
    sink: Callable[[dict[str, Any]], None]
    pinned: dict[str, str] = field(default_factory=dict)
    validate: bool = True  # a client that ships with this off writes whatever it is given
    accepted: int = 0
    rejected: Counter[str] = field(default_factory=Counter)
    reasons: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._validators: dict[tuple[str, str], Any] = {}
        self._envelope = jsonschema_rs.validator_for(self.registry.envelope)

    def _validator(self, event: str, version: str) -> Any:
        key = (event, version)
        if key not in self._validators:
            self._validators[key] = jsonschema_rs.validator_for(self.registry.schema(event, version))
        return self._validators[key]

    def problems(self, record: dict[str, Any]) -> list[str]:
        """Why a record would be rejected; empty when it is valid."""
        found = [f"envelope: {e.message}" for e in self._envelope.iter_errors(record)]
        event, version = record.get("event"), record.get("version")
        if not isinstance(event, str) or not isinstance(version, str):
            return found or ["envelope: event and version must be strings"]
        try:
            validator = self._validator(event, version)
        except KeyError as exc:
            return found + [str(exc.args[0])]
        return found + [f"{event} {version}: {e.message}" for e in validator.iter_errors(record.get("properties"))]

    def emit(
        self,
        event: str,
        member_id: str,
        occurred_at: str,
        properties: dict[str, Any],
        version: Optional[str] = None,
        event_id: Optional[str] = None,
    ) -> bool:
        """Write the event if it is valid. Returns False, and counts it, when it is not."""
        if version is None:
            version = self.pinned.get(event) or (self.registry.latest(event) if event in self.registry.schemas else "0.0")
        record = {
            "event_id": event_id or str(uuid.uuid4()),
            "event": event,
            "version": version,
            "member_key": member_key(member_id),
            "occurred_at": occurred_at,
            "properties": properties,
        }
        found = self.problems(record) if self.validate else []
        if found:
            self.rejected[event] += 1
            self.reasons.append(f"{record['event_id']}: {found[0]}")
            return False
        self.accepted += 1
        self.sink(record)
        return True
