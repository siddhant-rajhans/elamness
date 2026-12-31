"""Shared fixtures. Every test works in a temporary directory with the mock agent."""

from __future__ import annotations

import itertools
import os
import re
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from helpers import FAKE_COMMANDS, git, wait_until

from elamness import checking, system
from elamness.agents.mock import MockAdapter
from elamness.cli import Client
from elamness.config import Paths
from elamness.core import Core
from elamness.daemon.main import Daemon

# Tests of the sandboxes of Linux and macOS, with commands for /bin/sh. The one on Windows
# is tested in test_sandbox_windows.py.
UNIX_SANDBOX = {"test_check_sandbox", "test_landing_sandbox", "test_sandbox"}
COUNT = itertools.count()


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    # ELAMNESS_TEST_PART=2/4 runs the second of four parts, so that CI can run them at once.
    if part := os.environ.get("ELAMNESS_TEST_PART"):
        which, parts = (int(number) for number in part.split("/"))
        assert 1 <= which <= parts
        items[:] = items[which - 1 :: parts]
    if system.WINDOWS:
        for item in items:
            if item.path.stem in UNIX_SANDBOX:
                item.add_marker(pytest.mark.skip(reason="see test_sandbox_windows.py"))


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=system.WINDOWS)
def fake_agents_start_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """A FakeAgent is a Python script, which Windows does not start by itself."""
    real = system.command
    monkeypatch.setattr(system, "command", lambda name: FAKE_COMMANDS.get(name) or real(name))


@pytest.fixture(autouse=system.WINDOWS)
def checks_are_written_for_sh(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The tests' checks are lines for /bin/sh, so on Windows Git's sh reads them, from a
    file. What Elamness starts itself there, cmd.exe, is in the tests of the real sandbox."""
    if request.path.stem in ("test_sandbox_windows", "test_trial_sandbox"):
        return
    shell = Path(system.git()[0]).parent.parent / "bin" / "sh.exe"

    def argv(setup: dict[str, Any]) -> list[str]:
        script = tmp_path / f"check-{next(COUNT)}.sh"
        # sh would read the backslashes of a Windows path as escapes.
        line = re.sub(r"[A-Za-z]:\\[^\s'\";]*", lambda m: m[0].replace("\\", "/"), setup["command"])
        script.write_text(line + "\n", encoding="utf-8", newline="\n")
        return [str(shell), script.as_posix()]

    monkeypatch.setattr(checking, "argv", argv)


@pytest.fixture
def work(tmp_path: Path) -> Path:
    """The one directory tree agents are allowed to run in."""
    path = tmp_path / "work"
    path.mkdir()
    return path


@pytest.fixture
def repo(work: Path) -> Path:
    """A git checkout with one commit."""
    path = work / "repo"
    path.mkdir()
    git(path, "init", "-q")
    (path / "README.md").write_bytes(b"hello\n")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "first")
    return path


@dataclass
class Running:
    core: Core
    daemon: Daemon
    client: Client
    home: Path
    port: int
    thread: threading.Thread

    def stop(self) -> None:
        self.daemon.stop()
        self.thread.join(timeout=20)
        assert not self.thread.is_alive(), "the daemon did not stop"


@pytest.fixture
def start_daemon(tmp_path: Path, work: Path) -> Iterator[Callable[..., Running]]:
    """Start a real daemon on a free loopback port, in a thread."""
    started: list[Running] = []

    def start(**options: Any) -> Running:
        home = tmp_path / "home"
        # Only the mock agent, so no test touches a real agent CLI or its login.
        options.setdefault("adapters", {"mock": MockAdapter()})
        core = Core(Paths(home), allowed_roots=[work], kill_after=0.5, **options)
        daemon = Daemon(core, port=0)
        thread = threading.Thread(target=daemon.run, daemon=True)
        thread.start()
        wait_until(lambda: daemon.started)
        running = Running(core, daemon, Client(home), home, daemon.port, thread)
        started.append(running)
        return running

    yield start
    for running in started:
        if running.thread.is_alive():
            running.stop()


@pytest.fixture
def daemon(start_daemon: Callable[..., Running]) -> Running:
    return start_daemon()


@pytest.fixture(autouse=True)
def only_the_path_given(monkeypatch: pytest.MonkeyPatch) -> None:
    """On Windows programs are also looked for where the account's own are installed. A test
    finds what its PATH names, whatever this machine has."""
    if system.WINDOWS:
        monkeypatch.setattr(system.windows, "_saved_path", list)
        monkeypatch.setattr(system.windows, "_usual_places", list)
