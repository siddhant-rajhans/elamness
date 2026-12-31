"""What Elamness asks of Windows, as far as it can be checked on any system. The calls
themselves are tested in test_windows.py, which runs on Windows only."""

from __future__ import annotations

import os
import socket
import struct
from pathlib import Path
from types import SimpleNamespace

import pytest

from elamness import procs, rules
from elamness.agents.env import child_env, granted_env
from elamness.errors import ElamError
from elamness.system import windows

HERE = ("127.0.0.1", 7421)
THERE = ("127.0.0.1", 50000)


def _row(state: int, own: tuple[str, int], other: tuple[str, int], pid: int) -> bytes:
    def end(address: tuple[str, int]) -> bytes:
        return socket.inet_aton(address[0]) + struct.pack(">H", address[1]) + b"\xff\xff"

    return struct.pack("<I", state) + end(own) + end(other) + struct.pack("<I", pid)


def test_the_connection_table_is_read_as_windows_lays_it_out() -> None:
    raw = struct.pack("<I", 2) + _row(5, THERE, HERE, 62) + _row(8, HERE, THERE, 50)
    assert windows.read_connections(raw + b"\0" * 40) == [
        (62, THERE, HERE, True),
        (50, HERE, THERE, False),
    ]


def test_a_client_that_came_through_an_ipv6_socket_is_seen_too() -> None:
    def end(address: tuple[str, int]) -> bytes:
        inside = b"\0" * 10 + b"\xff\xff" + socket.inet_aton(address[0])
        return inside + bytes(4) + struct.pack(">H", address[1]) + b"\0\0"

    raw = struct.pack("<I", 1) + end(THERE) + end(HERE) + struct.pack("<II", 5, 62)
    assert windows.read_connections(raw, windows.AF_INET6) == [(62, THERE, HERE, True)]


def test_the_program_behind_a_request_is_found_in_a_list_of_connections() -> None:
    me = os.getpid()
    listening = (me, HERE, ("0.0.0.0", 0), False)
    ours = (me, HERE, THERE, True)
    assert procs._holders([listening, ours, (62, THERE, HERE, True)], THERE, HERE) == {62}
    # Another account's program may not be listed: our end is open, so it has not left.
    assert procs._holders([listening, ours], THERE, HERE) is None
    # Closed on our side as well: whoever asked has gone. Pid 0 holds what is only waiting.
    with pytest.raises(procs.AskerGone):
        procs._holders([listening, (0, THERE, HERE, False)], THERE, HERE)
    assert procs._holders([], THERE, HERE) is None and procs._holders(None, THERE, HERE) is None


def test_a_file_that_is_only_in_the_cloud_is_known_by_its_marks() -> None:
    def on_windows(attributes: int) -> bool:
        return windows.only_in_cloud(SimpleNamespace(st_file_attributes=attributes))

    # Offline, recalled when opened, recalled when its content is read; then an archived file.
    assert [on_windows(one) for one in (0x1000, 0x40000, 0x400000)] == [True] * 3
    assert not on_windows(0x20)


def test_a_mac_says_so_with_another_mark_and_linux_has_none() -> None:
    pytest.importorskip("fcntl")
    from elamness.system import posix

    assert posix.only_in_cloud(SimpleNamespace(st_flags=0x40000000))
    assert not posix.only_in_cloud(SimpleNamespace(st_flags=0x20))
    assert not posix.only_in_cloud(SimpleNamespace())


def test_a_file_that_a_scanner_has_open_is_replaced_a_moment_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fresh, path = tmp_path / "fresh", tmp_path / "daemon.json"
    fresh.write_text("new")
    path.write_text("old")
    replace, waited = os.replace, []
    monkeypatch.setattr(windows.time, "sleep", waited.append)

    def busy(tries: float) -> None:
        def refuse(source: Path, target: Path) -> None:
            if len(waited) < tries:
                raise PermissionError(13, "Access is denied", str(target))
            replace(source, target)

        monkeypatch.setattr(os, "replace", refuse)

    busy(float("inf"))
    with pytest.raises(PermissionError):
        windows.replace(fresh, path)
    assert 1.5 < sum(waited) < 2.5
    assert path.read_text() == "old"

    waited.clear()
    busy(2)
    windows.replace(fresh, path)
    assert len(waited) == 2
    assert path.read_text() == "new"


