"""The daemon as a real process: starting it, and stopping it with a signal."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from helpers import wait_until

from elamness import demo, procs, sandbox, system
from elamness import events as ev
from elamness.cli import Client
from elamness.daemon import main as daemon_main
from elamness.store import EventStore

# Windows has no signal another program can send but Ctrl-Break, to a group of its own.
if sys.platform == "win32":
    STOPS = [signal.CTRL_BREAK_EVENT]
    GROUP = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
else:
    # The last one is what a program gets when its terminal window is closed.
    STOPS = [signal.SIGINT, signal.SIGTERM, signal.SIGHUP]
    GROUP = {"start_new_session": True}
COMMAND = [sys.executable, "-m", "elamness.cli", "--port", "0"]


@pytest.fixture
def start(tmp_path: Path, work: Path) -> Iterator[Callable[[], subprocess.Popen[str]]]:
    """Start `elam daemon` as a real process; whatever is left is stopped afterwards."""
    started: list[subprocess.Popen[str]] = []

    def begin() -> subprocess.Popen[str]:
        home = tmp_path / "home"
        (home / "daemon.json").unlink(missing_ok=True)  # one that was killed leaves it
        process = subprocess.Popen(
            [*COMMAND, "--home", str(home), "daemon", "--allow-root", str(work)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            **GROUP,
        )
        started.append(process)
        wait_until(lambda: (home / "daemon.json").exists() or process.poll() is not None)
        assert process.poll() is None, "the daemon did not start"
        return process

    yield begin
    for process in started:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=20)
        if process.stdout is not None:
            process.stdout.close()


@pytest.fixture
def hangup() -> Iterator[Callable[[object], None]]:
    """Choose what a closed window does to what this test starts. A test run under nohup
    would hand it down as ignored."""
    if system.WINDOWS:
        yield lambda _: None
        return
    before = signal.getsignal(signal.SIGHUP)
    yield lambda handler: signal.signal(signal.SIGHUP, handler) and None
    signal.signal(signal.SIGHUP, before)


def _lineage(pid: int) -> list[int]:
    return procs.lineage(procs.table() or {}, pid)


def _under(pid: int) -> dict[int, str]:
    """What runs under a program, by pid, with its start time."""
    table = procs.table() or {}
    return {each: table[each].started for each in procs.descendants(table, pid)}


def _left(seen: dict[int, str]) -> set[int]:
    table = procs.table() or {}
    return {pid for pid, at in seen.items() if pid in table and table[pid].started == at}


def _guards(home: Path) -> list[int]:
    done = subprocess.run(
        ["ps", "-A", "-ww", "-o", "pid=,command="], capture_output=True, text=True
    )
    ours = f"elamness.guard {procs.marks_of(home)}"
    return [int(line.split()[0]) for line in done.stdout.splitlines() if ours in line]


def test_one_command_shows_the_demo_and_leaves_nothing(
    tmp_path: Path, hangup: Callable[[object], None]
) -> None:
    """`elam demo`: the story in the terminal, the change on the web screen, and Ctrl-C."""
    hangup(signal.SIG_DFL)
    made = tmp_path / "temporary"
    made.mkdir()
    places = dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(made))
    process = subprocess.Popen(
        [*COMMAND, "demo", "--print"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        env={**os.environ, **places, "PYTHONUTF8": "1"},
        **GROUP,
    )
    assert process.stdout is not None
    try:
        lines = []
        for line in process.stdout:
            lines.append(line.rstrip("\n"))
            if line.startswith("Ctrl-C ends the demo"):
                break
        story = [line.split(maxsplit=2)[2] for line in lines if line.startswith("  the ")]
        assert story[0] == "Make greet() say the person's name."
        assert story[1] == 'Done: greet("Ada") returns "Hello, Ada!" now.'
        assert story[2] == "0 passed, 1 failed. Sent back to the agent."
        assert story[3].startswith('Fixed: greet() says "Hello!" again')
        assert story[4:] == ["1 passed. Over to you."]
        bare = [line for line in lines if line.startswith("That check had no sandbox around it")]
        assert len(bare) == demo.check()["unsandboxed"]
        [home] = made.glob("elamness-demo-*/state")
        [item] = Client(home).request("GET", "/v1/inbox")["items"]
        assert (item["kind"], item["status"]) == ("review", "open")
        assert Client(home).page_url() in lines[-2]
        process.send_signal(STOPS[0])
        assert process.wait(timeout=30) == 0
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=20)
        process.stdout.close()
    assert not list(made.glob("elamness-demo-*"))


@pytest.mark.parametrize("stop_signal", STOPS)
def test_a_signal_stops_the_daemon_cleanly(
    start: Callable[[], subprocess.Popen[str]],
    hangup: Callable[[object], None],
    tmp_path: Path,
    repo: Path,
    stop_signal: signal.Signals,
) -> None:
    home = tmp_path / "home"
    hangup(signal.SIG_DFL)
    process = start()
    client = Client(home)
    pid = json.loads((home / "daemon.json").read_text())["pid"]
    # In a virtual environment on Windows, python.exe starts the real one as its child.
    assert pid == process.pid or (system.WINDOWS and process.pid in _lineage(pid))
    body = {"harness": "mock", "prompt": "working\n!sleep 120", "cwd": str(repo)}
    session_id = client.request("POST", "/v1/sessions", body=body)["session"]["id"]

    def running() -> bool:
        session = client.request("GET", f"/v1/sessions/{session_id}")["session"]
        return session["status"] == "running"

    wait_until(running)
    follower = client.events(session_id=session_id)  # an open stream must not block the exit
    next(follower)

    process.send_signal(stop_signal)
    output, _ = process.communicate(timeout=20)
    follower.close()
    assert process.returncode == 0, output
    assert "Traceback" not in output, output

    assert not (home / "daemon.json").exists()
    assert not (home / "events.sqlite3-wal").exists(), "the log was not closed properly"
    log = EventStore(home / "events.sqlite3")
    types = [event.type for event in log.read(session_id=session_id)]
    log.close()
    assert types[-2:] == [ev.SESSION_INTERRUPTED, ev.INBOX_OPENED]


def test_a_daemon_asked_to_stop_ends_as_one_that_is_done(
    start: Callable[[], subprocess.Popen[str]], tmp_path: Path
) -> None:
    process = start()
    stop = [sys.executable, "-m", "elamness.cli", "--home", str(tmp_path / "home"), "stop"]
    done = subprocess.run(stop, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    output, _ = process.communicate(timeout=20)
    # A service manager would start one again that failed.
    assert process.returncode == 0, output
    assert output.splitlines()[-1].startswith("Elamness was asked to stop"), output


@pytest.mark.skipif(system.WINDOWS, reason="Windows has no nohup")
def test_under_nohup_the_daemon_outlives_its_window(
    start: Callable[[], subprocess.Popen[str]], hangup: Callable[[object], None], tmp_path: Path
) -> None:
    hangup(signal.SIG_IGN)
    process = start()
    process.send_signal(signal.SIGHUP)
    with pytest.raises(subprocess.TimeoutExpired):
        process.wait(timeout=1)
    assert Client(tmp_path / "home").request("GET", "/v1/health")
    process.send_signal(signal.SIGTERM)
    assert process.wait(timeout=20) == 0


def _run(home: Path, repo: Path, prompt: str, until: str, check: str | None = None) -> str:
    """Start a run and wait for its first event of this type, or its message with this text."""
    client = Client(home)
    body: dict[str, object] = {"harness": "mock", "prompt": prompt, "cwd": str(repo)}
    if check is not None:
        body["check"] = {"command": check, "unsandboxed": True}
    session_id = str(client.request("POST", "/v1/sessions", body=body)["session"]["id"])
    with contextlib.closing(client.events(session_id=session_id)) as events:
        assert any(until in (each["type"], each["data"].get("text")) for each in events)
    return session_id


# The agent, and a program it started in a group of its own.
AT_WORK = "!hold 120 detached\nworking\n!sleep 120"


def _kill(home: Path) -> None:
    """End the daemon the way a crash does: it gets to do nothing. All of its process group
    goes, as launchd sees to when one of its services dies."""
    pid = json.loads((home / "daemon.json").read_text())["pid"]
    if system.WINDOWS:
        os.kill(pid, system.KILL)
    else:
        system.end_group(pid, system.KILL)


# macOS does not show the environment of its own programs, and this check has no others.
WAITS = "ping -n 120 127.0.0.1 >NUL" if system.WINDOWS else "sleep 120"


@pytest.mark.parametrize(
    "work_at",
    [
        {"prompt": AT_WORK, "until": "working"},
        {"prompt": "x", "until": ev.CHECK_STARTED, "check": WAITS},
    ],
    ids=["a run", "a check"],
)
def test_what_runs_ends_with_a_daemon_that_is_killed(
    start: Callable[[], subprocess.Popen[str]],
    tmp_path: Path,
    repo: Path,
    work_at: dict[str, str],
) -> None:
    home = tmp_path / "home"
    process = start()
    _run(home, repo, **work_at)
    if not system.WINDOWS:  # one that was killed is started again, and told what is going
        [guard] = _guards(home)
        os.kill(guard, system.KILL)
        wait_until(lambda: not _guards(home))
        _run(home, repo, "hello", ev.SESSION_FINISHED)
    daemon = json.loads((home / "daemon.json").read_text())["pid"]
    wait_until(lambda: len(_under(daemon)) >= 2, timeout=5)  # the guard is one of them
    running = _under(daemon)

    _kill(home)
    process.wait(timeout=20)
    wait_until(lambda: not _left(running), timeout=15)

    # What a check wrote to its temporary folder waits there for the next daemon.
    left = sandbox.left_scratch(procs.marks_of(home))
    assert len(left) == ("check" in work_at)
    start()
    wait_until(lambda: not any(path.exists() for path in left))


@pytest.mark.skipif(system.WINDOWS, reason="a job ends the run there, and needs no guard")
def test_the_next_daemon_ends_what_a_killed_one_and_its_guard_left(
    start: Callable[[], subprocess.Popen[str]], tmp_path: Path, repo: Path
) -> None:
    home = tmp_path / "home"
    process = start()
    session_id = _run(home, repo, AT_WORK, "working")
    [guard] = _guards(home)
    running = _under(process.pid)
    os.kill(guard, system.KILL)
    _kill(home)
    process.wait(timeout=20)
    time.sleep(1)
    assert _left(running) >= running.keys() - {guard}, "nobody was there to end them"

    start()
    wait_until(lambda: not _left(running), timeout=15)
    session = Client(home).request("GET", f"/v1/sessions/{session_id}")["session"]
    assert session["status"] == "interrupted"


@pytest.mark.parametrize("full", [False, True])
def test_a_state_directory_that_cannot_be_used_is_one_plain_sentence(
    tmp_path: Path,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    full: bool,
) -> None:
    (tmp_path / "a file").touch()
    home = tmp_path / "a file" / "home"
    monkeypatch.setattr(daemon_main, "disk_full", lambda path: full and path == home)
    assert daemon_main.serve(home, 0, [str(work)]) == 1
    [line] = capsys.readouterr().err.splitlines()
    assert line.startswith(f"elamness: cannot use the state directory {home}: ")
    assert line.endswith(" (the disk is full)") == full


def test_a_second_daemon_on_the_same_state_directory_refuses_to_start(
    start: Callable[[], subprocess.Popen[str]], tmp_path: Path, work: Path
) -> None:
    home = tmp_path / "home"
    first = start()
    second = subprocess.run(
        [*COMMAND, "--home", str(home), "daemon", "--allow-root", str(work)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert second.returncode == 1
    assert "already using" in second.stderr
    assert (home / "daemon.json").exists(), "the first daemon must be left alone"

    first.send_signal(STOPS[0] if system.WINDOWS else signal.SIGTERM)
    assert first.wait(timeout=20) == 0
