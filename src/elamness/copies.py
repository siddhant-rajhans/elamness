"""The copies of folders that Elamness keeps, and when they are deleted.

To show what a run changed, its folder is frozen before and after it (freezing.py), and what
that wrote stays in the object store. The copies of a conversation are deleted once nothing in
it needs them any more and some days have passed since the last thing that happened in it: 30,
unless the person said otherwise. The log keeps the runs, the names of the files they changed
and every decision; only the diff can no longer be shown.

Conversations in one folder share what is the same in their copies, so before one's are deleted
Elamness finds out what the others still need. Git does that by walking their frozen trees, in
the object store alone: the person's own repository is not even opened. What a tree names that
is not in the store was in the repository when the folder was frozen, and with it all below it.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import stat
import tempfile
import threading
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import events as ev
from . import gitinfo, system
from .errors import Conflict, ElamError
from .state import (
    ACTIVE_STATUSES,
    LANDED,
    LANDING_ENDS,
    NOTHING,
    SessionView,
    State,
    TrialView,
)
from .store import EventStore

if TYPE_CHECKING:
    from .sessions import SessionManager

MAX_DAYS = 3650
# How long a deletion waits for the runs that are reading or writing copies right now.
WAIT_SECONDS = 10.0
# Work this fresh is never deleted, whatever was asked: its judge may not have started yet.
FRESH = timedelta(minutes=1)
# Conversations named in one event.
IN_ONE_EVENT = 500
GIT_SECONDS = 600.0

# In a store that something is to be deleted from, until it was, also by a later daemon.
MARK = "sweep"
# A repository's store or a plain folder's, and what a stopped daemon may have left.
_STORE = re.compile(r"(?:folder-)?[0-9a-f]{20}")
_LEFTOVER = re.compile(r"(?:index|new|gone)-.+")
_SHARD = re.compile(r"[0-9a-f]{2}")
_OBJECT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")

# Why copies are still needed.
RUNNING = "still running"
WAITING = "waiting for you"
UNLANDED = "accepted but not landed"
TRIED = "a part of a trial"
RECENT = "too recent"


class Gate:
    """Runs use the copies side by side, and copies are deleted only while none does.

    What is still needed is read from the log. So whoever freezes a folder goes in before, and
    comes out once the log, or the check that asked for it, names the tree.
    """

    def __init__(self) -> None:
        self._users = 0
        self._alone: asyncio.Event | None = None

    @contextlib.asynccontextmanager
    async def using(self) -> AsyncIterator[None]:
        self._users += 1  # before it waits, so that no other deletion goes ahead of it
        try:
            while self._alone is not None:
                await self._alone.wait()
            yield
        finally:
            self._users -= 1

    @contextlib.asynccontextmanager
    async def alone(self, patience: float) -> AsyncIterator[bool]:
        """Gives False when others still used the copies after `patience` seconds."""
        clock = asyncio.get_running_loop().time
        until = clock() + patience
        while self._users or self._alone is not None:
            if clock() >= until:
                yield False
                return
            await asyncio.sleep(0.05)
        self._alone = over = asyncio.Event()
        try:
            yield True
        finally:
            self._alone = None
            over.set()


# ------------------------------------------------------------- what is still needed


def owner(state: State, session: SessionView) -> str:
    """The conversation a session's copies go with: a judge's go with the one it read."""
    judged = state.sessions.get(session.judges or "")
    return judged.root_id if judged else session.root_id


def why_kept(state: State, root_id: str) -> str | None:
    """Why a conversation's copies are still needed, or None when nothing needs them."""
    members = state.with_judges(root_id)
    landings = state.landings_of(root_id)
    if (
        any(one.status in ACTIVE_STATUSES for one in members)
        or any(check.get("result") is None for check in state.checks.get(root_id, ()))
        or any(landing.status not in LANDING_ENDS for landing in landings)
    ):
        return RUNNING
    if any(item.status == "open" for item in state.items_of(one.id for one in members)):
        return WAITING
    for one in members:
        task = state.tasks.get(one.task_id or "")
        if task and task.status != "closed":
            return RUNNING if task.status == "running" else WAITING
        plan = state.plans.get(one.plan_id or "")
        if plan and plan.status in ("planning", "waiting"):
            return RUNNING if plan.status == "planning" else WAITING
    if any(trial.open for trial in _trials_of(state, root_id)):
        return TRIED
    accepted = state.accepted.get(root_id) or {}
    workspace = state.workspaces.get(members[0].workspace_id or "") if members else None
    if accepted.get("tree") and workspace and workspace.status == "active":
        # A landing takes the accepted copy, not the workspace, which may have moved on since.
        done = {one.item_id for one in landings if one.status in (LANDED, NOTHING)}
        if accepted.get("item_id") not in done:
            return UNLANDED
    return None


