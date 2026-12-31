"""Landing accepted work: the frozen tree a person accepted goes onto a branch of their
own repository as one commit, after the conversation's check passed on the result.

Only a person starts a landing, through the API. It lands what was accepted, never the
workspace's folder as it is now, and it never reads or changes that folder, its index or
its branch. One landing runs at a time per repository, in the order asked: the merge queue.

What a landing does to the person's repository, and nothing more:
- copies the objects of the accepted tree that the repository lacks into its object store;
- makes one commit (L) whose tree is exactly the accepted tree, and, when the target moved
  on, a merge commit of the target's tip and L, made without a checkout;
- checks the result out in a worktree of its own under the state directory, to run the
  check there, and removes that worktree again;
- moves the target branch forward to the result: by git's own fast-forward in the checkout
  where the target is checked out, or by `update-ref` with the old tip given, when it is
  checked out nowhere.

Every git command goes through `run_git`, which takes the subcommand from a fixed list and
switches hooks off, so no hook of the repository runs during a landing.
"""

from __future__ import annotations

import asyncio
import contextlib
import subprocess
import unicodedata
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import checking, gitinfo, sandbox, system
from . import events as ev
from .agents.env import child_env
from .config import Paths
from .errors import Conflict, ElamError, LogNotWritten, NotFound, what_failed
from .events import new_id
from .sessions import LANDING_ITEM, SessionManager
from .state import LANDED, LANDING_ENDS, NOTHING, LandingView, SessionView, State
from .store import EventStore
from .words import copies_deleted, plural

# The only git subcommands a landing runs. `merge` is only ever `merge --ff-only`.
GIT_SUBCOMMANDS = frozenset(
    {
        "rev-parse",
        "rev-list",
        "cat-file",
        "symbolic-ref",
        "merge-base",
        "pack-objects",
        "unpack-objects",
        "commit-tree",
        "merge-tree",
        "worktree",
        "merge",
        "update-ref",
        "version",
    }
)
# Given to every one of them: no hook, no file system monitor, no automatic gc, no
# submodule work, and never a stash of the person's changes.
GIT_SETTINGS = (
    "-c",
    f"core.hooksPath={system.NO_HOOKS}",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "gc.auto=0",
    "-c",
    "submodule.recurse=false",
    "-c",
    "merge.autoStash=false",
)
GIT_TIMEOUT = 300.0
MERGE_TREE_GIT = (2, 38)
MAX_DIFFERING = 20
MAX_CONFLICTS = 100
MAX_GIT_LINES = 40
SUBJECT_LIMIT = 72
MESSAGE_LIMIT = 10_000
TRAILER = "Elamness-Session"
BRANCH_PREFIX = "elam/"
ITEM_OUTPUT = 4_000

CONFLICT = "conflict"
CHECK_FAILED = "check_failed"
TARGET_MOVED = "target_moved"
BLOCKED = "blocked"
ERROR = "error"
INTERRUPTED = "interrupted"
CANCELLED = "cancelled"
# Ends that open an inbox item: something the person should know did not land.
OPENS_ITEM = frozenset({CONFLICT, CHECK_FAILED, TARGET_MOVED, BLOCKED, ERROR, INTERRUPTED})
# What a landing says about the check on its result.
CHECK_NONE = "none"  # the conversation has no check
CHECK_SKIPPED = "skipped"  # the person said --no-check
CHECK_ALREADY = "already_passed"  # no merge, and the last check passed on this very tree

STOPPED = "the daemon stopped before the landing finished"
CANCELLED_WHY = "a person cancelled it"


# ------------------------------------------------------------------- git


@dataclass(frozen=True)
class GitResult:
    code: int
    out: bytes
    err: str

    @property
    def text(self) -> str:
        return self.out.decode("utf-8", "replace")

    @property
    def first(self) -> str:
        """The first line of what it printed, stripped."""
        lines = self.text.strip().splitlines()
        return lines[0].strip() if lines else ""

    def lines(self) -> list[str]:
        """Everything it printed, both streams, one stripped line each, empty ones left out."""
        found = [line.strip() for line in (self.text + "\n" + self.err).splitlines()]
        return [line for line in found if line][:MAX_GIT_LINES]


def run_git(
    cwd: Path | str,
    subcommand: str,
    *args: str,
    stdin: bytes | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float = GIT_TIMEOUT,
) -> GitResult:
    """Run one git command of a landing. Every git command in this module comes through here.

    The subcommand must be in `GIT_SUBCOMMANDS`, and `merge` must be `merge --ff-only`.
    No shell; the base environment only; no prompt for a password; hooks switched off.
    """
    if subcommand not in GIT_SUBCOMMANDS:
        raise ValueError(f"a landing does not run git {subcommand}")
    if subcommand == "merge" and args[:1] != ("--ff-only",):
        raise ValueError("a landing only ever runs git merge --ff-only")
    argv = [*system.git(), *GIT_SETTINGS, "-C", str(cwd), subcommand, *args]
    try:
        done = subprocess.run(  # noqa: S603 - fixed program, no shell
            argv,
            input=stdin,
            stdin=subprocess.DEVNULL if stdin is None else None,
            capture_output=True,
            timeout=timeout,
            env={**child_env(), "GIT_TERMINAL_PROMPT": "0", **(env or {})},
            check=False,
        )
    except subprocess.TimeoutExpired:
        return GitResult(124, b"", f"git {subcommand} took longer than {timeout:g} s")
    except OSError as exc:
        return GitResult(127, b"", f"git could not be run: {exc.strerror or exc}")
    return GitResult(done.returncode, done.stdout, done.stderr.decode("utf-8", "replace"))


def git_version() -> tuple[int, int] | None:
    """The major and minor version of the git on this machine, or None."""
    found = run_git(".", "version")
    words = found.first.split()
    if found.code != 0 or len(words) < 3:
        return None
    parts = words[2].split(".")
    try:
        return int(parts[0]), int(parts[1])
    except (ValueError, IndexError):
        return None


def _sha(cwd: Path, revision: str, env: Mapping[str, str] | None = None) -> str | None:
    found = run_git(cwd, "rev-parse", "--verify", "--quiet", revision, env=env)
    return found.first if found.code == 0 and found.first else None


def _tip(repo: Path, branch: str) -> str | None:
    return _sha(repo, f"refs/heads/{branch}^{{commit}}")


