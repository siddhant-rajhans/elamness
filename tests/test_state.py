from __future__ import annotations

import json

from helpers import fixture

from elamness import events as ev
from elamness import render
from elamness.events import Event
from elamness.state import State
from elamness.store import EventStore


def _live() -> tuple[EventStore, State]:
    store = EventStore(":memory:")
    state = State()
    store.subscribe(state.apply)
    return store, state


def _snapshot(state: State) -> dict[str, object]:
    return {
        "sessions": {key: view.to_dict() for key, view in state.sessions.items()},
        "inbox": {key: item.to_dict() for key, item in state.inbox.items()},
        "workspaces": {key: view.to_dict() for key, view in state.workspaces.items()},
        "limits": state.limits,
        "last_seq": state.last_seq,
    }


def _create(store: EventStore, session_id: str = "ses_a") -> None:
    store.append(
        ev.SESSION_CREATED,
        actor="user",
        session_id=session_id,
        data={"harness": "mock", "prompt": "do it", "cwd": "/work", "model": "m-1"},
    )


def test_a_session_moves_through_its_states() -> None:
    store, state = _live()
    _create(store)
    session = state.sessions["ses_a"]
    assert (session.status, session.requested_model, session.model) == ("starting", "m-1", None)

    store.append(
        ev.SESSION_STARTED,
        actor="agent",
        session_id="ses_a",
        data={"harness_session_id": "h-1", "model": "m-1-exact", "permission_mode": "manual"},
    )
    assert (session.status, session.model, session.harness_session_id) == (
        "running",
        "m-1-exact",
        "h-1",
    )
    assert session.permission_mode == "manual"
    assert state.active_sessions() == [session]

    store.append(ev.SESSION_PERMISSION_DENIED, actor="agent", session_id="ses_a")
    store.append(
        ev.SESSION_FINISHED,
        actor="agent",
        session_id="ses_a",
        data={
            "ok": True,
            "result": "done",
            "cost_usd": 0.25,
            "num_turns": 3,
            "usage": {"output_tokens": 9},
            "changed_files": 2,
            "changed_paths": ["a.py", "b.py"],
        },
    )
    assert session.status == "finished"
    assert (session.result, session.cost_usd, session.num_turns) == ("done", 0.25, 3)
    assert (session.denials, session.changed_files) == (1, 2)
    assert session.changed_paths == ["a.py", "b.py"]
    assert session.finished_at is not None
    assert state.active_sessions() == []


def test_the_ways_a_session_can_end_badly() -> None:
    store, state = _live()
    for session_id in ("ses_a", "ses_b", "ses_c", "ses_d"):
        _create(store, session_id)
    store.append(ev.SESSION_FINISHED, actor="agent", session_id="ses_a", data={"ok": False})
    store.append(ev.SESSION_FAILED, session_id="ses_b", data={"error": "it broke"})
    store.append(ev.SESSION_CANCELLED, actor="user", session_id="ses_c")
    store.append(ev.SESSION_INTERRUPTED, session_id="ses_d", data={"error": "daemon stopped"})

    assert [state.sessions[key].status for key in ("ses_a", "ses_b", "ses_c", "ses_d")] == [
        "failed",
        "failed",
        "cancelled",
        "interrupted",
    ]
    assert state.sessions["ses_b"].error == "it broke"
    assert state.sessions["ses_d"].error == "daemon stopped"


def test_inbox_items_open_and_resolve() -> None:
    store, state = _live()
    _create(store)
    store.append(
        ev.INBOX_OPENED,
        session_id="ses_a",
        data={"item_id": "inb_1", "kind": "permission", "title": "needs you", "data": {"n": 1}},
    )
    [item] = state.open_inbox()
    assert (item.id, item.kind, item.session_id, item.data) == (
        "inb_1",
        "permission",
        "ses_a",
        {"n": 1},
    )

    store.append(ev.INBOX_RESOLVED, actor="user", data={"item_id": "inb_1", "decision": "deny"})
    assert state.open_inbox() == []
    assert (state.inbox["inb_1"].status, state.inbox["inb_1"].decision) == ("resolved", "deny")


