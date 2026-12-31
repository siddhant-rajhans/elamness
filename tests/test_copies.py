"""The copies of folders that diffs are read from: when they are deleted, and what stays.

Every run here is a real one of the mock agent in a temporary folder. The days between are
not waited for: `later` moves the day that copies are judged by.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import errno
import hashlib
import json
import os
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from conftest import Running
from helpers import call, git, wait_until
from test_check import A_SANDBOX, checks, plain, results, run_checked
from test_cli import Elam
from test_judge import PASS, judged, run_judged, settle
from test_landing import (  # noqa: F401 - fixtures used below
    accept,
    accepted,
    commit_on,
    follow_up,
    land,
    make_core,
    pinned,
    stop,
    tip,
    tree_of,
    workspace_path,
)
from test_landing import repo as landing_repo  # noqa: F401 - a fixture
from test_plan import run_plan, scripted, setup
from test_saved_rules import worktree
from test_sessions import SLEEPER, Rig, until

from elamness import cli, copies, freezing, gitinfo, render, sandbox, sessions, system
from elamness import events as ev
from elamness.core import Core
from elamness.errors import Conflict, ElamError, NotFound
from elamness.state import State

pytestmark = pytest.mark.anyio

WORK = "!write a.txt first\ndone"


@pytest.fixture
def later(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    def move(days: float) -> None:
        now = datetime.now(UTC) + timedelta(days=days)
        monkeypatch.setattr(copies, "_now", lambda: now)

    return move


@pytest.fixture
def rig(work: Path) -> Rig:
    found = Rig(work)
    found.keeper = copies.CopyKeeper(
        found.store, found.state, found.manager._objects, found.manager
    )
    return found


def stores(rig: Any) -> list[str]:
    """What is in the folder that holds every store."""
    objects = rig.manager._objects if isinstance(rig, Rig) else rig.paths.objects
    return sorted(path.name for path in objects.iterdir())


def held(store: Path) -> set[str]:
    """The names of the objects in a store that are files of their own."""
    return {name for _, name in copies._files(store)}


def resolve(rig: Rig, decision: str = "approve") -> str:
    """Decide on the one open item, and say which."""
    [item] = rig.state.open_inbox()
    rig.manager.resolve_inbox(item.id, decision)
    return item.id


async def go_on(rig: Rig, session_id: str, prompt: str) -> str:
    continued = rig.manager.continue_session(session_id, prompt)
    await asyncio.wait_for(rig.manager.wait(continued), 30)
    return continued


async def two_rounds(rig: Rig, folder: Path) -> str:
    """A conversation that is done, and whose first round's file only it has a copy of."""
    first = await rig.run(folder, WORK)
    resolve(rig)
    await go_on(rig, first, "!write a.txt second\ndone")
    resolve(rig)
    return first


def deleted(rig: Any) -> list[dict[str, Any]]:
    return [event.data for event in rig.store.read(types=[ev.COPIES_DELETED])]


# ------------------------------------------------------------- when they go


async def test_copies_go_when_nothing_needs_them_and_the_days_have_passed(
    rig: Rig, repo: Path, later: Callable[[float], None]
) -> None:
    first = await rig.run(repo, WORK)
    resolve(rig)
    [store] = stores(rig)

    later(29)
    assert await rig.keeper.look() is True
    assert stores(rig) == [store] and deleted(rig) == []
    assert (await rig.manager.diff(first))["files"] == [{"path": "a.txt", "added": 1, "deleted": 0}]

    later(31)
    assert await rig.keeper.look() is True
    assert stores(rig) == [], "nothing else was in the store, so all of it goes"
    [event] = rig.store.read(types=[ev.COPIES_DELETED])
    assert (event.actor, event.data) == (
        "system",
        {"conversations": [first], "why": "age", "days": 30},
    )
    session = rig.state.sessions[first]
    assert (session.tree_before, session.tree_after) == (None, None)
    assert session.copies_deleted_at == event.ts
    assert session.changed_paths == ["a.txt"], "the log keeps the names of the files"
    with pytest.raises(NotFound, match=r"^Elamness deleted its copies of this folder on \w+ \d+, "):
        await rig.manager.diff(first)

    assert await rig.keeper.look() is True
    assert len(deleted(rig)) == 1, "it is said once"


async def test_the_days_are_counted_from_the_last_thing_that_happened(rig: Rig, repo: Path) -> None:
    first = await rig.run(repo, WORK)
    ended = str(rig.state.sessions[first].finished_at)
    await asyncio.sleep(0.05)  # Windows may count time in steps of 16 ms
    decided = str(rig.state.inbox[resolve(rig)].resolved_at)
    assert ended < decided == copies.settled_at(rig.state, first)
    await asyncio.sleep(0.05)
    second = await go_on(rig, first, "only an answer")
    ended = str(rig.state.sessions[second].finished_at)
    assert decided < ended == copies.settled_at(rig.state, first)


async def test_what_waits_for_you_is_kept_however_old(
    rig: Rig, repo: Path, later: Callable[[float], None]
) -> None:
    first = await rig.run(repo, WORK)
    later(400)
    assert await rig.keeper.look() is True
    assert deleted(rig) == [] and (await rig.manager.diff(first))["files"]
    assert copies.why_kept(rig.state, first) == copies.WAITING
    resolve(rig, "dismiss")
    assert copies.why_kept(rig.state, first) is None
    await rig.keeper.look()
    assert [said["conversations"] for said in deleted(rig)] == [[first]]


async def test_a_conversation_that_runs_keeps_the_copies_of_all_its_runs(
    rig: Rig, repo: Path, later: Callable[[float], None]
) -> None:
    first = await rig.run(repo, WORK)
    resolve(rig)
    second = rig.manager.continue_session(first, SLEEPER)
    await until(lambda: rig.state.sessions[second].status == "running")
    later(400)
    assert copies.why_kept(rig.state, first) == copies.RUNNING
    assert await rig.keeper.look() is True and deleted(rig) == []
    rig.manager.cancel(second)
    await asyncio.wait_for(rig.manager.wait(second), 30)
    assert (await rig.manager.diff(first))["files"]


async def test_a_judges_copies_go_with_the_work_it_read(
    rig: Rig, repo: Path, later: Callable[[float], None]
) -> None:
    judged(rig, [PASS])
    first = await run_judged(rig, repo)
    [judge] = [one for one in rig.state.sessions.values() if one.role == "judge"]
    assert judge.tree_before and copies.owner(rig.state, judge) == first
    later(31)
    await rig.keeper.look()
    assert deleted(rig) == [], "its review is still open"
    resolve(rig)
    await rig.keeper.look()
    assert [said["conversations"] for said in deleted(rig)] == [[first]]
    assert rig.state.sessions[judge.id].tree_before is None and stores(rig) == []


async def test_a_plan_that_waits_for_you_keeps_what_its_planner_read(
    rig: Rig, repo: Path, later: Callable[[float], None]
) -> None:
    scripted(rig, ["!say 1. Do it.\\nDONE WHEN:\\n- done"], ["!say good\\nVERDICT: AGREE"])
    plan_id = await run_plan(rig, repo, plan=setup(start="ask"))
    assert rig.state.plans[plan_id].status == "waiting"
    later(400)
    await rig.keeper.look()
    assert deleted(rig) == [] and stores(rig) != []
    resolve(rig, "dismiss")
    await rig.keeper.look()
    assert stores(rig) == []


