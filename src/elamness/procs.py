"""The machine's process table, and the processes this daemon started.

Three jobs need them. A request that would change anything is refused when it comes from
a program an agent run or a check started: an agent must never approve its own refused
call or accept its own work, and the token alone cannot tell, since every program of the
account can read it. When a run ends, what it started ends with it, and so does what a
daemon that was killed left running. And a run that has said nothing for a long while is
asked about only when its programs are doing no work.

The table is read with `ps`, and the program at the other end of a connection is found
with `lsof`. Both are on every Mac. Windows is asked directly (system/windows.py), and
there a run's job also says what belongs to it. Where either is missing or fails, the answer is
"unknown" and the request goes on: the token is still the wall, this is a second one. But
a program that sends a request and leaves before it can be looked up is refused: its
connection says it has gone, and a person's screen or terminal waits for the answer.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from . import system
from .agents.env import child_env

TIMEOUT_SECONDS = 2.0
MAX_DEPTH = 256
_LSOF_PLACES = ("/usr/sbin/lsof", "/usr/bin/lsof", "/sbin/lsof")


# Together, the programs under a run must use this much CPU, or start or end a program,
# to count as working. A Claude Code process waiting on a model request that never answers
# used about 0.1 seconds a minute (measured on macOS with Claude Code 2.1.352).
BUSY_CPU_SECONDS = 2.0


@dataclass(frozen=True)
class Proc:
    pid: int
    ppid: int
    pgid: int
    # When it started, to the second, as ps writes it: tells a reused pid from the first.
    started: str
    # The CPU time it has used so far, in seconds; 0.0 where ps gave none that could be read.
    cpu: float = 0.0
    # The memory it holds now, in bytes; 0 where ps gave none that could be read.
    rss: int = 0


def cpu_seconds(text: str) -> float:
    """ps's TIME column in seconds: "0:00.24" on macOS, "00:01:02" or "1-02:03:04" on
    Linux. 0.0 for anything else."""
    days, _, clock = text.strip().rpartition("-")
    total = 0.0
    try:
        for part in clock.split(":"):
            total = total * 60 + float(part)
        return total + (float(days) * 86400 if days else 0.0)
    except ValueError:
        return 0.0


@dataclass
class Activity:
    """When the programs under one run last did any work: a program started or ended, or
    together they used BUSY_CPU_SECONDS of CPU since the last time they did. A run waiting
    on a request that never answers, or on a command that hangs, does neither."""

    since: float = 0.0
    # When the table was last read for this run; None until it has been, or where ps fails.
    seen_at: float | None = None
    members: frozenset[tuple[int, str]] = frozenset()
    cpu: float = 0.0
    # The most memory they held together at any one look, in bytes; None if never read.
    peak_rss: int | None = None

    def note(self, procs: dict[int, Proc], root: int, now: float) -> None:
        pids = (descendants(procs, root) | {root}) & procs.keys()
        members = frozenset((pid, procs[pid].started) for pid in pids)
        cpu = sum(procs[pid].cpu for pid in pids)
        if members != self.members or not 0 <= cpu - self.cpu < BUSY_CPU_SECONDS:
            self.members, self.cpu, self.since = members, cpu, now
        self.seen_at = now
        held = sum(procs[pid].rss for pid in pids)
        if held:
            self.peak_rss = max(held, self.peak_rss or 0)

    def idle_for(self, now: float) -> float | None:
        """Seconds since the programs last did any work; None if they were never read."""
        return None if self.seen_at is None else max(0.0, now - self.since)


@dataclass(frozen=True)
class _Start:
    what: str  # "the claude run ses_x"
    # Every process seen under it so far, by pid, with its start time (see note_tree).
    seen: dict[int, str]
    # What its environment holds under MARKER, which everything it starts inherits.
    marker: str | None = None

    def still_leads(self, procs: dict[int, Proc], root: int) -> bool:
        """False when pid `root` now belongs to a program other than the one started."""
        now, first = procs.get(root), self.seen.get(root)
        return now is None or not first or now.started == first

    def holds(self, procs: dict[int, Proc], proc: Proc) -> bool:
        """True when `proc` was seen under it, or lives in a group that one seen under it
        led: a shell that left a command in the background and exited."""
        if proc.started and self.seen.get(proc.pid) == proc.started:
            return True
        led_by = self.seen.get(proc.pgid)
        if not led_by:
            return False
        leader = procs.get(proc.pgid)
        return leader is None or leader.started == led_by


# Set for each run and check, and inherited by what they start. Its value says which state
# directory they belong to, then which daemon started them, then which run or check it is.
MARKER = "ELAMNESS_RUN_MARK"
_MARK = re.compile(rf" {MARKER}=([0-9a-f]{{32}})(?= |$)")
# What this daemon started and is still running, or still ending, by pid.
_started: dict[int, _Start] = {}
# What every mark this process gives out starts with.
_mine = "0" * 12 + secrets.token_hex(4)
# Whether a guard is to end what this process leaves running, and the guard (guard.py).
_guarded = False
_guard: subprocess.Popen[bytes] | None = None


class AskerGone(Exception):
    """The program that sent a request left before it could be looked up."""


def marks_of(home: Path) -> str:
    """What the marks of every daemon of a state directory start with, however its path is
    written."""
    info = home.stat()
    return hashlib.sha256(f"{info.st_dev}:{info.st_ino}".encode()).hexdigest()[:12]


def serve(home: Path, guarded: bool = False) -> str:
    """This process is the daemon of a state directory from now on, and its marks say so. With
    `guarded`, what it leaves running is ended should it be killed. Returns what its marks
    start with."""
    global _mine, _guarded, _guard
    _mine, _guarded, _guard = marks_of(home) + secrets.token_hex(4), guarded, None
    return _mine


def own_marks() -> str:
    """What the marks this process gives out start with."""
    return _mine


def mark() -> dict[str, str]:
    """A variable for the environment of one run or check, asked for right before it starts. A
    program it leaves behind is known by it even when the program left the process tree
    between two looks at it."""
    _keep_guard()
    return {MARKER: _mine + secrets.token_hex(6)}


def _keep_guard() -> None:
    """Start the guard, unless it runs. Where it cannot be started, the next daemon ends what
    this one leaves."""
    global _guard
    if not _guarded or system.WINDOWS or (_guard is not None and _guard.poll() is None):
        return
    with contextlib.suppress(OSError):
        _guard = subprocess.Popen(  # noqa: S603 - a fixed argv, no shell
            [sys.executable, "-I", "-m", "elamness.guard", _mine],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            cwd="/",
            env=child_env(),
            **system.own_group(),
        )
        assert _guard.stdin is not None
        os.set_blocking(_guard.stdin.fileno(), False)  # one that hangs never holds us up
        for pid in _started:
            _tell_guard("+", pid)


def _tell_guard(what: str, pid: int) -> None:
    """Say that a program was started ("+") or has ended ("-")."""
    if _guard is not None and _guard.stdin is not None:
        with contextlib.suppress(OSError):  # it was killed; the next one is told anew
            _guard.stdin.write(f"{what}{pid}\n".encode())


def end_left(
    marks: str, roots: Iterable[int] = (), but: str | None = None, grace: float = 5.0
) -> int:
    """End `roots`, which lead process groups of their own, and every program whose mark starts
    with `marks`, with what runs under them, but none whose mark starts with `but`: politely,
    and for good what is still there after `grace` seconds. Returns how many process groups
    those were. Blocking: call it in a worker thread."""
    seen: dict[int, str] = {}
    asked: set[int] = set()
    began = time.monotonic()
    while True:
        marked = _marked()  # read first, so that each is in the table after it
        procs = table()
        if procs is None:
            return len(asked)
        for pid, marker in marked.items():
            if marker.startswith(marks) and not (but and marker.startswith(but)):
                note_tree(procs, pid, seen)
        for pid in roots:
            if pid in procs and procs[pid].pgid == pid:
                note_tree(procs, pid, seen)
        roots = ()  # these pids say who it is now, and may be another program's later
        groups = live_groups(procs, seen)
        late = time.monotonic() - began >= grace
        for group in groups if late else groups - asked:
            system.end_group(group, system.KILL if late else system.STOP)
        asked |= groups
        if not groups or time.monotonic() - began >= grace + 2:
            return len(asked)
        time.sleep(0.2)


def started(
    pid: int, what: str, seen: dict[int, str] | None = None, marker: str | None = None
) -> None:
    """Remember a process this daemon just started: an agent run or a check. `seen` is
    the record `watch` keeps of what runs under it, `marker` its value of MARKER."""
    _started[pid] = _Start(what, {} if seen is None else seen, marker)
    _tell_guard("+", pid)


def ended(pid: int) -> None:
    _started.pop(pid, None)
    system.release(pid)
    _tell_guard("-", pid)


def any_started() -> bool:
    return bool(_started)


def table() -> dict[int, Proc] | None:
    """Every process this account can see, by pid. None if ps could not be read."""
    if system.WINDOWS:
        return _windows_table()
    try:
        done = subprocess.run(  # noqa: S603 - a fixed argv, no shell
            ["ps", "-A", "-o", "pid=,ppid=,pgid=,time=,rss=,lstart="],  # noqa: S607 - ps from PATH
            capture_output=True,
            text=True,
            errors="replace",
            timeout=TIMEOUT_SECONDS,
            env=child_env({"LC_ALL": "C"}),
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    procs: dict[int, Proc] = {}
    for line in done.stdout.splitlines():
        procs.update(_row(line))
    return procs or None


def _marked() -> dict[int, str]:
    """The marker in the environment of each program that has one, by pid. On Windows none is
    needed: a run's job holds everything it starts. macOS does not show the environment of
    the programs it protects itself, such as /bin/sleep."""
    if system.WINDOWS:
        return {}
    found: dict[int, str] = {}
    wanted = f"{MARKER}=".encode()
    entries = list(Path("/proc").glob("[0-9]*/environ"))
    for entry in entries:
        with contextlib.suppress(OSError):  # another account's, or gone
            for one in entry.read_bytes().split(b"\0"):
                if one.startswith(wanted):
                    found[int(entry.parent.name)] = one[len(wanted) :].decode("ascii", "replace")
    if entries:
        return found
    try:
        # -E adds the environment after the command, -x programs without a terminal.
        done = subprocess.run(  # noqa: S603 - a fixed argv, no shell
            ["ps", "-x", "-E", "-ww", "-o", "pid=,command="],  # noqa: S607 - ps from PATH
            capture_output=True,
            text=True,
            errors="replace",
            timeout=TIMEOUT_SECONDS,
            env=child_env({"LC_ALL": "C"}),
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return found
    for line in done.stdout.splitlines():
        pid, _, rest = line.strip().partition(" ")
        value = _MARK.search(rest)
        if value and pid.isdigit():
            found[int(pid)] = value.group(1)
    return found


def _windows_table() -> dict[int, Proc] | None:
    """The same from Windows, which has no process groups: 0 is never a run's."""
    from .system import windows

    found = windows.processes()
    if found is None:
        return None
    return {
        pid: Proc(pid, parent, 0, str(at) if at else "", cpu, rss)
        for pid, (parent, at, cpu, rss) in found.items()
    }


