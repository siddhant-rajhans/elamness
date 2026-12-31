"""Build wxc-exec.exe, the sandbox Elamness uses for checks on Windows, from source.

    python tools/build_mxc.py [FOLDER]

It is Microsoft's MXC (github.com/microsoft/mxc, MIT), at the one commit named below. The
builds Microsoft releases send it diagnostic events that cannot be switched off. MXC's own
documentation says how to build without that, and this script does it, then reads the
build's output to be sure. Needs git and rustup, and Visual Studio's C++ build tools.
FOLDER, where wxc-exec.exe is put, is %LOCALAPPDATA%\\Programs\\elamness by default.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPOSITORY = "https://github.com/microsoft/mxc"
VERSION = "v1.3.0"
COMMIT = "6ed7dd96129b1acce9abcf612a353e5ef93cf20c"


def run(*words: str, cwd: Path, env: dict[str, str] | None = None) -> str:
    done = subprocess.run(words, cwd=cwd, env=env, stdout=subprocess.PIPE, text=True)
    if done.returncode:
        sys.exit(f"{' '.join(words)}: exit {done.returncode}")
    return done.stdout.strip()


def sends_nothing(target: Path) -> bool:
    """Whether the build script says no telemetry component was used: a build with one
    names it as a file to watch, and names the group its events are sent under."""
    said = [path.read_text("utf-8", "replace") for path in target.glob("build/mxc-sdk-*/output")]
    return bool(said) and not any("mxc_telemetry.dll" in text for text in said)


def main() -> int:
    if sys.platform != "win32":
        sys.exit("this builds a Windows program, on Windows")
    default = Path(os.environ["LOCALAPPDATA"]) / "Programs" / "elamness"
    folder = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else default
    with tempfile.TemporaryDirectory(prefix="mxc-", ignore_cleanup_errors=True) as base:
        source = Path(base) / "mxc"
        source.mkdir()
        run("git", "init", "-q", cwd=source)
        run("git", "fetch", "-q", "--depth", "1", REPOSITORY, COMMIT, cwd=source)
        run("git", "-c", "core.longpaths=true", "checkout", "-q", "FETCH_HEAD", cwd=source)
        if run("git", "rev-parse", "HEAD", cwd=source) != COMMIT:
            sys.exit("that is not the commit this script names")
        env = {**os.environ, "MXC_TELEMETRY_COMPONENT_PATH": ""}
        build = ("cargo", "build", "--locked", "--release", "-p", "wxc", "--bin", "wxc-exec")
        run(*build, cwd=source / "src", env=env)
        target = source / "src" / "target" / "release"
        if not sends_nothing(target):
            sys.exit("this build may send diagnostic events to Microsoft; it is not installed")
        folder.mkdir(parents=True, exist_ok=True)
        built = folder / "wxc-exec.exe"
        shutil.copy2(target / "wxc-exec.exe", built)
        # Its licence asks to go with every copy, and the installer carries one.
        shutil.copy2(source / "LICENSE.md", folder / "wxc-exec.LICENSE.md")
        # Elamness starts no other build: to ask a program whether it sends events is to
        # start it, and it would have sent some by then.
        mark = folder / "wxc-exec.exe.sends-nothing"
        mark.write_text(hashlib.sha256(built.read_bytes()).hexdigest() + "\n", "utf-8")
    print(f"MXC {VERSION}, without telemetry: {folder / 'wxc-exec.exe'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
