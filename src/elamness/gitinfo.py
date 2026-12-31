"""What changed in a git checkout between two points in time.

Used to tell a person which files a session touched and to show the diff. The
working tree is frozen as a git tree before and after a run, so the result is
right in a checkout that was already dirty and when the agent commits its own
work. Freezing never touches the checkout: it uses a throwaway index, and new
objects go to a directory of Elamness's own, not into the repository.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
import threading
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from . import system
from .agents.env import child_env

# A changed file larger than this is left out of a frozen tree, and listed as skipped.
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_EXCLUDES = 500
PATCH_LIMIT = 400_000
# Who makes the few commits that are Elamness's own and not the person's.
IDENTITY = {
    f"GIT_{role}_{part}": value
    for role in ("AUTHOR", "COMMITTER")
    for part, value in (("NAME", "Elamness"), ("EMAIL", "elamness@localhost"))
}
# For a patch Elamness reads itself, never shown: enough for thousands of test files.
NAMED_PATCH_LIMIT = 8_000_000
# Looking at a folder starts none of the programs its repository names: no file monitor, and
# no hook, though writing even a throwaway index would run one (post-index-change).
NO_PROGRAMS = ("-c", "core.fsmonitor=false", "-c", f"core.hooksPath={system.NO_HOOKS}")

# (status code, size, modification time) of one path git reports as not clean.
Mark = tuple[str, int, int]


@dataclass(frozen=True)
class Snapshot:
    root: Path
    head: str | None
    dirty: dict[str, Mark] = field(default_factory=dict)


def git(
    cwd: Path, *args: str, timeout: float = 30.0, env: Mapping[str, str] | None = None
) -> str | None:
    """Run a git command and return its output, or None if it failed."""
    said = git_bytes(cwd, *args, timeout=timeout, env=env)
    return None if said is None else _text(said)


def git_bytes(
    cwd: Path,
    *args: str,
    timeout: float = 30.0,
    env: Mapping[str, str] | None = None,
    feed: bytes = b"",
) -> bytes | None:
    """The same with the output as it came, for file names, which need not be text. `feed`
    is what the command reads."""
    try:
        done = subprocess.run(  # noqa: S603 - fixed program, no shell
            [*system.git(), *NO_PROGRAMS, "-C", str(cwd), *args],
            input=feed,
            capture_output=True,
            timeout=timeout,
            env={
                **child_env(),
                "GIT_OPTIONAL_LOCKS": "0",
                "GIT_TERMINAL_PROMPT": "0",
                **(env or {}),
            },
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout if done.returncode == 0 else None


def git_listing(
    cwd: Path, *args: str, timeout: float, most: int, env: Mapping[str, str] | None = None
) -> bytes | None:
    """What a git command prints, up to `most` bytes, where it is stopped: there is no telling
    how much a folder holds. None if it failed or took too long."""
    try:
        with subprocess.Popen(  # noqa: S603 - fixed program, no shell
            [*system.git(), *NO_PROGRAMS, "-C", str(cwd), *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={
                **child_env(),
                "GIT_OPTIONAL_LOCKS": "0",
                "GIT_TERMINAL_PROMPT": "0",
                **(env or {}),
            },
        ) as listing:
            clock = threading.Timer(timeout, listing.kill)
            clock.start()
            try:
                said = listing.stdout.read(most) if listing.stdout else b""
                if len(said) >= most:
                    listing.kill()
                    return said
            finally:
                clock.cancel()
    except OSError:
        return None
    return said if listing.returncode == 0 else None


def _text(said: bytes) -> str:
    """What git printed, with every line end as a new line."""
    return said.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")


def version() -> str | None:
    """The version of the git Elamness uses, or None when there is none that works."""
    said = git(Path.home(), "--version")
    return said.strip().removeprefix("git version ") if said else None


def git_run(
    cwd: Path,
    *args: str,
    timeout: float = 120.0,
    env: Mapping[str, str] | None = None,
    feed: bytes = b"",
) -> tuple[int, str]:
    """Run a git command that changes something. Returns its exit code and all it printed.
    `feed` is what it reads."""
    try:
        done = subprocess.run(  # noqa: S603 - fixed program, no shell
            [*system.git(), "-c", "core.fsmonitor=false", "-C", str(cwd), *args],
            input=feed,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            env={**child_env(), "GIT_TERMINAL_PROMPT": "0", **(env or {})},
            check=False,
        )
    except subprocess.TimeoutExpired:
        return 124, "git took too long"
    except OSError as exc:
        return 127, f"git could not be run: {exc.strerror or exc}"
    return done.returncode, _text(done.stdout)


def checkout_root(cwd: Path) -> Path | None:
    """The checkout a directory is in, found without running git. None if there is none."""
    for directory in (cwd, *cwd.parents):
        if (directory / ".git").exists():
            return directory
    return None


def leaves_out(root: Path, cwd: Path) -> bool:
    """Whether a checkout ignores a folder in it, as a repository that keeps a home directory's
    settings ignores all else there: no diff of the checkout shows a change in that folder."""
    # Git says so of the checkout's own folder too, while it ignores "*" and tracks nothing.
    return cwd != root and git_run(cwd, *NO_PROGRAMS, "check-ignore", "-q", ".")[0] == 0


def snapshot(cwd: Path) -> Snapshot | None:
    """Record the state of the checkout that contains `cwd`. None if there is none."""
    top = git(cwd, "rev-parse", "--show-toplevel")
    if not top or not top.strip():
        return None
    root = Path(top.strip())
    head = git(root, "rev-parse", "--verify", "--quiet", "HEAD")
    status = git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if status is None:
        return None
    dirty: dict[str, Mark] = {}
    fields = status.split("\0")
    index = 0
    while index < len(fields):
        entry = fields[index]
        index += 1
        if len(entry) < 4:
            continue
        code, path = entry[:2], entry[3:]
        if "R" in code or "C" in code:
            index += 1  # a rename or copy is followed by the path it came from
        dirty[path] = (code, *_stat(root / path))
    return Snapshot(root=root, head=head.strip() if head else None, dirty=dirty)


def changed_paths(before: Snapshot | None, after: Snapshot | None) -> list[str] | None:
    """Paths, relative to the checkout root, that differ between two snapshots."""
    if after is None:
        return None
    if before is None:
        before = Snapshot(root=after.root, head=after.head)
    paths = {path for path, mark in after.dirty.items() if before.dirty.get(path) != mark}
    paths.update(path for path in before.dirty if path not in after.dirty)
    if after.head and after.head != before.head:
        if before.head:
            names = git(after.root, "diff", "--name-only", "-z", before.head, after.head)
        else:
            names = git(after.root, "ls-tree", "-r", "--name-only", "-z", after.head)
        if names:
            paths.update(name for name in names.split("\0") if name)
    return sorted(map(_printable, paths))


def _printable(name: str) -> str:
    """A file name as text. One that is not UTF-8 can be neither stored nor sent."""
    return name.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def _stat(path: Path) -> tuple[int, int]:
    try:
        info = os.lstat(path)
    except OSError:
        return (-1, -1)
    return (info.st_size, info.st_mtime_ns)


# ------------------------------------------------------------- frozen trees


@dataclass(frozen=True)
class Capture:
    """The working tree of a checkout, frozen as a git tree at one moment.

    A folder that is in no checkout is `plain`: see freezing.py. Its `git_dir` is one of
    Elamness's own, named by its place in the object store, and its `marks` hold every file.
    """

    root: Path
    git_dir: Path
    head: str | None
    tree: str | None
    skipped: tuple[str, ...] = ()
    marks: Snapshot | None = None
    plain: bool = False


@dataclass(frozen=True)
class FileChange:
    """One path that differs between two trees. The counts are None for a binary file."""

    path: str
    added: int | None
    deleted: int | None


def capture(
    cwd: Path, store: Path, max_file_bytes: int | None = None, since: Capture | None = None
) -> Capture | None:
    """Freeze the working tree that contains `cwd`. None if it is not a git checkout.

    The checkout's own index, branches, refs and object store are not written to.
    The tree is built in a copy of the index, and the objects it needs are written
    under `store`. Files git ignores are not part of the tree. `tree` is None when
    the tree could not be written; `marks` still says which paths look changed.

    `since` is the capture this one will be compared with. A file it holds that is too large
    by now stays in the tree as it was, or the diff would say that it was deleted.
    """
    marks = snapshot(cwd)
    if marks is None:
        return None
    root = marks.root
    common = git(root, "rev-parse", "--git-common-dir")
    index = git(root, "rev-parse", "--git-path", "index")
    if not common or not common.strip() or not index or not index.strip():
        return None
    git_dir = (root / common.strip()).resolve()
    real_index = (root / index.strip()).resolve()
    limit = MAX_FILE_BYTES if max_file_bytes is None else max_file_bytes
    skipped = sorted(path for path, mark in marks.dirty.items() if mark[1] > limit)
    tree: str | None = None
    try:
        env = _object_env(git_dir, store)
        with tempfile.TemporaryDirectory(dir=store, prefix="index-") as scratch:
            temp_index = Path(scratch) / "index"
            if real_index.is_file():
                # Read before the copy: if the index is rewritten in between, the copy is
                # then stamped too old, which only makes git compare more files.
                written_at = os.stat(real_index)
                shutil.copyfile(real_index, temp_index)
                # Git compares the content of every file changed in or after the second its
                # index was written, and trusts size and time for the rest. A copy stamped
                # "now" would put every file before the index, and a same-size edit made in
                # the second the checkout was written would be left out of the tree.
                os.utime(temp_index, ns=(written_at.st_atime_ns, written_at.st_mtime_ns))
            env["GIT_INDEX_FILE"] = str(temp_index)
            leave_out = [f":(top,exclude,literal){path}" for path in skipped[:MAX_EXCLUDES]]
            add = (*NO_PROGRAMS, "add", "-A", "--ignore-errors", "--", ".", *leave_out)
            code, _ = git_run(root, *add, env=env)
            if skipped and since and since.tree:
                held = ("--literal-pathspecs", "ls-tree", "-z", since.tree, "--", *skipped)
                entries = git_bytes(root, *held[: 5 + MAX_EXCLUDES], env=env)
                update = (*NO_PROGRAMS, "update-index", "-z", "--index-info")
                git_run(root, *update, env=env, feed=entries or b"")
            if code != 124:  # a file that could not be read is left out; a timeout is not a tree
                written = git(root, "write-tree", env=env)
                tree = written.strip() if written and written.strip() else None
    except OSError:
        tree = None
    return Capture(
        root=root,
        git_dir=git_dir,
        head=marks.head,
        tree=tree,
        skipped=tuple(skipped),
        marks=marks,
    )


def changes(
    before: Capture, after: Capture, store: Path
) -> tuple[list[FileChange] | None, list[str]]:
    """What changed between two captures: the files their trees say differ, and the names of
    those whose change no diff shows, or not all of it. Without two trees to compare the first
    is None, and the second names every file that looks changed by its size and time."""
    files = changed_files(after.git_dir, store, before.tree, after.tree)
    if files is None:
        return None, changed_paths(before.marks, after.marks) or []
    was = before.marks.dirty if before.marks else {}
    now = after.marks.dirty if after.marks else {}
    # One that was too large and no longer is has all its lines in the diff, as new ones.
    in_full = {change.path for change in files}.difference(map(_printable, after.skipped))
    hidden = {
        _printable(path)
        for path in {*before.skipped, *after.skipped}
        # A file git calls clean by now, because the agent committed it, is looked at again.
        if path not in was
        or was[path][1:] != (now[path][1:] if path in now else _stat(after.root / path))
    }
    return files, sorted(hidden - in_full)


def with_unshown(files: list[FileChange], names: Iterable[str]) -> list[FileChange]:
    """The files of a diff and, with no counts, the changed ones it does not show."""
    listed = {change.path: change for change in files}
    for name in names:
        listed.setdefault(name, FileChange(name, None, None))
    return [listed[name] for name in sorted(listed)]


def left_out(capture: Capture, paths: list[str]) -> list[str]:
    """Which of these files, named relative to the capture's root, its diff does not cover:
    git ignores them, or they are in a repository of their own."""
    known: set[str] = set()
    if capture.plain:  # its marks hold every file it looked at
        known.update(map(_composed, capture.marks.dirty if paths and capture.marks else ()))
    for start in range(0, 0 if capture.plain else len(paths), 100):  # a command line has an end
        listing = ("ls-files", "-z", "--cached", "--others", "--exclude-standard", "--")
        some = paths[start : start + 100]
        said = git_bytes(capture.root, "--literal-pathspecs", *listing, *some)
        if said is None:
            return []
        known.update(map(_composed, said.decode("utf-8", "surrogateescape").split("\0")))
    return [
        path
        for path in paths
        if _composed(path) not in known and os.path.lexists(capture.root / path)
    ]


def _composed(name: str) -> str:
    """A file name in one form: macOS may give an accent as a letter and a mark, and git
    as one letter."""
    return unicodedata.normalize("NFC", name)


def changed_files(
    git_dir: Path, store: Path, base: str | None, tree: str | None
) -> list[FileChange] | None:
    """The paths that differ between two frozen trees, with line counts. None if unknown."""
    if not base or not tree:
        return None
    if base == tree:
        return []
    listing = _git_at(
        git_dir,
        store,
        "diff",
        "--numstat",
        "-z",
        "--no-renames",
        "--no-ext-diff",
        "--no-textconv",
        base,
        tree,
    )
    if listing is None:
        return None
    found: list[FileChange] = []
    for entry in listing.split("\0"):
        parts = entry.split("\t", 2)
        if len(parts) != 3:
            continue
        added, deleted, path = parts
        found.append(
            FileChange(
                path=path,
                added=int(added) if added.isdigit() else None,
                deleted=int(deleted) if deleted.isdigit() else None,
            )
        )
    return found


def patch(
    git_dir: Path, store: Path, base: str | None, tree: str | None, limit: int = PATCH_LIMIT
) -> tuple[str, bool] | None:
    """The diff between two frozen trees, and whether it was cut at `limit` characters."""
    if not base or not tree:
        return None
    if base == tree:
        return "", False
    text = _git_at(
        git_dir, store, "diff", "--no-color", "--no-ext-diff", "--no-textconv", "-M", base, tree
    )
    if text is None:
        return None
    return (text[:limit], True) if len(text) > limit else (text, False)


def patch_of(
    git_dir: Path, store: Path, base: str | None, tree: str | None, paths: list[str]
) -> tuple[str, bool] | None:
    """The changed lines between two frozen trees for the named paths only, renames found
    and no lines around them, and whether it was cut at NAMED_PATCH_LIMIT characters."""
    if not base or not tree or not paths:
        return None
    if base == tree:
        return "", False
    text = _git_at(
        git_dir,
        store,
        "--literal-pathspecs",  # a path such as "tests/[id].test.ts" is a name, not a pattern
        "-c",
        "core.quotePath=false",
        "diff",
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        "--unified=0",
        "-M",
        base,
        tree,
        "--",
        *paths,
    )
    if text is None:
        return None
    return text[:NAMED_PATCH_LIMIT], len(text) > NAMED_PATCH_LIMIT


def ignored(top: Path, limit: int = 2_000) -> list[str] | None:
    """What git ignores in the checkout at `top`, relative to it, a folder once for all it
    holds (`.venv/`). None when git cannot tell, or when there are more than `limit`."""
    found = git(top, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory")
    if found is None:
        return None
    paths = [path for path in found.split("\0") if path]
    return None if len(paths) > limit else paths


def lacked(top: Path, copy: Path) -> list[str] | None:
    """What git ignores in the checkout at `top` that the copy of it does not have, even
    after the check ran in the copy: what the copy lacked, such as installed packages."""
    found = ignored(top)
    if found is None:
        return None
    return [path for path in found if not os.path.lexists(copy / path.rstrip("/"))]


def names_in(git_dir: Path, store: Path, tree: str) -> list[str] | None:
    """The files of a frozen tree, relative to its top. None when git cannot read it."""
    if not tree or not tree.isalnum():
        return None
    found = _read_frozen(git_dir, store, "ls-tree", "-r", "-z", "--name-only", tree)
    return None if found is None else [_text(name) for name in found.split(b"\0") if name]


def raw_changes(
    git_dir: Path, store: Path, before: str, after: str
) -> list[tuple[str, str, str]] | None:
    """Each path that differs between two frozen trees, with the mode and the object it has in
    the second: "000000" and zeros for one that is not in it."""
    if not before.isalnum() or not after.isalnum():
        return None
    found = _read_frozen(git_dir, store, "diff-tree", "-r", "-z", "--no-renames", before, after)
    if found is None:
        return None
    said = [_text(part) for part in found.split(b"\0") if part]
    rows = [head.split(" ") for head in said[::2]]
    return [(path, row[1], row[3]) for row, path in zip(rows, said[1::2], strict=True)]


def blob(git_dir: Path, store: Path, name: str) -> bytes | None:
    """The content of one file of a frozen tree, by git's name for it."""
    return _read_frozen(git_dir, store, "cat-file", "blob", name) if name.isalnum() else None


