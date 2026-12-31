"""Windows: job objects, the TCP and process tables, and how a program is found.

A run lives in a job object of its own. It starts suspended, is put in the job, and only
then goes on, so whatever it starts itself is in the job too. A program it asks Windows
to start for it (through WMI or the Task Scheduler) is not, as launchd's are not on a
Mac. Ending the run ends the job, and a daemon that dies takes its runs with it. Windows
has no polite stop that reaches a program without a console of its own, so a stop is
always the hard one.

The functions that call Windows load its libraries when they are called, so that the rest
(reading tables, finding programs, writing paths) is tested on every system.
"""

from __future__ import annotations

import contextlib
import ctypes
import ipaddress
import os
import re
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Iterator
from ctypes import wintypes
from pathlib import Path
from typing import Any

STOP: int = signal.SIGTERM
KILL: int = signal.SIGTERM  # both end the job at once
STOP_SIGNALS: tuple[int, ...] = tuple(
    getattr(signal, name) for name in ("SIGTERM", "SIGBREAK") if hasattr(signal, name)
)
# Windows ends the daemon with its window, and the runs' jobs with the daemon.
WINDOW_CLOSED: int | None = None


def _system_directory() -> str:
    """Windows' own directory, which only an administrator can write to."""
    root = os.environ.get("SYSTEMROOT") or r"C:\Windows"
    return root + r"\System32"


# Git finds no hooks here, and no ordinary account can put any here. "/dev/null" would be
# a folder on the current drive, which any account may be able to make.
NO_HOOKS = _system_directory() + r"\elamness-no-hooks"

CREATE_SUSPENDED = 0x00000004
CREATE_NO_WINDOW = 0x08000000
PROCESS_TERMINATE = 0x0001
PROCESS_SET_QUOTA = 0x0100
PROCESS_SUSPEND_RESUME = 0x0800
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
JOB_LIMIT_KILL_ON_CLOSE = 0x00002000
JOB_EXTENDED_LIMITS = 9
PROCESS_TABLE = 5  # what to ask of the system: SystemProcessInformation
TABLE_TOO_SHORT = 0xC0000004  # STATUS_INFO_LENGTH_MISMATCH
AF_INET = 2
AF_INET6 = 23
TCP_TABLE_OWNER_PID_ALL = 5
TCP_ESTABLISHED = 5
ERROR_INSUFFICIENT_BUFFER = 122
ENDED_BY_ELAMNESS = 1
REPARSE_LINKS = (0xA0000003, 0xA000000C)  # a junction (mount point), a symbolic link


