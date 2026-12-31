"""Keeping the computer from idle sleep while agents work.

While a run, a check or a landing is going, the daemon keeps one small program running that
holds the computer awake, and that ends with the daemon, also when the daemon is killed:

- macOS: `caffeinate -i -w PID`, PID being the daemon's own.
- Linux with systemd: `systemd-inhibit --what=idle` around a `tail --pid PID`.
- Windows: this Python, asking Windows to stay awake for as long as it runs. It is in a job of
  the daemon's, which Windows ends with it.
It is let go a minute after the last of them ends, so the short gaps between a worker, its
check and its judge do not drop and take it again.

Closing the lid, choosing Sleep and a low battery still sleep it: a run going then pauses
with everything else, and may fail once its agent's connection drops.
`elamnessd --allow-sleep` turns it off.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from . import system
from .agents.env import child_env

CAFFEINATE = Path("/usr/bin/caffeinate")
RELEASE_AFTER = 60.0
# A hold that ends by itself this many times (someone ending caffeinate, say) is not taken again
# until the daemon restarts, so a person who wants it to sleep is not overruled every tick.
MAX_LOST = 3


def caffeinate_argv(pid: int | None = None) -> list[str] | None:
    """The command that holds the Mac awake for as long as process PID lives, or None where
    there is no such command."""
    if sys.platform != "darwin" or not CAFFEINATE.exists():
        return None
    return [str(CAFFEINATE), "-i", "-w", str(pid if pid is not None else os.getpid())]


def holder_argv() -> list[str] | None:
    """The command that holds this computer awake, or None where Elamness knows none."""
    return caffeinate_argv() or system.stay_awake(os.getpid())


class KeepAwake:
    """Holds the computer awake while `update(True)` says something runs."""

    def __init__(
        self,
        enabled: bool = True,
        argv: Sequence[str] | None = None,
        *,
        release_after: float = RELEASE_AFTER,
        clock: Callable[[], float] = time.monotonic,
        find: Callable[[], list[str] | None] = holder_argv,
        off_because: str = "turned off with --allow-sleep",
    ) -> None:
        self.enabled = enabled
        self._off_because = off_because
        self._argv = list(argv) if argv is not None else (find() if enabled else None)
        self._release_after = release_after
        self._clock = clock
        self._process: subprocess.Popen[bytes] | None = None
        self._idle_since: float | None = None
        self._lost = 0
        self.held_since: float | None = None
        self.error: str | None = None

    @property
    def holding(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def update(self, busy: bool) -> None:
        """Hold while BUSY; let go once nothing has run for RELEASE_AFTER seconds."""
        if not self.enabled or self._argv is None or self.error:
            return
        process = self._process
        if process is not None and process.poll() is not None:
            # It ended without being let go.
            self._process, self.held_since = None, None
            self._lost += 1
            if self._lost >= MAX_LOST:
                self.error = (
                    f"{Path(self._argv[0]).name} ended by itself {self._lost} times (last exit "
                    f"{process.returncode}); not held again until the daemon restarts"
                )
                return
        if busy:
            self._idle_since = None
            if self._process is None:
                self._hold()
            return
        if self._process is None:
            return
        now = self._clock()
        if self._idle_since is None:
            self._idle_since = now
        elif now - self._idle_since >= self._release_after:
            self.release()

    def _hold(self) -> None:
        assert self._argv is not None
        try:
            self._process = subprocess.Popen(  # noqa: S603 - a fixed argv, no shell
                self._argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=child_env(),
                close_fds=True,
                **system.own_group(),
            )
            system.adopt(self._process.pid)
        except OSError as exc:
            if self._process is not None:
                self._process.kill()
                self._process = None
            self.error = f"cannot start {self._argv[0]}: {exc.strerror or exc}"
            return
        self.held_since = time.time()

    def release(self) -> None:
        """Let go now. Safe to call when nothing is held."""
        process, self._process = self._process, None
        self._idle_since, self.held_since = None, None
        if process is None or process.poll() is not None:
            return
        system.release(process.pid)
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                process.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=2)

    def to_dict(self) -> dict[str, Any]:
        """What `GET /v1/health` says about it."""
        if not self.enabled:
            why = self._off_because
        elif self._argv is None:
            why = "it needs caffeinate on macOS or systemd-inhibit on Linux"
        else:
            why = self.error
        return {
            "on": self.enabled and self._argv is not None and not self.error,
            "holding": self.holding,
            "held_since": self.held_since,
            "why_not": why,
            "how": " ".join(self._argv[:2]) if self._argv else None,
        }
