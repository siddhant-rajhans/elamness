"""What a person still needs before their first run, and Git for the one system without it.

Windows brings no git, and Elamness and the agents both need one. When the person asks for
it on the web screen, the installer Git for Windows publishes is fetched, compared with the
hash written here, and run. Nothing else in Elamness reaches the network, and nothing here
does unless it is asked.
"""

from __future__ import annotations

import hashlib
import platform
import subprocess
import tempfile
import threading
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import gitinfo, system
from .agents.env import child_env
from .errors import ElamError


@dataclass(frozen=True)
class Download:
    name: str
    size: int
    sha256: str

    @property
    def url(self) -> str:
        return f"{GIT_RELEASES}/{GIT_TAG}/{self.name}"


# The version, the sizes and the hashes change together, read from the release's own page.
GIT_RELEASES = "https://github.com/git-for-windows/git/releases/download"
GIT_TAG = "v2.56.1.windows.2"
GIT_INSTALLERS = {
    "AMD64": Download(
        "Git-2.56.1.2-64-bit.exe",
        75244576,
        "4666c08263a3d9e2b2631cc27a4b4b4fac67ce9815470b8fe10219dc09bd8b1f",
    ),
    "ARM64": Download(
        "Git-2.56.1.2-arm64.exe",
        72881112,
        "5ff5bb442ad5cfead030b4a3e490dc7e7d74b83f3a6b1ed85c8e66529c36cbff",
    ),
}
# With a window that shows how far it is and asks nothing. Who gets Git is not ours to choose:
# the installer has Windows ask an administrator, and then installs it for everyone on the
# computer; any other account gets it for itself alone.
GIT_OPTIONS = ("/SILENT", "/NORESTART", "/SUPPRESSMSGBOXES", "/NOCANCEL", "/SP-")
INSTALL_TIMEOUT = 900
# Shown to the person, who runs it in a terminal; Elamness does not.
CLAUDE_INSTALL = (
    "irm https://claude.ai/install.ps1 | iex"
    if system.WINDOWS
    else "curl -fsSL https://claude.ai/install.sh | bash"
)

_installing = threading.Lock()


def found() -> dict[str, Any]:
    """Git's version, or None, and whether Elamness can install it here."""
    version = gitinfo.version()
    offered = version is None and system.WINDOWS and platform.machine() in GIT_INSTALLERS
    return {
        "git": {"version": version, "can_install": offered},
        "claude_install": CLAUDE_INSTALL,
    }


def install_git() -> None:
    """Fetch Git for Windows, check it and install it. Takes a minute or two."""
    if not system.WINDOWS:
        raise ElamError("Elamness installs Git on Windows only")
    wanted = GIT_INSTALLERS.get(platform.machine())
    if wanted is None:
        raise ElamError("there is no Git for Windows installer for this kind of computer")
    if not _installing.acquire(blocking=False):
        raise ElamError("Git is being installed already")
    try:
        if gitinfo.version() is not None:
            return
        with tempfile.TemporaryDirectory(prefix="elam-git-", ignore_cleanup_errors=True) as base:
            installer = Path(base) / wanted.name
            fetch(wanted, installer)
            _run([str(installer), *GIT_OPTIONS])
        if gitinfo.version() is None:
            raise ElamError("the Git installer ended, but no git was found afterwards")
    finally:
        _installing.release()


def fetch(wanted: Download, target: Path) -> None:
    """Write the download to `target`, or raise and leave nothing there."""
    digest, size = hashlib.sha256(), 0
    try:
        with urllib.request.urlopen(wanted.url, timeout=60) as answer, target.open("xb") as file:
            while size <= wanted.size and (chunk := answer.read(1 << 20)):
                digest.update(chunk)
                size += len(chunk)
                file.write(chunk)
    except OSError as exc:
        target.unlink(missing_ok=True)
        raise ElamError(f"Git could not be downloaded: {exc}") from exc
    if (size, digest.hexdigest()) != (wanted.size, wanted.sha256):
        target.unlink(missing_ok=True)
        raise ElamError("the download is not the Git installer Elamness knows; it was not run")


def _run(argv: list[str]) -> None:
    try:
        done = subprocess.run(
            argv,
            env=child_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=INSTALL_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ElamError("the Git installer did not end in time") from exc
    except OSError as exc:
        raise ElamError(f"the Git installer could not be started: {exc}") from exc
    if done.returncode != 0:
        raise ElamError(f"the Git installer ended with {done.returncode}; Git is not installed")
