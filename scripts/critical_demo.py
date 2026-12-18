"""Show critical-value escalation end to end, then plant six faults and show the check that catches each.

    python scripts/critical_demo.py        # or: make critical-demo

Drives the app in process with a clock the script moves, so a 30-minute deadline passes at once.
In order: a critical value stored before the app started, held from startup on the results page
and on the member gateway, in a requisition that is stored as reviewed and reads as not reviewed
while its results are held, and whose action plan waits for a clinician; the seeded results on both sides of each shape of critical tier the
catalog states, for a male and a female member; a censored ">512" held; an acknowledgement and a
release tied to the version, in a requisition that reads reviewed by the releasing clinician once
nothing of it is held; a released value that a backfill rewrites, held and alerted again, which
takes the review away; a worse correction after an acknowledgement, which alerts again and needs a
new acknowledgement; the history of a result corrected out of range, with its unreleased versions
hidden; the action plan of a member seeded with nothing withheld, which waits while a critical value
is held and names the release once it is released; a failure in the tier reader, which holds the
value. After every step the app is compared with the timeline oracle (oracles/escalation.py). Then
six faults are planted one at a time, each against the check written for it.

Exit code 1 if the app and the oracle disagree at any step, or if a planted fault leaves its check green.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.critical_tiers import Priority  # noqa: E402
from app.store import MemberRecord  # noqa: E402
from tests.api.critical_checks import (  # noqa: E402
    CLINICIAN,
    CRITICAL_CHECKS,
    FAILING_TEXT,
    GLUCOSE,
    LAB_APP,
    MIRROR,
    REWRITTEN,
    SEEDED_HELD,
    TRIGLYCERIDES,
    WINDOWS,
    Bench,
    Kind,
    Run,
    add_reviewed_requisition,
    bench,
    labelled,
    review_text,
)
from tests.services.checks import stubbed_gateway  # noqa: E402

# Each fault with the check written to catch it.
PLANTED = (
    ("critical_seeded_shown", "seeded_critical_results_are_held_and_alerted"),
    ("critical_history_after_correction", "history_shows_no_unreleased_critical_version"),
    ("critical_release_after_worsening", "worse_correction_needs_a_new_acknowledgement"),
    ("critical_release_covers_rewritten_row", "a_released_row_rewritten_outside_the_feed_is_held_and_alerted"),
    ("critical_requisition_reviewed_while_held", "a_requisition_with_a_held_result_is_not_reviewed"),
    ("critical_plan_reads_stored_review", "the_action_plan_follows_the_hold"),
)
# Each shape of critical object the catalog states, with seeded texts on both sides of its bounds: (what the row
# states, the biomarker's name, the texts).
SHAPES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ('priority 1 off, priority 2 the one word "DETECTED"', "Hepatitis C RNA", ("DETECTED", "Detected", "NOT DETECTED", "NOT  DETECTED", "POSITIVE", "NEGATIVE")),
    ("priority 2 with three words", "HIV Ag/Ab Screen", ("REPEATEDLY REACTIVE", "Repeatedly Reactive", "REPEATEDLY  REACTIVE", "NON-REACTIVE", "EQUIVOCAL")),
    ('priority 1 with a low side "[,40]" and a high side "[400,]"', "Glucose", ("40", "40.01", "<40", "<41", "400")),
    ('priority 1 open at its low cutoff "[,2.5)", priority 2 "[2.5,3]"', "Potassium", ("2.49", "2.5", "3", "3.01")),
    ('priority 2 "[0,20)", which starts at zero', "Platelet Count", ("<5", "19", "20", "<=20")),
    ('both flags off beside the list "[9,]"', "Hemoglobin A1c", ("9", "12.5", ">17.1")),
    ('priority 2 "(1000,]" on the Male row; the Female row has no critical object', "Ferritin", ("1000", "1000.01", ">1000")),
)
OUTREACH = "outreach task opened (a to-do to contact the member, closed when the escalation closes)"


class Demo:
    """Prints each step with the clock time, and collects every disagreement with the oracle."""

    def __init__(self, run: Run) -> None:
        self.run = run
        self.problems: list[str] = []

    def say(self, text: str) -> None:
        print(f"  {self.run.bench.clock.now:%H:%M}  {text}")

    def checked(self) -> None:
        self.problems += self.run.disagreements()

    def member_sees(self, name: str, label: str) -> None:
        row = self.run.row(name)
        shown = "no row" if row is None else "placeholder, no value: a clinician is reviewing this result" if row["held"] else f"{row['display']} {row['unit'] or ''}".strip()
        self.say(f"member's results page, {label}: {shown}")
        self.checked()

    def requisition_reads(self, requisition: str, when: str) -> None:
        """Print what the requisition says about review on the lab app's route; a problem if the mirror's route says anything else."""
        seen = self.run.observed_reviews()
        self.say(f"the requisition as the member reads it, {when}: {review_text(seen[LAB_APP][requisition])}")
        if seen[MIRROR][requisition] != seen[LAB_APP][requisition]:
            self.problems.append(f"{MIRROR} says {review_text(seen[MIRROR][requisition])} about the requisition {when}")
        self.checked()

    def arrive(self, name: str, kind: Kind, text: str, version: int = 1, requisition: Optional[str] = None, record: Optional[MemberRecord] = None) -> None:
        self.run.arrive(name, kind, text, version=version, requisition=requisition, record=record)
        latest = self.run.latest(name)
        what = f"{name} {text} arrives through the lab feed as version {version}"
        if latest is None:
            self.say(f"{what}; it is in no critical tier, so no alert")
        elif latest["state"] == "corrected":
            self.say(f"{what}; it is in no critical tier, so {latest['id']} closes as corrected")
        else:
            again = " again" if sum(a["to"] == "on-call" for a in latest["alerts"]) > 1 else ""
            self.say(f"{what}; alert {latest['id']} to on-call{again}: priority {latest['tier']} ({latest['cause']}), deadline {latest['deadline'][11:16]}")
        self.checked()

    def clinician(self, name: str, action: str, version: Optional[int] = None, tier: Optional[Priority] = None) -> int:
        status = self.run.clinician(name, action, version=version, tier=tier)
        latest = self.run.latest(name) or {}
        named = f"version {version if version is not None else latest.get('version')}"
        if action == "acknowledge":
            named += f", priority {tier if tier is not None else latest.get('tier')}"
        closed = "; the outreach task closes" if status == 200 and latest.get("outreach_closed_at") else ""
        verdict = "accepted" if status == 200 else f"refused with HTTP {status}"
        self.say(f"{CLINICIAN['X-Clinician-Id']} {action}s {latest.get('id')} naming {named}: {verdict}{closed}")
        self.checked()
        return status

    def plan_reads(self, record: MemberRecord, when: str) -> None:
        self.say(f"the action plan as the member reads it, {when}: {plan_text(self.run.action_plan(record))}")
        self.checked()


def plan_text(plan: dict[str, Any]) -> str:
    return f"{plan['status']}, reviewed_at {plan['reviewed_at'] or 'null'}"


def seeded(run: Run) -> list[str]:
    print("1. A critical value stored before the app started")
    row = next(r for r in run.record.results if r["biomarkerName"] == "Glucose" and r["testResult"] == "400")
    run.note_read()
    listed: list[dict[str, Any]] = run.bench.client.get("/clinician/escalations", headers=CLINICIAN).json()
    alert = next((e for e in listed if e["result_id"] == row["id"]), None)
    print(f"  14:00  {len(listed)} critical values were in the store at startup; each got an alert to on-call at 14:00 ({listed[0]['id']} to {listed[-1]['id']})")
    shown = next(r for r in run.bench.client.get(f"/members/{run.record.id}/results", headers=run.member).json() if r["id"] == row["id"])
    print(f"  14:00  one is glucose 400 mg/dL: alert {alert and alert['id']}, priority {alert and alert['tier']}")
    print(f"  14:00  member's results page, that glucose: {'placeholder, no value' if shown['held'] else shown['display']}")
    gateway = TestClient(stubbed_gateway(_lab_app(run)))
    labs = gateway.get(f"/members/{run.record.id}/overview", headers=run.member).json()["labs"]
    through = next(r for r in labs if r["id"] == row["id"])
    print(f"  14:00  member gateway's overview, that glucose: {'placeholder, no value' if through['held'] else through['display']} (the gateway reads results through the lab app's gate)")
    stored = run.record.payload[0]
    print(f"  14:00  its requisition is stored as status {stored['status']}, reviewed {str(stored['reviewed']).lower()}, dateTimeReviewed {stored['dateTimeReviewed']}, "
          f"reviewingPhysician {' '.join(stored['reviewingPhysician'].values())}")
    reads = run.observed_reviews()[LAB_APP][str(stored["id"])]
    held = sum(e["member_id"] == run.record.id for e in listed)
    print(f"  14:00  with {held} of its results held the member reads: {review_text(reads)}")
    plan = run.action_plan(run.record)
    print(f"  14:00  and the member's action plan reads: {plan_text(plan)}")
    if alert is None or not shown["held"] or not through["held"] or reads.reviewed or plan["reviewed_at"] is not None:
        return ["the seeded glucose 400 was shown or not alerted, or its requisition or the action plan reads reviewed"]
    return []


@dataclass(frozen=True)
class Page:
    """One member's results page, and the priority and cause of the alert for each result that has one."""

    record: MemberRecord
    rows: dict[str, dict[str, Any]]
    alerts: dict[str, tuple[int, str]]

    @classmethod
    def read(cls, fresh: Bench, record: MemberRecord) -> Page:
        rows = fresh.client.get(f"/members/{record.id}/results", headers={"X-Member-Id": record.id}).json()
        listed = fresh.client.get("/clinician/escalations", headers=CLINICIAN).json()
        return cls(record, {row["id"]: row for row in rows}, {e["result_id"]: (e["tier"], e["cause"]) for e in listed})

    def seen(self, name: str, texts: tuple[str, ...]) -> str:
        """What the page shows for each seeded text of one biomarker: the value, or that it is held, at which priority, and why
        when it is not a value in a tier."""
        said = []
        for text in texts:
            seeded = next(r["id"] for r in self.record.results if r["biomarkerName"] == name and r["testResult"] == text)
            said.append(_withheld(text, self.alerts.get(seeded)) if self.rows[seeded]["held"] else f"{text} shown")
        return ", ".join(said)