def _row(line: str) -> dict[int, Proc]:
    """One line of `ps -o pid=,ppid=,pgid=,time=,rss=,lstart=`, by pid; empty if it is not one."""
    parts = line.split(None, 5)
    if len(parts) < 3 or not all(part.isdigit() for part in parts[:3]):
        return {}
    pid, ppid, pgid = (int(part) for part in parts[:3])
    cpu = cpu_seconds(parts[3]) if len(parts) > 3 else 0.0
    started_at = " ".join(parts[5].split()) if len(parts) == 6 else ""
    rss = int(parts[4]) * 1024 if len(parts) > 4 and parts[4].isdigit() else 0
    return {pid: Proc(pid, ppid, pgid, started_at, cpu, rss)}


def lineage(procs: dict[int, Proc], pid: int) -> list[int]:
    """`pid`, its parent, its parent's parent, and so on, as far as the table goes."""
    chain: list[int] = []
    while pid in procs and pid not in chain and len(chain) < MAX_DEPTH:
        chain.append(pid)
        pid = procs[pid].ppid
    return chain


def descendants(procs: dict[int, Proc], root: int) -> set[int]:
    """Every process under `root` in the table, not counting `root` itself."""
    children: dict[int, list[int]] = {}
    for proc in procs.values():
        if proc.pid != proc.ppid:
            children.setdefault(proc.ppid, []).append(proc.pid)
    found: set[int] = set()
    todo = [root]
    while todo:
        for child in children.get(todo.pop(), ()):
            if child != root and child not in found:
                found.add(child)
                todo.append(child)
    return found