def _read_frozen(git_dir: Path, store: Path, *args: str) -> bytes | None:
    place = ("--git-dir", str(store / git_dir))
    return git_bytes(store, *place, *args, env=_object_env(git_dir, store))


def materialize(git_dir: Path, store: Path, tree: str, directory: Path) -> str | None:
    """Write the files of a frozen tree into `directory`, which must not exist yet. No
    checkout, index or hook of the repository is used, so the person's own folder and
    repository are left as they are. Returns None, or why it could not."""
    if not tree or tree.startswith("-") or not tree.isalnum():
        return "there is no tree to copy"
    if directory.exists():
        return f"{directory} already exists"
    directory.mkdir(parents=True, mode=0o700)
    index = directory.parent / (directory.name + ".index")
    env = {**_object_env(git_dir, store), "GIT_INDEX_FILE": str(index)}
    try:
        for args in (("read-tree", tree), ("checkout-index", "--all", "--force")):
            try:
                done = subprocess.run(  # noqa: S603 - fixed program, no shell
                    [
                        *system.git(),
                        "-c",
                        "core.fsmonitor=false",
                        "-c",
                        f"core.hooksPath={system.NO_HOOKS}",
                        "--git-dir",
                        str(store / git_dir),
                        "--work-tree",
                        str(directory),
                        *args,
                    ],
                    cwd=str(directory),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    encoding="utf-8",
                    errors="replace",
                    timeout=300,
                    env={
                        **child_env(),
                        "GIT_OPTIONAL_LOCKS": "0",
                        "GIT_TERMINAL_PROMPT": "0",
                        **env,
                    },
                    stdin=subprocess.DEVNULL,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                return f"git could not copy the tree: {exc}"
            if done.returncode != 0:
                said = [line.strip() for line in done.stdout.splitlines() if line.strip()]
                return "git could not copy the tree: " + (said[-1] if said else "no message")
    finally:
        index.unlink(missing_ok=True)
    return None


# What a copy of a checkout takes over from the person's repository: how files are written,
# never a remote, a hook or a program.
_KEPT_SETTINGS = ("core.autocrlf", "core.eol", "core.longpaths", "core.symlinks")


def stand_alone(git_dir: Path, store: Path, tree: str, head: str, directory: Path) -> str | None:
    """Write a frozen tree into `directory` as a checkout with a repository of its own: the
    person's commits up to `head`, on one branch, and none that came later, nor a branch, tag,
    remote or hook of theirs. What was not committed when the tree was frozen is not committed
    here either. The commits are read from the person's repository, in which no file is made or
    changed. Returns None, or why it could not."""
    if not head or not head.isalnum():
        return "there is no commit to start from"
    if git(git_dir, "cat-file", "-e", f"{head}^{{commit}}") is None:
        return "the commit it started from is no longer in the repository"
    why = materialize(git_dir, store, tree, directory)
    if why is not None:
        return why
    kind = ("--object-format=sha256",) if len(head) == 64 else ()
    made, said = git_run(directory, "init", "-q", "--template=", "-b", "main", *kind)
    if made != 0:
        return f"git could not make a repository for the copy: {said.strip()}"
    own = directory / ".git"
    try:
        (own / "info").mkdir(exist_ok=True)
        (own / "objects" / "info").mkdir(exist_ok=True)
        others = (git_dir / "objects").as_posix() + "\n"
        (own / "objects" / "info" / "alternates").write_text(others, encoding="utf-8", newline="")
        for name in ("shallow", "info/exclude", "info/attributes"):
            if (git_dir / name).is_file():
                shutil.copyfile(git_dir / name, own / name)
    except OSError as exc:
        return f"the copy's repository could not be written: {exc.strerror or exc}"
    for name in _KEPT_SETTINGS:
        value = git(git_dir, "config", "--get", name)
        if value and value.strip():
            git_run(directory, "config", name, value.strip())
    quiet = (*NO_PROGRAMS, "-c", "core.logAllRefUpdates=false")
    for args in (("update-ref", "refs/heads/main", head), ("read-tree", head)):
        code, said = git_run(directory, *quiet, *args)
        if code != 0:
            return f"git could not set the copy to its commit: {said.strip()}"
    # Exits with 1 when a file differs from its commit, which is what it is to find out.
    git_run(directory, *NO_PROGRAMS, "update-index", "-q", "--refresh")
    return None


def store_of(git_dir: Path, store: Path) -> Path:
    """Where in `store` what is frozen of this repository is. A plain folder's repository
    is itself in there, and `git_dir` is its name."""
    if not git_dir.is_absolute():
        return store / git_dir
    return store / hashlib.sha256(str(git_dir).encode()).hexdigest()[:20]


def _object_env(git_dir: Path, store: Path) -> dict[str, str]:
    """Environment that makes git write new objects under `store` and read the repo's own."""
    own = store_of(git_dir, store)
    if not git_dir.is_absolute():
        return {"GIT_OBJECT_DIRECTORY": str(own / "objects")}
    own.mkdir(parents=True, exist_ok=True, mode=0o700)
    return {
        "GIT_OBJECT_DIRECTORY": str(own),
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(git_dir / "objects"),
    }


def _git_at(git_dir: Path, store: Path, *args: str, timeout: float = 60.0) -> str | None:
    """Run a read-only git command against a repository's objects, without a working tree."""
    try:
        done = subprocess.run(  # noqa: S603 - fixed program, no shell
            [*system.git(), "--git-dir", str(store / git_dir), *args],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env={
                **child_env(),
                "GIT_OPTIONAL_LOCKS": "0",
                "GIT_TERMINAL_PROMPT": "0",
                **_object_env(git_dir, store),
            },
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout if done.returncode == 0 else None
