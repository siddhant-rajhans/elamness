from __future__ import annotations

from pathlib import Path

from helpers import git

from elamness.gitinfo import changed_paths, snapshot


def _changed(repo: Path, act) -> list[str] | None:
    before = snapshot(repo)
    act()
    return changed_paths(before, snapshot(repo))


def test_a_directory_that_is_not_a_checkout(tmp_path: Path) -> None:
    assert snapshot(tmp_path) is None
    assert changed_paths(None, None) is None


def test_nothing_changed(repo: Path) -> None:
    assert _changed(repo, lambda: None) == []


def test_new_and_edited_files_are_listed(repo: Path) -> None:
    def act() -> None:
        (repo / "README.md").write_text("hello, world\n")
        (repo / "src").mkdir()
        (repo / "src" / "new.py").write_text("x = 1\n")

    assert _changed(repo, act) == ["README.md", "src/new.py"]


def test_a_checkout_that_was_already_dirty(repo: Path) -> None:
    (repo / "README.md").write_text("edited before the session\n")
    (repo / "notes.txt").write_text("mine\n")

    assert _changed(repo, lambda: None) == []
    assert _changed(repo, lambda: (repo / "other.txt").write_text("new\n")) == ["other.txt"]
    # A file that was already dirty and is edited again still counts.
    assert _changed(repo, lambda: (repo / "notes.txt").write_text("mine, edited more\n")) == [
        "notes.txt"
    ]


def test_work_the_agent_committed_itself(repo: Path) -> None:
    def act() -> None:
        (repo / "feature.py").write_text("y = 2\n")
        (repo / "README.md").write_text("hello again\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "add feature")

    assert _changed(repo, act) == ["README.md", "feature.py"]


def test_a_reverted_edit_is_reported(repo: Path) -> None:
    (repo / "README.md").write_text("someone's unsaved work\n")
    assert _changed(repo, lambda: git(repo, "checkout", "--", "README.md")) == ["README.md"]


def test_a_rename_reports_the_new_path(repo: Path) -> None:
    assert _changed(repo, lambda: git(repo, "mv", "README.md", "GUIDE.md")) == ["GUIDE.md"]


def test_the_first_commit_in_an_empty_repository(work: Path) -> None:
    fresh = work / "fresh"
    fresh.mkdir()
    git(fresh, "init", "-q")

    def act() -> None:
        (fresh / "a.txt").write_text("a\n")
        git(fresh, "add", "-A")
        git(fresh, "commit", "-q", "-m", "first")

    assert _changed(fresh, act) == ["a.txt"]


def test_paths_are_relative_to_the_checkout_root(repo: Path) -> None:
    inner = repo / "pkg"
    inner.mkdir()
    before = snapshot(inner)
    (inner / "mod.py").write_text("z = 3\n")
    assert changed_paths(before, snapshot(inner)) == ["pkg/mod.py"]