def test_an_inbox_item_says_what_it_is_about() -> None:
    store, state = _live()

    def session(name: str, space: str | None = None, **data: object) -> None:
        given = {"harness": "mock", "prompt": f"what {name} is told", "cwd": "/state/ws_1", **data}
        store.append(ev.SESSION_CREATED, session_id=name, workspace_id=space, data=given)

    def about(session_id: str | None, kind: str = "review", **data: object) -> dict[str, str]:
        item = {"item_id": f"inb_{state.last_seq}", "kind": kind, "title": "t", "data": data}
        store.append(ev.INBOX_OPENED, session_id=session_id, data=item)
        return state.about(state.inbox[item["item_id"]])

    space = {"repo": "/code/shop", "path": "/state/ws_1", "branch": "elam/cart", "name": "cart"}
    store.append(ev.WORKSPACE_CREATED, workspace_id="ws_1", data=space)
    # Every run of a conversation is about what the first one was asked for.
    session("ses_a", "ws_1", prompt="Fix the\n  total", folder="/code/shop")
    session("ses_b", "ws_1", parent_id="ses_a", root_id="ses_a", prompt="go on")
    shop = {"task": "Fix the total", "folder": "shop", "workspace": "cart"}
    assert about("ses_a") == about("ses_b", "permission") == shop
    # A judge that failed is about the work it was reading.
    session("ses_j", role="judge", judges="ses_b", prompt="You are reviewing", cwd="/tmp/x")
    assert about("ses_j", "failed") == shop

    # A plan and a task are about what the person asked for, not what an agent is told.
    plan = {"plan_id": "pln_1", "task": "Add euros", "cwd": "/code/shop"}
    store.append(ev.PLAN_REQUESTED, actor="user", data=plan)
    session("ses_p", role="planner", plan_id="pln_1", cwd="/code/shop", folder="/code/shop")
    assert about("ses_p", "plan", plan_id="pln_1") == {"task": "Add euros", "folder": "shop"}
    task = {"prompt": "word " * 100, "repo": "/code/shop", "commit": "c"}
    store.append(ev.TASK_CREATED, actor="user", task_id="tsk_1", data=task)
    found = about(None, "task", task_id="tsk_1")
    assert (found["folder"], len(found["task"]), found["task"][-3:]) == ("shop", 300, "...")

    # Nothing is made up for what the log does not say.
    assert about("ses_unknown") == about(None) == {}


def test_words_an_older_version_stored_are_said_as_they_are_now() -> None:
    """Before 2026-12-23 counts were stored as "3 file(s)"; a check's output and an agent's
    calls quoted in a detail stay exactly as they were."""
    store, state = _live()
    _create(store)
    detail = (
        "protected path(s) appeared during the check: .envrc\n"
        "check: pytest -q: fail, exit 1 (no sandbox)\n"
        "end of its output:\n"
        "  2 test(s) failed"
    )
    store.append(
        ev.INBOX_OPENED,
        session_id="ses_a",
        data={
            "item_id": "inb_1",
            "kind": "review",
            "title": "check passed; 1 changed file(s) and 2 command(s) to review",
            "detail": detail,
        },
    )
    store.append(
        ev.JUDGE_VERDICT,
        actor="agent",
        session_id="ses_a",
        data={
            "verdict": "none",
            "why": "the judge agreed without saying whether it withdraws or keeps point(s) 2, 3",
        },
    )
    item = state.inbox["inb_1"]
    assert item.title == "check passed; 1 changed file and 2 commands to review"
    assert item.detail.split("\n")[0] == "a protected path appeared during the check: .envrc"
    assert item.detail.split("\n")[-1] == "  2 test(s) failed"
    [verdict] = state.verdicts[state.sessions["ses_a"].root_id]
    assert verdict["why"].endswith("withdraws or keeps points 2, 3")
    [opened] = store.read(types=[ev.INBOX_OPENED])
    line = render.event_line({"type": opened.type, "data": opened.data})
    assert line == "inbox  [review] check passed; 1 changed file and 2 commands to review  (inb_1)"


