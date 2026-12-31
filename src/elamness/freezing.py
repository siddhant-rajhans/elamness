"""Freeze the folder a run works in, whether or not it is in a git checkout.

For a checkout `gitinfo.capture` does it, with the repository's own history. A folder in none
has nothing to compare with, so Elamness keeps a git repository of its own for it in the object
store. The folder itself is only read: no `.git` appears there. From then on both are the same,
two trees and the difference between them.

Such a folder can hold anything, from an empty project to a disk of photos, so there is a limit
to what is copied. A file past it, one that usually holds secrets and one that is only in the
cloud are compared by size and time: a review names them and shows none of their lines. Without
git every file is.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import os
import re
import shutil
import stat
import tempfile
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from . import gitinfo, system
from .gitinfo import Capture, Mark, Snapshot

# With more files than this, or when they cannot be found in this time, what a run changed
# in the folder is not known.
MAX_FILES = 200_000
LIST_SECONDS = 15.0
MAX_LISTING = 64 * 1024 * 1024  # bytes of names
# What is copied, the smallest files first, and the longest that may take.
MAX_KEPT = 20_000
MAX_KEPT_BYTES = 100 * 1024 * 1024
KEEP_SECONDS = 20.0
# New files are copied some at a time, so that a slow disk stops the rest and not all of them.
BATCH = 2_000
BATCH_BYTES = 32 * 1024 * 1024
# From this many new files on, git writes one pack and not a file for each, which takes a
# quarter of the time. Before 2.37 it would have written a pack for each.
PACKED = 100
PACKS_SINCE = (2, 37)

# Installed packages, caches and other tools' records, which nobody reviews: left out of a
# folder without git, like whatever its .gitignore files name.
LEFT_OUT_DIRS = frozenset(
    {
        "node_modules",
        "site-packages",
        "venv",
        ".venv",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        ".cache",
        ".gradle",
        ".next",
        ".nuxt",
        ".terraform",
        ".hg",
        ".jj",
        ".svn",
    }
)
LEFT_OUT_FILES = frozenset({".DS_Store", "Thumbs.db"})
# A git checkout's .gitignore keeps these out of its diffs, and so out of what a judge of
# another vendor is sent. A folder without git may have none, so they are never copied. Only
# the name decides: a secret in any other file is copied and shown like the rest of it.
SECRETS = re.compile(
    r"(?:.*/)?(?:"
    + "|".join(
        (
            r"\.env\.(?!(?:example|sample|template|dist|defaults?)$)[^/]*",
            r"[^/]*\.(?:env|pem|key|p8|ppk|p12|pfx|jks|keystore|kdbx|ovpn|tfvars|tfstate(\.backup)?)",
            r"id_(?:rsa|dsa|ecdsa|ed25519)",
            r"[._]netrc|\.(?:pgpass|pypirc|npmrc|htpasswd|git-credentials|vault-token)",
            r"\.(?:s3cfg|boto|my\.cnf|dockercfg|docker/config\.json|kube/config)",
            r"(?:credentials|secrets?)(?:\.(?:json|ya?ml|toml|ini|csv|txt))?",
            r"token\.json|(?:tokens?|passwords?)\.(?:txt|csv)|local\.settings\.json",
            r"[^/]*(?:service[-_]?account|adminsdk|client_secret)[^/]*\.json",
        )
    )
    + r")|auth\.json",  # a PHP project's, at its top; deeper down it is a page's words
    re.IGNORECASE | re.DOTALL,
)

EXCLUDE = "".join(
    f"{line}\n"
    for line in (*(f"{name}/" for name in sorted(LEFT_OUT_DIRS)), *sorted(LEFT_OUT_FILES))
)
# The bytes as they are, through no program a .gitattributes file could name.
ATTRIBUTES = "* -text !filter !ident !working-tree-encoding !diff !merge\n"


class _TooMuch(Exception):
    """There is more in the folder than can be looked through."""


@dataclass
class _Files:
    """What a look at a folder found: each file with its size and time, as a Snapshot has
    them, and those whose content is only in the cloud."""

    marks: dict[str, Mark] = field(default_factory=dict)
    remote: set[str] = field(default_factory=set)

    def add(self, name: str, info: os.stat_result) -> None:
        self.marks[name] = ("??", info.st_size, info.st_mtime_ns)
        if system.only_in_cloud(info):
            self.remote.add(name)


def freeze(cwd: Path, store: Path, since: Capture | None = None) -> Capture | None:
    """Freeze all of the checkout that `cwd` is in, or `cwd` alone when it is in none, or in
    one that ignores it.

    `since` is what this will be compared with. It is frozen the same way then, although the
    agent may have made the folder a repository meanwhile, and a file that was part of it
    stays so while it exists, whatever a new .gitignore says. None when nothing could be
    compared: a folder too large to look through, or a checkout git could not read in time.
    """
    root = None if since and since.plain else gitinfo.checkout_root(cwd)
    if root and (since or not gitinfo.leaves_out(root, cwd)):
        found = gitinfo.capture(cwd, store, since=since)
        if found or since or gitinfo.git(cwd, "rev-parse", "--show-toplevel"):
            return found
    try:
        return _plain(since.root if since else cwd, store, since)
    except (OSError, _TooMuch):
        return None


def _plain(folder: Path, store: Path, since: Capture | None) -> Capture | None:
    own = store / ("folder-" + hashlib.sha256(os.fsencode(folder)).hexdigest()[:20])
    ready = _repository(own)
    files = _files(folder, store, own if ready else None)
    left: list[str] = []
    tree: str | None = None
    with tempfile.TemporaryDirectory(dir=store, prefix="index-") as scratch:
        index = _Index(own, folder, Path(scratch) / "index")
        held: set[str] = set()  # what the capture this one is compared with has a copy of
        if ready:
            index.open(since.tree if since else None)
            held = set(index.names) if since and since.tree else held
        # A .gitignore that names everything names itself. It is still looked at.
        _still_there(folder, files, (".gitignore",))
        if since is not None:
            _still_there(folder, files, since.marks.dirty if since.marks else held)
        if ready:
            keep, left = _divide(files, held, since)
            # What an earlier run left in the index goes. A file that is held and can no longer
            # be copied stays as it was: without it the diff would say it was deleted.
            index.drop(index.names - set(keep) - (held & set(left)))
            missed = index.put(keep, files)
            index.drop(set(missed) - held)
            left += missed
            tree = index.tree()
    return Capture(
        root=folder,
        git_dir=Path(own.name),
        head=None,
        tree=tree,
        skipped=tuple(left),
        marks=Snapshot(root=folder, head=None, dirty=files.marks),
        plain=True,
    )


def _repository(own: Path) -> bool:
    """Make Elamness's repository for a folder, if it is not there. False without git."""
    if not (own / "HEAD").is_file():
        made = Path(tempfile.mkdtemp(dir=own.parent, prefix="new-"))
        try:
            if gitinfo.git_run(made, "init", "-q", "--bare", "--template=", ".")[0] == 0:
                (made / "info").mkdir(exist_ok=True)
                made.rename(own)
        except OSError:
            pass  # another run in the folder was first, most likely
        if made.is_dir():
            system.remove_tree(made)
        if not (own / "HEAD").is_file():
            return False
    for name, text in (("exclude", EXCLUDE), ("attributes", ATTRIBUTES)):
        path = own / "info" / name
        if not path.is_file() or path.read_text(encoding="utf-8") != text:
            path.write_text(text, encoding="utf-8", newline="\n")
    return True


