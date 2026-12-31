"""A sandbox for the commands Elamness runs itself.

A check runs a command the person chose, such as `pytest -q`, in a folder an agent
just wrote to. That command runs the agent's code, as the person, with no permission
rule in between. Without a wall around it, that code could read Elamness's token and
approve its own inbox item, plant a git hook, or leave settings that steer the next
agent. This module is that wall.

The contract, on every platform:

- Reads: everything the person can read, except Elamness's state directory. A folder
  that lives inside the state directory (a workspace) stays readable.
- Writes: only the folder and a scratch directory made for this run, which is also
  its TMPDIR. On Linux the scratch directory is also `/tmp`. A caller may hand one
  command's on to its next, with nothing left in it but the caches.
- The protected names at the top of the folder (`.git` and the rest of
  `protected.PROTECTED_NAMES`) stay read-only.
- No network unless asked for.

Linux uses bubblewrap (`bwrap`). macOS uses `sandbox-exec` with a profile that starts
from "deny everything". Windows uses the process container of Microsoft's MXC
(`wxc-exec.exe`), built from source without its telemetry by tools/build_mxc.py; a build
that would send diagnostic events is not used. There is never a silent fallback: with
no usable sandbox, `run` refuses unless the caller asked for an unsandboxed run by name.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import platform
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections.abc import Coroutine, Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from . import procs, system
from .agents.env import child_env
from .config import Paths
from .errors import ElamError
from .protected import PROTECTED_NAMES

KIND_BWRAP = "bwrap"
KIND_SEATBELT = "sandbox-exec"
KIND_MXC = "mxc"
MXC_PROGRAM = "wxc-exec.exe"
# What tools/build_mxc.py leaves beside its build: the SHA-256 of the program it is for.
MXC_MARK = MXC_PROGRAM + ".sends-nothing"
# What a build of MXC says, asked for diagnostics, when it has nowhere to send events to.
MXC_SENDS_NOTHING = "Required diagnostics are not collected by this build"
# How MXC ends when it did not start the command, and how what it says then begins.
MXC_FAILED = 0xFFFFFFFF
MXC_ERROR = '{"error":{"code":'
SEATBELT_PROGRAM = "/usr/bin/sandbox-exec"
# What to do where bubblewrap is installed and the system holds it back.
GUIDE = "https://github.com/siddhant-rajhans/elamness/blob/main/docs/quickstart.md#ubuntu-2404-and-containers"
PROBE_TIMEOUT = 15.0
# Says that it was started before it tries, so that a program which did not start is not
# taken for one that did not get through.
REACH = "import socket; print('began', flush=True); socket.create_connection(('127.0.0.1', {}), 1)"
GRACE_SECONDS = 2.0
EXIT_POLL_SECONDS = 0.05
TREE_EVERY_SECONDS = 2.0  # how often a running check's processes are noted
READ_CHUNK = 65536
DEFAULT_MAX_OUTPUT = 20_000
# The caches in the scratch directory: XDG_CACHE_HOME, and what those package managers are
# told that do not go by it, or not on every system. Their usual place is the person's own,
# where a command cannot write: npm then stops, and says that files there belong to root. On
# Windows the container has one in its stead where nothing can be renamed: uv then stops.
CACHE = ".cache"
FETCHERS = {"npm_config_cache": "npm", "PIP_CACHE_DIR": "pip", "UV_CACHE_DIR": "uv"}
# Characters that could end a quoted path in the macOS profile, or start a new line in
# it. A path holding one is refused on every platform, so the contract is the same.
# A backslash separates folders on Windows, where no sandbox profile is written.
_REFUSED_IN_PATHS = frozenset('"' if system.WINDOWS else '"\\')
_REFUSED_CATEGORIES = frozenset({"Cc", "Zl", "Zp"})
# Characters with a meaning in a sandbox profile regular expression.
_REGEX_SPECIAL = frozenset(".^$*+?()[]{}|")


@dataclass(frozen=True)
class SandboxSpec:
    """What one sandboxed run may touch."""

    folder: Path
    scratch: Path
    state_home: Path
    network: bool = False


@dataclass(frozen=True)
class SandboxInfo:
    """Which sandbox this machine has, and whether it can start here."""

    kind: str | None
    usable: bool
    version: str | None
    why: str | None
    program: str | None = None
    lists: bool = False  # Windows: see `mxc_policy`

    def to_dict(self) -> dict[str, Any]:
        found = asdict(self)
        del found["program"], found["lists"]
        found["hint"] = install_hint(self)
        return found


@dataclass(frozen=True)
class SandboxResult:
    """How a command ended, and the end of what it printed."""

    exit_code: int
    timed_out: bool
    output: str
    output_bytes: int
    cut: bool
    seconds: float
    sandbox: str | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ------------------------------------------------------------------ paths


def check_path(path: Path | str) -> str:
    """The path as text, or ElamError when it could break out of a profile's quotes."""
    text = str(path)
    for char in text:
        if char in _REFUSED_IN_PATHS or unicodedata.category(char) in _REFUSED_CATEGORIES:
            raise ElamError(
                f"refusing a path with a quote, a backslash or a control character: {text!r}"
            )
    return text


