"""A long history: the lookups give what a scan of everything gives, the lists can be cut to the
newest, and the scorecard does not slow down with the square of it."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from conftest import Running

from elamness import events as ev
from elamness.cli import CliError
from elamness.scorecard import scorecard
from elamness.state import State
from elamness.store import EventStore


def history(count: int, store: EventStore | None = None) -> tuple[EventStore, State]:
    """COUNT conversations: a worker sent back once, a judge of it, and a decided review."""
    store = store or EventStore(":memory:")
    state = State()
    store.subscribe(state.apply)

    def add(event: str, session: str, /, **data: Any) -> None:
        store.append(event, session_id=session, data=data, actor="user")

    for n in range(count):
        first, second, judge = f"ses_{n:06d}a", f"ses_{n:06d}b", f"ses_{n:06d}c"
        common = {"harness": "mock", "prompt": "do it", "cwd": "/work/repo", "root_id": first}
        add(ev.SESSION_CREATED, first, **common)
        add(ev.SESSION_FINISHED, first, ok=True, cost_usd=0.01)
        about = {"harness": "mock", "prompt": "judge", "cwd": "/work/repo", "root_id": judge}
        add(ev.SESSION_CREATED, judge, **about, role="judge", judges=first)
        add(ev.SESSION_FINISHED, judge, ok=True)
        add(ev.SESSION_CREATED, second, **common, parent_id=first)
        add(ev.SESSION_FINISHED, second, ok=True)
        add(ev.INBOX_OPENED, second, item_id=f"inb_{n:06d}", kind="review", title="t", data={})
        if n:
            add(ev.INBOX_RESOLVED, second, item_id=f"inb_{n:06d}", decision="approve")
    return store, state


def test_the_lookups_say_what_a_scan_of_everything_says() -> None:
    store, state = history(5)
    for again in (state, State.replay(store.read_all())):
        everyone = list(again.sessions.values())
        for root in {session.root_id for session in everyone}:
            runs = [s for s in everyone if s.root_id == root]
            ids = {s.id for s in runs}
            assert again.conversation(root) == runs
            assert again.judges_of(ids) == [s for s in everyone if s.judges in ids]
            assert again.items_of(ids) == [i for i in again.inbox.values() if i.session_id in ids]
        assert [i.id for i in again.open_inbox()] == ["inb_000000"]


def test_the_newest_come_with_their_conversations_and_what_still_runs() -> None:
    store, state = history(5)
    assert [s.id for s in state.newest_sessions(1)] == ["ses_000004a", "ses_000004c", "ses_000004b"]
    store.append(
        ev.SESSION_CREATED,
        session_id="ses_going",
        data={"harness": "mock", "root_id": "ses_000001a", "parent_id": "ses_000001b"},
    )
    for n in (7, 8):
        store.append(ev.SESSION_CREATED, session_id=f"ses_{n}", data={"harness": "mock"})
        store.append(ev.SESSION_FINISHED, session_id=f"ses_{n}", data={"ok": True})
    found = [s.id for s in state.newest_sessions(1)]
    assert found == ["ses_000001a", "ses_000001c", "ses_000001b", "ses_going", "ses_8"]


def test_ten_times_the_history_does_not_take_a_hundred_times_as_long() -> None:
    def took(count: int) -> float:
        _, state = history(count)
        best = 9.0
        for _ in range(3):
            began = time.perf_counter()
            [found] = scorecard(state)["folders"]
            best = min(best, time.perf_counter() - began)
        [agent] = found["agents"]
        assert (agent["conversations"], agent["open"]) == (count, 1)
        return best

    assert took(2000) < 40 * took(200), "linear is 10 times, a scan per conversation is 100"


def test_the_lists_can_be_cut_to_the_newest(daemon: Running, repo: Path) -> None:
    ids = []
    for word in ("one", "two", "three"):
        body = {"harness": "mock", "prompt": f"!deny X {{}}\n{word}", "cwd": str(repo)}
        ids.append(daemon.client.request("POST", "/v1/sessions", body=body)["session"]["id"])
        while daemon.core.sessions._tasks:
            time.sleep(0.02)

    def listed(path: str, **params: Any) -> dict[str, Any]:
        return daemon.client.request("GET", path, params=params)

    page = listed("/v1/sessions", newest=2)
    assert [s["id"] for s in page["sessions"]] == ids[1:] and page["total"] == 3
    assert len(listed("/v1/sessions")["sessions"]) == 3
    items = listed("/v1/inbox")["items"]
    assert len(items) == 3
    daemon.client.request(
        "POST", f"/v1/inbox/{items[1]['id']}/resolve", body={"decision": "dismiss"}
    )
    cut = listed("/v1/inbox", status="all", newest=1)["items"]
    assert [item["id"] for item in cut] == [items[0]["id"], items[2]["id"]], "open ones stay"
    for bad in ("0", "-1", "x", "9999999999"):
        with pytest.raises(CliError, match="newest must be"):
            listed("/v1/sessions", newest=bad)
