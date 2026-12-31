"""Freezing a working tree, and diffing two frozen trees."""

from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path

import pytest
from helpers import git

from elamness import system
from elamness.gitinfo import Capture, FileChange, capture, changed_files, changes, patch


@pytest.fixture
def store(tmp_path: Path) -> Path:
    path = tmp_path / "objects"
    path.mkdir()
    return path


def _fingerprint(repo: Path) -> dict[str, object]:
    """Everything in a repository that freezing must leave alone."""
    git_dir = repo / ".git"
    objects = sorted(
        str(path.relative_to(git_dir))
        for path in (git_dir / "objects").rglob("*")
        if path.is_file()
    )
    return {
        "index": hashlib.sha256((git_dir / "index").read_bytes()).hexdigest(),
        "objects": objects,
        "refs": git(repo, "for-each-ref"),
        "head": git(repo, "rev-parse", "HEAD"),
        "stash": git(repo, "stash", "list"),
        "status": git(repo, "status", "--porcelain=v1", "--untracked-files=all"),
    }


def _paths(found: list[FileChange] | None) -> list[str]:
    assert found is not None
    return [change.path for change in found]


def test_a_directory_that_is_not_a_checkout(tmp_path: Path, store: Path) -> None:
    assert capture(tmp_path, store) is None
    assert changed_files(tmp_path, store, None, None) is None
    assert patch(tmp_path, store, None, "abc") is None


def test_nothing_changed_gives_the_same_tree(repo: Path, store: Path) -> None:
    before = capture(repo, store)
    after = capture(repo, store)
    assert before is not None and after is not None
    assert before.tree and before.tree == after.tree
    assert changed_files(before.git_dir, store, before.tree, after.tree) == []
    assert patch(before.git_dir, store, before.tree, after.tree) == ("", False)


def test_edits_new_files_and_deletions_are_in_the_diff(repo: Path, store: Path) -> None:
    (repo / "old.txt").write_text("going away\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "second")
    before = capture(repo, store)

    (repo / "README.md").write_bytes(b"hello\nand more\n")
    (repo / "src").mkdir()
    (repo / "src" / "new.py").write_text("x = 1\ny = 2\n")
    (repo / "old.txt").unlink()
    after = capture(repo, store)

    assert before is not None and after is not None
    found = changed_files(before.git_dir, store, before.tree, after.tree)
    assert found == [
        FileChange("README.md", 1, 0),
        FileChange("old.txt", 0, 1),
        FileChange("src/new.py", 2, 0),
    ]
    text, cut = patch(before.git_dir, store, before.tree, after.tree) or ("", True)
    assert not cut
    assert "+and more" in text and "+x = 1" in text and "-going away" in text
    assert "new file mode" in text and "deleted file mode" in text


def test_a_checkout_that_was_already_dirty(repo: Path, store: Path) -> None:
    (repo / "README.md").write_text("my own unsaved edit\n")
    (repo / "mine.txt").write_text("not committed\n")
    (repo / "staged.txt").write_text("staged by me\n")
    git(repo, "add", "staged.txt")
    before = capture(repo, store)

    (repo / "README.md").write_text("my own unsaved edit\nplus the agent\n")
    (repo / "agent.txt").write_text("made by the agent\n")
    after = capture(repo, store)

    assert before is not None and after is not None
    # Only what happened in between: the person's own edits are the starting point.
    assert _paths(changed_files(before.git_dir, store, before.tree, after.tree)) == [
        "README.md",
        "agent.txt",
    ]
    text, _ = patch(before.git_dir, store, before.tree, after.tree) or ("", True)
    assert "+plus the agent" in text
    assert "my own unsaved edit" in text and "+my own unsaved edit" not in text
    assert "mine.txt" not in text and "staged.txt" not in text


def test_freezing_leaves_the_repository_untouched(repo: Path, store: Path) -> None:
    (repo / "README.md").write_text("dirty\n")
    (repo / "staged.txt").write_text("staged\n")
    git(repo, "add", "staged.txt")
    (repo / "untracked.txt").write_text("new\n")
    wanted = _fingerprint(repo)

    first = capture(repo, store)
    (repo / "later.txt").write_text("later\n")
    second = capture(repo, store)
    assert first is not None and second is not None and first.tree != second.tree
    (repo / "later.txt").unlink()

    assert _fingerprint(repo) == wanted
    # The objects the trees needed went to Elamness's own directory instead.
    assert any(path.is_file() for path in store.rglob("*"))


def test_what_is_told_of_a_file_that_is_too_large(repo: Path, store: Path) -> None:
    def frozen(since: Capture | None = None) -> Capture:
        found = capture(repo, store, max_file_bytes=20, since=since)
        assert found is not None
        return found

    large, other = "x" * 50 + "\n", "y" * 50 + "\n"
    (repo / "tracked.csv").write_text(large)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "data")
    for name in ("same", "edited", "gone", "smaller", "committed", "ignored", "ignored-edited"):
        (repo / f"{name}.csv").write_text(large)
    before = frozen()

    (repo / "tracked.csv").write_text(other)
    (repo / "edited.csv").write_text(other)
    os.utime(repo / "edited.csv", ns=(1, 1))
    (repo / "gone.csv").unlink()
    (repo / "smaller.csv").write_text("1\n")
    git(repo, "add", "committed.csv")
    git(repo, "commit", "-qm", "more")
    (repo / "ignored-edited.csv").write_text(other)
    os.utime(repo / "ignored-edited.csv", ns=(1, 1))
    (repo / ".gitignore").write_text("ignored*\n")
    (repo / "new.csv").write_text(large)

    files, unshown = changes(before, frozen(before), store)
    # What git has by now is in the diff with all its lines. The rest is named if it changed.
    assert files == [
        FileChange(".gitignore", 1, 0),
        FileChange("committed.csv", 1, 0),
        FileChange("smaller.csv", 1, 0),
    ]
    assert unshown == ["edited.csv", "gone.csv", "ignored-edited.csv", "new.csv", "tracked.csv"]


