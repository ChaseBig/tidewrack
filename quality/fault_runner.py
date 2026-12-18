"""Run a check catalog against the app once per set of planted faults, in worker processes or in this one.

scripts/fault_demo.py plants the clean app and each fault alone. Every run builds its own store and
app, and in the pool each planting also gets a process of its own (`max_tasks_per_child=1`), so
nothing one planting leaves in its process (an environment variable, a module global, logging
state) reaches another, whichever worker the pool hands it to. `--serial` runs every planting in
this process, one after another, where nothing separates them: there, the pool-equals-serial test
in tests/quality/test_fault_runner.py is what shows today's plantings leave nothing behind.

A planting that raises, exits (SystemExit, any code) or runs past its time limit fails the whole run
with PlantingFailed, which names it. A spawned worker imports the run function by its module and
name, which is why `red_checks` lives here and not in the script.
"""

from __future__ import annotations

import os
import signal
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from functools import partial
from multiprocessing import get_context
from types import FrameType

from fastapi.testclient import TestClient

from app.main import create_app
from app.store import seeded_store
from tests.api.checks import ALL_CHECKS

Red = dict[str, list[str]]
Run = Callable[[frozenset[str]], Red]
Job = tuple[Run, frozenset[str]]

# The cap keeps one run from taking every core of a machine other sessions share, and each worker
# pays its own import of the app before its run.
MAX_WORKERS = 6
TIMEOUT_VARIABLE = "FAULT_PLANTING_TIMEOUT"
# The limit is there to end a hang with a name, not to time a slow machine out, so it is set far above the time a
# critical planting, the slowest kind, takes.
DEFAULT_TIMEOUT_SECONDS = 120.0
# The delay an enclosing timer that came due inside a planting is set again with: one microsecond, setitimer's
# resolution. A delay of 0 cancels a timer instead of firing it.
OVERDUE_DELAY_SECONDS = 1e-6


class PlantingFailed(RuntimeError):
    """A planting raised, exited or ran past its time limit; the message names the planting and the cause."""


def red_checks(faults: frozenset[str]) -> Red:
    """Every app check against every seeded member on a fresh app with `faults` planted; the problems of each check that went red."""
    store = seeded_store()
    red: Red = {}
    # Inside `with`, the client runs every request on one event loop; outside it, Starlette starts
    # a thread and a loop for each request, which cost the table about a sixth of its time.
    with TestClient(create_app(store, faults=faults)) as client:
        for name, check in ALL_CHECKS.items():
            problems = [p for mid in store.ids() for p in check(client, store.get(mid))]  # type: ignore[arg-type]
            if problems:
                red[name] = problems
    return red


def each_alone(faults: frozenset[str]) -> list[frozenset[str]]:
    """The clean app first, then each fault planted alone in name order."""
    return [frozenset(), *(frozenset({fault}) for fault in sorted(faults))]


def pool_size(cpu_count: int | None) -> int:
    """One worker per core, at most MAX_WORKERS; one when the core count is unknown."""
    return max(1, min(MAX_WORKERS, cpu_count or 1))


def default_workers() -> int:
    return pool_size(os.cpu_count())


def planting_timeout(environ: Mapping[str, str]) -> float:
    """Seconds one planting may run: TIMEOUT_VARIABLE when set, else DEFAULT_TIMEOUT_SECONDS. Raises ValueError on a value that is not a positive number."""
    text = environ.get(TIMEOUT_VARIABLE)
    if text is None:
        return DEFAULT_TIMEOUT_SECONDS
    try:
        seconds = float(text)
    except ValueError:
        raise ValueError(f"{TIMEOUT_VARIABLE}={text!r} is not a number of seconds") from None
    if not seconds > 0:
        raise ValueError(f"{TIMEOUT_VARIABLE}={text!r} must be more than 0 seconds")
    return seconds


def describe(job: Job) -> str:
    """The planting in words, for a failure message: the run's name and the faults planted."""
    run, faults = job
    name = getattr(run, "__name__", repr(run))  # a partial or a callable object has no __name__, and this runs inside an except
    return f"{name} with {', '.join(sorted(faults))} planted" if faults else f"{name} on the clean app"


@contextmanager
def time_limit(seconds: float) -> Iterator[None]:
    """Raise TimeoutError in the block once it has run `seconds`. Uses SIGALRM, so it must run on a process's main thread,
    and code that never returns to the interpreter (a C call that ignores signals) is not interrupted.

    A process has one real-time timer, so an enclosing one (a pytest-timeout, a shell's alarm) is paused for the block, then
    set again with the time it had left, its handler restored; one that came due inside the block fires as the block ends."""

    def expire(signum: int, frame: FrameType | None) -> None:
        raise TimeoutError(f"ran past its limit of {seconds:g} s ({TIMEOUT_VARIABLE})")

    enclosing_handler = signal.signal(signal.SIGALRM, expire)
    enclosing_left, enclosing_interval = signal.setitimer(signal.ITIMER_REAL, seconds)
    started = time.monotonic()
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, enclosing_handler)
        if enclosing_left > 0:
            left = enclosing_left - (time.monotonic() - started)
            signal.setitimer(signal.ITIMER_REAL, max(left, OVERDUE_DELAY_SECONDS), enclosing_interval)


def run_one(job: Job, timeout: float) -> Red:
    """One planting, held to `timeout` seconds; any way it ends other than returning becomes PlantingFailed naming it."""
    run, faults = job
    try:
        with time_limit(timeout):
            return run(faults)
    except BaseException as exc:  # SystemExit and KeyboardInterrupt too: no planting may end the run without saying which one
        raise PlantingFailed(f"{describe(job)}: {type(exc).__name__}: {exc}") from exc


def red_sets(jobs: Sequence[Job], workers: int, timeout: float = DEFAULT_TIMEOUT_SECONDS) -> list[Red]:
    """The red checks of each job, in job order. One worker runs every job in this process, in order; more spawn a fresh process per job.

    Spawn, not fork: a forked child inherits the parent's threads' locks in whatever state they were in.
    """
    if workers < 1:
        raise ValueError(f"workers must be at least 1, got {workers}")
    if workers == 1 or len(jobs) < 2:
        return [run_one(job, timeout) for job in jobs]
    with ProcessPoolExecutor(max_workers=min(workers, len(jobs)), mp_context=get_context("spawn"), max_tasks_per_child=1) as pool:
        return list(pool.map(partial(run_one, timeout=timeout), jobs))


def plant_each_alone(catalogs: Sequence[tuple[Run, frozenset[str]]], workers: int, timeout: float = DEFAULT_TIMEOUT_SECONDS) -> list[dict[frozenset[str], Red]]:
    """For each (run, faults) catalog, the red checks of the clean app and of each fault alone, keyed by what was planted.

    Every catalog's runs go to one pool, so a slow catalog listed first keeps the workers busy while the fast one fills the gaps.
    """
    plantings = [each_alone(faults) for _, faults in catalogs]
    jobs = [(run, planted) for (run, _), planted_sets in zip(catalogs, plantings, strict=True) for planted in planted_sets]
    reds = iter(red_sets(jobs, workers, timeout))
    return [{planted: next(reds) for planted in planted_sets} for planted_sets in plantings]
