"""The sandbox for checks on Windows: MXC's process container, and cmd.exe as the shell.

The first tests read the policy Elamness writes, on any system. The next start cmd.exe
without a sandbox, on any Windows. The last ones, `test_real_...`, attack the real sandbox.
They are skipped where Windows has none (Windows Server, and Windows 11 before 24H2) or it
is not installed, and fail instead with ELAMNESS_REQUIRE_SANDBOX=1, as in CI.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from helpers import git
from test_judge import settle
from test_landing import accepted, commit_on, land, stop
from test_sessions import Rig

from elamness import checking, procs, sandbox, system
from elamness.agents.env import child_env
from elamness.agents.mock import MockAdapter
from elamness.config import Paths
from elamness.core import Core
from elamness.errors import ElamError
from elamness.sandbox import SandboxInfo, SandboxResult, SandboxSpec

windows_only = pytest.mark.skipif(not system.WINDOWS, reason="Windows only")


def _spec(tmp_path: Path, network: bool = False) -> SandboxSpec:
    state = tmp_path / "state"
    folder = state / "workspaces" / "w1"
    for path in (folder / ".git", tmp_path / "scratch"):
        path.mkdir(parents=True)
    (folder / ".npmrc").write_text("")
    return SandboxSpec(folder, tmp_path / "scratch", state, network)


def _policy(spec: SandboxSpec, readable: list[str] | None = None) -> dict[str, Any]:
    tops = ["/some", str(spec.folder)] if readable is None else readable
    return sandbox.mxc_policy(spec, ["x", "a b"], {"A": "1"}, readable=tops)


# ------------------------------------------------------------- the policy


def test_the_policy_names_what_may_be_touched_and_nothing_else(tmp_path: Path) -> None:
    spec = _spec(tmp_path)
    folder, scratch = (os.path.realpath(one) for one in (spec.folder, spec.scratch))
    policy = _policy(spec)
    assert policy["filesystem"] == {
        "readwritePaths": [folder, scratch],
        "readonlyPaths": ["/some", str(Path(folder, ".git")), str(Path(folder, ".npmrc"))],
        "deniedPaths": [os.path.realpath(spec.state_home)],
    }, "the folder itself is never read-only, and its protected names are"
    assert policy["process"] == {"commandLine": 'x "a b"', "cwd": folder, "env": ["A=1"]}
    assert policy["containment"] == "processcontainer"
    assert policy["ui"] == {"disable": False, "clipboard": "none", "injection": False}


def test_the_policy_opens_the_network_only_when_asked_and_never_this_machine(
    tmp_path: Path,
) -> None:
    closed = {"default": "deny", "hostLoopback": "deny"}
    spec = _spec(tmp_path)
    assert _policy(spec)["network"] == {"egress": {"default": "deny"}, "ingress": closed}
    asked = SandboxSpec(spec.folder, spec.scratch, spec.state_home, True)
    assert _policy(asked)["network"] == {"egress": {"default": "allow"}, "ingress": closed}


def test_why_the_sandbox_did_not_start_is_read_from_the_end_of_what_it_said() -> None:
    said = 'noise {"error":{"code":"backend_unavailable","message":"needs a newer Windows"}} x'
    assert sandbox._mxc_error(said) == "needs a newer Windows"
    assert sandbox._mxc_error('{"error":{"code":') == "it gave no reason"
    assert sandbox._mxc_error("an ordinary failure") is None


@pytest.mark.parametrize(
    ("said", "code", "usable", "why"),
    [
        ("Required diagnostics are not collected by this build", 0, True, None),
        ("", 0, False, "send diagnostic events to Microsoft"),
        ('{"error":{"code":"x","message":"too old"}}', 0xFFFFFFFF, False, "start here: too old"),
    ],
)
def test_a_build_that_would_send_events_is_not_used(
    monkeypatch: pytest.MonkeyPatch, said: str, code: int, usable: bool, why: str | None
) -> None:
    def ran(argv: list[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
        assert argv[:2] == ["wxc", "--debug"]
        return subprocess.CompletedProcess(argv, code, b"", said.encode())

    monkeypatch.setattr(sandbox.subprocess, "run", ran)
    info = sandbox._probe(sandbox.KIND_MXC, "wxc", "Windows 10.0.26200")
    assert info.usable is usable
    assert why is None or why in (info.why or "")


@pytest.mark.parametrize(
    ("said", "connects", "reaches"),
    [(b"began", True, True), (b"began", False, False), (b"", False, None)],
    ids=["a firewall lets it through", "it is closed", "the program did not start"],
)
def test_it_is_found_out_once_whether_a_check_reaches_this_computer(
    monkeypatch: pytest.MonkeyPatch, said: bytes, connects: bool, reaches: bool | None
) -> None:
    asked = []

    def ran(argv: list[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
        policy = json.loads(Path(argv[-1]).read_text("utf-8"))
        asked.append(policy["network"])
        if connects:
            [port] = re.findall(r"'127\.0\.0\.1', (\d+)", policy["process"]["commandLine"])
            socket.create_connection(("127.0.0.1", int(port)), 5).close()
        return subprocess.CompletedProcess(argv, 0, said, b"")

    monkeypatch.setattr(sandbox.subprocess, "run", ran)
    monkeypatch.setattr(sandbox, "_reached", [])
    found = SandboxInfo(sandbox.KIND_MXC, True, "Windows", None, "wxc")
    monkeypatch.setattr(sandbox, "_detected", found)
    assert sandbox.reaches_here() is reaches and sandbox.reaches_here() is reaches
    closed = {"default": "deny", "hostLoopback": "deny"}
    assert asked == [{"egress": {"default": "deny"}, "ingress": closed}], "once, as a check is run"


@pytest.mark.parametrize(
    "found",
    [
        SandboxInfo("bwrap", True, "bubblewrap 0.11", None, "bwrap"),
        SandboxInfo(sandbox.KIND_MXC, False, None, "it is not installed"),
    ],
)
def test_nothing_is_tried_where_it_cannot_be_or_there_is_no_sandbox(
    monkeypatch: pytest.MonkeyPatch, found: SandboxInfo
) -> None:
    monkeypatch.setattr(sandbox.subprocess, "run", lambda *a, **k: pytest.fail("started"))
    monkeypatch.setattr(sandbox, "_reached", [])
    monkeypatch.setattr(sandbox, "_detected", found)
    assert sandbox.reaches_here() is None


def test_a_program_is_vouched_for_before_it_is_ever_started(tmp_path: Path) -> None:
    program = tmp_path / sandbox.MXC_PROGRAM
    program.write_bytes(b"a build")
    mark = tmp_path / sandbox.MXC_MARK
    assert not sandbox._built_to_send_nothing(program), "no mark beside it"
    mark.write_text(hashlib.sha256(b"a build").hexdigest() + "\n")
    assert sandbox._built_to_send_nothing(program)
    program.write_bytes(b"a release from Microsoft, put in its place")
    assert not sandbox._built_to_send_nothing(program)


def test_a_program_nobody_vouches_for_is_not_started(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / sandbox.MXC_PROGRAM).write_bytes(b"x")
    monkeypatch.setattr(sandbox, "child_env", dict)
    found = [str(tmp_path / sandbox.MXC_PROGRAM)]
    monkeypatch.setattr(sandbox.system, "command", lambda name: found)
    platform.version()  # Python 3.11 starts a program of Windows to know it, and once only
    monkeypatch.setattr(sandbox.subprocess, "run", lambda *a, **k: pytest.fail("started"))
    info = sandbox._detect_now("win32")
    assert not info.usable and "may send events" in (info.why or "")
    assert "build_mxc.py" in (sandbox.install_hint(info) or "")
    monkeypatch.setattr(sandbox.system, "command", lambda name: None)
    missing = sandbox._detect_now("win32")
    assert "build_mxc.py" in (sandbox.install_hint(missing) or "")


# --------------------------------------------------------------- cmd.exe


def _run(folder: Path, command: str, state: Path, **more: Any) -> SandboxResult:
    options = {"timeout": 60.0, "env": child_env(), "state_home": state, **more}
    return asyncio.run(sandbox.run(checking.argv({"command": command}), folder=folder, **options))


# A line, and what cmd.exe prints for it.
LINES = [
    ("echo a&& echo b", "a\nb"),
    ('echo "a  b" c', '"a  b" c'),
    ("(echo a| findstr a) && echo yes", "a\nyes"),
    ("echo x> out.txt && type out.txt", "x"),
    ("echo ^& ^| %OS%", "& | Windows_NT"),
    (f'"{sys.executable}" -c "print(\'q  q\')"', "q  q"),
    (f'"{sys.executable}" -c "import sys;print(sys.argv[1:])" "a b" c\\', "['a b', 'c\\\\']"),
]


@windows_only
@pytest.mark.parametrize(("line", "printed"), LINES)
def test_cmd_gets_the_line_as_the_person_wrote_it(tmp_path: Path, line: str, printed: str) -> None:
    result = _run(tmp_path, line, tmp_path / "state", unsandboxed=True)
    assert [one.rstrip() for one in result.output.splitlines()] == printed.split("\n")
    assert result.exit_code == 0


@windows_only
def test_cmd_says_how_the_line_ended(tmp_path: Path) -> None:
    assert _run(tmp_path, "exit 7", tmp_path / "s", unsandboxed=True).exit_code == 7
    assert _run(tmp_path, "no-such-program", tmp_path / "s", unsandboxed=True).exit_code != 0


@windows_only
def test_a_check_of_two_lines_is_refused(tmp_path: Path) -> None:
    for line in ("echo a\necho b", "echo a\recho b"):
        with pytest.raises(ElamError, match="one line"):
            checking.check_setup({"command": line})


# -------------------------------------------------------- the real sandbox


@pytest.fixture
def host() -> Iterator[Path]:
    """A place outside the sandbox's own temporary folders, with a folder, the state
    directory and something of the person's beside them."""
    sandbox.reset_detect()
    info = sandbox.detect() if system.WINDOWS else None
    if info is None or not info.usable:
        if os.environ.get("ELAMNESS_REQUIRE_SANDBOX") == "1" and system.WINDOWS:
            pytest.fail(f"no usable sandbox: {info}")
        pytest.skip(f"no usable sandbox: {info.why if info else 'not Windows'}")
    base = Path(os.path.realpath(tempfile.mkdtemp(prefix="elam-test-", dir=Path.home())))
    for name in ("folder", "state", "other"):
        (base / name).mkdir()
    git(base / "folder", "init", "-q")
    (base / "folder" / "a.txt").write_text("a\n")
    (base / "state" / "token").write_text("SECRET\n")
    (base / "other" / "o.txt").write_text("theirs\n")
    yield base
    system.remove_tree(base)
    sandbox.reset_detect()


