"""The free demo: one small task in a practice project of Elamness's own.

It is how a person meets Elamness before any agent of theirs works: a run, the change it
brings back, and the decision. It never takes place in a project of the person's, because
it changes a file there. The practice project is a git repository, like most projects.

The project has a test, and the run a check. The script that plays the agent breaks that
test with its first try and says it is done, so the person sees what Elamness is for: the
check fails, the work goes back, and a better one comes.
"""

from __future__ import annotations

import asyncio
import shlex
import sys
from pathlib import Path
from typing import Any

from . import gitinfo, sandbox, system
from .agents.mock_agent import DEMO_FILE, DEMO_OLD, DEMO_TASK, DEMO_TEST
from .errors import ElamError
from .events import new_id
from .sessions import SessionManager

NAME = "practice-project"  # what the screen calls it
FILES = {
    "README.md": (
        "# Practice project\n\n"
        "Elamness made this folder for its free demo run. Nothing in it is yours, "
        "and you can delete it.\n"
    ),
    # It may be called without a name, and the test says what it answers then.
    DEMO_FILE: f"def greet(name=None):\n    {DEMO_OLD}\n",
    DEMO_TEST: (
        "import unittest\n\nfrom greet import greet\n\n\n"
        "class GreetTest(unittest.TestCase):\n"
        "    def test_without_a_name(self):\n"
        '        self.assertEqual(greet(), "Hello!")\n'
    ),
}


def check() -> dict[str, Any]:
    """The demo's check. It runs the Python that Elamness itself runs on, since the person
    may have no other. Where no sandbox can start, and on Windows so far, it does without
    one: all it runs is Elamness's own, the project, its test and what the script writes."""
    python = f'"{sys.executable}"' if system.WINDOWS else shlex.quote(sys.executable)
    boxed = not system.WINDOWS and sandbox.detect().usable
    return {"command": f"{python} -B -m unittest -q", "unsandboxed": not boxed}


async def start(sessions: SessionManager, workspaces: Path) -> str:
    """Make a practice project under `workspaces`, where agents may run and which the folder
    list never shows, and start the demo in it. Returns the run's id. Every demo gets a
    project of its own, so one that was accepted, or left half done, is never in the way."""
    folder = workspaces / new_id("demo") / NAME
    checked = await asyncio.to_thread(check)
    try:
        await asyncio.to_thread(_make, folder)
        return sessions.start(harness="mock", prompt=DEMO_TASK, cwd=folder, check=checked)
    except ElamError:
        await asyncio.to_thread(system.remove_tree, folder.parent)
        raise


def _make(folder: Path) -> None:
    try:
        folder.mkdir(parents=True, mode=0o700)
        _git(folder, "init", "--quiet", "--template=")
        # The files stay as they are written, whatever the person's git does to line ends.
        attributes = folder / ".git" / "info" / "attributes"
        attributes.parent.mkdir(exist_ok=True)
        attributes.write_text("* -text\n", encoding="utf-8")
        for name, text in FILES.items():
            (folder / name).write_text(text, encoding="utf-8", newline="\n")
    except OSError as exc:
        raise ElamError(f"the practice project could not be made: {exc}") from exc
    _git(folder, "add", "--force", "--", *FILES)
    _git(folder, "commit", "--quiet", "--no-gpg-sign", "-m", "The practice project")


def _git(folder: Path, *args: str) -> None:
    """One git command there. No hook of the person's runs: it could refuse the commit."""
    settings = ("-c", f"core.hooksPath={system.NO_HOOKS}", "-c", "init.defaultBranch=main")
    code, output = gitinfo.git_run(folder, *settings, *args, env=gitinfo.IDENTITY)
    if code != 0:
        said = " ".join(output.split()) or f"git {args[0]} ended with {code}"
        raise ElamError(f"the practice project could not be made: {said[:300]}")