def _real(path: Path | str) -> Path:
    return Path(os.path.realpath(check_path(path)))


def _inside(path: Path, parent: Path) -> bool:
    """True when `path` is `parent` or below it."""
    return path == parent or parent in path.parents


@dataclass(frozen=True)
class _Layout:
    folder: Path
    scratch: Path
    state: Path


def _layout(spec: SandboxSpec) -> _Layout:
    layout = _Layout(_real(spec.folder), _real(spec.scratch), _real(spec.state_home))
    if layout.folder == layout.state:
        raise ElamError("the sandbox cannot run in Elamness's own state directory")
    if layout.folder == Path(layout.folder.anchor):
        raise ElamError("the sandbox cannot run in /; choose a project directory")
    if _inside(layout.scratch, layout.state):
        raise ElamError("the scratch directory must not be inside the state directory")
    return layout


def protected_present(folder: Path | str) -> frozenset[str]:
    """The protected names that exist at the top of `folder`, links included."""
    base = Path(folder)
    return frozenset(name for name in PROTECTED_NAMES if os.path.lexists(base / name))


def appeared(folder: Path | str, before: frozenset[str] | set[str]) -> list[str]:
    """The protected names that exist now and did not before the run.

    On Linux a protected name that did not exist cannot be bound read-only, so a
    sandboxed command can create it. The caller records `protected_present` before
    the run and asks this afterwards.
    """
    return sorted(protected_present(folder) - set(before))


def linked_protected(folder: Path | str) -> list[str]:
    """Protected names at the top of `folder` that are symbolic links.

    A read-only mount or a profile rule holds the place a link points to, not the
    link itself, so a command could swap the link for a directory of its own.
    """
    base = Path(folder)
    return sorted(name for name in PROTECTED_NAMES if system.is_link(base / name))


# ------------------------------------------------------------------ Linux


def run_files_for_resolving(resolv_conf: str = "/etc/resolv.conf") -> list[str]:
    """Files under /run that name resolution needs, when the network is on.

    `/run` is hidden in the sandbox, and on many systems `/etc/resolv.conf` is a
    link into it. Only the file it points at is bound back, read-only.
    """
    target = os.path.realpath(resolv_conf)
    if target.startswith("/run/") and os.path.isfile(target):
        return [target]
    return []


def bwrap_argv(
    spec: SandboxSpec,
    argv: Sequence[str],
    *,
    program: str = "bwrap",
    present: frozenset[str] | None = None,
    run_files: Sequence[str] | None = None,
) -> list[str]:
    """The bubblewrap command line that runs `argv` under the contract.

    Later mounts cover earlier ones, so mounts are ordered parent before child by
    where they land. That keeps all three layouts right: the folder and the state
    directory apart, the folder inside the state directory (a workspace), and the
    state directory inside the folder. Protected names are bound read-only last at
    their depth, so a state directory below one of them is still hidden.

    `present` and `run_files` are found on this machine when not given; tests give
    them so the result does not depend on the machine.
    """
    if not argv:
        raise ElamError("no command to run")
    layout = _layout(spec)
    folder, scratch, state = layout.folder, layout.scratch, layout.state
    tmp = Path("/tmp")
    if _inside(tmp, folder):
        raise ElamError("the sandbox cannot run in a folder that holds /tmp")
    if present is None:
        present = protected_present(folder)
    if run_files is None:
        run_files = run_files_for_resolving() if spec.network else []

    args = [program, "--unshare-all"]
    if spec.network:
        args.append("--share-net")
    args += ["--die-with-parent", "--new-session", "--ro-bind", "/", "/"]
    args += ["--dev", "/dev", "--proc", "/proc", "--tmpfs", "/run"]
    for path in run_files if spec.network else []:
        args += ["--ro-bind", check_path(path), check_path(path)]

    # (depth, order at that depth, the mount). A smaller depth goes first.
    mounts: list[tuple[int, int, list[str]]] = [
        (_depth(tmp), 0, ["--bind", str(scratch), str(tmp)]),
        (_depth(folder), 1, ["--bind", str(folder), str(folder)]),
    ]
    if os.path.isdir(state):  # a missing one has nothing to hide, and no place to mount on
        mounts.append((_depth(state), 2, ["--tmpfs", str(state)]))
    for name in sorted(present):
        path = folder / name
        mounts.append((_depth(path), 1, ["--ro-bind", str(path), str(path)]))
    for _depth_key, _order, mount in sorted(mounts, key=lambda item: (item[0], item[1])):
        args += mount
    args += ["--chdir", str(folder), "--", *argv]
    return args


