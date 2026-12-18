"""Lab-visit scheduling behind a lab-partner adapter.

A production product asks its lab partner for open draw times and books through
it; the browser never talks to the partner directly. This module models that
boundary with an in-memory partner so tests can control it: take a slot out
from under a member, make the partner time out, or make it fail.

Two planted faults (named in LRD_FAULTS) reproduce classes of scheduling bug:

- stale_slot: booking trusts the slot list the API cached when it showed the
  times, and never reserves with the partner. A slot another patient took in
  between is "booked" anyway, so two people have the same draw time.
- tz_shift: slot labels are rendered from UTC instead of the lab's local
  time, so a 7:00 AM draw is shown as 1:00 PM.
- booking_retry_not_idempotent: booking ignores the Idempotency-Key. A retry
  after a lost response is treated as a new booking, so the member is told the
  slot is gone while the partner has it reserved for them.

A member cancels a visit through the scheduler, which releases the slot at the
partner first. When the partner cannot answer, the visit stays booked, so the app
never shows a visit as cancelled that the lab still holds. A cancelled visit keeps
its place among the appointments, so appointment ids are never reused.

Booking is idempotent per member and key. The key travels to the partner, so
when the partner commits and its response is lost (fail_next =
"timeout_after_commit"), the retry gets the same confirmation instead of a
"slot taken". A retry after the API itself answered returns the same appointment.
A retry whose appointment has since been cancelled is refused (KeyForCancelledVisit)
and books nothing: the key named one booking, and that booking is gone.
"""

from __future__ import annotations

import random
import threading
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone
from time import sleep
from typing import Optional
from zoneinfo import ZoneInfo

from app.tracing import span

SLOT_MINUTES = 10
OPEN_AT = time(7, 0)
CLOSE_AT = time(11, 0)  # fasting draws are morning-only
BOOKING_WINDOW_DAYS = 30


@dataclass(frozen=True)
class Lab:
    id: str
    name: str
    timezone: str

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


LABS: tuple[Lab, ...] = (
    Lab("lab-lincoln", "Partner Lab, Lincoln NE", "America/Chicago"),
    Lab("lab-omaha", "Partner Lab, Omaha NE", "America/Chicago"),
    Lab("lab-phoenix", "Partner Lab, Phoenix AZ", "America/Phoenix"),
)


class PartnerError(Exception):
    """The lab partner could not answer."""

    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


class SlotTaken(Exception):
    """The slot was free when listed but someone else has it now."""


class SlotNotOffered(Exception):
    """The requested time is not a slot this lab offers."""


class MemberBusy(Exception):
    """The member already has a visit that overlaps this time, at any lab."""


class KeyReused(Exception):
    """An Idempotency-Key the member already used for a different booking."""


class KeyForCancelledVisit(Exception):
    """An Idempotency-Key whose booking the member has since cancelled. Replaying it would report a visit that no longer exists."""


class AppointmentNotFound(Exception):
    """No visit with this id belongs to the member, or it is already cancelled."""


class VisitStarted(Exception):
    """The visit's start time has passed, so it can no longer be cancelled."""


def slot_grid(lab: Lab, day: date) -> list[datetime]:
    """Every slot start for a lab on a day, in UTC. Weekdays only."""
    if day.weekday() >= 5:
        return []
    local = datetime.combine(day, OPEN_AT, tzinfo=lab.tz)
    end = datetime.combine(day, CLOSE_AT, tzinfo=lab.tz)
    out = []
    while local < end:
        out.append(local.astimezone(timezone.utc))
        local += timedelta(minutes=SLOT_MINUTES)
    return out