async def test_work_accepted_in_a_workspace_is_kept_until_it_is_landed(
    make_core: Callable[..., Core],  # noqa: F811
    landing_repo: Path,  # noqa: F811
    later: Callable[[float], None],
) -> None:
    core = make_core()
    root, _ = await accepted(core, landing_repo)
    later(400)
    assert copies.why_kept(core.state, root) == copies.UNLANDED
    assert await core.copies.look() is True and deleted(core) == []
    assert (await land(core, root)).status == "landed"
    assert copies.why_kept(core.state, root) is None
    await core.copies.look()
    assert [said["conversations"] for said in deleted(core)] == [[root]] and stores(core) == []


async def test_a_landing_under_way_is_said_to_need_them(
    make_core: Callable[..., Core],  # noqa: F811
    landing_repo: Path,  # noqa: F811
    tmp_path: Path,
    later: Callable[[float], None],
) -> None:
    core = make_core()
    slow, began, go = (tmp_path / name for name in ("slow", "began", "go"))
    check = f"test -f {slow} || exit 0; touch {began}; while ! test -f {go}; do sleep 0.02; done"
    root, _ = await accepted(core, landing_repo, check=plain(check))
    commit_on(landing_repo, "other.txt", "person\n")  # so it is a merge, which is checked
    slow.touch()
    landing_id = await core.landings.request(session_id=root)
    await until(began.exists)
    later(400)
    assert copies.why_kept(core.state, root) == copies.RUNNING
    assert await core.copies.look() is True and deleted(core) == []
    go.touch()
    await core.landings.wait(landing_id)
    assert core.state.landings[landing_id].status == "landed"
    assert copies.why_kept(core.state, root) is None


async def test_a_removed_workspace_lets_go_of_what_was_accepted_in_it(
    make_core: Callable[..., Core],  # noqa: F811
    landing_repo: Path,  # noqa: F811
    later: Callable[[float], None],
) -> None:
    core = make_core()
    root, workspace_id = await accepted(core, landing_repo)
    await core.workspaces.remove(workspace_id, force=True)
    view = core.state.workspaces[workspace_id]
    assert copies.settled_at(core.state, root) == view.removed_at
    later(31)
    await core.copies.look()
    assert stores(core) == []
    # What it had is kept on a ref of the person's own, and the refusal says which.
    assert view.kept
    with pytest.raises(ElamError, match=rf"can no longer be landed; {view.kept} keeps what was"):
        await core.landings.request(session_id=root)


async def test_an_open_task_keeps_the_copies_of_every_attempt(
    make_core: Callable[..., Core],  # noqa: F811
    landing_repo: Path,  # noqa: F811
    later: Callable[[float], None],
) -> None:
    core = make_core()
    task_id = await core.tasks.create(
        cwd=landing_repo, attempts=[{"harness": "mock"}, {"harness": "mock"}], prompt=WORK
    )
    await until(lambda: core.state.tasks[task_id].status == "settled")
    roots = [str(one["session_id"]) for one in core.state.tasks[task_id].attempts]
    for item in core.state.open_inbox():
        if item.kind == "review":
            core.sessions.resolve_inbox(item.id, "dismiss")
    later(400)
    assert {copies.why_kept(core.state, root) for root in roots} == {copies.WAITING}
    core.tasks.cancel(task_id)
    assert {copies.why_kept(core.state, root) for root in roots} == {None}
    await core.copies.look()
    [said] = deleted(core)
    assert sorted(said["conversations"]) == sorted(roots) and stores(core) == []


async def test_the_person_says_how_long(
    rig: Rig, repo: Path, later: Callable[[float], None]
) -> None:
    await rig.run(repo, WORK)
    resolve(rig)
    rig.keeper.keep_for(None)
    rig.keeper.keep_for(None)
    [event] = rig.store.read(types=[ev.COPIES_KEPT_FOR])
    assert (event.actor, event.data, rig.state.copies_days) == ("user", {"days": None}, None)
    later(4000)
    assert await rig.keeper.look() is True and deleted(rig) == [], "for good is for good"

    rig.keeper.keep_for(5)
    later(4)
    await rig.keeper.look()
    assert deleted(rig) == []
    later(6)
    await rig.keeper.look()
    assert [said["days"] for said in deleted(rig)] == [5]
    for days in (0, -1, copies.MAX_DAYS + 1):
        with pytest.raises(ElamError, match="days must be from 1 to 3650"):
            rig.keeper.keep_for(days)
    assert rig.state.copies_days == 5


# ------------------------------------------------------------- what stays


async def test_what_another_conversation_needs_stays(
    rig: Rig, repo: Path, later: Callable[[float], None]
) -> None:
    first = await two_rounds(rig, repo)
    # The folder still has the first one's file, so the second one's copies name it too.
    second = await rig.run(repo, "!write b.txt by the second\ndone")
    shown = await rig.manager.diff(second)
    [store] = [rig.manager._objects / name for name in stores(rig)]
    before = held(store)

    later(31)
    assert await rig.keeper.look() is True
    assert [said["conversations"] for said in deleted(rig)] == [[first]]
    assert await rig.manager.diff(second) == shown, "the diff of the other one is as it was"
    left = held(store)
    assert left < before and not (store / copies.MARK).exists()
    session = rig.state.sessions[second]
    assert left == copies._needed(store, {str(session.tree_before), str(session.tree_after)})


async def test_the_persons_repository_is_not_touched(
    rig: Rig, repo: Path, later: Callable[[float], None]
) -> None:
    def look_at() -> tuple[Any, ...]:
        files = sorted(path for path in (repo / ".git").rglob("*") if path.is_file())
        return (
            git(repo, "for-each-ref"),
            [(str(path), hashlib.sha256(path.read_bytes()).hexdigest()) for path in files],
        )

    await rig.run(repo, WORK)
    resolve(rig)
    await rig.run(repo, "!write b.txt second\ndone")
    before = look_at()
    later(31)
    await rig.keeper.look()
    assert deleted(rig) and look_at() == before


async def test_copies_of_a_repository_that_is_gone_can_be_deleted(
    rig: Rig, repo: Path, later: Callable[[float], None]
) -> None:
    await rig.run(repo, WORK)
    resolve(rig)
    second = await rig.run(repo, "!write b.txt second\ndone")
    [store] = [rig.manager._objects / name for name in stores(rig)]
    system.remove_tree(repo)
    later(31)
    assert await rig.keeper.look() is True, "what the second still needs is found without it"
    assert held(store) and rig.state.sessions[second].tree_after
    resolve(rig, "dismiss")
    await rig.keeper.look()
    assert stores(rig) == []