# Full control for Windows itself (SY), administrators (BA) and one account, for what is
# made inside too, and nothing taken over from the folder above. The account is named: the
# owner of what an elevated program makes can be the administrators' group, and the owner of
# what Codex's sandbox makes is an account of Codex's; the person would be shut out of both.
#
# Everyone with an account here (BU) may ask for the folder's own dates and attributes (LO),
# as anyone may on a Mac or on Linux, and for nothing in it. Codex's sandbox runs commands as
# accounts of its own, and PowerShell starts in C:\ instead of in a workspace when a folder
# above it may not even be asked about.
SEEN = "(A;;LO;;;BU)"
FULL = "(A;OICI;FA;;;{account})"
PRIVATE = f"D:P{SEEN}(A;OICI;FA;;;SY)(A;OICI;FA;;;BA){FULL}"
ACCESS_RULES = 0x00000004  # of what protects a file, who may do what (its DACL)
_ENTRY = re.compile(r"\([^()]*\)")
TOKEN_QUERY = 0x0008
TOKEN_USER = 1  # what to ask of a token: the account it is for


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", wintypes.BOOL),
    ]


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimits),
        ("IoInfo", ctypes.c_uint64 * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _ProcessInformation(ctypes.Structure):
    """The start of SYSTEM_PROCESS_INFORMATION. Windows' header leaves some of it unnamed, the
    times among them. psutil reads them the same way, and on Windows 11 they are what the
    documented calls say of every program that an ordinary account may ask about."""

    _fields_ = [
        ("NextEntryOffset", ctypes.c_uint32),
        ("NumberOfThreads", ctypes.c_uint32),
        ("WorkingSetPrivateSize", ctypes.c_uint64),
        ("HardFaultCount", ctypes.c_uint32),
        ("NumberOfThreadsHighWatermark", ctypes.c_uint32),
        ("CycleTime", ctypes.c_uint64),
        ("CreateTime", ctypes.c_uint64),
        ("UserTime", ctypes.c_uint64),
        ("KernelTime", ctypes.c_uint64),
        ("ImageNameLengths", ctypes.c_uint16 * 2),
        ("ImageName", ctypes.c_size_t),
        ("BasePriority", ctypes.c_int32),
        ("UniqueProcessId", ctypes.c_size_t),
        ("InheritedFromUniqueProcessId", ctypes.c_size_t),
        ("HandleCount", ctypes.c_uint32),
        ("SessionId", ctypes.c_uint32),
        ("UniqueProcessKey", ctypes.c_size_t),
        ("PeakVirtualSize", ctypes.c_size_t),
        ("VirtualSize", ctypes.c_size_t),
        ("PageFaultCount", ctypes.c_uint32),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
    ]


_libraries: dict[str, Any] = {}


def _library(name: str) -> Any:
    """kernel32, advapi32, iphlpapi or ntdll, from Windows' own directory, with the shape of
    each call Elamness makes: without it a 64-bit handle would be cut to 32 bits."""
    if name in _libraries:
        return _libraries[name]
    path = f"{_system_directory()}\\{name}.dll"
    lib = ctypes.WinDLL(path, use_last_error=True)  # type: ignore[attr-defined,unused-ignore]
    handle, dword, flag = wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL
    pointer = ctypes.c_void_p
    shapes: dict[str, dict[str, tuple[Any, list[Any]]]] = {
        "kernel32": {
            "CreateJobObjectW": (handle, [pointer, wintypes.LPCWSTR]),
            "SetInformationJobObject": (flag, [handle, ctypes.c_int, pointer, dword]),
            "AssignProcessToJobObject": (flag, [handle, handle]),
            "TerminateJobObject": (flag, [handle, wintypes.UINT]),
            "IsProcessInJob": (flag, [handle, handle, ctypes.POINTER(flag)]),
            "OpenProcess": (handle, [dword, flag, dword]),
            "CloseHandle": (flag, [handle]),
            "CreateDirectoryW": (flag, [wintypes.LPCWSTR, pointer]),
            "LocalFree": (pointer, [pointer]),
            "GetCurrentProcess": (handle, []),
        },
        "advapi32": {
            "OpenProcessToken": (flag, [handle, dword, ctypes.POINTER(handle)]),
            "GetTokenInformation": (
                flag,
                [handle, ctypes.c_int, pointer, dword, ctypes.POINTER(dword)],
            ),
            "ConvertSidToStringSidW": (flag, [pointer, ctypes.POINTER(pointer)]),
            "ConvertStringSecurityDescriptorToSecurityDescriptorW": (
                flag,
                [wintypes.LPCWSTR, dword, ctypes.POINTER(pointer), pointer],
            ),
            "ConvertSecurityDescriptorToStringSecurityDescriptorW": (
                flag,
                [pointer, dword, dword, ctypes.POINTER(pointer), pointer],
            ),
            "GetFileSecurityW": (
                flag,
                [wintypes.LPCWSTR, dword, pointer, dword, ctypes.POINTER(dword)],
            ),
            "SetFileSecurityW": (flag, [wintypes.LPCWSTR, dword, pointer]),
        },
        "ntdll": {
            "NtResumeProcess": (ctypes.c_long, [handle]),
            "NtQuerySystemInformation": (
                ctypes.c_long,
                [ctypes.c_int, pointer, dword, ctypes.POINTER(dword)],
            ),
        },
        "iphlpapi": {
            "GetExtendedTcpTable": (
                dword,
                [pointer, ctypes.POINTER(dword), flag, dword, ctypes.c_int, dword],
            )
        },
    }
    for function, (returns, takes) in shapes[name].items():
        call = getattr(lib, function)
        call.restype, call.argtypes = returns, takes
    _libraries[name] = lib
    return lib


def _failed(what: str) -> OSError:
    code = ctypes.get_last_error()  # type: ignore[attr-defined,unused-ignore]
    return OSError(code, f"{what} failed with Windows error {code}")


# ------------------------------------------------------------------ jobs

# The job of each program this daemon started and has not let go of, by pid.
_jobs: dict[int, int] = {}


def own_group() -> dict[str, Any]:
    """Arguments that start a program suspended and without a window. It does nothing
    until `adopt` has put it in a job."""
    return {"creationflags": CREATE_SUSPENDED | CREATE_NO_WINDOW}


def adopt(pid: int) -> None:
    """Put a program started with `own_group` in a job of its own, and let it go on.
    OSError when that fails: the caller ends it, since it could not be ended later."""
    kernel = _library("kernel32")
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise _failed("CreateJobObject")
    process = None
    try:
        limits = _ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = JOB_LIMIT_KILL_ON_CLOSE
        if not kernel.SetInformationJobObject(
            job, JOB_EXTENDED_LIMITS, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            raise _failed("SetInformationJobObject")
        process = kernel.OpenProcess(
            PROCESS_TERMINATE | PROCESS_SET_QUOTA | PROCESS_SUSPEND_RESUME, False, pid
        )
        if not process:
            raise _failed("OpenProcess")
        if not kernel.AssignProcessToJobObject(job, process):
            raise _failed("AssignProcessToJobObject")
        status = _library("ntdll").NtResumeProcess(process)
        if status < 0:
            raise OSError(0, f"NtResumeProcess failed with status {status & 0xFFFFFFFF:#x}")
    except OSError:
        kernel.CloseHandle(job)
        raise
    finally:
        if process:
            kernel.CloseHandle(process)
    release(pid)  # a job kept for an earlier program that had this pid
    _jobs[pid] = job


def release(pid: int) -> None:
    """Let go of a run's job. Whatever still runs in it ends."""
    job = _jobs.pop(pid, None)
    if job is not None:
        _library("kernel32").CloseHandle(job)


def end_own_group(pid: int, sig: int) -> None:
    """End a program started with `own_group` and everything it started."""
    job = _jobs.get(pid)
    if job is not None:
        _library("kernel32").TerminateJobObject(job, ENDED_BY_ELAMNESS)


def end_group(group: int, sig: int) -> None:
    """Nothing: there are no process groups here, and the job holds the whole tree."""


def holds(root: int, pid: int) -> bool:
    """Whether `pid` runs in the job of the program `root`."""
    job = _jobs.get(root)
    if job is None:
        return False
    kernel = _library("kernel32")
    process = kernel.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not process:
        return False
    try:
        inside = wintypes.BOOL(False)
        return bool(kernel.IsProcessInJob(process, job, ctypes.byref(inside)) and inside.value)
    finally:
        kernel.CloseHandle(process)


# ---------------------------------------------------------------- tables


Process = tuple[int, int, float, int]


def processes() -> dict[int, Process] | None:
    """Every process by pid: its parent, when it started, the CPU seconds it used and the
    bytes it holds. None if the table could not be read.

    Windows gives all of it in one answer, and for every process. Asking each one instead
    says nothing of Windows' own, which an ordinary account may not open, nor of one that
    ended meanwhile; and without its start nobody can say who is not its parent."""
    ask = _library("ntdll").NtQuerySystemInformation
    size = 1024 * 1024
    for _ in range(5):  # it can grow between two calls
        buffer, needed = ctypes.create_string_buffer(size), wintypes.DWORD(0)
        status = ask(PROCESS_TABLE, buffer, size, ctypes.byref(needed)) & 0xFFFFFFFF
        if status == 0:
            return real_parents(read_processes(buffer.raw)) or None
        if status != TABLE_TOO_SHORT:
            return None
        size = needed.value + 64 * 1024
    return None


def read_processes(raw: bytes) -> dict[int, Process]:
    """A table as Windows writes it: one entry per process, each with the way to the next."""
    found: dict[int, Process] = {}
    at = 0
    while True:
        one = _ProcessInformation.from_buffer_copy(raw, at)
        cpu = (one.UserTime + one.KernelTime) / 10_000_000  # counted in 100 ns
        parent, started = one.InheritedFromUniqueProcessId, one.CreateTime
        found[one.UniqueProcessId] = (parent, started, cpu, one.WorkingSetSize)
        if not one.NextEntryOffset:
            return found
        at += one.NextEntryOffset


def real_parents(found: dict[int, Process]) -> dict[int, Process]:
    """The same table without parents that are not: Windows keeps the pid of a parent that
    has gone, and a later program can have it by now. A parent started first."""
    kept = {}
    for pid, (parent, started, cpu, memory) in found.items():
        above = found.get(parent)
        if above is None or (started and above[1] > started):
            parent = 0
        kept[pid] = (parent, started, cpu, memory)
    return kept


Connection = tuple[int, tuple[str, int], tuple[str, int], bool]


def connections() -> list[Connection] | None:
    """Every TCP socket: its process, its own end, the other end, and whether it is
    established. None if a table could not be read. The daemon listens on IPv4 only, but a
    client may reach that through an IPv6 socket, which only the other table lists."""
    found: list[Connection] = []
    for family in (AF_INET, AF_INET6):
        raw = _connection_table(family)
        if raw is None:
            return None
        found += read_connections(raw, family)
    return found


def _connection_table(family: int) -> bytes | None:
    call = _library("iphlpapi").GetExtendedTcpTable
    size = wintypes.DWORD(0)
    code = call(None, ctypes.byref(size), False, family, TCP_TABLE_OWNER_PID_ALL, 0)
    for _ in range(5):  # it can grow between two calls
        if code != ERROR_INSUFFICIENT_BUFFER:
            return None
        size = wintypes.DWORD(size.value + 4096)
        buffer = ctypes.create_string_buffer(size.value)
        code = call(buffer, ctypes.byref(size), False, family, TCP_TABLE_OWNER_PID_ALL, 0)
        if code == 0:
            return buffer.raw
    return None


def read_connections(raw: bytes, family: int = AF_INET) -> list[Connection]:
    """A count, then one row per socket. MIB_TCPTABLE_OWNER_PID: state, address, port,
    address, port, pid. MIB_TCP6TABLE_OWNER_PID: address, scope, port, address, scope,
    port, state, pid."""
    (count,) = struct.unpack_from("<I", raw)
    found: list[Connection] = []
    for index in range(count):
        if family == AF_INET:
            state, here, here_port, there, there_port, pid = struct.unpack_from(
                "<I4sI4sII", raw, 4 + index * 24
            )
        else:
            here, _, here_port, there, _, there_port, state, pid = struct.unpack_from(
                "<16sII16sIIII", raw, 4 + index * 56
            )
        ends = [
            (_address(address), _port(port))
            for address, port in ((here, here_port), (there, there_port))
        ]
        found.append((pid, ends[0], ends[1], state == TCP_ESTABLISHED))
    return found


def _address(raw: bytes) -> str:
    """An address as text; one that is IPv4 inside IPv6 is written as IPv4."""
    address = ipaddress.ip_address(raw)
    mapped = getattr(address, "ipv4_mapped", None)
    return str(mapped or address)


def _port(value: int) -> int:
    """A port as the table holds it: network byte order in the low two bytes."""
    return ((value & 0xFF) << 8) | ((value >> 8) & 0xFF)


# -------------------------------------------------------------- programs

# The line npm writes in the .cmd file it puts on PATH for a package's program.
_SHIM = re.compile(r'"%(?:~dp0|dp0%)\\([^"%\r\n]+\.(?:exe|js|cjs|mjs))"\s+%\*', re.IGNORECASE)


def _saved_path() -> list[str]:
    """What the machine's and the account's PATH are now. A program keeps the one it was
    started with, and an installer changes only these."""
    found: list[str] = []
    if sys.platform == "win32":
        import winreg

        machine = r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"
        for root, key in (
            (winreg.HKEY_LOCAL_MACHINE, machine),
            (winreg.HKEY_CURRENT_USER, "Environment"),
        ):
            with contextlib.suppress(OSError), winreg.OpenKey(root, key) as opened:
                value = winreg.QueryValueEx(opened, "Path")[0]
                found += winreg.ExpandEnvironmentStrings(str(value)).split(os.pathsep)
    return found


def _usual_places() -> list[str]:
    """Where Git for Windows, Claude Code and Codex put themselves. Claude Code's installer
    leaves PATH to the person, and Git's can be told to."""
    places = [
        (os.environ.get("PROGRAMFILES"), r"Git\cmd"),
        (os.environ.get("LOCALAPPDATA"), r"Programs\Git\cmd"),
        (os.environ.get("USERPROFILE"), r".local\bin"),
        (os.environ.get("LOCALAPPDATA"), r"Programs\OpenAI\Codex\bin"),
    ]
    found = [os.path.join(base, rest) for base, rest in places if base]
    return [place for place in found if os.path.isdir(place)]


def search_path() -> str:
    """The PATH agents get: the daemon's own first, then what was saved since it started,
    so that a program installed meanwhile is found without starting the daemon again."""
    kept: dict[str, str] = {}
    for part in (
        *os.environ.get("PATH", "").split(os.pathsep),
        *_saved_path(),
        *_usual_places(),
    ):
        if part.strip():
            kept.setdefault(os.path.normcase(part.strip().strip('"').rstrip("\\/")), part)
    return os.pathsep.join(kept.values())


def _folders() -> list[str]:
    """PATH's folders that are absolute. Windows and Python would also look in the current
    folder, where a repository could hold a git.exe of its own."""
    here = os.path.normcase(os.getcwd())
    parts = [part.strip().strip('"') for part in search_path().split(os.pathsep)]
    return [part for part in parts if os.path.isabs(part) and os.path.normcase(part) != here]


def find(name: str, folders: Iterable[str]) -> list[str] | None:
    """The words that start `name`: an .exe, or what an npm .cmd file would start. The
    .cmd itself is never run: cmd.exe would read an allow rule or a model name as syntax."""
    if os.path.dirname(name):
        places = [name] if os.path.isabs(name) else []
    else:
        places = [os.path.join(folder, name) for folder in folders]
    for place in places:
        stem = place[:-4] if place.lower().endswith((".exe", ".cmd")) else place
        if os.path.isfile(stem + ".exe"):
            return [stem + ".exe"]
        if os.path.isfile(stem + ".cmd"):
            words = _behind_shim(stem + ".cmd", folders)
            if words is not None:
                return words
    return None


def _behind_shim(path: str, folders: Iterable[str]) -> list[str] | None:
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    named = _SHIM.search(text)
    if named is None:
        return None
    target = os.path.join(os.path.dirname(path), *named.group(1).split("\\"))
    if not os.path.isfile(target):
        return None
    if target.lower().endswith(".exe"):
        return [target]
    beside = os.path.join(os.path.dirname(path), "node.exe")
    node = [beside] if os.path.isfile(beside) else find("node", folders)
    return None if node is None else [*node, target]


def command(name: str) -> list[str] | None:
    """The words that start an agent's CLI, or None when it is not installed."""
    return find(name, _folders())


def git() -> list[str]:
    """The words every git command starts with. When there is no git, a path that does not
    exist, never the bare name: Windows would look for that in the current folder. A
    workspace's paths can be longer than the 260 characters git keeps to by itself."""
    found = command("git") or [f"{_system_directory()}\\git-was-not-found.exe"]
    return [*found, "-c", "core.longpaths=true"]


# ----------------------------------------------------------------- files


def lock(fd: int) -> None:
    """Hold the file for this process, or OSError when another one does."""
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)


def is_link(path: Path | str) -> bool:
    """True for a symbolic link and for a junction, which any account can make."""
    try:
        found = os.lstat(path)
    except OSError:
        return False
    tag = getattr(found, "st_reparse_tag", 0)
    return stat.S_ISLNK(found.st_mode) or tag in REPARSE_LINKS


def owns(info: os.stat_result) -> bool:
    """Every account has a temporary folder of its own here."""
    return True


def only_in_cloud(info: os.stat_result) -> bool:
    """True for a file whose content is not on this disk, so that reading it would download
    it: OneDrive's online-only files, marked offline or as recalled when opened or read."""
    return bool(getattr(info, "st_file_attributes", 0) & (0x1000 | 0x4_0000 | 0x40_0000))


def remove_tree(path: Path | str) -> None:
    """Remove a directory Elamness made, whatever is left of it. Git writes its objects
    read-only, and Windows does not remove a read-only file."""

    def again(retry: Callable[[str], object], failed: str, _why: object) -> None:
        with contextlib.suppress(OSError):
            os.chmod(failed, stat.S_IWRITE | stat.S_IREAD)
            retry(failed)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=again)
    else:
        shutil.rmtree(path, onerror=again)


