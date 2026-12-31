"""Install the Windows installer and use what it installed, the way a person would.

    python tools/try_installer.py desktop/src-tauri/target/release/bundle/nsis/*-setup.exe

For a machine nobody uses: it installs for this account, with this account's own state
folder, and removes it again. It checks that the installer brings all that Elamness needs,
that opening the app is enough to start it, that a check runs in the sandbox where Windows
has one, that installing over a running one works and keeps its log, that nothing is written
where the program is, and that removing it leaves the person's work. With `--from OLDER` it
begins with that installer, as a person who updates has it. With `--git` it also installs Git
the way the button does.
"""

from __future__ import annotations

import glob
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

LOCAL = Path(os.environ["LOCALAPPDATA"])
APP = LOCAL / "Programs" / "Elamness"
STATE = LOCAL / "elamness"
PYTHON = APP / "runtime" / "python.exe"
SYSTEM = Path(os.environ["SYSTEMROOT"])
# What a new Windows has: no Python, no uv, no git.
BARE = {
    **{k: v for k, v in os.environ.items() if not k.upper().startswith(("PYTHON", "UV_", "GIT"))},
    "PATH": os.pathsep.join([str(SYSTEM / "System32"), str(SYSTEM)]),
}


def need(true: object, what: str) -> None:
    print("ok    " if true else "FAILED", what, flush=True)
    if not true:
        for log in (LOCAL / "Elamness Logs").glob("*.log"):
            print(log, log.read_text("utf-8", "replace")[-4000:])
        sys.exit(1)


def until(true: Callable[[], object], seconds: float = 60) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if true():
            return True
        time.sleep(0.5)
    return False


def elam(*words: object) -> subprocess.CompletedProcess[str]:
    """`elam` as typed in a terminal: the .cmd beside the app."""
    argv = [str(APP / "elam.cmd"), *map(str, words)]
    return subprocess.run(
        argv, env=BARE, capture_output=True, encoding="utf-8", errors="replace", timeout=180
    )


def install(installer: str) -> None:
    subprocess.run([installer, "/S"], check=True, timeout=600, env=BARE)


def opened(argv: list[str], env: dict[str, str], report: Path) -> tuple[int, str]:
    """How the app ended and what it said. Through a file: the daemon it starts outlives it and
    keeps what the app was given, so the end of a pipe would never come."""
    words = report.with_suffix(".txt")
    with words.open("wb") as out:
        done = subprocess.run(argv, env=env, timeout=180, cwd=SYSTEM, stdout=out, stderr=out)
    return done.returncode, words.read_text("utf-8", "replace")


def open_app(report: Path) -> dict:
    """Open the app as the Start menu does; it looks at its own window and quits."""
    report.unlink(missing_ok=True)
    argv = [str(APP / "elamness-desktop.exe"), "--self-check", str(report)]
    ended, said = opened(argv, BARE, report)
    if not report.is_file():
        print(f"the app ended with {ended:#x} and no report", said)
        # What it depends on: the PATH it is given, or being the only one of its kind.
        for name, more, env in (
            ("with this machine's PATH", [], dict(os.environ)),
            ("told which daemon to follow", ["--home", str(STATE)], BARE),
        ):
            ended, said = opened([*argv, *more], env, report)
            print(name, f"{ended:#x}", report.is_file(), said)
            report.unlink(missing_ok=True)
        need(False, "the app opened")
    return json.loads(report.read_text("utf-8"))


def files() -> dict[str, int]:
    return {str(p): p.stat().st_mtime_ns for p in (APP / "runtime").rglob("*") if p.is_file()}


def running() -> bool:
    return elam("status").returncode == 0