def _is_ancestor(repo: Path, older: str, newer: str) -> bool | None:
    """True or False, or None when git could not tell."""
    found = run_git(repo, "merge-base", "--is-ancestor", older, newer)
    return {0: True, 1: False}.get(found.code)


def _listing(repo: Path) -> list[tuple[str, str | None]]:
    """Every worktree of the repository: its path, and the branch it has checked out, if any.

    Raises when git cannot list them: a failed listing must never read as "checked out
    nowhere", which would move a branch under a checkout with `update-ref`.
    """
    found = run_git(repo, "worktree", "list", "--porcelain")
    if found.code != 0:
        lines = found.lines()
        raise ElamError(
            "git could not list the worktrees of the repository: "
            + ("; ".join(lines[:3]) or f"exit status {found.code}")
        )
    listed: list[tuple[str, str | None]] = []
    for field_ in found.out.decode("utf-8", "surrogateescape").splitlines():
        if field_.startswith("worktree "):
            listed.append((field_[len("worktree ") :], None))
        elif field_.startswith("branch refs/heads/") and listed:
            listed[-1] = (listed[-1][0], field_[len("branch refs/heads/") :])
    return listed


def _worktrees(repo: Path) -> dict[str, str]:
    """Each branch checked out in a worktree of the repository, and where."""
    return {branch: path for path, branch in _listing(repo) if branch}


def _rebasing(repo: Path) -> dict[str, str]:
    """Each branch that is in the middle of a rebase in a worktree of the repository, and where.

    Such a worktree is detached, so the listing names no branch for it. But git moves the
    branch when the rebase ends, and refuses to if the branch moved meanwhile; aborting the
    rebase puts the branch back where it was. So a branch in a rebase is not landed on.
    """
    found: dict[str, str] = {}
    for path, branch in _listing(repo):
        if branch is not None or not Path(path).is_dir():
            continue
        merge = run_git(path, "rev-parse", "--git-path", "rebase-merge/head-name")
        apply = run_git(path, "rev-parse", "--git-path", "rebase-apply/head-name")
        for asked in (merge, apply):
            if asked.code != 0 or not asked.first:
                continue
            with contextlib.suppress(OSError):
                name = (Path(path) / asked.first).read_text(encoding="utf-8", errors="replace")
                if name.strip().startswith("refs/heads/"):
                    found[name.strip()[len("refs/heads/") :]] = path
    return found


def _read_trees(repo: Path, ids: list[str], env: Mapping[str, str]) -> dict[str, list[tuple]]:
    """Read tree objects: for each id, its entries as (mode, name, id)."""
    wanted = list(dict.fromkeys(ids))
    found = run_git(repo, "cat-file", "--batch", stdin=("\n".join(wanted) + "\n").encode(), env=env)
    if found.code != 0:
        raise ElamError("the frozen trees cannot be read")
    out, at, trees = found.out, 0, {}
    for wanted_id in wanted:
        end = out.index(b"\n", at)
        header = out[at:end].split()
        at = end + 1
        if len(header) != 3 or header[1] != b"tree":
            raise ElamError("the frozen trees cannot be read")
        size = int(header[2])
        body, at = out[at : at + size], at + size + 1
        width = len(wanted_id) // 2
        entries, pos = [], 0
        while pos < len(body):
            space = body.index(b" ", pos)
            nul = body.index(b"\0", space)
            mode = body[pos:space].decode()
            name = body[space + 1 : nul].decode("utf-8", "replace")
            entries.append((mode, name, body[nul + 1 : nul + 1 + width].hex()))
            pos = nul + 1 + width
        trees[wanted_id] = entries
    return trees


def differing_paths(
    repo: Path, first: str, second: str, env: Mapping[str, str], limit: int = MAX_DIFFERING
) -> list[str]:
    """Paths whose content or mode differ between two trees, `limit` at most."""
    found: list[str] = []
    pending: list[tuple[str | None, str | None, str]] = [(first, second, "")]
    while pending and len(found) < limit:
        ids = [tree for pair in pending for tree in pair[:2] if tree]
        trees = _read_trees(repo, ids, env) if ids else {}
        following: list[tuple[str | None, str | None, str]] = []
        for one, two, prefix in pending:
            left = {name: (mode, oid) for mode, name, oid in trees.get(one or "", [])}
            right = {name: (mode, oid) for mode, name, oid in trees.get(two or "", [])}
            for name in sorted(set(left) | set(right)):
                a, b = left.get(name), right.get(name)
                if a == b:
                    continue
                path = f"{prefix}{name}"
                a_tree = a[1] if a and a[0] == "40000" else None
                b_tree = b[1] if b and b[0] == "40000" else None
                if a_tree or b_tree:
                    following.append((a_tree, b_tree, path + "/"))
                    if (a and not a_tree) or (b and not b_tree):
                        found.append(path)  # a file on one side, a directory on the other
                else:
                    found.append(path)
        pending = following
    return found[:limit]


# ------------------------------------------------------------------- words


def subject(prompt: str) -> str:
    """The first line of a prompt as a commit subject: no control or format characters,
    72 characters at most."""
    lines = prompt.strip().splitlines()
    line = lines[0] if lines else ""
    kept = "".join(char for char in line if unicodedata.category(char) not in ("Cc", "Cf"))
    return kept.strip()[:SUBJECT_LIMIT].rstrip()


def check_message(message: Any) -> str | None:
    """A message from a request as it is used, or ElamError."""
    if message is None:
        return None
    if not isinstance(message, str) or not message.strip():
        raise ElamError("the commit message is empty")
    if len(message) > MESSAGE_LIMIT:
        raise ElamError(f"the commit message is longer than {MESSAGE_LIMIT} characters")
    if "\0" in message:
        raise ElamError("the commit message holds a NUL character")
    return message.strip()


def check_branch(name: Any) -> str:
    """A branch name from a request, or ElamError for one that could be read as anything else."""
    if not isinstance(name, str) or not name:
        raise ElamError("--onto needs a branch name")
    if name.startswith("refs/heads/"):
        name = name[len("refs/heads/") :]
    if (
        not name
        or name.startswith("-")
        or len(name) > 200
        or any(char.isspace() or not char.isprintable() for char in name)
        or any(char in name for char in "~^:?*[\\")
        or ".." in name
        or "@{" in name
    ):
        raise ElamError(f"not a branch name: {name!r}")
    return name