def replace(fresh: Path, path: Path) -> None:
    """Put a file in the place of another, in one step. Windows refuses that while another
    program has either of them open, as a virus scanner has what was just written, so it is
    tried again for up to two seconds."""
    for wait in (0.02, 0.05, 0.1, 0.2, 0.4, 0.6, 0.6):
        with contextlib.suppress(PermissionError):
            os.replace(fresh, path)
            return
        time.sleep(wait)
    os.replace(fresh, path)


def absolute(text: str) -> bool:
    """True when `text`, joined to a folder, could leave it: a leading slash of either
    kind, or a drive or a file's second stream, which both need a colon."""
    return text.startswith(("/", "\\")) or ":" in text


# ES_CONTINUOUS and ES_SYSTEM_REQUIRED: no idle sleep, though the screen may go dark, until
# this thread ends. The call returns 0 when Windows refuses.
STAY_AWAKE = (
    "import ctypes, sys, time\n"
    "if not ctypes.windll.kernel32.SetThreadExecutionState(0x80000001):\n"
    "    sys.exit(1)\n"
    "while True:\n"
    "    time.sleep(3600)\n"
)


# What reads the line of a check. checking.argv is the only place that uses it. Git for
# Windows' sh does not start inside the sandbox: its runtime needs objects outside it. /d
# leaves out commands a person set to run in every cmd.exe, and with /s everything between
# the first quote and the last is the line, as it was written.
SHELL: tuple[str, ...] = (_system_directory() + r"\cmd.exe", "/d", "/s", "/c")
# Starts a program with a command line that is already written.
START_LINE = "import subprocess, sys; sys.exit(subprocess.call(sys.argv[1]))"
DRIVE_FIXED = 3