def _depth(path: Path) -> int:
    return len(path.parts)


# ------------------------------------------------------------------ macOS


# sandbox-exec reads no longer string than this, and says only "Error reading string".
SB_STRING_LIMIT = 1021


def _sb_string(path: Path | str) -> str:
    return _sb_quoted(check_path(path))


def _sb_quoted(text: str) -> str:
    if len(text.encode("utf-8")) > SB_STRING_LIMIT:
        raise ElamError("the folder's path is too long for the sandbox of macOS")
    return f'"{text}"'


def _sb_regex_text(text: str) -> str:
    return "".join("\\" + char if char in _REGEX_SPECIAL else char for char in text)


def _any_case(name: str) -> str:
    """A regular expression for `name` in any mix of upper and lower case.

    macOS volumes are usually case-insensitive, so `.GIT` is the same entry as `.git`.
    """
    out = []
    for char in name:
        if char.isalpha():
            out.append(f"[{char.lower()}{char.upper()}]")
        else:
            out.append(_sb_regex_text(char))
    return "".join(out)


def seatbelt_profile(spec: SandboxSpec) -> str:
    """The `sandbox-exec` profile for one run.

    It starts from "deny everything" and allows what ordinary programs need, the shape
    Chromium's and the Codex CLI's profiles use: `(allow default)` would leave
    AppleEvents and mach services open. Every allow is a single rule whose conditions
    say what it covers, so the result does not depend on rule order. Paths are the
    real ones (`/tmp` is `/private/tmp` there).
    """
    layout = _layout(spec)
    folder, scratch, state = layout.folder, layout.scratch, layout.state
    # One expression for each name: all of them in one would leave the path 200 characters.
    here = _sb_regex_text(str(folder))
    unprotected = [
        f"(require-not (regex #{_sb_quoted(f'^{here}/{_any_case(name)}(/.*)?$')}))"
        for name in PROTECTED_NAMES
    ]
    quoted_state = _sb_string(state)
    not_state = f"(require-not (literal {quoted_state})) (require-not (subpath {quoted_state}))"

    lines = [
        "(version 1)",
        "(deny default)",
        "; processes, and signals only to processes inside this sandbox",
        "(allow process-exec)",
        "(allow process-fork)",
        "(allow signal (target same-sandbox))",
        "(allow process-info* (target same-sandbox))",
        "(allow sysctl-read)",
        "; Python's multiprocessing needs POSIX semaphores",
        "(allow ipc-posix-sem)",
        "; user lookups, as Chromium and Codex allow",
        '(allow mach-lookup (global-name "com.apple.system.opendirectoryd.libinfo")'
        ' (global-name "com.apple.PowerManagement.control"))',
        "; reading: everything but Elamness's state directory",
        f'(allow file-read* (require-all (subpath "/") {not_state}))',
    ]
    if _inside(folder, state):
        lines.append("; the folder is a workspace inside the state directory")
        lines.append(f"(allow file-read* (subpath {_sb_string(folder)}))")
        ancestors = [p for p in folder.parents if _inside(p, state)]
        literals = " ".join(f"(literal {_sb_string(p)})" for p in sorted(ancestors))
        lines.append(f"(allow file-read-metadata {literals})")
    folder_write = [f"(subpath {_sb_string(folder)})", *unprotected]
    if _inside(state, folder):
        folder_write.append(not_state)
    lines += [
        "; writing: the folder, except its protected names, and the scratch directory",
        f"(allow file-write* (require-all {' '.join(folder_write)}))",
        f"(allow file-write* (subpath {_sb_string(scratch)}))",
        '(allow file-write-data (require-all (literal "/dev/null") (vnode-type CHARACTER-DEVICE)))',
        '(allow file-write-data (require-all (literal "/dev/zero") (vnode-type CHARACTER-DEVICE)))',
        '(allow file-write-data (literal "/dev/dtracehelper"))',
        "; a socket pair needs a local socket; connecting and binding stay closed",
        "(allow system-socket (socket-domain AF_UNIX))",
    ]
    if spec.network:
        lines += [
            "; the network, and the services that name resolution and TLS ask",
            "(allow network*)",
            "(allow system-socket)",
            "(allow mach-lookup"
            ' (global-name "com.apple.SystemConfiguration.DNSConfiguration")'
            ' (global-name "com.apple.SystemConfiguration.configd")'
            ' (global-name "com.apple.SecurityServer")'
            ' (global-name "com.apple.networkd")'
            ' (global-name "com.apple.ocspd")'
            ' (global-name "com.apple.trustd")'
            ' (global-name "com.apple.trustd.agent")'
            ' (global-name "com.apple.bsd.dirhelper")'
            ' (global-name "com.apple.system.opendirectoryd.membership"))',
        ]
    lines += [
        "; the folder itself cannot be moved away and back with new contents in it",
        "(deny file-write-unlink (require-all (vnode-type DIRECTORY)"
        f" (literal {_sb_string(folder)})))",
        "; these change a file through a read-only descriptor",
        "(deny system-fcntl (fcntl-command 80 110))",
    ]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- Windows