def full_message(text: str, root_id: str) -> str:
    return f"{text.rstrip()}\n\n{TRAILER}: {root_id}\n"


def _short(commit: str | None) -> str:
    return (commit or "-")[:12]


# ------------------------------------------------------------------- plan


@dataclass
class _Plan:
    """Where a landing goes and what it builds on, as found when it was looked at."""

    repo: Path
    common_dir: str
    target: str
    tip: str
    parent: str
    worktree: str | None


@dataclass
class _Live:
    """A landing this daemon is running or holding in its queue."""

    landing_id: str
    key: str
    over: asyncio.Event
    done: bool = False
    prepared: bool = False
    check_task: asyncio.Task[sandbox.SandboxResult] | None = None


@dataclass
class _Facts:
    """What a landing needs from the folded state, read on the event loop."""

    root_id: str
    workspace_id: str
    repo: Path
    base: str
    name: str
    tree: str
    # The trees from which on every change up to `tree` was in a review that was accepted.
    reviewed: list[str]
    copies_deleted_at: str | None
    git_dir: str
    last_commit: str | None


class LandingManager:
    """Takes landing requests from a person, queues them per repository, and runs them.

    `state` must already be subscribed to `store`. Nothing in the session runner, the
    tasks, the judge, the planner or the check refers to this manager: only the API
    starts a landing.
    """

    def __init__(
        self,
        store: EventStore,
        state: State,
        sessions: SessionManager,
        paths: Paths,
    ) -> None:
        self._store = store
        self._state = state
        self._sessions = sessions
        self._paths = paths
        self._queues: dict[str, deque[str]] = {}
        self._runners: dict[str, asyncio.Task[None]] = {}
        self._live: dict[str, _Live] = {}
        self.finish_stale()
        self._remove_leftovers()

    # ---------------------------------------------------------------- request

    async def request(
        self,
        *,
        session_id: str | None = None,
        task_id: str | None = None,
        onto: str | None = None,
        check: bool = True,
        message: str | None = None,
    ) -> str:
        """Queue a landing a person asked for. A refusal records nothing and changes nothing.

        Must be called on the event loop.
        """
        root = self._root_of(session_id, task_id)
        accepted = self._state.accepted.get(root.id)
        if root.workspace_id is None:
            raise ElamError(
                "this conversation did not run in a workspace: its work is already in your "
                f"own folder, {root.cwd}"
            )
        if accepted and accepted.get("copies_deleted_at"):
            self._refuse_gone(root, accepted)
        if not accepted or not accepted.get("tree"):
            raise ElamError(
                "nothing of this conversation was accepted yet; accept its review first: "
                "elam accept ITEM"
            )
        item = self._state.inbox.get(str(accepted.get("item_id") or ""))
        skipped = list((item.data if item else {}).get("skipped") or [])
        if skipped:
            raise ElamError(
                "the accepted review left files out for their size, so what was accepted is "
                f"not the whole work: {', '.join(skipped[:MAX_DIFFERING])}"
            )
        owner = self._state.sessions.get(str(item.session_id if item else "")) or root
        if owner.plain:
            # Its tree is of the folder alone, without what Elamness leaves out of such a copy.
            raise ElamError(
                "the workspace was no git checkout any more when the accepted work was done, so "
                f"it cannot be put on a branch; the files are in {owner.cwd}"
            )
        text = check_message(message)
        branch = check_branch(onto) if onto is not None else None
        facts = self._facts(root, accepted, item)
        plan = await asyncio.to_thread(self._look, facts, branch)
        self._refuse_busy(plan)
        landing_id = new_id("lnd")
        members = self._state.conversation(root.id)
        later = sum(
            1 for m in members if m.role == "worker" and m.created_seq > int(accepted["seq"])
        )
        self._store.append(
            ev.LANDING_REQUESTED,
            actor="user",
            session_id=root.id,
            workspace_id=root.workspace_id,
            task_id=root.task_id,
            data={
                "landing_id": landing_id,
                "repo": str(plan.repo),
                "common_dir": plan.common_dir,
                "onto": plan.target,
                "onto_given": branch is not None,
                "check": bool(check),
                "message": text,
                "tree": facts.tree,
                "item_id": accepted.get("item_id"),
                "task_id": root.task_id,
                "base": facts.base,
                "tip": plan.tip,
                "parent": plan.parent,
                "later_runs": later,
            },
        )
        live = _Live(landing_id=landing_id, key=plan.common_dir, over=asyncio.Event())
        self._live[landing_id] = live
        self._queues.setdefault(live.key, deque()).append(landing_id)
        if live.key not in self._runners:
            task = asyncio.get_running_loop().create_task(
                self._runner(live.key), name=f"landings-{landing_id}"
            )
            self._runners[live.key] = task
        return landing_id

    def _refuse_gone(self, root: SessionView, accepted: Mapping[str, Any]) -> None:
        """Refuse accepted work whose copies were deleted: a branch had all of it already, or
        its workspace was removed. Landed work is not refused here, see `State.accepted`."""
        for one in self._state.landings_of(root.id):
            if one.status == NOTHING and one.item_id == accepted.get("item_id"):
                raise NothingNew(f"nothing new to land: {one.onto} already held this work")
        workspace = self._state.workspaces.get(root.workspace_id or "")
        kept = workspace.kept if workspace else None
        raise ElamError(
            f"{copies_deleted(accepted['copies_deleted_at'])}, so this accepted work can no longer "
            "be landed" + (f"; {kept} keeps what was in the workspace" if kept else "")
        )

    def _root_of(self, session_id: str | None, task_id: str | None) -> SessionView:
        if (session_id is None) == (task_id is None):
            raise ElamError("give either session_id or task_id")
        if task_id is not None:
            task = self._state.tasks.get(task_id)
            if task is None:
                raise NotFound(f"no such task: {task_id}")
            attempt = task.attempt(task.chosen) if task.chosen is not None else None
            if task.outcome != "accepted" or attempt is None or not attempt.get("session_id"):
                raise ElamError(
                    f"no attempt of {task.id} was accepted through it; choose one first: "
                    f"elam task accept {task.id} N"
                )
            session_id = str(attempt["session_id"])
        session = self._state.sessions.get(session_id or "")
        if session is None:
            raise NotFound(f"no such session: {session_id}")
        root = self._state.sessions.get(session.root_id)
        if root is None or root.role != "worker":
            raise ElamError("only a worker's conversation can be landed")
        return root

    def _facts(self, root: SessionView, accepted: Mapping[str, Any], item: Any | None) -> _Facts:
        """What the landing needs from the state. Read here, on the loop, never in a thread."""
        workspace = self._state.workspaces.get(root.workspace_id or "")
        if workspace is None:
            raise ElamError(f"the workspace {root.workspace_id} is not known")
        owner = self._state.sessions.get(str(item.session_id if item else ""))
        git_dir = (owner.git_dir if owner else None) or root.git_dir or ""
        landed = [
            found
            for found in self._state.landings.values()
            if found.workspace_id == workspace.id and found.status == LANDED and found.commit
        ]
        last = max(landed, key=lambda found: found.finished_seq) if landed else None
        tree = str(accepted["tree"])
        deleted = [run.copies_deleted_at or "" for run in self._state.conversation(root.id)]
        return _Facts(
            root_id=root.id,
            workspace_id=workspace.id,
            repo=Path(workspace.repo),
            base=workspace.base,
            name=workspace.name or workspace.id,
            tree=tree,
            reviewed=self._state.reviewed_from(root.id, tree),
            copies_deleted_at=max(deleted, default="") or None,
            git_dir=git_dir,
            last_commit=last.commit if last else None,
        )

    def _look(self, facts: _Facts, branch: str | None) -> _Plan:
        """Find the target and the parent, and refuse what must not land. Off the loop."""
        repo = facts.repo
        common = _common_dir(repo)
        if common is None:
            raise ElamError(
                f"the workspace's repository {repo} is gone or is no longer a git checkout"
            )
        if branch is None:
            head = run_git(repo, "symbolic-ref", "--quiet", "HEAD")
            ref = head.first
            if head.code != 0 or not ref.startswith("refs/heads/"):
                raise ElamError(
                    f"HEAD in {repo} is detached, so there is no branch to land on; "
                    "name one with --onto BRANCH"
                )
            branch = ref[len("refs/heads/") :]
        if branch.startswith(BRANCH_PREFIX):
            raise ElamError(f"{branch} is a workspace's branch; land onto one of your own branches")
        tip = _tip(repo, branch)
        if tip is None:
            raise ElamError(f"{branch} is not a local branch of {repo}")
        contains = _is_ancestor(repo, facts.base, tip)
        if not contains:
            raise ElamError(
                f"{branch} does not contain the workspace's base commit {_short(facts.base)}; "
                "landing there would carry other commits along with the accepted work"
            )
        rebased = _rebasing(repo).get(branch)
        if rebased:
            raise ElamError(
                f"{branch} is in the middle of a rebase in {rebased}; finish or abort it, then land"
            )
        parent = self._parent(repo, facts)
        return _Plan(
            repo=repo,
            common_dir=common,
            target=branch,
            tip=tip,
            parent=parent,
            worktree=_worktrees(repo).get(branch),
        )

    def _parent(self, repo: Path, facts: _Facts) -> str:
        """PARENT: the workspace's last landed commit if still there, else its base.

        Refuses what no review of this conversation covered, and a landing with nothing new.
        """
        last = facts.last_commit
        parent = last if last and _sha(repo, f"{last}^{{commit}}") else facts.base
        parent_tree = _sha(repo, f"{parent}^{{tree}}")
        if parent_tree is None:
            raise ElamError(f"the commit {_short(parent)} cannot be read in {repo}")
        if parent_tree not in facts.reviewed:
            if facts.copies_deleted_at:
                raise ElamError(
                    f"{copies_deleted(facts.copies_deleted_at)}, so it cannot be told any more "
                    f"that every change since {_short(parent)} was reviewed; start from a clean "
                    "workspace"
                )
            env = gitinfo._object_env(Path(facts.git_dir), self._paths.objects)
            paths = differing_paths(repo, parent_tree, facts.reviewed[-1], env)
            raise ElamError(
                "these paths were changed in the workspace before the reviews of this "
                "conversation start, and no review of it covered them: "
                + ", ".join(paths)
                + "; land the work that changed them first, or start from a clean workspace"
            )
        if parent_tree == facts.tree:
            raise NothingNew(
                f"nothing new to land: the accepted work is already in {_short(parent)}"
            )
        return parent

    def _refuse_busy(self, plan: _Plan) -> None:
        busy = self._busy(plan.worktree)
        if busy:
            raise ElamError(
                f"session {busy}, or its check, is still running in {plan.worktree}, where "
                f"{plan.target} is checked out; land once it has ended"
            )

    def _busy(self, worktree: str | None) -> str | None:
        """A session that is working in the checkout of the target, or whose check is still
        running there, if there is one. A fast-forward would change files under it."""
        if not worktree:
            return None
        place = Path(worktree).resolve()
        checked = [
            self._state.sessions.get(str(entry.get("session_id") or ""))
            for entry in self._state.running_checks()
        ]
        for session in [*self._state.active_sessions(), *checked]:
            if session is None:
                continue
            with contextlib.suppress(OSError):
                cwd = Path(session.cwd).resolve()
                if cwd == place or place in cwd.parents:
                    return session.id
        return None

    # ---------------------------------------------------------------- the run

    async def _runner(self, key: str) -> None:
        """Run the landings of one repository, one at a time, in the order asked."""
        queue = self._queues[key]
        try:
            while queue:
                landing_id = queue.popleft()
                live = self._live.get(landing_id)
                if live is None:
                    continue
                try:
                    if not live.done:
                        await self._land(live)
                finally:
                    self._live.pop(landing_id, None)
                    live.over.set()
        finally:
            self._runners.pop(key, None)

    async def _land(self, live: _Live) -> None:
        """One landing, from its start to the event that ends it. It never raises."""
        directory = self._paths.landings / live.landing_id
        try:
            await self._steps(live, directory)
        except asyncio.CancelledError:
            if not live.done and not live.prepared:
                with contextlib.suppress(LogNotWritten):  # the next daemon settles it
                    self._finish(live, INTERRUPTED, why=STOPPED)
            raise
        except Exception as exc:  # noqa: BLE001 - a landing never ends in silence
            with contextlib.suppress(LogNotWritten):  # Core settles it once it can
                if not live.done and not live.prepared:
                    self._finish(live, ERROR, why=what_failed(exc))
                elif not live.done:
                    self._finish_prepared(live, what_failed(exc))
        finally:
            landing = self._state.landings.get(live.landing_id)
            if landing is not None and (directory.exists() or system.is_link(directory)):
                await asyncio.shield(
                    asyncio.to_thread(_remove_checkout, Path(landing.repo), directory)
                )

    async def _steps(self, live: _Live, directory: Path) -> None:
        landing = self._state.landings[live.landing_id]
        facts = self._facts_again(landing)
        try:
            plan = await asyncio.to_thread(self._look, facts, landing.onto)
        except ElamError as exc:
            if not live.done:
                self._finish(live, NOTHING if isinstance(exc, NothingNew) else ERROR, why=str(exc))
            return
        if live.done:
            return
        busy = self._busy(plan.worktree)
        if busy:
            why = f"session {busy}, or its check, is still running in {plan.worktree}"
            self._finish(live, ERROR, why=why)
            return
        self._store.append(
            ev.LANDING_STARTED,
            session_id=landing.root_id,
            workspace_id=landing.workspace_id,
            data={
                "landing_id": landing.id,
                "tip": plan.tip,
                "parent": plan.parent,
                "worktree": plan.worktree,
            },
        )
        words = landing.message or self._own_words(landing)
        made = await asyncio.to_thread(self._commit, landing, plan, facts, words)
        if live.done:
            return
        if isinstance(made, GitFailure):
            self._finish(live, ERROR, why=made.why, git_lines=made.lines)
            return
        commit = made
        joined = await asyncio.to_thread(self._join, landing, plan, commit, facts.name)
        if live.done:
            return
        if joined.outcome is not None:
            self._finish(
                live,
                joined.outcome,
                why=joined.why,
                paths=joined.paths,
                git_lines=joined.lines,
                commit=commit,
            )
            return
        result, merged = joined.result or commit, joined.merged
        checked = await self._check(live, landing, directory, result, merged)
        if live.done:
            return
        if checked.outcome is not None:
            self._finish(
                live,
                checked.outcome,
                why=checked.why,
                commit=commit,
                result=result,
                merged=merged,
                check_result=checked.result,
                check_output=checked.output,
                check_exit_code=checked.exit_code,
                check_sandbox=checked.sandbox,
            )
            return
        now, place = await asyncio.to_thread(self._before_move, plan)
        if live.done:
            return
        if now != plan.tip:
            self._finish(
                live,
                TARGET_MOVED,
                why=f"{plan.target} moved from {_short(plan.tip)} to {_short(now)} "
                "while the landing ran; nothing was moved",
                commit=commit,
                result=result,
                merged=merged,
                check_result=checked.result,
                check_id=checked.check_id,
                tip_after=now,
            )
            return
        if place.error is not None:
            self._finish(live, ERROR, why=place.error + "; nothing was moved")
            return
        if place.missing:
            self._finish(
                live,
                ERROR,
                why=f"{plan.target} is checked out in {place.path}, which no longer exists; "
                "git worktree prune forgets it",
            )
            return
        busy = self._busy(place.path)
        if busy:
            why = f"session {busy}, or its check, is still running in {place.path}"
            self._finish(live, ERROR, why=why)
            return
        # From here on the branch may move: nothing below records that it did not, unless
        # the target is read back and it did not.
        live.prepared = True
        self._store.append(
            ev.LANDING_PREPARED,
            session_id=landing.root_id,
            workspace_id=landing.workspace_id,
            data={
                "landing_id": landing.id,
                "commit": commit,
                "result": result,
                "merged": merged,
                "check_result": checked.result,
                "check_id": checked.check_id,
                "check_output": checked.output,
                "check_exit_code": checked.exit_code,
                "check_sandbox": checked.sandbox,
                "tip": plan.tip,
                "worktree": place.path,
            },
        )
        moved = await asyncio.shield(
            asyncio.to_thread(self._move, plan.repo, plan.target, plan.tip, result, place.path)
        )
        self._after_move(live, plan, result, moved, place.path)

    def _facts_again(self, landing: LandingView) -> _Facts:
        root = self._state.sessions[landing.root_id]
        item = self._state.inbox.get(landing.item_id or "")
        accepted = {"tree": landing.tree, "item_id": landing.item_id}
        return self._facts(root, accepted, item)

    def _own_words(self, landing: LandingView) -> str:
        """The subject of the commit when the person gave none: the first line of what they
        asked for. That is the first prompt they wrote in the conversation since its last
        landing, so a second landing is not named after the first one's work; with none
        since, the newest one they wrote. Text an agent, a check or a judge wrote (a
        send-back, an approval's note) is never used. Read on the loop."""
        written = [
            member
            for member in self._state.conversation(landing.root_id)
            if member.role == "worker" and member.reason in (ev.REASON_START, ev.REASON_FOLLOW_UP)
        ]
        earlier = [
            found.created_seq
            for found in self._state.landings_of(landing.root_id)
            if found.status == LANDED and found.id != landing.id
        ]
        since = [member for member in written if member.created_seq > max(earlier, default=0)]
        chosen = since[0] if since else (written[-1] if written else None)
        return subject(chosen.prompt) if chosen else ""

    def _commit(
        self, landing: LandingView, plan: _Plan, facts: _Facts, words: str
    ) -> str | GitFailure:
        """Copy what the repository lacks of the accepted tree, then make L. Off the loop."""
        repo, tree = plan.repo, str(landing.tree)
        env = gitinfo._object_env(Path(facts.git_dir), self._paths.objects)
        listed = run_git(repo, "rev-list", "--objects", "--no-object-names", tree, env=env)
        if listed.code != 0:
            return GitFailure("the accepted tree cannot be read", listed.lines())
        packed = run_git(repo, "pack-objects", "--stdout", "--local", stdin=listed.out, env=env)
        if packed.code != 0:
            return GitFailure("the accepted tree's objects could not be packed", packed.lines())
        unpacked = run_git(repo, "unpack-objects", "-q", stdin=packed.out)
        if unpacked.code != 0:
            return GitFailure(
                "the accepted tree's objects could not be copied into the repository",
                unpacked.lines(),
            )
        text = words or f"Work of Elamness session {landing.root_id}"
        made = run_git(
            repo,
            "commit-tree",
            "--no-gpg-sign",
            tree,
            "-p",
            plan.parent,
            stdin=full_message(text, landing.root_id).encode(),
        )
        if made.code != 0 or not made.first:
            lines = made.lines()
            return GitFailure(_why_no_commit(lines), lines)
        return made.first

    def _join(self, landing: LandingView, plan: _Plan, commit: str, name: str) -> _Joined:
        """Fast-forward, or merge the target's tip and L without a checkout. Off the loop."""
        repo, tip = plan.repo, plan.tip
        forward = _is_ancestor(repo, tip, commit)
        if forward:
            return _Joined(result=commit, merged=False)
        if forward is None:
            return _Joined(outcome=ERROR, why="git could not compare the target and the commit")
        version = git_version()
        if version is None or version < MERGE_TREE_GIT:
            said = ".".join(str(part) for part in version) if version else "unknown"
            return _Joined(
                outcome=ERROR,
                why=f"{plan.target} moved on since the workspace's base, so this needs a merge, "
                f"and merging without a checkout needs git 2.38 or newer; this git is {said}",
            )
        found = run_git(
            repo, "merge-tree", "--write-tree", "--name-only", "-z", "--no-messages", tip, commit
        )
        parts = [part.decode("utf-8", "replace") for part in found.out.split(b"\0")]
        if found.code == 1:
            paths = list(dict.fromkeys(part for part in parts[1:] if part))
            return _Joined(
                outcome=CONFLICT,
                why=f"merging into {plan.target} conflicts in {plural(len(paths), 'path')}",
                paths=paths[:MAX_CONFLICTS],
            )
        if found.code != 0 or not parts or not parts[0]:
            return _Joined(outcome=ERROR, why="git could not merge", lines=found.lines())
        merged_tree = parts[0].strip()
        if merged_tree == _sha(repo, f"{tip}^{{tree}}"):
            return _Joined(
                outcome=NOTHING, why=f"{plan.target} already holds this work; nothing was moved"
            )
        made = run_git(
            repo,
            "commit-tree",
            "--no-gpg-sign",
            merged_tree,
            "-p",
            tip,
            "-p",
            commit,
            stdin=full_message(f"Land {name} into {plan.target}", landing.root_id).encode(),
        )
        if made.code != 0 or not made.first:
            lines = made.lines()
            return _Joined(
                outcome=ERROR,
                why="git could not make the merge commit: " + "; ".join(lines[:3]),
                lines=lines,
            )
        return _Joined(result=made.first, merged=True)

    async def _check(
        self, live: _Live, landing: LandingView, directory: Path, result: str, merged: bool
    ) -> _Checked:
        """Run the conversation's check on the result, or say why it need not run."""
        root = self._state.sessions[landing.root_id]
        setup = root.check
        if not setup:
            return _Checked(result=CHECK_NONE)
        if not landing.check:
            return _Checked(result=CHECK_SKIPPED)
        if not merged:
            ended = [e for e in self._state.checks.get(root.id, []) if e.get("result")]
            last = ended[-1] if ended else None
            if last and last.get("result") == checking.PASS and last.get("tree") == landing.tree:
                return _Checked(result=CHECK_ALREADY, check_id=last.get("check_id"))
        added = await asyncio.to_thread(_add_checkout, Path(landing.repo), directory, result)
        if live.done:
            return _Checked()
        if added is not None:
            return _Checked(outcome=ERROR, result=checking.ERROR, why=added)
        async with self._sessions.check_slots():
            if live.done:
                return _Checked()
            before = sandbox.protected_present(directory)
            live.check_task = asyncio.get_running_loop().create_task(
                sandbox.run(
                    checking.argv(setup),
                    folder=directory,
                    state_home=self._paths.home,
                    env=child_env(),  # the base environment only
                    timeout=float(setup.get("timeout") or checking.DEFAULT_TIMEOUT),
                    network=bool(setup.get("network")),
                    unsandboxed=bool(setup.get("unsandboxed")),
                    max_output=checking.OUTPUT_KEPT,
                )
            )
            try:
                ran = await live.check_task
            except asyncio.CancelledError:
                if live.done:
                    return _Checked()
                raise
            except (ElamError, OSError) as exc:
                return _Checked(outcome=CHECK_FAILED, result=checking.ERROR, why=str(exc))
            finally:
                live.check_task = None
            appeared = sandbox.appeared(directory, before)
        outcome, number = checking.classify(
            setup, ran.exit_code, ran.timed_out, ran.output, appeared
        )
        if outcome == checking.PASS:
            return _Checked(
                result=outcome, output=ran.output, exit_code=ran.exit_code, sandbox=ran.sandbox
            )
        reported = checking.count_words(checking.test_counts(ran.output))
        words = {
            checking.FAIL: f"exited with status {ran.exit_code}"
            + (f", and its output reports {reported}" if ran.exit_code == 0 else ""),
            checking.EMPTY: f"exited with status 0, but no test passed: {reported}",
            checking.TIMEOUT: f"timed out after {setup.get('timeout')} s",
            checking.NO_NUMBER: "printed no number on its last line",
            checking.TAMPERED: f"created {', '.join(appeared)}",
        }.get(outcome, outcome)
        if outcome == checking.FAIL and number is not None:
            words += f"; its number was {number:g}, which had to be {checking.bounds_words(setup)}"
        return _Checked(
            outcome=CHECK_FAILED,
            result=outcome,
            why=f"the check on the result did not pass: `{setup.get('command')}` {words}",
            output=ran.output,
            exit_code=ran.exit_code,
            sandbox=ran.sandbox,
        )

    def _before_move(self, plan: _Plan) -> tuple[str | None, _Place]:
        """The target's tip now, and where it is checked out. Off the loop."""
        now = _tip(plan.repo, plan.target)
        try:
            path = _worktrees(plan.repo).get(plan.target)
            rebased = _rebasing(plan.repo).get(plan.target)
        except ElamError as exc:
            return now, _Place(path=None, missing=False, error=str(exc))
        if rebased:
            why = f"{plan.target} is in the middle of a rebase in {rebased}"
            return now, _Place(path=path, missing=False, error=why)
        return now, _Place(path=path, missing=bool(path) and not Path(str(path)).is_dir())

    @staticmethod
    def _move(repo: Path, target: str, tip: str, result: str, worktree: str | None) -> _Moved:
        """Move the target forward to the result, and read it back. Off the loop."""
        if worktree:
            # `git merge` fast-forwards whatever the checkout has checked out. So the checkout
            # is asked which branch that is once more, right before, and nothing is run when
            # it is no longer the target.
            head = run_git(worktree, "symbolic-ref", "--quiet", "HEAD")
            if head.code != 0 or head.first != f"refs/heads/{target}":
                return _Moved(
                    code=1,
                    lines=[f"{worktree} is no longer on {target}"],
                    tip_after=_tip(repo, target),
                    switched=True,
                )
            done = run_git(worktree, "merge", "--ff-only", result)
        else:
            done = run_git(repo, "update-ref", f"refs/heads/{target}", result, tip)
        return _Moved(code=done.code, lines=done.lines(), tip_after=_tip(repo, target))

    def _after_move(
        self, live: _Live, plan: _Plan, result: str, moved: _Moved, worktree: str | None
    ) -> None:
        after = moved.tip_after
        if after == result:
            self._finish(live, LANDED, tip_after=after, force=True)
        elif after == plan.tip and moved.switched:
            self._finish(
                live,
                ERROR,
                why=f"the checkout in {worktree} was switched away from {plan.target} while "
                "the landing ran; nothing was moved",
                git_lines=moved.lines,
                tip_after=after,
                force=True,
            )
        elif after == plan.tip and worktree is not None and moved.code != 0:
            self._finish(
                live,
                BLOCKED,
                why=f"git refused to fast-forward {plan.target} in {worktree}, most often "
                "because of changes there that are not committed; nothing was moved",
                git_lines=moved.lines,
                tip_after=after,
                force=True,
            )
        elif after == plan.tip and worktree is not None:
            # Git said it fast-forwarded, and the target is where it was: the checkout left
            # the target in the instant between the last look and the command.
            self._finish(
                live,
                ERROR,
                why=f"git reported a fast-forward in {worktree}, but {plan.target} is still "
                f"at {_short(after)}: that checkout was switched to another branch at that "
                f"moment, and that branch may now be at {_short(result)}; look at git log there",
                git_lines=moved.lines,
                tip_after=after,
                force=True,
            )
        elif after == plan.tip:
            self._finish(
                live,
                ERROR,
                why=f"git did not move {plan.target}; nothing was moved",
                git_lines=moved.lines,
                tip_after=after,
                force=True,
            )
        else:
            self._finish(
                live,
                TARGET_MOVED if moved.code != 0 else ERROR,
                why=f"{plan.target} is at {_short(after)}, not at the result {_short(result)}",
                git_lines=moved.lines,
                tip_after=after,
                force=True,
            )

    def _finish_prepared(self, live: _Live, why: str) -> None:
        """A landing that broke after `landing.prepared`: decide from the branch itself."""
        landing = self._state.landings[live.landing_id]
        repo = Path(landing.repo)
        tip = _tip(repo, landing.onto)
        reached = bool(landing.result and tip and _is_ancestor(repo, landing.result, tip))
        if reached:
            self._finish(live, LANDED, tip_after=tip, force=True)
        else:
            self._finish(live, INTERRUPTED, why=why, tip_after=tip, force=True)

    # ------------------------------------------------------------------ ends

    def _finish(
        self,
        live: _Live | None,
        outcome: str,
        *,
        force: bool = False,
        landing_id: str = "",
        **data: Any,
    ) -> None:
        """Record how a landing ended, and open its item when it did not land.

        Once `landing.prepared` is recorded, only a caller that read the branch back
        (`force`) may record the end, so a landing that moved the branch is never recorded
        as one that did not.
        """
        landing_id = live.landing_id if live is not None else landing_id
        landing = self._state.landings.get(landing_id)
        if landing is None or landing.status in LANDING_ENDS:
            return
        if live is not None:
            if live.prepared and not force:
                return
            live.done = True
        item_id = new_id("inb") if outcome in OPENS_ITEM else None
        if outcome != CANCELLED:  # the conversation was landed again: older items are stale
            self._sessions.supersede_items(landing.root_id, LANDING_ITEM)
        self._store.append(
            ev.LANDING_FINISHED,
            session_id=landing.root_id,
            workspace_id=landing.workspace_id,
            data={"landing_id": landing.id, "outcome": outcome, "item_id": item_id, **data},
        )
        if item_id is None:
            return
        ended = self._state.landings[landing.id]
        title, detail = item_words(ended)
        with contextlib.suppress(Exception):  # the end itself is already on the record
            self._sessions.open_item(
                landing.root_id,
                LANDING_ITEM,
                title,
                detail=detail,
                data={
                    "landing_id": landing.id,
                    "outcome": outcome,
                    "onto": landing.onto,
                    "paths": ended.paths,
                    "git_lines": ended.git_lines,
                },
                item_id=item_id,
            )

    def finish_stale(self, why: str | None = None) -> None:
        """Landings an earlier daemon left unfinished, or, with `why`, those whose end this one
        could not write down. A prepared one whose result the target holds landed; every other
        one was interrupted."""
        for landing in list(self._state.landings.values()):
            if landing.status in LANDING_ENDS or landing.id in self._live:
                continue
            tip: str | None = None
            reached = False
            if landing.prepared and landing.result:
                repo = Path(landing.repo)
                with contextlib.suppress(Exception):
                    tip = _tip(repo, landing.onto)
                    reached = bool(tip and _is_ancestor(repo, landing.result, tip))
            if reached:
                self._finish(None, LANDED, landing_id=landing.id, tip_after=tip)
            else:
                said_why = why or STOPPED
                self._finish(None, INTERRUPTED, landing_id=landing.id, why=said_why, tip_after=tip)

    def _remove_leftovers(self) -> None:
        """Checkouts a stopped daemon left under the state directory."""
        folder = self._paths.landings
        if not folder.is_dir():
            return
        for leftover in folder.iterdir():
            landing = self._state.landings.get(leftover.name)
            _remove_checkout(Path(landing.repo) if landing else None, leftover)

    # ------------------------------------------------------------ the person

    def cancel(self, landing_id: str) -> dict[str, Any]:
        """Take a queued landing out of the queue, or stop a running one and its check."""
        landing = self.get(landing_id)
        if landing.status == LANDED:
            raise Conflict(
                f"too late: {landing.id} already landed; {landing.onto} is at "
                f"{_short(landing.tip_after or landing.result)}"
            )
        if landing.status in LANDING_ENDS:
            raise Conflict(f"{landing.id} already ended: {landing.status}")
        live = self._live.get(landing.id)
        if live is not None and live.prepared:
            raise Conflict(
                f"too late: {landing.id} is moving {landing.onto} now; see elam landings "
                f"{landing.id}"
            )
        queue = self._queues.get(live.key if live else "")
        if live is not None and queue is not None and landing.id in queue:
            queue.remove(landing.id)
            self._live.pop(landing.id, None)
            live.over.set()
        if live is not None and live.check_task is not None:
            live.check_task.cancel()
        self._finish(live, CANCELLED, landing_id=landing.id, why=CANCELLED_WHY)
        return self.view(landing.id)

    def at_work(self) -> dict[str, int]:
        """How many landings are going or waiting for their turn."""
        return {"landings": len(self._live)}

    def interrupt_all(self) -> None:
        """At a stop: every queued and running landing ends as interrupted, unless it has
        already been prepared, which then finishes on its own or at the next start. What the
        log does not take is marked at the next start as well."""
        for queue in self._queues.values():
            for landing_id in queue:
                waiting = self._live.pop(landing_id, None)
                if waiting is not None:
                    waiting.over.set()
                    with contextlib.suppress(LogNotWritten):
                        self._finish(waiting, INTERRUPTED, why=STOPPED)
            queue.clear()
        for live in list(self._live.values()):
            if live.prepared:
                continue
            if live.check_task is not None:
                live.check_task.cancel()
            with contextlib.suppress(LogNotWritten):
                self._finish(live, INTERRUPTED, why=STOPPED)

    async def shutdown(self, timeout: float = 30.0) -> None:
        """Stop, and wait for each running landing to remove its checkout."""
        self.interrupt_all()
        running = [task for task in self._runners.values() if not task.done()]
        if running:
            await asyncio.wait(running, timeout=timeout)

    async def wait(self, landing_id: str) -> None:
        """Return once the landing has ended and its checkout is gone."""
        self.get(landing_id)
        live = self._live.get(landing_id)
        if live is not None:
            await live.over.wait()

    # ------------------------------------------------------------------ read

    def get(self, landing_id: str) -> LandingView:
        landing = self._state.landings.get(landing_id)
        if landing is None:
            raise NotFound(f"no such landing: {landing_id}")
        return landing

    def view(self, landing_id: str) -> dict[str, Any]:
        landing = self.get(landing_id)
        found = landing.to_dict()
        found["position"] = self._position(landing)
        return found

    def listed(self) -> list[dict[str, Any]]:
        return [self.view(landing_id) for landing_id in self._state.landings]

    def latest(self, root_id: str) -> dict[str, Any] | None:
        found = self._state.landings_of(root_id)
        return self.view(found[-1].id) if found else None

    def _position(self, landing: LandingView) -> int | None:
        """How many landings wait before a queued one: 0 is next."""
        live = self._live.get(landing.id)
        queue = self._queues.get(live.key) if live else None
        if queue is None or landing.id not in queue:
            return None
        return list(queue).index(landing.id)


