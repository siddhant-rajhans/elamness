"""The session runner, driven directly with the mock agent."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from helpers import kill, process_gone, set_home

from elamness import events as ev
from elamness import system
from elamness.agents.base import Launch, RunRequest
from elamness.agents.mock import MockAdapter
from elamness.errors import Conflict, ElamError, NotFound
from elamness.sessions import (
    BUDGET_PROMPT,
    CHECK_FIRST,
    RESUME_PROMPT,
    RETRY_PROMPT,
    SessionManager,
    _cut_note,
)
from elamness.state import State
from elamness.store import EventStore

pytestmark = pytest.mark.anyio

SLEEPER = "working\n!sleep 120\nnever reached"


class Rig:
    def __init__(self, work: Path, **options: Any) -> None:
        self.store = EventStore(":memory:")
        self.state = State()
        self.store.subscribe(self.state.apply)
        adapters = {"mock": MockAdapter(), "missing": MissingAdapter()}
        options.setdefault("objects", work.parent / "objects")
        self.manager = SessionManager(
            self.store, self.state, adapters, allowed_roots=[work], kill_after=0.3, **options
        )

    async def run(self, cwd: Path, prompt: str, **options: Any) -> str:
        session_id = self.manager.start(harness="mock", prompt=prompt, cwd=cwd, **options)
        await asyncio.wait_for(self.manager.wait(session_id), 30)
        return session_id

    def types(self, session_id: str) -> list[str]:
        found = self.store.read(session_id=session_id)
        return [event.type for event in found if event.type.startswith("session.")]

    def messages(self, session_id: str) -> list[str]:
        found = self.store.read(session_id=session_id, types=[ev.SESSION_MESSAGE])
        return [event.data["text"] for event in found]


class MissingAdapter(MockAdapter):
    """An agent whose program is not installed."""

    name = "missing"

    def launch(self, request: RunRequest) -> Launch:
        return Launch(argv=["/nonexistent/agent-binary"], stdin_text=request.prompt)


async def until(check: Callable[[], Any], timeout: float = 20.0) -> None:
    async with asyncio.timeout(timeout):
        while not check():
            await asyncio.sleep(0.01)


async def test_a_session_becomes_a_run_of_events(work: Path, repo: Path) -> None:
    rig = Rig(work)
    session_id = await rig.run(repo, 'hello\n!tool Read {"file": "README.md"}\nall done')

    assert rig.types(session_id) == [
        ev.SESSION_CREATED,
        ev.SESSION_BASELINE,
        ev.SESSION_STARTED,
        ev.SESSION_MESSAGE,
        ev.SESSION_TOOL_CALL,
        ev.SESSION_TOOL_RESULT,
        ev.SESSION_MESSAGE,
        ev.SESSION_FINISHED,
    ]
    session = rig.state.sessions[session_id]
    assert session.status == "finished"
    assert session.result == "all done"
    assert session.model == "mock-1"
    assert session.harness_session_id and session.harness_session_id.startswith("mock-")
    assert session.changed_files == 0
    assert rig.state.open_inbox() == []


async def test_the_model_is_passed_through(work: Path, repo: Path) -> None:
    rig = Rig(work)
    session_id = await rig.run(repo, "hi", model="mock-large")
    session = rig.state.sessions[session_id]
    assert (session.requested_model, session.model) == ("mock-large", "mock-large")


async def test_changed_files_open_a_review_item(work: Path, repo: Path) -> None:
    rig = Rig(work)
    session_id = await rig.run(repo, "!write notes/plan.txt first draft\ndone")

    session = rig.state.sessions[session_id]
    assert (session.changed_files, session.changed_paths) == (1, ["notes/plan.txt"])
    [item] = rig.state.open_inbox()
    assert (item.kind, item.session_id) == ("review", session_id)
    assert item.data["paths"] == ["notes/plan.txt"]

    rig.manager.resolve_inbox(item.id, "approve", note="looks right")
    assert rig.state.open_inbox() == []
    assert rig.state.inbox[item.id].decision == "approve"


async def test_a_refused_call_waits_in_the_inbox(work: Path, repo: Path) -> None:
    rig = Rig(work)
    session_id = await rig.run(repo, '!deny Bash {"command": "make deploy"}\nI need approval')

    assert ev.SESSION_PERMISSION_DENIED in rig.types(session_id)
    session = rig.state.sessions[session_id]
    assert (session.status, session.denials) == ("finished", 1)
    [item] = rig.state.open_inbox()
    assert item.kind == "permission"
    [denial] = item.data["denials"]
    assert denial["tool_name"] == "Bash"
    assert denial["input"] == {"command": "make deploy"}
    assert denial["rule"] == "Bash"
    assert item.data["can_continue"] is True


async def test_approving_allows_the_call_and_continues_the_agent(work: Path, repo: Path) -> None:
    rig = Rig(work)
    first = await rig.run(repo, '!deny Bash {"command": "make deploy"}')
    [item] = rig.state.open_inbox()

    outcome = rig.manager.resolve_inbox(item.id, "approve")
    second = outcome["continued_session_id"]
    await asyncio.wait_for(rig.manager.wait(second), 30)

    parent, child = rig.state.sessions[first], rig.state.sessions[second]
    assert child.parent_id == first
    assert child.allow_tools == ["Bash"]
    assert child.harness_session_id == parent.harness_session_id
    assert child.status == "finished"
    resolved = rig.state.inbox[item.id]
    assert (resolved.status, resolved.decision) == ("resolved", "approve")
    with pytest.raises(Conflict, match="already resolved"):
        rig.manager.resolve_inbox(item.id, "deny")


async def test_an_allowed_tool_is_no_longer_refused(work: Path, repo: Path) -> None:
    rig = Rig(work)
    first = await rig.run(repo, '!deny Bash {"command": "ls"}')
    second = rig.manager.continue_session(first, '!deny Bash {"command": "ls"}', ["Bash"])
    await asyncio.wait_for(rig.manager.wait(second), 30)

    assert ev.SESSION_PERMISSION_DENIED not in rig.types(second)
    assert rig.state.sessions[second].denials == 0


async def test_denying_closes_the_item_and_starts_nothing(work: Path, repo: Path) -> None:
    rig = Rig(work)
    await rig.run(repo, '!deny Bash {"command": "rm -rf build"}')
    [item] = rig.state.open_inbox()
    outcome = rig.manager.resolve_inbox(item.id, "deny", note="not this one")

    assert outcome["continued_session_id"] is None
    assert len(rig.state.sessions) == 1
    assert rig.state.inbox[item.id].decision == "deny"


async def test_inbox_decisions_are_checked(work: Path, repo: Path) -> None:
    rig = Rig(work)
    await rig.run(repo, "!write a.txt x")
    [item] = rig.state.open_inbox()
    with pytest.raises(ElamError, match="decision must be one of"):
        rig.manager.resolve_inbox(item.id, "maybe")
    with pytest.raises(NotFound):
        rig.manager.resolve_inbox("inb_missing", "approve")
    assert rig.state.inbox[item.id].status == "open"


async def test_a_run_that_reports_failure(work: Path, repo: Path) -> None:
    rig = Rig(work)
    session_id = await rig.run(repo, "trying\n!fail the build is broken")

    session = rig.state.sessions[session_id]
    assert (session.status, session.error) == ("failed", "the build is broken")
    [item] = rig.state.open_inbox()
    assert (item.kind, item.detail) == ("failed", "the build is broken")


async def test_an_agent_that_dies_without_a_result(work: Path, repo: Path) -> None:
    rig = Rig(work)
    session_id = await rig.run(repo, "starting\n!crash")

    assert rig.types(session_id)[-1] == ev.SESSION_FAILED
    session = rig.state.sessions[session_id]
    assert session.status == "failed"
    assert "exited with code 3 before reporting a result" in (session.error or "")
    assert [item.kind for item in rig.state.open_inbox()] == ["failed"]


async def test_an_agent_that_cannot_be_started(work: Path, repo: Path) -> None:
    rig = Rig(work)
    session_id = rig.manager.start(harness="missing", prompt="hello", cwd=repo)
    await asyncio.wait_for(rig.manager.wait(session_id), 30)

    session = rig.state.sessions[session_id]
    assert session.status == "failed"
    assert "could not start missing" in (session.error or "")


async def test_cancel_stops_the_agent(work: Path, repo: Path) -> None:
    rig = Rig(work)
    session_id = rig.manager.start(harness="mock", prompt=SLEEPER, cwd=repo)
    await until(lambda: rig.state.sessions[session_id].status == "running")

    rig.manager.cancel(session_id)
    assert rig.state.sessions[session_id].status == "cancelled"
    await asyncio.wait_for(rig.manager.wait(session_id), 10)

    assert rig.types(session_id)[-1] == ev.SESSION_CANCELLED
    assert rig.state.open_inbox() == []
    with pytest.raises(Conflict, match="already cancelled"):
        rig.manager.cancel(session_id)
    with pytest.raises(NotFound):
        rig.manager.cancel("ses_missing")


def _handed(rig: Rig, session_id: str) -> str:
    """What the mock agent was handed, which it says back."""
    said = [e for e in rig.store.read(session_id=session_id) if e.type == ev.SESSION_MESSAGE]
    return "\n".join(event.data["text"] for event in said)


async def test_a_follow_up_says_why_the_last_run_was_cut(work: Path, repo: Path) -> None:
    rig = Rig(work)
    first = rig.manager.start(harness="mock", prompt=SLEEPER, cwd=repo)
    await until(lambda: rig.state.sessions[first].harness_session_id is not None)
    rig.manager.cancel(first)
    await asyncio.wait_for(rig.manager.wait(first), 10)

    second = rig.manager.continue_session(first, "try the other file")
    await asyncio.wait_for(rig.manager.wait(second), 30)
    handed = _handed(rig, second)
    assert "The person stopped your last run" in handed and CHECK_FIRST in handed
    assert "try the other file" in handed
    assert rig.state.sessions[second].prompt == "try the other file", "the person's own words"

    # That run ended by itself, so the next one is handed the message alone.
    third = rig.manager.continue_session(second, "and now this")
    await asyncio.wait_for(rig.manager.wait(third), 30)
    assert _handed(rig, third) == "and now this"


async def test_a_run_cut_by_the_daemon_or_the_provider_is_not_blamed_on_the_person(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    session_id = rig.manager.start(harness="mock", prompt=SLEEPER, cwd=repo)
    await until(lambda: rig.state.sessions[session_id].harness_session_id is not None)
    await asyncio.wait_for(rig.manager.shutdown(), 10)
    note = _cut_note(rig.state.sessions[session_id])
    assert note is not None and "Elamness stopped, not by the person" in note

    view = rig.state.sessions[session_id]
    view.status, view.failure = "failed", {"class": "limit"}
    assert "provider failed, not by the person" in (_cut_note(view) or "")
    view.failure = None
    assert _cut_note(view) is None, "a run the agent itself failed was not cut"
    view.status, view.cancelled_by = "cancelled", "budget"
    assert "budget was used up, not by the person" in (_cut_note(view) or "")
    for words in (RESUME_PROMPT, RETRY_PROMPT, BUDGET_PROMPT):
        assert CHECK_FIRST in words


async def test_shutdown_interrupts_what_is_running(work: Path, repo: Path) -> None:
    rig = Rig(work)
    session_id = rig.manager.start(harness="mock", prompt=SLEEPER, cwd=repo)
    await until(lambda: rig.state.sessions[session_id].status == "running")

    await asyncio.wait_for(rig.manager.shutdown(), 10)

    assert rig.state.sessions[session_id].status == "interrupted"
    [item] = rig.state.open_inbox()
    assert (item.kind, item.data["can_continue"]) == ("interrupted", True)

    # Approving an interrupted session picks the agent's own conversation up again.
    outcome = rig.manager.resolve_inbox(item.id, "approve")
    resumed = outcome["continued_session_id"]
    await asyncio.wait_for(rig.manager.wait(resumed), 30)
    assert rig.state.sessions[resumed].parent_id == session_id
    assert (
        rig.state.sessions[resumed].harness_session_id
        == rig.state.sessions[session_id].harness_session_id
    )


async def test_sessions_a_dead_daemon_left_running_are_marked(work: Path, repo: Path) -> None:
    rig = Rig(work)
    rig.store.append(
        ev.SESSION_CREATED,
        actor="user",
        session_id="ses_old",
        data={"harness": "mock", "prompt": "x", "cwd": str(repo)},
    )
    rig.store.append(
        ev.SESSION_STARTED, actor="agent", session_id="ses_old", data={"harness_session_id": "m1"}
    )

    assert rig.manager.interrupt_stale() == 1
    assert rig.state.sessions["ses_old"].status == "interrupted"
    assert [item.kind for item in rig.state.open_inbox()] == ["interrupted"]
    assert rig.manager.interrupt_stale() == 0


async def test_background_processes_end_with_the_session(work: Path, repo: Path) -> None:
    rig = Rig(work)
    session_id = await rig.run(repo, "!spawn 120\ndone")
    [spawned] = [text for text in rig.messages(session_id) if text.startswith("spawned ")]
    pid = int(spawned.split()[1])
    await until(lambda: process_gone(pid), timeout=10)


@pytest.mark.parametrize("mode", ["", " stubborn"])
async def test_a_leftover_process_holding_the_output_cannot_hang_a_session(
    work: Path, repo: Path, mode: str
) -> None:
    # The child inherits the agent's output pipes and sleeps for two minutes. Without
    # care the session would stay "running" until it woke up.
    rig = Rig(work)
    session_id = rig.manager.start(harness="mock", prompt=f"!hold 120{mode}\ndone", cwd=repo)
    await asyncio.wait_for(rig.manager.wait(session_id), 10)

    assert rig.state.sessions[session_id].status == "finished"
    [spawned] = [text for text in rig.messages(session_id) if text.startswith("spawned ")]
    await until(lambda: process_gone(int(spawned.split()[1])), timeout=10)


async def test_a_leftover_process_outside_the_group_cannot_hang_a_session(
    work: Path, repo: Path
) -> None:
    # This one started its own session, so stopping the agent's process group does not
    # reach it. The session must still end, and let go of the pipes it holds.
    rig = Rig(work)
    session_id = rig.manager.start(harness="mock", prompt="!hold 120 detached\ndone", cwd=repo)
    try:
        await asyncio.wait_for(rig.manager.wait(session_id), 10)
        assert rig.state.sessions[session_id].status == "finished"
    finally:
        for text in rig.messages(session_id):
            if text.startswith("spawned "):
                kill(int(text.split()[1]))


async def test_secrets_in_the_daemon_environment_do_not_reach_agents(
    work: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-real-key")
    monkeypatch.setenv("GITHUB_TOKEN", "not-a-real-token")
    rig = Rig(work)
    session_id = await rig.run(repo, "!env ANTHROPIC_API_KEY\n!env GITHUB_TOKEN\n!env PATH")
    assert rig.messages(session_id) == [
        "ANTHROPIC_API_KEY is not set",
        "GITHUB_TOKEN is not set",
        "PATH is set",
    ]


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"harness": "nope"}, "unknown harness"),
        ({"prompt": "   "}, "prompt is empty"),
        ({"model": "--dangerously-skip-permissions"}, "not a valid model"),
        ({"allow_tools": ["--add-dir=/"]}, "not a valid allow rule"),
        ({"cwd": "/"}, "refusing to run an agent in (/|[A-Z]:)"),
        ({"cwd": "OUTSIDE"}, "outside the allowed roots"),
        ({"cwd": "FILE"}, "not a directory"),
    ],
)
async def test_requests_that_are_refused_leave_no_trace(
    work: Path, repo: Path, tmp_path: Path, options: dict[str, Any], message: str
) -> None:
    rig = Rig(work)
    request: dict[str, Any] = {"harness": "mock", "prompt": "hello", "cwd": repo, **options}
    if request["cwd"] == "OUTSIDE":
        request["cwd"] = tmp_path
    elif request["cwd"] == "FILE":
        request["cwd"] = repo / "README.md"
    with pytest.raises(ElamError, match=message):
        rig.manager.start(**request)
    assert rig.store.last_seq() == 0


async def test_the_home_directory_itself_is_refused(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_home(monkeypatch, work)
    rig = Rig(work)
    with pytest.raises(ElamError, match="refusing to run an agent"):
        rig.manager.start(harness="mock", prompt="hello", cwd=work)


async def test_the_limit_on_running_sessions(work: Path, repo: Path) -> None:
    rig = Rig(work, max_active=1)
    first = rig.manager.start(harness="mock", prompt=SLEEPER, cwd=repo)
    with pytest.raises(Conflict, match="already running"):
        rig.manager.start(harness="mock", prompt="hello", cwd=repo)

    rig.manager.cancel(first)
    await asyncio.wait_for(rig.manager.wait(first), 10)
    second = await rig.run(repo, "now there is room")
    assert rig.state.sessions[second].status == "finished"


async def test_a_running_session_cannot_be_continued(work: Path, repo: Path) -> None:
    rig = Rig(work)
    session_id = rig.manager.start(harness="mock", prompt=SLEEPER, cwd=repo)
    await until(lambda: rig.state.sessions[session_id].status == "running")
    with pytest.raises(Conflict, match="still running"):
        rig.manager.continue_session(session_id, "more")
    rig.manager.cancel(session_id)
    await asyncio.wait_for(rig.manager.wait(session_id), 10)


async def test_a_program_in_a_group_of_its_own_ends_with_the_run(work: Path, repo: Path) -> None:
    # Claude Code starts each command's shell as the leader of a group of its own, so a
    # signal to the agent's group misses it. The run notes its tree, and ends it all.
    rig = Rig(work, tree_every=0.2)
    session_id = await rig.run(repo, "!spawn 120 detached\n!sleep 1\ndone")
    [spawned] = [text for text in rig.messages(session_id) if text.startswith("spawned ")]
    pid = int(spawned.split()[1])
    try:
        await until(lambda: process_gone(pid), timeout=10)
    finally:
        kill(pid)


async def test_a_cancel_ends_what_the_agent_started_in_groups_of_its_own(
    work: Path, repo: Path
) -> None:
    rig = Rig(work, tree_every=60)  # the cancel reads the tree itself
    session_id = rig.manager.start(
        harness="mock", prompt="!spawn 120 detached\n!sleep 120\nnever", cwd=repo
    )
    await until(lambda: any(text.startswith("spawned ") for text in rig.messages(session_id)))
    [spawned] = [text for text in rig.messages(session_id) if text.startswith("spawned ")]
    pid = int(spawned.split()[1])
    try:
        rig.manager.cancel(session_id)
        await asyncio.wait_for(rig.manager.wait(session_id), 10)
        await until(lambda: process_gone(pid), timeout=10)
    finally:
        kill(pid)


async def test_a_mode_that_lets_calls_through_unasked_is_said_plainly(
    work: Path, repo: Path
) -> None:
    from elamness import render

    rig = Rig(work)
    session_id = await rig.run(repo, "!mode bypassPermissions\ndone")
    assert rig.state.sessions[session_id].permission_mode == "bypassPermissions"
    [started] = rig.store.read(types=[ev.SESSION_STARTED])
    line = render.event_line({"type": started.type, "data": started.data}) or ""
    assert line.endswith(
        "permission mode bypassPermissions: may let calls through without asking, so they "
        "skip the inbox"
    )
    assert render.mode_words("default") == "permission mode default"


async def test_what_a_run_left_running_still_counts_as_the_runs_until_it_is_gone(
    work: Path, repo: Path
) -> None:
    # It ignores the polite stop. Until the hard one it could otherwise accept the very
    # work it came from: nothing else may be running by then.
    from elamness import procs

    rig = Rig(work, tree_every=0.2)
    rig.manager._kill_after = 3.0
    session_id = await rig.run(repo, "!spawn 120 stubborn\n!sleep 1\ndone")
    [spawned] = [text for text in rig.messages(session_id) if text.startswith("spawned ")]
    pid = int(spawned.split()[1])
    if system.WINDOWS:  # no polite stop there: what is left ends with the run's job, at once
        await until(lambda: process_gone(pid), timeout=2)
        assert not procs.any_started()
        return
    try:
        assert not process_gone(pid)
        table = procs.table()
        assert table is not None
        assert procs.agent_behind(table, pid) == f"the mock run {session_id}"
        await until(lambda: process_gone(pid), timeout=10)
        await until(lambda: not procs.any_started(), timeout=10)
    finally:
        kill(pid)


async def test_a_daemon_that_stops_leaves_no_stubborn_program_behind(
    work: Path, repo: Path
) -> None:
    rig = Rig(work, tree_every=0.2)
    rig.manager._kill_after = 30.0
    session_id = await rig.run(repo, "!spawn 120 stubborn\n!sleep 1\ndone")
    [spawned] = [text for text in rig.messages(session_id) if text.startswith("spawned ")]
    pid = int(spawned.split()[1])
    try:
        await asyncio.wait_for(rig.manager.shutdown(), 10)
        assert not rig.manager._sweeps
        await until(lambda: process_gone(pid), timeout=2)
    finally:
        kill(pid)


async def test_a_slow_look_at_the_checkout_does_not_lose_how_a_run_ended(
    work: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The run's end is recorded by what reads its output, after the checkout is frozen. The
    # limit on waiting for that output is for a pipe held open, never for the recording.
    rig = Rig(work)
    rig.manager._kill_after = 0.1
    real = rig.manager._review

    def slow(*args: Any) -> Any:
        time.sleep(2.0)
        return real(*args)

    monkeypatch.setattr(rig.manager, "_review", slow)
    session_id = await rig.run(repo, "!write new.txt text\ndone")
    assert rig.state.sessions[session_id].status == "finished"
    assert [item.kind for item in rig.state.open_inbox()] == ["review"]


async def test_a_run_whose_checkout_cannot_be_read_fails_and_says_so(
    work: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(work)

    def broken(*_args: Any) -> Any:
        raise PermissionError("the folder is locked")

    monkeypatch.setattr(rig.manager, "_review", broken)
    session_id = await rig.run(repo, "done")
    assert rig.state.sessions[session_id].status == "failed"
    [item] = rig.state.open_inbox()
    assert item.kind == "failed" and "the folder is locked" in item.detail


@pytest.mark.parametrize("mode", ["detached", "stubborn"])
async def test_a_program_started_just_before_the_agent_leaves_still_ends_with_the_run(
    work: Path, repo: Path, mode: str
) -> None:
    # The agent is gone before anything looked at what runs under it, and the program is in a
    # group of its own by then: only the mark in its environment says whose it is.
    rig = Rig(work, tree_every=60)
    session_id = await rig.run(repo, f"!spawn 120 {mode}\ndone")
    [spawned] = [text for text in rig.messages(session_id) if text.startswith("spawned ")]
    pid = int(spawned.split()[1])
    try:
        await until(lambda: process_gone(pid), timeout=10)
    finally:
        kill(pid)
