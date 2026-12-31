"""A check that does not pass in a workspace is run once more on the untouched base.

The base is a clean copy of the folder as it was before the conversation's first run.
What the check did there is evidence for the worker and the person, never a decision:
the loop goes on as it would without it. Only checks in the sandbox with no network get
the extra run, so these tests report a sandbox and run the command with none, as
`tests/test_check.py` does; `tests/test_check_sandbox.py` runs real ones.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from helpers import git
from test_check import A_SANDBOX, checks, plain
from test_judge import settle, workers
from test_saved_rules import worktree
from test_sessions import Rig

from elamness import gitinfo, sandbox

pytestmark = pytest.mark.anyio

PASSED_BEFORE = "It passed on the folder as it was before this conversation started"
FAILED_BEFORE = "It did not pass on the folder as it was before this conversation started"


@pytest.fixture(autouse=True)
def sandboxed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A sandbox that is there, and commands that run with none."""
    real = sandbox.run

    async def run(argv: list[str], **options: Any) -> sandbox.SandboxResult:
        return await real(argv, **{**options, "unsandboxed": True})

    monkeypatch.setattr(sandbox, "_detected", A_SANDBOX)
    monkeypatch.setattr(sandbox, "run", run)


def boxed(command: str, **extra: Any) -> dict[str, Any]:
    """A check in the sandbox, as a person starts one by default."""
    return {"command": command, **extra}


