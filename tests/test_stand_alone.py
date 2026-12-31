"""A copy of a checkout with a repository of its own, for a task that is run again.

An agent that works in it must find the project as it was then: the history up to that moment,
what was not committed yet, and no trace of how the task was solved later.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from helpers import git

from elamness import gitinfo


def listing(folder: Path) -> dict[str, bytes]:
    """Every file below a folder, with what is in it. Not its time: git may renew that of an
    object it finds instead of writing one of its own, as it does for any worktree."""
    return {
        str(path.relative_to(folder)): path.read_bytes()
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


@pytest.fixture
def then(repo: Path, tmp_path: Path) -> gitinfo.Capture:
    """The repository as an agent found it, with work under way, and what came after."""
    (repo / "src").mkdir()
    (repo / "src" / "sum.py").write_bytes(b"def add(a, b):\n    return a - b\n")
    (repo / ".gitignore").write_bytes(b"*.log\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "second")
    (repo / "README.md").write_bytes(b"hello, not committed\n")
    (repo / "note.txt").write_bytes(b"new and not added\n")
    (repo / "out.log").write_bytes(b"ignored\n")
    store = tmp_path / "objects"
    store.mkdir()
    found = gitinfo.capture(repo, store)
    assert found is not None
    (repo / "src" / "sum.py").write_bytes(b"def add(a, b):\n    return a + b\n")
    git(repo, "commit", "-q", "-am", "the solution")
    git(repo, "branch", "later-work")
    git(repo, "tag", "v2")
    git(repo, "remote", "add", "origin", "https://example.invalid/x.git")
    return found


def made(then: gitinfo.Capture, tmp_path: Path) -> Path:
    copy = tmp_path / "copies" / "repo"
    head, tree = str(then.head), str(then.tree)
    assert gitinfo.stand_alone(then.git_dir, tmp_path / "objects", tree, head, copy) is None
    return copy


def test_it_is_the_project_as_it_was(then: gitinfo.Capture, tmp_path: Path) -> None:
    copy = made(then, tmp_path)
    # Its lines end as in every checkout there: on Windows as core.autocrlf says.
    assert (copy / "src" / "sum.py").read_text() == "def add(a, b):\n    return a - b\n"
    assert (copy / "note.txt").exists() and not (copy / "out.log").exists()
    assert git(copy, "log", "--format=%s").split() == ["second", "first"]
    assert git(copy, "status", "--porcelain").splitlines() == [" M README.md", "?? note.txt"]
    assert git(copy, "diff", "--stat").splitlines()[0].split()[0] == "README.md"
    # An agent can commit there, and look at an old version of a file.
    git(copy, "commit", "-q", "-am", "mine")
    assert git(copy, "show", "HEAD~2:README.md") == "hello\n"


def test_nothing_in_it_leads_to_what_came_later(then: gitinfo.Capture, tmp_path: Path) -> None:
    copy = made(then, tmp_path)
    assert git(copy, "log", "--all", "--reflog", "--format=%s").split() == ["second", "first"]
    assert git(copy, "branch", "-a").split() == ["*", "main"]
    assert git(copy, "for-each-ref", "--format=%(refname)").split() == ["refs/heads/main"]
    assert not git(copy, "remote") and not git(copy, "stash", "list")
    assert len(git(copy, "worktree", "list").splitlines()) == 1
    assert "solution" not in git(copy, "log", "-g", "--all", "--format=%gs")
    assert not (copy / ".git" / "hooks").exists()


def test_the_persons_repository_is_left_alone(
    then: gitinfo.Capture, repo: Path, tmp_path: Path
) -> None:
    before = listing(repo)
    copy = made(then, tmp_path)
    (copy / "src" / "sum.py").write_text("changed\n")
    git(copy, "commit", "-q", "-am", "mine")
    git(copy, "gc", "-q", "--prune=now")
    assert listing(repo) == before


def test_freezing_it_gives_the_tree_it_was_made_from(then: gitinfo.Capture, tmp_path: Path) -> None:
    copy = made(then, tmp_path)
    again = gitinfo.capture(copy, tmp_path / "objects")
    assert again is not None and again.tree == then.tree and again.head == then.head
    assert again.git_dir == (copy / ".git").resolve()
    # What it changes can still be shown once its files are gone, from its small repository.
    (copy / "src" / "sum.py").write_text("changed\n")
    after = gitinfo.capture(copy, tmp_path / "objects")
    assert after is not None
    for path in (copy / "src" / "sum.py", copy / "note.txt", copy / "README.md"):
        os.unlink(path)
    (copy / ".git" / "index").unlink()
    found = gitinfo.changed_files(after.git_dir, tmp_path / "objects", again.tree, after.tree)
    assert [change.path for change in found or []] == ["src/sum.py"]


def test_settings_for_how_files_are_written_come_along(
    repo: Path, tmp_path: Path, then: gitinfo.Capture
) -> None:
    git(repo, "config", "core.eol", "lf")
    git(repo, "config", "core.sshCommand", "a-program")
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "exclude").write_text("note.txt\n")
    copy = made(then, tmp_path)
    assert git(copy, "config", "--local", "core.eol").strip() == "lf"
    assert "a-program" not in (copy / ".git" / "config").read_text()
    assert git(copy, "status", "--porcelain").splitlines() == [" M README.md"]


def test_a_shallow_repository(repo: Path, tmp_path: Path) -> None:
    for number in range(3):
        (repo / "README.md").write_text(f"{number}\n")
        git(repo, "commit", "-q", "-am", f"change {number}")
    shallow = tmp_path / "work" / "shallow"
    git(tmp_path, "clone", "-q", "--depth", "2", repo.as_uri(), str(shallow))
    store = tmp_path / "objects"
    store.mkdir()
    found = gitinfo.capture(shallow, store)
    assert found is not None
    copy = tmp_path / "copy" / "shallow"
    why = gitinfo.stand_alone(found.git_dir, store, str(found.tree), str(found.head), copy)
    assert why is None
    assert git(copy, "log", "--format=%s").splitlines() == ["change 2", "change 1"]


def test_a_linked_worktree_and_sha256(repo: Path, tmp_path: Path) -> None:
    linked = tmp_path / "work" / "linked"
    git(repo, "worktree", "add", "-q", "-b", "side", str(linked))
    modern = tmp_path / "work" / "modern"
    modern.mkdir()
    git(modern, "init", "-q", "--object-format=sha256")
    (modern / "a.txt").write_bytes(b"a\n")
    git(modern, "add", "-A")
    git(modern, "commit", "-q", "-m", "only")
    store = tmp_path / "objects"
    store.mkdir()
    for number, place in enumerate((linked, modern)):
        found = gitinfo.capture(place, store)
        assert found is not None
        copy = tmp_path / f"copy-{number}" / "project"
        why = gitinfo.stand_alone(found.git_dir, store, str(found.tree), str(found.head), copy)
        assert why is None
        assert git(copy, "status", "--porcelain") == ""
        assert git(copy, "rev-parse", "HEAD").strip() == found.head


def test_what_cannot_be_copied_is_said(then: gitinfo.Capture, tmp_path: Path) -> None:
    store, tree = tmp_path / "objects", str(then.tree)
    for head in ("", "--all", "0" * 40):
        why = gitinfo.stand_alone(then.git_dir, store, tree, head, tmp_path / "x")
        assert why and "commit" in why and not (tmp_path / "x").exists()
    why = gitinfo.stand_alone(then.git_dir, store, "0" * 40, str(then.head), tmp_path / "y")
    assert why and "could not copy the tree" in why
