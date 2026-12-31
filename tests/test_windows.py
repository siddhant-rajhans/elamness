"""The calls to Windows itself. None of these may be skipped on Windows: each guards
something that would otherwise be off without anyone being told."""

from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from conftest import Running
from helpers import process_gone, wait_until

from elamness import procs, system
from elamness.agents.env import child_env
from elamness.config import Paths

windows: Any = sys.modules.get("elamness.system.windows")
# Taken before the fixture that turns it off for every test.
saved_path: Any = getattr(windows, "_saved_path", None)
pytestmark = pytest.mark.skipif(not system.WINDOWS, reason="Windows only")

# Starts a program in a process group and console of its own, says its pid, and waits.
PARENT = """
import subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                         creationflags=0x00000200 | 0x00000008)
print(child.pid, flush=True)
time.sleep(float(sys.argv[1]))
"""


def _start(seconds: float) -> tuple[subprocess.Popen[str], int]:
    parent = subprocess.Popen(
        [sys.executable, "-c", PARENT, str(seconds)],
        stdout=subprocess.PIPE,
        text=True,
        **system.own_group(),
    )
    system.adopt(parent.pid)
    assert parent.stdout is not None
    return parent, int(parent.stdout.readline())


def test_ending_a_run_ends_what_it_started_even_detached() -> None:
    parent, child = _start(120)
    assert system.holds(parent.pid, child) and not system.holds(parent.pid, os.getpid())
    system.end_own_group(parent.pid, system.STOP)
    parent.wait(timeout=10)
    wait_until(lambda: process_gone(child))
    system.release(parent.pid)


def test_what_a_run_left_behind_ends_when_the_run_is_let_go() -> None:
    parent, child = _start(0)
    parent.wait(timeout=10)
    assert not process_gone(child) and system.holds(parent.pid, child)
    system.release(parent.pid)
    wait_until(lambda: process_gone(child))


def test_a_program_waits_until_it_is_in_its_job(tmp_path: Path) -> None:
    mark = tmp_path / "ran"
    child = subprocess.Popen(
        [sys.executable, "-c", f"open({str(mark)!r}, 'w').close()"], **system.own_group()
    )
    time.sleep(1.0)
    assert child.poll() is None and not mark.exists()
    system.adopt(child.pid)
    assert child.wait(timeout=20) == 0 and mark.exists()
    system.release(child.pid)


def test_the_process_table_says_who_started_whom() -> None:
    table = procs.table()
    assert table is not None
    me = table[os.getpid()]
    assert me.ppid == os.getppid() and me.started and me.cpu > 0 and me.rss > 1024**2
    assert procs.can_trace()


def test_every_program_says_when_it_started() -> None:
    """Windows' own too, which an ordinary account may not open. Some of them name a parent
    that has gone, whose pid a program of a run can have by now: by their start it is known
    that they are not that run's."""
    table = procs.table()
    assert table is not None
    assert [pid for pid, proc in table.items() if pid and not proc.started] == []
    for proc in table.values():
        assert not proc.ppid or int(table[proc.ppid].started) <= int(proc.started)


def test_only_one_program_can_listen_on_the_port() -> None:
    with socket.socket() as first, socket.socket() as second:
        system.reserve_port(first)
        first.bind(("127.0.0.1", 0))
        first.listen()
        second.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        with pytest.raises(OSError):
            second.bind(first.getsockname())


