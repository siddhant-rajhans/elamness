"""Ends what a daemon started when the daemon is gone and could not do it itself.

A daemon that stops ends its runs first. One that is killed, or crashes, cannot, and an agent
does not notice: it goes on changing files and using up its owner's plan, with nobody watching
and no budget to stop it. On Windows a run's job ends with the daemon that holds it. Elsewhere
this small program does it. The daemon starts it before its first run and tells it, through a
pipe, what it starts ("+PID") and what has ended ("-PID"). However the daemon goes, the pipe
closes then, and the guard ends what is left of that, and every program that carries one of the
daemon's marks (procs.py). When the guard was killed as well, the next daemon goes by the marks
as it starts.
"""

from __future__ import annotations

import contextlib
import sys


def main(marks: str) -> int:
    running: set[int] = set()
    with contextlib.suppress(OSError):
        for line in sys.stdin:
            pid = line[1:].strip()
            if pid.isdigit():
                (running.add if line[0] == "+" else running.discard)(int(pid))
    # Not before it is needed: until then this is no more than Python waiting on a pipe.
    from . import procs

    procs.end_left(marks, running)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