def command_line(argv: list[str]) -> str:
    """The one line Windows gives a program for its words. cmd.exe does not read the
    quoting other programs do, so its line goes in unchanged."""
    if tuple(argv[:-1]) == SHELL:
        return f'"{SHELL[0]}" /d /s /c "{argv[-1]}"'
    return subprocess.list2cmdline(argv)


def direct(argv: list[str]) -> list[str]:
    """What starts exactly these words. asyncio would quote a line for cmd.exe the way
    other programs read it, so a program between them passes it on as written."""
    if tuple(argv[:-1]) == SHELL:
        return [sys.executable, "-I", "-c", START_LINE, command_line(argv)]
    return argv


def top_folders() -> list[str]:
    """The folders at the top of each fixed drive, without junctions and links. The
    sandbox must be told what may be read, and a drive itself would not include them."""
    kernel = _library("kernel32")
    found = []
    for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        root = f"{letter}:\\"
        if kernel.GetDriveTypeW(root) != DRIVE_FIXED:
            continue
        with contextlib.suppress(OSError), os.scandir(root) as entries:
            for entry in entries:
                with contextlib.suppress(OSError):
                    if entry.is_dir(follow_symlinks=False) and not is_link(entry.path):
                        found.append(entry.path)
    return sorted(found)


def stay_awake(pid: int) -> list[str] | None:
    """A command that keeps the computer from idle sleep while it runs. It is in a job of
    this process, so it ends with it."""
    return [sys.executable, "-I", "-c", STAY_AWAKE]


