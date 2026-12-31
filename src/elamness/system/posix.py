"""macOS and Linux: process groups, signals and advisory locks."""

from __future__ import annotations

import contextlib
import fcntl
import os
import shutil
import signal
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

# Asks a program to stop, and makes it.
STOP: int = signal.SIGTERM
KILL: int = signal.SIGKILL
# What stops the daemon besides Ctrl-C.
STOP_SIGNALS: tuple[int, ...] = (signal.SIGTERM,)
# What the daemon gets when the terminal window it runs in is closed.
WINDOW_CLOSED: int | None = signal.SIGHUP
# A place git finds no hooks in.
NO_HOOKS = "/dev/null"


def lock(fd: int) -> None:
    """Hold the file for this process, or OSError when another one does."""
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def own_group() -> dict[str, Any]:
    """Arguments that start a program at the head of a process group of its own. Call
    `adopt` with its pid straight after."""
    return {"start_new_session": True}


def adopt(pid: int) -> None:
    """Take charge of a program started with `own_group`. Its group is enough here."""


def release(pid: int) -> None:
    """Let go of what `adopt` holds. Nothing here."""


def holds(root: int, pid: int) -> bool:
    """Whether the system itself says `pid` runs under `root`. It cannot say here: the
    process table is asked instead."""
    return False


def end_group(group: int, sig: int) -> None:
    """Signal every program of a process group. One that has gone is no error."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(group, sig)


def end_own_group(pid: int, sig: int) -> None:
    """Signal a program started with `own_group`, and all of its group."""
    end_group(pid, sig)


def search_path() -> str:
    """The PATH agents get: the one the daemon was started with."""
    return os.environ.get("PATH", "")


def git() -> list[str]:
    """The words every git command starts with."""
    return ["git"]


def command(name: str) -> list[str] | None:
    """The words that start an agent's CLI, or None when it is not installed."""
    path = shutil.which(name)
    return None if path is None else [path]


def is_link(path: Path | str) -> bool:
    """True for anything that stands for another path."""
    return os.path.islink(path)


def owns(info: os.stat_result) -> bool:
    """Whether a file is this account's own, in a folder where others can put files too."""
    return info.st_uid == os.getuid()


def only_in_cloud(info: os.stat_result) -> bool:
    """True for a file whose content is not on this disk, so that reading it would download
    it. macOS marks what iCloud Drive and its like took off the disk (SF_DATALESS)."""
    return bool(getattr(info, "st_flags", 0) & 0x4000_0000)


def remove_tree(path: Path | str) -> None:
    """Remove a directory Elamness made, whatever is left of it."""
    shutil.rmtree(path, ignore_errors=True)


def replace(fresh: Path, path: Path) -> None:
    """Put a file in the place of another, in one step."""
    os.replace(fresh, path)


def absolute(text: str) -> bool:
    """True when `text`, joined to a folder, would leave it by being absolute."""
    return text.startswith("/")


# What reads the line of a check. checking.argv is the only place that uses it.
SHELL: tuple[str, ...] = ("/bin/sh", "-c")


def command_line(argv: list[str]) -> str:
    """The one line Windows gives a program for its words, for tests of its policy."""
    return subprocess.list2cmdline(argv)


def direct(argv: list[str]) -> list[str]:
    """What starts exactly these words. Here a program gets its words as they are."""
    return argv


def top_folders() -> list[str]:
    """Only Windows' sandbox must be told each folder that may be read."""
    return []


def stay_awake(pid: int) -> list[str] | None:
    """A command that keeps the computer from idle sleep until process PID ends, on Linux
    where systemd runs it. None elsewhere; macOS has its own, in awake.py."""
    if not sys.platform.startswith("linux") or not Path("/run/systemd/system").is_dir():
        return None
    inhibit, tail = shutil.which("systemd-inhibit"), shutil.which("tail")
    if inhibit is None or tail is None:
        return None
    who = ["--who=Elamness", "--why=coding agents are running", "--mode=block"]
    return [inhibit, "--what=idle", *who, tail, f"--pid={pid}", "-f", "/dev/null"]


def names(text: str, path: str) -> bool:
    """Whether a call or a rule, written as text, names a path."""
    return path in text


def private_directory(path: Path) -> None:
    """Make a directory only this account can open, unless it is there already."""
    path.mkdir(parents=True, exist_ok=True, mode=0o700)


def rule_path(path: str) -> str:
    """A path as a permission rule writes it."""
    return path


def reserve_port(sock: socket.socket) -> None:
    """Let a restarted daemon take its port back at once."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
