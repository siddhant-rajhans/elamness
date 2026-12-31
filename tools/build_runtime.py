"""Make the folder the Windows installer carries: a Python of its own with Elamness in it.

    uv run python tools/build_runtime.py desktop/src-tauri/runtime

It holds the Python that uv installs (a build that can be moved), Elamness and what it
depends on at the versions in uv.lock, and wxc-exec.exe from tools/build_mxc.py, which must
have been built before. Then:

    cd desktop && npx tauri build --config src-tauri/with-runtime.json
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

PYTHON = "3.13"
ROOT = Path(__file__).resolve().parent.parent
SANDBOX = ("wxc-exec.exe", "wxc-exec.exe.sends-nothing", "wxc-exec.LICENSE.md")
# What no part of the daemon uses.
LEAVE_OUT = (
    "include",
    "libs",
    "tcl",
    "Scripts",
    "share",
    "Lib/test",
    "Lib/idlelib",
    "Lib/tkinter",
    "Lib/turtledemo",
    "Lib/ensurepip",
    "Lib/lib2to3",
    "Lib/site-packages/pip",
)


def uv(*words: object, **more: str) -> None:
    subprocess.run(["uv", *map(str, words)], cwd=ROOT, check=True, env={**os.environ, **more})


def main() -> int:
    if sys.platform != "win32":
        sys.exit("this makes a Windows runtime, on Windows")
    target = Path(sys.argv[1]).resolve()
    sandbox = Path(os.environ["LOCALAPPDATA"]) / "Programs" / "elamness"
    missing = [name for name in SANDBOX if not (sandbox / name).is_file()]
    if missing:
        sys.exit(f"{missing} not in {sandbox}: run tools/build_mxc.py first")
    if target.exists():
        if not (target / "python.exe").is_file():
            sys.exit(f"{target} is there and is not a runtime")
        shutil.rmtree(target)
    with tempfile.TemporaryDirectory(prefix="elam-runtime-", ignore_cleanup_errors=True) as base:
        top = Path(base)
        # Into a folder of its own, so that this machine's own Pythons are left alone.
        uv("python", "install", PYTHON, "--install-dir", top / "python", "--no-bin")
        [found] = {path.resolve().parent for path in (top / "python").glob("cpython-*/python.exe")}
        shutil.copytree(found, target)
        python = target / "python.exe"
        needs, wheels = top / "needs.txt", top / "wheels"
        uv("export", "--quiet", "--locked", "--no-dev", "--no-emit-project", "-o", needs)
        uv("build", "--wheel", "-o", wheels)
        into = ("pip", "install", "--python", python, "--break-system-packages")
        uv(*into, "--require-hashes", "-r", needs)
        uv(*into, "--no-deps", next(wheels.glob("*.whl")))
    for name in LEAVE_OUT:
        shutil.rmtree(target / name, ignore_errors=True)
    for name in SANDBOX:
        shutil.copy2(sandbox / name, target / name)
    # THIRD-PARTY.txt says that these are here.
    infos = list((target / "Lib" / "site-packages").glob("*.dist-info"))
    without = [info.name for info in infos if not any((info / "licenses").glob("*"))]
    if without or not infos or not (target / "LICENSE.txt").is_file():
        sys.exit(f"no licence with {without or 'Python'}")
    # Compiled now and never checked again, so that running it writes nothing there. With -B,
    # or the modules this loads itself would be compiled in the usual way before it gets to them.
    for old in target.rglob("__pycache__"):
        shutil.rmtree(old)
    how = ("-q", "-j", "0", "--invalidation-mode", "unchecked-hash")
    subprocess.run([python, "-I", "-B", "-m", "compileall", *how, str(target / "Lib")], check=False)
    said = subprocess.run(
        [python, "-I", "-m", "elamness", "--version"], check=True, capture_output=True, text=True
    )
    size = sum(path.stat().st_size for path in target.rglob("*") if path.is_file())
    print(f"{said.stdout.strip()} in {target}, {size >> 20} MB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
