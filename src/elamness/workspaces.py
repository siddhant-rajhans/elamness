"""Workspaces: a git worktree per task, so agents never share a checkout.

A workspace is made from a repository the person already has. It lives under
the state directory on its own branch, and their own checkout is left alone. Only a
landing the person asks for (`landing.py`) puts accepted work into it.
"""

from __future__ import annotations

import asyncio
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import events as ev
from . import gitinfo
from .errors import Conflict, ElamError, NotFound
from .events import new_id
from .sessions import SessionManager
from .state import State, WorkspaceView
from .store import EventStore

BRANCH_PREFIX = "elam/"
# Where work that a removal would lose is kept in the person's repository, by workspace id.
KEPT_PREFIX = "refs/elamness/kept/"
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")


@dataclass(frozen=True)
class _Made:
    repo: str
    branch: str
    base: str


class WorkspaceManager:
    def __init__(
        self, store: EventStore, state: State, sessions: SessionManager, root: Path
    ) -> None:
        self._store = store
        self._state = state
        self._sessions = sessions
        self._root = root
        self._removing: set[str] = set()

    def get(self, workspace_id: str) -> WorkspaceView:
        """An active workspace, or NotFound."""
        workspace = self._state.workspaces.get(workspace_id)
        if workspace is None or workspace.status != "active":
            raise NotFound(f"no such workspace: {workspace_id}")
        if workspace_id in self._removing:
            raise Conflict("that workspace is being removed")
        return workspace

    async def create(self, repo: str, name: str | None = None, base: str | None = None) -> str:
        """Add a worktree of `repo` on a new branch and return the workspace's id."""
        source = self._sessions.check_cwd(repo)
        workspace_id = new_id("ws")
        name = name or workspace_id.partition("_")[2][:8]
        if not _NAME.fullmatch(name):
            raise ElamError("a workspace name is lower-case letters, digits and dashes, 40 at most")
        if base is not None and (not base or base.startswith("-") or not base.isprintable()):
            raise ElamError(f"not a git revision: {base!r}")
        path = self._root / workspace_id
        made = await asyncio.to_thread(
            _add_worktree, source, path, BRANCH_PREFIX + name, base or "HEAD"
        )
        self._store.append(
            ev.WORKSPACE_CREATED,
            actor="user",
            workspace_id=workspace_id,
            data={
                "name": name,
                "repo": made.repo,
                "path": str(path),
                "branch": made.branch,
                "base": made.base,
            },
        )
        return workspace_id

    async def remove(self, workspace_id: str, force: bool = False) -> None:
        """Remove the worktree. Its branch stays, and what no branch holds is kept first as
        one commit on a ref of its own, so a removal never loses an agent's work. Files git
        ignores are not kept."""
        workspace = self.get(workspace_id)
        if any(s.workspace_id == workspace_id for s in self._state.active_sessions()):
            raise Conflict("a session is still running in that workspace")
        self._removing.add(workspace_id)
        try:
            kept = await asyncio.to_thread(
                _remove_worktree, Path(workspace.repo), Path(workspace.path), force, workspace_id
            )
        finally:
            self._removing.discard(workspace_id)
        self._store.append(
            ev.WORKSPACE_REMOVED,
            actor="user",
            workspace_id=workspace_id,
            data={"forced": force, "kept": kept},
        )