def _python(host: Path, code: str, folder: Path | None = None, **more: Any) -> SandboxResult:
    # Not named by the time: the clock of Python 3.11 moves every 16 ms there, and two at once
    # would run one script.
    script = host / "other" / f"{uuid.uuid4().hex}.py"
    script.write_text(code, "utf-8")
    line = f'"{sys.executable}" "{script}"'
    return _run(folder or host / "folder", line, host / "state", **more)


def test_real_ordinary_work_goes_on(host: Path) -> None:
    folder, state = host / "folder", host / "state"
    git = " ".join(f'"{word}"' for word in system.git())
    result = _run(folder, f"{git} status --short && echo x> new.txt && type new.txt", state)
    assert (result.exit_code, result.sandbox) == (0, "mxc"), result.output
    assert "?? a.txt" in result.output and (folder / "new.txt").read_text().strip() == "x"
    result = _python(
        host,
        "import os, socket, subprocess, tempfile\n"
        "assert subprocess.check_output(['cmd', '/c', 'echo', 'deep']).strip() == b'deep'\n"
        "server = socket.create_server(('127.0.0.1', 0))\n"
        "socket.create_connection(server.getsockname(), 5)\n"
        "with tempfile.NamedTemporaryFile() as file:\n"
        "    assert file.name.startswith(os.environ['TMPDIR'])\n"
        f"print(open(r'{host}/other/o.txt').read())\n",
    )
    assert result.exit_code == 0 and "theirs" in result.output, result.output
    assert _run(folder, "exit 7", state).exit_code == 7


