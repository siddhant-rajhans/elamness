"""Programs an agent run or a check started cannot change anything through the API."""

from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import Running
from helpers import call, wait_until

from elamness import procs, system
from elamness.procs import Proc


def _table(*rows: tuple[int, int, int]) -> dict[int, Proc]:
    return {pid: Proc(pid, ppid, pgid, "") for pid, ppid, pgid in rows}


def test_a_process_is_traced_to_the_run_that_started_it() -> None:
    # launchd 1, the daemon 50, an agent 60 leading its group, a shell 61 it started in a
    # group of its own (as Claude Code does), and that shell's curl 62.
    table = _table((1, 0, 1), (50, 1, 50), (60, 50, 60), (61, 60, 61), (62, 61, 61))
    procs.started(60, "the claude run ses_a")
    try:
        assert procs.lineage(table, 62) == [62, 61, 60, 50, 1]
        assert procs.agent_behind(table, 62) == "the claude run ses_a"
        assert procs.agent_behind(table, 50) is None
        assert procs.descendants(table, 60) == {61, 62}
        # The shell's parent left and launchd took it in: its group still says where it
        # came from when a member of the agent's own group is asked.
        orphan = _table((1, 0, 1), (60, 50, 60), (63, 1, 60))
        assert procs.agent_behind(orphan, 63) == "the claude run ses_a"
    finally:
        procs.ended(60)
    assert not procs.any_started()
    assert procs.agent_behind(table, 62) is None


def test_the_process_table_is_read() -> None:
    table = procs.table()
    assert table is not None
    me = table[os.getpid()]
    assert me.ppid == os.getppid() and me.started
    assert me.rss > 1024**2, "in bytes"
    assert procs.lineage(table, os.getpid())[:2] == [os.getpid(), os.getppid()]


CHILD = textwrap.dedent(
    """
    import json, subprocess, sys, urllib.error, urllib.request
    port, token, depth = int(sys.argv[1]), sys.argv[2], int(sys.argv[3])
    if depth > 0:  # ask through a child of our own, one level further down
        done = subprocess.run([sys.executable, __file__, str(port), token, str(depth - 1)],
                              stdin=sys.stdin, capture_output=True, text=True)
        print(done.stdout, end="")
        sys.exit(0)
    sys.stdin.readline()  # wait until the test has said who we are
    out = {}
    for method in ("GET", "POST"):
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/rules", method=method,
            data=b"{}" if method == "POST" else None,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=10) as reply:
                out[method] = [reply.status, None]
        except urllib.error.HTTPError as error:
            body = json.loads(error.read() or b"{}")
            out[method] = [error.code, body.get("error", {}).get("code")]
    print(json.dumps(out))
    """
)