def main() -> int:
    # With backslashes: the installer would read "/release/" in its own path as its option
    # /R, and open the app when it is done.
    [found] = glob.glob(sys.argv[1])
    installer = str(Path(found).resolve())
    older = installer
    if "--from" in sys.argv:
        older = str(Path(sys.argv[sys.argv.index("--from") + 1]).resolve(strict=True))
    need(not STATE.exists() and not APP.exists(), "nothing is installed yet")
    install(older)
    need(PYTHON.is_file() and (APP / "elam.cmd").is_file(), f"installed in {APP}")
    need(not STATE.exists(), "the program is not in the folder of the daemon's log and token")
    print(
        sum(1 for _ in files()), "files,", sum(Path(f).stat().st_size for f in files()) >> 20, "MB"
    )
    before = files()
    # After a failure the daemon is still there and holds a file in it.
    kept = tempfile.TemporaryDirectory("", "elam-try-", Path.home(), ignore_cleanup_errors=True)
    with kept as base:
        report, repo = Path(base) / "report.json", Path(base) / "my code"
        repo.mkdir()
        shown = open_app(report)
        print(json.dumps(shown)[:1500])
        need(shown["web_screen_up"], "opening the app was enough: the web screen came up")
        need(running(), "the daemon goes on after the app is closed")
        said = elam("status").stdout
        print(said)

        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        box = json.loads(elam("--json", "status").stdout)["health"]["sandbox"]
        wanted = sys.getwindowsversion().build >= 26200
        need(box["usable"] == wanted, f"the sandbox is usable where Windows has one: {box}")
        check = ["--check", "if exist done.txt (exit 0) else (exit 1)"]
        if not wanted:
            check.append("--check-unsandboxed")
        ran = elam("run", "mock", "-C", repo, *check, "!write done.txt yes\ndone")
        print(ran.stdout, ran.stderr)
        items = json.loads(elam("--json", "inbox").stdout)
        need(
            len(items) == 1 and items[0]["title"].startswith("check passed"),
            "a run's check passed, and its work waits for review",
        )
        need(files() == before, "running it wrote nothing where the program is")

        need(running(), "it is running when the next version is installed")
        install(installer)
        need(not running(), "the installer stopped the old one")
        shown = open_app(report)
        need(shown["inbox_open"] == 1, "the new one has the log: the work still waits")
        version = Path(installer).name.split("_")[1]
        need(version in elam("--version").stdout, f"it is version {version}")
        need(shown["licences"], "the app has the licences of what it holds")
        if "--git" in sys.argv:
            try_git()

        subprocess.run([str(APP / "uninstall.exe"), "/S"], check=True, env=BARE)
        need(until(lambda: not APP.exists()), "removing it leaves nothing of the program")
        need((STATE / "token").is_file(), "and keeps the person's log")
    return 0


def try_git() -> None:
    """The real download and the real installer, though this machine has a git already. So what
    counts is the installer's own log: that it finished, and where it put Git, which goes by
    the account."""
    code = (
        "import pathlib, platform, sys\n"
        "from elamness import setup, system\n"
        "wanted = setup.GIT_INSTALLERS[platform.machine()]\n"
        "target = pathlib.Path(sys.argv[1]) / wanted.name\n"
        "setup.fetch(wanted, target)\n"
        "setup._run([str(target), *setup.GIT_OPTIONS, '/LOG=' + sys.argv[1] + r'\\log.txt'])\n"
        "print(*system.windows._usual_places(), sep='\\n')\n"
    )
    began = time.monotonic()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as base:
        argv = [str(PYTHON), "-I", "-c", code, base]
        done = subprocess.run(argv, env=BARE, capture_output=True, text=True)
        log = Path(base) / "log.txt"
        said = log.read_text("utf-8-sig", "replace") if log.is_file() else ""
    print(done.stdout, done.stderr, f"{time.monotonic() - began:.0f} s")
    # It writes paths in their long form, with \\?\ in front.
    put = re.findall(r"Dest filename: (?:\\\\\?\\)?(.+\\cmd)\\git\.exe", said)
    ended = done.returncode == 0 and "Installation process succeeded" in said
    need(ended and put, f"Git was fetched, checked and installed: {put or said[-3000:]}")
    need(put[0] in done.stdout.splitlines(), "and is found without a new PATH")


if __name__ == "__main__":
    sys.exit(main())