def names(text: str, path: str) -> bool:
    """Whether a call or a rule, written as text, names a path. The same file can be
    written with either slash, in any case, with its backslashes doubled as JSON does, and
    as /c/... in a rule."""
    plain = re.sub(r"[\\/]+", "/", text).casefold()
    drive = re.sub(r"[\\/]+", "/", path).casefold()
    return drive in plain or rule_path(path).casefold() in plain


def _account() -> str:
    """The identifier (S-1-5-...) of the account this process runs as."""
    kernel, advapi = _library("kernel32"), _library("advapi32")
    token = wintypes.HANDLE()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)):
        raise _failed("OpenProcessToken")
    try:
        # A TOKEN_USER: a pointer to the identifier, which follows it in the same buffer.
        buffer = (ctypes.c_void_p * 64)()
        size = wintypes.DWORD()
        if not advapi.GetTokenInformation(
            token, TOKEN_USER, buffer, ctypes.sizeof(buffer), ctypes.byref(size)
        ):
            raise _failed("GetTokenInformation")
        text = ctypes.c_void_p()
        if not advapi.ConvertSidToStringSidW(buffer[0], ctypes.byref(text)):
            raise _failed("ConvertSidToStringSid")
        try:
            return ctypes.wstring_at(text.value or 0)
        finally:
            kernel.LocalFree(text)
    finally:
        kernel.CloseHandle(token)


