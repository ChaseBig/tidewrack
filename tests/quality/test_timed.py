"""scripts/timed.py: the time `make proof` and `make demo` print last covers the whole command it ran."""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("timed", ROOT / "scripts" / "timed.py")
assert SPEC is not None and SPEC.loader is not None
timed = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(timed)


@pytest.mark.parametrize(
    ("seconds", "line"),
    [(0.4, "Finished in 0 s."), (13.6, "Finished in 14 s."), (59.4, "Finished in 59 s."), (59.6, "Finished in 1 min 0 s."), (430.4, "Finished in 7 min 10 s.")],
)
def test_the_elapsed_line_gives_whole_seconds_and_minutes_from_one_minute_up(seconds: float, line: str) -> None:
    assert timed.elapsed_text(seconds) == line


def test_the_time_is_read_before_the_command_starts_and_after_it_ends(capfd: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    """The command leaves a file behind; the clock notes whether it exists at each reading, so the order is seen."""
    ran = tmp_path / "ran"
    readings: Iterator[float] = iter([100.0, 117.4])
    seen: list[bool] = []

    def clock() -> float:
        seen.append(ran.exists())
        return next(readings)

    script = f"print('replay checks'); print('fault table'); open({str(ran)!r}, 'w').close()"
    code = timed.run_timed([sys.executable, "-c", script], clock=clock)
    assert (code, seen, capfd.readouterr().out) == (0, [False, True], "replay checks\nfault table\nFinished in 17 s.\n")


def test_a_failing_command_still_prints_its_time_and_keeps_its_exit_code(capfd: pytest.CaptureFixture[str]) -> None:
    assert timed.main([sys.executable, "-c", "import sys; print('NOT CAUGHT'); sys.exit(3)"]) == 3
    assert capfd.readouterr().out.splitlines() == ["NOT CAUGHT", "Finished in 0 s."]


def test_no_command_or_one_that_cannot_run_is_named(capfd: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    assert timed.main([]) == 2
    assert capfd.readouterr().err == "usage: python scripts/timed.py COMMAND [ARGUMENT ...]\n"
    missing = tmp_path / "no-such-command"
    assert timed.main([str(missing)]) == 127
    assert capfd.readouterr().err.startswith(f"timed.py: cannot run {missing}: ")