def note_tree(procs: dict[int, Proc], root: int, seen: dict[int, str]) -> None:
    """Add `root` and every process under it to `seen`, by pid, with its start time."""
    for pid in descendants(procs, root) | {root}:
        if pid in procs:
            seen[pid] = procs[pid].started


def _note_marked(procs: dict[int, Proc], marked: dict[int, str], start: _Start | None) -> None:
    """Add the programs that hold this start's marker to what was seen under it."""
    if start is None or start.marker is None:
        return
    for pid, marker in marked.items():
        if marker == start.marker and pid in procs:
            start.seen[pid] = procs[pid].started


def live_groups(procs: dict[int, Proc], seen: dict[int, str]) -> set[int]:
    """The process groups of the processes in `seen` that still run. A pid now held by a
    program that started at another time is a different program, and is left alone."""
    groups = {
        procs[pid].pgid
        for pid, started_at in list(seen.items())  # the watcher adds to it meanwhile
        if pid in procs and started_at and procs[pid].started == started_at
    }
    return groups - {0, 1, getattr(os, "getpgrp", int)()}


def end_groups(root: int, seen: dict[int, str], sig: int, *, root_alive: bool) -> int:
    """Signal each process group, other than `root`'s own, that a process seen under
    `root` leads or lives in, after checking each against a fresh table, pid and start
    time. While `root` still runs, what is under it now is noted first. Returns how many
    groups were signalled. Blocking: call it in a worker thread. On Windows there is
    nothing more to do: `root`'s job holds all of it, and ends with system.end_own_group."""
    if system.WINDOWS:
        return 0
    marked = _marked()  # read first, so that each is in the table after it
    procs = table()
    if procs is None:
        return 0
    _note_marked(procs, marked, _started.get(root))
    if root_alive:
        note_tree(procs, root, seen)
    groups = live_groups(procs, seen) - {root}
    for group in groups:
        system.end_group(group, sig)
    return len(groups)