def test_freezing_starts_no_program_the_repository_names(
    repo: Path, store: Path, tmp_path: Path
) -> None:
    """A hook planted by one run must not run, with nobody asked, when Elamness looks."""
    ran = (tmp_path / "ran").as_posix()
    for name in ("post-index-change", "pre-commit", "fsmonitor-watchman"):
        hook = repo / ".git" / "hooks" / name
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f"#!/bin/sh\necho {name} >> {ran}\n")
        hook.chmod(0o755)
    git(repo, "config", "core.fsmonitor", ".git/hooks/fsmonitor-watchman")
    before = capture(repo, store)
    (repo / "README.md").write_text("changed\n")
    after = capture(repo, store)
    assert before is not None and after is not None
    changed = changed_files(before.git_dir, store, before.tree, after.tree)
    assert _paths(changed) == ["README.md"]
    assert not Path(ran).exists()


def test_a_same_size_edit_in_the_second_the_index_was_written_is_frozen(
    repo: Path, store: Path
) -> None:
    """Git trusts a file's size and time unless the file changed in or after the second its
    index was written; then it compares content. Freezing works on a copy of the index, and
    the copy must keep the index's own time, or such an edit is left out of the tree."""
    git(repo, "config", "core.trustctime", "false")  # so only the modification time counts
    target = repo / "README.md"
    then = (int(time.time()) - 100) * 1_000_000_000  # one whole second, well in the past
    os.utime(target, ns=(then, then))
    git(repo, "update-index", "--refresh")
    # As if the checkout and its index had been written in that same second.
    os.utime(repo / ".git" / "index", ns=(then, then))
    before = capture(repo, store)
    assert len(target.read_bytes()) == len(b"HELLO\n")
    with open(target, "r+", newline="\n") as handle:
        handle.write("HELLO\n")
    os.utime(target, ns=(then, then))
    after = capture(repo, store)

    assert before is not None and after is not None
    assert _paths(changed_files(before.git_dir, store, before.tree, after.tree)) == ["README.md"]
    assert os.stat(repo / ".git" / "index").st_mtime_ns == then  # the index itself is as it was