# ------------------------------------------------------------- which files


def _files(folder: Path, store: Path, own: Path | None) -> _Files:
    """Every file in the folder that is not left out, with those of the repositories in it."""
    until = time.monotonic() + LIST_SECONDS
    top = os.fsencode(folder) + b"/"
    kept_out = _own_files(folder, store)
    found = _Files()
    waiting = [b""]
    while waiting:
        inside = waiting.pop()
        names = _listed(folder, inside, own) if own else None
        for name in _walked(top, inside) if names is None else names:
            if len(found.marks) > MAX_FILES or time.monotonic() > until:
                raise _TooMuch
            if name.endswith(b"/"):  # a repository in the folder, which git only names
                waiting.append(name)
                continue
            if kept_out and name.lower().startswith(kept_out):
                continue
            try:
                info = os.lstat(top + name)
            except OSError:
                continue  # deleted, though its repository still has it
            if stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
                found.add(name.decode("utf-8", "surrogateescape"), info)
            elif names is not None and os.path.lexists(top + name + b"/.git"):  # a submodule
                waiting.append(name + b"/")
    return found


def _own_files(folder: Path, store: Path) -> bytes | None:
    """Where Elamness's own state is in the folder, if it is. It is never copied: each copy
    would be copied again by the next one."""
    try:
        inside = store.parent.resolve().relative_to(folder).as_posix()
    except ValueError:
        return None
    if inside == ".":
        raise _TooMuch
    return os.fsencode(inside).lower() + b"/"