@dataclass
class FakeLabPartner:
    """In-memory stand-in for the lab partner's scheduling API.

    Seeded so roughly a quarter of slots are already held by other patients.
    """

    seed: int = 0
    labs: tuple[Lab, ...] = LABS
    holders: dict[tuple[str, datetime], str] = field(default_factory=dict)
    # "timeout" or "error": the next call fails before doing anything. "timeout_after_commit": the
    # next reservation is made and then its response is lost. Cleared after one call.
    fail_next: Optional[str] = None
    # Seconds the next call waits before it does anything, as a slow partner would. Cleared after one call.
    delay_next: float = 0.0
    calls: int = 0
    _by_key: dict[tuple[str, str], tuple[str, datetime, str]] = field(default_factory=dict)
    _seeded_days: set[tuple[str, date]] = field(default_factory=set)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False, compare=False)

    def lab(self, lab_id: str) -> Optional[Lab]:
        return next((lab for lab in self.labs if lab.id == lab_id), None)

    def _check_failure(self, committing: bool = False) -> bool:
        """Wait the planned delay, then raise the planned failure. Returns True when a reservation must commit and then fail.

        The plan is taken under the lock, so two calls at once cannot both take one planned delay or failure.
        """
        with self._lock:
            self.calls += 1
            delay, self.delay_next = self.delay_next, 0.0
            kind, self.fail_next = self.fail_next, None
        if delay:
            sleep(delay)
        if kind is None:
            return False  # mutation: equivalent the three callers (open_slots, reserve, release) only discard the result or test it with `if`, where None and False act alike
        if kind == "timeout_after_commit" and committing:
            return True
        raise PartnerError("timeout" if kind == "timeout_after_commit" else kind)

    def _seed_day(self, lab: Lab, day: date) -> None:
        with self._lock:
            if (lab.id, day) in self._seeded_days:
                return
            self._seeded_days.add((lab.id, day))
            rng = random.Random(f"{self.seed}:{lab.id}:{day.isoformat()}")
            for start in slot_grid(lab, day):
                if rng.random() < 0.25:
                    self.holders.setdefault((lab.id, start), "other-patient")

    def open_slots(self, lab_id: str, day: date) -> list[datetime]:
        self._check_failure()
        lab = self.lab(lab_id)
        if lab is None:
            raise KeyError(lab_id)
        self._seed_day(lab, day)
        return [s for s in slot_grid(lab, day) if (lab_id, s) not in self.holders]

    def reserve(self, lab_id: str, start: datetime, holder: str, key: Optional[str] = None) -> str:
        """Hold the slot for `holder`. With a key, a repeat of the same reservation returns the
        first confirmation instead of failing as taken, the way partner APIs with idempotency keys do."""
        lose_response = self._check_failure(committing=True)
        lab = self.lab(lab_id)
        if lab is None:
            raise KeyError(lab_id)
        start = start.astimezone(timezone.utc)
        day = start.astimezone(lab.tz).date()
        confirmation = f"conf-{lab_id}-{start:%Y%m%d%H%M}"
        # The server runs handlers on a thread pool. Checking the slot and taking it must be
        # one step, or two requests for the same slot can both pass the check.
        with self._lock:
            if key is not None and (holder, key) in self._by_key:
                if self._by_key[(holder, key)] != (lab_id, start, confirmation):
                    raise SlotTaken(f"key {key} was used for another reservation")
                return confirmation
            self._seed_day(lab, day)
            if start not in slot_grid(lab, day):
                raise SlotNotOffered(start.isoformat())
            if (lab_id, start) in self.holders:
                raise SlotTaken(start.isoformat())
            self.holders[(lab_id, start)] = holder
            if key is not None:
                self._by_key[(holder, key)] = (lab_id, start, confirmation)
        if lose_response:
            raise PartnerError("timeout")
        return confirmation

    def take(self, lab_id: str, start: datetime, holder: str = "other-patient") -> None:
        """Test hook: another patient books this slot directly with the partner."""
        lab = self.lab(lab_id)
        if lab is None:
            raise KeyError(lab_id)
        self._seed_day(lab, start.astimezone(lab.tz).date())
        self.holders[(lab_id, start.astimezone(timezone.utc))] = holder

    def release(self, lab_id: str, start: datetime, holder: str) -> None:
        """Give up `holder`'s reservation of a slot. A slot held by someone else is left alone."""
        self._check_failure()
        with self._lock:
            slot = (lab_id, start.astimezone(timezone.utc))
            if self.holders.get(slot) == holder:
                del self.holders[slot]

    def holder_of(self, lab_id: str, start: datetime) -> Optional[str]:
        return self.holders.get((lab_id, start.astimezone(timezone.utc)))


def slot_label(start: datetime, lab: Lab, faults: frozenset[str]) -> str:
    shown = start.astimezone(timezone.utc) if "tz_shift" in faults else start.astimezone(lab.tz)
    return shown.strftime("%I:%M %p").lstrip("0")


@dataclass(frozen=True)
class Appointment:
    id: str
    member_id: str
    lab_id: str
    start: datetime
    confirmation: Optional[str]
    cancelled: bool = False