def test_limits_are_kept_per_harness() -> None:
    store, state = _live()
    store.append(ev.HARNESS_LIMITS, data={"harness": "claude", "status": "allowed_warning"})
    store.append(ev.HARNESS_LIMITS, data={"harness": "claude", "status": "allowed"})
    assert state.limits["claude"]["status"] == "allowed"
    assert "seen_at" in state.limits["claude"]


def test_events_for_unknown_sessions_are_ignored() -> None:
    store, state = _live()
    store.append(ev.SESSION_FINISHED, actor="agent", session_id="ses_ghost", data={"ok": True})
    assert state.sessions == {}
    assert state.last_seq == 1


def test_replaying_the_log_rebuilds_the_same_state() -> None:
    store, state = _live()
    _create(store, "ses_a")
    _create(store, "ses_b")
    store.append(ev.SESSION_STARTED, actor="agent", session_id="ses_a", data={"model": "m"})
    store.append(ev.SESSION_PERMISSION_DENIED, actor="agent", session_id="ses_a")
    store.append(ev.SESSION_FINISHED, actor="agent", session_id="ses_a", data={"ok": True})
    store.append(
        ev.INBOX_OPENED,
        session_id="ses_a",
        data={"item_id": "inb_1", "kind": "permission", "title": "t"},
    )
    store.append(ev.INBOX_RESOLVED, actor="user", data={"item_id": "inb_1", "decision": "approve"})
    store.append(ev.SESSION_CANCELLED, actor="user", session_id="ses_b")
    store.append(ev.HARNESS_LIMITS, data={"harness": "mock", "status": "allowed"})
    store.append(
        ev.WORKSPACE_CREATED,
        workspace_id="ws_1",
        data={"repo": "/r", "path": "/w", "branch": "elam/x", "base": "main"},
    )

    assert _snapshot(State.replay(store.read_all())) == _snapshot(state)


def test_a_log_written_at_milestone_0_still_replays() -> None:
    """The log is append-only, so every older shape of an event must keep its meaning."""
    lines = fixture("log_milestone0.jsonl").splitlines()
    events = [Event(**json.loads(line)) for line in lines]
    state = State.replay(events)

    wrote, refused, continued, broke = sorted(
        state.sessions.values(), key=lambda session: session.created_seq
    )
    assert (wrote.status, wrote.changed_files, wrote.changed_paths) == (
        "finished",
        1,
        ["notes/plan.txt"],
    )
    assert (refused.status, refused.denials) == ("finished", 1)
    assert (continued.parent_id, continued.status) == (refused.id, "finished")
    assert (broke.status, broke.error) == ("failed", "it broke")
    # What the newer code adds is filled in with what an old log can know.
    assert [s.root_id for s in (wrote, refused, continued, broke)] == [
        wrote.id,
        refused.id,
        refused.id,
        broke.id,
    ]
    assert (continued.reason, continued.round, continued.role) == ("follow_up", 0, "worker")
    assert all(s.tree_before is None and s.effects == [] for s in state.sessions.values())
    assert [s.id for s in state.conversation(refused.id)] == [refused.id, continued.id]

    decisions = sorted((item.kind, item.status, item.decision) for item in state.inbox.values())
    assert decisions == [
        ("failed", "open", None),
        ("permission", "resolved", "approve"),
        ("review", "resolved", "approve"),
    ]
    # The old review item was accepted, with no frozen tree to start the next review from.
    assert list(state.accepted) == [wrote.id] and state.accepted[wrote.id]["tree"] is None
    assert state.last_seq == len(events)


