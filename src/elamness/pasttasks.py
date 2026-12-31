"""Past tasks that can be run again, and the copy of the project that each such run gets.

A conversation that had a check is a task with its answer built in: what was asked, the folder as
it was at that moment, and the person's own command that says whether the work is right. Where the
work passed then, that command can also be shown to tell good work from none, before anything is
spent.

A run of such a task works in a copy made for it alone and deleted after it. The copy is the
project as it was when the task began, with its history up to that moment, and nothing in it says
how the task was solved later. What git ignores was never frozen, so it is not in it either.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import checking, gitinfo, skills, system, testwatch
from . import events as ev
from .agents.base import SkillPlaces
from .errors import ElamError
from .rules import stored_form
from .scorecard import seconds_between
from .state import SessionView, State

# The folder beside the project in a run's copy.
BESIDE = "beside"
# A project's name goes into its copy's path, which goes into allow rules: there most other
# characters could mean a pattern.
_ODD = re.compile(r"[^A-Za-z0-9._-]+")
_NAME_LIMIT = 60
# Two conversations with all of these alike, and the same check, are one task done twice.
SAME = ("git_dir", "tree", "inside", "prompt")


# ---------------------------------------------------------------- finding them


def find(state: State, folder: str) -> list[dict[str, Any]]:
    """The conversations in a folder that can be run again, the most telling first. One that
    was started several times from the same state, as the attempts of a task are, counts once."""
    found: dict[tuple[str, ...], dict[str, Any]] = {}
    for root in _asked_in(state, folder):
        with contextlib.suppress(ElamError):
            task = describe(state, root)
            same = (*(task[key] for key in SAME), task["check"]["command"])
            if same not in found or _telling(task) < _telling(found[same]):
                found[same] = task
    return sorted(found.values(), key=_telling)


def others(state: State, folder: str) -> dict[str, int]:
    """Why the other conversations in a folder cannot be run again, and how many each reason
    holds for, the most common first."""
    found: Counter[str] = Counter()
    for root in _asked_in(state, folder):
        try:
            describe(state, root)
        except ElamError as exc:
            found[str(exc)] += 1
    return dict(found.most_common())


def _asked_in(state: State, folder: str) -> Iterator[SessionView]:
    """The first run of each conversation in which the person asked for work in a folder."""
    for root in state.own_sessions():
        if root.id == root.root_id and root.role == "worker" and folder_of(state, root) == folder:
            yield root


def _telling(task: Mapping[str, Any]) -> tuple[Any, ...]:
    """Sorts first what says most about a skill: a task that was solved without the person
    adding anything, after more tries than one, for there a run can go either way. Then the
    newest."""
    return (task["solved"] is None, task["helped"] > 0, -(task["tries"] or 0), -task["seq"])


def folder_of(state: State, session: SessionView) -> str:
    """The person's own folder that a session worked for."""
    workspace = state.workspaces.get(session.workspace_id or "")
    return session.folder or (workspace and workspace.repo) or session.checkout or session.cwd