@dataclass
class Scheduler:
    """The API's side of the integration: lists slots and books through the partner."""

    partner: FakeLabPartner
    faults: frozenset[str]
    now: datetime
    # The one owner of appointment state, in the order the ids were issued, cancelled visits included.
    _by_id: dict[str, Appointment] = field(default_factory=dict)
    # (member, Idempotency-Key) -> (lab, start, appointment id) of the booking the key made.
    _by_key: dict[tuple[str, str], tuple[str, datetime, str]] = field(default_factory=dict)
    _offered: dict[tuple[str, date], list[datetime]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)
    _member_locks: dict[str, threading.Lock] = field(default_factory=dict, repr=False, compare=False)

    @property
    def appointments(self) -> list[Appointment]:
        """Every appointment issued, cancelled ones included, in the order the ids were issued."""
        with self._lock:
            return list(self._by_id.values())

    def _member_lock(self, member_id: str) -> threading.Lock:
        with self._lock:
            return self._member_locks.setdefault(member_id, threading.Lock())

    def booking_window(self, lab: Lab) -> tuple[date, date]:
        """First and last bookable dates in the lab's own calendar. "Today" is the lab's date, not UTC's."""
        today = self.now.astimezone(lab.tz).date()
        return today, today + timedelta(days=BOOKING_WINDOW_DAYS)

    def validate_day(self, day: date, lab: Lab) -> Optional[str]:
        """Why a lab-local date cannot be booked, or None."""
        first, last = self.booking_window(lab)
        if day < first:
            return "date is in the past"
        if day > last:
            return f"date is more than {BOOKING_WINDOW_DAYS} days out"
        return None

    def list_slots(self, lab: Lab, day: date) -> list[datetime]:
        with span("partner.open_slots", **{"lab.id": lab.id}) as current:
            try:
                listed = self.partner.open_slots(lab.id, day)
            except PartnerError as exc:
                current.set_attribute("partner.outcome", exc.kind)
                raise
            current.set_attribute("partner.outcome", "ok")
        slots = [s for s in listed if s > self.now]
        self._offered[(lab.id, day)] = slots
        return slots

    def book(self, member_id: str, lab: Lab, start: datetime, key: Optional[str] = None) -> Appointment:
        appt, _ = self.book_once(member_id, lab, start, key)
        return appt

    def book_once(self, member_id: str, lab: Lab, start: datetime, key: Optional[str] = None) -> tuple[Appointment, bool]:
        """Book, or return the appointment this member's key already made. The flag is True for a replay."""
        start = start.astimezone(timezone.utc)
        if "booking_retry_not_idempotent" in self.faults:
            key = None  # variant selected by LRD_FAULTS: the key is dropped, so every retry is a new booking
        # One person cannot be at two draws at once. The check, the partner call and the append
        # are one step per member: otherwise two concurrent requests for two labs both pass the
        # check while the partner is slow. Other members are not held up. The same lock makes
        # two concurrent requests with one key book once.
        with self._member_lock(member_id):
            if key is not None and (member_id, key) in self._by_key:
                lab_id, first_start, appt_id = self._by_key[(member_id, key)]
                if (lab_id, first_start) != (lab.id, start):
                    raise KeyReused(key)
                first = self._by_id[appt_id]
                if first.cancelled:
                    raise KeyForCancelledVisit(key)
                return first, True
            if start <= self.now:
                raise SlotNotOffered("slot is in the past")
            appt = self._book_locked(member_id, lab, start, key)
            if key is not None:
                self._by_key[(member_id, key)] = (lab.id, start, appt.id)
            return appt, False

    def _book_locked(self, member_id: str, lab: Lab, start: datetime, key: Optional[str] = None) -> Appointment:
        day = start.astimezone(lab.tz).date()
        # A time off the lab's grid is refused as such before anything else, so the member is not
        # told about a clash with a visit for a time the lab never offers.
        if start not in slot_grid(lab, day):
            raise SlotNotOffered(start.isoformat())
        # Checked before the partner is asked, so a second lab's slot is never reserved and then abandoned.
        visit = timedelta(minutes=SLOT_MINUTES)
        if any(abs(a.start - start) < visit for a in self.for_member(member_id)):
            raise MemberBusy(start.isoformat())
        if "stale_slot" in self.faults:
            # Variant selected by LRD_FAULTS: trust the list shown earlier and skip the partner.
            offered = self._offered.get((lab.id, day))
            if offered is None:
                offered = self.list_slots(lab, day)
            if start not in offered:
                raise SlotNotOffered(start.isoformat())
            confirmation = None
        else:
            # The key is scoped to the member, so two members' keys never collide at the partner.
            with span("partner.reserve", **{"lab.id": lab.id}) as current:
                try:
                    if key is None:
                        confirmation = self.partner.reserve(lab.id, start, member_id)
                    else:
                        confirmation = self.partner.reserve(lab.id, start, member_id, key)
                except (PartnerError, SlotTaken, SlotNotOffered) as exc:
                    current.set_attribute("partner.outcome", getattr(exc, "kind", type(exc).__name__))
                    raise
                current.set_attribute("partner.outcome", "ok")
        with self._lock:  # the id comes from the count of ids issued, so number and store together
            appt = Appointment(f"appt-{len(self._by_id) + 1:04d}", member_id, lab.id, start, confirmation)
            self._by_id[appt.id] = appt
        return appt

    def cancel(self, member_id: str, appointment_id: str) -> None:
        """Cancel one of the member's visits and release its slot at the partner.

        The partner is asked first. If it fails, PartnerError propagates and the visit stays booked.
        """
        with self._member_lock(member_id):
            with self._lock:
                appt = self._by_id.get(appointment_id)
            if appt is None or appt.member_id != member_id or appt.cancelled:
                raise AppointmentNotFound(appointment_id)
            if appt.start <= self.now:
                raise VisitStarted(appointment_id)
            if appt.confirmation is not None:  # with no confirmation the partner never held the slot
                with span("partner.release", **{"lab.id": appt.lab_id}) as current:
                    try:
                        self.partner.release(appt.lab_id, appt.start, member_id)
                    except PartnerError as exc:
                        current.set_attribute("partner.outcome", exc.kind)
                        raise
                    current.set_attribute("partner.outcome", "ok")
            with self._lock:
                self._by_id[appt.id] = replace(appt, cancelled=True)

    def for_member(self, member_id: str) -> list[Appointment]:
        """The member's visits that are still booked."""
        return [a for a in self.appointments if a.member_id == member_id and not a.cancelled]


def lab_by_id(lab_id: str) -> Optional[Lab]:
    return next((lab for lab in LABS if lab.id == lab_id), None)