def test_accepting_a_review_records_the_frozen_tree() -> None:
    store, state = _live()
    _create(store, "ses_a")
    store.append(
        ev.INBOX_OPENED,
        session_id="ses_a",
        data={"item_id": "inb_1", "kind": "review", "title": "t", "data": {"tree": "abc"}},
    )
    store.append(
        ev.INBOX_RESOLVED,
        actor="user",
        session_id="ses_a",
        data={"item_id": "inb_1", "decision": "approve", "note": "fine"},
    )
    assert state.accepted["ses_a"]["tree"] == "abc"
    assert state.accepted["ses_a"]["item_id"] == "inb_1"
    item = state.inbox["inb_1"]
    assert (item.resolved_by, item.note) == ("user", "fine")

    # A send-back or a replaced item accepts nothing.
    _create(store, "ses_b")
    for item_id, decision in (("inb_2", "send_back"), ("inb_3", "superseded"), ("inb_4", "deny")):
        store.append(
            ev.INBOX_OPENED,
            session_id="ses_b",
            data={"item_id": item_id, "kind": "review", "title": "t", "data": {"tree": "def"}},
        )
        store.append(
            ev.INBOX_RESOLVED, session_id="ses_b", data={"item_id": item_id, "decision": decision}
        )
    assert "ses_b" not in state.accepted


def test_a_conversation_is_followed_through_its_sessions() -> None:
    store, state = _live()
    _create(store, "ses_a")
    store.append(
        ev.SESSION_BASELINE,
        session_id="ses_a",
        data={"checkout": "/work", "git_dir": "/work/.git", "tree": "t0", "shared_with": ["ses_x"]},
    )
    store.append(
        ev.SESSION_CREATED,
        actor="user",
        session_id="ses_b",
        data={
            "harness": "mock",
            "prompt": "again",
            "cwd": "/work",
            "parent_id": "ses_a",
            "root_id": "ses_a",
            "reason": "sent_back",
            "round": 1,
            "review_item_id": "inb_1",
        },
    )
    store.append(
        ev.SESSION_FINISHED,
        session_id="ses_b",
        data={
            "ok": True,
            "tree_after": "t2",
            "added": 3,
            "deleted": 1,
            "effects": [{"what": "ssh host", "ok": True}],
        },
    )
    first, second = state.conversation("ses_a")
    assert (first.tree_before, first.git_dir, first.shared_with) == ("t0", "/work/.git", ["ses_x"])
    assert (second.reason, second.round, second.review_item_id) == ("sent_back", 1, "inb_1")
    assert (second.tree_after, second.added, second.deleted) == ("t2", 3, 1)
    assert second.effects == [{"what": "ssh host", "ok": True}]
    assert state.conversation("ses_none") == []


def test_resumed_claude_cost_is_incremental_on_replay() -> None:
    store, live = _live()
    for name, parent, total in [("a", None, 1.0), ("b", "a", 1.25), ("c", "b", 2.0)]:
        store.append(
            ev.SESSION_CREATED,
            actor="user",
            session_id=name,
            data={"harness": "claude", "parent_id": parent},
        )
        store.append(
            ev.SESSION_STARTED,
            actor="agent",
            session_id=name,
            data={"harness_session_id": "vendor-session", "harness_version": "2.1.319"},
        )
        store.append(
            ev.SESSION_FINISHED,
            actor="agent",
            session_id=name,
            data={"ok": True, "cost_usd": total},
        )
    sessions = list(live.sessions.values())
    # Three runs, so a "before" taken from the wrong figure would show: `cost_usd` stays the
    # agent's total and `cost_run_usd` is each run's own.
    assert [s.cost_usd for s in sessions] == [1.0, 1.25, 2.0]
    assert [s.cost_run_usd for s in sessions] == [1, 0.25, 0.75]
    assert [s.cost_covers for s in sessions] == ["run", "conversation", "conversation"]