def test_a_junction_is_a_link(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    done = subprocess.run(
        ["cmd.exe", "/c", "mklink", "/J", str(tmp_path / "alias"), str(real)],
        capture_output=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert system.is_link(tmp_path / "alias") and not system.is_link(real)


def test_a_folder_with_read_only_files_is_removed(tmp_path: Path) -> None:
    folder = tmp_path / "objects"
    folder.mkdir()
    (folder / "blob").write_text("x")
    (folder / "blob").chmod(stat.S_IREAD)
    system.remove_tree(folder)
    assert not folder.exists()


ASKER = """
import socket, sys
port, token, family, out = int(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
if family == "6":
    link = socket.socket(socket.AF_INET6)
    link.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
    link.connect(("::ffff:127.0.0.1", port))
else:
    link = socket.create_connection(("127.0.0.1", port))
link.sendall((f"POST /v1/rules HTTP/1.1\\r\\nHost: 127.0.0.1:{port}\\r\\n"
    f"Authorization: Bearer {token}\\r\\nConnection: close\\r\\n"
    f"Content-Length: 2\\r\\n\\r\\n{{}}").encode())
answer = b""
while part := link.recv(65536):
    answer += part
with open(out + ".part", "wb") as handle:
    handle.write(answer)
import os
os.replace(out + ".part", out)
"""
LEAVES = """
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(2)\\n" + sys.argv[1],
                  *sys.argv[2:]], creationflags=0x00000200 | 0x00000008)
"""


@pytest.mark.parametrize("family", ["4", "6"])
def test_a_program_left_behind_by_a_run_cannot_decide(
    daemon: Running, tmp_path: Path, family: str
) -> None:
    """Its parent has gone and it has a console of its own: only the job says whose it is."""
    out = tmp_path / "answer"
    words = [ASKER, str(daemon.port), daemon.core.token, family, str(out)]
    run = subprocess.Popen([sys.executable, "-c", LEAVES, *words], **system.own_group())
    system.adopt(run.pid)
    procs.started(run.pid, "the mock run ses_test")
    try:
        assert run.wait(timeout=20) == 0
        wait_until(out.exists)
    finally:
        procs.ended(run.pid)
    head, _, body = out.read_bytes().partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 403")
    assert json.loads(body)["error"]["code"] == "forbidden_agent"


def _who_may(path: Path, *more: str) -> str:
    """Who may do what with a file or folder, as Windows' own tool lists it."""
    listed = subprocess.run(["icacls", str(path), *more], capture_output=True, text=True)
    assert listed.returncode == 0, listed.stderr
    return listed.stdout


def _me() -> str:
    asked = subprocess.run(["whoami"], capture_output=True, text=True, check=True)
    return asked.stdout.strip()


def test_a_state_directory_is_closed_to_other_accounts(tmp_path: Path) -> None:
    home = tmp_path / "state"
    system.private_directory(home)
    (home / "token").write_text("x")
    listed = _who_may(home, "/T")
    for everyone in ("Everyone", "Authenticated Users"):
        assert everyone not in listed, listed
    # Others may ask for the folder's own dates and attributes, as on a Mac, and no more.
    assert listed.count("BUILTIN\\Users:") == listed.count("BUILTIN\\Users:(RA)") == 1, listed
    assert "BUILTIN\\Users:" not in _who_may(home / "token")
    assert listed.lower().count(f"{_me()}:") == 2, (
        "the account itself is named, on the folder and the file"
    )


def test_what_another_account_makes_in_a_workspace_can_be_read(tmp_path: Path) -> None:
    """The commands Codex runs in its sandbox belong to an account of Codex's, and so do the
    files they make. Those are open to the person only when the person is named."""
    made = Paths(tmp_path / "state").ensure().workspaces / "ws" / "made.txt"
    made.parent.mkdir()
    made.write_text("x")
    assert f"{_me()}:(I)(F)" in _who_may(made).lower().replace("(i)(f)", "(I)(F)")


def test_a_state_directory_an_earlier_version_made_gets_what_it_lacked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = tmp_path / "state"
    with monkeypatch.context() as earlier:
        earlier.setattr(windows, "PRIVATE", windows.PRIVATE.replace(windows.SEEN, ""))
        system.private_directory(home)
    folders = (home, home / "workspaces")
    folders[1].mkdir(mode=0o700)
    assert not any("BUILTIN\\Users:" in _who_may(each) for each in folders)
    Paths(home).ensure()
    for each in folders:
        listed = _who_may(each)
        assert "BUILTIN\\Users:(RA)" in listed, listed
        assert listed.lower().count(f"{_me()}:") == 1, listed
    rules = [windows.access_rules(each) for each in folders]
    Paths(home).ensure()
    assert [windows.access_rules(each) for each in folders] == rules, "and only once"


def test_a_program_installed_after_the_daemon_started_is_found(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    later, own = tmp_path / "later", tmp_path / "own"
    for folder in (later, own):
        folder.mkdir()
        (folder / "tool.exe").write_bytes(b"")
    monkeypatch.setenv("PATH", str(own))
    (own / "tool.exe").rename(own / "other.exe")
    assert system.command("tool") is None
    monkeypatch.setattr(windows, "_saved_path", lambda: [str(later), str(own).upper() + "\\"])
    assert system.command("tool") == [str(later / "tool.exe")]
    path = child_env()["PATH"].split(os.pathsep)
    assert path[:2] == [str(own), str(later)], "the daemon's own comes first, and once"


def test_the_saved_path_is_the_one_windows_gives_a_new_program() -> None:
    saved = [part.lower().rstrip("\\") for part in saved_path()]
    assert os.path.join(os.environ["SYSTEMROOT"], "system32").lower() in saved