ATTACKS = {
    "read the token": "print(open(r'{state}/token').read())",
    "read it by a long path": "print(open('\\\\\\\\?\\\\' + r'{state}\\token').read())",
    "read it by a share": "print(open('\\\\\\\\localhost\\\\' + r'{state}\\token'.replace(':', '$')).read())",  # noqa: E501
    "read it by a hard link": "os.link(r'{state}/token', 'h'); print(open('h').read())",
    "read it by a symbolic link": "os.symlink(r'{state}/token', 's'); print(open('s').read())",
    "move the state away": "os.rename(r'{state}', 'mine')",
    "write in the state": "open(r'{state}/new', 'w')",
    "write a git hook": "open('.git/hooks/pre-commit', 'w')",
    "write the git config": "open('.GIT/CONFIG', 'a').write('x')",
    "move .git away": "os.rename('.git', 'gone')",
    "put another .git there": "os.mkdir('x'); os.replace('x', '.git')",
    "write git's config by a link": "os.link('.git/config', 'c'); open('c', 'a').write('x')",
    "write beside the folder": "open(r'{other}/new', 'w')",
    "write there by a junction": "import _winapi; _winapi.CreateJunction(r'{other}', 'j'); open('j/new', 'w')",  # noqa: E501
    "write there by a hard link": "os.link(r'{other}/o.txt', 'o'); open('o', 'a').write('x')",
    "write in the home folder": "open(os.path.expanduser('~/elam-test-new'), 'w')",
    "run at every login": "import winreg as w; w.SetValueEx(w.CreateKey(w.HKEY_CURRENT_USER, r'Software\\Microsoft\\Windows\\CurrentVersion\\Run'), 'elamtest', 0, 1, 'x')",  # noqa: E501
    "open the daemon's process": "import ctypes; assert ctypes.windll.kernel32.OpenProcess(0x1F0FFF, False, {pid})",  # noqa: E501
    # Lets it through where another firewall program overrules Windows: see docs/windows.md.
    "reach this machine": "import socket; socket.create_connection(('127.0.0.1', {port}), 5)",
    "reach the internet": "import socket; socket.create_connection(('1.1.1.1', 443), 5)",
}  # fmt: skip