@pytest.fixture
def copies(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The trees a base copy was made of, in order."""
    made: list[str] = []
    real = gitinfo.materialize

    def counted(git_dir: Path, store: Path, tree: str, directory: Path) -> str | None:
        made.append(tree)
        return real(git_dir, store, tree, directory)

    monkeypatch.setattr(gitinfo, "materialize", counted)
    return made


async def run_in(rig: Rig, folder: Path, name: str, prompt: str, check: dict[str, Any]) -> str:
    first = rig.manager.start(
        harness="mock", prompt=prompt, cwd=folder, workspace_id=f"ws_{name}", check=check
    )
    await settle(rig)
    return first


def item_of(rig: Rig) -> Any:
    [item] = rig.state.open_inbox()
    return item


async def test_a_check_that_passed_before_tells_the_worker_its_change_broke_it(
    work: Path, repo: Path, copies: list[str]
) -> None:
    rig = Rig(work)
    folder = worktree(rig, repo, "a")
    first = await run_in(
        rig, folder, "a", "!write broken.txt x\ndone", boxed("test ! -f broken.txt", send_backs=1)
    )

    one, two = workers(rig)
    assert PASSED_BEFORE + ", so a change made since broke it." in two.prompt
    assert len(copies) == 1, "both rounds share one base run"
    entries = checks(rig, first)
    assert [entry["result"] for entry in entries] == ["fail", "fail"]
    assert [entry["base"]["result"] for entry in entries] == ["pass", "pass"]
    assert entries[0]["base"]["tree"] == rig.state.sessions[first].tree_before
    item = item_of(rig)
    assert item.title.startswith(
        "check still fails after 1 send-back, though it passed before this conversation; "
    )
    assert "before this conversation it passed" in item.detail
    assert item.data["check"]["base"]["result"] == "pass"
    assert not list((work.parent / "bases").iterdir()), "the copy is gone"
    assert git(repo, "worktree", "list").count("\n") == 2, "the copy is not a worktree"
    assert one.check == two.check


async def test_a_check_that_failed_before_alike_says_so_and_still_goes_back(
    work: Path, repo: Path, copies: list[str]
) -> None:
    rig = Rig(work)
    folder = worktree(rig, repo, "a")
    first = await run_in(
        rig, folder, "a", "!write a.txt x\ndone", boxed("test -f done.txt", send_backs=1)
    )

    _, two = workers(rig)
    assert two.sent_back_by == "check", "a check red before the work still goes back"
    assert FAILED_BEFORE + " either." in two.prompt
    assert "leave it as it is and say so" in two.prompt
    base = checks(rig, first)[0]["base"]
    assert (base["result"], base["exit_code"], base["lacked"]) == ("fail", 1, [])
    item = item_of(rig)
    assert item.title.startswith(
        "check still fails after 1 send-back, as it did before this conversation; "
    )
    assert "before this conversation it did not pass either: fail, exit 1" in item.detail
    assert len(copies) == 1


async def test_a_copy_that_lacked_ignored_files_is_not_called_alike(
    work: Path, repo: Path, copies: list[str]
) -> None:
    (repo / ".gitignore").write_text("deps/\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "ignore deps")
    rig = Rig(work)
    folder = worktree(rig, repo, "a")
    first = await run_in(
        rig,
        folder,
        "a",
        "!write deps/lib.txt x\n!write a.txt x\ndone",
        boxed("test -f done.txt", send_backs=1),
    )

    _, two = workers(rig)
    assert "before this conversation" not in two.prompt, "the worker is told nothing unsure"
    base = checks(rig, first)[0]["base"]
    assert (base["result"], base["lacked"], base["lacked_total"]) == ("fail", ["deps/"], 1)
    item = item_of(rig)
    assert "before this conversation" not in item.title
    assert "the clean copy lacked what git ignores and this folder has: deps/" in item.detail


async def test_no_base_run_outside_a_workspace_or_after_a_pass(
    work: Path, repo: Path, copies: list[str]
) -> None:
    rig = Rig(work)
    first = rig.manager.start(
        harness="mock", prompt="done", cwd=repo, check=boxed("test -f done.txt", send_backs=0)
    )
    await settle(rig)
    assert checks(rig, first)[0]["base"] is None
    folder = worktree(rig, repo, "a")
    second = await run_in(rig, folder, "a", "!write done.txt x\ndone", boxed("test -f done.txt"))
    assert checks(rig, second)[0]["result"] == "pass"
    assert checks(rig, second)[0]["base"] is None
    assert copies == []


async def test_two_workspaces_from_one_commit_share_one_base_run(
    work: Path, repo: Path, copies: list[str]
) -> None:
    rig = Rig(work)
    setup = boxed("test -f done.txt", send_backs=0)
    roots = []
    for name in ("a", "b"):
        folder = worktree(rig, repo, name)
        roots.append(
            rig.manager.start(
                harness="mock",
                prompt="!write a.txt x\ndone",
                cwd=folder,
                workspace_id=f"ws_{name}",
                check=setup,
            )
        )
    await settle(rig)
    assert len(copies) == 1
    assert [checks(rig, root)[0]["base"]["result"] for root in roots] == ["fail", "fail"]


def test_a_copy_of_a_tree_leaves_the_repository_as_it_was(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "sub").mkdir(parents=True)
    git(repo, "init", "-q")
    (repo / "a.txt").write_text("one\n")
    (repo / "sub" / "b.txt").write_text("two\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "first")
    (repo / "a.txt").write_text("changed, not committed\n")
    status = git(repo, "status", "--porcelain")
    tree = git(repo, "rev-parse", "HEAD^{tree}").strip()
    copy = tmp_path / "bases" / "one"

    assert gitinfo.materialize(repo / ".git", tmp_path / "objects", tree, copy) is None
    assert (copy / "a.txt").read_text() == "one\n"
    assert (copy / "sub" / "b.txt").read_text() == "two\n"
    assert not (copy / ".git").exists()
    assert git(repo, "status", "--porcelain") == status
    assert (repo / "a.txt").read_text() == "changed, not committed\n"
    assert sorted(p.name for p in copy.parent.iterdir()) == ["one"], "the index is gone"
    assert gitinfo.materialize(repo / ".git", tmp_path / "objects", tree, copy) is not None
    assert gitinfo.materialize(repo / ".git", tmp_path / "objects", "-x", tmp_path / "two")


def test_copies_a_stopped_daemon_left_are_removed(work: Path) -> None:
    leftover = work.parent / "bases" / "base_1" / "deep"
    leftover.mkdir(parents=True)
    (leftover / "file.txt").write_text("x")
    Rig(work)
    assert list((work.parent / "bases").iterdir()) == []


async def test_a_check_with_no_sandbox_or_with_the_network_is_never_run_twice(
    work: Path, repo: Path, copies: list[str]
) -> None:
    rig = Rig(work)
    setups = {
        "a": plain("test -f done.txt", send_backs=0),
        "b": boxed("test -f done.txt", send_backs=0, network=True),
    }
    for name, setup in setups.items():
        folder = worktree(rig, repo, name)
        root = await run_in(rig, folder, name, "!write a.txt x\ndone", setup)
        [entry] = checks(rig, root)
        assert (entry["result"], entry["base"]) == ("fail", None)
    assert copies == []
