"""Wires the event log, the folded state and the session runner together.

One `Core` owns one state directory. It is the whole daemon minus the network.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from . import procs, sandbox, system
from .agents import default_adapters
from .agents.base import Adapter
from .awake import KeepAwake
from .config import Paths, load_or_create_token
from .copies import CopyKeeper
from .errors import AlreadyRunning, ElamError
from .events import Event, now_iso
from .landing import LandingManager
from .sessions import SessionManager
from .state import State
from .store import EventStore, disk_full
from .tasks import TaskManager
from .trials import TrialManager
from .workspaces import WorkspaceManager

HARNESS_CACHE_SECONDS = 30.0
# How often the daemon looks at whether anything runs, to keep the computer awake.
AWAKE_EVERY = 5.0
# How often the daemon looks for a held run whose retry is due (sessions.retry_due).
RETRY_EVERY = 30.0
# Said of what ended while the log could not be written.
UNWRITTEN = "Elamness could not write its log when this ended: "
# How often the daemon looks for copies of folders whose time has come (copies.py), and how
# soon after its start, or after a look that could not delete them all.
COPIES_EVERY = 3600.0
COPIES_SOON = 60.0


class Hub:
    """Wakes event-stream readers when the log grows. It carries no data:
    readers always fetch from the log, so they can never miss or repeat an event.
    """

    def __init__(self) -> None:
        self._waiters: set[asyncio.Event] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self.closed = False

    def bind(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    @property
    def loop(self) -> asyncio.AbstractEventLoop | None:
        return self._loop

    def subscribe(self) -> asyncio.Event:
        waiter = asyncio.Event()
        self._waiters.add(waiter)
        return waiter

    def unsubscribe(self, waiter: asyncio.Event) -> None:
        self._waiters.discard(waiter)

    def notify(self, _event: Event | None = None) -> None:
        """Wake every reader. Safe from any thread and from a signal handler."""
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._wake)

    def close(self) -> None:
        """Ask every open stream to end, so the server can shut down."""
        self.closed = True
        self.notify()

    def _wake(self) -> None:
        for waiter in list(self._waiters):
            waiter.set()


class Core:
    def __init__(
        self,
        paths: Paths,
        *,
        adapters: Mapping[str, Adapter] | None = None,
        allowed_roots: Iterable[Path | str] = (),
        max_active: int = 4,
        kill_after: float = 5.0,
        keep_awake: KeepAwake | None = None,
        awake_every: float = AWAKE_EVERY,
        retry_every: float = RETRY_EVERY,
        copies_every: float = COPIES_EVERY,
        copies_soon: float = COPIES_SOON,
        guarded: bool = False,
    ) -> None:
        # Off unless the daemon's command line turned it on, so a Core in a test or another
        # program holds nothing. The same goes for the guard.
        self.awake = keep_awake or KeepAwake(enabled=False, off_because="off for this daemon")
        self._awake_every = awake_every
        self._retry_every = retry_every
        self._copies_every = copies_every
        self._copies_soon = copies_soon
        self.started_at = now_iso()
        self.paths = paths.ensure()
        self._lock_fd = _lock_home(self.paths)
        self._marks = procs.serve(self.paths.home, guarded)
        self._scratch_left = sandbox.left_scratch(self._marks)  # before anything runs here
        self.token = load_or_create_token(self.paths.token)
        self.store = EventStore(self.paths.db)
        self.state = State.replay(self.store.read_all())
        self.store.subscribe(self.state.apply)
        self.hub = Hub()
        self.store.subscribe(self.hub.notify)
        self.adapters: dict[str, Adapter] = (
            dict(adapters) if adapters is not None else default_adapters()
        )
        self.sessions = SessionManager(
            self.store,
            self.state,
            self.adapters,
            allowed_roots=[self.paths.workspaces, *allowed_roots],
            objects=self.paths.objects,
            protected=self.paths.own_files,
            max_active=max_active,
            kill_after=kill_after,
            state_home=self.paths.home,
        )
        self.sessions.interrupt_stale()
        self.workspaces = WorkspaceManager(
            self.store, self.state, self.sessions, self.paths.workspaces
        )
        # After the stale sessions are marked, so a task whose attempts were interrupted
        # settles from what the log holds.
        self.tasks = TaskManager(
            self.store,
            self.state,
            self.sessions,
            self.workspaces,
            self.adapters,
            max_active=max_active,
            loop_of=lambda: self.hub.loop,
        )
        # Last: landings an earlier daemon left unfinished are settled from the log.
        self.landings = LandingManager(self.store, self.state, self.sessions, self.paths)
        self.copies = CopyKeeper(self.store, self.state, self.paths.objects, self.sessions)
        # What an earlier daemon left of a trial goes on at the first look (watch_retries).
        self.trials = TrialManager(
            self.store,
            self.state,
            self.sessions,
            self.adapters,
            self.paths,
            max_active=max_active,
            check_ready=self.check_ready,
            loop_of=lambda: self.hub.loop,
        )
        self._harness_cache: tuple[float, list[dict[str, Any]]] | None = None

    async def harnesses(self, refresh: bool = False) -> list[dict[str, Any]]:
        """Which agent CLIs are installed and signed in. Probing them takes a moment."""
        cached = self._harness_cache
        if cached and not refresh and time.monotonic() - cached[0] < HARNESS_CACHE_SECONDS:
            return cached[1]
        found = await asyncio.gather(
            *(asyncio.to_thread(adapter.detect) for adapter in self.adapters.values())
        )
        infos = [info.to_dict() for info in found]
        self._harness_cache = (time.monotonic(), infos)
        return infos

    async def check_ready(self, *names: str | None) -> None:
        """Refuse, with the reason, when no run of an agent a request names can start on this
        computer now. Every run is checked again before it starts; this tells the person at
        once, instead of with a run that failed."""
        for name in dict.fromkeys(names):
            blocked = getattr(self.adapters.get(name or ""), "blocked", None)
            reason = await asyncio.to_thread(blocked) if callable(blocked) else None
            if reason is not None:
                raise ElamError(reason)

    async def sandbox(self) -> sandbox.SandboxInfo:
        """The sandbox found for the commands Elamness runs itself. Found once per process."""
        return await asyncio.to_thread(sandbox.detect)

    async def sandbox_reaches_here(self) -> bool | None:
        """Whether a check could connect to programs on this computer. Found once, too."""
        return await asyncio.to_thread(sandbox.reaches_here)

    def at_work(self) -> dict[str, int]:
        """How many runs, checks, landings and trials are going or waiting their turn. The log is
        not asked: with a full disk it still names runs that have ended."""
        return {**self.sessions.at_work(), **self.landings.at_work(), **self.trials.at_work()}

    def busy(self) -> bool:
        """Whether there is any."""
        return any(self.at_work().values())

    async def watch_awake(self) -> None:
        """Keep the computer awake while anything is busy, until cancelled. A run shorter than
        one look may be missed; it needs no hold."""
        try:
            while True:
                self.awake.update(self.busy())
                await asyncio.sleep(self._awake_every)
        finally:
            self.awake.release()

    async def watch_retries(self) -> None:
        """Start each held run's retry once its time has come, go on with each trial that can,
        and ask about each run gone quiet, until cancelled. The first look is at once, so a
        retry that came due while the daemon was down starts now."""
        while True:
            with contextlib.suppress(Exception):  # the next look tries again
                self.settle_unwritten()
            with contextlib.suppress(Exception):
                self.sessions.retry_due()
            with contextlib.suppress(Exception):
                self.sessions.watch_quiet()
            with contextlib.suppress(Exception):
                self.trials.look()
            await asyncio.sleep(self._retry_every)

    def settle_unwritten(self) -> None:
        """Once the log can be written again: do what it did not take, and mark each run,
        check, plan and landing whose end it did not take, since nothing of it runs any more."""
        if self.store.missed is None or disk_full(self.paths.home):
            return
        why = UNWRITTEN + self.store.missed
        self.store.missed = None  # an event that cannot be written now sets it again
        self.sessions.settle(why)
        self.landings.finish_stale(why)
        self.tasks.settle()

    async def end_left(self) -> None:
        """End what an earlier daemon of this state directory left running: it was killed, and
        its guard with it (guard.py). Its runs are marked as interrupted already. Then remove
        what its checks left in the system's temporary folder."""
        with contextlib.suppress(OSError):  # the state directory is gone
            marks = procs.marks_of(self.paths.home)
            await asyncio.to_thread(procs.end_left, marks, but=self._marks)
        await asyncio.to_thread(sandbox.remove_scratch, self._scratch_left)

    async def watch_copies(self) -> None:
        """Delete the copies of folders whose time has come, and what trials left of theirs,
        until cancelled. A look that could not delete them all is followed by another soon, and
        later each time."""
        again = self._copies_soon
        await asyncio.sleep(again)
        while True:
            done = False
            with contextlib.suppress(Exception):  # the next look tries again
                done = await self.copies.look()
            with contextlib.suppress(Exception):
                await self.trials.tidy()
            if done:
                again = self._copies_soon
            await asyncio.sleep(self._copies_every if done else again)
            if not done:
                again = min(again * 2, self._copies_every)

    def begin_shutdown(self) -> None:
        """Start stopping. Safe from any thread and from a signal handler."""
        loop = self.hub.loop
        if loop is None or loop.is_closed():
            self.hub.close()
        else:
            loop.call_soon_threadsafe(self._stop_now)

    def _stop_now(self) -> None:
        with contextlib.suppress(Exception):  # what was put off is known only here
            self.settle_unwritten()
        self.copies.stop()
        self.trials.stop()  # first, or it would start the next run as one is interrupted
        self.landings.interrupt_all()
        self.sessions.interrupt_all()  # anyone following a session sees it end...
        self.hub.close()  # ...and only then do the streams close

    def close(self) -> None:
        self.awake.release()
        self.store.close()
        if self._lock_fd >= 0:
            os.close(self._lock_fd)
            self._lock_fd = -1


def in_use(paths: Paths) -> bool:
    """Whether a daemon holds the state directory at this moment."""
    try:
        os.close(_lock_home(paths))
    except AlreadyRunning:
        return True
    except OSError:  # there is none, or it is another account's
        return False
    return False


def _lock_home(paths: Paths) -> int:
    """Hold the state directory for this process. Two writers would fork the log's state."""
    fd = os.open(paths.home / "daemon.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        system.lock(fd)
    except OSError:
        os.close(fd)
        raise AlreadyRunning(f"another Elamness daemon is already using {paths.home}") from None
    return fd
