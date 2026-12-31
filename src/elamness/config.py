"""Where Elamness keeps its state, and the token that guards the local API."""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from pathlib import Path

from . import system

DEFAULT_PORT = 7421
MIN_TOKEN_LENGTH = 32
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def default_home() -> Path:
    """Return the state directory: $ELAMNESS_HOME, else $XDG_STATE_HOME/elamness.

    On Windows it is %LOCALAPPDATA%\\elamness: the profile's own folder is closed to other
    accounts, which matters there because a file's mode protects nothing."""
    if env := os.environ.get("ELAMNESS_HOME"):
        return Path(env).expanduser()
    if system.WINDOWS and (local := os.environ.get("LOCALAPPDATA")):
        return Path(local) / "elamness"
    base = os.environ.get("XDG_STATE_HOME") or "~/.local/state"
    return Path(base).expanduser() / "elamness"


@dataclass(frozen=True)
class Paths:
    home: Path

    @property
    def db(self) -> Path:
        return self.home / "events.sqlite3"

    @property
    def token(self) -> Path:
        return self.home / "token"

    @property
    def workspaces(self) -> Path:
        return self.home / "workspaces"

    @property
    def objects(self) -> Path:
        """Where frozen working trees keep their git objects, outside any repository."""
        return self.home / "objects"

    @property
    def landings(self) -> Path:
        """Where a landing checks out the commit it is about to land, to run the check there."""
        return self.home / "landings"

    @property
    def trials(self) -> Path:
        """Where a trial keeps its copy of the skill it is about, while it lasts."""
        return self.home / "trials"

    @property
    def once(self) -> Path:
        """Where a run's calls approved once are marked used (see agents/once.py)."""
        return self.home / "once"

    @property
    def own_files(self) -> list[Path]:
        """Files and directories of Elamness's own that no agent should read or change.

        The workspaces are not among them: agents work there.
        """
        return [
            self.token,
            self.db,
            self.db.with_name(self.db.name + "-wal"),
            self.db.with_name(self.db.name + "-shm"),
            self.home / "daemon.json",
            self.home / "daemon.lock",
            self.objects,
            self.landings,
            self.trials,
            self.once,
        ]

    def ensure(self) -> Paths:
        system.private_directory(self.home)
        system.private_directory(self.workspaces)
        self.objects.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.landings.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.trials.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Made here, so that agents' deny rules for it cover what is put in it later.
        self.once.mkdir(parents=True, exist_ok=True, mode=0o700)
        return self


def load_or_create_token(path: Path) -> str:
    """Read the API token, or make one. A missing, empty or cut-short file is replaced."""
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError:
        token = ""
    if len(token) >= MIN_TOKEN_LENGTH:
        return token
    token = secrets.token_urlsafe(32)
    write_private(path, token)
    return token


def write_private(path: Path, text: str) -> None:
    """Write a file only this account can read. It appears whole or not at all: another
    program may look for it at any moment."""
    fresh = path.with_name(path.name + ".new")
    fd = os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        if hasattr(os, "fchmod"):
            os.fchmod(handle.fileno(), 0o600)
        handle.write(text + "\n")
    system.replace(fresh, path)