def _denied(layout: _Layout) -> list[str]:
    """What is closed so that the command finds nothing of Elamness's.

    That is the whole state directory, unless the folder is a workspace in it. A program there
    asks each folder above its own about things that need not be there: Node what the folder
    is, uv for its settings. One that is denied answers with an error where the answer is no,
    and they stop. So there it is all that lies beside the way down to the workspace, and
    Elamness's own files by their names, for one that is made while the command runs.
    """
    if not _inside(layout.folder, layout.state):
        return [str(layout.state)]
    own = Paths(layout.state).own_files
    denied = {str(path) for path in own if not _inside(layout.folder, path)}
    above = layout.state
    for name in layout.folder.relative_to(layout.state).parts:
        with os.scandir(above) as found:
            denied |= {one.path for one in found if one.name.casefold() != name.casefold()}
        above /= name
    return sorted(denied)


def mxc_policy(
    spec: SandboxSpec,
    argv: Sequence[str],
    env: Mapping[str, str],
    readable: Sequence[str] | None = None,
    present: frozenset[str] | None = None,
    lists: bool = False,
) -> dict[str, Any]:
    """The request `wxc-exec` reads. It denies what it does not name, and a path in it
    holds against a wider one around it: a protected name in the writable folder can only
    be read, and the state directory cannot be although the folder it is in can.

    `lists` says that this Windows can let a folder be listed whose files stay closed. The
    state directory is one for a workspace in it, so what is put there while the command runs
    is closed as well, whatever its name.
    """
    layout = _layout(spec)
    present = protected_present(layout.folder) if present is None else present
    writable = [str(layout.folder), str(layout.scratch)]
    taken = {path.casefold() for path in (*writable, str(layout.state))}
    readonly = [
        path
        for path in (system.top_folders() if readable is None else readable)
        if path.casefold() not in taken
    ]
    readonly += [check_path(layout.folder / name) for name in PROTECTED_NAMES if name in present]
    network = "allow" if spec.network else "deny"
    listed = [str(layout.state)] if lists and _inside(layout.folder, layout.state) else []
    return {
        "version": "1.0.0",
        "containment": "processcontainer",
        "process": {
            "commandLine": system.command_line(list(argv)),
            "cwd": str(layout.folder),
            "env": [f"{name}={value}" for name, value in env.items()],
        },
        "filesystem": {
            "readwritePaths": writable,
            "readonlyPaths": readonly,
            "deniedPaths": _denied(layout),
        },
        "processContainer": {"filesystem": {"enumeratePaths": listed}},
        # The daemon listens on this machine's own address, which stays closed.
        "network": {
            "egress": {"default": network},
            "ingress": {"default": "deny", "hostLoopback": "deny"},
        },
        # git and Node do not start without the calls that windows are made with. The
        # clipboard and the person's other windows stay out of reach.
        "ui": {"disable": False, "clipboard": "none", "injection": False},
    }


def _mxc_error(text: str) -> str | None:
    """What MXC says went wrong with starting the command, if it says so."""
    start = text.rfind(MXC_ERROR)
    if start < 0:
        return None
    with contextlib.suppress(ValueError, KeyError, TypeError):
        found, _ = json.JSONDecoder().raw_decode(text[start:])
        return str(found["error"]["message"])[:300]
    return "it gave no reason"


# ------------------------------------------------------------------ detection

_detected: SandboxInfo | None = None
_reached: list[bool | None] = []  # the answer of `reaches_here`, once there is one


def reset_detect() -> None:
    """Forget the cached answers, so the next `detect` looks again. For tests."""
    global _detected
    _detected = None
    _reached.clear()


def detect() -> SandboxInfo:
    """Find this platform's sandbox and check that it starts. Cached for the process."""
    global _detected
    if _detected is None:
        _detected = _detect_now()
    return _detected


