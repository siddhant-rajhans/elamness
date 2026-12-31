"""The free demo: one small task in a practice project of Elamness's own.

It is how a person meets Elamness before any agent of theirs works: a run, the change it
brings back, and the decision. It never takes place in a project of the person's, because
it changes a file there. The practice project is a git repository, like most projects.

Where commands can be sandboxed the project has a test too, and the run a check. The script
that plays the agent breaks that test with its first try and says it is done, so the person
sees what Elamness is for: the check fails, the work goes back, and a better one comes.
"""

from __future__ import annotations

import asyncio
import shlex
import sys
from pathlib import Path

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
    DEMO_FILE: f"def greet(name):\n    {DEMO_OLD}\n",
}
# With a check: greet() may be called without a name, and a test says what it answers then.
CHECKED = {
    **FILES,
    DEMO_FILE: f"def greet(name=None):\n    {DEMO_OLD}\n",
    DEMO_TEST: (
        "import unittest\n\nfrom greet import greet\n\n\n"
        "class GreetTest(unittest.TestCase):\n"
        "    def test_without_a_name(self):\n"
        '        self.assertEqual(greet(), "Hello!")\n'
    ),
}


def check() -> dict[str, str] | None:
    """The demo's check, or None where Elamness has no sandbox to run it in. It runs the
    Python that Elamness itself runs on, since the person may have no other."""
    if system.WINDOWS or not sandbox.detect().usable:
        return None
    return {"command": f"{shlex.quote(sys.executable)} -B -m unittest -q"}


async def start(sessions: SessionManager, workspaces: Path) -> str:
    """Make a practice project under `workspaces`, where agents may run and which the folder
    list never shows, and start the demo in it. Returns the run's id. Every demo gets a
    project of its own, so one that was accepted, or left half done, is never in the way."""
    folder = workspaces / new_id("demo") / NAME
    checked = await asyncio.to_thread(check)
    try:
        await asyncio.to_thread(_make, folder, CHECKED if checked else FILES)
        return sessions.start(harness="mock", prompt=DEMO_TASK, cwd=folder, check=checked)
    except ElamError:
        await asyncio.to_thread(system.remove_tree, folder.parent)
        raise


def _make(folder: Path, files: dict[str, str]) -> None:
    try:
        folder.mkdir(parents=True, mode=0o700)
        _git(folder, "init", "--quiet", "--template=")
        # The files stay as they are written, whatever the person's git does to line ends.
        attributes = folder / ".git" / "info" / "attributes"
        attributes.parent.mkdir(exist_ok=True)
        attributes.write_text("* -text\n", encoding="utf-8")
        for name, text in files.items():
            (folder / name).write_text(text, encoding="utf-8", newline="\n")
    except OSError as exc:
        raise ElamError(f"the practice project could not be made: {exc}") from exc
    _git(folder, "add", "--force", "--", *files)
    _git(folder, "commit", "--quiet", "--no-gpg-sign", "-m", "The practice project")


def _git(folder: Path, *args: str) -> None:
    """One git command there. No hook of the person's runs: it could refuse the commit."""
    settings = ("-c", f"core.hooksPath={system.NO_HOOKS}", "-c", "init.defaultBranch=main")
    code, output = gitinfo.git_run(folder, *settings, *args, env=gitinfo.IDENTITY)
    if code != 0:
        said = " ".join(output.split()) or f"git {args[0]} ended with {code}"
        raise ElamError(f"the practice project could not be made: {said[:300]}")
