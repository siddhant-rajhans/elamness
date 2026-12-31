"""A run that goes quiet: put to the person once its programs do no work, never stopped."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from helpers import full, room

from elamness import procs
from elamness.agents.mock import MockAdapter
from elamness.errors import ElamError, LogNotWritten
from elamness.sessions import QUIET_CARRIED_ON, QUIET_ENDED, QUIET_ITEM, SessionManager
from elamness.state import InboxItem, State
from elamness.store import EventStore

pytestmark = pytest.mark.anyio

SLEEPER = "looking\n!sleep 30\nnever said"


class Rig:
    def __init__(self, work: Path, **options: Any) -> None:
        self.store = EventStore(":memory:")
        self.state = State()
        self.store.subscribe(self.state.apply)
        options.setdefault("quiet_after", 0.4)
        options.setdefault("idle_after", 0.2)
        self.manager = SessionManager(
            self.store,
            self.state,
            {"mock": MockAdapter()},
            allowed_roots=[work],
            objects=work.parent / "objects",
            kill_after=0.3,
            tree_every=0.05,
            **options,
        )

    def quiet(self, status: str = "open") -> list[InboxItem]:
        return [
            item
            for item in self.state.inbox.values()
            if item.kind == QUIET_ITEM and item.status == status
        ]

    async def asked(self, timeout: float = 20.0) -> InboxItem:
        """Look the way the daemon does until a quiet item opens, and return it."""
        await until(lambda: self.manager.watch_quiet() or self.quiet(), timeout)
        [item] = self.quiet()
        return item


async def until(check: Callable[[], Any], timeout: float = 20.0) -> None:
    async with asyncio.timeout(timeout):
        while not check():
            await asyncio.sleep(0.02)


@pytest.mark.parametrize(
    ("text", "seconds"),
    [
        ("0:00.24", 0.24),  # macOS: minutes and seconds
        ("12:34.56", 754.56),
        ("1:02:03.45", 3723.45),
        ("00:01:02", 62.0),  # Linux: hours, minutes and seconds
        ("1-02:03:04", 93784.0),  # and days
        ("?", 0.0),
        ("", 0.0),
    ],
)
def test_cpu_time_reads_as_seconds(text: str, seconds: float) -> None:
    assert procs.cpu_seconds(text) == pytest.approx(seconds)


def test_work_is_a_program_started_or_ended_or_cpu_used() -> None:
    def table(*rows: tuple[int, int, float]) -> dict[int, procs.Proc]:
        return {pid: procs.Proc(pid, ppid, pid, f"at {pid}", cpu) for pid, ppid, cpu in rows}

    activity = procs.Activity()
    assert activity.idle_for(5.0) is None, "never read, so not known to be idle"
    activity.note(table((10, 1, 0.5), (11, 10, 0.1)), 10, now=100.0)
    assert activity.idle_for(100.0) == 0.0
    # Half a second of CPU in a minute is waiting, not working.
    activity.note(table((10, 1, 0.9), (11, 10, 0.2)), 10, now=160.0)
    assert activity.idle_for(400.0) == 300.0
    # 2 seconds or more since it last worked is work.
    activity.note(table((10, 1, 2.6), (11, 10, 0.2)), 10, now=420.0)
    assert activity.idle_for(430.0) == 10.0
    # So is a program starting, or one ending.
    activity.note(table((10, 1, 2.6), (11, 10, 0.2), (12, 10, 0.0)), 10, now=500.0)
    assert activity.idle_for(500.0) == 0.0
    activity.note(table((10, 1, 2.6), (12, 10, 0.0)), 10, now=600.0)
    assert activity.idle_for(600.0) == 0.0
    # A program that is not under the run does not count, however busy it is.
    activity.note(table((10, 1, 2.6), (12, 10, 0.0), (99, 1, 50.0)), 10, now=700.0)
    assert activity.idle_for(700.0) == 100.0
    # A reused pid is another program.
    reused = {**table((10, 1, 2.6)), 12: procs.Proc(12, 10, 12, "later", 0.0)}
    activity.note(reused, 10, now=800.0)
    assert activity.idle_for(800.0) == 0.0


def test_peak_memory_is_the_most_held_at_one_look() -> None:
    def table(*sizes: int) -> dict[int, procs.Proc]:
        found = {
            10: procs.Proc(10, 1, 10, "a", 0.0, 5),
            99: procs.Proc(99, 1, 99, "a", 0.0, 9999),  # not under the run
        }
        for pid, size in enumerate(sizes, 11):
            found[pid] = procs.Proc(pid, 10, pid, "a", 0.0, size)
        return found

    activity = procs.Activity()
    assert activity.peak_rss is None, "never read is not zero"
    for look in (table(), table(100, 20), table(30)):
        activity.note(look, 10, now=1.0)
    assert activity.peak_rss == 125
    unread = procs.Activity()
    unread.note({10: procs.Proc(10, 1, 10, "a")}, 10, now=1.0)
    assert unread.peak_rss is None


async def test_a_run_says_the_memory_it_held(work: Path, repo: Path) -> None:
    rig = Rig(work)
    session_id = rig.manager.start(harness="mock", prompt="!sleep 1.5\ndone", cwd=repo)
    await rig.manager.wait(session_id)
    peak = rig.state.sessions[session_id].peak_memory_bytes
    assert peak is not None and 1024**2 < peak < 1024**3, "a small Python process, in bytes"


async def test_a_full_disk_mixes_up_no_quiet_run(work: Path, repo: Path) -> None:
    """What the log does not take about a quiet run stands in the way of nothing else."""
    rig = Rig(work)
    prompt = "!write a.txt x\nlooking\n!waitfor go 30\ndone"
    session_id = rig.manager.start(harness="mock", prompt=prompt, cwd=repo)
    full(rig.store, "NEW.type = 'inbox.opened'")

    def refused() -> bool:
        try:
            assert rig.manager.watch_quiet() == []
        except LogNotWritten:
            return True
        return False

    await until(refused)
    (repo / "go").touch()
    await asyncio.wait_for(rig.manager.wait(session_id), 15)
    room(rig.store)
    rig.manager.settle("the disk was full")
    [item] = rig.state.inbox.values()
    assert item.kind == "review", "the review, not the question whether it is stuck"


async def test_a_quiet_item_that_cannot_be_closed_yet_is_closed_later(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    session_id = rig.manager.start(harness="mock", prompt="looking\n!sleep 30", cwd=repo)
    item = await rig.asked()
    full(rig.store)
    with pytest.raises(LogNotWritten):
        rig.manager.cancel(session_id)
    await asyncio.wait_for(rig.manager.wait(session_id), 15)
    assert not rig.manager._runs, "it has ended, whatever the log took"
    room(rig.store)
    rig.manager.settle("the disk was full")
    rig.manager.watch_quiet()
    assert rig.state.inbox[item.id].note == QUIET_ENDED
    assert rig.state.sessions[session_id].status == "interrupted"


async def test_a_quiet_run_doing_no_work_is_put_to_the_person(work: Path, repo: Path) -> None:
    rig = Rig(work)
    session_id = rig.manager.start(harness="mock", prompt=SLEEPER, cwd=repo)
    try:
        await until(lambda: rig.state.sessions[session_id].last_output_at is not None)
        assert rig.manager.watch_quiet() == [], "it spoke a moment ago"

        item = await rig.asked()
        assert item.session_id == session_id
        assert item.title == (
            "mock has said nothing for 1 minute, and its programs are doing no work"
        )
        assert item.detail.startswith("No call of its is open, so it may be waiting on its model.")
        assert "Nothing has stopped it." in item.detail
        assert item.data["quiet_since"] == rig.state.sessions[session_id].last_output_at
        assert rig.state.sessions[session_id].status == "running"
        assert rig.manager.watch_quiet() == [], "asked once per quiet spell"

        # Keep waiting: asked again only after another quiet spell from now.
        rig.manager.resolve_inbox(item.id, "dismiss")
        assert rig.manager.watch_quiet() == []
        assert rig.state.sessions[session_id].status == "running"
        again = await rig.asked()
        assert again.id != item.id

        # Stop: the run is cancelled.
        rig.manager.resolve_inbox(again.id, "deny")
        await asyncio.wait_for(rig.manager.wait(session_id), 10)
        assert rig.state.sessions[session_id].status == "cancelled"
        assert rig.state.inbox[again.id].decision == "deny"
        assert rig.state.inbox[again.id].resolved_by == "user"
    finally:
        with contextlib.suppress(Exception):
            rig.manager.cancel(session_id)


async def test_the_item_names_the_call_the_run_waits_on(work: Path, repo: Path) -> None:
    rig = Rig(work)
    prompt = 'looking\n!slow 30 Bash {"command": "npm run dev"}\ndone'
    session_id = rig.manager.start(harness="mock", prompt=prompt, cwd=repo)
    try:
        item = await rig.asked()
        assert item.detail.startswith("It is waiting on Bash, called 1 minute ago.")
        assert [call["name"] for call in item.data["open_calls"]] == ["Bash"]
    finally:
        rig.manager.cancel(session_id)
        await asyncio.wait_for(rig.manager.wait(session_id), 10)


async def test_the_item_closes_when_the_run_speaks_or_ends(work: Path, repo: Path) -> None:
    rig = Rig(work)
    prompt = "first\n!sleep 1.5\nsecond\n!sleep 30\nnever said"
    session_id = rig.manager.start(harness="mock", prompt=prompt, cwd=repo)
    try:
        item = await rig.asked()
        await until(lambda: rig.state.inbox[item.id].status != "open")
        closed = rig.state.inbox[item.id]
        assert (closed.decision, closed.note, closed.resolved_by) == (
            "dismiss",
            QUIET_CARRIED_ON,
            "system",
        )
        assert rig.state.sessions[session_id].status == "running"

        later = await rig.asked()
        rig.manager.cancel(session_id)
        await asyncio.wait_for(rig.manager.wait(session_id), 10)
        assert (rig.state.inbox[later.id].decision, rig.state.inbox[later.id].note) == (
            "dismiss",
            QUIET_ENDED,
        )
        assert rig.quiet() == []
    finally:
        with contextlib.suppress(Exception):
            rig.manager.cancel(session_id)


async def test_a_run_whose_programs_work_is_not_asked_about(work: Path, repo: Path) -> None:
    rig = Rig(work)
    session_id = rig.manager.start(harness="mock", prompt=SLEEPER, cwd=repo)
    try:
        await until(lambda: rig.state.sessions[session_id].last_output_at is not None)
        await asyncio.sleep(0.6)  # quiet for longer than quiet_after
        run = rig.manager._runs[session_id]
        run.activity.since = time.monotonic()  # as the watcher notes it after a burst of work
        assert rig.manager.watch_quiet() == []
        # Where the process table cannot be read, nothing is known, so nothing is asked.
        run.activity.seen_at = None
        run.activity.since = 0.0
        assert rig.manager.watch_quiet() == []
        assert rig.quiet() == []
    finally:
        rig.manager.cancel(session_id)
        await asyncio.wait_for(rig.manager.wait(session_id), 10)


async def test_an_item_whose_run_is_gone_is_closed(work: Path, repo: Path) -> None:
    # As an earlier daemon would leave it: open, with no run behind it any more.
    rig = Rig(work)
    session_id = rig.manager.start(harness="mock", prompt="hi", cwd=repo)
    await asyncio.wait_for(rig.manager.wait(session_id), 10)
    left = rig.manager.open_item(session_id, QUIET_ITEM, "mock has said nothing")
    assert rig.manager.watch_quiet() == []
    assert (rig.state.inbox[left].status, rig.state.inbox[left].note) == ("resolved", QUIET_ENDED)


async def test_a_quiet_item_is_only_stopped_or_kept(work: Path, repo: Path) -> None:
    rig = Rig(work)
    session_id = rig.manager.start(harness="mock", prompt=SLEEPER, cwd=repo)
    try:
        item = await rig.asked()
        for decision in ("approve", "send_back"):
            with pytest.raises(ElamError, match="stopped with deny"):
                rig.manager.resolve_inbox(item.id, decision, note="go on")
        assert rig.state.inbox[item.id].status == "open"
    finally:
        rig.manager.cancel(session_id)
        await asyncio.wait_for(rig.manager.wait(session_id), 10)