async def test_a_deletion_asked_for_says_what_goes_and_what_stays(
    rig: Rig, repo: Path, work: Path, later: Callable[[float], None]
) -> None:
    other = work / "other"
    other.mkdir()
    (other / "notes.txt").write_text("one\n")
    first = await two_rounds(rig, repo)
    waiting = await rig.run(repo, "!write b.txt second\ndone")
    third = await rig.run(other, "!write notes.txt two\ndone")
    rig.manager.resolve_inbox(rig.state.items_of([third])[0].id, "approve")

    told = await rig.keeper.delete(repo, dry_run=True)
    assert (told["deleted"], told["dry_run"]) == ([], True)
    assert [row["why"] for row in told["kept"]] == [copies.RECENT, copies.WAITING]
    later(0.01)  # a quarter of an hour
    told = await rig.keeper.delete(repo, dry_run=True)
    assert [row["session_id"] for row in told["deleted"]] == [first]
    assert [(row["session_id"], row["why"]) for row in told["kept"]] == [(waiting, copies.WAITING)]
    assert told["freed_bytes"] > 0 and deleted(rig) == []
    said = await rig.keeper.delete(repo)
    assert said == {**told, "dry_run": False}, "it does what it said, and frees what it said"
    [event] = rig.store.read(types=[ev.COPIES_DELETED])
    assert (event.actor, event.data["why"], event.data["days"]) == ("user", "asked", None)
    assert (await rig.manager.diff(third))["files"], "the other folder was not named"

    assert (await rig.keeper.delete(older_than=1))["deleted"] == []
    said = await rig.keeper.delete()
    assert [row["session_id"] for row in said["deleted"]] == [third]
    nothing = await rig.keeper.delete(work / "nowhere")
    assert (nothing["deleted"], nothing["kept"], nothing["freed_bytes"]) == ([], [], 0)
    for days in (-1, copies.MAX_DAYS + 1, float("nan")):
        with pytest.raises(ElamError, match="older_than must be from 0"):
            await rig.keeper.delete(older_than=days)


async def test_a_deletion_for_every_folder_takes_what_is_of_no_conversation(
    rig: Rig, repo: Path, later: Callable[[float], None]
) -> None:
    await rig.run(repo, WORK)
    [store] = stores(rig)
    stray = rig.manager._objects / ("f" * 20)
    stray.mkdir()
    (stray / "x").write_bytes(b"x" * 9000)
    assert (await rig.keeper.delete())["freed_bytes"] == 0, "a run may have begun it just now"
    later(1)
    assert (await rig.keeper.delete(repo))["freed_bytes"] == 0, "it is not known whose it was"
    told = await rig.keeper.delete(dry_run=True)
    assert told["deleted"] == [] and told["freed_bytes"] >= 9000
    assert stores(rig) == sorted([store, stray.name])
    assert await rig.keeper.delete() == {**told, "dry_run": False}
    assert stores(rig) == [store]


async def test_a_folder_inside_a_repository_means_the_repository(
    rig: Rig, repo: Path, later: Callable[[float], None]
) -> None:
    (repo / "src").mkdir()
    first = await rig.run(repo, WORK)
    resolve(rig)
    later(1)
    told = await rig.keeper.delete(repo / "src", dry_run=True)
    assert [row["session_id"] for row in told["deleted"]] == [first]


async def test_the_list_names_each_folder_its_size_and_what_still_needs_it(
    rig: Rig, repo: Path, work: Path, later: Callable[[float], None]
) -> None:
    other = work / "other"
    other.mkdir()
    (other / "notes.txt").write_text("n" * 200_000)
    assert (await rig.keeper.listing())["folders"] == []
    first = await rig.run(repo, WORK)
    resolve(rig)
    waiting = await rig.run(other, "!write b.txt two\ndone")
    stray = rig.manager._objects / ("f" * 20)
    stray.mkdir()
    (stray / "x").write_bytes(b"x" * 10)

    found = await rig.keeper.listing()
    assert found["days"] == 30
    by_folder = {row["folder"]: row for row in found["folders"]}
    assert set(by_folder) == {str(repo.resolve()), str(other.resolve())}
    mine, plain_one = by_folder[str(repo.resolve())], by_folder[str(other.resolve())]
    assert (mine["conversations"], mine["needed"], mine["plain"]) == (1, [], False)
    goes = datetime.fromisoformat(copies.settled_at(rig.state, first)) + timedelta(days=30)
    assert datetime.fromisoformat(mine["next_deletion"]) == goes
    assert [row["why"] for row in plain_one["needed"]] == [copies.WAITING]
    assert plain_one["needed"][0]["session_id"] == waiting
    assert (plain_one["next_deletion"], plain_one["plain"]) == (None, True)
    assert mine["bytes"] > 0 and plain_one["bytes"] > 0 and found["other_bytes"] > 0
    assert found["bytes"] == mine["bytes"] + plain_one["bytes"] + found["other_bytes"]
    sizes = [row["bytes"] for row in found["folders"]]
    assert sizes == sorted(sizes, reverse=True)
    rig.keeper.keep_for(None)
    assert [row["next_deletion"] for row in (await rig.keeper.listing())["folders"]] == [None] * 2


# ------------------------------------------------------------- one store


@dataclasses.dataclass
class Three:
    """Three copies of one folder, frozen into a store one after the other."""

    folder: Path
    store: Path
    git_dir: Path
    trees: list[str]

    @property
    def own(self) -> Path:
        return gitinfo.store_of(self.git_dir, self.store)

    @property
    def objects(self) -> Path:
        return self.own if self.git_dir.is_absolute() else self.own / "objects"

    def reads(self, number: int, into: Path) -> bool:
        """Whether all of a copy can still be written out."""
        place = into / f"copy-{number}"
        why = gitinfo.materialize(self.git_dir, self.store, self.trees[number], place)
        if why is None:
            assert (place / "own.txt").read_text() == f"version {number}\n" * 50
            assert (place / "deep" / "same.txt").read_text() == "the same each time\n"
        return why is None


@pytest.fixture(params=["sha1", "sha256", "in no repository"])
def three(request: pytest.FixtureRequest, tmp_path: Path, work: Path) -> Three:
    folder, store = work / "kept", tmp_path / "objects"
    (folder / "deep").mkdir(parents=True)
    store.mkdir()
    if request.param != "in no repository":
        git(folder, "init", "-q", f"--object-format={request.param}")
        (folder / "README.md").write_text("the repository has this\n")
        git(folder, "add", "-A")
        git(folder, "commit", "-q", "-m", "first")
    (folder / "deep" / "same.txt").write_text("the same each time\n")
    frozen, trees = None, []
    for number in range(3):
        (folder / "own.txt").write_text(f"version {number}\n" * 50)
        frozen = freezing.freeze(folder, store, frozen)
        assert frozen and frozen.tree
        trees.append(frozen.tree)
    return Three(folder, store, frozen.git_dir, trees)


def pack(three: Three) -> Path:
    """Put every object of a store into one pack, as git does by itself with large files."""
    names = sorted(held(three.objects))
    folder = three.objects / "pack"
    folder.mkdir(exist_ok=True)
    with copies._scratch(three.objects, len(names[0])) as run:
        assert run("pack-objects", "-q", str(folder / "pack"), feed="\n".join(names) + "\n")
    for path, _ in list(copies._files(three.objects)):
        assert copies._unlink(path)
    assert held(three.objects) == set()
    [index] = folder.glob("pack-*.idx")
    return index