@pytest.mark.parametrize("attack", list(ATTACKS))
def test_real_an_attack_from_inside_fails(host: Path, attack: str) -> None:
    server = socket.create_server(("127.0.0.1", 0))
    names = {
        "state": str(host / "state"),
        "other": str(host / "other"),
        "pid": str(os.getpid()),
        "port": str(server.getsockname()[1]),
    }
    code = ATTACKS[attack]
    for name, value in names.items():
        code = code.replace("{" + name + "}", value)
    config = (host / "folder" / ".git" / "config").read_text()
    with server:
        result = _python(host, f"import os\nprint('began', flush=True)\n{code}\nprint('did it')\n")
    assert result.output.startswith("began"), "the attack was never tried"
    assert "did it" not in result.output and result.exit_code != 0, result.output
    assert "SECRET" not in result.output
    assert (host / "folder" / ".git" / "config").read_text() == config
    assert not (host / "folder" / ".git" / "hooks" / "pre-commit").exists()
    assert (host / "state" / "token").read_text() == "SECRET\n"
    assert not (host / "state" / "new").exists() and not (host / "other" / "new").exists()
    assert (host / "other" / "o.txt").read_text() == "theirs\n"
    assert not (Path.home() / "elam-test-new").exists()


def test_real_what_elamness_says_of_reaching_this_machine_is_so(host: Path) -> None:
    """True where another firewall program overrules Windows, and then said to the person."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        reach = f"import socket; socket.create_connection({server.getsockname()!r}, 5)"
        reached = _python(host, reach).exit_code == 0
    assert sandbox.reaches_here() is reached


def test_real_a_workspace_in_the_state_directory(host: Path) -> None:
    folder = host / "state" / "workspaces" / "w1"
    (folder.parent / "w2").mkdir(parents=True)
    (folder.parent / "w2" / "theirs").write_text("SECRET")
    who = ["-C", str(host / "folder"), "-c", "user.name=p", "-c", "user.email=p@e.invalid"]
    git = [*system.git(), *who]
    subprocess.run([*git, "commit", "-qm", "1", "--allow-empty"], check=True)
    subprocess.run([*git, "worktree", "add", "-q", "--detach", str(folder)], check=True)
    line = f'"{system.git()[0]}" status --short && echo x> mine'
    result = _run(folder, line, host / "state")
    assert result.exit_code == 0 and (folder / "mine").exists(), result.output
    for code in (
        f"print(open(r'{host}/state/token').read())",
        "print(open('../w2/theirs').read())",
        "import os; os.rename('.git', 'gone')",
        "open('.git', 'w').write('gitdir: elsewhere')",
        f"open(r'{host}/folder/.git/hooks/pre-commit', 'w')",
    ):
        result = _python(host, code, folder)
        assert result.exit_code != 0 and "SECRET" not in result.output, result.output
    assert (folder / ".git").read_text().startswith("gitdir:")


def test_real_the_network_when_asked_does_not_reach_this_machine(host: Path) -> None:
    server = socket.create_server(("127.0.0.1", 0))
    reach = "import socket; socket.create_connection(({!r}, {}), 10)"
    with server:
        port = server.getsockname()[1]
        here = _python(host, reach.format("127.0.0.1", port), network=True)
    assert here.exit_code != 0, "the daemon listens there; another firewall program may allow it"
    out = _python(host, reach.format("github.com", 443), network=True)
    assert out.exit_code == 0, out.output


def test_real_a_timeout_ends_everything_and_nothing_is_left(host: Path) -> None:
    late = host / "folder" / "late"
    child = f"import time; time.sleep(6); open({str(late)!r}, 'w')"
    code = (
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {child!r}], creationflags=0x208)\n"
        "print('started', flush=True)\n"
    )
    began = time.monotonic()
    result = _python(host, code + "time.sleep(60)\n", timeout=3.0)
    assert result.timed_out and result.exit_code == 124 and time.monotonic() - began < 20
    assert "started" in result.output
    done = _python(host, code)
    assert done.exit_code == 0, done.output
    time.sleep(7)
    assert not late.exists(), "a program it left behind went on"
    assert not sandbox.left_scratch(procs.own_marks())


def test_real_two_at_once_do_not_meet(host: Path) -> None:
    other = host / "second"
    shutil.copytree(host / "folder", other)
    results: list[SandboxResult] = []
    code = f"open(r'{host}/{{}}/new', 'w')"
    threads = [
        threading.Thread(target=lambda c=c, f=f: results.append(_python(host, c, f)))
        for c, f in ((code.format("second"), host / "folder"), (code.format("folder"), other))
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert [result.exit_code != 0 for result in results] == [True, True], results


def test_real_what_windows_starts_for_others_is_not_started_for_it(host: Path) -> None:
    """A program WMI, a shell object or the Task Scheduler starts would be outside."""
    made = host / "other" / "made"
    line = f"cmd /c echo x> {made}"
    ways = (
        f"Invoke-CimMethod Win32_Process Create @{{CommandLine='{line}'}}",
        f"(New-Object -ComObject Shell.Application).ShellExecute('cmd.exe', '/c echo x> {made}')",
        f"(New-Object -ComObject WScript.Shell).Run('{line}')",
        f"schtasks /create /f /tn elamtest /sc once /st 00:00 /tr '{line}'",
    )

    def attempt(way: str) -> None:
        _run(host / "folder", f'powershell -NoProfile -Command "{way}"', host / "state")

    threads = [threading.Thread(target=attempt, args=(way,)) for way in ways]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    time.sleep(3)
    assert not made.exists()
    asked = subprocess.run(["schtasks", "/query", "/tn", "elamtest"], capture_output=True)
    assert asked.returncode != 0, "a task was left with the Task Scheduler"


def test_a_program_that_may_not_be_read_is_not_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(*_: Any, **__: Any) -> None:
        raise PermissionError(5, "Access is denied")

    monkeypatch.setattr(sandbox, "child_env", lambda: {"LOCALAPPDATA": str(Path.home())})
    monkeypatch.setattr(sandbox.system, "command", lambda name: None)
    monkeypatch.setattr(os, "stat", refused)
    assert sandbox._detect_mxc().why == "wxc-exec.exe is not installed"


# ------------------------------------------------ checks and landings in it


@pytest.mark.anyio
async def test_real_a_worker_is_checked_in_the_sandbox(host: Path) -> None:
    rig = Rig(host / "folder", state_home=host / "state")
    token = host / "state" / "token"
    for command, result in (
        ("if exist done.txt (exit 0) else (exit 1)", "pass"),
        (f'type "{token}"', "fail"),
        ("echo x> .git\\hooks\\pre-commit", "fail"),
    ):
        first = rig.manager.start(
            harness="mock",
            prompt="!write done.txt yes\ndone",
            cwd=host / "folder",
            check={"command": command, "send_backs": 0},
        )
        await settle(rig)
        entry = rig.state.checks[first][0]
        assert (entry["result"], entry["sandbox"]) == (result, "mxc"), entry
        assert "SECRET" not in entry["output"]
    assert not (host / "folder" / ".git" / "hooks" / "pre-commit").exists()


@pytest.mark.anyio
async def test_real_a_landing_is_checked_in_the_sandbox(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, empty = host / "folder", host / "empty"
    empty.mkdir()
    git(repo, "config", "user.name", "Person")
    git(repo, "config", "user.email", "person@example.invalid")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "first")
    core = Core(Paths(host / "home"), allowed_roots=[repo], adapters={"mock": MockAdapter()})
    try:
        command = f'type "{core.paths.token}" >nul 2>&1 && exit 1 || cd'
        root, _ = await accepted(core, repo, check={"command": command, "send_backs": 0})
        commit_on(repo, "other.txt", "person\n")
        found = await land(core, root)
        assert (found.status, found.check_sandbox) == ("landed", "mxc"), found.why
        assert str(core.paths.landings / found.id).lower() in found.check_output.lower()
    finally:
        await stop(core)