def any_left(root: int, seen: dict[int, str]) -> bool:
    """True while a program seen under `root` still runs in a group other than its own.
    Also true where ps could not say. Blocking: call it in a worker thread."""
    if system.WINDOWS:
        return False
    procs = table()
    return procs is None or bool(live_groups(procs, seen) - {root})


async def watch(
    proc: asyncio.subprocess.Process,
    seen: dict[int, str],
    every: float,
    activity: Activity | None = None,
) -> None:
    """Note the processes under `proc` every few seconds while it runs, so that a program
    it left in a group of its own can still be ended with it after it has gone, and, with
    `activity`, when they last did any work and the most memory they held."""
    await asyncio.sleep(min(0.5, every))
    while proc.returncode is None:
        found = await asyncio.to_thread(table)
        if found is not None and proc.returncode is None:
            note_tree(found, proc.pid, seen)
            if activity is not None:
                activity.note(found, proc.pid, time.monotonic())
        await asyncio.sleep(every)


def agent_behind(procs: dict[int, Proc], pid: int) -> str | None:
    """What this daemon started that `pid` comes from, if anything: the process itself or
    one of its forebears, the process group one of them belongs to, or a program seen
    under a run earlier (which still holds after the parents in between have exited)."""
    starts = list(_started.items())
    for each in lineage(procs, pid):
        proc = procs[each]
        for root, start in starts:
            under_root = root in (proc.pid, proc.pgid) and start.still_leads(procs, root)
            if under_root or start.holds(procs, proc):
                return start.what
    return None