def test_when_the_agent_commits_its_work(repo: Path, store: Path) -> None:
    before = capture(repo, store)
    (repo / "feature.py").write_text("def f():\n    return 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "by the agent")
    (repo / "loose.txt").write_text("left uncommitted\n")
    after = capture(repo, store)

    assert before is not None and after is not None and before.head != after.head
    assert _paths(changed_files(before.git_dir, store, before.tree, after.tree)) == [
        "feature.py",
        "loose.txt",
    ]


def test_a_binary_file_is_listed_without_line_counts(repo: Path, store: Path) -> None:
    before = capture(repo, store)
    (repo / "picture.bin").write_bytes(bytes(range(256)) * 4)
    after = capture(repo, store)

    assert before is not None and after is not None
    assert changed_files(before.git_dir, store, before.tree, after.tree) == [
        FileChange("picture.bin", None, None)
    ]
    text, _ = patch(before.git_dir, store, before.tree, after.tree) or ("", True)
    assert "Binary files" in text and "picture.bin" in text


def test_a_large_file_is_skipped_and_said_so(repo: Path, store: Path) -> None:
    before = capture(repo, store, max_file_bytes=1000)
    (repo / "big.dat").write_text("x" * 5000)
    (repo / "small.txt").write_text("fits\n")
    after = capture(repo, store, max_file_bytes=1000)

    assert before is not None and after is not None
    assert after.skipped == ("big.dat",)
    assert _paths(changed_files(before.git_dir, store, before.tree, after.tree)) == ["small.txt"]
    # Nothing of the large file was copied into the object directory.
    copied = sum(path.stat().st_size for path in store.rglob("*") if path.is_file())
    assert copied < 4000


def test_ignored_files_are_not_part_of_a_tree(repo: Path, store: Path) -> None:
    (repo / ".gitignore").write_text("secret.env\nbuild/\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "ignore")
    before = capture(repo, store)
    (repo / "secret.env").write_text("TOKEN=abc\n")
    (repo / "build").mkdir()
    (repo / "build" / "out.o").write_text("object\n")
    (repo / "kept.txt").write_text("seen\n")
    after = capture(repo, store)

    assert before is not None and after is not None
    assert _paths(changed_files(before.git_dir, store, before.tree, after.tree)) == ["kept.txt"]


def test_a_long_diff_is_cut_and_said_so(repo: Path, store: Path) -> None:
    before = capture(repo, store)
    (repo / "long.txt").write_text("".join(f"line {n}\n" for n in range(2000)))
    after = capture(repo, store)

    assert before is not None and after is not None
    text, cut = patch(before.git_dir, store, before.tree, after.tree, limit=500) or ("", False)
    assert cut and len(text) == 500


def test_a_worktree_shares_its_repository_objects(repo: Path, store: Path, work: Path) -> None:
    tree = work / "tree"
    git(repo, "worktree", "add", "-q", "-b", "side", str(tree))
    before = capture(tree, store)
    (tree / "side.txt").write_text("in the worktree\n")
    after = capture(tree, store)

    assert before is not None and after is not None
    assert before.root == tree.resolve()
    assert before.git_dir == (repo / ".git").resolve()
    assert _paths(changed_files(before.git_dir, store, before.tree, after.tree)) == ["side.txt"]
    # The diff can still be read after the worktree is gone.
    git(repo, "worktree", "remove", "--force", str(tree))
    text, _ = patch(before.git_dir, store, before.tree, after.tree) or ("", True)
    assert "+in the worktree" in text


def test_a_checkout_with_no_commit_yet(work: Path, store: Path) -> None:
    fresh = work / "fresh"
    fresh.mkdir()
    git(fresh, "init", "-q")
    before = capture(fresh, store)
    (fresh / "first.txt").write_text("hello\n")
    after = capture(fresh, store)

    assert before is not None and after is not None and before.head is None
    assert before.tree and after.tree
    assert _paths(changed_files(before.git_dir, store, before.tree, after.tree)) == ["first.txt"]


def test_an_unreadable_file_does_not_stop_the_rest(repo: Path, store: Path) -> None:
    if system.WINDOWS:
        pytest.skip("a mode does not stop a read on Windows")
    if os.geteuid() == 0:
        pytest.skip("root can read everything")
    before = capture(repo, store)
    locked = repo / "locked.txt"
    locked.write_text("no access\n")
    locked.chmod(0)
    (repo / "open.txt").write_text("readable\n")
    try:
        after = capture(repo, store)
    finally:
        locked.chmod(0o644)

    assert before is not None and after is not None and after.tree
    assert "open.txt" in _paths(changed_files(before.git_dir, store, before.tree, after.tree))