@contextlib.contextmanager
def _descriptor(rules: str) -> Iterator[ctypes.c_void_p]:
    """Access rules written as text (SDDL), in the form Windows takes."""
    kernel, advapi = _library("kernel32"), _library("advapi32")
    made = ctypes.c_void_p()
    if not advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        rules, 1, ctypes.byref(made), None
    ):
        raise _failed("ConvertStringSecurityDescriptorToSecurityDescriptor")
    try:
        yield made
    finally:
        kernel.LocalFree(made)


def _as_text(descriptor: Any) -> str:
    text = ctypes.c_void_p()
    if not _library("advapi32").ConvertSecurityDescriptorToStringSecurityDescriptorW(
        descriptor, 1, ACCESS_RULES, ctypes.byref(text), None
    ):
        raise _failed("ConvertSecurityDescriptorToStringSecurityDescriptor")
    try:
        return ctypes.wstring_at(text.value or 0)
    finally:
        _library("kernel32").LocalFree(text)


def access_rules(path: Path) -> str:
    """Who may do what with a file or a folder, as Windows writes it (SDDL)."""
    advapi, size = _library("advapi32"), wintypes.DWORD()
    advapi.GetFileSecurityW(str(path), ACCESS_RULES, None, 0, ctypes.byref(size))
    held = ctypes.create_string_buffer(size.value)
    if not advapi.GetFileSecurityW(str(path), ACCESS_RULES, held, size, ctypes.byref(size)):
        raise _failed("GetFileSecurity")
    return _as_text(held)