# ------------------------------------------------------------------ helpers


class NothingNew(ElamError):
    """The accepted tree is already the tree of the commit a landing would build on."""


@dataclass(frozen=True)
class GitFailure:
    why: str
    lines: list[str]


def _why_no_commit(lines: list[str]) -> str:
    """Why git made no commit. A name and an email that were never set are what someone new
    to git meets here, so that is said with what to type; the rest is said in git's words."""
    if any("tell me who you are" in line for line in lines):
        return (
            "git has no name and email to put on a commit yet; set them with: "
            'git config --global user.name "Your Name", and: '
            "git config --global user.email you@example.com"
        )
    return "git could not make the commit: " + "; ".join(lines[:3])


@dataclass
class _Joined:
    result: str | None = None
    merged: bool = False
    outcome: str | None = None
    why: str | None = None
    paths: list[str] | None = None
    lines: list[str] | None = None


@dataclass
class _Checked:
    result: str | None = None
    outcome: str | None = None
    why: str | None = None
    check_id: str | None = None
    output: str = ""
    exit_code: int | None = None
    sandbox: str | None = None


@dataclass(frozen=True)
class _Place:
    path: str | None
    missing: bool
    error: str | None = None


@dataclass(frozen=True)
class _Moved:
    code: int
    lines: list[str]
    tip_after: str | None
    switched: bool = False  # the checkout was no longer on the target, so nothing was run