def _trials_of(state: State, root_id: str) -> list[TrialView]:
    """The trials that a conversation is a run of, or that repeat it."""
    root = state.sessions.get(root_id)
    return [
        trial
        for trial in state.trials.values()
        if (root and root.trial_id == trial.id)
        or any(task.get("session_id") == root_id for task in trial.tasks)
    ]


def settled_at(state: State, root_id: str) -> str:
    """When the last thing happened in a conversation: a run or a landing ended, a person
    decided, or its workspace was removed."""
    members = state.with_judges(root_id)
    moments = [one.finished_at or one.created_at for one in members]
    moments += [
        item.resolved_at or item.opened_at for item in state.items_of(one.id for one in members)
    ]
    moments += [one.finished_at or one.created_at for one in state.landings_of(root_id)]
    moments += [one.finished_at or one.created_at for one in _trials_of(state, root_id)]
    for one in members:
        workspace = state.workspaces.get(one.workspace_id or "")
        task = state.tasks.get(one.task_id or "")
        plan = state.plans.get(one.plan_id or "")
        moments += [
            (workspace and workspace.removed_at) or "",
            (task and task.closed_at) or "",
            (plan and plan.settled_at) or "",
        ]
    return max(moments, default="")


def _trees(session: SessionView) -> set[str]:
    trees = (session.tree_before, session.tree_after, session.tree_checked)
    return {tree for tree in trees if tree}