def with_entries(rules: str, needed: str) -> str:
    """The same access rules, with each needed entry whose account has none there yet. They
    go first, where a folder's own entries stand before those it took over from the folder
    above. Rules that are empty, or refuse someone something, are left as they are: they are
    somebody's own work, and an entry before a refusal would undo it."""
    head, opened, entries = rules.partition("(")
    if not opened or "(D;" in rules:
        return rules
    missing = [each for each in _ENTRY.findall(needed) if each[each.rindex(";") :] not in rules]
    if not missing:
        return rules
    if "AI" in head and "AR" not in head:
        head = head.replace("AI", "ARAI")  # without this Windows drops the AI when it is set
    return head + "".join(missing) + opened + entries


def private_directory(path: Path) -> None:
    """Make a directory only this account, Windows and its administrators can open (see
    PRIVATE). Python's own mkdir does so only from some versions on, and names no account.
    One that is there already keeps the rules it has, and gets the entries that an earlier
    version of Elamness did not write."""
    if path.is_dir():
        with contextlib.suppress(OSError):  # a disk that keeps no access rules refuses no one
            _complete(path)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with _descriptor(PRIVATE.format(account=_account())) as descriptor:
        rules = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), descriptor, False)
        made = _library("kernel32").CreateDirectoryW(str(path), ctypes.byref(rules))
        if not made and not path.is_dir():
            raise _failed("CreateDirectory")


def _complete(path: Path) -> None:
    # Read back as Windows writes them: it has names of its own for some accounts.
    with _descriptor("D:" + SEEN + FULL.format(account=_account())) as descriptor:
        needed = _as_text(descriptor)
    rules = access_rules(path)
    fuller = with_entries(rules, needed)
    if fuller == rules:
        return
    with _descriptor(fuller) as descriptor:
        if not _library("advapi32").SetFileSecurityW(str(path), ACCESS_RULES, descriptor):
            raise _failed("SetFileSecurity")


def rule_path(path: str) -> str:
    r"""A path as Claude Code matches it in a rule: C:\a\b is /c/a/b. A share (\\host\x)
    is left as it is, and so is refused: its backslashes mean a pattern in a rule."""
    if path.startswith(("\\\\", "//")):
        return path
    slashed = path.replace("\\", "/")
    if re.match(r"[A-Za-z]:/", slashed):
        return f"/{slashed[0].lower()}{slashed[2:]}"
    return path if ":" in path else slashed


def reserve_port(sock: socket.socket) -> None:
    """Keep the port to this daemon. SO_REUSEADDR here would let another program listen on
    it at the same time and be sent the token."""
    exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", -5)
    sock.setsockopt(socket.SOL_SOCKET, exclusive, 1)