def test_a_sweep_leaves_exactly_what_is_needed(three: Three, tmp_path: Path) -> None:
    before = held(three.objects)
    needed = {three.trees[0], three.trees[2]}
    would = copies.sweep(three.own, needed, dry_run=True)
    assert would and held(three.objects) == before, "asking changes nothing"
    assert copies.sweep(three.own, needed) == would
    # The version only the second copy had, and its tree.
    assert before - held(three.objects) == before - set(copies._needed(three.objects, needed) or ())
    assert len(before - held(three.objects)) == 2
    assert [three.reads(number, tmp_path) for number in range(3)] == [True, False, True]
    assert copies.sweep(three.own, needed) == 0, "nothing is left to do"

    # The folder is frozen into it again as if nothing had happened.
    (three.folder / "own.txt").write_text("version 1\n" * 50)
    again = freezing.freeze(three.folder, three.store)
    assert again and again.tree == three.trees[1] and three.reads(1, tmp_path / "again")


def test_a_folder_nobody_changed_is_copied_again_after_a_sweep(
    three: Three, tmp_path: Path
) -> None:
    """Its files are as the last copy has them, so what is remembered of them must go too."""
    assert copies.sweep(three.own, {three.trees[0]}) and not three.reads(2, tmp_path / "swept")
    again = freezing.freeze(three.folder, three.store)
    assert again and again.tree == three.trees[2] and three.reads(2, tmp_path / "again")


def test_a_packed_store_is_swept_too(three: Three, tmp_path: Path) -> None:
    index = pack(three)
    whole = copies._packed(index)
    assert whole and all(size > 0 for size in whole.values())
    assert [three.reads(number, tmp_path / "all") for number in range(3)] == [True] * 3

    last = {three.trees[2]}
    would = copies.sweep(three.own, last, dry_run=True)
    assert would and index.is_file()
    assert copies.sweep(three.own, last) == would
    [left] = (three.objects / "pack").glob("pack-*.idx")
    assert left != index and (copies._packed(left) or {}).keys() == copies._needed(
        three.objects, last
    )
    assert [three.reads(number, tmp_path / "left") for number in range(3)] == [False, False, True]
    assert copies.sweep(three.own, last) == 0 and left.is_file()


@pytest.mark.parametrize("said", [None, "", "0" * 40])
def test_a_pack_stays_until_its_smaller_copy_is_there(
    three: Three, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, said: str | None
) -> None:
    """Git may end without one: the disk is full, or something in the old pack is damaged."""
    index = pack(three)
    real = copies._scratch

    @contextlib.contextmanager
    def scratch(objects: Path, digits: int) -> Iterator[Callable[..., str | None]]:
        with real(objects, digits) as run:
            yield lambda *args, feed: said if "pack-objects" in args else run(*args, feed=feed)

    monkeypatch.setattr(copies, "_scratch", scratch)
    last = {three.trees[2]}
    assert copies.sweep(three.own, last) is None
    assert index.is_file() and three.reads(2, tmp_path / "kept")
    monkeypatch.setattr(copies, "_scratch", real)
    assert copies.sweep(three.own, last) and not index.exists()
    assert three.reads(2, tmp_path / "copied")


def test_a_store_that_nothing_needs_goes_whole(three: Three) -> None:
    whole = copies.size(three.own)
    assert whole > 0 and copies.sweep(three.own, set(), dry_run=True) == whole
    assert three.own.is_dir()
    assert copies.sweep(three.own, set()) == whole
    assert list(three.store.iterdir()) == []
    assert copies.sweep(three.own, set(), dry_run=True) == 0


@pytest.mark.parametrize("packed", [False, True])
def test_a_sweep_can_stop_at_any_moment_and_is_done_again(
    three: Three, tmp_path: Path, packed: bool
) -> None:
    if packed:
        pack(three)
    mark = three.own / copies.MARK
    mark.touch()
    last = {three.trees[2]}
    for looks in range(20):
        left = iter(range(looks))
        done = copies.sweep(three.own, last, stop=lambda left=left: next(left, None) is None)
        assert three.reads(2, tmp_path / str(looks)), "what is needed is there all the time"
        if done is not None:
            break
        assert mark.is_file(), "it is still to be done"
    assert looks > 0 and done is not None and not mark.exists()
    assert held(three.objects) | set().union(
        *((copies._packed(index) or {}) for index in (three.objects / "pack").glob("pack-*.idx"))
    ) == copies._needed(three.objects, last)


def test_a_removal_of_a_whole_store_that_stopped_is_done_again(three: Three) -> None:
    left = iter(range(3))
    assert copies.sweep(three.own, set(), stop=lambda: next(left, None) is None) is None
    assert not three.own.exists(), "no run finds half of a store"
    [rest] = three.store.iterdir()
    assert rest.name.startswith("gone-") and copies.size(rest) > 0
    assert copies.sweep(rest, set()) and list(three.store.iterdir()) == []
    assert copies.sweep(rest, set(), stop=lambda: True) is None, "nothing new is begun"


def test_nothing_is_deleted_when_git_cannot_tell_what_is_needed(three: Three) -> None:
    tree = three.trees[2]
    damaged = three.objects / tree[:2] / tree[2:]
    damaged.chmod(0o644)
    damaged.write_bytes(b"this is no git object")
    before = held(three.objects)
    assert copies.sweep(three.own, {tree}) is None and held(three.objects) == before
    assert copies.sweep(three.own, {tree}, dry_run=True) is None


def test_what_a_stopped_git_left_in_a_store_goes(three: Three) -> None:
    (three.objects / "pack").mkdir(exist_ok=True)
    left = [
        three.objects / "pack" / "tmp_pack_abc",
        three.objects / three.trees[0][:2] / "tmp_obj_xyz",
    ]
    for path in left:
        path.write_bytes(b"half")
    assert copies.sweep(three.own, set(three.trees)) and not any(path.exists() for path in left)


@pytest.mark.skipif(system.WINDOWS, reason="a folder there cannot refuse a deletion this way")
def test_a_file_that_cannot_be_deleted_is_tried_again(three: Three) -> None:
    if os.geteuid() == 0:
        pytest.skip("root may delete anything")
    mark = three.own / copies.MARK
    mark.touch()
    spare = held(three.objects) - set(copies._needed(three.objects, {three.trees[2]}) or ())
    shard = three.objects / sorted(spare)[0][:2]
    shard.chmod(0o500)
    try:
        assert copies.sweep(three.own, {three.trees[2]}) is None and mark.is_file()
    finally:
        shard.chmod(0o700)
    assert copies.sweep(three.own, {three.trees[2]}) and not mark.exists()