def _withheld(text: str, alert: Optional[tuple[int, str]]) -> str:
    if alert is None:
        return f"{text} withheld with no alert"
    tier, cause = alert
    return f"{text} withheld at priority {tier}" + ("" if cause == "critical" else f" ({cause})")


def seeded_shapes(run: Run) -> list[str]:
    """Print the seeded results around each tier shape as a male and a female member see them; a problem for each shape where they should differ and do not, or should not and do."""
    print("\n2. The seeded results on both sides of each tier shape the catalog states")
    male = run.record
    female = labelled(run.bench, "drawn_after_midnight")  # the one female member seeded with her critical results
    run.note_read()
    pages = [Page.read(run.bench, member) for member in (male, female)]
    problems = []
    for stated, name, texts in SHAPES:
        his, hers = (page.seen(name, texts) for page in pages)
        print(f"  14:00  {name}, {stated}:")
        if name == "Ferritin":
            print(f"           the male member:   {his}")
            print(f"           the female member: {hers}")
        else:
            print(f"           {his}")
        if (his == hers) == (name == "Ferritin"):
            problems.append(f"{name}: the male member sees [{his}] and the female member [{hers}]")
    return problems


def _lab_app(run: Run) -> FastAPI:
    app = run.bench.client.app
    if not isinstance(app, FastAPI):
        raise TypeError("the bench's client does not wrap a FastAPI app")
    return app


