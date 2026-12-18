"""Run one command, then print how long it took: the last line of `make proof`.

    python scripts/timed.py make --no-print-directory proof-steps

The time covers the whole command, so `make proof` reports its replay checks and its fault table
together. The line is printed whether the command passes or fails, and the command's exit code is
returned unchanged.
"""

from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Callable

USAGE = "usage: python scripts/timed.py COMMAND [ARGUMENT ...]"
# The shell's code for a command that could not be run, so make reports it like any other failure.
CANNOT_RUN = 127


def elapsed_text(seconds: float) -> str:
    """'Finished in 7 min 10 s.' for a run of 430.4 s: whole seconds, with minutes from one minute up."""
    minutes, rest = divmod(round(seconds), 60)
    return f"Finished in {minutes} min {rest} s." if minutes else f"Finished in {rest} s."


def run_timed(argv: list[str], clock: Callable[[], float] = time.monotonic) -> int:
    """Run argv with this process's stdout and stderr, print the time it took, return its exit code."""
    started = clock()
    code = subprocess.run(argv, check=False).returncode
    print(elapsed_text(clock() - started), flush=True)
    return code


def main(argv: list[str] | None = None) -> int:
    command = sys.argv[1:] if argv is None else argv
    if not command:
        print(USAGE, file=sys.stderr)
        return 2
    try:
        return run_timed(command)
    except OSError as exc:
        print(f"timed.py: cannot run {command[0]}: {exc}", file=sys.stderr)
        return CANNOT_RUN


if __name__ == "__main__":
    sys.exit(main())