def can_trace() -> bool:
    """Whether this machine can say which program holds the other end of a connection."""
    return system.WINDOWS or lsof() is not None


def lsof() -> str | None:
    found = shutil.which("lsof")
    if found:
        return found
    return next((place for place in _LSOF_PLACES if os.access(place, os.X_OK)), None)


def _end(address: tuple[str, int]) -> str:
    host, port = address
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def peers(client: tuple[str, int], server: tuple[str, int]) -> set[int] | None:
    """The processes holding the client end of a loopback TCP connection to this daemon.
    None if that cannot be told: no lsof, or a program lsof may not look into (another
    account's). Raises AskerGone when the client end has been closed."""
    if system.WINDOWS:
        from .system import windows

        return _holders(windows.connections(), client, server)
    program = lsof()
    if program is None or not client[0] or not isinstance(client[1], int):
        return None
    try:
        done = subprocess.run(  # noqa: S603 - a fixed argv, no shell
            [program, "-nP", "-w", "-a", f"-iTCP@{_end(server)}", "-FpnT"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=TIMEOUT_SECONDS,
            env=child_env({"LC_ALL": "C"}),
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    # Every socket on the daemon's port is listed, under its process, with its state after
    # it: "n127.0.0.1:62985->127.0.0.1:7421" is the client's end, the other way round is
    # ours, and "n127.0.0.1:7421" is the one we listen on, which shows the look worked.
    theirs = f"{_end(client)}->{_end(server)}"
    ours = f"{_end(server)}->{_end(client)}"
    me = os.getpid()
    pid: int | None = None
    name = ""
    found: set[int] = set()
    worked = open_here = False
    for line in done.stdout.splitlines():
        if line.startswith("p"):
            pid, name = (int(line[1:]) if line[1:].isdigit() else None), ""
        elif line.startswith("n"):
            name = line[1:]
            if name == theirs and pid is not None and pid != me:
                found.add(pid)
            worked = worked or pid == me
        elif line == "TST=ESTABLISHED" and name == ours and pid == me:
            open_here = True
    if found:
        return found
    if worked and not open_here:  # our end is closed, or closing: the other one has left
        raise AskerGone
    return None


def _holders(
    connections: list[tuple[int, tuple[str, int], tuple[str, int], bool]] | None,
    client: tuple[str, int],
    server: tuple[str, int],
) -> set[int] | None:
    """`peers`, from a list of every connection: pid, own end, other end, established."""
    if connections is None:
        return None
    me = os.getpid()
    found = {
        pid for pid, here, there, _ in connections if (here, there) == (client, server) and pid
    } - {me}
    if found:
        return found
    mine = [(here, there, up) for pid, here, there, up in connections if pid == me]
    worked = any(here == server for here, _, _ in mine)
    if worked and (server, client, True) not in mine:
        raise AskerGone
    return None


def request_from_agent(client: object, server: object) -> str | None:
    """What this daemon started that a request comes from, if anything. Raises AskerGone
    when the program that sent it has already left. Slow (about 70 ms), so asked only
    while something runs and only for requests that change things."""
    if not _started:
        return None
    if client is None:  # the connection was reset before the server could read its address
        raise AskerGone
    if not isinstance(client, tuple | list) or not isinstance(server, tuple | list):
        return None
    if len(client) != 2 or len(server) != 2:
        return None
    pids = peers((str(client[0]), client[1]), (str(server[0]), server[1]))
    if not pids:
        return None
    for root, start in list(_started.items()):  # needs no table, so it is asked first
        if any(system.holds(root, pid) for pid in pids):
            return start.what
    marked = _marked()
    procs = table()
    if procs is None:
        return None
    for root, start in list(_started.items()):
        if start.still_leads(procs, root):
            note_tree(procs, root, start.seen)
        _note_marked(procs, marked, start)
    if not pids & procs.keys():  # it left between the two looks
        raise AskerGone
    return next((what for pid in sorted(pids) if (what := agent_behind(procs, pid))), None)