def fresh_run(failing: frozenset[str] = frozenset()) -> Run:
    fresh = bench(frozenset(), failing=failing)
    record = fresh.store.get(fresh.store.ids()[0])
    if record is None:
        raise LookupError("the seeded store has no members")
    return Run(fresh, record)


def timeline() -> list[str]:
    run = fresh_run()
    minutes = {tier: int(window.total_seconds() // 60) for tier, window in WINDOWS.items()}
    print(f"Policy for this demo: priority 1 acknowledged within {minutes[1]} minutes, priority 2 within {minutes[2]}; a held value shows only after a clinician releases it.\n")
    problems = seeded(run) + seeded_shapes(run)
    demo = Demo(run)
    print("\n3. A censored value above the priority 1 cutoff")
    demo.arrive("censored-glucose", GLUCOSE, ">512")
    demo.say(OUTREACH)
    demo.member_sees("censored-glucose", "censored-glucose")
    print("\n4. Acknowledge and release, each naming the version, in a second requisition that has no other result")
    second = add_reviewed_requisition(run.record)
    demo.requisition_reads(second, "as stored, before anything arrives")
    demo.arrive("triglycerides", TRIGLYCERIDES, "333.25", requisition=second)
    demo.requisition_reads(second, "while that result is held")
    run.advance(12)
    demo.clinician("triglycerides", "acknowledge")
    run.advance(3)
    demo.clinician("triglycerides", "release")
    demo.member_sees("triglycerides", "triglycerides")
    demo.requisition_reads(second, "after the release")
    print("\n5. A released value rewritten outside the feed")
    run.advance(2)
    run.rewrite("triglycerides", REWRITTEN)
    demo.say(f"a backfill rewrites that triglycerides row in the store to {REWRITTEN} and keeps version 1; no feed message, no alert yet")
    demo.member_sees("triglycerides", "triglycerides")
    run.scrape()
    again = run.latest("triglycerides") or {}
    demo.say(f"a /metrics scrape: alert {again.get('id')} to on-call: priority {again.get('tier')}, about version {again.get('version')} with its new content; "
             "the release covered 333.25 only")
    demo.requisition_reads(second, "now that the rewritten row is held")
    print("\n6. A worse correction after an acknowledgement")
    demo.arrive("triglycerides-2", TRIGLYCERIDES, "333.75")
    run.advance(5)
    demo.clinician("triglycerides-2", "acknowledge")
    run.advance(5)
    demo.arrive("triglycerides-2", TRIGLYCERIDES, "912.75", version=2)
    latest = run.latest("triglycerides-2") or {}
    demo.say(f"{latest.get('id')} is {latest.get('state')} again: the acknowledgement of version 1 does not cover version 2")
    demo.clinician("triglycerides-2", "release", version=1)
    demo.member_sees("triglycerides-2", "triglycerides-2")
    demo.clinician("triglycerides-2", "acknowledge")
    demo.clinician("triglycerides-2", "release")
    demo.member_sees("triglycerides-2", "triglycerides-2")
    print("\n7. History after a correction out of range")
    demo.arrive("glucose", GLUCOSE, "437.25")
    demo.arrive("glucose", GLUCOSE, "612.5", version=2)
    demo.arrive("glucose", GLUCOSE, "95.5", version=3)
    history = run.bench.client.get(f"/members/{run.record.id}/results/{run.result_id('glucose')}/history", headers=run.member).json()
    versions = ", ".join(f"version {v['version']}: {_shown_version(v)}" for v in [*history["earlier"], history["current"]])
    demo.say(f"member's history of that glucose: {versions}")
    demo.say("superseded: replaced before anyone released it, so no clinician can release it now and it stays held")
    demo.checked()
    plan_follows_the_hold(demo)
    return problems + demo.problems + desk_error()


def plan_follows_the_hold(demo: Demo) -> None:
    print("\n8. The action plan of a member seeded with nothing withheld")
    ready = labelled(demo.run.bench, "reviewed")
    demo.plan_reads(ready, "before anything arrives")
    demo.arrive("their-glucose", GLUCOSE, "437.25", record=ready)
    demo.plan_reads(ready, "while that glucose is held")
    demo.run.advance(4)
    demo.clinician("their-glucose", "acknowledge")
    demo.clinician("their-glucose", "release")
    demo.plan_reads(ready, "after the release")


def _shown_version(version: dict[str, Any]) -> str:
    if not version["held"]:
        return str(version["display"])
    return "held (superseded), no value" if version["superseded"] else "held, no value"


def desk_error() -> list[str]:
    print(f"\n9. The tier reader fails (a second app, started fresh for this step, so its alert ids start again at esc-{SEEDED_HELD + 1:04d})")
    run = fresh_run(frozenset({FAILING_TEXT}))
    demo = Demo(run)
    demo.say(f"the tier reader is made to raise on the text {FAILING_TEXT}; the desk logs the error type and lab code, not the text")
    demo.arrive("glucose", GLUCOSE, FAILING_TEXT)
    demo.member_sees("glucose", "glucose")
    return demo.problems


def show_faults() -> list[str]:
    problems = []
    print("\n10. Six planted faults, each run against the check written for it")
    for fault, check in PLANTED:
        red = CRITICAL_CHECKS[check](frozenset({fault}))
        print(f"  {fault}: {check} went {'red' if red else 'GREEN'}")
        if red:
            print(f"    {red[0][:110]}")
        else:
            problems.append(f"{fault} left {check} green")
    return problems


@contextmanager
def app_logs_silenced() -> Iterator[None]:
    """Keep the app's log lines out of the printed timeline, and put logging back afterwards: tests run main() in their own process."""
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        yield
    finally:
        logging.disable(previous)


def main() -> int:
    with app_logs_silenced():
        problems = timeline()
        print(f"\n{'Every step matched the timeline oracle (oracles/escalation.py).' if not problems else 'The app and the oracle disagree:'}")
        for problem in problems:
            print(f"  {problem}")
        fault_problems = show_faults()
    for problem in fault_problems:
        print(f"  {problem}")
    return 1 if problems or fault_problems else 0


if __name__ == "__main__":
    sys.exit(main())