def describe(state: State, root: SessionView) -> dict[str, Any]:
    """A conversation as a task to run again, or ElamError with why it cannot be."""
    if root.trial_id:
        raise ElamError("it is itself a run of a trial")
    if root.role != "worker":
        raise ElamError(f"a {root.role} only reads; there is no work to repeat")
    if not root.check:
        raise ElamError("it had no check, and only a check can say which of its runs are right")
    if root.copies_deleted_at:
        raise ElamError("Elamness has deleted its copies of the folder as it was then")
    if not root.tree_before or not root.git_dir:
        raise ElamError("there is no copy of the folder as it was when it began")
    if not root.plain and not root.head:
        raise ElamError("the repository had no commit yet when it began")
    inside = "."
    if not root.plain:
        try:
            inside = Path(root.cwd).relative_to(root.checkout or root.cwd).as_posix()
        except ValueError:
            raise ElamError("it cannot be told where in the project it ran") from None
    ended = [entry for entry in state.checks.get(root.id, []) if entry.get("result")]
    passed = next((i for i, one in enumerate(ended) if one["result"] == checking.PASS), None)
    solved, helped = None, 0
    if passed is not None:
        winner = state.sessions.get(str(ended[passed].get("session_id")))
        solved = winner and (winner.tree_checked or winner.tree_after)
        helped = sum(
            _asked_more(one)
            for one in state.conversation(root.id)
            if winner and one.created_seq <= winner.created_seq
        )
    return {
        "session_id": root.id,
        "prompt": root.request,
        "harness": root.harness,
        "model": root.requested_model,
        "check": {**root.check, "send_backs": 0},
        "allow_tools": _rules(state, root),
        "env_names": list(root.env_granted),
        "git_dir": root.git_dir,
        "plain": root.plain,
        "tree": root.tree_before,
        "head": root.head,
        "inside": inside,
        "name": _name(folder_of(state, root)),
        # The work as it was when the check first passed, after how many tries, and how many
        # messages from the person that took.
        "solved": solved or None,
        "tries": passed + 1 if solved and passed is not None else None,
        "helped": helped,
        # What its first run took and cost, for an estimate.
        "seconds": seconds_between(root.created_at, root.finished_at),
        "cost_usd": root.cost_run_usd if root.cost_run_usd is not None else root.cost_estimate_usd,
        "cost_reported": root.cost_run_usd is not None,
        "prices_as_of": None if root.cost_run_usd is not None else root.prices_as_of,
        "billing": root.billing,
        "seq": root.created_seq,
        "created_at": root.created_at,
    }


def _asked_more(session: SessionView) -> bool:
    """Whether the person, and not a check or a judge, gave this run something to go on."""
    by_hand = session.reason == ev.REASON_SENT_BACK and session.sent_back_by == "user"
    return by_hand or session.reason == ev.REASON_FOLLOW_UP


def _rules(state: State, root: SessionView) -> list[str]:
    """What the conversation was allowed by its end, without the path of the folder it was in."""
    workspace = state.workspaces.get(root.workspace_id or "")
    own = workspace.path if workspace else (not root.plain and root.checkout) or root.cwd
    found = []
    for rule in state.conversation(root.id)[-1].allow_tools:
        with contextlib.suppress(ElamError):  # one that an older version let through
            found.append(stored_form(rule, Path(own).resolve()))
    return list(dict.fromkeys(found))


def _name(folder: str) -> str:
    name = _ODD.sub("-", Path(folder).name)[:_NAME_LIMIT].strip("-.")
    return "project" if name in ("", BESIDE) else name


# ------------------------------------------------------------------ their copies


@dataclass(frozen=True)
class Copy:
    place: Path  # all that Elamness made for this one run
    top: Path  # the project in it
    cwd: Path  # the folder in the project where the task runs, as it did then
    beside: Path  # a folder beside the project, for an agent that takes skills from one


def make(task: Mapping[str, Any], tree: str, objects: Path, place: Path) -> Copy:
    """Write the project as it was at `tree` into `place`. Off the event loop."""
    top = place / str(task["name"])
    git_dir = Path(task["git_dir"])
    if task["plain"]:
        why = gitinfo.materialize(git_dir, objects, tree, top)
        if why is None and gitinfo.checkout_root(top) is not None:
            why = "the place for copies is itself in a git checkout, and the folder was in none"
    else:
        why = gitinfo.stand_alone(git_dir, objects, tree, str(task["head"] or ""), top)
    copy = Copy(place, top, top / str(task["inside"]), place / BESIDE)
    if why is None and not copy.cwd.is_dir():
        why = "a copy does not have the folder it ran in, which git ignores or finds empty"
    if why is not None:
        system.remove_tree(place)
        raise ElamError(why)
    copy.beside.mkdir()
    return copy