def _detect_now(system: str = sys.platform) -> SandboxInfo:
    if system.startswith("linux"):
        program = shutil.which("bwrap", path=child_env().get("PATH"))
        if program is None:
            return SandboxInfo(KIND_BWRAP, False, None, "bwrap is not installed")
        version = _first_line(_quiet([program, "--version"]))
        return _probe(KIND_BWRAP, program, version)
    if system == "darwin":
        if not os.path.exists(SEATBELT_PROGRAM):
            return SandboxInfo(KIND_SEATBELT, False, None, f"{SEATBELT_PROGRAM} is missing")
        version = f"macOS {platform.mac_ver()[0]}".strip()
        return _probe(KIND_SEATBELT, SEATBELT_PROGRAM, version)
    if system == "win32":
        return _detect_mxc()
    return SandboxInfo(None, False, None, f"no sandbox is supported on {system}")


def _detect_mxc() -> SandboxInfo:
    env = child_env()
    # The installer puts it beside the Python it brings, where nothing else would.
    ours = Path(sys.prefix) / MXC_PROGRAM
    if not os.path.isfile(ours):
        ours = Path(env.get("LOCALAPPDATA", "")) / "Programs" / "elamness" / MXC_PROGRAM
    found = (
        [str(ours)] if ours.is_absolute() and os.path.isfile(ours) else system.command(MXC_PROGRAM)
    )
    if found is None:
        return SandboxInfo(KIND_MXC, False, None, f"{MXC_PROGRAM} is not installed")
    version = f"Windows {platform.version()}"
    if not _built_to_send_nothing(Path(found[0])):
        why = f"{found[0]} is not a build from tools/build_mxc.py, and may send events to Microsoft"
        return SandboxInfo(KIND_MXC, False, version, why, found[0])
    return _probe(KIND_MXC, found[0], version)


def _built_to_send_nothing(program: Path) -> bool:
    """Whether the build script vouches for this very program. Asked before it is ever
    started: the builds Microsoft releases send events each time they start something."""
    try:
        mark = program.with_name(MXC_MARK).read_text("utf-8").strip()
        return mark == hashlib.sha256(program.read_bytes()).hexdigest()
    except (OSError, ValueError):
        return False


def reaches_here() -> bool | None:
    """Whether a command in the sandbox can connect to programs that listen on this computer.
    None where that is not known. Tried once per process, and only on Windows: Windows closes
    this to the container, but the filter of another firewall program can overrule it. With
    bubblewrap the command has a network of its own, and on macOS its profile allows none.
    """
    if not _reached:
        info = detect()
        ours = info.kind == KIND_MXC and info.usable
        _reached.append(_try_to_reach(info.program) if ours and info.program else None)
    return _reached[0]


