"""Run the daemon as a service the way docs/running.md says, on the system this runs on.

    python tools/try_service.py

For a CI machine only: it installs the service for the account it runs as, with the allowed
root and PATH changed as the page tells a person to, asks `elam status`, stops the daemon with
`elam stop`, starts it again and removes it.
`elam` must be on PATH, as `uv tool install` leaves it.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

PAGE = Path(__file__).resolve().parent.parent / "docs" / "running.md"


def section(heading: str) -> str:
    """What the page says under the heading that starts with HEADING."""
    return PAGE.read_text("utf-8").split(f"## {heading}", 1)[1].split("\n## ", 1)[0]


def example(heading: str, language: str) -> str:
    """The first block of LANGUAGE there."""
    return re.search(rf"```{language}\n(.*?)```", section(heading), re.S).group(1)  # type: ignore[union-attr]


def run(*words: str, check: bool = True) -> str:
    done = subprocess.run(words, capture_output=True, encoding="utf-8", errors="replace")
    if check and done.returncode:
        sys.exit(f"{' '.join(words)}: exit {done.returncode}\n{done.stdout}{done.stderr}")
    return done.stdout + done.stderr


def answers(root: Path) -> None:
    status = ""
    for _ in range(60):
        status = run("elam", "status", check=False)
        if "running on 127.0.0.1:7421" in status and str(root) in status:
            print(status)
            return
        time.sleep(0.5)
    sys.exit(f"the service did not answer\n{status}")


def starts_again(root: Path, heading: str, wait: float, *shell: str) -> None:
    """After `elam stop` the service stays stopped, and starts again the way the page says.
    WAIT is longer than the system leaves a service that failed before it starts it again."""
    print(run("elam", "stop"))
    time.sleep(wait)
    if "running on" in run("elam", "status", check=False):
        sys.exit("the service was started again by itself after elam stop")
    again = re.search(r"start it again after `elam stop`: `([^`]+)`", section(heading))
    run(*shell, again.group(1))  # type: ignore[union-attr]
    answers(root)


def main() -> int:
    if os.environ.get("CI") != "true":
        sys.exit("this installs a service for your account; it is meant for CI")
    home, elam = Path.home(), shutil.which("elam")
    assert elam, "elam must be on PATH"
    root = home / "code"
    root.mkdir(exist_ok=True)
    folder = str(Path(elam).parent)
    if sys.platform == "darwin":
        text = example("macOS", "xml").replace("/Users/YOU/.local/bin", folder)
        text = text.replace("/Users/YOU", str(home))
        file = home / "Library/LaunchAgents/elamness.daemon.plist"
        file.parent.mkdir(exist_ok=True)
        (home / "Library/Logs").mkdir(exist_ok=True)
        file.write_text(text, "utf-8")
        run("plutil", "-lint", str(file))
        run("launchctl", "bootstrap", f"gui/{os.getuid()}", str(file))
        answers(root)
        starts_again(root, "macOS", 15, "/bin/sh", "-c")
        run("launchctl", "bootout", f"gui/{os.getuid()}/elamness.daemon")
        file.unlink()
    elif sys.platform == "win32":
        script = "$ErrorActionPreference = 'Stop'\n" + example("Windows", "powershell")
        print(run("powershell", "-NoProfile", "-Command", script.replace("\nelam status", "")))
        answers(root)
        starts_again(root, "Windows", 75, "powershell", "-NoProfile", "-Command")
        run("powershell", "-NoProfile", "-Command", "Stop-ScheduledTask -TaskName elamness")
        remove = "Unregister-ScheduledTask -TaskName elamness -Confirm:$false"
        run("powershell", "-NoProfile", "-Command", remove)
    else:
        file = home / ".config/systemd/user/elamness.service"
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(example("Linux", "ini").replace("%h/.local/bin", folder), "utf-8")
        run("systemctl", "--user", "daemon-reload")
        run("systemctl", "--user", "enable", "--now", "elamness")
        answers(root)
        starts_again(root, "Linux", 5, "/bin/sh", "-c")
        run("systemctl", "--user", "disable", "--now", "elamness")
        file.unlink()
    for _ in range(40):
        if "running on" not in run("elam", "status", check=False):
            print("installed, answered and removed")
            return 0
        time.sleep(0.5)
    sys.exit("the daemon still answers after its service was removed")


if __name__ == "__main__":
    sys.exit(main())