def _chain(live_store, version: str, finished: list[dict]) -> list:
    store, live = live_store
    for index, data in enumerate(finished):
        name, parent = "abc"[index], ("abc"[index - 1] if index else None)
        store.append(
            ev.SESSION_CREATED,
            actor="user",
            session_id=name,
            data={"harness": "claude", "parent_id": parent},
        )
        store.append(
            ev.SESSION_STARTED,
            actor="agent",
            session_id=name,
            data={"harness_session_id": "vendor-session", "harness_version": version},
        )
        store.append(ev.SESSION_FINISHED, actor="agent", session_id=name, data=data)
    return list(live.sessions.values())


def test_a_claude_older_than_2_1_277_reported_each_run_alone() -> None:
    finished = [{"ok": True, "cost_usd": total} for total in (1.0, 0.25, 0.75)]
    sessions = _chain(_live(), "2.1.276", finished)
    assert [s.cost_run_usd for s in sessions] == [1.0, 0.25, 0.75]
    assert [s.cost_covers for s in sessions] == ["run", "run", "run"]


def test_claude_s_own_figure_for_a_run_comes_before_the_subtraction() -> None:
    finished = [
        {"ok": True, "cost_usd": 1.0, "query_cost_usd": 1.0},
        # The agent's own figure wins over 1.5 - 1.0, and an unknown one stays unknown.
        {"ok": True, "cost_usd": 1.5, "query_cost_usd": 0.4},
        {"ok": False, "cost_usd": 2.0, "query_cost_usd": None},
    ]
    sessions = _chain(_live(), "2.1.319", finished)
    assert [s.cost_usd for s in sessions] == [1.0, 1.5, 2.0]
    assert [s.cost_run_usd for s in sessions] == [1.0, 0.4, None]


def test_a_stored_run_cost_is_kept_as_written() -> None:
    finished = [
        {"ok": True, "cost_usd": 1.0, "cost_covers": "run", "cost_run_usd": 1.0},
        {"ok": True, "cost_usd": 1.25, "cost_covers": "conversation", "cost_run_usd": 0.3},
    ]
    sessions = _chain(_live(), "2.1.319", finished)
    assert [s.cost_run_usd for s in sessions] == [1.0, 0.3]


def test_only_accepted_reviews_say_how_far_back_work_was_reviewed() -> None:
    store, state = _live()
    _create(store)

    def review(name: str, base: str, tree: str, decision: str, kind: str = "review") -> None:
        item = {"item_id": name, "kind": kind, "data": {"tree_base": base, "tree": tree}}
        store.append(ev.INBOX_OPENED, session_id="ses_a", data=item)
        store.append(ev.INBOX_RESOLVED, actor="user", data={"item_id": name, "decision": decision})

    review("inb_1", "t0", "t1", "dismiss")
    review("inb_2", "t1", "t2", "approve")
    assert state.reviewed_from("ses_a", "t2") == ["t2", "t1"], "nobody accepted what t1 holds"
    review("inb_3", "t0", "t1", "approve", kind="permission")
    assert state.reviewed_from("ses_a", "t2") == ["t2", "t1"]
    review("inb_4", "t2", "t3", "approve")
    review("inb_5", "t9", "t4", "approve")
    assert state.reviewed_from("ses_a", "t3") == ["t3", "t2", "t1"]
    assert state.reviewed_from("ses_a", "t0") == ["t0"]


def test_only_a_number_of_days_changes_how_long_copies_are_kept() -> None:
    store, state = _live()
    assert state.copies_days == 30
    for days in ("soon", 0, -1, 2.5, True, [7]):
        store.append(ev.COPIES_KEPT_FOR, actor="user", data={"days": days})
        assert state.copies_days == 30, days
    store.append(ev.COPIES_KEPT_FOR, actor="user", data={"days": 7})
    assert state.copies_days == 7
    store.append(ev.COPIES_KEPT_FOR, actor="user", data={"days": None})
    assert state.copies_days is None