def _add_worktree(source: Path, path: Path, branch: str, base: str) -> _Made:
    top = gitinfo.git(source, "rev-parse", "--show-toplevel")
    if not top or not top.strip():
        raise ElamError(f"{source} is not inside a git repository")
    repo = Path(top.strip())
    commit = gitinfo.git(repo, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")
    if not commit or not commit.strip():
        raise ElamError(f"{base} is not a commit in {repo}")
    if gitinfo.git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"):
        raise Conflict(f"the branch {branch} already exists in {repo}; choose another name")
    code, output = gitinfo.git_run(repo, "worktree", "add", "-b", branch, str(path), commit.strip())
    if code != 0:
        raise ElamError(f"git could not create the worktree: {_last_line(output)}")
    return _Made(repo=str(repo), branch=branch, base=commit.strip())


def _remove_worktree(repo: Path, path: Path, force: bool, workspace_id: str) -> str | None:
    """Remove the worktree, and return the ref its unsaved work was kept on, if it had any."""
    if not path.exists():  # deleted by hand; let git forget it
        gitinfo.git_run(repo, "worktree", "prune")
        return None
    # Without force git refuses a folder with changes, so only its commits can be at stake.
    kept = _keep(path, KEPT_PREFIX + workspace_id, changes=force)
    arguments = ["worktree", "remove", *(["--force"] if force else []), str(path)]
    code, output = gitinfo.git_run(repo, *arguments)
    if code == 0:
        return kept
    if "--force" in output:
        raise Conflict(
            "the workspace has changes that are not committed; "
            "force removes it and keeps them on a ref"
        )
    raise ElamError(f"git could not remove the worktree: {_last_line(output)}")


def _keep(path: Path, ref: str, *, changes: bool) -> str | None:
    """Put what removing the worktree at `path` would lose on `ref`: with `changes`, its
    files as they are, and in any case commits no branch or tag holds. Returns the ref, or
    None when nothing would be lost. Raises when the copy could not be made: the folder is
    then left alone, since it holds the only copy."""

    def must(*args: str, env: dict[str, str] | None = None) -> str:
        code, output = gitinfo.git_run(path, *args, env=env)
        if code != 0:
            raise ElamError(
                f"nothing was removed: a copy of the work in {path} could not be kept "
                f"({_last_line(output)}); delete the folder by hand to discard it"
            )
        return output.strip()

    top = gitinfo.git(path, "rev-parse", "--show-toplevel")
    if not top or Path(top.strip()).resolve() != path.resolve():
        return None  # no worktree of its own any more; git's own removal says what is wrong
    commit = must("rev-parse", "--verify", "HEAD^{commit}")
    if changes:
        with tempfile.TemporaryDirectory(prefix="elamness-keep-") as scratch:
            env = {"GIT_INDEX_FILE": str(Path(scratch) / "index")}
            must("read-tree", "HEAD", env=env)
            must("-c", "advice.addEmbeddedRepo=false", "add", "-A", "--", ".", env=env)
            nested = _nested_work(path, must("ls-files", "-s", "-z", env=env))
            if nested:
                names = ", ".join(nested[:5])
                raise Conflict(
                    f"nothing was removed: {names} in {path} is a git repository of its own, "
                    "which cannot be kept; move or delete it first"
                )
            tree = must("write-tree", env=env)
        if tree != must("rev-parse", "HEAD^{tree}"):
            message = "Work that was not committed when its Elamness workspace was removed"
            arguments = ["--no-gpg-sign", tree, "-p", commit, "-m", message]
            commit = must("commit-tree", *arguments, env=gitinfo.IDENTITY)
    held = must(
        "for-each-ref",
        "--count=1",
        f"--contains={commit}",
        "refs/heads",
        "refs/tags",
        "refs/remotes",
    )
    if held:
        return None
    must("update-ref", ref, commit)
    return ref


def _nested_work(path: Path, index: str) -> list[str]:
    """The git repositories inside `path` that hold work of their own. Git keeps only the
    name of a commit for each, never its files. A submodule still at the commit HEAD names,
    with no change in it, has nothing to lose."""
    recorded = gitinfo.git(path, "ls-tree", "-r", "-z", "HEAD") or ""
    known = {entry for entry in recorded.split("\0") if entry.startswith("160000 ")}
    found = []
    for entry in index.split("\0"):
        fields, _, name = entry.partition("\t")
        if not fields.startswith("160000 ") or not (path / name / ".git").exists():
            continue
        commit = fields.split()[1]
        changes = gitinfo.git(path / name, "status", "--porcelain", "--untracked-files=all")
        if f"160000 commit {commit}\t{name}" not in known or changes != "":
            found.append(name)
    return found


def _last_line(output: str) -> str:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return lines[-1] if lines else "no message"
