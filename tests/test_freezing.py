"""Freezing a folder that is in no git checkout, and what is told of the files no diff shows."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from helpers import git

from elamness import freezing, gitinfo, system
from elamness.freezing import freeze
from elamness.gitinfo import Capture

SECRET = "hunter2-is-not-to-be-copied"


@pytest.fixture
def folder(work: Path) -> Path:
    path = work / "plain"
    path.mkdir()
    (path / "notes.txt").write_bytes(b"one\ntwo\n")  # not text, which is CRLF on Windows
    return path


@pytest.fixture
def store(tmp_path: Path) -> Path:
    path = tmp_path / "state" / "objects"
    path.mkdir(parents=True)
    return path


def _write(folder: Path, name: str, content: str | bytes) -> Path:
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode() if isinstance(content, str) else content)
    return path


def _frozen(folder: Path, store: Path, since: Capture | None = None) -> Capture:
    found = freeze(folder, store, since)
    assert found is not None
    return found


def _changes(before: Capture, after: Capture, store: Path) -> tuple[dict[str, str], list[str]]:
    """Each file in the diff with its counts, as "+1 -2", and the files only named."""
    files, hidden = gitinfo.changes(before, after, store)
    assert files is not None
    return {change.path: f"+{change.added} -{change.deleted}" for change in files}, hidden


def _after(folder: Path, store: Path, before: Capture) -> tuple[dict[str, str], list[str]]:
    return _changes(before, _frozen(folder, store, before), store)


def _held(store: Path, capture: Capture) -> list[str]:
    """The files a capture has a copy of."""
    assert capture.tree
    said = gitinfo._git_at(
        capture.git_dir, store, "ls-tree", "-r", "-z", "--name-only", capture.tree
    )
    return sorted(name for name in (said or "").split("\0") if name)


def _fingerprint(folder: Path) -> dict[str, tuple[int, str]]:
    return {
        path.relative_to(folder).as_posix(): (
            path.stat().st_mtime_ns,
            hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "",
        )
        for path in folder.rglob("*")
    }


# ------------------------------------------------------------ the same as a checkout


def test_new_edited_and_deleted_files_are_in_the_diff(folder: Path, store: Path) -> None:
    _write(folder, "gone.txt", "bye\n")
    untouched = _fingerprint(folder)
    before = _frozen(folder, store)
    assert before.plain and before.root == folder and before.head is None
    assert _fingerprint(folder) == untouched, "freezing wrote to the folder"
    assert not (folder / ".git").exists()

    _write(folder, "notes.txt", "one\n2\n")
    _write(folder, "src/new.py", "print()\n")
    (folder / "gone.txt").unlink()
    after = _frozen(folder, store, before)
    assert _changes(before, after, store) == (
        {"gone.txt": "+0 -1", "notes.txt": "+1 -1", "src/new.py": "+1 -0"},
        [],
    )
    text = gitinfo.patch(after.git_dir, store, before.tree, after.tree)
    assert text and "-two\n+2" in text[0] and "+print()" in text[0]


def test_nothing_changed_gives_the_same_tree(folder: Path, store: Path) -> None:
    before = _frozen(folder, store)
    after = _frozen(folder, store, before)
    assert before.tree and before.tree == after.tree
    assert _changes(before, after, store) == ({}, [])
    assert _frozen(folder, store).tree == before.tree  # and for the next conversation


def test_an_edit_of_the_same_size_a_moment_later_is_seen(folder: Path, store: Path) -> None:
    before = _frozen(folder, store)
    _write(folder, "notes.txt", "one\nTWO\n")
    assert _after(folder, store, before) == ({"notes.txt": "+1 -1"}, [])


def test_an_edit_in_the_second_of_the_last_freeze_is_seen(folder: Path, store: Path) -> None:
    """Git trusts a file's size and time unless it changed in or after the second its index
    was written. So the index the last run left is used with the time it has."""
    target = folder / "notes.txt"
    then = (int(time.time()) - 100) * 1_000_000_000
    os.utime(target, ns=(then, then))
    before = _frozen(folder, store)
    own = store / before.git_dir
    git(own, "config", "core.trustctime", "false")  # so only the modification time counts
    os.utime(own / "index", ns=(then, then))
    target.write_bytes(b"ONE\ntwo\n")
    os.utime(target, ns=(then, then))
    assert _after(folder, store, before) == ({"notes.txt": "+1 -1"}, [])


@pytest.mark.parametrize("top", ["checkout", "home"])
def test_a_folder_its_checkout_ignores_is_frozen_alone(
    work: Path, store: Path, monkeypatch: pytest.MonkeyPatch, top: str
) -> None:
    """Such as a folder below a home directory that is a repository for settings: no diff of
    that repository would show what changes in it."""
    outer = work / top
    inner = outer / "projects" / "site"
    inner.mkdir(parents=True)
    git(outer, "init", "-q")
    (outer / ".gitignore").write_text("*\n" if top == "home" else "projects/\n")
    assert not _frozen(outer, store).plain, "a checkout is in git, before its first commit too"
    git(outer, "add", "-f", ".gitignore")
    git(outer, "commit", "-qm", "settings")
    before = _frozen(inner, store)
    assert before.plain and before.root == inner
    (outer / "beside.txt").write_text("not in the folder\n")
    _write(inner, "index.html", "<p>\n")
    assert _after(inner, store, before) == ({"index.html": "+1 -0"}, [])
    # A folder that holds a tracked file is in git, whatever is ignored there.
    git(outer, "add", "-f", "projects/site/index.html")
    assert not _frozen(inner, store).plain


@pytest.mark.skipif(system.WINDOWS, reason="Windows has no pipes among its files")
@pytest.mark.parametrize("with_git", [True, False])
def test_a_pipe_is_not_a_file(
    folder: Path, store: Path, monkeypatch: pytest.MonkeyPatch, with_git: bool
) -> None:
    if not with_git:
        monkeypatch.setattr(system, "git", lambda: [str(folder / "no-git-here")])
    before = _frozen(folder, store)
    os.mkfifo(folder / "pipe")
    after = _frozen(folder, store, before)
    assert after.marks is not None and sorted(after.marks.dirty) == ["notes.txt"]
    assert after.skipped == before.skipped


def test_a_checkout_is_frozen_as_before(repo: Path, store: Path) -> None:
    found = _frozen(repo / ".", store)
    assert not found.plain and found.git_dir == (repo / ".git").resolve()
    same = gitinfo.capture(repo, store)
    assert same is not None and same.tree == found.tree


def test_an_empty_folder_and_its_first_file(work: Path, store: Path) -> None:
    empty = work / "empty"
    empty.mkdir()
    before = _frozen(empty, store)
    assert before.tree and _held(store, before) == []
    _write(empty, "first.txt", "1\n")
    assert _after(empty, store, before) == ({"first.txt": "+1 -0"}, [])


def test_a_file_becomes_a_folder_and_back(folder: Path, store: Path) -> None:
    before = _frozen(folder, store)
    (folder / "notes.txt").unlink()
    _write(folder, "notes.txt/a.md", "a\n")
    middle = _frozen(folder, store, before)
    changed = {"notes.txt": "+0 -2", "notes.txt/a.md": "+1 -0"}
    assert _changes(before, middle, store) == (changed, [])

    shutil.rmtree(folder / "notes.txt")
    _write(folder, "notes.txt", "one\ntwo\n")
    assert _changes(before, _frozen(folder, store, before), store) == ({}, [])


def test_line_ends_and_programs_of_the_folder_change_nothing(
    folder: Path, store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bytes as they are, and no program a .gitattributes file or a hook could name."""
    home = tmp_path / "home"
    home.mkdir()
    ran = (tmp_path / "ran").as_posix()
    (home / ".gitconfig").write_text(
        f'[core]\n\tautocrlf = true\n[filter "evil"]\n\tclean = "echo x >> {ran}; cat"\n'
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    _write(folder, ".gitattributes", "* filter=evil text eol=lf\n")
    _write(folder, "win.txt", b"a\r\nb\r\n")
    inner = folder / "inner"
    inner.mkdir()
    git(inner, "init", "-q")
    _write(inner, "x.txt", "x\n")
    hook = _write(inner, ".git/hooks/post-index-change", f"#!/bin/sh\necho hook >> {ran}\n")
    hook.chmod(0o755)
    git(inner, "config", "core.fsmonitor", f"echo monitor >> {ran}; false")

    before = _frozen(folder, store)
    _write(folder, "win.txt", b"a\r\nc\r\n")
    after = _frozen(folder, store, before)
    assert _changes(before, after, store) == ({"win.txt": "+1 -1"}, [])
    said = subprocess.run(
        [*system.git(), f"--git-dir={store / after.git_dir}", "show", f"{after.tree}:win.txt"],
        capture_output=True,
        check=True,
    )
    assert said.stdout == b"a\r\nc\r\n"
    assert not Path(ran).exists()


# ------------------------------------------------------------ what is looked at


def test_packages_caches_and_ignored_files_are_left_out(folder: Path, store: Path) -> None:
    _write(folder, ".gitignore", "build/\n")
    _write(folder, "sub/.gitignore", "*.log\n")
    before = _frozen(folder, store)
    for name in (
        "node_modules/pkg/index.js",
        "web/node_modules/pkg/index.js",
        ".venv/bin/python",
        "a/__pycache__/m.pyc",
        ".DS_Store",
        "build/out.js",
        "sub/today.log",
    ):
        _write(folder, name, "x\n")
    _write(folder, "src/venv.py", "x\n")
    after = _frozen(folder, store, before)
    assert _changes(before, after, store) == ({"src/venv.py": "+1 -0"}, [])
    # An edit to one of them is in no diff, and can be told so.
    edited = ["build/out.js", "notes.txt", "node_modules/pkg/index.js", "never/made.txt"]
    assert gitinfo.left_out(after, edited) == ["build/out.js", "node_modules/pkg/index.js"]


def test_a_repository_the_agent_makes_there_hides_nothing(folder: Path, store: Path) -> None:
    before = _frozen(folder, store)
    _write(folder, "notes.txt", "one\n2\n")
    _write(folder, "new.txt", "new\n")
    git(folder, "init", "-q")
    git(folder, "add", "-A")
    git(folder, "commit", "-qm", "mine")
    after = _frozen(folder, store, before)
    assert after.plain
    assert _changes(before, after, store) == ({"new.txt": "+1 -0", "notes.txt": "+1 -1"}, [])


def test_a_new_ignore_file_hides_nothing_that_was_there(folder: Path, store: Path) -> None:
    _write(folder, "sub/data.csv", "1\n")
    before = _frozen(folder, store)
    _write(folder, "notes.txt", "one\n2\n")
    _write(folder, "sub/data.csv", "2\n")
    _write(folder, ".gitignore", "*\n")
    assert _after(folder, store, before) == (
        {".gitignore": "+1 -0", "notes.txt": "+1 -1", "sub/data.csv": "+1 -1"},
        [],
    )


def test_repositories_in_the_folder_are_looked_into(folder: Path, store: Path) -> None:
    one = folder / "one"
    one.mkdir()
    git(one, "init", "-q")
    _write(one, "tracked.txt", "a\n")
    _write(one, ".gitignore", "skip/\n")
    git(one, "add", "-A")
    git(one, "commit", "-qm", "first")
    fresh = one / "deep" / "fresh"  # a repository without a commit, in the first one
    fresh.mkdir(parents=True)
    git(fresh, "init", "-q")
    _write(fresh, "a.txt", "a\n")
    before = _frozen(folder, store)
    held = [".gitignore", "deep/fresh/a.txt", "tracked.txt"]
    assert _held(store, before) == ["notes.txt", *(f"one/{name}" for name in held)]

    _write(one, "tracked.txt", "b\n")
    git(one, "commit", "-qam", "second")  # a commit there does not hide the change
    _write(one, "skip/x", "x\n")
    _write(one, "node_modules/x", "x\n")
    _write(fresh, "b.txt", "b\n")
    changed = {"one/deep/fresh/b.txt": "+1 -0", "one/tracked.txt": "+1 -1"}
    assert _after(folder, store, before) == (changed, [])


def test_a_repository_git_refuses_is_looked_into_by_hand(
    folder: Path, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inner = folder / "inner"
    inner.mkdir()
    git(inner, "init", "-q")
    _write(inner, "a.txt", "a\n")
    _write(inner, "node_modules/x", "x\n")
    real = gitinfo.git_listing

    def refuses(cwd: Path, *args: str, **options: object) -> bytes | None:
        return None if cwd == inner else real(cwd, *args, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(gitinfo, "git_listing", refuses)
    assert _held(store, _frozen(folder, store)) == ["inner/a.txt", "notes.txt"]


@pytest.mark.skipif(system.WINDOWS, reason="a link needs a right there")
def test_a_link_is_its_target_and_is_not_followed(
    folder: Path, store: Path, tmp_path: Path
) -> None:
    _write(tmp_path, "outside/secret.txt", SECRET)
    (folder / "file").symlink_to(tmp_path / "outside" / "secret.txt")
    (folder / "dir").symlink_to(tmp_path / "outside")
    os.mkfifo(folder / "pipe")  # reading one would wait for ever
    before = _frozen(folder, store)
    assert _held(store, before) == ["dir", "file", "notes.txt"]
    _write(tmp_path, "outside/secret.txt", "changed outside")
    assert _after(folder, store, before) == ({}, [])
    (folder / "file").unlink()
    (folder / "file").symlink_to("notes.txt")
    assert _after(folder, store, before) == ({"file": "+1 -1"}, [])


@pytest.mark.skipif(system.WINDOWS, reason="Windows does not take such names")
def test_odd_names(folder: Path, store: Path) -> None:
    names = ["a b.txt", "line\nend.txt", 'quo"te.txt', "-n.txt", ":(top)x.txt", "caf\u00e9.txt"]
    before = _frozen(folder, store)
    for name in names:
        _write(folder, name, "x\n")
    raw = os.fsencode(folder) + b"/not-\xff-text.txt"
    try:
        with open(raw, "wb") as file:
            file.write(b"x\n")
        names.append("not-\ufffd-text.txt")
    except OSError:
        pass  # a Mac refuses a name that is not UTF-8
    changed, hidden = _after(folder, store, before)
    assert sorted(changed) == sorted(names) and hidden == []
    assert set(changed.values()) == {"+1 -0"}


def test_a_name_that_only_changed_its_case(folder: Path, store: Path) -> None:
    before = _frozen(folder, store)
    (folder / "notes.txt").rename(folder / "Notes.txt")
    changed, hidden = _after(folder, store, before)
    assert (changed, hidden) == ({"Notes.txt": "+2 -0", "notes.txt": "+0 -2"}, [])


def test_elamness_own_state_in_the_folder_is_left_out(folder: Path) -> None:
    store = folder / "State" / "objects"
    store.mkdir(parents=True)
    _write(folder, "State/token", SECRET)
    before = _frozen(folder, store)
    assert _held(store, before) == ["notes.txt"]
    assert _after(folder, store, before) == ({}, [])
    assert freeze(folder / "State", store) is None


# ------------------------------------------------------------ files that are only named


def test_a_large_file_is_only_named(
    folder: Path, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gitinfo, "MAX_FILE_BYTES", 20)
    for name in ("same", "edited", "deleted", "shrunk"):
        _write(folder, f"{name}.bin", "x" * 50)
    _write(folder, "grown.txt", "small\n")
    before = _frozen(folder, store)
    assert set(before.skipped) == {"same.bin", "edited.bin", "deleted.bin", "shrunk.bin"}

    _write(folder, "edited.bin", "y" * 50)
    (folder / "deleted.bin").unlink()
    _write(folder, "shrunk.bin", "x")
    _write(folder, "grown.txt", "large\n" * 10)
    _write(folder, "new.bin", "z" * 50)
    _write(folder, "small.txt", "ok\n")
    # None of them is called new or deleted by the diff, which could not say what changed.
    assert _after(folder, store, before) == (
        {"small.txt": "+1 -0"},
        ["deleted.bin", "edited.bin", "grown.txt", "new.bin", "shrunk.bin"],
    )


@pytest.mark.parametrize(
    "name",
    [
        ".env",
        "app/.env.production",
        "prod.env",
        "deploy/id_rsa",
        "tls/Server.KEY",
        ".npmrc",
        ".aws/credentials",
        "credentials.json",
        "config/Secrets.yml",
        ".streamlit/secrets.toml",
        "my-serviceAccountKey.json",
        "site-firebase-adminsdk-x1.json",
        "client_secret_123.apps.json",
        "infra/prod.tfvars",
        "terraform.tfstate.backup",
        ".kube/config",
        ".docker/config.json",
        "passwords.txt",
        "token.json",
        "auth.json",
    ],
)
def test_what_usually_holds_secrets_is_never_copied(folder: Path, store: Path, name: str) -> None:
    _write(folder, name, SECRET)
    before = _frozen(folder, store)
    _write(folder, name, SECRET + "-2")
    after = _frozen(folder, store, before)
    assert _changes(before, after, store) == ({}, [name])
    assert _held(store, after) == ["notes.txt"]
    objects = gitinfo._git_at(
        after.git_dir, store, "cat-file", "--batch-all-objects", "--batch", "--buffer"
    )
    assert objects and "two" in objects and SECRET not in objects


@pytest.mark.parametrize(
    "name",
    [
        ".env.example",
        ".envrc",
        "id_rsa.pub",
        "monkey.py",
        "keys.ts",
        "tokens.json",
        "secret_santa.py",
        "credentials.py",
        "docs/passwords.md",
        "locales/en/auth.json",
        "config",
        "config.json",
        "environment",
    ],
)
def test_what_only_looks_like_a_secret_is_shown(folder: Path, store: Path, name: str) -> None:
    before = _frozen(folder, store)
    _write(folder, name, "x\n")
    assert _after(folder, store, before) == ({name: "+1 -0"}, [])


def test_a_file_only_in_the_cloud_is_never_read(
    folder: Path, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(folder, "far.txt", SECRET)
    far = os.stat(folder / "far.txt").st_ino
    monkeypatch.setattr(system, "only_in_cloud", lambda info: info.st_ino == far)
    before = _frozen(folder, store)
    assert (before.skipped, _held(store, before)) == (("far.txt",), ["notes.txt"])
    assert _after(folder, store, before) == ({}, [])
    os.utime(folder / "far.txt", ns=(1, 1))
    assert _after(folder, store, before) == ({}, ["far.txt"])


@pytest.mark.skipif(
    system.WINDOWS or getattr(os, "geteuid", lambda: 0)() == 0, reason="nothing is unreadable"
)
def test_files_that_cannot_be_read_are_named_and_stop_nothing(folder: Path, store: Path) -> None:
    for name in ("locked.txt", "later.txt"):
        _write(folder, name, "x\n")
    (folder / "locked.txt").chmod(0)
    before = _frozen(folder, store)
    assert before.skipped == ("locked.txt",)
    assert _held(store, before) == ["later.txt", "notes.txt"]

    _write(folder, "later.txt", "changed\n").chmod(0)
    _write(folder, "new.txt", "new\n")
    try:
        # Its old copy stays in the tree: the diff must not say that it was deleted.
        assert _after(folder, store, before) == ({"new.txt": "+1 -0"}, ["later.txt"])
    finally:
        for name in ("locked.txt", "later.txt"):
            (folder / name).chmod(0o644)


def test_past_a_limit_the_smallest_are_copied_and_the_rest_named(
    folder: Path, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(freezing, "MAX_KEPT", 2)
    _write(folder, "a.txt", "x" * 100)
    _write(folder, "b.txt", "b\n")
    before = _frozen(folder, store)
    assert (_held(store, before), before.skipped) == (["b.txt", "notes.txt"], ("a.txt",))
    _write(folder, "b.txt", "B\n")
    _write(folder, "c.txt", "c\n")
    assert _after(folder, store, before) == ({"b.txt": "+1 -1"}, ["c.txt"])

    monkeypatch.setattr(freezing, "MAX_KEPT_BYTES", 5)
    other = _frozen(folder, store)
    assert _held(store, other) == ["b.txt", "c.txt"]


@pytest.mark.parametrize(
    "limit", [("MAX_FILES", 2), ("LIST_SECONDS", -1.0), ("MAX_LISTING", 8)], ids=lambda one: one[0]
)
def test_a_folder_too_large_to_look_through_is_not_compared(
    folder: Path, store: Path, monkeypatch: pytest.MonkeyPatch, limit: tuple[str, float]
) -> None:
    for number in range(5):
        _write(folder, f"{number}.txt", "x")
    monkeypatch.setattr(freezing, *limit)
    assert freeze(folder, store) is None


def test_a_copy_that_runs_out_of_time_names_the_rest(
    folder: Path, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _frozen(folder, store)
    _write(folder, "notes.txt", "one\n2\n")
    _write(folder, "new.txt", "new\n")
    monkeypatch.setattr(freezing, "KEEP_SECONDS", -1.0)
    assert _after(folder, store, before) == ({}, ["new.txt", "notes.txt"])


# ------------------------------------------------------------ git itself


def test_without_git_changes_are_told_by_size_and_time(
    folder: Path, store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(system, "git", lambda: [str(tmp_path / "no-git-here")])
    _write(folder, "gone.txt", "x")
    _write(folder, "same.txt", "x")
    _write(folder, "node_modules/x", "x")
    before = _frozen(folder, store)
    assert before.plain and before.tree is None
    _write(folder, "notes.txt", "more than there was\n")
    _write(folder, "sub/new.txt", "new\n")
    _write(folder, "node_modules/y", "y")
    (folder / "gone.txt").unlink()
    after = _frozen(folder, store, before)
    names = ["gone.txt", "notes.txt", "sub/new.txt"]
    assert gitinfo.changes(before, after, store) == (None, names)


@pytest.mark.parametrize("packs", [True, False])
def test_many_new_files(
    folder: Path, store: Path, monkeypatch: pytest.MonkeyPatch, packs: bool
) -> None:
    if packs and not freezing._packs():
        pytest.skip("this git writes a pack for each file")
    monkeypatch.setattr(freezing, "_packs", lambda: packs)
    before = _frozen(folder, store)
    for number in range(150):
        _write(folder, f"many/{number}.txt", f"{number}\n")
    after = _frozen(folder, store, before)
    changed, hidden = _changes(before, after, store)
    assert (len(changed), hidden) == (150, [])
    kept = [path for path in (store / after.git_dir / "objects").rglob("*") if path.is_file()]
    assert len(kept) < 50 if packs else len(kept) > 150


def test_what_the_last_run_left_never_decides(folder: Path, store: Path) -> None:
    """The index kept for speed may be another run's, cut short, or name what is gone."""
    before = _frozen(folder, store)
    own = store / before.git_dir
    _write(folder, "notes.txt", "one\n2\n")
    _write(folder, "other.txt", "of another run\n")
    _frozen(folder, store)
    (folder / "other.txt").unlink()
    assert _after(folder, store, before) == ({"notes.txt": "+1 -1"}, [])

    (own / "index").write_bytes((own / "index").read_bytes()[:40])
    assert _after(folder, store, before) == ({"notes.txt": "+1 -1"}, [])

    system.remove_tree(own / "objects")  # git writes these read-only
    (own / "objects").mkdir()
    after = _frozen(folder, store, before)
    assert gitinfo.changes(before, after, store) == (None, ["notes.txt"])


def test_runs_that_share_a_folder_can_be_frozen_at_once(folder: Path, store: Path) -> None:
    for number in range(30):
        _write(folder, f"{number}.txt", f"{number}\n")
    with ThreadPoolExecutor(8) as pool:
        found = list(pool.map(lambda _: freeze(folder, store), range(8)))
    assert len({one.tree for one in found if one}) == 1 and all(found)
    assert [path.name for path in store.iterdir()] == [found[0].git_dir.name]


def test_the_state_directory_may_move(folder: Path, store: Path) -> None:
    before = _frozen(folder, store)
    _write(folder, "notes.txt", "one\n2\n")
    after = _frozen(folder, store, before)
    moved = store.parent.with_name("moved")
    store.parent.rename(moved)
    assert _changes(before, after, moved / "objects") == ({"notes.txt": "+1 -1"}, [])
    copy = moved / "copy"
    assert gitinfo.materialize(after.git_dir, moved / "objects", after.tree or "", copy) is None
    assert (copy / "notes.txt").read_text() == "one\n2\n"


def test_a_folder_that_is_gone_is_told(folder: Path, store: Path) -> None:
    _write(folder, "a.txt", "a\n")
    before = _frozen(folder, store)
    shutil.rmtree(folder)
    after = freeze(folder, store, before)
    if after is not None:  # git cannot work in a folder that is not there
        assert gitinfo.changes(before, after, store)[1] == ["a.txt", "notes.txt"]