def _moment(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def _stamp(moment: datetime) -> str:
    """As the log writes a time, so that the two can be compared."""
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _now() -> datetime:
    return datetime.now(UTC)


def _before(days: float) -> str:
    return _stamp(_now() - max(timedelta(days=days), FRESH))


@dataclass
class _Held:
    """What the log says one store has copies of: the trees of each conversation."""

    folder: Path
    plain: bool
    trees: dict[str, set[str]] = field(default_factory=dict)


class CopyKeeper:
    """Lists the copies, and deletes those whose time has come or that a person names."""

    def __init__(
        self, store: EventStore, state: State, objects: Path, sessions: SessionManager
    ) -> None:
        self._store = store
        self._state = state
        self._objects = objects
        self._sessions = sessions
        self._stopping = threading.Event()

    def stop(self) -> None:
        """The daemon ends. A deletion under way stops, and goes on after the next start."""
        self._stopping.set()

    def keep_for(self, days: int | None) -> None:
        """Set how many days copies are kept once nothing needs them. None is for good."""
        if days is not None and not 1 <= days <= MAX_DAYS:
            raise ElamError(f"days must be from 1 to {MAX_DAYS}")
        if days != self._state.copies_days:
            self._store.append(ev.COPIES_KEPT_FOR, actor="user", data={"days": days})

    async def look(self) -> bool:
        """Delete the copies whose time has come, and what an earlier look could not. False
        when some of it is still to be done."""
        days = self._state.copies_days
        if days is not None and self._settled(_before(days)):
            async with self._sessions.gate.alone(WAIT_SECONDS) as alone:
                if not alone:
                    return False
                # Chosen again: one of them may have gone on meanwhile.
                self._forget(self._settled(_before(days)), "age", days)
        if days is not None:
            _mark(self._strays(_before(days)))
        _, unfinished = await self._sweep()
        return not unfinished

    async def delete(
        self, folder: Path | None = None, older_than: float = 0, dry_run: bool = False
    ) -> dict[str, Any]:
        """Delete the copies that nothing needs any more, in one folder or in all of them.
        With `dry_run`, only say what would go."""
        if not 0 <= older_than <= MAX_DAYS:
            raise ElamError(f"older_than must be from 0 to {MAX_DAYS} days")
        async with self._sessions.gate.alone(WAIT_SECONDS) as alone:
            if not alone:
                raise Conflict("a run is reading or writing its copies now; try again in a moment")
            named = self._in_folder(folder)
            going = [root for root in self._settled(_before(older_than)) if root in named]
            told = {
                "deleted": [self._row(root) for root in going],
                "kept": [
                    {**self._row(root), "why": why_kept(self._state, root) or RECENT}
                    for root in named
                    if root not in going
                ],
                "dry_run": dry_run,
            }
            strays = self._strays(_before(older_than)) if folder is None else []
            if dry_run:
                freed = await self._measure(set(going), strays)
                return {**told, "freed_bytes": freed, "unfinished": []}
            names = {own: str(one.folder) for own, one in self._held().items()}
            self._forget(going, "asked", None)
            _mark(strays)
        freed, left = await self._sweep()
        unfinished = list(dict.fromkeys(names.get(own, str(own)) for own in left))
        return {**told, "freed_bytes": freed, "unfinished": unfinished}

    async def listing(self) -> dict[str, Any]:
        """What is kept, folder by folder, the largest first."""
        # Each run of a trial has a store of its own, for one and the same folder.
        folders: dict[Path, dict[Path, _Held]] = {}
        for own, one in self._held().items():
            folders.setdefault(one.folder, {})[own] = one
        days = self._state.copies_days
        sizes = await asyncio.to_thread(self._sizes)
        rows = []
        for folder, held in folders.items():
            roots = dict.fromkeys(root for one in held.values() for root in one.trees)
            why = {root: why_kept(self._state, root) for root in roots}
            free = [settled_at(self._state, root) for root in roots if not why[root]]
            first = _moment(min(free)) + timedelta(days=days) if free and days else None
            rows.append(
                {
                    "folder": str(folder),
                    "plain": all(one.plain for one in held.values()),
                    "bytes": sum(sizes.pop(own.name, 0) for own in held),
                    "conversations": len(roots),
                    "needed": [
                        {**self._row(root), "why": said} for root, said in why.items() if said
                    ],
                    "next_deletion": _stamp(first) if first else None,
                }
            )
        rows.sort(key=lambda row: (-row["bytes"], row["folder"]))
        other = sum(sizes.values())  # of no run in the log, or about to go
        return {
            "days": days,
            "bytes": sum(row["bytes"] for row in rows) + other,
            "other_bytes": other,
            "folders": rows,
        }

    # -------------------------------------------------------------- choosing

    def _held(self) -> dict[Path, _Held]:
        found: dict[Path, _Held] = {}
        stores: dict[str, Path] = {}
        for session in self._state.sessions.values():
            trees = _trees(session)
            if not trees or not session.git_dir:
                continue
            own = stores.get(session.git_dir)
            if own is None:
                own = gitinfo.store_of(Path(session.git_dir), self._objects)
                stores[session.git_dir] = own
            if own not in found:
                # A trial's run worked in a copy of the folder it is about.
                its_own = session.plain and not session.trial_id
                folder = session.cwd if its_own else session.folder or session.cwd
                found[own] = _Held(Path(folder), session.plain)
            found[own].trees.setdefault(owner(self._state, session), set()).update(trees)
        for one in found.values():
            for root, trees in one.trees.items():
                members = self._state.with_judges(root)
                for item in self._state.items_of(member.id for member in members):
                    said = (item.data.get("tree"), item.data.get("tree_base"))
                    trees.update(tree for tree in said if tree)
        return found

    def _settled(self, before: str) -> list[str]:
        """The conversations whose copies nothing needs, and in which nothing happened since."""
        return [
            root
            for root in dict.fromkeys(root for one in self._held().values() for root in one.trees)
            if settled_at(self._state, root) < before and why_kept(self._state, root) is None
        ]

    def _in_folder(self, folder: Path | None) -> list[str]:
        """The conversations with copies of a folder, or of the project it is a part of. All
        of them without a folder."""
        held = list(self._held().values())
        if folder is not None:
            given = folder.expanduser().resolve()
            places = {given, self._sessions.folder_of(given)[0]}
            held = [one for one in held if one.folder in places]
        return list(dict.fromkeys(root for one in held for root in one.trees))

    def _row(self, root: str) -> dict[str, Any]:
        first = self._state.conversation(root)[0]
        return {
            "session_id": root,
            "folder": first.folder or first.cwd,
            "settled_at": settled_at(self._state, root),
        }

    # -------------------------------------------------------------- deleting

    def _forget(self, roots: list[str], why: str, days: int | None) -> None:
        """Mark the stores these conversations' copies are to go from, and say in the log that
        they are gone. From then on nothing leads to them, and when the daemon stops before
        they are deleted, the next one does it. Never waits in between: a conversation that is
        chosen cannot go on before the log says so."""
        going = set(roots)
        _mark(own for own, one in self._held().items() if going.intersection(one.trees))
        for start in range(0, len(roots), IN_ONE_EVENT):
            self._store.append(
                ev.COPIES_DELETED,
                actor="user" if why == "asked" else "system",
                data={
                    "conversations": roots[start : start + IN_ONE_EVENT],
                    "why": why,
                    "days": days,
                },
            )

    async def _sweep(self) -> tuple[int, list[Path]]:
        """Delete from the marked stores what is no longer needed. One after the other, so that
        a run that wants to start waits for one of them at most. Returns how many bytes that
        freed, and the stores where something is left to do."""
        freed = 0
        unfinished: list[Path] = []
        for own in await asyncio.to_thread(self._marked):
            done = None
            if not unfinished:
                async with self._sessions.gate.alone(WAIT_SECONDS) as alone:
                    if alone:
                        one = self._held().get(own)
                        trees = set().union(*one.trees.values()) if one else set()
                        # A check that has not ended froze the folder, and no event says so yet.
                        size_of = {len(tree) for tree in trees}
                        trees.update(t for t in self._sessions.unlogged() if len(t) in size_of)
                        with contextlib.suppress(OSError):  # a full disk, or a store that is gone
                            done = await self._in_thread(own, trees)
            if done is None:
                unfinished.append(own)
            else:
                freed += done
        return freed, unfinished

    async def _in_thread(self, own: Path, trees: set[str]) -> int | None:
        """Sweep a store off the loop. Whoever stops waiting for it stops it, and still waits
        until it has ended: nothing else may use the copies before that."""
        halt = threading.Event()
        work = asyncio.ensure_future(
            asyncio.to_thread(
                sweep, own, trees, stop=lambda: halt.is_set() or self._stopping.is_set()
            )
        )
        try:
            return await asyncio.shield(work)
        except asyncio.CancelledError:
            halt.set()
            await asyncio.wait({work})
            raise

    async def _measure(self, going: set[str], strays: list[Path]) -> int:
        """The bytes that deleting these conversations' copies, and these stores, would free."""
        freed = 0
        for own in strays:
            freed += await asyncio.to_thread(size, own)
        for own, one in self._held().items():
            if going.intersection(one.trees) and own.is_dir():
                left = [trees for root, trees in one.trees.items() if root not in going]
                found = await asyncio.to_thread(sweep, own, set().union(*left), dry_run=True)
                freed += found or 0
        return freed

    def _marked(self) -> list[Path]:
        return [
            path
            for path in self._stores(leftovers=True)
            if not _STORE.fullmatch(path.name) or (path / MARK).is_file()
        ]

    def _strays(self, before: str) -> list[Path]:
        """The stores the log has no copy in, when they are old enough and not marked yet: it
        was deleted, or a run stopped before the log could name one."""
        held = self._held()
        limit = _moment(before).timestamp()
        return [
            path
            for path in self._stores()
            if path not in held and path.stat().st_mtime < limit and not (path / MARK).is_file()
        ]

    def _sizes(self) -> dict[str, int]:
        return {path.name: size(path) for path in self._stores()}

    def _stores(self, leftovers: bool = False) -> list[Path]:
        try:
            with os.scandir(self._objects) as entries:
                names = [one.name for one in entries if one.is_dir(follow_symlinks=False)]
        except FileNotFoundError:
            return []
        return [
            self._objects / name
            for name in sorted(names)
            if (_STORE.fullmatch(name) or (leftovers and _LEFTOVER.fullmatch(name)))
            and not system.is_link(self._objects / name)
        ]


def _mark(stores: Iterable[Path]) -> None:
    for own in stores:
        if own.is_dir():
            (own / MARK).touch()


# ------------------------------------------------------------- one store


def sweep(
    own: Path,
    trees: set[str],
    *,
    dry_run: bool = False,
    stop: Callable[[], bool] = lambda: False,
) -> int | None:
    """Delete from one store what none of these trees needs: all of it when there are none.

    Returns the bytes that freed, or would free. None when it has to be done again: git could
    not tell what is needed, a file could not be deleted, or `stop` said so. It may end at any
    moment, since what the trees need is in the store all the time.
    """
    if stop():
        return None
    if not trees:
        whole = size(own)
        return whole if dry_run or _remove(own, stop) else None
    plain = own.name.startswith("folder-")
    objects = own / "objects" if plain else own
    needed = _needed(objects, trees)
    if needed is None:
        return None
    freed, done = 0, True
    if plain and not dry_run:
        # It names the files the last run there saw, whose copies may go now. The next run
        # reads the folder anew.
        done = _unlink(own / "index")
    for index in sorted((objects / "pack").glob("pack-*.idx")):
        held = None if stop() else _packed(index)
        if held is None:
            return None
        spare = [name for name in held if name not in needed]
        if not spare:
            continue
        if dry_run or _repack(index, [name for name in held if name in needed]):
            freed += sum(held[name] for name in spare)
        else:
            done = False
    for path, name in _files(objects):
        if stop():
            return None
        if name in needed:
            continue
        found = _on_disk(path)
        if dry_run or _unlink(path):
            freed += found
        else:
            done = False
    if done and not dry_run:
        done = _unlink(own / MARK)
    return freed if done else None


def size(path: Path) -> int:
    """The bytes a directory takes on the disk."""
    return sum(_on_disk(Path(folder, name)) for folder, _, names in os.walk(path) for name in names)


def _on_disk(path: Path) -> int:
    try:
        info = os.lstat(path)
    except OSError:
        return 0
    return getattr(info, "st_blocks", 0) * 512 or info.st_size


def _remove(own: Path, stop: Callable[[], bool]) -> bool:
    """Remove a whole store. It is moved out of the way first, so that no run ever finds half of
    one. What is left when it could not be removed, or `stop` said so, the next look removes."""
    try:
        made = Path(tempfile.mkdtemp(dir=own.parent, prefix="gone-"))
        own.rename(made / own.name)
    except OSError:
        return False
    # The innermost folders first, one at a time: a daemon that ends does not wait for them all.
    for folder, _, _ in os.walk(made, topdown=False):
        if stop():
            return False
        system.remove_tree(Path(folder))
    return not made.exists()


def _needed(objects: Path, trees: set[str]) -> set[str] | None:
    """Everything these trees name, as far as it is in the store."""
    with _scratch(objects, len(next(iter(trees)))) as git:
        said = git(
            "rev-list",
            "--objects",
            "--no-object-names",
            "--missing=allow-any",
            "--ignore-missing",
            "--stdin",
            feed="".join(f"{tree}\n" for tree in sorted(trees)),
        )
    return None if said is None else set(said.split())


def _packed(index: Path) -> dict[str, int] | None:
    """The objects in a pack, each with the bytes it takes there."""
    with _scratch(index.parent.parent, len(index.stem) - len("pack-")) as git:
        said = git("show-index", feed=index.read_bytes())
    if said is None:
        return None
    rows = sorted((int(offset), name) for offset, name, *_ in map(str.split, said.splitlines()))
    ends = [offset for offset, _ in rows[1:]] + [index.with_suffix(".pack").stat().st_size]
    return {name: end - offset for (offset, name), end in zip(rows, ends, strict=True)}


def _repack(index: Path, wanted: list[str]) -> bool:
    """Copy what is wanted of a pack to a new one, and only then delete it."""
    if wanted:
        with _scratch(index.parent.parent, len(index.stem) - len("pack-")) as git:
            made = git(
                "-c",
                "pack.packSizeLimit=0",
                "pack-objects",
                "-q",
                "--window=0",
                str(index.with_name("pack")),
                feed="".join(f"{name}\n" for name in wanted),
            )
        copy = index.with_name(f"pack-{(made or '').strip()}.idx")
        held = _packed(copy) if copy != index and copy.is_file() else None
        if held is None or not held.keys() >= set(wanted):
            return False
    # The index first: without it git does not look at the pack.
    names = [index, *(path for path in index.parent.glob(f"{index.stem}.*") if path != index)]
    return all([_unlink(path) for path in names])


def _files(objects: Path) -> Iterator[tuple[Path, str]]:
    """The objects that are files of their own, by name, and what a stopped git left beside
    them and the packs, without one."""
    for path in sorted((objects / "pack").glob("tmp_*")):
        yield path, ""
    for shard in sorted(os.listdir(objects)):
        if not _SHARD.fullmatch(shard) or system.is_link(objects / shard):
            continue
        for rest in sorted(os.listdir(objects / shard)):
            name = shard + rest
            yield objects / shard / rest, name if _OBJECT.fullmatch(name) else ""


def _unlink(path: Path) -> bool:
    """Delete a file. Git writes its objects read-only, and Windows keeps such a file."""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        with contextlib.suppress(OSError):
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
            path.unlink()
    return not os.path.lexists(path)


@contextlib.contextmanager
def _scratch(objects: Path, digits: int) -> Iterator[Callable[..., str | None]]:
    """Git in an empty repository that has this store for its objects and nothing else: no
    setting, no reference and no object of the person's repository. `digits` is how long the
    names of its objects are, which tells the two kinds of repository apart."""
    beside = objects.parent.parent if objects.name == "objects" else objects.parent
    with tempfile.TemporaryDirectory(dir=beside, prefix="new-") as made:
        folder = Path(made)
        (folder / "objects").mkdir()
        (folder / "refs").mkdir()
        (folder / "HEAD").write_text("ref: refs/heads/none\n", encoding="utf-8")
        kind = "0\n" if digits == 40 else "1\n[extensions]\n\tobjectformat = sha256\n"
        (folder / "config").write_text(
            f"[core]\n\tbare = true\n\trepositoryformatversion = {kind}", encoding="utf-8"
        )

        def git(*args: str, feed: str | bytes) -> str | None:
            said = gitinfo.git_bytes(
                folder,
                "--git-dir=.",
                *args,
                feed=feed.encode() if isinstance(feed, str) else feed,
                env={"GIT_OBJECT_DIRECTORY": str(objects)},
                timeout=GIT_SECONDS,
            )
            return None if said is None else said.decode()

        yield git