def _try_to_reach(program: str) -> bool | None:
    with socket.create_server(("127.0.0.1", 0)) as server, _place() as spec:
        words = [sys.executable, "-I", "-c", REACH.format(server.getsockname()[1])]
        try:
            done = subprocess.run(
                _wrapped(KIND_MXC, program, spec, words, child_env()),
                cwd=spec.folder,
                env=child_env(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=PROBE_TIMEOUT,
                check=False,
            )
        except (OSError, ElamError, subprocess.TimeoutExpired):
            return None
        server.setblocking(False)
        try:
            server.accept()[0].close()
        except BlockingIOError:
            return False if b"began" in done.stdout else None
        return True


@contextlib.contextmanager
def _place() -> Iterator[SandboxSpec]:
    """Empty folders to try the sandbox in, gone afterwards."""
    with tempfile.TemporaryDirectory(prefix="elam-probe-") as base:
        root = Path(os.path.realpath(base))
        spec = SandboxSpec(root / "folder", root / "scratch", root / "state")
        for path in (spec.folder, spec.scratch, spec.state_home):
            path.mkdir()
        yield spec


def _probe(kind: str, program: str, version: str | None) -> SandboxInfo:
    """Run `true` inside the sandbox with the same rules a real run gets."""
    with _place() as spec:
        true = shutil.which("true", path=child_env().get("PATH")) or "/usr/bin/true"
        words = [*system.SHELL, "exit 0"] if kind == KIND_MXC else [true]
        try:
            argv = _wrapped(kind, program, spec, words, child_env())
            if kind == KIND_MXC:
                argv.insert(1, "--debug")
            done = subprocess.run(
                argv,
                cwd=spec.folder,
                env=child_env(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=PROBE_TIMEOUT,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return SandboxInfo(kind, False, version, "it did not start in time", program)
        except (OSError, ElamError) as exc:
            return SandboxInfo(kind, False, version, str(exc), program)
    if kind == KIND_MXC:
        said = (done.stdout + done.stderr).decode("utf-8", "replace")
        if done.returncode != 0:
            why = f"it cannot start here: {_mxc_error(said) or f'exit {done.returncode}'}"
            return SandboxInfo(kind, False, version, why, program)
        if MXC_SENDS_NOTHING not in said:
            why = f"{program} was built to send diagnostic events to Microsoft"
            return SandboxInfo(kind, False, version, why, program)
        return SandboxInfo(kind, True, version, None, program, _lists(program))
    if done.returncode != 0:
        why = _first_line(done.stderr.decode("utf-8", "replace")) or f"exit {done.returncode}"
        return SandboxInfo(kind, False, version, f"it cannot start here: {why}", program)
    return SandboxInfo(kind, True, version, None, program)


def _lists(program: str) -> bool:
    """Whether this Windows can let a folder be listed whose files stay closed. Not all that
    have the container can: it came with a later update."""
    with contextlib.suppress(ValueError, KeyError, TypeError):
        said = json.loads(_quiet([program, "--probe"]))
        return said["probes"]["baseContainerSupportsEnumeratePaths"] is True
    return False


def install_hint(info: SandboxInfo) -> str | None:
    """One line on what to do when the sandbox is missing or cannot start."""
    if info.usable:
        return None
    if info.kind == KIND_BWRAP and info.version is None:
        return "install bubblewrap, for example: sudo apt install bubblewrap"
    if info.kind == KIND_BWRAP:
        return (
            "bubblewrap needs user namespaces, which Ubuntu 24.04 holds back and many "
            f"containers refuse; what to do: {GUIDE}"
        )
    if info.kind == KIND_SEATBELT:
        return "sandbox-exec ships with macOS; check that it runs: sandbox-exec -h"
    if info.kind == KIND_MXC and info.version is None:
        return (
            "the installer for Windows brings it, or build it with tools/build_mxc.py; "
            "see docs/windows.md"
        )
    if info.kind == KIND_MXC:
        return (
            "it needs Windows 11 24H2 with the updates of August 2026 or later, and a build "
            "from tools/build_mxc.py; see docs/windows.md"
        )
    return "Elamness has a sandbox on Linux (bubblewrap), macOS and Windows 11 only"


def _quiet(argv: list[str]) -> str:
    try:
        done = subprocess.run(
            argv, capture_output=True, timeout=PROBE_TIMEOUT, env=child_env(), check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return (done.stdout or done.stderr).decode("utf-8", "replace")


def _first_line(text: str) -> str | None:
    for line in text.splitlines():
        if line.strip():
            return line.strip()[:300]
    return None


def _wrapped(
    kind: str,
    program: str,
    spec: SandboxSpec,
    argv: Sequence[str],
    env: Mapping[str, str],
    lists: bool = False,
) -> list[str]:
    if kind == KIND_BWRAP:
        return bwrap_argv(spec, argv, program=program)
    if kind == KIND_MXC:
        # Read once, before the command starts, so what the command does to it is nothing.
        policy = spec.scratch / ".policy.json"
        policy.write_text(json.dumps(mxc_policy(spec, argv, env, lists=lists)), "utf-8")
        return [program, "--config", str(policy)]
    return [program, "-p", seatbelt_profile(spec), "--", *argv]


# ------------------------------------------------------------------ running


def _scratch_names(marks: str) -> str:
    """What the names of the scratch directories start with that a daemon with these marks makes
    (procs.py): which state directory it is for. Short, since the path of a socket that a
    program puts there may have about 100 characters."""
    return f"elam-{marks[:6]}-"


def make_scratch() -> Path:
    """A private directory for one run, owner-only."""
    names = _scratch_names(procs.own_marks())
    path = Path(os.path.realpath(tempfile.mkdtemp(prefix=names)))
    os.chmod(path, 0o700)
    return path


def left_scratch(marks: str) -> list[Path]:
    """The scratch directories of earlier daemons of a state directory, which were killed or
    crashed and could not remove them. To be asked before this one makes any."""
    found = []
    for path in Path(tempfile.gettempdir()).glob(_scratch_names(marks) + "*"):
        with contextlib.suppress(OSError):
            info = path.lstat()  # others can put something there by that name, a link too
            if stat.S_ISDIR(info.st_mode) and system.owns(info):
                found.append(path)
    return found


def remove_scratch(paths: Iterable[Path]) -> None:
    for path in paths:
        with contextlib.suppress(OSError):
            _remove_tree(path)


def _keep_caches(scratch: Path) -> None:
    """Remove all that a command left in its scratch directory but the caches."""
    with contextlib.suppress(OSError):
        with os.scandir(scratch) as found:
            left = [entry for entry in found if entry.name != CACHE]
        for entry in left:
            if entry.is_dir(follow_symlinks=False):
                _remove_tree(Path(entry.path))
            else:
                os.unlink(entry.path)


def _remove_tree(path: Path) -> None:
    """Remove the scratch directory, even where the command took its own permissions away."""

    def unlock(directory: str) -> None:
        with contextlib.suppress(OSError):
            os.chmod(directory, stat.S_IRWXU)
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        unlock(entry.path)

    if not os.path.lexists(path):
        return
    unlock(str(path))
    system.remove_tree(path)


def refuse_folder(folder: Path) -> None:
    """Refuse a folder no command should run in: not a directory, `/` or the home directory."""
    if not folder.is_dir():
        raise ElamError(f"not a directory: {folder}")
    if folder == Path(folder.anchor) or folder == Path.home().resolve():
        raise ElamError(f"refusing to run a command in {folder}; choose a project directory")


def _refuse_links(folder: Path) -> None:
    linked = linked_protected(folder)
    if linked:
        raise ElamError(
            f"{', '.join(linked)} in {folder} is a symbolic link; the sandbox cannot keep "
            "it read-only, so it will not run there"
        )


async def run(
    argv: Sequence[str],
    *,
    folder: Path | str,
    state_home: Path | str,
    env: Mapping[str, str],
    timeout: float,
    network: bool = False,
    unsandboxed: bool = False,
    max_output: int = DEFAULT_MAX_OUTPUT,
    scratch: Path | None = None,
) -> SandboxResult:
    """Run `argv` in `folder` inside the sandbox and say how it ended.

    The command is executed directly, never through a shell. Standard input is
    /dev/null and standard error is merged into standard output. Only the last
    `max_output` bytes are kept, and all of them are counted. On a timeout the
    process group is asked to stop, then made to. The scratch directory is removed on
    every way out; of one that is given (`make_scratch`), the caches stay for the next
    command that gets it, and the caller removes it. With no usable sandbox this raises,
    unless `unsandboxed` is set.
    """
    argv = [str(arg) for arg in argv]
    if not argv:
        raise ElamError("no command to run")
    real_folder = Path(os.path.realpath(check_path(folder)))
    refuse_folder(real_folder)
    check_path(state_home)
    info: SandboxInfo | None = None
    if not unsandboxed:
        _refuse_links(real_folder)
        info = await asyncio.to_thread(detect)
        if not info.usable or info.program is None or info.kind is None:
            hint = install_hint(info)
            raise ElamError(
                f"no usable sandbox: {info.why or 'none found'}" + (f"; {hint}" if hint else "")
            )
    given = scratch is not None
    scratch = scratch or make_scratch()
    try:
        (scratch / CACHE).mkdir(mode=0o700, exist_ok=True)
        spec = SandboxSpec(real_folder, scratch, Path(state_home), network)
        # Under bubblewrap the scratch directory is mounted at /tmp.
        bwrap = info is not None and info.kind == KIND_BWRAP
        inside = Path("/tmp") if bwrap else scratch
        full_env = {**env, "TMPDIR": str(inside), "XDG_CACHE_HOME": str(inside / CACHE)}
        # With the network it may fetch packages. Without, it reads those the person has, but
        # in the container of Windows, where it does not find them.
        if network or (info is not None and info.kind == KIND_MXC):
            full_env |= {name: str(inside / CACHE / its) for name, its in FETCHERS.items()}
        if system.WINDOWS:
            full_env |= {"TEMP": str(inside), "TMP": str(inside)}
        if info is None:
            full = system.direct(argv)
        else:
            assert info.kind is not None and info.program is not None
            full = _wrapped(info.kind, info.program, spec, argv, full_env, info.lists)
        result = await _execute(
            full,
            cwd=real_folder,
            env=full_env,
            timeout=timeout,
            max_output=max_output,
            kind=None if info is None else info.kind,
        )
        if result.sandbox == KIND_MXC and result.exit_code == MXC_FAILED:
            why = _mxc_error(result.output)
            if why:
                raise ElamError(f"the sandbox did not start the command: {why}")
        return result
    finally:
        if given:
            _keep_caches(scratch)
        else:
            _remove_tree(scratch)


async def _execute(
    argv: list[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout: float,
    max_output: int,
    kind: str | None,
) -> SandboxResult:
    started = time.monotonic()
    mark = procs.mark()
    start = asyncio.create_subprocess_exec(
        *argv,
        cwd=str(cwd),
        env={**env, **mark},
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        **system.own_group(),
    )
    try:
        proc, cancelled = await _in_hand(start)
    except OSError as exc:
        raise ElamError(f"could not start {argv[0]}: {exc.strerror or exc}") from None
    try:
        system.adopt(proc.pid)
    except OSError as exc:  # it could not be ended with its check, so it does not run
        proc.kill()
        raise ElamError(f"could not take charge of {argv[0]}: {exc.strerror or exc}") from None
    # What the command starts in groups of its own (a test's server, say) ends with it.
    seen: dict[int, str] = {}
    procs.started(proc.pid, "a check Elamness ran", seen, mark[procs.MARKER])
    watcher = asyncio.create_task(procs.watch(proc, seen, TREE_EVERY_SECONDS))
    kept = bytearray()
    counted = 0

    async def read() -> None:
        nonlocal counted
        stream = proc.stdout
        if stream is None:
            return
        while True:
            chunk = await stream.read(READ_CHUNK)
            if not chunk:
                return
            counted += len(chunk)
            kept.extend(chunk)
            if len(kept) > max_output:
                del kept[: len(kept) - max_output]

    reader = asyncio.create_task(read())
    timed_out = False
    swept = False
    try:
        if cancelled:
            raise asyncio.CancelledError
        deadline = started + timeout
        while proc.returncode is None and time.monotonic() < deadline:
            await asyncio.sleep(EXIT_POLL_SECONDS)
        if proc.returncode is None:
            timed_out = True
            await _end_groups(proc, seen, system.STOP)
            system.end_own_group(proc.pid, system.STOP)
            await _wait_exit(proc, GRACE_SECONDS)
        # Whatever the command left behind goes with it. That also lets go of the
        # output pipe such a process may still hold.
        system.end_own_group(proc.pid, system.STOP)
        if await _end_groups(proc, seen, system.STOP):
            await asyncio.sleep(1.0)
            await _end_groups(proc, seen, system.KILL)
        swept = True
        done, _ = await asyncio.wait({reader}, timeout=GRACE_SECONDS)
        if not done:
            system.end_own_group(proc.pid, system.KILL)
            await asyncio.wait({reader}, timeout=1.0)
    finally:
        watcher.cancel()
        if not swept:
            # Cancelled while it ran. The tree is read while the command still holds it
            # together; the cancel that brought us here goes on once this is done.
            sweep = asyncio.ensure_future(_end_groups(proc, seen, system.KILL))
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.shield(sweep)
        if proc.returncode is None:
            system.end_own_group(proc.pid, system.KILL)
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await asyncio.shield(_wait_exit(proc, GRACE_SECONDS))
        if not reader.done():
            reader.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.gather(reader, return_exceptions=True)
        _close_pipes(proc)
        procs.ended(proc.pid)
    returncode = proc.returncode if proc.returncode is not None else -system.KILL
    if timed_out:
        exit_code = 124
    elif returncode < 0:
        exit_code = 128 - returncode
    else:
        exit_code = returncode
    return SandboxResult(
        exit_code=exit_code,
        timed_out=timed_out,
        output=bytes(kept).decode("utf-8", "replace"),
        output_bytes=counted,
        cut=counted > len(kept),
        seconds=round(time.monotonic() - started, 3),
        sandbox=kind,
    )


async def _in_hand(
    start: Coroutine[Any, Any, asyncio.subprocess.Process],
) -> tuple[asyncio.subprocess.Process, bool]:
    """The process `start` makes, and whether a cancel came while it was being made. That
    cancel waits until there is a process to end: the command may have started programs
    already, and asyncio, cancelled here, ends none of them. Before Python 3.13 it even
    waits for them to end by themselves."""
    making = asyncio.ensure_future(start)
    cancelled = False
    while not making.done():
        try:
            await asyncio.wait({making})
        except asyncio.CancelledError:
            cancelled = True
    if cancelled and making.exception() is not None:
        raise asyncio.CancelledError
    return making.result(), cancelled


async def _end_groups(proc: asyncio.subprocess.Process, seen: dict[int, str], sig: int) -> int:
    alive = proc.returncode is None
    return await asyncio.to_thread(procs.end_groups, proc.pid, seen, sig, root_alive=alive)


async def _wait_exit(proc: asyncio.subprocess.Process, seconds: float) -> None:
    """Wait for the process itself to exit, not for its pipes (see sessions._exit_code)."""
    deadline = time.monotonic() + seconds
    while proc.returncode is None and time.monotonic() < deadline:
        await asyncio.sleep(EXIT_POLL_SECONDS)


def _close_pipes(proc: asyncio.subprocess.Process) -> None:
    transport = getattr(proc, "_transport", None)  # asyncio offers no public way to do this
    if transport is not None:
        transport.close()
