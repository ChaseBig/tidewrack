"""The data checks the planted-fault matrix runs. Each returns problems; empty means it passed.

tests/dataplatform/test_data_faults.py plants each fault in dataplatform.faults and requires
the checks its CATCHES entry names, and no others, to go red, and every check here to be red for at
least one fault, so no check is one that cannot fail.

A fault in the lab integration is planted twice: in the two-day feed every other fault is planted
in, and in the five-day delivery of dataplatform/hl7_delivery.py, whose messages carry what the
two-day feed's do not (a facility that writes local time, a specimen segment ahead of the results,
a trend flag, a result the lab added). A check is red for such a fault when either build turns it
red. The five-day delivery is two members and no product events, so it is judged by the contract
checks and the two oracles and not by the volume and freshness monitors or the event checks. The
clean build is both feeds too. `examine` also says, for each feed, which generated checks went
red: those read no answer key, which the two oracles do.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Callable, Iterable

import duckdb

from dataplatform.contract import load_contracts
from dataplatform.contract_checks import generate, run_all
from dataplatform.evolution import registry_problems
from dataplatform.faults import READER_FAULTS, check_faults
from dataplatform.feed import Feed, build_feed
from dataplatform.hl7_delivery import delivery_feed
from dataplatform.oracle import compare, expected_gold, expected_silver_results
from dataplatform.pipeline import GOLD, build, rows
from dataplatform.policy import evaluate
from dataplatform.tracking import Registry, Tracker, load_registry


@dataclass
class Built:
    faults: frozenset[str]
    feed: Feed
    con: duckdb.DuckDBPyConnection
    registry: Registry
    _failed: dict[str, dict[str, list[str]]] = field(default_factory=dict)

    def failed(self, kind: str) -> dict[str, list[str]]:
        """Problems by generated check id for the checks of one kind (`contract` or `monitor`), run once for this build."""
        if kind not in self._failed:
            self._failed[kind] = run_all(self.con, generate(load_contracts(), now=self.feed.as_of), kind)
        return self._failed[kind]


def built(faults: frozenset[str] = frozenset()) -> Built:
    faults = check_faults(faults)
    feed = build_feed(faults)
    return Built(faults, feed, build(faults, feed=feed), load_registry(faults=faults))


def _flat(found: dict[str, list[str]]) -> list[str]:
    return [p for ps in found.values() for p in ps]


def contract_checks(b: Built) -> list[str]:
    return _flat(b.failed("contract"))


def freshness_volume_monitors(b: Built) -> list[str]:
    return _flat(b.failed("monitor"))


def gold_matches_oracle(b: Built) -> list[str]:
    expected, contracts = expected_gold(b.feed.truth), load_contracts()
    return [p for t in GOLD for p in compare(t, contracts[t].key, rows(b.con, t), expected[t])]


def silver_matches_oracle(b: Built) -> list[str]:
    """Each result's text is what the lab sent, and its unit, value and flags are what a member must be shown."""
    key = load_contracts()["silver_results"].key
    return compare("silver_results", key, rows(b.con, "silver_results"), expected_silver_results(b.feed.truth))


def phi_policy(b: Built) -> list[str]:
    return [str(f) for f in evaluate(b.con, b.faults, registry=b.registry)]


def event_schema_evolution(b: Built) -> list[str]:
    return registry_problems(b.registry)


def stored_event_problems(con: duckdb.DuckDBPyConnection, registry: Registry) -> list[str]:
    """Every stored event that fails its registered schema. Bronze is not validated on load, so this is the check."""
    problems = []
    checker = Tracker(registry, lambda _: None)
    stored = "SELECT event_id, event, version, member_key, occurred_at, properties FROM bronze_events"
    for event_id, event, version, key, occurred, props in con.execute(stored).fetchall():
        record = {"event_id": event_id, "event": event, "version": version, "member_key": key, "occurred_at": occurred, "properties": json.loads(props)}
        found = checker.problems(record)
        if found:
            problems.append(f"bronze_events {event_id}: {found[0]}")
    return problems


def events_valid_at_source(b: Built) -> list[str]:
    """Every malformed event the apps sent was rejected and counted, and every stored event is valid."""
    counted = [] if b.feed.rejected == b.feed.truth.invalid_sent else [f"{b.feed.truth.invalid_sent} malformed event(s) sent, {b.feed.rejected} rejected at the source"]
    return counted + stored_event_problems(b.con, b.registry)


DATA_CHECKS: dict[str, Callable[[Built], list[str]]] = {
    "contract_checks": contract_checks,
    "freshness_volume_monitors": freshness_volume_monitors,
    "gold_matches_oracle": gold_matches_oracle,
    "silver_matches_oracle": silver_matches_oracle,
    "phi_policy": phi_policy,
    "event_schema_evolution": event_schema_evolution,
    "events_valid_at_source": events_valid_at_source,
}


DELIVERY_CHECKS = ("contract_checks", "gold_matches_oracle", "silver_matches_oracle")
TWO_DAY_FEED = "two-day feed"
FIVE_DAY_DELIVERY = "five-day delivery"


@dataclass(frozen=True)
class Examined:
    """What a build with some faults planted shows."""

    red: dict[str, list[str]]  # problems by data check
    without_answer_key: dict[str, list[str]]  # feed to the generated checks red on it, none of which reads the answer key


def built_delivery(faults: frozenset[str] = frozenset()) -> Built:
    """The five-day delivery filed by the integration `faults` chooses, and every layer built from it."""
    feed = delivery_feed(check_faults(faults))
    return Built(faults, feed, build(feed=feed), load_registry())


def _examined(b: Built, checks: Iterable[str], generated_kinds: Iterable[str]) -> tuple[dict[str, list[str]], list[str]]:
    """Problems by data check, and the ids of the generated checks of `generated_kinds` that failed. Closes the build."""
    try:
        red = {name: problems for name in checks if (problems := DATA_CHECKS[name](b))}
        return red, sorted(check for kind in generated_kinds for check in b.failed(kind))
    finally:
        b.con.close()


def examine(faults: frozenset[str]) -> Examined:
    """A build with `faults` planted. When they are faults of the lab integration only, or none, the five-day delivery is built too."""
    red, generated = _examined(built(faults), DATA_CHECKS, ("contract", "monitor"))
    without_answer_key = {TWO_DAY_FEED: generated}
    if faults <= set(READER_FAULTS):
        delivery_red, without_answer_key[FIVE_DAY_DELIVERY] = _examined(built_delivery(faults), DELIVERY_CHECKS, ("contract",))
        for name, problems in delivery_red.items():
            red.setdefault(name, []).extend(f"{FIVE_DAY_DELIVERY}: {problem}" for problem in problems)
    return Examined(red, without_answer_key)


def red_checks(faults: frozenset[str]) -> dict[str, list[str]]:
    """Problems by data check for a build with `faults` planted."""
    return examine(faults).red