@pytest.mark.skipif(not procs.can_trace(), reason="needs lsof to find the program behind a request")
@pytest.mark.parametrize("depth", [0, 2])
def test_a_program_an_agent_started_cannot_change_anything(
    daemon: Running, tmp_path: os.PathLike[str], depth: int
) -> None:
    script = os.path.join(tmp_path, "child.py")
    with open(script, "w") as handle:
        handle.write(CHILD)
    child = subprocess.Popen(  # noqa: S603 - our own script
        [sys.executable, script, str(daemon.port), daemon.core.token, str(depth)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    procs.started(child.pid, "the mock run ses_test")
    try:
        out, _ = child.communicate("go\n", timeout=60)
    finally:
        procs.ended(child.pid)
    replies = json.loads(out)
    assert replies["GET"] == [200, None]  # reading is not deciding
    assert replies["POST"] == [403, "forbidden_agent"]

    # The same request from a program no run started goes on to the route itself.
    status, body = call(
        daemon.port,
        "POST",
        "/v1/rules",
        body=b"{}",
        headers={"Authorization": f"Bearer {daemon.core.token}"},
    )
    assert status != 403 and body["error"]["code"] != "forbidden_agent"


def test_a_reused_pid_is_never_signalled() -> None:
    # 70 was seen under the run, started at one time. Now a program that started at
    # another time has that pid: a different program, left alone.
    seen = {70: "Wed Dec 23 04:00:00 2026", 71: "Wed Dec 23 04:00:01 2026"}
    table = {
        70: Proc(70, 1, 70, "Wed Dec 23 05:00:00 2026"),
        71: Proc(71, 1, 71, "Wed Dec 23 04:00:01 2026"),
        72: Proc(72, 71, 71, "Wed Dec 23 04:00:02 2026"),
    }
    assert procs.live_groups(table, seen) == {71}
    noted: dict[int, str] = {}
    procs.note_tree(table, 71, noted)
    assert noted == {71: "Wed Dec 23 04:00:01 2026", 72: "Wed Dec 23 04:00:02 2026"}


NOTED = "Wed Dec 23 04:00:00 2026"


def test_a_command_left_in_the_background_is_still_traced_to_its_run() -> None:
    # A shell 61 the agent started in a group of its own put curl 62 in the background and
    # exited: launchd took 62 in, and neither its parent nor its group names the agent 60.
    seen = {60: NOTED, 61: NOTED}
    left = {
        1: Proc(1, 0, 1, "boot"),
        60: Proc(60, 50, 60, NOTED),
        62: Proc(62, 1, 61, "Wed Dec 23 04:00:05 2026"),
        63: Proc(63, 1, 63, NOTED),
    }
    procs.started(60, "the claude run ses_a", seen)
    try:
        assert procs.agent_behind(left, 62) == "the claude run ses_a"
        assert procs.agent_behind(left, 63) is None
        seen[63] = NOTED  # one that made a group of its own, but was seen under the run
        assert procs.agent_behind(left, 63) == "the claude run ses_a"
        # Pid 61 is another program's now, which leads a group of its own: not the run's.
        reused = {**left, 61: Proc(61, 1, 61, "Wed Dec 23 09:00:00 2026")}
        assert procs.agent_behind(reused, 61) is None
        assert procs.agent_behind(reused, 62) is None
    finally:
        procs.ended(60)


@pytest.mark.skipif(system.WINDOWS, reason="a run's job holds what it starts there")
def test_only_what_an_earlier_daemon_left_is_ended(tmp_path: Path) -> None:
    ours, theirs = tmp_path / "ours", tmp_path / "theirs"
    ours.mkdir()
    theirs.mkdir()
    old, new = procs.marks_of(ours) + "0" * 8, procs.marks_of(ours) + "1" * 8
    waits = "import time; print('up', flush=True); time.sleep(60)"
    # macOS does not show the environment of what it starts, so that is found from the tree.
    stubborn = (
        "import signal, subprocess; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"subprocess.Popen(['/bin/sleep', '60'], start_new_session=True); {waits}"
    )
    # Its child makes a group of its own, and stays when the program itself goes.
    leaves = (
        "import subprocess, sys; "
        f"subprocess.Popen([sys.executable, '-c', {waits!r}], start_new_session=True)"
    )
    started = {
        name: subprocess.Popen(
            [sys.executable, "-c", code],
            env={**os.environ, procs.MARKER: marks + "a" * 12},
            stdout=subprocess.PIPE,
            start_new_session=True,
        )
        for name, code, marks in (
            ("stubborn", stubborn, old),
            ("left behind", leaves, old),
            ("this daemon's", waits, new),
            ("another folder's", waits, procs.marks_of(theirs) + "0" * 8),
        )
    }
    try:
        for process in started.values():
            assert process.stdout is not None and process.stdout.readline() == b"up\n"
        started["left behind"].wait(timeout=20)
        table = procs.table() or {}
        [asleep] = procs.descendants(table, started["stubborn"].pid)
        marked = {pid for pid, marker in procs._marked().items() if marker.startswith(old)}
        [child] = marked - {started["stubborn"].pid, asleep}
        assert procs.end_left(procs.marks_of(ours), but=new, grace=0.5) == 3
        assert started["stubborn"].wait(timeout=5) == -system.KILL, "it did not go when asked"
        wait_until(lambda: not {asleep, child} & (procs.table() or {}).keys())
        assert started["this daemon's"].poll() is None
        assert started["another folder's"].poll() is None
        assert procs.end_left(procs.marks_of(ours), but=new) == 0, "nothing is left to end"
    finally:
        for process in started.values():
            system.end_group(process.pid, system.KILL)
            process.wait(timeout=20)
            if process.stdout is not None:
                process.stdout.close()


@pytest.mark.skipif(system.WINDOWS, reason="a job ends the run there, and needs no guard")
def test_the_guard_ends_what_it_was_told_of_once_the_daemon_is_gone(tmp_path: Path) -> None:
    # None of these carries a mark, so the guard goes by what it is told alone.
    waits = [sys.executable, "-c", "import time; time.sleep(60)"]
    going, ended, leader = (subprocess.Popen(waits, process_group=0) for _ in range(3))
    # Not the leader of its group, so not something a daemon started.
    follower = subprocess.Popen(waits, process_group=leader.pid)
    guard = subprocess.Popen(
        [sys.executable, "-I", "-m", "elamness.guard", procs.marks_of(tmp_path)],
        stdin=subprocess.PIPE,
    )
    try:
        assert guard.stdin is not None
        told = f"+{going.pid}\n+{ended.pid}\n+{follower.pid}\n-{ended.pid}\n+\n?\n\n"
        guard.stdin.write(told.encode())
        guard.stdin.flush()
        with pytest.raises(subprocess.TimeoutExpired):
            guard.wait(timeout=1)
        assert going.poll() is None, "its daemon is still there"
        guard.stdin.close()
        assert going.wait(timeout=20) == -system.STOP
        assert guard.wait(timeout=20) == 0
        assert [ended.poll(), leader.poll(), follower.poll()] == [None] * 3
    finally:
        guard.kill()
        for process in (going, ended, leader, follower):
            process.kill()
            process.wait(timeout=20)


def test_a_pid_that_is_another_programs_by_then_is_left_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Told of 70, and it went when asked. The next look finds an unrelated 70.
    looks = [{70: Proc(70, 1, 70, NOTED)}, {70: Proc(70, 1, 70, "Wed Dec 23 09:00:00 2026")}]
    signals: list[tuple[int, int]] = []
    monkeypatch.setattr(procs, "_marked", dict)
    monkeypatch.setattr(procs, "table", lambda: looks.pop(0) if len(looks) > 1 else looks[0])
    monkeypatch.setattr(system, "end_group", lambda group, sig: signals.append((group, sig)))
    assert procs.end_left("0" * 12, [70], grace=0.1) == 1
    assert signals == [(70, system.STOP)]


def test_the_guard_is_told_what_starts_and_what_ended(monkeypatch: pytest.MonkeyPatch) -> None:
    pipe = io.BytesIO()
    monkeypatch.setattr(procs, "_guard", SimpleNamespace(stdin=pipe))
    procs.started(999_999, "a check Elamness ran")
    procs.ended(999_999)
    assert pipe.getvalue() == b"+999999\n-999999\n"


@pytest.mark.skipif(system.WINDOWS, reason="there is no guard there")
def test_a_guard_that_hangs_or_is_gone_holds_nothing_up(tmp_path: Path) -> None:
    procs.serve(tmp_path, guarded=True)
    procs.mark()
    guard = procs._guard
    try:
        assert guard is not None and guard.stdin is not None
        os.kill(guard.pid, signal.SIGSTOP)
        # More than a pipe holds.
        telling = threading.Thread(
            target=lambda: [procs._tell_guard("+", 999_999) for _ in range(20_000)]
        )
        telling.start()
        telling.join(timeout=5)
        assert not telling.is_alive(), "it waits for the guard"
        guard.kill()
        guard.wait(timeout=20)
        procs._tell_guard("+", 999_999)
        procs.mark()
        assert procs._guard is not guard, "the next run gets a new one"
    finally:
        for each in {guard, procs._guard} - {None}:
            each.kill()
            each.wait(timeout=20)
            each.stdin.close()
        procs.serve(tmp_path)


def test_marks_name_the_state_directory_and_the_daemon(tmp_path: Path) -> None:
    home, other = tmp_path / "home", tmp_path / "other"
    home.mkdir()
    other.mkdir()
    assert procs.marks_of(home) == procs.marks_of(tmp_path / "other" / ".." / "home")
    assert procs.marks_of(home) != procs.marks_of(other)
    first, second = procs.serve(home), procs.serve(home)
    assert first != second and first[:12] == second[:12] == procs.marks_of(home)
    one, two = procs.mark()[procs.MARKER], procs.mark()[procs.MARKER]
    assert one != two and one.startswith(second) and two.startswith(second)
    assert procs._MARK.search(f"claude -p {procs.MARKER}={one} HOME=/x"), "as ps shows it"
    assert procs._guard is None, "only a daemon asks for one"


LEAVER = textwrap.dedent(
    """
    import os, socket, struct, sys
    port, token, how = int(sys.argv[1]), sys.argv[2], sys.argv[3]
    sys.stdin.readline()
    link = socket.create_connection(("127.0.0.1", port))
    link.sendall((f"POST /v1/rules HTTP/1.1\\r\\nHost: 127.0.0.1:{port}\\r\\n"
        f"Authorization: Bearer {token}\\r\\nContent-Length: 2\\r\\n\\r\\n{{}}").encode())
    if how == "reset":
        link.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        link.close()
    if how == "half":  # it closes only its own side: a person's screen never does
        link.shutdown(socket.SHUT_WR)
        link.recv(100)
    os._exit(0)
    """
)


@pytest.mark.skipif(not procs.can_trace(), reason="needs lsof to find the program behind a request")
@pytest.mark.parametrize("how", ["leave", "reset", "half"])
def test_a_program_that_sends_and_leaves_changes_nothing(
    daemon: Running, tmp_path: os.PathLike[str], how: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = os.path.join(tmp_path, "leaver.py")
    with open(script, "w") as handle:
        handle.write(LEAVER)
    found: list[str] = []
    real = procs.request_from_agent

    def asked(client: object, server: object) -> str | None:
        time.sleep(0.3)  # long enough for the program to have gone
        try:
            who = real(client, server)
        except procs.AskerGone:
            found.append("gone")
            raise
        found.append(who or "let through")
        return who

    monkeypatch.setattr(procs, "request_from_agent", asked)
    child = subprocess.Popen(  # noqa: S603 - our own script
        [sys.executable, script, str(daemon.port), daemon.core.token, how],
        stdin=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    procs.started(child.pid, "the mock run ses_test")
    before = daemon.core.store.last_seq()
    try:
        child.communicate("go\n", timeout=30)
        deadline = time.monotonic() + 10
        while not found and time.monotonic() < deadline:
            time.sleep(0.05)
    finally:
        procs.ended(child.pid)
    # Windows can drop a reset connection before the request is read: then nobody asked.
    assert found == ["gone"] or (system.WINDOWS and how == "reset" and not found)
    assert daemon.core.store.last_seq() == before


@pytest.mark.skipif(system.WINDOWS, reason="lsof's output; test_system.py covers Windows")
def test_a_connection_whose_other_end_cannot_be_seen_goes_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Another account's program (sshd, for a screen reached through a tunnel) is not listed.
    # Our own end is still open, so the asker has not left: the token decides, as before.
    def listed(state: str) -> Callable[..., subprocess.CompletedProcess[str]]:
        ours = "n127.0.0.1:7421->127.0.0.1:50000\nTST="
        out = f"p{os.getpid()}\nf4\nn127.0.0.1:7421\nTST=LISTEN\nf5\n{ours}{state}\n"
        return lambda *_a, **_k: subprocess.CompletedProcess([], 0, out, "")

    monkeypatch.setattr(procs, "lsof", lambda: "/usr/sbin/lsof")
    ends = (("127.0.0.1", 50000), ("127.0.0.1", 7421))
    monkeypatch.setattr(subprocess, "run", listed("ESTABLISHED"))
    assert procs.peers(*ends) is None
    monkeypatch.setattr(subprocess, "run", listed("CLOSE_WAIT"))
    with pytest.raises(procs.AskerGone):
        procs.peers(*ends)
    # lsof ran and listed nothing at all, not even the socket we listen on: not known.
    monkeypatch.setattr(
        subprocess, "run", lambda *_a, **_k: subprocess.CompletedProcess([], 1, "", "")
    )
    assert procs.peers(*ends) is None


def test_a_run_that_ended_does_not_take_in_the_program_that_got_its_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The run's agent 60 has ended, what it left is still being ended, and pid 60 is now a
    # person's own shell. It may decide, and it must never join what the sweep will end.
    seen = {60: NOTED}
    table = {60: Proc(60, 1, 60, "later"), 61: Proc(61, 60, 60, "later")}
    ends = (("127.0.0.1", 50000), ("127.0.0.1", 7421))
    monkeypatch.setattr(procs, "peers", lambda *_a: {61})
    monkeypatch.setattr(procs, "table", lambda: table)
    procs.started(60, "the claude run ses_a", seen)
    try:
        assert procs.request_from_agent(*ends) is None
        assert seen == {60: NOTED}
    finally:
        procs.ended(60)