def test_a_file_of_another_account_is_not_ones_own() -> None:
    pytest.importorskip("fcntl")
    from elamness.system import posix

    assert posix.owns(SimpleNamespace(st_uid=os.getuid()))
    assert not posix.owns(SimpleNamespace(st_uid=os.getuid() + 1))


ME = "S-1-5-21-1004336348-1177238915-682003330-1001"
SYSTEM_AND_ADMINISTRATORS = "(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"


@pytest.mark.parametrize(
    ("made", "fuller"),
    [
        # The state directory, as 0.1.1 made it.
        (
            f"D:P{SYSTEM_AND_ADMINISTRATORS}(A;OICI;FA;;;{ME})",
            f"D:P(A;;LO;;;BU){SYSTEM_AND_ADMINISTRATORS}(A;OICI;FA;;;{ME})",
        ),
        # A folder in it, as Python's own mkdir makes one: for its owner (OW), whoever that is.
        (
            f"D:P{SYSTEM_AND_ADMINISTRATORS}(A;OICI;FA;;;OW)",
            f"D:P(A;;LO;;;BU)(A;OICI;FA;;;{ME}){SYSTEM_AND_ADMINISTRATORS}(A;OICI;FA;;;OW)",
        ),
        # The same made by an older Python, with everything taken over from the folder above.
        (
            f"D:AI(A;OICIID;FA;;;SY)(A;OICIID;FA;;;{ME})",
            f"D:ARAI(A;;LO;;;BU)(A;OICIID;FA;;;SY)(A;OICIID;FA;;;{ME})",
        ),
    ],
)
def test_a_folder_an_earlier_version_made_gets_the_entries_it_lacks(made: str, fuller: str) -> None:
    needed = f"D:(A;;LO;;;BU)(A;OICI;FA;;;{ME})"
    assert windows.with_entries(made, needed) == fuller
    assert windows.with_entries(fuller, needed) == fuller, "and gets them once"


@pytest.mark.parametrize(
    "rules",
    [
        "D:P",  # nobody may do anything
        "D:NO_ACCESS_CONTROL",  # anybody may do anything
        f"D:(D;;FR;;;BU){SYSTEM_AND_ADMINISTRATORS}",  # someone is refused something
    ],
)
def test_access_rules_that_somebody_wrote_are_left_as_they_are(rules: str) -> None:
    assert windows.with_entries(rules, f"D:(A;;LO;;;BU)(A;OICI;FA;;;{ME})") == rules


def _process(
    pid: int, parent: int, created: int, cpu: tuple[int, int] = (0, 0), held: int = 0
) -> bytearray:
    """One program in Windows' own table (64-bit), written by the places of its fields, with
    its name and its threads after it."""
    entry = bytearray(256 + 80)
    struct.pack_into("<II", entry, 0, len(entry), 1)
    struct.pack_into("<QQQ", entry, 32, created, *cpu)
    struct.pack_into("<QQ", entry, 80, pid, parent)
    struct.pack_into("<Q", entry, 144, held)
    return entry


def test_the_process_table_as_windows_writes_it() -> None:
    last = _process(70, 60, 950, (12_500_000, 2_500_000), 4096)
    struct.pack_into("<I", last, 0, 0)  # no next one; what follows is what was there before
    raw = bytes(_process(0, 0, 0) + _process(60, 4, 900) + last + b"\xff" * 400)
    assert windows.read_processes(raw) == {
        0: (0, 0, 0.0, 0),
        60: (4, 900, 0.0, 0),
        70: (60, 950, 1.5, 4096),
    }


def test_a_reused_parent_pid_is_not_a_parent() -> None:
    # 70 says 60 started it, but the program that has pid 60 now started after it.
    found = {60: (4, 900, 0.0, 0), 70: (60, 500, 0.0, 0), 80: (60, 950, 0.0, 0)}
    kept = windows.real_parents(found)
    assert kept[70][0] == 0 and kept[80][0] == 60 and kept[60][0] == 0