def take_out(
    copy: Copy, task: Mapping[str, Any], tree: str, objects: Path, name: str, where: str
) -> None:
    """Take a skill of this name that the project has itself out of a copy made of `tree`,
    wherever in it, or both sides of a trial would have it. Git there does not miss it."""
    names = gitinfo.names_in(Path(task["git_dir"]), objects, tree)
    if names is None:
        raise ElamError("git could not list the files of the copy")
    first = where.split("/")[0]
    # Each folder with a .claude, say, in it, be that a folder, a link to one, or its skills.
    homes = {
        "/".join([*parts[: parts.index(first)], where])
        for parts in (path.split("/") for path in names)
        if first in parts
    }
    top = copy.top.resolve()
    for home in sorted(homes):
        while (found := skills.installed(name, [top / home])) is not None:
            own = found.parent.resolve() / found.name
            if not own.is_relative_to(top):
                raise ElamError(
                    f"its {home} leads out of the project, so a run without the skill would "
                    "have it too"
                )
            inside = own.relative_to(top).as_posix()
            if not task["plain"]:
                held = gitinfo.git_bytes(top, "ls-files", "-z", "--", f":(top,literal){inside}")
                skip = ("update-index", "-z", "--skip-worktree", "--stdin")
                if held:
                    gitinfo.git_run(top, *gitinfo.NO_PROGRAMS, *skip, feed=held)
            _remove(own)
            if os.path.lexists(own):
                raise ElamError(f"the project's own copy of the skill could not be left out: {own}")


def give(copy: Copy, task: Mapping[str, Any], skill: Path, places: SkillPlaces) -> None:
    """Put the trial's copy of a skill where the agent of this one run finds it: beside the
    project if it takes skills from there, else in the project, which git there then ignores."""
    if places.beside:
        shutil.copytree(skill, copy.beside / places.project / skill.name)
        return
    top = copy.top.resolve()
    target = top / places.project / skill.name
    if not target.resolve().is_relative_to(top):
        raise ElamError(f"its {places.project} leads out of the project")
    shutil.copytree(skill, target)
    if not task["plain"]:
        with (top / ".git" / "info" / "exclude").open("a", encoding="utf-8", newline="\n") as file:
            file.write(f"\n/{places.project}/{skill.name}/\n")


def save_tests(task: Mapping[str, Any], objects: Path, folder: Path) -> list[str]:
    """Write into `folder` the test files that the work which passed then came with: those it
    added or changed. Returns their paths, and those of the test files it deleted.

    A check that passes before any work is done says nothing by itself. With these files in
    place it can: they fail until the work is there."""
    git_dir = Path(task["git_dir"])
    changed = gitinfo.raw_changes(git_dir, objects, str(task["tree"]), str(task["solved"] or ""))
    if changed is None:
        raise ElamError("git could not tell what the work that passed had changed")
    system.remove_tree(folder)
    found = []
    for path, mode, blob in changed:
        gone, plain = mode == "000000", mode in ("100644", "100755")
        if not testwatch.is_test_path(path) or not (gone or plain) or ".." in path.split("/"):
            continue
        found.append(path)
        if gone:
            continue
        content = gitinfo.blob(git_dir, objects, blob)
        if content is None:
            raise ElamError(f"git could not read {path} as it was in the work that passed")
        target = folder / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        target.chmod(0o755 if mode == "100755" else 0o644)
    return found


def put_tests(folder: Path, tests: Iterable[str], top: Path) -> None:
    """Make these test files of a run's copy what they were in the work that passed. A run may
    have made links there; what they lead to is left alone."""
    for path in tests:
        target, *below = top, *path.split("/")
        for part in below[:-1]:
            target = target / part
            if system.is_link(target) or (target.exists() and not target.is_dir()):
                _remove(target)
            target.mkdir(exist_ok=True)
        target = target / below[-1]
        if os.path.lexists(target):
            _remove(target)
        if (folder / path).is_file():
            shutil.copy(folder / path, target)  # with its mode


def strip(place: Path) -> None:
    """Delete the files of a run's copy, but not the small repository in it: the run's diff is
    read from that. Nothing is followed out of the copy, whatever the run left there."""
    for child in list(place.iterdir()) if place.is_dir() and not system.is_link(place) else ():
        own = child / ".git"
        if system.is_link(child) or not own.is_dir() or system.is_link(own):
            _remove(child)
            continue
        for entry in list(child.iterdir()):
            if entry.name != ".git":
                _remove(entry)
        with contextlib.suppress(OSError):
            (own / "index").unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        place.rmdir()  # nothing in it is kept, as for a folder that was in no repository


def _remove(path: Path) -> None:
    """Delete a file, a folder with all in it, or a link and not what it leads to."""
    with contextlib.suppress(OSError):
        if path.is_dir() and not system.is_link(path):
            system.remove_tree(path)
        elif system.WINDOWS and path.is_dir():
            path.rmdir()  # a link to a folder
        else:
            path.unlink()