def _common_dir(repo: Path) -> str | None:
    """The repository's git common directory, resolved, or None when it is not a checkout."""
    if not repo.is_dir():
        return None
    found = run_git(repo, "rev-parse", "--git-common-dir")
    if found.code != 0 or not found.first:
        return None
    return str((repo / found.first).resolve())


def _add_checkout(repo: Path, directory: Path, commit: str) -> str | None:
    """Check the result out in a worktree of its own, detached. None, or why it failed."""
    directory.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    done = run_git(repo, "worktree", "add", "--detach", "--quiet", str(directory), commit)
    if done.code != 0:
        return "git could not check out the result: " + "; ".join(done.lines()[:3])
    return None


def _remove_checkout(repo: Path | None, directory: Path) -> None:
    """Remove a landing's worktree and its entry in the repository, whatever is left of it."""
    if repo is not None and repo.is_dir():
        run_git(repo, "worktree", "remove", "--force", "--force", str(directory))
    if directory.exists() or system.is_link(directory):
        system.remove_tree(directory)


def item_words(landing: LandingView) -> tuple[str, str]:
    """The title and detail of the item a landing that did not land opens."""
    reason = {
        CONFLICT: f"conflicts in {plural(len(landing.paths), 'path')}",
        CHECK_FAILED: "the check on the result did not pass",
        TARGET_MOVED: f"{landing.onto} moved while it ran",
        BLOCKED: "git would not fast-forward your checkout",
        ERROR: "it hit an error",
        INTERRUPTED: "the daemon stopped",
    }.get(landing.status, landing.status)
    title = f"landing onto {landing.onto} did not land: {reason}"
    lines = [landing.why or ""] if landing.why else []
    if landing.paths:
        lines += [f"  {path}" for path in landing.paths]
    if landing.git_lines:
        lines += ["git said:", *(f"  {line}" for line in landing.git_lines)]
    if landing.check_output:
        lines += [
            "the end of the check's output:",
            checking.tail(landing.check_output, ITEM_OUTPUT),
        ]
    lines.append(f"nothing was moved; to try again: elam land {landing.root_id}")
    return title, "\n".join(lines)
