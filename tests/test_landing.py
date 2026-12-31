"""Landing accepted work: the tree a person accepted goes onto a branch as one commit.

Everything here is real git in temporary repositories, the mock agent, and real small shell
commands as checks, run with no sandbox by name, as `tests/test_check.py` does. A landing's
git commands run in the daemon, so each temporary repository has an identity in its own
config, and HOME and XDG_CONFIG_HOME point at an empty directory: no global config on this
machine or a CI runner decides a test.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from helpers import full, git, room, set_home
from test_sessions import until

from elamness import events as ev
from elamness import landing as landing_module
from elamness import sandbox, system
from elamness.agents.mock import MockAdapter
from elamness.config import Paths
from elamness.core import Core
from elamness.errors import Conflict, ElamError, LogNotWritten, NotFound
from elamness.sandbox import SandboxInfo
from elamness.state import LandingView

pytestmark = pytest.mark.anyio

NO_SANDBOX = SandboxInfo("bwrap", False, None, "bwrap is not installed")
WORK = "!write done.txt yes\ndone"


@pytest.fixture(autouse=True)
def pinned(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """No sandbox, and no git configuration but each repository's own."""
    empty = tmp_path / "empty-home"
    empty.mkdir()
    set_home(monkeypatch, empty)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(empty / ".config"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    sandbox._detected = NO_SANDBOX
    yield
    sandbox.reset_detect()


@pytest.fixture
def repo(repo: Path) -> Path:
    """The shared repository, with an identity of its own for the daemon's commits."""
    if system.WINDOWS:  # what Git for Windows sets for everyone, kept with the repository
        git(repo, "config", "core.autocrlf", "true")
    git(repo, "config", "user.name", "Person")
    git(repo, "config", "user.email", "person@example.invalid")
    return repo


def plain(command: str, **extra: Any) -> dict[str, Any]:
    return {"command": command, "unsandboxed": True, **extra}


@pytest.fixture
async def make_core(tmp_path: Path, work: Path) -> AsyncIterator[Callable[..., Core]]:
    made: list[Core] = []

    def make(**options: Any) -> Core:
        options.setdefault("adapters", {"mock": MockAdapter()})
        core = Core(Paths(tmp_path / "home"), allowed_roots=[work], kill_after=0.3, **options)
        made.append(core)
        return core

    yield make
    for core in made:
        if core._lock_fd >= 0:
            await stop(core)


async def stop(core: Core) -> None:
    """Stop a core as the daemon does, and let it go."""
    core.landings.interrupt_all()
    core.sessions.interrupt_all()
    await core.sessions.shutdown()
    await core.landings.shutdown()
    core.close()


async def settle(core: Core) -> None:
    for _ in range(200):
        tasks = list(core.sessions._tasks.values())
        if not tasks:
            await asyncio.sleep(0.05)
            if not core.sessions._tasks:
                return
            continue
        await asyncio.wait(tasks, timeout=30)
    raise AssertionError("sessions did not settle")


async def accepted(
    core: Core,
    repo: Path,
    prompt: str = WORK,
    *,
    workspace_id: str | None = None,
    check: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """A conversation in a workspace whose review a person accepted: (root id, workspace id)."""
    workspace_id = workspace_id or await core.workspaces.create(str(repo))
    path = core.state.workspaces[workspace_id].path
    root = core.sessions.start(
        harness="mock", prompt=prompt, cwd=path, workspace_id=workspace_id, check=check
    )
    await settle(core)
    accept(core, root)
    return root, workspace_id


def accept(core: Core, root: str) -> None:
    ids = {s.id for s in core.state.conversation(root)}
    items = [i for i in core.state.open_inbox() if i.kind == "review" and i.session_id in ids]
    assert items, "no review to accept"
    core.sessions.resolve_inbox(items[-1].id, "approve")


async def follow_up(core: Core, root: str, prompt: str) -> None:
    latest = core.state.conversation(root)[-1]
    core.sessions.continue_session(latest.id, prompt)
    await settle(core)


async def land(core: Core, root: str, **options: Any) -> LandingView:
    landing_id = await core.landings.request(session_id=root, **options)
    await core.landings.wait(landing_id)
    return core.state.landings[landing_id]


def tip(repo: Path, branch: str = "main") -> str:
    return git(repo, "rev-parse", f"refs/heads/{branch}").strip()


def tree_of(repo: Path, revision: str) -> str:
    return git(repo, "rev-parse", f"{revision}^{{tree}}").strip()


def refs(repo: Path) -> str:
    return git(repo, "for-each-ref", "--format=%(refname) %(objectname)")


def workspace_path(core: Core, workspace_id: str) -> Path:
    return Path(core.state.workspaces[workspace_id].path)


def leftovers(core: Core) -> list[str]:
    return sorted(path.name for path in core.paths.landings.iterdir())


# --------------------------------------------------------- a fast-forward


async def test_a_fast_forward_lands_the_accepted_tree(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    before = tip(repo)
    root, workspace_id = await accepted(core, repo, "Parser accepts empty input\n" + WORK)
    accepted_tree = core.state.accepted[root]["tree"]

    found = await land(core, root)

    assert found.status == "landed", found.why
    after = tip(repo)
    assert after == found.result == found.commit and found.merged is False
    assert git(repo, "rev-parse", f"{after}^").strip() == before
    assert tree_of(repo, after) == accepted_tree
    assert (repo / "done.txt").read_text() == "yes\n", "git's fast-forward updated the checkout"
    message = git(repo, "log", "-1", "--format=%B", after)
    assert message == f"Parser accepts empty input\n\nElamness-Session: {root}\n\n"
    assert git(repo, "log", "-1", "--format=%an <%ae>|%cn", after).strip() == (
        "Person <person@example.invalid>|Person"
    )
    assert git(repo, "status", "--porcelain") == ""
    assert leftovers(core) == []
    types = [e.type for e in core.store.read(session_id=root) if e.type.startswith("landing.")]
    assert types == [
        ev.LANDING_REQUESTED,
        ev.LANDING_STARTED,
        ev.LANDING_PREPARED,
        ev.LANDING_FINISHED,
    ]
    requested = core.store.read(types=[ev.LANDING_REQUESTED])[0]
    assert requested.actor == "user" and requested.workspace_id == workspace_id
    assert not [i for i in core.state.inbox.values() if i.kind == "landing"]


# ------------------------------------------------- rule 1: the accepted tree


async def test_it_lands_what_was_accepted_not_the_folder_as_it_is_now(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    root, workspace_id = await accepted(core, repo)
    accepted_tree = core.state.accepted[root]["tree"]
    folder = workspace_path(core, workspace_id)
    await follow_up(core, root, "!write later.txt not accepted\nmore")
    (folder / "by-hand.txt").write_text("also not accepted\n")
    status_before = git(folder, "status", "--porcelain")
    branch_before = git(folder, "rev-parse", "HEAD")

    landing_id = await core.landings.request(session_id=root, message="Land it")
    assert core.landings.view(landing_id)["later_runs"] == 1
    await core.landings.wait(landing_id)
    found = core.state.landings[landing_id]

    assert found.status == "landed", found.why
    assert tree_of(repo, tip(repo)) == accepted_tree
    assert not (repo / "later.txt").exists() and not (repo / "by-hand.txt").exists()
    # The workspace's folder, index and branch are as they were.
    assert git(folder, "status", "--porcelain") == status_before
    assert git(folder, "rev-parse", "HEAD") == branch_before
    assert (folder / "later.txt").exists() and (folder / "by-hand.txt").exists()


async def test_it_still_works_after_the_workspace_was_removed(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    root, workspace_id = await accepted(core, repo)
    await core.workspaces.remove(workspace_id, force=True)
    found = await land(core, root)
    assert found.status == "landed", found.why
    assert (repo / "done.txt").read_text() == "yes\n"


# ---------------------------------------------- rule 2: what can be landed


async def test_nothing_lands_that_no_person_accepted(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    workspace_id = await core.workspaces.create(str(repo))
    root = core.sessions.start(
        harness="mock",
        prompt=WORK,
        cwd=workspace_path(core, workspace_id),
        workspace_id=workspace_id,
    )
    await settle(core)
    before = refs(repo)
    with pytest.raises(ElamError, match="nothing of this conversation was accepted yet"):
        await core.landings.request(session_id=root)
    assert core.state.landings == {} and refs(repo) == before


async def test_nothing_lands_that_is_not_in_a_workspace(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    root = core.sessions.start(harness="mock", prompt=WORK, cwd=repo)
    await settle(core)
    accept(core, root)
    with pytest.raises(ElamError, match="did not run in a workspace"):
        await core.landings.request(session_id=root)
    assert core.state.landings == {}


async def test_nothing_lands_whose_accepted_review_skipped_files(
    make_core: Callable[..., Core], repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from elamness import gitinfo

    monkeypatch.setattr(gitinfo, "MAX_FILE_BYTES", 8)
    core = make_core()
    root, _ = await accepted(core, repo, "!write a.txt ok\n!write big.txt more-than-eight-bytes")
    with pytest.raises(ElamError, match="left files out for their size.*big.txt"):
        await core.landings.request(session_id=root)
    assert core.state.landings == {}


async def test_nothing_lands_from_a_workspace_that_is_no_checkout_any_more(
    make_core: Callable[..., Core], repo: Path
) -> None:
    """A run there is still reviewed, but the tree it leaves is of the folder alone, without
    the installed packages and the like that a repository may hold."""
    core = make_core()
    root, workspace_id = await accepted(core, repo)
    (workspace_path(core, workspace_id) / ".git").unlink()
    await follow_up(core, root, "!write b.txt second\ndone")
    accept(core, root)
    before = refs(repo)
    with pytest.raises(ElamError, match="no git checkout any more"):
        await core.landings.request(session_id=root)
    assert core.state.landings == {} and refs(repo) == before


async def test_the_refusals_at_the_request_record_nothing(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    root, workspace_id = await accepted(core, repo)
    git(repo, "branch", "elam/other")
    before = refs(repo)
    for options, message in (
        ({"onto": "nope"}, "nope is not a local branch"),
        ({"onto": "elam/other"}, "is a workspace's branch"),
        ({"onto": "-x"}, "not a branch name"),
        ({"onto": "a b"}, "not a branch name"),
        ({"message": "  "}, "the commit message is empty"),
        ({"message": "a\0b"}, "NUL"),
    ):
        with pytest.raises(ElamError, match=message):
            await core.landings.request(session_id=root, **options)
    with pytest.raises(NotFound):
        await core.landings.request(session_id="ses_nope")
    with pytest.raises(ElamError, match="either session_id or task_id"):
        await core.landings.request()
    # A judge's or a planner's session is no conversation to land.
    reader = core.sessions.start(harness="mock", prompt="done", cwd=str(repo), role="judge")
    await settle(core)
    with pytest.raises(ElamError, match="only a worker's conversation"):
        await core.landings.request(session_id=reader)
    # A detached HEAD in the repository, with no --onto.
    git(repo, "checkout", "-q", "--detach")
    with pytest.raises(ElamError, match="detached"):
        await core.landings.request(session_id=root)
    git(repo, "checkout", "-q", "main")
    # The repository is gone.
    moved = repo.with_name("moved-away")
    repo.rename(moved)
    with pytest.raises(ElamError, match="gone or is no longer a git checkout"):
        await core.landings.request(session_id=root)
    moved.rename(repo)
    assert core.state.landings == {} and refs(repo) == before
    assert not [e for e in core.store.read() if e.type.startswith("landing.")]


async def test_a_target_where_a_session_is_working_is_refused(
    make_core: Callable[..., Core], repo: Path, tmp_path: Path
) -> None:
    core = make_core()
    root, _ = await accepted(core, repo)
    gate = tmp_path / "gate"
    busy = core.sessions.start(harness="mock", prompt=f"!waitfor {gate} 30\ndone", cwd=repo)
    await until(lambda: core.state.sessions[busy].status == "running")
    try:
        with pytest.raises(ElamError, match=f"session {busy}, or its check, is still running in"):
            await core.landings.request(session_id=root)
    finally:
        gate.write_text("go")
        await settle(core)
    assert core.state.landings == {}


async def test_a_target_where_a_check_is_still_running_is_refused(
    make_core: Callable[..., Core], repo: Path, tmp_path: Path
) -> None:
    """A worker that ended can still have its check running in the folder. A fast-forward
    there would change files under that check."""
    core = make_core()
    root, _ = await accepted(core, repo)
    started, go = tmp_path / "started", tmp_path / "go"
    waits = plain(f"touch {started}; while [ ! -f {go} ]; do sleep 0.02; done")
    other = core.sessions.start(harness="mock", prompt="done", cwd=repo, check=waits)
    await until(started.exists)
    assert core.state.sessions[other].status == "finished"
    try:
        with pytest.raises(ElamError, match=f"session {other}, or its check, is still running"):
            await core.landings.request(session_id=root)
    finally:
        go.write_text("")
        await settle(core)
    assert core.state.landings == {}


async def test_a_branch_in_the_middle_of_a_rebase_is_not_landed_on(
    make_core: Callable[..., Core], repo: Path
) -> None:
    """A checkout that is rebasing a branch is detached, so git lists no branch for it. Moved
    by its ref meanwhile, the branch would stop the rebase from finishing, and aborting the
    rebase would put it back without the landed commit."""
    core = make_core()
    root, _ = await accepted(core, repo)
    commit_on(repo, "other.txt", "person\n")
    stopped = subprocess.run(
        ["git", "-C", str(repo), "rebase", "-q", "-i", "--exec", "false", "HEAD~1"],
        capture_output=True,
        env={**os.environ, "GIT_SEQUENCE_EDITOR": ":"},
        check=False,
    )
    assert stopped.returncode != 0 and (repo / ".git" / "rebase-merge").is_dir()
    assert "branch refs/heads/main" not in git(repo, "worktree", "list", "--porcelain")
    before = refs(repo)
    with pytest.raises(ElamError, match="main is in the middle of a rebase in"):
        await core.landings.request(session_id=root, onto="main")
    assert refs(repo) == before and core.state.landings == {}
    git(repo, "rebase", "--abort")
    found = await land(core, root, onto="main")
    assert found.status == "landed", found.why


# --------------------------------------------- rule 10: the workspace's base


async def test_a_target_without_the_workspace_base_is_refused(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    git(repo, "branch", "old")
    (repo / "second.txt").write_text("two\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "second")
    root, _ = await accepted(core, repo)  # its base is the second commit
    before = refs(repo)
    with pytest.raises(ElamError, match="does not contain the workspace's base commit"):
        await core.landings.request(session_id=root, onto="old")
    assert refs(repo) == before and core.state.landings == {}


# ------------------------------------------------ rule 3: reviewed changes


async def test_a_workspace_that_held_other_changes_is_refused_with_the_paths(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    workspace_id = await core.workspaces.create(str(repo))
    folder = workspace_path(core, workspace_id)
    (folder / "before.txt").write_text("changed by hand before the conversation\n")
    (folder / "README.md").write_text("edited by hand\n")
    root, _ = await accepted(core, repo, workspace_id=workspace_id)
    with pytest.raises(ElamError, match=r"no review of it covered them: README.md, before.txt;"):
        await core.landings.request(session_id=root)
    assert core.state.landings == {}


async def test_a_second_conversation_lands_only_after_the_first_landed(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    first, workspace_id = await accepted(core, repo, "!write one.txt 1\ndone")
    second, _ = await accepted(core, repo, "!write two.txt 2\ndone", workspace_id=workspace_id)
    # The first conversation's work was never landed, so no review of the second covered it.
    with pytest.raises(ElamError, match="one.txt"):
        await core.landings.request(session_id=second)

    landed = await land(core, first)
    assert landed.status == "landed", landed.why
    # The second began from the first's accepted tree, which is now landed: only its own
    # work is new, and it builds on the first's commit.
    found = await land(core, second)
    assert found.status == "landed", found.why
    assert found.parent == landed.commit
    assert git(repo, "diff", "--name-only", landed.commit, found.commit).split() == ["two.txt"]

    # Something changed in the folder after the second's work was accepted and landed.
    (workspace_path(core, workspace_id) / "stray.txt").write_text("by hand\n")
    third, _ = await accepted(core, repo, "!write three.txt 3\ndone", workspace_id=workspace_id)
    with pytest.raises(ElamError, match=r"covered them: stray.txt;"):
        await core.landings.request(session_id=third)


async def test_nothing_new_is_refused(make_core: Callable[..., Core], repo: Path) -> None:
    core = make_core()
    root, _ = await accepted(core, repo)
    assert (await land(core, root)).status == "landed"
    with pytest.raises(ElamError, match="nothing new to land"):
        await core.landings.request(session_id=root)


# --------------------------------------------------- merging, and the check


def commit_on(repo: Path, name: str, text: str, branch: str = "main") -> str:
    """A commit on a branch of the person's repository, made the person's way."""
    git(repo, "checkout", "-q", branch)
    (repo / name).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", f"person adds {name}")
    return tip(repo, branch)


async def test_a_target_that_moved_on_gets_a_merge_without_a_checkout(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    root, workspace_id = await accepted(core, repo)
    moved = commit_on(repo, "other.txt", "person\n")
    found = await land(core, root)
    assert found.status == "landed", found.why
    assert found.merged is True and found.tip == moved
    result = tip(repo)
    assert result == found.result != found.commit
    parents = git(repo, "log", "-1", "--format=%P", result).split()
    assert parents == [moved, found.commit]
    name = core.state.workspaces[workspace_id].name
    assert git(repo, "log", "-1", "--format=%B", result) == (
        f"Land {name} into main\n\nElamness-Session: {root}\n\n"
    )
    assert tree_of(repo, found.commit) == core.state.accepted[root]["tree"]
    assert (repo / "done.txt").exists() and (repo / "other.txt").exists()


async def test_a_conflict_ends_with_the_paths_and_moves_nothing(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    root, _ = await accepted(core, repo, "!write README.md agent wrote this\n!write done.txt yes")
    commit_on(repo, "README.md", "person\n")
    before = refs(repo)
    found = await land(core, root)
    assert found.status == "conflict" and found.paths == ["README.md"]
    assert refs(repo) == before
    assert (repo / "README.md").read_text() == "person\n" and not (repo / "done.txt").exists()
    assert git(repo, "status", "--porcelain") == ""
    assert leftovers(core) == []
    item = core.state.inbox[found.inbox_item_id or ""]
    assert item.kind == "landing" and item.session_id == root and "conflicts in 1" in item.title
    assert "README.md" in item.detail


async def test_a_merge_that_changes_nothing_ends_as_nothing(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    root, _ = await accepted(core, repo)
    commit_on(repo, "done.txt", "yes\n")  # the person made the same change themselves
    before = refs(repo)
    found = await land(core, root)
    assert found.status == "nothing" and refs(repo) == before
    assert found.inbox_item_id is None


async def test_a_merge_needs_git_2_38_and_a_fast_forward_does_not(
    make_core: Callable[..., Core], repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(landing_module, "git_version", lambda: (2, 37))
    core = make_core()
    root, _ = await accepted(core, repo)
    second, _ = await accepted(core, repo, "!write b.txt b\ndone")
    assert (await land(core, root)).status == "landed"
    before = refs(repo)
    found = await land(core, second)  # main moved on with the first: a merge is needed
    assert found.status == "error" and "needs git 2.38 or newer; this git is 2.37" in str(found.why)
    assert refs(repo) == before


async def test_no_git_identity_ends_in_error_with_what_to_type(
    make_core: Callable[..., Core], repo: Path
) -> None:
    git(repo, "config", "--unset", "user.name")
    git(repo, "config", "--unset", "user.email")
    git(repo, "config", "user.useConfigOnly", "true")
    core = make_core()
    root, _ = await accepted(core, repo)
    before = refs(repo)
    found = await land(core, root)
    assert found.status == "error" and "git has no name and email" in str(found.why)
    assert 'git config --global user.name "Your Name"' in str(found.why)
    assert "git config --global user.email you@example.com" in str(found.why)
    assert any("user.email" in line or "identity" in line for line in found.git_lines)
    assert refs(repo) == before


def counted(path: Path, then: str = "true") -> dict[str, Any]:
    """A check that counts its runs in a file outside the folder, then runs `then`."""
    return plain(f"echo run >> {path}; {then}", send_backs=0)


def runs(path: Path) -> int:
    return len(path.read_text().splitlines()) if path.exists() else 0


async def test_a_check_that_passed_on_the_accepted_tree_is_not_run_again(
    make_core: Callable[..., Core], repo: Path, tmp_path: Path
) -> None:
    core = make_core()
    count = tmp_path / "count"
    root, _ = await accepted(core, repo, check=counted(count))
    assert runs(count) == 1
    found = await land(core, root)
    assert found.status == "landed" and found.check_result == "already_passed"
    assert found.check_id == core.state.checks[root][-1]["check_id"]
    assert runs(count) == 1


async def test_the_check_runs_again_when_the_last_one_failed(
    make_core: Callable[..., Core], repo: Path, tmp_path: Path
) -> None:
    core = make_core()
    count = tmp_path / "count"
    # It fails on its first run and passes from the second on.
    root, _ = await accepted(core, repo, check=counted(count, f"test $(wc -l < {count}) -ge 2"))
    assert core.state.checks[root][-1]["result"] == "fail"
    found = await land(core, root)
    assert found.status == "landed" and found.check_result == "pass" and runs(count) == 2
    assert leftovers(core) == []


async def test_the_check_runs_again_with_no_recorded_tree(
    make_core: Callable[..., Core], repo: Path, tmp_path: Path
) -> None:
    core = make_core()
    count = tmp_path / "count"
    root, _ = await accepted(core, repo, check=counted(count))
    core.state.checks[root][-1]["tree"] = None  # as when the folder could not be frozen
    found = await land(core, root)
    assert found.check_result == "pass" and runs(count) == 2


async def test_no_check_skips_it_and_says_so(
    make_core: Callable[..., Core], repo: Path, tmp_path: Path
) -> None:
    core = make_core()
    count = tmp_path / "count"
    root, _ = await accepted(core, repo, check=counted(count, f"test $(wc -l < {count}) -ge 2"))
    found = await land(core, root, check=False)
    assert found.status == "landed" and found.check is False
    assert found.check_result == "skipped" and runs(count) == 1


async def test_the_check_runs_on_the_merged_result(
    make_core: Callable[..., Core], repo: Path, tmp_path: Path
) -> None:
    core = make_core()
    # Passes on its workspace's tree, and fails once merged with the person's other.txt.
    count = tmp_path / "count"
    root, _ = await accepted(core, repo, check=counted(count, "test ! -f other.txt"))
    # The reverse: fails on its workspace's tree, and passes once merged.
    other = tmp_path / "other-count"
    second, _ = await accepted(
        core, repo, "!write b.txt b", check=counted(other, "test -f other.txt")
    )
    assert core.state.checks[root][-1]["result"] == "pass"
    assert core.state.checks[second][-1]["result"] == "fail"
    commit_on(repo, "other.txt", "person\n")
    before = refs(repo)

    found = await land(core, root)
    assert found.status == "check_failed" and runs(count) == 2
    assert found.check_result == "fail" and found.check_exit_code == 1
    assert refs(repo) == before and leftovers(core) == []
    item = core.state.inbox[found.inbox_item_id or ""]
    assert "the check on the result did not pass" in item.title

    found = await land(core, second)
    assert found.status == "landed" and found.merged and found.check_result == "pass"
    assert runs(other) == 2 and leftovers(core) == []


async def test_a_check_that_times_out_fails_the_landing(
    make_core: Callable[..., Core], repo: Path, tmp_path: Path
) -> None:
    core = make_core()
    count = tmp_path / "count"
    root, _ = await accepted(
        core,
        repo,
        check={
            **counted(count, f"test $(wc -l < {count}) -lt 2 && exit 1; exec sleep 30"),
            "timeout": 1,
        },
    )
    found = await land(core, root)
    assert found.status == "check_failed" and found.check_result == "timeout"
    assert leftovers(core) == []


# ---------------------------------------------- rules 5 and 6: the checkout


async def test_unrelated_uncommitted_changes_in_the_checkout_are_kept(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    root, _ = await accepted(core, repo)
    (repo / "README.md").write_text("my own edit\n")
    (repo / "notes.txt").write_text("untracked\n")
    found = await land(core, root)
    assert found.status == "landed", found.why
    assert (repo / "README.md").read_text() == "my own edit\n"
    assert (repo / "notes.txt").read_text() == "untracked\n"
    assert (repo / "done.txt").read_text() == "yes\n"
    assert sorted(git(repo, "status", "--porcelain").splitlines()) == [
        " M README.md",
        "?? notes.txt",
    ]


async def test_changes_in_the_way_block_it_and_nothing_moves(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    root, _ = await accepted(core, repo)
    (repo / "done.txt").write_text("mine, not committed\n")
    before = refs(repo)
    found = await land(core, root)
    assert found.status == "blocked"
    assert any("done.txt" in line for line in found.git_lines)
    assert refs(repo) == before
    assert (repo / "done.txt").read_text() == "mine, not committed\n"
    assert git(repo, "status", "--porcelain") == "?? done.txt\n"
    item = core.state.inbox[found.inbox_item_id or ""]
    assert "git would not fast-forward your checkout" in item.title


async def test_git_never_stashes_the_persons_changes(
    make_core: Callable[..., Core], repo: Path
) -> None:
    """With `merge.autoStash` set, git would put the person's edit away, fast-forward, and try
    to put it back on top. A landing switches that off: the edit stays where it is."""
    git(repo, "config", "merge.autoStash", "true")
    core = make_core()
    root, _ = await accepted(core, repo, "!write README.md from the agent\ndone")
    (repo / "README.md").write_text("my own edit\n")
    before = refs(repo)
    found = await land(core, root)
    assert found.status == "blocked", found.status
    assert refs(repo) == before
    assert (repo / "README.md").read_text() == "my own edit\n"
    assert git(repo, "stash", "list") == ""


def test_a_checkout_that_left_the_target_is_never_fast_forwarded(repo: Path) -> None:
    """`git merge --ff-only` moves whatever the checkout has checked out. A checkout that is
    no longer on the target is left alone, also when its branch could fast-forward."""
    first = tip(repo)
    (repo / "more.txt").write_text("more\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "second")
    result = tip(repo)
    git(repo, "update-ref", "refs/heads/main", first)
    git(repo, "reset", "-q", "--hard")
    git(repo, "checkout", "-q", "-b", "other")  # at the same commit as main
    before = refs(repo)

    moved = landing_module.LandingManager._move(repo, "main", first, result, str(repo))

    assert moved.switched and moved.code != 0
    assert refs(repo) == before and tip(repo, "other") == first
    assert not (repo / "more.txt").exists()
    assert moved.lines == [f"{repo} is no longer on main"]


async def test_a_target_checked_out_nowhere_is_moved_by_its_ref(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    git(repo, "branch", "feature")
    root, _ = await accepted(core, repo)
    main = tip(repo)
    found = await land(core, root, onto="feature")
    assert found.status == "landed", found.why
    assert tip(repo, "feature") == found.result and tip(repo) == main
    assert not (repo / "done.txt").exists(), "the person's checkout is on main and untouched"
    assert git(repo, "status", "--porcelain") == ""


async def test_a_target_whose_checkout_directory_is_gone_is_an_error(
    make_core: Callable[..., Core], repo: Path, work: Path
) -> None:
    core = make_core()
    git(repo, "branch", "feature")
    other = work / "feature-checkout"
    git(repo, "worktree", "add", "-q", str(other), "feature")
    root, _ = await accepted(core, repo)
    landing_id = await core.landings.request(session_id=root, onto="feature")
    shutil.rmtree(other)  # before the landing's first step: nothing has awaited since
    await core.landings.wait(landing_id)
    found = core.state.landings[landing_id]
    assert found.status == "error" and "no longer exists" in str(found.why)
    assert tip(repo, "feature") == found.tip


# ------------------------------------------------------------ rule 7: hooks


HOOKS = ("post-checkout", "post-merge", "pre-merge-commit", "reference-transaction")


def install_hooks(repo: Path, marker: Path) -> None:
    hooks = repo / ".git" / "hooks"
    for name in HOOKS:
        hook = hooks / name
        hook.write_text(f"#!/bin/sh\necho {name} >> {marker.as_posix()}\n")
        hook.chmod(0o755)


async def test_no_hook_of_the_repository_runs(
    make_core: Callable[..., Core], repo: Path, tmp_path: Path
) -> None:
    core = make_core()
    count = tmp_path / "count"
    git(repo, "branch", "feature")
    first, _ = await accepted(core, repo, check=counted(count, f"test $(wc -l < {count}) -ge 2"))
    second, _ = await accepted(core, repo, "!write b.txt b\ndone")
    commit_on(repo, "other.txt", "person\n")
    marker = tmp_path / "hooks-ran"
    install_hooks(repo, marker)
    # The hooks work: git itself runs them.
    git(repo, "update-ref", "refs/heads/probe", "HEAD")
    assert "reference-transaction" in marker.read_text()
    marker.unlink()

    merged = await land(core, first)  # a merge, a check in a worktree, a fast-forward
    assert merged.status == "landed" and merged.merged and merged.check_result == "pass"
    by_ref = await land(core, second, onto="feature")  # update-ref
    assert by_ref.status == "landed", by_ref.why
    assert not marker.exists(), marker.read_text()


# -------------------------------------------- rules 8 and 9: one at a time


def gated(count: Path, started: Path, go: Path) -> dict[str, Any]:
    """Fails its first run (in the conversation); from then on it says it started and waits
    until `go` exists."""
    wait = f"touch {started}; while [ ! -f {go} ]; do sleep 0.02; done"
    return counted(count, f"test $(wc -l < {count}) -lt 2 && exit 1; {wait}")


async def test_landings_of_one_repository_run_one_at_a_time_in_order(
    make_core: Callable[..., Core], repo: Path, tmp_path: Path
) -> None:
    core = make_core()
    started, go = tmp_path / "started", tmp_path / "go"
    first, _ = await accepted(core, repo, check=gated(tmp_path / "count", started, go))
    second, _ = await accepted(core, repo, "!write b.txt b\ndone")
    one = await core.landings.request(session_id=first)
    await until(started.exists)
    two = await core.landings.request(session_id=second)
    assert core.state.landings[one].status == "running"
    assert core.state.landings[two].status == "queued"
    assert core.landings.view(two)["position"] == 0
    go.write_text("go")
    await core.landings.wait(one)
    await core.landings.wait(two)
    a, b = core.state.landings[one], core.state.landings[two]
    assert a.status == b.status == "landed"
    assert b.tip == a.result, "the second saw the first's result as the target's tip"
    assert b.merged and git(repo, "log", "-1", "--format=%P", b.result).split()[0] == a.result


async def test_landings_of_different_repositories_do_not_wait_for_each_other(
    make_core: Callable[..., Core], repo: Path, work: Path, tmp_path: Path
) -> None:
    other = work / "other"
    other.mkdir()
    git(other, "init", "-q")
    git(other, "config", "user.name", "Person")
    git(other, "config", "user.email", "person@example.invalid")
    (other / "a.txt").write_text("a\n")
    git(other, "add", "-A")
    git(other, "commit", "-q", "-m", "first")
    core = make_core()
    started, go = tmp_path / "started", tmp_path / "go"
    first, _ = await accepted(core, repo, check=gated(tmp_path / "count", started, go))
    second, _ = await accepted(core, other)
    one = await core.landings.request(session_id=first)
    await until(started.exists)
    found = await land(core, second)
    assert found.status == "landed" and core.state.landings[one].status == "running"
    go.write_text("go")
    await core.landings.wait(one)
    assert core.state.landings[one].status == "landed"


async def test_a_second_landing_builds_on_the_first_after_a_fast_forward(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    root, _ = await accepted(core, repo)
    first = await land(core, root)
    await follow_up(core, root, "!write more.txt more\ndone")
    accept(core, root)
    second = await land(core, root)
    assert second.status == "landed" and second.parent == first.commit
    assert git(repo, "log", "-1", "--format=%P", second.commit).strip() == first.commit
    assert second.merged is False
    assert git(repo, "diff", "--name-only", first.commit, second.commit).split() == ["more.txt"]


async def test_a_second_landing_builds_on_the_first_after_a_merge(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    root, _ = await accepted(core, repo)
    commit_on(repo, "other.txt", "person\n")
    first = await land(core, root)
    assert first.merged
    await follow_up(core, root, "!write more.txt more\ndone")
    accept(core, root)
    second = await land(core, root)
    assert second.status == "landed", second.why
    assert second.parent == first.commit and second.merged and second.tip == first.result
    # Only what is new was merged: the result differs from the first result by more.txt.
    assert git(repo, "diff", "--name-only", first.result, second.result).split() == ["more.txt"]


async def test_a_landing_is_named_after_what_the_person_asked_for_since_the_last_one(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    root, _ = await accepted(core, repo, "Add the done file\n" + WORK)
    first = await land(core, root)
    assert git(repo, "log", "-1", "--format=%s", first.commit).strip() == "Add the done file"
    await follow_up(core, root, "Then add more\n!write more.txt more\ndone")
    # A send-back's prompt is the daemon's words around a note: never a commit's subject.
    review = [i for i in core.state.open_inbox() if i.kind == "review"][-1]
    core.sessions.resolve_inbox(review.id, "send_back", note="!write again.txt again\ndone")
    await settle(core)
    accept(core, root)
    second = await land(core, root)
    assert second.status == "landed", second.why
    assert (repo / "again.txt").exists()
    assert git(repo, "log", "-1", "--format=%s", second.commit).strip() == "Then add more"
    assert git(repo, "log", "-1", "--format=%b", second.commit).strip() == (
        f"Elamness-Session: {root}"
    )


async def test_a_first_landing_no_longer_in_the_repository_falls_back_to_the_base(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    base = tip(repo)
    root, _ = await accepted(core, repo)
    first = await land(core, root)
    git(repo, "reset", "-q", "--hard", base)
    git(repo, "reflog", "expire", "--expire=now", "--all")
    git(repo, "gc", "-q", "--prune=now")
    gone = subprocess.run(["git", "-C", str(repo), "cat-file", "-e", f"{first.commit}^{{commit}}"])
    assert gone.returncode != 0
    await follow_up(core, root, "!write more.txt more\ndone")
    accept(core, root)
    second = await land(core, root)
    assert second.status == "landed", second.why
    assert second.parent == base
    assert sorted(git(repo, "diff", "--name-only", base, second.commit).split()) == [
        "done.txt",
        "more.txt",
    ]


# ----------------------------------------- rule 4: the target, and cancels


async def test_a_target_that_moves_while_the_check_runs_is_not_moved(
    make_core: Callable[..., Core], repo: Path, tmp_path: Path
) -> None:
    core = make_core()
    count = tmp_path / "count"
    person = "-c user.name=Person -c user.email=person@example.invalid"
    commit = f"git -C {repo} {person} commit -q --allow-empty -m moved"
    root, _ = await accepted(
        core, repo, check=counted(count, f"test $(wc -l < {count}) -lt 2 && exit 1; {commit}")
    )
    before = tip(repo)
    found = await land(core, root)
    assert found.status == "target_moved" and found.check_result == "pass"
    assert found.prepared is False, "the tip was read again before anything was prepared"
    now = tip(repo)
    assert now != before and git(repo, "log", "-1", "--format=%P", now).strip() == before
    assert found.tip_after == now and not (repo / "done.txt").exists()
    assert leftovers(core) == []


async def test_cancel_while_queued_and_while_the_check_runs(
    make_core: Callable[..., Core], repo: Path, tmp_path: Path
) -> None:
    core = make_core()
    started, go = tmp_path / "started", tmp_path / "go"
    first, _ = await accepted(core, repo, check=gated(tmp_path / "count", started, go))
    second, _ = await accepted(core, repo, "!write b.txt b\ndone")
    before = refs(repo)
    one = await core.landings.request(session_id=first)
    await until(started.exists)
    two = await core.landings.request(session_id=second)

    assert core.landings.cancel(two)["status"] == "cancelled"
    assert core.state.landings[two].started_at is None
    with pytest.raises(Conflict, match="already ended: cancelled"):
        core.landings.cancel(two)
    assert core.busy(), "the first one still runs"
    assert core.landings.cancel(one)["status"] == "cancelled"
    await core.landings.wait(one)
    assert not core.busy()
    assert core.state.landings[one].prepared is False
    assert refs(repo) == before and leftovers(core) == []
    assert git(repo, "worktree", "list").count("\n") == 3, "only the checkout and two workspaces"
    assert not [i for i in core.state.inbox.values() if i.kind == "landing"]
    with pytest.raises(NotFound):
        core.landings.cancel("lnd_nope")


async def test_cancel_after_it_landed_says_it_landed(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    root, _ = await accepted(core, repo)
    found = await land(core, root)
    with pytest.raises(Conflict, match="too late: .* already landed; main is at"):
        core.landings.cancel(found.id)


async def test_nothing_records_a_prepared_landing_as_not_landed(
    make_core: Callable[..., Core], repo: Path, tmp_path: Path
) -> None:
    """Once `landing.prepared` is on the record the branch may have moved. From then on an
    end is recorded only by a caller that read the branch back."""
    core = make_core()
    started, go = tmp_path / "started", tmp_path / "go"
    root, _ = await accepted(core, repo, check=gated(tmp_path / "count", started, go))
    landing_id = await core.landings.request(session_id=root)
    await until(started.exists)
    live = core.landings._live[landing_id]
    live.prepared = True  # as it is between the record and the move
    for outcome in ("interrupted", "cancelled", "error"):
        core.landings._finish(live, outcome, why="said without reading the branch")
    assert core.state.landings[landing_id].status == "running"
    assert not core.store.read(types=[ev.LANDING_FINISHED])
    live.prepared = False
    go.write_text("")
    await core.landings.wait(landing_id)
    assert core.state.landings[landing_id].status == "landed"


# --------------------------------------------- stop and restart, rules 11, 14


async def test_a_stop_interrupts_running_and_queued_landings_and_moves_nothing(
    make_core: Callable[..., Core], repo: Path, tmp_path: Path
) -> None:
    core = make_core()
    started, go = tmp_path / "started", tmp_path / "go"
    first, _ = await accepted(core, repo, check=gated(tmp_path / "count", started, go))
    second, _ = await accepted(core, repo, "!write b.txt b\ndone")
    before = refs(repo)
    one = await core.landings.request(session_id=first)
    await until(started.exists)
    two = await core.landings.request(session_id=second)
    assert leftovers(core) == [one]
    await stop(core)

    again = make_core()
    for landing_id in (one, two):
        found = again.state.landings[landing_id]
        assert found.status == "interrupted" and "daemon stopped" in str(found.why)
        assert again.state.inbox[found.inbox_item_id or ""].kind == "landing"
    assert refs(repo) == before and leftovers(again) == []
    # None is picked up again by itself.
    assert again.landings._runners == {}


def craft(core: Core, root: str, workspace_id: str, repo: Path, **steps: Any) -> str:
    """Write the events of a landing that an earlier daemon left unfinished."""
    landing_id = "lnd_" + "c" * 12
    core.store.append(
        ev.LANDING_REQUESTED,
        actor="user",
        session_id=root,
        workspace_id=workspace_id,
        data={"landing_id": landing_id, "repo": str(repo), "onto": "main", "tree": "x"},
    )
    if "tip" in steps:
        core.store.append(
            ev.LANDING_STARTED,
            session_id=root,
            workspace_id=workspace_id,
            data={"landing_id": landing_id, "tip": steps["tip"]},
        )
    if "result" in steps:
        core.store.append(
            ev.LANDING_PREPARED,
            session_id=root,
            workspace_id=workspace_id,
            data={"landing_id": landing_id, "result": steps["result"], "merged": False},
        )
    return landing_id


async def test_a_landing_that_moved_the_branch_is_landed_after_a_restart(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    root, workspace_id = await accepted(core, repo)
    before = tip(repo)
    result = git(repo, "commit-tree", tree_of(repo, "HEAD"), "-p", before, "-m", "L").strip()
    landing_id = craft(core, root, workspace_id, repo, tip=before, result=result)
    git(repo, "update-ref", "refs/heads/main", result)  # moved, then the daemon stopped
    on_top = commit_on(repo, "later.txt", "the person committed on top\n")
    await stop(core)

    again = make_core()
    found = again.state.landings[landing_id]
    assert found.status == "landed" and found.tip_after == on_top
    assert found.inbox_item_id is None


async def test_a_prepared_landing_whose_branch_did_not_move_is_interrupted(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    root, workspace_id = await accepted(core, repo)
    before = tip(repo)
    result = git(repo, "commit-tree", tree_of(repo, "HEAD"), "-p", before, "-m", "L").strip()
    prepared = craft(core, root, workspace_id, repo, tip=before, result=result)
    await stop(core)
    again = make_core()
    assert again.state.landings[prepared].status == "interrupted"
    assert tip(repo) == before


async def test_a_started_landing_is_interrupted_and_its_checkout_removed_at_a_restart(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    root, workspace_id = await accepted(core, repo)
    landing_id = craft(core, root, workspace_id, repo, tip=tip(repo))
    leftover = core.paths.landings / landing_id
    git(repo, "worktree", "add", "-q", "--detach", str(leftover), "HEAD")
    stray = core.paths.landings / "lnd_unknown"
    stray.mkdir()
    await stop(core)

    again = make_core()
    assert again.state.landings[landing_id].status == "interrupted"
    assert leftovers(again) == []
    assert str(leftover) not in git(repo, "worktree", "list", "--porcelain")


# ---------------------------------------------- a log that cannot be written

WHY = "Elamness could not write its log when this ended: database or disk is full"


async def test_a_landing_whose_end_was_not_written_down_is_settled_from_the_branch(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    landed, _ = await accepted(core, repo)
    failed, _ = await accepted(
        core, repo, "!write b.txt b\ndone", check=plain("test ! -f done.txt")
    )
    full(core.store, f"NEW.type = '{ev.LANDING_FINISHED}'")
    found = await land(core, landed)
    assert (found.status, found.prepared) == ("running", True)
    moved = tip(repo)
    assert (await land(core, failed)).status == "running"
    assert tip(repo) == moved and leftovers(core) == []

    room(core.store)
    core.settle_unwritten()
    [one] = core.state.landings_of(landed)
    assert (one.status, one.tip_after) == ("landed", moved)
    [two] = core.state.landings_of(failed)
    assert (two.status, two.why) == ("interrupted", WHY)
    assert core.state.inbox[two.inbox_item_id or ""].kind == "landing"


async def test_a_landing_that_still_runs_is_left_alone(
    make_core: Callable[..., Core], repo: Path, tmp_path: Path
) -> None:
    core = make_core()
    started, go = tmp_path / "started", tmp_path / "go"
    root, _ = await accepted(core, repo, check=gated(tmp_path / "count", started, go))
    landing_id = await core.landings.request(session_id=root)
    await until(started.exists)
    full(core.store)
    with pytest.raises(LogNotWritten):
        core.sessions.start(harness="mock", prompt="another", cwd=repo)
    room(core.store)
    core.settle_unwritten()
    go.touch()
    await core.landings.wait(landing_id)
    assert core.state.landings[landing_id].status == "landed"


async def test_a_landing_that_could_not_note_that_it_begins_to_move_moves_nothing(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    root, _ = await accepted(core, repo)
    before = refs(repo)
    full(core.store, f"NEW.type = '{ev.LANDING_PREPARED}'")
    found = await land(core, root)
    assert found.status == "interrupted" and "could not write its log" in str(found.why)
    assert refs(repo) == before and leftovers(core) == []


async def test_a_landing_is_cancelled_and_stopped_whether_or_not_the_log_takes_it(
    make_core: Callable[..., Core], repo: Path, tmp_path: Path
) -> None:
    core = make_core()
    started, go = tmp_path / "started", tmp_path / "go"
    first, _ = await accepted(core, repo, check=gated(tmp_path / "count", started, go))
    second, _ = await accepted(core, repo, "!write b.txt b\ndone")
    third, _ = await accepted(core, repo, "!write c.txt c\ndone")
    before = refs(repo)
    running = await core.landings.request(session_id=first)
    await until(started.exists)
    queued = await core.landings.request(session_id=second)
    waiting = await core.landings.request(session_id=third)
    full(core.store)
    for landing_id in (queued, running):
        with pytest.raises(LogNotWritten):
            core.landings.cancel(landing_id)
        await asyncio.wait_for(core.landings.wait(landing_id), 10)
    await asyncio.wait_for(core.landings.wait(waiting), 10)
    room(core.store)
    core.settle_unwritten()
    for landing_id in (running, queued, waiting):
        found = core.state.landings[landing_id]
        assert (found.status, found.why) == ("interrupted", WHY)
    assert refs(repo) == before and leftovers(core) == []


async def test_a_stop_with_a_full_disk_leaves_the_landings_to_the_next_start(
    make_core: Callable[..., Core], repo: Path, tmp_path: Path
) -> None:
    core = make_core()
    started, go = tmp_path / "started", tmp_path / "go"
    first, _ = await accepted(core, repo, check=gated(tmp_path / "count", started, go))
    second, _ = await accepted(core, repo, "!write b.txt b\ndone")
    before = refs(repo)
    one = await core.landings.request(session_id=first)
    await until(started.exists)
    two = await core.landings.request(session_id=second)
    full(core.store)
    await asyncio.wait_for(stop(core), 15)

    again = make_core()
    assert [again.state.landings[each].status for each in (one, two)] == ["interrupted"] * 2
    assert refs(repo) == before and leftovers(again) == []


async def test_the_checkout_is_removed_after_a_pass_a_fail_and_an_error(
    make_core: Callable[..., Core], repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    core = make_core()
    count = tmp_path / "count"
    root, _ = await accepted(core, repo, check=counted(count, f"test $(wc -l < {count}) -ge 2"))
    assert (await land(core, root)).check_result == "pass"
    assert leftovers(core) == []
    fails = tmp_path / "fails"
    second, _ = await accepted(core, repo, "!write b.txt b", check=counted(fails, "false"))
    assert (await land(core, second)).status == "check_failed"
    assert leftovers(core) == []

    async def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("no such program")

    monkeypatch.setattr(sandbox, "run", broken)
    third, _ = await accepted(core, repo, "!write c.txt c", check=counted(tmp_path / "x", "false"))
    found = await land(core, third)
    assert found.status == "check_failed" and "no such program" in str(found.why)
    assert leftovers(core) == []
    assert git(repo, "worktree", "list").count("\n") == 4, "the checkout and three workspaces"


# ------------------------------------------------------------- the inbox


async def test_a_failed_landing_opens_one_item_that_can_only_be_dismissed(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    root, _ = await accepted(core, repo, "!write README.md agent wrote this\n!write done.txt yes")
    commit_on(repo, "README.md", "person\n")
    first = await land(core, root)
    assert first.status == "conflict", (first.status, first.why)
    item = core.state.inbox[first.inbox_item_id or ""]
    for decision, note in (("approve", None), ("deny", None), ("send_back", "fix it")):
        with pytest.raises(ElamError, match="a landing item can only be dismissed"):
            core.sessions.resolve_inbox(item.id, decision, note)
    assert item.status == "open"
    # Landed again: the old item is closed by the daemon, and the new one is open.
    second = await land(core, root)
    assert second.status == "conflict"
    assert (item.status, item.decision, item.resolved_by) == ("resolved", "superseded", "system")
    newer = core.state.inbox[second.inbox_item_id or ""]
    assert newer.status == "open"
    core.sessions.resolve_inbox(newer.id, "dismiss")
    assert newer.decision == "dismiss"
    # One item per landing that did not land; none for one that did.
    git(repo, "reset", "-q", "--hard", "HEAD~1")
    third = await land(core, root)
    assert third.status == "landed" and third.inbox_item_id is None
    assert sum(1 for i in core.state.inbox.values() if i.kind == "landing") == 2


async def test_a_task_lands_the_attempt_accepted_through_it(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    task_id = await core.tasks.create(
        cwd=repo, attempts=[{"harness": "mock"}, {"harness": "mock"}], prompt=WORK
    )
    await settle(core)
    with pytest.raises(ElamError, match=f"no attempt of {task_id} was accepted through it"):
        await core.landings.request(task_id=task_id)
    with pytest.raises(NotFound):
        await core.landings.request(task_id="tsk_nope")
    core.tasks.accept(task_id, 2)
    chosen = core.state.tasks[task_id].attempt(2)
    assert chosen is not None
    landing_id = await core.landings.request(task_id=task_id)
    await core.landings.wait(landing_id)
    found = core.state.landings[landing_id]
    assert found.status == "landed" and found.root_id == chosen["session_id"]
    assert found.task_id == task_id and (repo / "done.txt").exists()


async def test_a_landing_item_on_an_attempt_is_not_counted_by_the_task_or_the_scorecard(
    make_core: Callable[..., Core], repo: Path
) -> None:
    from elamness import scorecard

    core = make_core()
    task_id = await core.tasks.create(
        cwd=repo,
        attempts=[{"harness": "mock"}, {"harness": "mock"}],
        prompt="!write README.md agent wrote this\ndone",
    )
    await settle(core)
    # The person accepts attempt 1's review on its own, so the task stays open.
    root = str((core.state.tasks[task_id].attempt(1) or {})["session_id"])
    accept(core, root)
    core.tasks.reconcile()
    settles = core.state.tasks[task_id].settles
    rows_before = core.tasks.view(task_id)["attempts"]
    card_before = scorecard.scorecard(core.state)
    commit_on(repo, "README.md", "person\n")

    found = await land(core, root)
    assert found.status == "conflict"
    core.tasks.reconcile()
    assert core.state.tasks[task_id].settles == settles, "the task did not settle again"
    rows = core.tasks.view(task_id)["attempts"]
    assert rows[0]["item"] == rows_before[0]["item"] and rows[0]["state"] == rows_before[0]["state"]
    assert scorecard.scorecard(core.state) == card_before
    # Choosing another attempt passes over attempt 1's open items, but not the landing's.
    core.tasks.accept(task_id, 2)
    assert core.state.inbox[found.inbox_item_id or ""].status == "open"
    # Dismissed, it still counts nowhere: the scorecard and the task read reviews.
    card_open = scorecard.scorecard(core.state)
    rows_open = core.tasks.view(task_id)["attempts"]
    core.sessions.resolve_inbox(found.inbox_item_id or "", "dismiss")
    assert scorecard.scorecard(core.state) == card_open
    assert core.tasks.view(task_id)["attempts"] == rows_open


# ------------------------------------------------ rule 15: an older log


def test_a_log_written_before_landings_existed_replays_unchanged(tmp_path: Path) -> None:
    import json

    from helpers import fixture

    from elamness.events import Event
    from elamness.landing import LandingManager
    from elamness.sessions import SessionManager
    from elamness.state import State
    from elamness.store import EventStore

    events = [Event(**json.loads(line)) for line in fixture("log_milestone0.jsonl").splitlines()]
    replayed = State.replay(events)
    assert replayed.landings == {}
    store, state = EventStore(":memory:"), State()
    store.subscribe(state.apply)
    for event in events:
        store.append(
            event.type,
            actor=event.actor,
            session_id=event.session_id,
            workspace_id=event.workspace_id,
            task_id=event.task_id,
            data=event.data,
        )
    paths = Paths(tmp_path / "home").ensure()
    sessions = SessionManager(
        store, state, {"mock": MockAdapter()}, allowed_roots=[tmp_path], objects=paths.objects
    )
    LandingManager(store, state, sessions, paths)
    assert store.last_seq() == len(events), "starting the landings wrote nothing"
    again = State.replay(store.read_all())
    assert {k: v.to_dict() for k, v in again.sessions.items()} == {
        k: v.to_dict() for k, v in state.sessions.items()
    }
    assert [(i.kind, i.status, i.decision) for i in state.inbox.values()] == [
        (i.kind, i.status, i.decision) for i in replayed.inbox.values()
    ]
    assert list(state.accepted) == list(replayed.accepted) and state.landings == {}


# ------------------------------------------------- the API and the terminal


def test_words_from_a_prompt_make_a_safe_subject() -> None:
    assert landing_module.subject("  Fix the parser\nand more") == "Fix the parser"
    assert landing_module.subject("a\x1b[31mb\u202ec\u200bd\x07") == "a[31mbcd"
    assert landing_module.subject("x" * 100) == "x" * 72
    assert landing_module.subject("\n\n") == ""
    assert landing_module.full_message("Subject", "ses_1") == (
        "Subject\n\nElamness-Session: ses_1\n"
    )


def api_accepted(running: Any, repo: Path, prompt: str) -> tuple[str, str]:
    """A conversation in a workspace, through the API, with its review accepted."""
    from helpers import wait_until

    client = running.client
    workspace = client.request("POST", "/v1/workspaces", body={"repo": str(repo)})["workspace"]
    session = client.request(
        "POST",
        "/v1/sessions",
        body={"harness": "mock", "prompt": prompt, "workspace_id": workspace["id"]},
    )["session"]

    def review() -> Any:
        items = client.request("GET", "/v1/inbox")["items"]
        return next((i for i in items if i["session_id"] == session["id"]), None)

    wait_until(review)
    client.request("POST", f"/v1/inbox/{review()['id']}/resolve", body={"decision": "approve"})
    return session["id"], workspace["id"]


def test_elam_land_says_what_it_lands_follows_it_and_ends_with_one_line(
    daemon: Any, repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from test_cli import Elam

    elam = Elam(daemon, capsys)
    root, _ = api_accepted(daemon, repo, "Add the done file\n" + WORK)
    before = tip(repo)
    out = elam("land", root[4:10])
    lines = out.strip().splitlines()
    assert lines[0].startswith("landing lnd_") and f"of {root}" in lines[0]
    assert lines[1] == f"onto main at {before[:12]} in {repo}"
    assert any("started:" in line for line in lines)
    assert lines[-1] == f"landed: main {before[:12]} -> {tip(repo)[:12]}, a fast-forward"
    landing_id = lines[0].split()[1].rstrip(":")
    shown = elam("landings", landing_id)
    assert "status:         landed" in shown and "result:" in shown
    assert landing_id in elam("landings")
    assert f"landing:         {landing_id} landed, onto main (a fast-forward" in elam("show", root)
    # Nothing new now: refused, exit 1, nothing recorded.
    assert "nothing new to land" in elam("land", root, code=1)
    out = elam("cancel", landing_id, code=1)
    assert "too late" in out and "already landed" in out


@pytest.mark.skipif(system.WINDOWS, reason="no such file name on Windows")
def test_elam_land_shows_a_conflict_with_hidden_characters_shown(
    daemon: Any, repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from test_cli import Elam

    elam = Elam(daemon, capsys)
    name = "a\x1b[31mb.txt"
    root, _ = api_accepted(daemon, repo, f"!write {name} agent\ndone")
    commit_on(repo, name, "person\n")
    out = elam("land", root, code=1)
    assert "\x1b" not in out
    assert "a^[[31mb.txt" in out
    assert out.strip().splitlines()[-1].startswith("did not land (conflict): merging into main")
    inbox = elam("inbox")
    assert "landing" in inbox and "\x1b" not in inbox and "a^[[31mb.txt" in inbox
    item = next(
        i for i in daemon.client.request("GET", "/v1/inbox")["items"] if i["kind"] == "landing"
    )
    assert "can only be dismissed" in elam("approve", item["id"], code=1)
    assert "can only be dismissed" in elam("send-back", item["id"], "please", code=1)
    assert "dismiss" in elam("dismiss", item["id"])


def test_elam_land_detached_queues_and_a_task_id_is_taken(
    daemon: Any, repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from helpers import wait_until
    from test_cli import Elam

    elam = Elam(daemon, capsys)
    client = daemon.client
    task = client.request(
        "POST",
        "/v1/tasks",
        body={"prompt": WORK, "cwd": str(repo), "attempts": [{"harness": "mock"}] * 2},
    )["task"]
    wait_until(lambda: client.request("GET", f"/v1/tasks/{task['id']}")["task"]["settled"])
    assert "no attempt of" in elam("land", task["id"], code=1)
    client.request("POST", f"/v1/tasks/{task['id']}/accept", body={"attempt": 1})
    out = elam("land", task["id"], "-d", "-m", "Chosen attempt")
    assert f"(the chosen attempt of {task['id']})" in out and "queued; follow it" in out
    landing = client.request("GET", "/v1/landings")["landings"][-1]
    wait_until(
        lambda: (
            client.request("GET", f"/v1/landings/{landing['id']}")["landing"]["status"] == "landed"
        )
    )
    assert git(repo, "log", "-1", "--format=%s").strip() == "Chosen attempt"


def test_the_answer_names_what_the_check_left_in_the_accepted_tree(daemon: Any, repo: Path) -> None:
    """A file a check wrote, and git does not ignore, is in the tree the person accepted, so
    it lands. The answer to the request says so."""
    from helpers import wait_until

    client = daemon.client
    workspace = client.request("POST", "/v1/workspaces", body={"repo": str(repo)})["workspace"]
    session = client.request(
        "POST",
        "/v1/sessions",
        body={
            "harness": "mock",
            "prompt": WORK,
            "workspace_id": workspace["id"],
            "check": plain("echo left > left-by-the-check.txt"),
        },
    )["session"]

    def review() -> Any:
        items = client.request("GET", "/v1/inbox")["items"]
        return next((i for i in items if i["kind"] == "review"), None)

    wait_until(review)
    client.request("POST", f"/v1/inbox/{review()['id']}/resolve", body={"decision": "approve"})
    found = client.request("POST", "/v1/landings", body={"session_id": session["id"]})
    assert found["notes"] == [
        "1 path the check changed is in the accepted tree and lands with it: left-by-the-check.txt"
    ]


def test_the_landing_api_and_its_errors(daemon: Any, repo: Path) -> None:
    from helpers import call

    auth = {"Authorization": f"Bearer {daemon.core.token}", "Content-Type": "application/json"}
    status, body = call(daemon.port, "POST", "/v1/landings", body=b"{}")
    assert status == 401
    status, body = call(daemon.port, "POST", "/v1/landings", headers=auth, body=b"{}")
    assert status == 400 and "either session_id or task_id" in body["error"]["message"]
    status, body = call(daemon.port, "POST", "/v1/landings", headers=auth, body=b'{"x": 1}')
    assert status == 400
    status, body = call(
        daemon.port, "POST", "/v1/landings", headers=auth, body=b'{"session_id": "ses_none"}'
    )
    assert status == 404
    status, body = call(
        daemon.port,
        "POST",
        "/v1/landings",
        headers=auth,
        body=b'{"session_id": "x", "check": [1]}',
    )
    assert status == 400
    assert call(daemon.port, "GET", "/v1/landings/lnd_none", headers=auth)[0] == 404
    assert call(daemon.port, "POST", "/v1/landings/lnd_none/cancel", headers=auth)[0] == 404
    root, _ = api_accepted(daemon, repo, WORK)
    status, body = call(
        daemon.port,
        "POST",
        "/v1/landings",
        headers=auth,
        body=f'{{"session_id": "{root}", "check": false, "onto": "main"}}'.encode(),
    )
    assert status == 201 and body["landing"]["check"] is False and body["notes"] == []
    requested = daemon.core.store.read(types=[ev.LANDING_REQUESTED])[-1]
    assert requested.actor == "user" and requested.data["check"] is False
    status, listed = call(daemon.port, "GET", "/v1/landings", headers=auth)
    assert status == 200 and [f["id"] for f in listed["landings"]] == [body["landing"]["id"]]
    detail = call(daemon.port, "GET", f"/v1/sessions/{root}/conversation", headers=auth)[1]
    assert detail["landing"]["id"] == body["landing"]["id"]


async def test_a_worktree_listing_that_fails_never_reads_as_checked_out_nowhere(
    make_core: Callable[..., Core], repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    core = make_core()
    root, _ = await accepted(core, repo)
    real = landing_module._worktrees
    calls: list[int] = []

    def failing(where: Path) -> dict[str, str]:
        raise ElamError("git could not list the worktrees of the repository: broken")

    monkeypatch.setattr(landing_module, "_worktrees", failing)
    with pytest.raises(ElamError, match="could not list the worktrees"):
        await core.landings.request(session_id=root)
    assert core.state.landings == {}

    def fails_before_the_move(where: Path) -> dict[str, str]:
        calls.append(1)
        if len(calls) >= 3:  # the request and the start look first; then the move
            raise ElamError("git could not list the worktrees of the repository: broken")
        return real(where)

    monkeypatch.setattr(landing_module, "_worktrees", fails_before_the_move)
    before = refs(repo)
    found = await land(core, root)
    assert found.status == "error" and "could not list the worktrees" in str(found.why)
    assert found.prepared is False and refs(repo) == before
    assert not (repo / "done.txt").exists()