def _listed(folder: Path, inside: bytes, own: Path) -> list[bytes] | None:
    """The files git lists in the folder, or in a repository `inside` it by that one's own
    rules. None when git refuses, as it does for a repository of another account."""
    where: tuple[str, ...]
    if inside:
        where, listing = (), ("--cached", f"--exclude-from={own / 'info' / 'exclude'}")
    else:
        where, listing = (f"--git-dir={own}", f"--work-tree={folder}"), ()
    said = gitinfo.git_listing(
        folder / os.fsdecode(inside),
        *where,
        "ls-files",
        "-z",
        "--others",
        "--exclude-standard",
        *listing,
        timeout=LIST_SECONDS,
        most=MAX_LISTING,
        # No index here, so that nothing the last run left in one hides a file.
        env=None if inside else {"GIT_INDEX_FILE": str(own / "none")},
    )
    if said is not None and len(said) >= MAX_LISTING:
        raise _TooMuch
    return None if said is None else [inside + name for name in said.split(b"\0") if name]


def _walked(top: bytes, inside: bytes) -> Iterator[bytes]:
    """The files below a folder when git cannot list them, by the names left out alone."""
    waiting = [inside]
    while waiting:
        here = waiting.pop()
        try:
            entries = list(os.scandir(top + here))
        except OSError:
            continue
        for entry in entries:
            name = os.fsdecode(entry.name)
            try:
                below = entry.is_dir(follow_symlinks=False)
            except OSError:
                continue
            if below and not system.is_link(os.fsdecode(entry.path)):
                if name not in LEFT_OUT_DIRS and name != ".git":
                    waiting.append(here + entry.name + b"/")
            elif name not in LEFT_OUT_FILES:
                yield here + entry.name


def _still_there(folder: Path, files: _Files, before: Iterable[str]) -> None:
    """Put back files that were part of the folder and are still there, though a .gitignore
    hides them by now."""
    top = os.fsencode(folder) + b"/"
    hidden = [name for name in before if name not in files.marks]
    # Where case does not count, a file whose name only changed its case is still found by
    # the old one.
    renamed = {name.casefold(): name for name in files.marks} if hidden else {}
    for name in hidden:
        try:
            info = os.lstat(top + _raw(name))
            other = renamed.get(name.casefold())
            if other and os.path.samestat(info, os.lstat(top + _raw(other))):
                continue
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
            files.add(name, info)


def _divide(files: _Files, held: set[str], since: Capture | None) -> tuple[list[str], list[str]]:
    """The files to copy, and those to compare by size and time. What one capture left, the
    one compared with it leaves too, or the diff would call the file new."""
    before = set(since.skipped) if since else set()
    keep: list[str] = []
    left: list[str] = []
    total = 0
    for name in sorted(files.marks, key=lambda one: (one not in held, files.marks[one][1], one)):
        size = files.marks[name][1]
        fits = name in held or (len(keep) < MAX_KEPT and total + size <= MAX_KEPT_BYTES)
        if (
            not fits
            or name in before
            or name in files.remote
            or size > gitinfo.MAX_FILE_BYTES
            or SECRETS.fullmatch(name)
        ):
            left.append(name)
        else:
            keep.append(name)
            total += size
    return keep, left


# ------------------------------------------------------------- their content


