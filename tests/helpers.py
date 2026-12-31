"""Small helpers shared by the tests."""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from elamness import procs, system
from elamness.store import EventStore


def link_to_folder(path: Path, target: Path) -> None:
    """Make a symbolic link, or skip the test: on Windows an ordinary account has no right to
    one unless developer mode is on."""
    try:
        path.symlink_to(target, target_is_directory=True)
    except OSError as error:
        if getattr(error, "winerror", None) != 1314:
            raise
        pytest.skip("this account may not make links")


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "init.defaultBranch=main",
            "-C",
            str(cwd),
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout


def wait_until(check: Callable[[], Any], timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.02)
    raise AssertionError("timed out waiting for a condition")


def call(
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, Any]:
    """One raw HTTP request to the daemon, with exactly the headers given."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        raw = response.read()
    finally:
        connection.close()
    try:
        return response.status, json.loads(raw)
    except ValueError:
        return response.status, raw


def rule_path(path: Path | str) -> str:
    """A path as a Claude rule holds it after its first slash."""
    return system.rule_path(str(path))


def set_home(monkeypatch: Any, path: Path) -> None:
    """Make `path` the home directory, by the name each system uses for it."""
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.setenv("USERPROFILE", str(path))


def kill(pid: int) -> None:
    """Make a program end, if it still runs. Windows refuses for one that has ended."""
    with contextlib.suppress(OSError):
        os.kill(pid, system.KILL)


def process_gone(pid: int) -> bool:
    """True when the process no longer runs. A zombie counts as gone."""
    if system.WINDOWS:  # os.kill(pid, 0) would send it Ctrl-C there
        return pid not in (procs.table() or {pid: None})
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False  # no /proc here; the signal check above says it is still there
    return stat.rpartition(")")[2].split()[0] == "Z"


FIXTURES = Path(__file__).parent / "fixtures"

# What starts each fake agent, by its path.
FAKE_COMMANDS: dict[str, list[str]] = {}

_FAKE_AGENT = """#!{python}
# A stand-in for an agent CLI: records how it was called, then replays a recorded stream.
import json, subprocess, sys
from pathlib import Path

here = Path(__file__).parent
calls = here / "calls.jsonl"
script = json.loads((here / "script.json").read_text())
apart = {{step["when"]: step for step in script if "when" in step}}
steps = [step for step in script if "when" not in step]
said = [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []
count = sum(1 for call in said if not set(call["argv"]) & set(apart))
stdin = "" if sys.stdin.isatty() else sys.stdin.read()
with calls.open("a") as handle:
    handle.write(json.dumps({{"argv": sys.argv[1:], "stdin": stdin}}) + "\\n")
own = [apart[word] for word in sys.argv[1:] if word in apart]
step = own[0] if own else steps[min(count, len(steps) - 1)]
for call in step.get("hooked", []):  # through the hook its settings name, as Claude Code does
    settings = json.loads(sys.argv[sys.argv.index("--settings") + 1])
    hook = settings["hooks"]["PreToolUse"][0]["hooks"][0]
    argv = [hook["command"], *hook["args"]]
    subprocess.run(argv, input=json.dumps(call).encode(), stdout=subprocess.DEVNULL, check=True)
sys.stderr.write(step.get("stderr", ""))
sys.stdout.write(step.get("stdout", ""))
sys.exit(step.get("exit", 0))
"""


class FakeAgent:
    """An executable that stands in for `claude` or `codex` in tests.

    Each call replays the next step of `script`: {"stdout": ..., "stderr": ..., "exit": ...}.
    A step's `hooked` lists calls it first takes through the PreToolUse hook in its settings.
    A step with `when` stands apart: it answers every call that has this word as an argument.
    The last step repeats. `calls` lists the arguments and input of every call so far.
    """

    def __init__(self, directory: Path, name: str, script: list[dict[str, Any]]) -> None:
        import sys

        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / name
        self.path.write_text(_FAKE_AGENT.format(python=sys.executable))
        self.path.chmod(0o755)
        if system.WINDOWS:  # a script is no program there; conftest.py reads this
            FAKE_COMMANDS[str(self.path)] = [sys.executable, str(self.path)]
        self._calls = directory / "calls.jsonl"
        (directory / "script.json").write_text(json.dumps(script))

    @property
    def calls(self) -> list[dict[str, Any]]:
        if not self._calls.exists():
            return []
        return [json.loads(line) for line in self._calls.read_text().splitlines()]


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def full(store: EventStore, when: str = "1") -> None:
    """From now on the log takes no event, or none this condition on the new row holds for."""
    store._db.execute(
        f"CREATE TEMP TRIGGER full BEFORE INSERT ON events WHEN {when} "
        "BEGIN SELECT RAISE(FAIL, 'database or disk is full'); END"
    )


def room(store: EventStore) -> None:
    """The log takes every event again."""
    store._db.execute("DROP TRIGGER temp.full")
