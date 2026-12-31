"""Start a built desktop app and check that it shows a real daemon's web screen.

    python tools/try_desktop.py PATH_TO_THE_BUILT_PROGRAM

A daemon of its own with one waiting item is started from the source tree, the app is told to
follow it and to check itself, and what its web view showed is compared with what is there.
Needs a display; `xvfb-run` gives one on a Linux machine without any.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import unquote

WINDOWS = os.name == "nt"


def page(text: str) -> dict:
    """What the page wrote about itself into its address."""
    return json.loads(unquote(text.removeprefix("selfcheck=")))


def ubuntu_licences(appimage: str) -> bool:
    """Whether the libraries packed into an AppImage have their licences with them, as
    THIRD-PARTY.txt says. WebKit's stands for all: nothing would be shown without it."""
    with tempfile.TemporaryDirectory(prefix="elam-app-") as folder:
        unpack = [appimage, "--appimage-extract", "usr/share/doc/*"]
        subprocess.run(unpack, cwd=folder, timeout=120, stdout=subprocess.DEVNULL)
        there = [path.parent.name for path in Path(folder).rglob("copyright")]
    print("licences of", len(there), "packages of Ubuntu")
    return any(name.startswith("libwebkit2gtk") for name in there)


def main() -> int:
    [program] = sys.argv[1:]
    with tempfile.TemporaryDirectory(prefix="elam-app-", ignore_cleanup_errors=True) as folder:
        top = Path(folder).resolve()
        work, state, report = top / "work", top / "state", top / "report.json"
        work.mkdir()
        elam = [sys.executable, "-m", "elamness", "--home", str(state)]
        daemon = subprocess.Popen(
            [*elam, "--port", "0", "daemon", "--allow-root", str(work)], stdin=subprocess.DEVNULL
        )
        try:
            deadline = time.monotonic() + 60
            while not (state / "daemon.json").exists() and time.monotonic() < deadline:
                time.sleep(0.2)
            time.sleep(1)
            asked = [*elam, "run", "mock", "-C", str(work), "!deny Deploy {}\ndone"]
            subprocess.run(asked, timeout=60, stdout=subprocess.DEVNULL)
            subprocess.run(
                [program, "--home", str(state), "--self-check", str(report)], timeout=120
            )
            found = json.loads(report.read_text("utf-8"))
        finally:
            daemon.terminate()
            daemon.wait(timeout=30)
    print(json.dumps(found, indent=2))
    shown, clicked = page(found["page"]), page(found["after_click"])
    wanted = {
        "the web screen came up": found["web_screen_up"],
        "it counts the waiting item": found["inbox_open"] == 1,
        "the page is Elamness, with no error": "Elamness" in shown["title"] and not shown["error"],
        "it shows the item with its buttons": shown["cards"] >= 1 and shown["buttons"],
        "room for window buttons only on a Mac": shown["desktop"] == (sys.platform == "darwin"),
        "a click shows the session": clicked["rows"] >= 1,
        "there is a tray icon": found.get("tray_title", "").startswith("Ok"),
        "it holds the licences of its parts": found["licences"],
    }
    if program.endswith(".AppImage"):
        path = str(Path(program).resolve())
        wanted["and those of the libraries it brings"] = ubuntu_licences(path)
    for what, true in wanted.items():
        print("ok    " if true else "FAILED", what)
    return 0 if all(wanted.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