class _Index:
    """A throwaway index of a folder's repository, begun from the one the last run left, so
    that git reads again only the files that changed since. `names` is what it holds."""

    def __init__(self, own: Path, folder: Path, path: Path) -> None:
        self._own, self._folder, self._path = own, folder, path
        self._last = own / "index"
        self.names: set[str] = set()

    def open(self, tree: str | None) -> None:
        """Begin with what the last run left, or with exactly what `tree` holds and what is
        known of its files that did not change."""
        if self._last.is_file():
            written_at = os.stat(self._last)  # the time goes with it: see gitinfo.capture
            shutil.copyfile(self._last, self._path)
            os.utime(self._path, ns=(written_at.st_atime_ns, written_at.st_mtime_ns))
        if tree and self._git("read-tree", "-m", tree)[0] != 0:
            self._path.unlink(missing_ok=True)
            self._git("read-tree", tree)
        said = self._read("ls-files", "-z")
        if said is None:  # cut short when the computer went off, say
            self._path.unlink(missing_ok=True)
        names = (said or b"").decode("utf-8", "surrogateescape").split("\0")
        self.names = {name for name in names if name}

    def drop(self, names: set[str]) -> None:
        if names:
            self._git("update-index", "-z", "--force-remove", "--stdin", names=names)
            self.names -= names

    def put(self, names: list[str], files: _Files) -> list[str]:
        """Read the files that changed. Returns those that could not be read, or not in time."""
        until = time.monotonic() + KEEP_SECONDS
        known = [name for name in names if name in self.names]
        fresh = [name for name in names if name not in self.names]
        missed = self._put(known, False, until)
        for batch in _batches(fresh, files):
            missed += self._put(batch, len(batch) >= PACKED and _packs(), until)
        self.names.update(names)
        self.names.difference_update(set(missed) - set(known))
        return missed

    def _put(self, names: list[str], packed: bool, until: float) -> list[str]:
        """Git stops at the first file it cannot read, so after a failure the unreadable ones
        are taken out, and what is left is tried in halves."""
        if not names:
            return []
        code = self._add(names, packed, until)
        if code == 0:
            return []
        if code == 124 or len(names) == 1:
            return names
        readable = [name for name in names if self._readable(name)]
        missed = sorted(set(names) - set(readable))
        if missed and self._add(readable, packed, until) == 0:
            return missed
        half = (len(readable) + 1) // 2
        for part in (readable[:half], readable[half:]):
            missed += self._put(part, packed, until)
        return missed

    def _add(self, names: list[str], packed: bool, until: float) -> int:
        left = until - time.monotonic()
        if left <= 0:
            return 124
        how = ("-c", "core.bigFileThreshold=1", "-c", "core.compression=1") if packed else ()
        words = ("update-index", "-z", "--add", "--remove", "--replace", "--stdin")
        return self._git(*how, *words, names=names, timeout=left)[0]

    def _readable(self, name: str) -> bool:
        path = os.fsencode(self._folder) + b"/" + _raw(name)
        try:
            if not os.path.islink(path):
                with open(path, "rb") as file:
                    file.read(1)
        except OSError:
            return False
        return True

    def tree(self) -> str | None:
        """Write what it holds as a tree, and leave it for the next run."""
        said = self._read("write-tree")
        with contextlib.suppress(OSError):
            if said:
                os.replace(self._path, self._last)
            else:  # it names content that is gone, so the next run begins anew
                self._last.unlink(missing_ok=True)
        return said.decode().strip() if said else None

    def _where(self) -> tuple[str, ...]:
        return (f"--git-dir={self._own}", f"--work-tree={self._folder}")

    def _env(self) -> dict[str, str]:
        return {"GIT_INDEX_FILE": str(self._path)}

    def _read(self, *args: str) -> bytes | None:
        return gitinfo.git_bytes(self._folder, *self._where(), *args, env=self._env())

    def _git(self, *args: str, names: Iterable[str] = (), timeout: float = 60.0) -> tuple[int, str]:
        feed = b"".join(_raw(name) + b"\0" for name in names)
        settings = (*gitinfo.NO_PROGRAMS, "-c", "core.longPaths=true", *self._where())
        code, said = gitinfo.git_run(
            self._folder, *settings, *args, timeout=timeout, env=self._env(), feed=feed
        )
        if code == 124:  # stopped by the clock, git leaves its lock behind
            Path(f"{self._path}.lock").unlink(missing_ok=True)
        return code, said


def _batches(names: list[str], files: _Files) -> Iterator[list[str]]:
    batch: list[str] = []
    size = 0
    for name in names:
        batch.append(name)
        size += files.marks[name][1]
        if len(batch) >= BATCH or size >= BATCH_BYTES:
            yield batch
            batch, size = [], 0
    yield batch


@functools.cache
def _packs() -> bool:
    """Whether this git writes many new files as one pack."""
    found = re.match(r"(\d+)\.(\d+)", gitinfo.version() or "")
    return bool(found) and (int(found[1]), int(found[2])) >= PACKS_SINCE


def _raw(name: str) -> bytes:
    return name.encode("utf-8", "surrogateescape")