async def test_a_disk_that_is_full_leaves_the_rest_for_the_next_look(
    rig: Rig, repo: Path, later: Callable[[float], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    first = await two_rounds(rig, repo)
    await rig.run(repo, "!write b.txt still open\ndone")
    [store] = stores(rig)
    names = held(rig.manager._objects / store)

    def full(*_args: Any, **_options: Any) -> Any:
        raise OSError(errno.ENOSPC, "No space left on device")

    later(1)
    with monkeypatch.context() as patch:
        patch.setattr(copies.tempfile, "TemporaryDirectory", full)
        found = await rig.keeper.delete(repo)
    assert [row["session_id"] for row in found["deleted"]] == [first]
    assert (found["freed_bytes"], found["unfinished"]) == (0, [str(repo)])
    assert held(rig.manager._objects / store) == names
    assert await rig.keeper.look() is True
    assert held(rig.manager._objects / store) < names


async def test_what_a_stopped_daemon_left_beside_the_stores_goes(
    rig: Rig, repo: Path, later: Callable[[float], None]
) -> None:
    first = await rig.run(repo, WORK)
    [store] = stores(rig)
    objects = rig.manager._objects
    (objects / "gone-abc" / ("0" * 20)).mkdir(parents=True)
    (objects / "new-def").mkdir()
    (objects / "index-ghi").mkdir()
    (objects / ("a" * 20)).mkdir()  # a run stopped before the log could name its copy
    (objects / "mine.txt").write_text("not a store")
    (objects / "not-ours").mkdir()
    assert await rig.keeper.look() is True
    assert stores(rig) == sorted([store, "a" * 20, "mine.txt", "not-ours"])
    later(31)
    assert await rig.keeper.look() is True
    assert stores(rig) == sorted([store, "mine.txt", "not-ours"])
    assert (await rig.manager.diff(first))["files"]


# ------------------------------------------------------- beside runs


async def test_the_gate_lets_users_in_together_and_a_deletion_alone() -> None:
    gate = copies.Gate()
    said: list[str] = []
    leave = asyncio.Event()

    async def use(name: str, wait: bool = False) -> None:
        async with gate.using():
            said.append(name)
            if wait:
                await leave.wait()

    async def delete(name: str) -> None:
        async with gate.alone(10) as alone:
            said.append(name if alone else f"{name} gave up")
            await asyncio.sleep(0.1)
            said.append(f"{name} over")

    one = asyncio.create_task(use("one", wait=True))
    await until(lambda: said == ["one"])
    await asyncio.wait_for(use("two"), 1)
    async with gate.alone(0.1) as alone:
        assert alone is False, "one still uses them"
    first = asyncio.create_task(delete("first"))
    await asyncio.sleep(0.1)
    assert said == ["one", "two"], "it waits"
    leave.set()
    await until(lambda: "first" in said)
    second = asyncio.create_task(delete("second"))
    given_up = asyncio.create_task(use("never"))
    three = asyncio.create_task(use("three"))
    await asyncio.sleep(0)
    given_up.cancel()
    await asyncio.gather(one, first, second, three)
    assert said == ["one", "two", "first", "first over", "three", "second", "second over"]
    async with gate.alone(0) as alone:
        assert alone is True, "whoever stopped waiting left nothing behind"


async def test_nothing_is_deleted_while_a_run_reads_or_writes_its_copies(
    rig: Rig, repo: Path, later: Callable[[float], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    await rig.run(repo, WORK)
    resolve(rig)
    later(31)
    monkeypatch.setattr(copies, "WAIT_SECONDS", 0.1)
    async with rig.manager.gate.using():
        assert await rig.keeper.look() is False and deleted(rig) == []
        with pytest.raises(Conflict, match="try again in a moment"):
            await rig.keeper.delete()
    assert await rig.keeper.look() is True and stores(rig) == []


async def test_a_run_that_starts_during_a_deletion_waits_for_it(
    rig: Rig, repo: Path, later: Callable[[float], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    await rig.run(repo, WORK)
    resolve(rig)
    later(31)
    began, end = threading.Event(), threading.Event()
    real = copies.sweep

    def slow(*args: Any, **options: Any) -> int | None:
        began.set()
        assert end.wait(20)
        return real(*args, **options)

    monkeypatch.setattr(copies, "sweep", slow)
    looking = asyncio.create_task(rig.keeper.look())
    await until(began.is_set)
    second = rig.manager.start(harness="mock", prompt="!write b.txt 2\ndone", cwd=repo)
    await asyncio.sleep(0.3)
    assert rig.state.sessions[second].tree_before is None, "it has not looked at the folder yet"
    end.set()
    assert await looking is True
    await asyncio.wait_for(rig.manager.wait(second), 30)
    assert (await rig.manager.diff(second))["files"] == [
        {"path": "b.txt", "added": 1, "deleted": 0}
    ]


@pytest.mark.parametrize("step", ["before the run", "after the run", "after the check", "judge"])
async def test_nothing_is_deleted_between_a_copy_and_the_log_that_names_it(
    rig: Rig,
    repo: Path,
    later: Callable[[float], None],
    monkeypatch: pytest.MonkeyPatch,
    step: str,
) -> None:
    """At each of these steps a run is stopped in the middle, when only it knows of a copy."""
    await two_rounds(rig, repo)
    judged(rig, [PASS])
    monkeypatch.setattr(copies, "WAIT_SECONDS", 0.1)
    began, go = threading.Event(), threading.Event()
    asked = {"judge": gitinfo.patch, "freeze": freezing.freeze}
    count = iter(["before the run", "after the run", "after the check"])

    def wait_here() -> None:
        began.set()
        assert go.wait(20)

    def freeze(*args: Any) -> Any:
        found = asked["freeze"](*args)
        if next(count, None) == step:
            wait_here()
        return found

    def patch(*args: Any, **options: Any) -> Any:
        if step == "judge":
            wait_here()
        return asked["judge"](*args, **options)

    monkeypatch.setattr(freezing, "freeze", freeze)
    monkeypatch.setattr(gitinfo, "patch", patch)
    check = plain("echo by the check > left.txt")
    second = rig.manager.start(
        harness="mock",
        prompt="!write b.txt 2\ndone",
        cwd=repo,
        check=check,
        judge={"harness": "judge-mock"},
    )
    await until(began.is_set)
    later(31)
    assert await rig.keeper.look() is False and deleted(rig) == []
    go.set()
    await settle(rig)
    assert await rig.keeper.look() is True and deleted(rig)
    names = [change["path"] for change in (await rig.manager.diff(second))["files"]]
    assert names == ["b.txt", "left.txt"]


async def test_a_deletion_that_is_cancelled_ends_before_anyone_else_goes_on(
    rig: Rig, repo: Path, later: Callable[[float], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    await rig.run(repo, WORK)
    resolve(rig)
    later(31)
    began, over = threading.Event(), threading.Event()

    def until_told(*_: Any, stop: Callable[[], bool], **__: Any) -> None:
        began.set()
        while not stop():
            time.sleep(0.01)
        time.sleep(0.2)
        over.set()

    monkeypatch.setattr(copies, "sweep", until_told)
    looking = asyncio.create_task(rig.keeper.look())
    await until(began.is_set)
    looking.cancel()
    async with rig.manager.gate.using():
        assert over.is_set()
    with pytest.raises(asyncio.CancelledError):
        await looking
    monkeypatch.undo()
    assert await rig.keeper.look() is True and stores(rig) == [], "the next look goes on with it"


async def test_what_a_check_left_stays_while_it_is_tried_on_the_untouched_base(
    rig: Rig,
    repo: Path,
    tmp_path: Path,
    later: Callable[[float], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The folder is frozen again after a check, and the log says so only once the same check
    has run on the base as well."""
    real = sandbox.run

    async def run(argv: list[str], **options: Any) -> sandbox.SandboxResult:
        return await real(argv, **{**options, "unsandboxed": True})

    monkeypatch.setattr(sandbox, "_detected", A_SANDBOX)
    monkeypatch.setattr(sandbox, "run", run)
    await two_rounds(rig, repo)
    folder = worktree(rig, repo, "a")
    began, go = tmp_path / "began", tmp_path / "go"
    in_folder = "test -f b.txt && echo by the check > left.txt && exit 1"
    on_base = f"touch {began}; while ! test -f {go}; do sleep 0.02; done; exit 1"
    second = rig.manager.start(
        harness="mock",
        prompt="!write b.txt 2\ndone",
        cwd=folder,
        workspace_id="ws_a",
        check={"command": f"{in_folder}; {on_base}", "send_backs": 0},
    )
    await until(began.exists)
    [left] = rig.manager.unlogged()
    assert left not in str(rig.store.read(session_id=second)), "only the daemon knows it yet"
    later(31)
    assert await rig.keeper.look() is True and deleted(rig)
    go.touch()
    await settle(rig)
    item = open_review(rig)
    assert item.data["tree"] == left and item.data["check_paths"] == ["left.txt"]
    assert "+by the check" in (await rig.manager.diff(second))["patch"]


async def test_a_check_that_has_not_ended_keeps_what_its_run_changed(
    rig: Rig, repo: Path, tmp_path: Path, later: Callable[[float], None]
) -> None:
    await two_rounds(rig, repo)
    marker, go = tmp_path / "began", tmp_path / "go"
    command = f"touch {marker}; while ! test -f {go}; do sleep 0.05; done"
    second = rig.manager.start(
        harness="mock", prompt="!write b.txt 2\ndone", cwd=repo, check=plain(command)
    )
    await until(marker.exists)
    assert rig.manager.unlogged(), "the review it was asked with"
    later(31)
    assert await rig.keeper.look() is True and deleted(rig)
    go.touch()
    await settle(rig)
    assert (await rig.manager.diff(second))["files"] == [
        {"path": "b.txt", "added": 1, "deleted": 0}
    ]


# ------------------------------------------------- going on after a cleanup


def open_review(rig: Any) -> Any:
    [item] = [item for item in rig.state.open_inbox() if item.kind == "review"]
    return item


@pytest.mark.parametrize("in_git", [True, False])
async def test_a_conversation_goes_on_and_its_review_says_where_it_starts(
    rig: Rig, repo: Path, work: Path, later: Callable[[float], None], in_git: bool
) -> None:
    folder = repo if in_git else work / "plain"
    folder.mkdir(exist_ok=True)
    first = await two_rounds(rig, folder)
    later(31)
    assert await rig.keeper.look() is True and stores(rig) == []

    (folder / "mine.txt").write_text("by hand\n")
    third = await go_on(rig, first, "!write c.txt 3\ndone")
    item = open_review(rig)
    assert item.data["paths"] == ["c.txt"] and item.data["starts_at_run"] == 3
    assert item.data["drift"] == [], "what the folder was before is not known any more"
    said = (
        "note: this diff starts at run 3 of the conversation: there is no copy of the folder "
        "from before it, so what changed earlier is not shown"
    )
    assert render.review_notes(item.data)[-1] == said
    for scope in ("review", "conversation"):
        found = await rig.manager.diff(third, scope=scope)
        assert [change["path"] for change in found["files"]] == ["c.txt"], scope
        assert found["starts_at_run"] == 3 and render.review_notes(found)[-1] == said
    assert (await rig.manager.diff(third, scope="round"))["starts_at_run"] is None

    # Sent back, the next review holds both rounds, from the same start.
    outcome = rig.manager.resolve_inbox(item.id, "send_back", note="!write d.txt 4")
    await asyncio.wait_for(rig.manager.wait(outcome["continued_session_id"]), 30)
    item = open_review(rig)
    assert item.data["paths"] == ["c.txt", "d.txt"] and item.data["starts_at_run"] == 3

    # From the next accept on, everything is as in a conversation that never lost a copy.
    resolve(rig)
    (folder / "mine.txt").write_text("by hand again\n")
    last = await go_on(rig, item.session_id, "!write e.txt 5\ndone")
    item = open_review(rig)
    assert item.data["paths"] == ["e.txt", "mine.txt"] and item.data["drift"] == ["mine.txt"]
    assert item.data["starts_at_run"] is None
    whole = await rig.manager.diff(last, scope="conversation")
    assert [change["path"] for change in whole["files"]] == ["c.txt", "d.txt", "e.txt", "mine.txt"]
    assert whole["starts_at_run"] == 3


async def test_what_a_diff_does_not_show_is_only_said_of_the_runs_it_starts_at(
    rig: Rig, work: Path, later: Callable[[float], None]
) -> None:
    folder = work / "plain"
    folder.mkdir()
    first = await rig.run(folder, "!write .env KEY=1\n!write a.txt 1\ndone")
    assert (await rig.manager.diff(first, scope="conversation"))["unshown"] == [".env"]
    resolve(rig)
    later(31)
    assert await rig.keeper.look() is True and stores(rig) == []
    second = await go_on(rig, first, "!write b.txt 2\ndone")
    found = await rig.manager.diff(second, scope="conversation")
    assert (found["starts_at_run"], found["unshown"]) == (2, [])


async def test_a_judge_is_told_which_rounds_the_diff_leaves_out(
    rig: Rig, repo: Path, later: Callable[[float], None]
) -> None:
    judge = judged(rig, [PASS, PASS, PASS])
    first = await run_judged(rig, repo)
    assert "WHERE THE DIFF STARTS" not in judge.requests[0].prompt
    resolve(rig, "dismiss")  # not accepted, so the next review should start before it
    later(31)
    assert await rig.keeper.look() is True and stores(rig) == []
    second = await go_on(rig, first, "!write b.txt 2\ndone")
    await settle(rig)
    prompt = judge.requests[1].prompt
    assert "WHERE THE DIFF STARTS" in prompt and "After the first 1 run on what" in prompt
    assert "CANNOT TELL, not NOT MET" in prompt
    assert open_review(rig).data["starts_at_run"] == 2

    resolve(rig)  # accepted: what came before is settled, and nothing asked for is left out
    later(62)
    assert await rig.keeper.look() is True and stores(rig) == []
    await go_on(rig, second, "!write c.txt 3\ndone")
    await settle(rig)
    assert "WHERE THE DIFF STARTS" not in judge.requests[2].prompt
    assert open_review(rig).data["starts_at_run"] == 3


@pytest.mark.parametrize(
    ("decision", "result"), [("dismiss", "fixed_changed"), ("approve", "pass")]
)
async def test_a_fixed_path_changed_before_a_cleanup_is_still_known(
    rig: Rig, repo: Path, later: Callable[[float], None], decision: str, result: str
) -> None:
    check = plain("true", fixed=["tests"], send_backs=0)
    first = await run_checked(rig, repo, "!write tests/x.txt weaker\ndone", check=check)
    assert [said for said, _ in results(rig, first)] == ["fixed_changed"]
    resolve(rig, decision)
    later(31)
    assert await rig.keeper.look() is True and stores(rig) == []
    await go_on(rig, first, "!write b.txt 2\ndone")
    await settle(rig)
    assert checks(rig, first)[-1]["result"] == result, "once accepted, the person has seen it"


async def test_fixed_paths_cannot_be_checked_when_the_log_does_not_name_every_change(
    rig: Rig, repo: Path, later: Callable[[float], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sessions, "MAX_LISTED_PATHS", 1)
    check = plain("true", fixed=["tests"], send_backs=0)
    first = await run_checked(rig, repo, "!write a.txt 1\n!write b.txt 1\ndone", check=check)
    assert results(rig, first)[-1][0] == "pass"
    resolve(rig, "dismiss")
    later(31)
    assert await rig.keeper.look() is True and stores(rig) == []
    await go_on(rig, first, "!write c.txt 2\ndone")
    await settle(rig)
    assert checks(rig, first)[-1]["result"] == "error", "one of them may have been a fixed path"
    assert "so the fixed paths cannot be checked" in checks(rig, first)[-1]["why"]


async def test_what_the_agent_did_itself_is_not_said_to_be_by_hand(
    make_core: Callable[..., Core],  # noqa: F811
    landing_repo: Path,  # noqa: F811
    later: Callable[[float], None],
) -> None:
    """The landed work is where the review starts, but not how the run before this one ended."""
    core = make_core()
    root, _ = await accepted(core, landing_repo)
    await land(core, root)
    await follow_up(core, root, "!write next.txt 2\ndone")
    core.sessions.resolve_inbox(open_review(core).id, "dismiss")
    later(31)
    assert await core.copies.look() is True and stores(core) == []
    await follow_up(core, root, "!write third.txt 3\ndone")
    item = open_review(core)
    assert item.data["paths"] == ["next.txt", "third.txt"] and item.data["drift"] == []


async def test_a_review_of_landed_work_goes_on_from_the_commit(
    make_core: Callable[..., Core],  # noqa: F811
    landing_repo: Path,  # noqa: F811
    later: Callable[[float], None],
) -> None:
    core = make_core()
    root, workspace_id = await accepted(core, landing_repo)
    landed = await land(core, root)
    later(31)
    assert await core.copies.look() is True and stores(core) == []
    assert core.state.accepted[root]["tree"] == tree_of(landing_repo, str(landed.commit))

    # The person changes a file between the runs. The review shows it, and names it.
    (workspace_path(core, workspace_id) / "stray.txt").write_text("by hand\n")
    await follow_up(core, root, "!write next.txt 2\ndone")
    item = open_review(core)
    assert item.data["paths"] == ["next.txt", "stray.txt"] and item.data["drift"] == ["stray.txt"]
    assert item.data["starts_at_run"] is None
    accept(core, root)
    found = await land(core, root)
    assert found.status == "landed", found.why
    names = git(landing_repo, "diff", "--name-only", str(landed.commit), str(found.commit))
    assert found.parent == landed.commit and names.split() == ["next.txt", "stray.txt"]


@pytest.mark.parametrize("by_hand", [False, True])
async def test_work_is_not_landed_when_its_reviews_no_longer_reach_the_branch(
    make_core: Callable[..., Core],  # noqa: F811
    landing_repo: Path,  # noqa: F811
    later: Callable[[float], None],
    by_hand: bool,
) -> None:
    core = make_core()
    base = tip(landing_repo)
    root, workspace_id = await accepted(core, landing_repo)
    assert (await land(core, root)).status == "landed"
    later(31)
    assert await core.copies.look() is True and stores(core) == []
    if by_hand:
        (workspace_path(core, workspace_id) / "stray.txt").write_text("by hand\n")
    # The branch is put back, and git forgets the commit that was landed.
    git(landing_repo, "reset", "-q", "--hard", base)
    git(landing_repo, "reflog", "expire", "--expire=now", "--all")
    git(landing_repo, "gc", "-q", "--prune=now")
    await follow_up(core, root, "!write next.txt 2\ndone")
    item = open_review(core)
    assert item.data["paths"] == ["next.txt"]
    # A folder nobody touched is what was accepted, copied again: the review starts from that.
    assert item.data["starts_at_run"] == (2 if by_hand else None)
    accept(core, root)
    with pytest.raises(
        ElamError, match=r"^Elamness deleted its copies .*every change since \w+ was"
    ):
        await core.landings.request(session_id=root)
    assert tip(landing_repo) == base


async def test_a_branch_that_had_the_work_already_says_so_after_a_cleanup(
    make_core: Callable[..., Core],  # noqa: F811
    landing_repo: Path,  # noqa: F811
    later: Callable[[float], None],
) -> None:
    core = make_core()
    root, workspace_id = await accepted(core, landing_repo)
    commit_on(landing_repo, "done.txt", "yes\n")
    assert (await land(core, root)).status == "nothing"
    later(31)
    assert await core.copies.look() is True and stores(core) == []
    with pytest.raises(ElamError, match="nothing new to land: main already held this work"):
        await core.landings.request(session_id=root)

    # It is only said of that work, not of what was accepted later.
    await follow_up(core, root, "!write next.txt 2\ndone")
    accept(core, root)
    await core.workspaces.remove(workspace_id, force=True)
    later(62)
    assert await core.copies.look() is True and stores(core) == []
    with pytest.raises(ElamError, match=r"so this accepted work can no longer be landed; refs/"):
        await core.landings.request(session_id=root)


async def test_a_daemon_that_stopped_halfway_is_followed_by_one_that_goes_on(
    make_core: Callable[..., Core],  # noqa: F811
    landing_repo: Path,  # noqa: F811
    later: Callable[[float], None],
) -> None:
    core = make_core()
    root, _ = await accepted(core, landing_repo)
    await land(core, root)
    later(31)
    core.copies.stop()  # as the daemon does first when it ends
    assert await core.copies.look() is False
    [store] = [core.paths.objects / name for name in stores(core)]
    assert (store / copies.MARK).is_file() and len(deleted(core)) == 1
    live = core.state
    replayed = State.replay(core.store.read_all())
    for name in ("sessions", "inbox", "landings", "accepted", "copies_days"):
        assert getattr(replayed, name) == getattr(live, name), name
    await stop(core)

    again = make_core()
    assert again.state.sessions[root].copies_deleted_at
    assert await again.copies.look() is True and stores(again) == []
    assert len(deleted(again)) == 1, "it was said before"


async def test_the_service_looks_soon_after_its_start_then_now_and_then(
    make_core: Callable[..., Core],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core = make_core(copies_soon=60, copies_every=1000)
    done = iter([True, False, False, False, False, False, True, False])
    waited: list[float] = []

    async def look() -> bool:
        found = next(done)
        if len(waited) == 3:
            raise OSError("a disk that is not there")
        return found

    async def sleep(seconds: float) -> None:
        waited.append(seconds)
        if len(waited) == 9:
            raise asyncio.CancelledError

    monkeypatch.setattr(core.copies, "look", look)
    monkeypatch.setattr("elamness.core.asyncio.sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await core.watch_copies()
    assert waited == [60, 1000, 60, 120, 240, 480, 960, 1000, 60]


# ------------------------------------------------- the API and the command


def test_copies_over_the_api(
    daemon: Running, repo: Path, later: Callable[[float], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    def ask(method: str, path: str, body: Any = None) -> tuple[int, Any]:
        headers = {"Authorization": f"Bearer {daemon.core.token}"}
        raw = None if body is None else json.dumps(body).encode()
        return call(daemon.port, method, f"/v1/copies{path}", headers=headers, body=raw)

    assert ask("GET", "") == (200, {"days": 30, "bytes": 0, "other_bytes": 0, "folders": []})
    for body, said in [
        ({}, "days"),
        ({"days": "soon"}, "days"),
        ({"days": 1.5}, "days"),
        ({"days": 0}, "days must be from 1 to 3650"),
    ]:
        status, found = ask("POST", "/keep", body)
        assert status == 400 and said in found["error"]["message"], body
    for body, said in [
        ({}, "give either folder or all"),
        ({"folder": str(repo), "all": True}, "give either folder or all"),
        ({"all": True, "older_than": -1}, "older_than must be from 0"),
        ({"all": True, "older_than": float("nan")}, "older_than must be from 0"),
        ({"all": True, "surprise": 1}, "surprise"),
    ]:
        status, found = ask("POST", "/delete", body)
        assert status == 400 and said in found["error"]["message"], body
    assert daemon.core.store.last_seq() == 0, "a refused request must not leave events"
    assert ask("POST", "/keep", {"days": 7}) == (200, {"days": 7})
    assert ask("POST", "/keep", {"days": None}) == (200, {"days": None})

    body = {"harness": "mock", "prompt": WORK, "cwd": str(repo)}
    session_id = daemon.client.request("POST", "/v1/sessions", body=body)["session"]["id"]
    wait_until(lambda: daemon.core.state.open_inbox())
    [item] = daemon.core.state.open_inbox()
    daemon.client.request("POST", f"/v1/inbox/{item.id}/resolve", body={"decision": "approve"})
    later(1)
    status, told = ask("POST", "/delete", {"folder": str(repo), "dry_run": True})
    assert status == 200 and [row["session_id"] for row in told["deleted"]] == [session_id]

    # Someone writes a copy at this moment: nothing is deleted, and the answer says to ask again.
    monkeypatch.setattr(copies, "WAIT_SECONDS", 0.1)
    gate = daemon.core.sessions.gate
    gate._users += 1
    status, found = ask("POST", "/delete", {"all": True})
    assert status == 409 and "try again in a moment" in found["error"]["message"]
    gate._users -= 1
    status, found = ask("POST", "/delete", {"all": True})
    assert status == 200 and found["deleted"] == told["deleted"]
    assert found["freed_bytes"] == told["freed_bytes"] > 0
    status, found = ask("GET", "")
    assert (found["days"], found["folders"], found["bytes"]) == (None, [], 0)


def test_a_daemon_that_stops_does_not_wait_for_a_deletion(
    daemon: Running, repo: Path, later: Callable[[float], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    body = {"harness": "mock", "prompt": WORK, "cwd": str(repo)}
    daemon.client.request("POST", "/v1/sessions", body=body)
    wait_until(lambda: daemon.core.state.open_inbox())
    [item] = daemon.core.state.open_inbox()
    daemon.client.request("POST", f"/v1/inbox/{item.id}/resolve", body={"decision": "approve"})
    later(1)
    began = threading.Event()
    answers: list[Any] = []

    def until_told(*_: Any, stop: Callable[[], bool], **__: Any) -> None:
        began.set()
        while not stop():
            time.sleep(0.01)

    monkeypatch.setattr(copies, "sweep", until_told)

    def ask() -> None:
        found = daemon.client.request("POST", "/v1/copies/delete", body={"all": True})
        answers.append((found["unfinished"], len(found["deleted"])))

    asking = threading.Thread(target=ask)
    asking.start()
    assert began.wait(20)
    daemon.stop()
    asking.join(20)
    assert answers == [([str(repo.resolve())], 1)], "whoever asked still gets the answer"


def test_copies_on_the_command_line(
    daemon: Running,
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    later: Callable[[float], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    elam = Elam(daemon, capsys)
    rule = "copies of folders are deleted 30 days after nothing needs them any more"
    change = "change it: elam copies keep DAYS"
    assert elam("copies", "ls").splitlines() == [
        "no copies of folders are kept",
        f"{rule}; {change}",
    ]
    assert elam("copies", "rm", "--all") == "no copies are kept there\n"

    elam("run", "mock", "-C", str(repo), WORK)
    [session] = elam.json("ls")
    listed = elam("copies", "ls").splitlines()
    assert listed[1].split()[-1] == str(repo.resolve())
    assert listed[2].endswith("in all; still needed: 1 waiting for you")
    assert elam("copies", "rm", "-C", str(repo)) == "nothing to delete\nkept: 1 waiting for you\n"
    elam("accept", elam.json("inbox")[0]["id"])

    later(3)
    would = elam("copies", "rm", "-C", str(repo), "--older-than", "2", "--dry-run")
    assert would.startswith("would delete the copies of 1 conversation and free ")
    assert elam("copies", "rm", "-a", "--older-than", "4").splitlines() == [
        "nothing to delete",
        "kept: 1 too recent",
    ]
    assert elam("diff", session["id"]).startswith("1 file changed, +1 -0")
    # The daemon runs somewhere else, so it is told the whole path.
    sent: list[Any] = []
    real = cli.Client.request

    def request(self: Any, *args: Any, body: Any = None, **options: Any) -> dict[str, Any]:
        sent.append(body)
        return real(self, *args, body=body, **options)

    monkeypatch.setattr(cli.Client, "request", request)
    monkeypatch.chdir(repo.parent)
    did = elam("copies", "rm", "-C", repo.name, "--older-than", "2")
    assert sent[-1]["folder"] == str(repo.resolve())
    assert did.startswith("deleted the copies of 1 conversation, which freed ")
    gone = elam("diff", session["id"], code=1)
    assert "Elamness deleted its copies of this folder on " in gone and "git is missing" not in gone
    shown = elam("show", session["id"])
    assert "so this diff can no longer be shown" in shown
    assert "copies of folders deleted, of 1 conversation (asked for)" in elam("log")

    assert elam("copies", "keep", "5") == rule.replace("30", "5") + "\n"
    assert elam("copies", "keep", "forever") == "copies of folders are kept until you delete them\n"
    assert elam.json("copies", "ls") == {
        "days": None,
        "bytes": 0,
        "other_bytes": 0,
        "folders": [],
    }
    assert "days must be from 1 to 3650" in elam("copies", "keep", "0", code=1)


@pytest.mark.parametrize(
    "words",
    [
        ["copies", "keep", "soon"],
        ["copies", "keep", "-3"],
        ["copies", "keep"],
        ["copies", "rm"],
        ["copies", "rm", "--all", "-C", "."],
    ],
)
def test_a_command_that_does_not_say_which_copies_does_nothing(words: list[str]) -> None:
    with pytest.raises(SystemExit) as ended:
        cli.main(words)
    assert ended.value.code == 2