def _touch(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_an_npm_program_is_started_without_its_cmd_file(tmp_path: Path) -> None:
    folder = tmp_path / "npm"
    script = _touch(folder / "node_modules" / "@openai" / "codex" / "bin" / "codex.js")
    _touch(
        folder / "codex.cmd",
        '@ECHO off\r\nSET dp0=%~dp0\r\n"%_prog%"  '
        '"%dp0%\\node_modules\\@openai\\codex\\bin\\codex.js" %*\r\n',
    )
    folders = [str(folder)]
    assert windows.find("codex", folders) is None, "node is not installed"
    node = _touch(tmp_path / "node" / "node.exe")
    folders.append(str(node.parent))
    assert windows.find("codex", folders) == [str(node), str(script)]
    program = _touch(folder / "node_modules" / "claude" / "claude.exe")
    _touch(folder / "claude.cmd", '"%dp0%\\node_modules\\claude\\claude.exe"   %*\r\n')
    assert windows.find("claude", folders) == [str(program)]
    # A .cmd that is not npm's is never run: cmd.exe would read its arguments as syntax.
    _touch(folder / "other.cmd", "@echo %*\r\n")
    assert windows.find("other", folders) is None


def test_a_program_in_the_current_folder_is_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _touch(tmp_path / "git.exe")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", os.pathsep.join([".", "", str(tmp_path), "bin"]))
    assert windows.command("git") is None
    assert windows.git()[0].endswith("git-was-not-found.exe"), "never a bare name"


def test_a_windows_path_is_written_the_way_a_rule_needs_it() -> None:
    assert windows.rule_path(r"C:\Users\al\x.py") == "/c/Users/al/x.py"
    assert windows.rule_path(r"src\x.py") == "src/x.py"
    share = r"\\host\share\x.py"
    assert windows.rule_path(share) == share


def test_saved_rules_keep_their_folder_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rules.system, "rule_path", windows.rule_path)
    stored = rules.stored_form("Edit(//c/work/app/src/**)", r"C:\work\app")
    assert stored == "Edit({folder}/src/**)"
    assert rules.expand(stored, r"D:\copy") == "Edit(//d/copy/src/**)"
    with pytest.raises(ElamError):
        rules.expand(stored, r"\\host\share")


def test_a_call_that_names_a_file_on_windows_is_seen_however_it_is_written() -> None:
    token = r"C:\Users\al\elamness\token"
    for said in (
        r'{"file_path": "C:\\Users\\al\\elamness\\token"}',
        '{"file_path": "c:/users/AL/elamness/token"}',
        "Read(//c/Users/al/elamness/token)",
        "cat /c/Users/al/elamness/token",
    ):
        assert windows.names(said, token), said
    assert not windows.names('{"file_path": "C:/Users/al/work/token"}', token)


@pytest.mark.parametrize("path", ["/x", "\\x", "C:/x", "C:x", "notes.txt:hidden"])
def test_a_path_that_would_leave_its_folder_on_windows_is_absolute(path: str) -> None:
    assert windows.absolute(path)
    assert not windows.absolute("tests/unit")


def test_an_agent_on_windows_gets_what_a_program_needs_and_no_more() -> None:
    source = {
        "Path": r"C:\bin",
        "SystemRoot": r"C:\Windows",
        "http_proxy": "http://p",
        "ANTHROPIC_API_KEY": "k",
        "SECRET": "s",
    }
    env = child_env(source=source, windows=True)
    assert env["PATH"] == r"C:\bin" and env["SYSTEMROOT"] == r"C:\Windows"
    assert env["HTTP_PROXY"] == "http://p" and "http_proxy" not in env
    assert not {"ANTHROPIC_API_KEY", "SECRET"} & set(env)
    assert "SYSTEMROOT" not in child_env(source={"SYSTEMROOT": "x"}, windows=False)


@pytest.mark.parametrize("name", ["anthropic_api_key", "Claude_Config", "node_options"])
def test_a_refused_variable_is_refused_in_any_case_on_windows(name: str) -> None:
    with pytest.raises(ElamError, match="never passed"):
        granted_env([name], {name.upper(): "x"}, windows=True)
