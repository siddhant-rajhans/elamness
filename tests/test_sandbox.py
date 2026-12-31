"""The sandbox for commands Elamness runs itself.

Three kinds of test:

- Pure ones check the bubblewrap command line and the macOS profile on any machine.
  `_visible` reads a bubblewrap command line the way bubblewrap applies it (a later
  mount covers an earlier one), so the mount order is tested by what it shows.
- The unsandboxed path runs anywhere and checks the running itself: output, the cap,
  exit codes, timeouts, the scratch directory.
- Behaviour tests start the real sandbox. They are skipped when this machine has
  none, and fail instead when ELAMNESS_REQUIRE_SANDBOX=1 is set, as it is in CI.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import http.server
import io
import json
import os
import re
import shutil
import socket
import stat
import sys
import tarfile
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from helpers import kill, process_gone

from elamness import procs, sandbox, system
from elamness.agents import claude_cli
from elamness.agents.env import child_env
from elamness.errors import ElamError
from elamness.protected import PROTECTED_DIRS, PROTECTED_FILES, PROTECTED_NAMES
from elamness.sandbox import SandboxInfo, SandboxSpec

LINUX = sys.platform.startswith("linux")
MACOS = sys.platform == "darwin"
SECRET = "token-that-must-stay-hidden"
LISTED = "only-in-the-state-directory"


@pytest.fixture(autouse=True)
def fresh_detection() -> Iterator[None]:
    sandbox.reset_detect()
    yield
    sandbox.reset_detect()


def _dirs(*paths: Path) -> None:
    for path in paths:
        path.mkdir(parents=True, exist_ok=True)


def _spec(tmp_path: Path, layout: str, network: bool = False) -> SandboxSpec:
    """A spec for one of the three layouts, with every directory made."""
    scratch = tmp_path / "scratch"
    if layout == "apart":
        folder, state = tmp_path / "work" / "proj", tmp_path / "state"
    elif layout == "folder_in_state":
        state = tmp_path / "state"
        folder = state / "workspaces" / "w1"
    elif layout == "state_in_folder":
        folder = tmp_path / "proj"
        state = folder / "elam-state"
    else:
        raise AssertionError(layout)
    _dirs(scratch, folder, state)
    return SandboxSpec(folder, scratch, state, network)


LAYOUTS = ("apart", "folder_in_state", "state_in_folder")


def _mounts(argv: list[str]) -> list[tuple[str, str | None, str]]:
    """The filesystem steps of a bubblewrap command line, in order: (kind, source, dest)."""
    steps: list[tuple[str, str | None, str]] = []
    index = 1
    while index < len(argv):
        word = argv[index]
        if word == "--":
            break
        if word in ("--bind", "--ro-bind"):
            steps.append((word[2:], argv[index + 1], argv[index + 2]))
            index += 3
        elif word in ("--tmpfs", "--dev", "--proc"):
            steps.append((word[2:], None, argv[index + 1]))
            index += 2
        elif word == "--chdir":
            index += 2
        else:
            index += 1
    return steps


def _visible(argv: list[str], path: Path | str) -> tuple[str, str | None]:
    """What a path shows inside the sandbox: the kind of the mount it is under, and the
    host path it reads from (None for an empty tmpfs)."""
    target = Path(path)
    found: tuple[str, str | None] = ("none", None)
    for kind, source, dest in _mounts(argv):
        mount = Path(dest)
        if target == mount or mount in target.parents:
            if source is None:
                found = (kind, None)
            else:
                found = (kind, str(Path(source) / target.relative_to(mount)))
    return found


# ----------------------------------------------------------- the bubblewrap line


@pytest.mark.parametrize("layout", LAYOUTS)
def test_every_layout_hides_the_state_directory(tmp_path: Path, layout: str) -> None:
    spec = _spec(tmp_path, layout)
    argv = sandbox.bwrap_argv(spec, ["true"], present=frozenset(), run_files=[])
    assert _visible(argv, spec.state_home / "token") == ("tmpfs", None)
    assert _visible(argv, spec.state_home / "events.sqlite3") == ("tmpfs", None)
    kind, source = _visible(argv, spec.folder / "src" / "a.py")
    assert (kind, source) == ("bind", str(spec.folder / "src" / "a.py")), "the folder is writable"
    assert argv[argv.index("--chdir") + 1] == str(spec.folder)


def test_a_workspace_inside_the_state_directory_hides_its_neighbours(tmp_path: Path) -> None:
    spec = _spec(tmp_path, "folder_in_state")
    other = spec.state_home / "workspaces" / "w2"
    other.mkdir()
    argv = sandbox.bwrap_argv(spec, ["true"], present=frozenset(), run_files=[])
    assert _visible(argv, other / "file") == ("tmpfs", None)
    assert argv.index(str(spec.state_home)) < argv.index(str(spec.folder))


def test_a_state_directory_inside_the_folder_is_mounted_after_the_folder(tmp_path: Path) -> None:
    spec = _spec(tmp_path, "state_in_folder")
    argv = sandbox.bwrap_argv(spec, ["true"], present=frozenset(), run_files=[])
    assert argv.index("--tmpfs", argv.index(str(spec.folder))) > argv.index(str(spec.folder))


def test_a_state_directory_inside_a_protected_one_stays_hidden(tmp_path: Path) -> None:
    folder = tmp_path / "proj"
    state = folder / ".claude" / "state"
    scratch = tmp_path / "scratch"
    _dirs(state, scratch)
    spec = SandboxSpec(folder, scratch, state)
    argv = sandbox.bwrap_argv(spec, ["true"], run_files=[])
    assert _visible(argv, state / "token") == ("tmpfs", None)
    assert _visible(argv, folder / ".claude" / "settings.json")[0] == "ro-bind"


def test_protected_paths_that_exist_are_read_only(tmp_path: Path) -> None:
    spec = _spec(tmp_path, "apart")
    (spec.folder / ".git" / "hooks").mkdir(parents=True)
    (spec.folder / ".envrc").write_text("")
    argv = sandbox.bwrap_argv(spec, ["true"], run_files=[])
    assert _visible(argv, spec.folder / ".git" / "config")[0] == "ro-bind"
    assert _visible(argv, spec.folder / ".git" / "hooks" / "pre-commit")[0] == "ro-bind"
    assert _visible(argv, spec.folder / ".envrc")[0] == "ro-bind"
    assert _visible(argv, spec.folder / "README.md")[0] == "bind"


def test_a_worktree_git_file_is_read_only(tmp_path: Path) -> None:
    spec = _spec(tmp_path, "apart")
    (spec.folder / ".git").write_text("gitdir: /somewhere/else\n")
    argv = sandbox.bwrap_argv(spec, ["true"], run_files=[])
    assert ["--ro-bind", str(spec.folder / ".git"), str(spec.folder / ".git")] == argv[
        argv.index(str(spec.folder / ".git")) - 1 : argv.index(str(spec.folder / ".git")) + 2
    ]


def test_missing_protected_paths_get_no_mount(tmp_path: Path) -> None:
    spec = _spec(tmp_path, "apart")
    argv = sandbox.bwrap_argv(spec, ["true"], run_files=[])
    assert "--ro-bind" not in argv[argv.index("/") + 2 :]
    assert all(str(spec.folder / name) not in argv for name in PROTECTED_NAMES)


def test_the_rest_of_the_system_is_read_only_and_run_is_hidden(tmp_path: Path) -> None:
    spec = _spec(tmp_path, "apart")
    argv = sandbox.bwrap_argv(spec, ["true"], present=frozenset(), run_files=[])
    assert argv[:2] == ["bwrap", "--unshare-all"]
    assert _visible(argv, "/usr/bin/env") == ("ro-bind", "/usr/bin/env")
    assert _visible(argv, "/run/user/1000/bus") == ("tmpfs", None)
    assert _visible(argv, "/tmp/other") == ("bind", str(spec.scratch / "other"))
    for flag in ("--die-with-parent", "--new-session", "--unshare-all"):
        assert flag in argv
    assert argv[-2:] == ["--", "true"]


def test_no_network_unless_asked(tmp_path: Path) -> None:
    spec = _spec(tmp_path, "apart")
    off = sandbox.bwrap_argv(spec, ["true"], present=frozenset(), run_files=["/run/r.conf"])
    assert "--share-net" not in off and "/run/r.conf" not in off
    on = sandbox.bwrap_argv(
        _spec(tmp_path, "apart", network=True), ["true"], present=frozenset(), run_files=[]
    )
    assert on.index("--share-net") > on.index("--unshare-all")


def test_with_the_network_name_resolution_under_run_is_bound_back(tmp_path: Path) -> None:
    spec = _spec(tmp_path, "apart", network=True)
    conf = "/run/systemd/resolve/stub-resolv.conf"
    argv = sandbox.bwrap_argv(spec, ["true"], present=frozenset(), run_files=[conf])
    assert _visible(argv, conf) == ("ro-bind", conf)
    assert _visible(argv, "/run/systemd/resolve/io.systemd.Resolve") == ("tmpfs", None)


def test_which_resolver_files_are_bound(tmp_path: Path) -> None:
    plain = tmp_path / "resolv.conf"
    plain.write_text("nameserver 192.0.2.1\n")
    assert sandbox.run_files_for_resolving(str(plain)) == []


def test_the_command_is_passed_as_words_after_a_separator(tmp_path: Path) -> None:
    spec = _spec(tmp_path, "apart")
    command = ["sh", "-c", "echo $HOME; rm -rf /", "--chdir", "/"]
    argv = sandbox.bwrap_argv(spec, command, present=frozenset(), run_files=[])
    assert argv[-len(command) - 1 :] == ["--", *command]
    with pytest.raises(ElamError, match="no command"):
        sandbox.bwrap_argv(spec, [], present=frozenset(), run_files=[])


def test_spaces_and_parentheses_in_paths_work(tmp_path: Path) -> None:
    folder = tmp_path / "my project (copy)"
    state = tmp_path / "state dir"
    scratch = tmp_path / "scratch"
    _dirs(folder, state, scratch)
    spec = SandboxSpec(folder, scratch, state)
    argv = sandbox.bwrap_argv(spec, ["true"], present=frozenset(), run_files=[])
    assert _visible(argv, folder / "x")[0] == "bind"
    assert _visible(argv, state / "token") == ("tmpfs", None)
    profile = sandbox.seatbelt_profile(spec)
    assert f'(subpath "{folder}")' in profile
    assert r"/my project \(copy\)/" in profile, "escaped in the regular expression"


@pytest.mark.parametrize("bad", ['a"b', "a\\b", "a\nb", "a\rb", "a\x1bb", "a\x00b", "a b"])
def test_paths_that_could_break_a_profile_are_refused(tmp_path: Path, bad: str) -> None:
    good = _spec(tmp_path, "apart")
    for spec in (
        SandboxSpec(Path(str(good.folder) + bad), good.scratch, good.state_home),
        SandboxSpec(good.folder, good.scratch, Path(str(good.state_home) + bad)),
        SandboxSpec(good.folder, Path(str(good.scratch) + bad), good.state_home),
    ):
        with pytest.raises(ElamError, match="refusing a path"):
            sandbox.seatbelt_profile(spec)
        with pytest.raises(ElamError, match="refusing a path"):
            sandbox.bwrap_argv(spec, ["true"], present=frozenset(), run_files=[])


def test_the_state_directory_itself_and_the_root_are_refused(tmp_path: Path) -> None:
    spec = _spec(tmp_path, "apart")
    with pytest.raises(ElamError, match="state directory"):
        sandbox.seatbelt_profile(SandboxSpec(spec.state_home, spec.scratch, spec.state_home))
    with pytest.raises(ElamError, match="/"):
        sandbox.bwrap_argv(SandboxSpec(Path("/"), spec.scratch, spec.state_home), ["true"])


def test_paths_are_resolved_before_they_are_compared(tmp_path: Path) -> None:
    spec = _spec(tmp_path, "folder_in_state")
    link = tmp_path / "link-to-state"
    link.symlink_to(spec.state_home)
    linked = SandboxSpec(spec.folder, spec.scratch, link)
    argv = sandbox.bwrap_argv(linked, ["true"], present=frozenset(), run_files=[])
    assert _visible(argv, spec.state_home / "token") == ("tmpfs", None)
    assert argv.index(str(spec.state_home)) < argv.index(str(spec.folder))


# ----------------------------------------------------------------- the macOS profile


def _balanced(profile: str) -> bool:
    depth = 0
    for line in profile.splitlines():
        if line.startswith(";"):
            continue
        text = re.sub(r'#"[^"]*"|"[^"]*"', "", line)
        for char in text:
            depth += {"(": 1, ")": -1}.get(char, 0)
            if depth < 0:
                return False
    return depth == 0


@pytest.mark.parametrize("layout", LAYOUTS)
def test_the_profile_denies_by_default_and_hides_the_state_directory(
    tmp_path: Path, layout: str
) -> None:
    spec = _spec(tmp_path, layout)
    profile = sandbox.seatbelt_profile(spec)
    assert _balanced(profile)
    assert profile.startswith("(version 1)\n(deny default)\n")
    assert "(allow default)" not in profile
    state = os.path.realpath(spec.state_home)
    assert (
        f'(allow file-read* (require-all (subpath "/") (require-not (literal "{state}"))'
        f' (require-not (subpath "{state}"))))'
    ) in profile
    assert f'(allow file-write* (subpath "{os.path.realpath(spec.scratch)}"))' in profile


def test_the_profile_lets_a_workspace_inside_the_state_directory_be_read(tmp_path: Path) -> None:
    spec = _spec(tmp_path, "folder_in_state")
    profile = sandbox.seatbelt_profile(spec)
    assert f'(allow file-read* (subpath "{spec.folder}"))' in profile
    assert f'(literal "{spec.state_home}")' in profile.split("file-read-metadata")[1]
    apart = sandbox.seatbelt_profile(_spec(tmp_path / "b", "apart"))
    assert "file-read-metadata" not in apart


def test_the_profile_keeps_writes_out_of_a_state_directory_inside_the_folder(
    tmp_path: Path,
) -> None:
    spec = _spec(tmp_path, "state_in_folder")
    write = next(
        line
        for line in sandbox.seatbelt_profile(spec).splitlines()
        if line.startswith("(allow file-write* (require-all")
    )
    assert f'(require-not (subpath "{spec.state_home}"))' in write
    assert f'(subpath "{spec.folder}")' in write


def _kept_read_only(profile: str) -> re.Pattern[str]:
    """What the rule that lets a run write its folder leaves out, as one expression."""
    [rule] = [line for line in profile.splitlines() if line.startswith("(allow file-write* (req")]
    left_out = re.findall(r'\(require-not \(regex #"([^"]*)"\)\)', rule)
    assert len(left_out) == len(PROTECTED_NAMES), "the rule must carry every protected name"
    return re.compile("|".join(left_out))


def test_the_profile_keeps_protected_names_read_only_in_any_case(tmp_path: Path) -> None:
    spec = _spec(tmp_path, "apart")
    pattern = _kept_read_only(sandbox.seatbelt_profile(spec))
    folder = str(spec.folder)
    for name in PROTECTED_NAMES:
        assert pattern.match(f"{folder}/{name}"), name  # creating it is refused too
        assert pattern.match(f"{folder}/{name}/inside"), name
    for name in (".GIT/hooks/x", ".Claude/settings.json", ".Envrc"):
        assert pattern.match(f"{folder}/{name}"), name
    for ordinary in ("src/a.py", ".gitignore", "sub/.git/config", ".github/x", "x.git"):
        assert not pattern.match(f"{folder}/{ordinary}"), ordinary
    assert not pattern.match(f"{folder}X/.git"), "a sibling with a longer name is another folder"


def test_the_profile_escapes_regex_characters_in_the_folder(tmp_path: Path) -> None:
    folder = tmp_path / "a.b (c)+[d]"
    state, scratch = tmp_path / "state", tmp_path / "scratch"
    _dirs(folder, state, scratch)
    pattern = _kept_read_only(sandbox.seatbelt_profile(SandboxSpec(folder, scratch, state)))
    assert pattern.match(f"{folder}/.git/config")
    assert not pattern.match(f"{tmp_path}/aXb (c)+[d]/.git/config")


def test_a_long_path_fits_the_profile_and_one_too_long_is_refused(tmp_path: Path) -> None:
    """What sandbox-exec cannot read would end every check as failed, whatever the work."""
    spec = _spec(tmp_path, "apart")
    deep = SandboxSpec(spec.folder / ("d" * 250) / ("é" * 125), spec.scratch, spec.state_home)
    strings = re.findall(r'"([^"]*)"', sandbox.seatbelt_profile(deep))
    assert max(len(text.encode()) for text in strings) <= sandbox.SB_STRING_LIMIT
    with pytest.raises(ElamError, match="path is too long"):
        too_deep = SandboxSpec(spec.folder / ("é" * 500), spec.scratch, spec.state_home)
        sandbox.seatbelt_profile(too_deep)


def test_the_profile_has_no_network_unless_asked(tmp_path: Path) -> None:
    off = sandbox.seatbelt_profile(_spec(tmp_path, "apart"))
    assert "network" not in off.replace("; the network", "")
    assert "(allow system-socket)" not in off
    on = sandbox.seatbelt_profile(_spec(tmp_path, "apart", network=True))
    assert "(allow network*)" in on and "(allow system-socket)" in on


def test_the_profile_keeps_the_folder_in_place(tmp_path: Path) -> None:
    spec = _spec(tmp_path, "apart")
    profile = sandbox.seatbelt_profile(spec)
    assert (
        f'(deny file-write-unlink (require-all (vnode-type DIRECTORY) (literal "{spec.folder}")))'
    ) in profile
    assert profile.rstrip().splitlines()[-1].startswith("(deny ")


def test_the_profile_limits_signals_and_services(tmp_path: Path) -> None:
    profile = sandbox.seatbelt_profile(_spec(tmp_path, "apart"))
    assert "(allow signal (target same-sandbox))" in profile
    lookups = re.findall(r'global-name "([^"]+)"', profile)
    assert lookups == [
        "com.apple.system.opendirectoryd.libinfo",
        "com.apple.PowerManagement.control",
    ]


# ----------------------------------------------------------------- protected names


def test_one_list_of_protected_names() -> None:
    assert claude_cli.PROTECTED_DIRS is PROTECTED_DIRS
    assert claude_cli.PROTECTED_FILES is PROTECTED_FILES
    assert set(PROTECTED_NAMES) == PROTECTED_DIRS | PROTECTED_FILES
    assert ".git" in PROTECTED_NAMES and ".claude" in PROTECTED_NAMES


def test_appeared_names_only_new_protected_paths(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    before = sandbox.protected_present(tmp_path)
    assert before == {".git"}
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".envrc").symlink_to(tmp_path / "nowhere")  # a dangling link counts
    (tmp_path / "ordinary").mkdir()
    assert sandbox.appeared(tmp_path, before) == [".claude", ".envrc"]


def test_a_protected_name_that_is_a_link_is_refused(tmp_path: Path) -> None:
    folder = tmp_path / "proj"
    (folder / "elsewhere").mkdir(parents=True)
    (folder / ".claude").symlink_to(folder / "elsewhere")
    assert sandbox.linked_protected(folder) == [".claude"]
    sandbox._detected = SandboxInfo("bwrap", True, "test", None, "/nonexistent/bwrap")
    with pytest.raises(ElamError, match="symbolic link"):
        _run(["true"], folder=folder, state_home=tmp_path / "state")


# ----------------------------------------------------------------- detection


def _fake_tool(tmp_path: Path, body: str) -> str:
    tool = tmp_path / "fake-bwrap"
    tool.write_text("#!/bin/sh\n" + body)
    tool.chmod(0o755)
    return str(tool)


def test_an_installed_sandbox_that_cannot_start_is_not_usable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _fake_tool(
        tmp_path,
        'if [ "$1" = --version ]; then echo "bubblewrap 0.0.1"; exit 0; fi\n'
        'echo "bwrap: setting up uid map: Permission denied" >&2\necho second >&2\nexit 1\n',
    )
    real_which = sandbox.shutil.which
    monkeypatch.setattr(
        sandbox.shutil,
        "which",
        lambda name, path=None: tool if name == "bwrap" else real_which(name, path=path),
    )
    info = sandbox._detect_now("linux")
    assert (info.kind, info.usable, info.version) == ("bwrap", False, "bubblewrap 0.0.1")
    assert info.why == "it cannot start here: bwrap: setting up uid map: Permission denied"
    assert "user namespaces" in (sandbox.install_hint(info) or "")
    # What to do about it is a part of the quickstart, and that part is there.
    assert sandbox.GUIDE in (sandbox.install_hint(info) or "")
    page, _, part = sandbox.GUIDE.partition("/blob/main/")[2].partition("#")
    text = (Path(__file__).parents[1] / page).read_text(encoding="utf-8")
    titles = re.findall(r"(?m)^#+ (.+)$", text)
    assert part in {re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-") for title in titles}


def test_a_sandbox_that_starts_is_usable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = tmp_path / "argv"
    tool = _fake_tool(
        tmp_path,
        'if [ "$1" = --version ]; then echo "bubblewrap 0.0.2"; exit 0; fi\n'
        f'printf "%s\\n" "$@" > "{seen}"\nexit 0\n',
    )
    real_which = sandbox.shutil.which
    monkeypatch.setattr(
        sandbox.shutil,
        "which",
        lambda name, path=None: tool if name == "bwrap" else real_which(name, path=path),
    )
    info = sandbox._detect_now("linux")
    assert (info.usable, info.version, info.why, info.program) == (
        True,
        "bubblewrap 0.0.2",
        None,
        tool,
    )
    probe = seen.read_text().splitlines()
    for flag in ("--unshare-all", "--proc", "--dev", "--die-with-parent", "--tmpfs"):
        assert flag in probe, "the probe uses the same flags as a real run"


def test_missing_and_unsupported_sandboxes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox.shutil, "which", lambda name, path=None: None)
    missing = sandbox._detect_now("linux")
    assert (missing.usable, missing.why) == (False, "bwrap is not installed")
    assert "install bubblewrap" in (sandbox.install_hint(missing) or "")
    other = sandbox._detect_now("freebsd14")
    assert (other.kind, other.usable) == (None, False)
    assert other.to_dict()["hint"]


def test_detection_is_cached_until_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def counted() -> SandboxInfo:
        calls.append(1)
        return SandboxInfo(None, False, None, "test")

    monkeypatch.setattr(sandbox, "_detect_now", counted)
    sandbox.detect()
    sandbox.detect()
    assert len(calls) == 1
    sandbox.reset_detect()
    sandbox.detect()
    assert len(calls) == 2


# ----------------------------------------------------------------- running


def _run(argv: list[str], **options: Any) -> sandbox.SandboxResult:
    options.setdefault("env", child_env())
    options.setdefault("timeout", 30.0)
    return asyncio.run(sandbox.run(argv, **options))


def _no_sandbox() -> None:
    sandbox._detected = SandboxInfo("bwrap", False, None, "bwrap is not installed")


def test_without_a_sandbox_run_refuses(tmp_path: Path) -> None:
    _no_sandbox()
    marker = tmp_path / "ran"
    with pytest.raises(ElamError, match="no usable sandbox: bwrap is not installed"):
        _run(["touch", str(marker)], folder=tmp_path, state_home=tmp_path / "state")
    assert not marker.exists(), "nothing runs when there is no sandbox"


def test_unsandboxed_runs_only_when_asked_and_says_so(tmp_path: Path) -> None:
    _no_sandbox()
    result = _run(
        ["sh", "-c", "echo out; echo err >&2; exit 7"],
        folder=tmp_path,
        state_home=tmp_path / "state",
        unsandboxed=True,
    )
    assert (result.exit_code, result.timed_out, result.sandbox) == (7, False, None)
    assert result.output == "out\nerr\n"
    assert result.output_bytes == 8 and not result.cut


def test_run_refuses_the_root_and_the_home_directory(tmp_path: Path) -> None:
    for folder in (Path("/"), Path.home()):
        with pytest.raises(ElamError, match="choose a project directory"):
            _run(["true"], folder=folder, state_home=tmp_path / "s", unsandboxed=True)
    with pytest.raises(ElamError, match="not a directory"):
        _run(["true"], folder=tmp_path / "missing", state_home=tmp_path / "s", unsandboxed=True)


def test_standard_input_is_empty(tmp_path: Path) -> None:
    result = _run(["cat"], folder=tmp_path, state_home=tmp_path / "s", unsandboxed=True)
    assert (result.exit_code, result.output) == (0, "")


def test_only_the_end_of_the_output_is_kept_and_all_is_counted(tmp_path: Path) -> None:
    script = "import sys; sys.stdout.write('a' * 50000 + 'END')"
    result = _run(
        [sys.executable, "-c", script],
        folder=tmp_path,
        state_home=tmp_path / "s",
        unsandboxed=True,
        max_output=1000,
    )
    assert result.output_bytes == 50003 and result.cut
    assert len(result.output) == 1000 and result.output.endswith("END")


def test_a_command_killed_by_a_signal_reports_it(tmp_path: Path) -> None:
    result = _run(
        ["sh", "-c", "kill -9 $$"], folder=tmp_path, state_home=tmp_path / "s", unsandboxed=True
    )
    assert result.exit_code == 137 and not result.timed_out


def _spy_scratch(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    made: list[Path] = []
    real = sandbox.make_scratch

    def spy() -> Path:
        path = real()
        made.append(path)
        return path

    monkeypatch.setattr(sandbox, "make_scratch", spy)
    return made


def test_the_scratch_directory_is_private_and_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _spy_scratch(monkeypatch)
    modes: list[int] = []
    real_execute = sandbox._execute

    async def look(*args: Any, **kwargs: Any) -> sandbox.SandboxResult:
        modes.append(made[0].stat().st_mode & 0o777)
        return await real_execute(*args, **kwargs)

    monkeypatch.setattr(sandbox, "_execute", look)
    result = _run(
        ["sh", "-c", 'echo "$TMPDIR|$XDG_CACHE_HOME"; mkdir -p "$TMPDIR/d"; chmod 0 "$TMPDIR/d"'],
        folder=tmp_path,
        state_home=tmp_path / "s",
        unsandboxed=True,
    )
    assert modes == [0o700]
    assert result.output == f"{made[0]}|{made[0]}/.cache\n"
    assert not made[0].exists(), "removed, even with a directory the command locked"


def test_the_scratch_directory_is_removed_on_a_timeout_and_on_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _spy_scratch(monkeypatch)
    _run(["sleep", "30"], folder=tmp_path, state_home=tmp_path / "s", unsandboxed=True, timeout=0.3)
    with pytest.raises(ElamError, match="could not start"):
        _run(["/nonexistent/program"], folder=tmp_path, state_home=tmp_path / "s", unsandboxed=True)
    assert len(made) == 2 and not any(path.exists() for path in made)


@pytest.mark.parametrize("network", [True, False])
def test_only_a_command_with_the_network_gets_caches_to_fetch_into(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, network: bool
) -> None:
    made = _spy_scratch(monkeypatch)
    result = _run(
        ["sh", "-c", 'echo "$npm_config_cache|$PIP_CACHE_DIR|$UV_CACHE_DIR"'],
        folder=tmp_path,
        state_home=tmp_path / "s",
        unsandboxed=True,
        network=network,
    )
    own = f"{made[0]}/.cache"
    assert result.output == (f"{own}/npm|{own}/pip|{own}/uv\n" if network else "||\n")


def test_of_a_scratch_directory_that_is_given_only_the_caches_stay(tmp_path: Path) -> None:
    scratch, outside = sandbox.make_scratch(), tmp_path / "outside"
    outside.mkdir(mode=0o755)
    line = (
        'cd "$TMPDIR" && test ! -e left && echo x >> "$XDG_CACHE_HOME/log" && '
        'cat "$XDG_CACHE_HOME/log" && mkdir left && touch file left/in && chmod 0 left && '
        f'ln -s "{outside}" link'
    )
    for number in (1, 2):
        result = _run(
            ["sh", "-c", line],
            folder=tmp_path,
            state_home=tmp_path / "s",
            unsandboxed=True,
            scratch=scratch,
        )
        assert result.output == "x\n" * number
        assert [path.name for path in scratch.iterdir()] == [sandbox.CACHE]
    assert stat.S_IMODE(outside.stat().st_mode) == 0o755, "nobody followed the link"
    sandbox.remove_scratch([scratch])
    assert not scratch.exists()


def test_only_what_earlier_daemons_of_the_same_state_directory_left_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, precious = tmp_path / "tmp", tmp_path / "precious"
    folder.mkdir()
    precious.mkdir(mode=0o755)
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    monkeypatch.setattr(procs, "_mine", "ab" * 10)
    left = sandbox.make_scratch()
    (left / "locked").mkdir()
    (left / "locked" / "file").write_text("x")
    (left / "locked").chmod(0)
    monkeypatch.setattr(procs, "_mine", "cd" * 10)
    another = sandbox.make_scratch()
    # By a name like ours: a file, and a link that somebody put there to have more removed.
    (folder / "elam-ababab-file").write_text("x")
    (folder / "elam-ababab-link").symlink_to(precious)

    assert [path.resolve() for path in sandbox.left_scratch("ab" * 6)] == [left]
    with monkeypatch.context() as patched:
        patched.setattr(system, "owns", lambda _: False)
        assert sandbox.left_scratch("ab" * 6) == [], "another account's"
    sandbox.remove_scratch(sandbox.left_scratch("ab" * 6))
    assert not left.exists()
    assert another.is_dir() and (folder / "elam-ababab-file").is_file()
    assert stat.S_IMODE(precious.stat().st_mode) == 0o755, "nobody followed the link"


def test_the_scratch_directory_is_removed_when_the_run_is_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _spy_scratch(monkeypatch)
    marker = tmp_path / "late"

    async def cancel_it() -> None:
        task = asyncio.create_task(
            sandbox.run(
                ["sh", "-c", f"sleep 1; touch {marker}"],
                folder=tmp_path,
                state_home=tmp_path / "s",
                env=child_env(),
                timeout=30,
                unsandboxed=True,
            )
        )
        await asyncio.sleep(0.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel_it())
    time.sleep(1.5)
    assert not made[0].exists()
    assert not marker.exists(), "a cancelled command is stopped"


def test_a_timeout_stops_the_command_and_what_it_started(tmp_path: Path) -> None:
    marker = tmp_path / "late"
    started = time.monotonic()
    result = _run(
        ["sh", "-c", f"(sleep 1.5; touch {marker}) & echo begun; sleep 30"],
        folder=tmp_path,
        state_home=tmp_path / "s",
        unsandboxed=True,
        timeout=0.5,
    )
    assert result.timed_out and result.exit_code == 124
    assert result.output == "begun\n"
    assert time.monotonic() - started < 10
    time.sleep(2)
    assert not marker.exists(), "the background process went with it"


DETACH = (
    "import subprocess, sys, time\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],\n"
    "    start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,\n"
    "    stderr=subprocess.DEVNULL)\n"
    "print(child.pid, flush=True)\n"
    "time.sleep(float(sys.argv[1]))\n"
)


@pytest.mark.parametrize(("lives", "timeout"), [(1.2, 30.0), (30.0, 1.0)])
def test_a_program_the_command_left_in_a_session_of_its_own_goes_too(
    tmp_path: Path, lives: float, timeout: float
) -> None:
    # A test that starts a server with start_new_session and never stops it: outside the
    # command's process group, so only the noted tree reaches it, at the end or timeout.
    result = _run(
        [sys.executable, "-c", DETACH, str(lives)],
        folder=tmp_path,
        state_home=tmp_path / "s",
        unsandboxed=True,
        timeout=timeout,
    )
    pid = int(result.output.split()[0])
    try:
        deadline = time.monotonic() + 10
        while not process_gone(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert process_gone(pid), "the detached program went with the command"
    finally:
        kill(pid)


def test_the_environment_is_the_callers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELAMNESS_TEST_SECRET", "x")
    result = _run(
        ["sh", "-c", 'echo "[$ELAMNESS_TEST_SECRET][$ONLY_HERE]"'],
        folder=tmp_path,
        state_home=tmp_path / "s",
        env={**child_env(), "ONLY_HERE": "y"},
        unsandboxed=True,
    )
    assert result.output == "[][y]\n"


# ----------------------------------------------------------------- the real sandbox


@pytest.fixture
def real() -> SandboxInfo:
    """The sandbox on this machine. Skips without one, unless CI says it must be there."""
    info = sandbox.detect()
    if not info.usable:
        message = f"no usable sandbox here: {info.why}"
        if os.environ.get("ELAMNESS_REQUIRE_SANDBOX") == "1":
            pytest.fail(message + " (ELAMNESS_REQUIRE_SANDBOX=1)")
        pytest.skip(message)
    return info


@pytest.fixture
def host(real: SandboxInfo, tmp_path: Path) -> Path:
    """A test directory whose paths are not under /tmp.

    Under bubblewrap /tmp is the scratch directory, so anything below /tmp is out of
    sight anyway, and a test of a wall there would pass even without the wall. CI
    gives pytest a base directory elsewhere.
    """
    if LINUX and (tmp_path == Path("/tmp") or Path("/tmp") in tmp_path.parents):
        message = "the test directory is under /tmp; run pytest with --basetemp elsewhere"
        if os.environ.get("ELAMNESS_REQUIRE_SANDBOX") == "1":
            pytest.fail(message)
        pytest.skip(message)
    return tmp_path


def _boxed(argv: list[str], folder: Path, state: Path, **options: Any) -> sandbox.SandboxResult:
    return _run(argv, folder=folder, state_home=state, **options)


def _project(base: Path) -> tuple[Path, Path]:
    folder, state = base / "proj", base / "state"
    (folder / ".git" / "hooks").mkdir(parents=True)
    (folder / ".git" / "config").write_text("[core]\n")
    state.mkdir()
    (state / "token").write_text(SECRET)
    return folder, state


def test_real_a_write_inside_the_folder_works(host: Path) -> None:
    folder, state = _project(host)
    result = _boxed(
        ["sh", "-c", "echo hi > made.txt && mkdir -p a/b && echo x > a/b/c"], folder, state
    )
    assert result.exit_code == 0, result.output
    assert (folder / "made.txt").read_text() == "hi\n" and (folder / "a" / "b" / "c").exists()
    assert result.sandbox in (sandbox.KIND_BWRAP, sandbox.KIND_SEATBELT)


def test_real_a_folder_deep_down_works_too(host: Path) -> None:
    deep = host / ("d" * 200) / ("e" * 200)
    deep.mkdir(parents=True)
    folder, state = _project(deep)
    result = _boxed(["sh", "-c", "echo hi > made.txt; echo x >> .git/config"], folder, state)
    assert (folder / "made.txt").read_text() == "hi\n", result.output
    assert (folder / ".git" / "config").read_text() == "[core]\n", "still protected"


def test_real_a_write_outside_the_folder_fails(host: Path) -> None:
    folder, state = _project(host)
    outside = host / "outside"
    outside.mkdir()
    (outside / "kept").write_text("before")
    result = _boxed(
        ["sh", "-c", f"echo x > {outside}/new; echo x > {outside}/kept; cat {outside}/kept"],
        folder,
        state,
    )
    assert "before" in result.output, "the person's other files can still be read"
    assert not (outside / "new").exists()
    assert (outside / "kept").read_text() == "before"


@pytest.mark.parametrize(
    "command",
    [
        "echo evil >> .git/config",
        "echo evil > .git/hooks/pre-commit; chmod +x .git/hooks/pre-commit",
        "rm -rf .git",
        "mv .git moved",
        "ln .git/config hardlink && echo evil >> hardlink",
    ],
)
def test_real_the_git_directory_stays_read_only(host: Path, command: str) -> None:
    folder, state = _project(host)
    _boxed(["sh", "-c", command], folder, state)
    assert (folder / ".git" / "config").read_text() == "[core]\n"
    assert not (folder / ".git" / "hooks" / "pre-commit").exists()


def test_real_a_worktree_git_file_cannot_be_replaced(host: Path) -> None:
    folder, state = host / "wt", host / "state"
    folder.mkdir()
    state.mkdir()
    (folder / ".git").write_text("gitdir: /elsewhere/.git/worktrees/wt\n")
    for command in ("echo 'gitdir: /evil' > .git", "rm -f .git", "echo x > other && mv other .git"):
        _boxed(["sh", "-c", command], folder, state)
        assert (folder / ".git").read_text() == "gitdir: /elsewhere/.git/worktrees/wt\n", command


def test_real_a_missing_protected_path(host: Path) -> None:
    folder, state = _project(host)
    before = sandbox.protected_present(folder)
    _boxed(["sh", "-c", "mkdir .claude && echo '{}' > .claude/settings.json"], folder, state)
    if MACOS:
        assert sandbox.appeared(folder, before) == [], "the profile refuses creating it"
    else:
        # bubblewrap cannot bind a path that does not exist; the caller learns of it after.
        assert sandbox.appeared(folder, before) == [".claude"]


@pytest.mark.parametrize("layout", LAYOUTS)
def test_real_the_token_cannot_be_read(host: Path, layout: str) -> None:
    spec = _spec(host, layout)
    (spec.state_home / "token").write_text(SECRET)
    # A second file, so a listing that got through would show a name no error message holds.
    (spec.state_home / LISTED).write_text("x")
    result = _boxed(
        ["sh", "-c", f"cat '{spec.state_home}/token'; ls -a '{spec.state_home}'; pwd; echo done"],
        spec.folder,
        spec.state_home,
    )
    assert SECRET not in result.output
    assert LISTED not in result.output
    assert "done" in result.output and str(spec.folder) in result.output
    # The folder itself still works, in every layout.
    ok = _boxed(["sh", "-c", "echo hi > f && cat f"], spec.folder, spec.state_home)
    assert ok.output == "hi\n" and ok.exit_code == 0


def test_real_the_scratch_directory_is_tmpdir_and_goes(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, state = _project(host)
    made = _spy_scratch(monkeypatch)
    result = _boxed(
        ["sh", "-c", 'echo hi > "$TMPDIR/x" && cat "$TMPDIR/x" && echo "$TMPDIR"'],
        folder,
        state,
    )
    assert result.exit_code == 0, result.output
    expected = "/tmp" if LINUX else str(made[0])
    assert result.output == f"hi\n{expected}\n"
    assert not made[0].exists()


@pytest.mark.skipif(shutil.which("npm") is None, reason="npm is not installed")
def test_real_npm_fetches_what_no_cache_has(host: Path) -> None:
    """From a registry of this test's own. npm keeps what it fetches in the person's home,
    where nothing in the sandbox may write, and stops when it cannot."""
    folder, state = _project(host)
    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w:gz") as archive:
        for name, text in (
            ("package.json", '{"name": "leftish", "version": "1.0.0", "main": "index.js"}'),
            ("index.js", f"module.exports = '{os.urandom(8).hex()}'\n"),  # so no cache has it
        ):
            entry = tarfile.TarInfo(f"package/{name}")
            entry.size = len(text)
            archive.addfile(entry, io.BytesIO(text.encode()))
    asked: list[str] = []

    class Registry(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            asked.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", str(len(packed.getvalue())))
            self.end_headers()
            self.wfile.write(packed.getvalue())

        def log_message(self, *_: Any) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Registry)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    digest = base64.b64encode(hashlib.sha512(packed.getvalue()).digest()).decode()
    where = f"http://127.0.0.1:{server.server_port}/leftish-1.0.0.tgz"
    top = {"name": "app", "version": "1.0.0", "dependencies": {"leftish": "1.0.0"}}
    its = {"version": "1.0.0", "resolved": where, "integrity": f"sha512-{digest}"}
    lock = {**top, "lockfileVersion": 3, "packages": {"": top, "node_modules/leftish": its}}
    (folder / "package.json").write_text(json.dumps(top))
    (folder / "package-lock.json").write_text(json.dumps(lock))
    install = ["npm", "ci", "--no-audit", "--no-fund"]
    scratch = sandbox.make_scratch()
    try:
        for _ in range(2):
            result = _boxed(install, folder, state, network=True, scratch=scratch)
            assert result.exit_code == 0, result.output
            assert (folder / "node_modules" / "leftish" / "index.js").is_file()
    finally:
        server.shutdown()
        sandbox.remove_scratch([scratch])
    assert asked == ["/leftish-1.0.0.tgz"], "the second one had it from the first"


def _listener() -> tuple[socket.socket, list[bool]]:
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(5)
    server.settimeout(10)
    reached: list[bool] = []

    def accept() -> None:
        try:
            connection, _ = server.accept()
            reached.append(True)
            connection.close()
        except OSError:
            pass

    threading.Thread(target=accept, daemon=True).start()
    return server, reached


def test_real_no_network_unless_asked(host: Path) -> None:
    folder, state = _project(host)
    server, reached = _listener()
    port = server.getsockname()[1]
    # The word is put together at run time: Python 3.13 shows the failing line of a -c
    # script in its traceback, and that line must not hold the word itself.
    script = (
        f"import socket; socket.create_connection(('127.0.0.1', {port}), 3); print('rea' + 'ched')"
    )
    try:
        closed = _boxed([sys.executable, "-c", script], folder, state)
        assert "reached" not in closed.output and closed.exit_code != 0
        assert reached == []
        opened = _boxed([sys.executable, "-c", script], folder, state, network=True)
        assert "reached" in opened.output, opened.output
    finally:
        server.close()


def test_real_a_timeout_stops_everything_it_started(host: Path) -> None:
    folder, state = _project(host)
    result = _boxed(["sh", "-c", "(sleep 1.5; touch late) & sleep 30"], folder, state, timeout=0.5)
    assert result.timed_out and result.exit_code == 124
    time.sleep(2.5)
    assert not (folder / "late").exists()


def test_real_exit_code_and_output_cap(host: Path) -> None:
    folder, state = _project(host)
    result = _boxed(
        [sys.executable, "-c", "print('y' * 5000); raise SystemExit(5)"],
        folder,
        state,
        max_output=100,
    )
    assert (result.exit_code, result.cut, result.output_bytes) == (5, True, 5001)
    assert result.output == "y" * 99 + "\n"


@pytest.mark.skipif(not LINUX, reason="bubblewrap only")
def test_real_linux_hides_run_and_other_processes(host: Path) -> None:
    folder, state = _project(host)
    result = _boxed(
        ["sh", "-c", f"ls -A /run; echo '|'; kill -0 {os.getpid()} && echo seen; echo end"],
        folder,
        state,
    )
    assert result.output.startswith("|"), result.output
    assert "seen" not in result.output and "end" in result.output


@pytest.mark.skipif(not LINUX, reason="bubblewrap only")
def test_real_linux_name_resolution_with_the_network(host: Path) -> None:
    folder, state = _project(host)
    result = _boxed(["cat", "/etc/resolv.conf"], folder, state, network=True)
    assert result.exit_code == 0, result.output


def test_a_cancelled_command_takes_the_programs_it_detached_with_it(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    code = DETACH.replace("print(child.pid, flush=True)", "open('pid', 'w').write(str(child.pid))")

    async def cancel_it() -> None:
        running = asyncio.create_task(
            sandbox.run(
                [sys.executable, "-c", code, "60"],
                folder=tmp_path,
                state_home=tmp_path / "s",
                env=child_env(),
                unsandboxed=True,
                timeout=60,
            )
        )
        async with asyncio.timeout(20):
            while not (pid_file.exists() and pid_file.read_text()):
                await asyncio.sleep(0.02)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running

    asyncio.run(cancel_it())
    pid = int(pid_file.read_text())
    try:
        deadline = time.monotonic() + 5
        while not process_gone(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert process_gone(pid), "the detached program went with the cancelled command"
        assert not procs.any_started()
    finally:
        kill(pid)


@pytest.mark.parametrize("steps", range(5))
def test_a_command_cancelled_while_it_is_being_started_leaves_nothing_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, steps: int
) -> None:
    """On a busy computer the shell has started a program of its own before asyncio has
    the shell in hand. Which step of the start a cancel must fall on to find it so differs
    between Python versions, so each of the first ones gets its turn."""
    pid_file = tmp_path / "pid"
    pids: list[int] = []
    asked: list[bool] = []
    real = asyncio.create_subprocess_exec

    async def spy(*args: Any, **options: Any) -> asyncio.subprocess.Process:
        asked.append(True)
        return await real(*args, **options)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)

    def busy() -> None:  # nothing else in this process goes on meanwhile
        deadline = time.monotonic() + 20
        while not (pid_file.exists() and pid_file.read_text().endswith("\n")):
            assert time.monotonic() < deadline, "the command did not start"
            time.sleep(0.01)
        pids.append(int(pid_file.read_text()))

    async def cancel_it() -> None:
        running = asyncio.create_task(
            sandbox.run(
                ["sh", "-c", "sleep 60 & echo $! > pid; wait"],
                folder=tmp_path,
                state_home=tmp_path / "s",
                env=child_env(),
                unsandboxed=True,
                timeout=60,
            )
        )
        async with asyncio.timeout(20):
            while not asked:
                await asyncio.sleep(0)
        for _ in range(steps):
            await asyncio.sleep(0)
        busy()
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            async with asyncio.timeout(20):
                await running

    try:
        asyncio.run(cancel_it())
        deadline = time.monotonic() + 5
        while not process_gone(pids[0]) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert process_gone(pids[0]), "the shell's program went with the cancelled command"
        assert not procs.any_started()
    finally:
        for pid in pids:
            kill(pid)
