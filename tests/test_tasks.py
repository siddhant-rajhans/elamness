"""A task: one prompt given to several agents at once, each in a workspace of its own.

The attempts are ordinary conversations with the mock agent. To make two attempts behave
differently from one prompt, one of them runs under another name that swaps the prompt
for a script of its own (`Scripted`). Checks are real small shell commands, run with no
sandbox by name, as `tests/test_check.py` does.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from conftest import Running
from helpers import FIXTURES, full, git, room
from test_judge import PASS, ScriptedJudge
from test_sessions import until

from elamness import checking, render, sandbox, scorecard
from elamness import events as ev
from elamness import tasks as tasks_module
from elamness.agents.base import Launch, RunRequest
from elamness.agents.mock import MockAdapter
from elamness.config import Paths
from elamness.core import Core
from elamness.errors import Conflict, ElamError, LogNotWritten, NotFound
from elamness.events import Event
from elamness.sandbox import SandboxInfo
from elamness.state import State

pytestmark = pytest.mark.anyio

WORK = "!write done.txt yes\ndone"
LAZY = "nothing to do here"
NO_SANDBOX = SandboxInfo("bwrap", False, None, "bwrap is not installed")


@pytest.fixture(autouse=True)
def pinned_detection() -> Iterator[None]:
    sandbox._detected = NO_SANDBOX
    yield
    sandbox.reset_detect()


class Scripted(MockAdapter):
    """The mock agent under another name. It runs its own scripts, one per new prompt, in
    place of what it is handed, and keeps every request it was handed."""

    def __init__(self, name: str, scripts: list[str] | None = None) -> None:
        self.name = name
        self.scripts = list(scripts or [])
        self.requests: list[RunRequest] = []
        self._chosen: dict[str, str] = {}

    def launch(self, request: RunRequest) -> Launch:
        if request.prompt not in self._chosen:  # asked twice per run; answer the same
            self.requests.append(request)
            chosen = self.scripts.pop(0) if self.scripts else request.prompt
            self._chosen[request.prompt] = chosen
        return super().launch(dataclasses.replace(request, prompt=self._chosen[request.prompt]))


def plain(command: str, **extra: Any) -> dict[str, Any]:
    return {"command": command, "unsandboxed": True, **extra}


@pytest.fixture
async def make_core(tmp_path: Path, work: Path) -> AsyncIterator[Callable[..., Core]]:
    made: list[Core] = []

    def make(**options: Any) -> Core:
        options.setdefault("adapters", {"mock": MockAdapter()})
        core = Core(Paths(tmp_path / "home"), allowed_roots=[work], kill_after=0.3, **options)
        made.append(core)
        return core

    yield make
    for core in made:
        if core._lock_fd >= 0:
            await core.sessions.shutdown()
            core.close()


async def settle(core: Core) -> None:
    """Wait until nothing runs or is about to, and the task manager has had its look."""
    for _ in range(200):
        tasks = list(core.sessions._tasks.values())
        if not tasks:
            await asyncio.sleep(0.05)
            if not core.sessions._tasks:
                return
            continue
        await asyncio.wait(tasks, timeout=30)
    raise AssertionError("sessions did not settle")


async def run_task(core: Core, repo: Path, attempts: list[str], **options: Any) -> str:
    options.setdefault("prompt", WORK)
    task_id = await core.tasks.create(
        cwd=repo,
        attempts=[
            {"harness": h, "model": m or None} for h, _, m in (a.partition(":") for a in attempts)
        ],
        **options,
    )
    return task_id


def task_items(core: Core, status: str | None = None) -> list[Any]:
    return [
        item
        for item in core.state.inbox.values()
        if item.kind == "task" and (status is None or item.status == status)
    ]


def settled_events(core: Core, task_id: str) -> list[Event]:
    return [e for e in core.store.read(types=[ev.TASK_SETTLED]) if e.task_id == task_id]


def rows(core: Core, task_id: str) -> list[dict[str, Any]]:
    return core.tasks.view(task_id)["attempts"]


# ------------------------------------------------------------ rule 1: one commit


async def test_every_attempt_starts_from_one_commit_in_a_workspace_of_its_own(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    head = git(repo, "rev-parse", "HEAD").strip()
    task_id = await run_task(core, repo, ["mock", "mock:mock-big", "mock"])
    await settle(core)

    task = core.state.tasks[task_id]
    assert task.commit == head and task.repo == str(repo) and not task.dirty
    workspaces = [core.state.workspaces[a["workspace_id"]] for a in task.attempts]
    assert [w.base for w in workspaces] == [head] * 3
    assert len({w.path for w in workspaces}) == 3 and len({w.branch for w in workspaces}) == 3
    for number, (attempt, workspace) in enumerate(zip(task.attempts, workspaces, strict=True), 1):
        session = core.state.sessions[attempt["session_id"]]
        assert (session.task_id, session.attempt, session.cwd) == (task_id, number, workspace.path)
        assert git(Path(workspace.path), "rev-parse", "HEAD").strip() == head
    assert core.state.sessions[task.attempts[1]["session_id"]].requested_model == "mock-big"
    created = [e for e in core.store.read(types=[ev.SESSION_CREATED]) if e.task_id == task_id]
    assert [e.data["attempt"] for e in created] == [1, 2, 3]


async def test_attempts_keep_no_notes_that_other_runs_share(
    make_core: Callable[..., Core], repo: Path
) -> None:
    # Claude Code's auto memory is one pool for every worktree of a repository, so two
    # attempts side by side would read and extend each other's notes.
    core = make_core()
    look = "!env CLAUDE_CODE_DISABLE_AUTO_MEMORY\ndone"
    task_id = await run_task(core, repo, ["mock", "mock"], prompt=look)
    alone = core.sessions.start(harness="mock", prompt=look, cwd=repo)
    await settle(core)

    def said(session_id: str) -> list[str]:
        return [
            e.data["text"]
            for e in core.store.read(session_id=session_id, types=[ev.SESSION_MESSAGE])
        ]

    for attempt in core.state.tasks[task_id].attempts:
        assert said(attempt["session_id"])[0] == "CLAUDE_CODE_DISABLE_AUTO_MEMORY is set"
    assert said(alone)[0] == "CLAUDE_CODE_DISABLE_AUTO_MEMORY is not set"


async def test_the_commit_is_read_once_and_every_attempt_starts_from_it(
    make_core: Callable[..., Core], repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The person commits while the task is starting: no attempt starts from the new HEAD."""
    first = git(repo, "rev-parse", "HEAD").strip()
    real = tasks_module._head

    def then_commit(directory: Path) -> tuple[Path, str, int]:
        found = real(directory)
        (repo / "later.txt").write_text("later\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "later")
        return found

    monkeypatch.setattr(tasks_module, "_head", then_commit)
    core = make_core()
    task_id = await run_task(core, repo, ["mock", "mock"])
    await settle(core)
    task = core.state.tasks[task_id]
    assert task.commit == first != git(repo, "rev-parse", "HEAD").strip()
    for attempt in task.attempts:
        workspace = core.state.workspaces[attempt["workspace_id"]]
        assert workspace.base == first
        assert not (Path(workspace.path) / "later.txt").exists()


async def test_a_continuation_carries_its_attempt(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    task_id = await run_task(core, repo, ["mock", "mock"])
    await settle(core)
    first = core.state.tasks[task_id].attempts[0]["session_id"]
    [review] = [i for i in core.state.open_inbox() if i.session_id == first]
    later = core.sessions.resolve_inbox(review.id, "send_back", "add a line")[
        "continued_session_id"
    ]
    await settle(core)
    session = core.state.sessions[later]
    assert (session.task_id, session.attempt, session.root_id) == (task_id, 1, first)
    [created] = core.store.read(session_id=later, types=[ev.SESSION_CREATED])
    assert (created.task_id, created.data["task_id"], created.data["attempt"]) == (
        task_id,
        task_id,
        1,
    )


async def test_uncommitted_changes_are_in_no_attempt_and_said_so(
    make_core: Callable[..., Core], repo: Path
) -> None:
    (repo / "README.md").write_text("changed by hand\n")
    (repo / "loose.txt").write_text("not added\n")
    core = make_core()
    task_id = await run_task(core, repo, ["mock", "mock"], prompt="look\n!cat README.md")
    await settle(core)
    task = core.state.tasks[task_id]
    assert (task.dirty, task.dirty_paths) == (True, 2)
    for attempt in task.attempts:
        folder = Path(core.state.workspaces[attempt["workspace_id"]].path)
        assert (folder / "README.md").read_text() == "hello\n"
        assert not (folder / "loose.txt").exists()
    assert (repo / "README.md").read_text() == "changed by hand\n"


# ------------------------------------------------------ rule 2: refused, nothing made


def _nothing_made(core: Core, before: int) -> None:
    kinds = {e.type for e in core.store.read(after=before)}
    assert not kinds & {ev.TASK_CREATED, ev.WORKSPACE_CREATED, ev.SESSION_CREATED}, kinds


@pytest.mark.parametrize(
    ("attempts", "options", "message"),
    [
        (["mock"], {}, "at least 2 attempts; for one, use: elam run"),
        (["mock"] * 4, {}, "at most 3 attempt"),
        (["mock", "nope"], {}, "unknown harness: nope"),
        (["mock", "mock:-x"], {}, "not a valid model name"),
        (["mock", "mock"], {"prompt": "  "}, "the prompt is empty"),
        (["mock", "mock"], {"judge": {"harness": "nope"}}, "unknown harness for the judge"),
        (["mock", "mock"], {"check": {"command": "true"}}, "cannot run in a sandbox here"),
        (["mock", "mock"], {"env_names": ["ELAM_TEST_NOT_SET"]}, "not set where the daemon runs"),
    ],
)
async def test_a_task_that_cannot_start_makes_nothing(
    make_core: Callable[..., Core],
    repo: Path,
    attempts: list[str],
    options: dict[str, Any],
    message: str,
) -> None:
    core = make_core()
    before = core.store.last_seq()
    with pytest.raises(ElamError, match=message):
        await run_task(core, repo, attempts, **options)
    _nothing_made(core, before)
    assert core.state.tasks == {} and git(repo, "worktree", "list").count("\n") == 1


async def test_a_task_needs_a_repository_with_a_commit(
    make_core: Callable[..., Core], work: Path
) -> None:
    empty = work / "empty"
    empty.mkdir()
    git(empty, "init", "-q")
    plain_folder = work / "plain"
    plain_folder.mkdir()
    core = make_core()
    before = core.store.last_seq()
    with pytest.raises(ElamError, match="has no commit yet"):
        await run_task(core, empty, ["mock", "mock"])
    with pytest.raises(ElamError, match="not inside a git repository"):
        await run_task(core, plain_folder, ["mock", "mock"])
    _nothing_made(core, before)


async def test_every_attempt_needs_a_free_slot_and_a_judge_one_more(
    make_core: Callable[..., Core], repo: Path, work: Path
) -> None:
    judge = ScriptedJudge([PASS] * 3)
    core = make_core(adapters={"mock": MockAdapter(), "judge-mock": judge})
    gate = work / "gate.txt"
    busy = core.sessions.start(harness="mock", prompt=f"!waitfor {gate}", cwd=repo)
    before = core.store.last_seq()
    # One slot of four is taken: three attempts fit, three with a judge do not.
    with pytest.raises(Conflict) as refused:
        await run_task(core, repo, ["mock"] * 3, judge={"harness": "judge-mock"})
    assert str(refused.value) == (
        "this task needs 4 free session slots, 3 for the attempts and 1 for the judge; "
        "3 of 4 are free now"
    )
    _nothing_made(core, before)
    second = core.sessions.start(harness="mock", prompt=f"!waitfor {gate}", cwd=repo)
    with pytest.raises(Conflict, match="needs 3 free session slot"):
        await run_task(core, repo, ["mock"] * 3)
    _nothing_made(core, before + 1)
    with pytest.raises(Conflict, match="needs 3 free session slot.*1 for the judge; 2 of 4"):
        await run_task(core, repo, ["mock"] * 2, judge={"harness": "judge-mock"})
    task_id = await run_task(core, repo, ["mock"] * 2)
    gate.write_text("")
    await settle(core)
    assert len(core.state.tasks[task_id].attempts) == 2
    assert {core.state.sessions[s].status for s in (busy, second)} == {"finished"}


async def test_at_most_max_active_less_one_attempts(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core(max_active=6)
    with pytest.raises(ElamError, match="at most 5 attempt"):
        await run_task(core, repo, ["mock"] * 6)
    task_id = await run_task(core, repo, ["mock"] * 5)
    await settle(core)
    assert len(core.state.tasks[task_id].attempts) == 5


async def test_an_attempt_that_cannot_start_still_ends_in_a_state_a_person_sees(
    make_core: Callable[..., Core], repo: Path
) -> None:
    class Refusing(MockAdapter):
        name = "refusing"

        def launch(self, request: RunRequest) -> Launch:
            raise ElamError("this agent takes no prompt today")

    core = make_core(adapters={"mock": MockAdapter(), "refusing": Refusing()})
    task_id = await run_task(core, repo, ["mock", "refusing"])
    await settle(core)
    one, two = rows(core, task_id)
    assert one["state"] == "to review"
    assert (two["state"], two["session_id"]) == ("not started", None)
    assert "it could not be started: this agent takes no prompt today" in two["error"]
    assert two["workspace"] is not None, "its workspace was made and stays"
    [item] = task_items(core, "open")
    assert "this agent takes no prompt today" in item.detail


# ----------------------------------------------------- settling, and rule 5


async def test_one_attempt_passes_its_check_and_one_does_not(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core(adapters={"mock": MockAdapter(), "lazy": Scripted("lazy", [LAZY])})
    task_id = await run_task(
        core, repo, ["mock", "lazy"], check=plain("test -f done.txt", send_backs=0)
    )
    await settle(core)
    [item] = task_items(core, "open")
    assert item.title == "task settled: 1 of 2 attempts passed their check"
    assert item.session_id is None and item.data["task_id"] == task_id
    one, two = item.data["attempts"]
    assert (one["check"]["result"], one["passed"], one["state"]) == ("pass", True, "to review")
    assert (two["check"]["result"], two["passed"]) == ("fail", False)
    assert (one["files"], one["added"], one["deleted"]) == (1, 1, 0)
    assert one["item"]["kind"] == "review" and one["harness"] == "mock"
    assert one["workspace"] and one["session_id"] and one["seconds"] is not None
    assert "attempt 1: mock/mock-1, to review; check pass" in item.detail
    assert len(settled_events(core, task_id)) == 1
    assert core.state.tasks[task_id].status == "settled"


async def test_the_task_item_waits_for_every_attempt_and_one_waiting_on_you_counts(
    make_core: Callable[..., Core], repo: Path, work: Path
) -> None:
    gate = work / "go.txt"
    slow = Scripted("slow", [f"!waitfor {gate}\n!write done.txt slow\nfinished"])
    core = make_core(adapters={"mock": MockAdapter(), "slow": slow})
    task_id = await run_task(
        core, repo, ["mock", "slow"], prompt='!write a.txt x\n!deny Bash {"command": "ls"}'
    )
    first = core.state.tasks[task_id].attempts[0]["session_id"]
    # The first attempt ends with a refused call; the second waits. The manager has looked.
    await until(lambda: any(i.kind == "permission" for i in core.state.open_inbox()))
    await until(lambda: not core.tasks._scheduled)
    assert [i.kind for i in core.state.open_inbox()] == ["permission"]
    assert task_items(core) == [] and not core.tasks.settled(core.state.tasks[task_id])
    gate.write_text("")
    await settle(core)
    [item] = task_items(core, "open")
    one, two = item.data["attempts"]
    assert one["state"] == "waits on a permission" and one["latest_session_id"] == first
    assert two["state"] == "to review"
    assert item.title == "task settled: 2 attempts to compare; none had a check or a judge"
    # Turning the refused call down opens the review that run left; the task item follows.
    permission = next(i for i in core.state.open_inbox() if i.kind == "permission")
    core.sessions.resolve_inbox(permission.id, "deny")
    await settle(core)
    assert core.state.inbox[item.id].decision == "superseded"
    [newer] = task_items(core, "open")
    assert newer.data["attempts"][0]["item"]["kind"] == "review"
    assert newer.data["attempts"][0]["state"] == "to review"


async def test_a_task_the_log_did_not_take_whole_settles_once_it_can_be_written(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    full(core.store, f"NEW.type = '{ev.TASK_ATTEMPT_STARTED}'")
    with pytest.raises(LogNotWritten):
        await run_task(core, repo, ["mock", "mock"])
    await settle(core)
    [task] = core.state.tasks.values()
    assert task.attempts == [] and task_items(core) == []
    room(core.store)
    core.settle_unwritten()
    assert [row["error"] for row in rows(core, task.id)] == [tasks_module.NOT_STARTED] * 2
    [item] = task_items(core)
    assert item.status == "open"


async def test_a_tasks_item_the_log_did_not_take_is_opened_once_it_can_be_written(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    full(core.store, "NEW.type = 'inbox.opened' AND NEW.data LIKE '%\"kind\":\"task\"%'")
    await run_task(core, repo, ["mock", "mock"])
    await settle(core)
    await until(lambda: core.store.missed)
    assert task_items(core) == []
    room(core.store)
    core.settle_unwritten()
    assert len(task_items(core)) == 1


async def test_an_attempt_that_asks_says_so_and_goes_on_when_answered(
    make_core: Callable[..., Core], repo: Path
) -> None:
    asks = Scripted("asks", ["Which file do you mean?", "!write a.txt x\ndone"])
    core = make_core(adapters={"mock": MockAdapter(), "asks": asks})
    task_id = await run_task(core, repo, ["mock", "asks"])
    await settle(core)
    [item] = task_items(core, "open")
    one, two = item.data["attempts"]
    assert (one["state"], two["state"]) == ("to review", "asks you something")
    with pytest.raises(Conflict, match="only work waiting for review can be chosen"):
        core.tasks.accept(task_id, 2)

    [question] = [i for i in core.state.open_inbox() if i.kind == "question"]
    core.sessions.resolve_inbox(question.id, "send_back", note="a.txt")
    await settle(core)
    [newer] = task_items(core, "open")
    assert [row["state"] for row in newer.data["attempts"]] == ["to review", "to review"]


async def test_an_attempt_that_fails_is_settled(make_core: Callable[..., Core], repo: Path) -> None:
    core = make_core(
        adapters={"mock": MockAdapter(), "broken": Scripted("broken", ["!fail it broke"])}
    )
    task_id = await run_task(core, repo, ["mock", "broken"])
    await settle(core)
    _, two = rows(core, task_id)
    assert two["state"] == "failed" and two["item"]["kind"] == "failed"
    assert len(task_items(core, "open")) == 1


async def test_send_backs_by_the_check_and_the_judge_settle_the_task_once(
    make_core: Callable[..., Core], repo: Path
) -> None:
    done = "MET: the work is there\n" + PASS
    judge = ScriptedJudge(["add more\nVERDICT: REVISE", done, done])
    core = make_core(adapters={"mock": MockAdapter(), "judge-mock": judge})
    # Fails once and prints a line the mock acts on when it is sent back, then passes.
    fail_once = "echo '!write done.txt ok'; test -f done.txt"
    task_id = await run_task(
        core,
        repo,
        ["mock", "mock"],
        prompt="looking",
        check=plain(fail_once),
        judge={"harness": "judge-mock", "send_backs": 1},
    )
    await settle(core)
    assert len(settled_events(core, task_id)) == 1
    [item] = task_items(core)
    assert item.status == "open"
    assert item.title == "task settled: 2 of 2 attempts passed their check and their judge"
    # Each went back once to the check, then once to the judge (both judges were handed
    # the same diff, so both were answered the same).
    assert [row["send_backs"] for row in item.data["attempts"]] == [2, 2]
    assert [row["judge"] for row in item.data["attempts"]] == ["pass", "pass"]
    counts = {"total": 1, "met": 1, "not_met": 0, "unclear": 0}
    assert [row["requirements"] for row in item.data["attempts"]] == [counts, counts]


async def test_sending_one_attempt_back_settles_the_task_again(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    task_id = await run_task(core, repo, ["mock", "mock"])
    await settle(core)
    [first_item] = task_items(core, "open")
    first = core.state.tasks[task_id].attempts[0]["session_id"]
    [review] = [i for i in core.state.open_inbox() if i.session_id == first]
    core.sessions.resolve_inbox(review.id, "send_back", "!write more.txt x")
    assert not core.tasks.settled(core.state.tasks[task_id])
    await settle(core)
    assert core.state.inbox[first_item.id].decision == "superseded"
    assert core.state.inbox[first_item.id].resolved_by == "system"
    [second_item] = task_items(core, "open")
    assert second_item.id != first_item.id
    assert len(settled_events(core, task_id)) == 2
    assert second_item.data["attempts"][0]["send_backs"] == 1


@pytest.mark.parametrize("check", [None, plain("true")])
async def test_only_a_settled_task_has_an_item(
    make_core: Callable[..., Core], repo: Path, work: Path, check: dict[str, Any] | None
) -> None:
    """Rule 5, in the log: the task item opens after the last attempt's verdict. The last
    attempt passes through a moment where its run (or its check) has ended and its judge
    has not started yet; the task is not settled then."""
    gate = work / "go.txt"
    judge = ScriptedJudge([PASS, PASS])
    slow = Scripted("slow", [f"!waitfor {gate}\n!write slow.txt x\ndone"])
    core = make_core(adapters={"mock": MockAdapter(), "slow": slow, "judge-mock": judge})
    task_id = await run_task(
        core, repo, ["mock", "slow"], check=check, judge={"harness": "judge-mock"}
    )
    await until(lambda: any(i.kind == "review" for i in core.state.open_inbox()))
    await until(lambda: not core.tasks._scheduled)
    assert task_items(core) == []
    gate.write_text("")
    await settle(core)
    log = core.store.read(limit=10_000)
    [opened] = [e.seq for e in log if e.type == ev.INBOX_OPENED and e.task_id == task_id]
    slow_root = core.state.tasks[task_id].attempts[1]["session_id"]
    [verdict] = [e.seq for e in log if e.type == ev.JUDGE_VERDICT and e.session_id == slow_root]
    assert verdict < opened
    assert len(settled_events(core, task_id)) == 1


# ------------------------------------------------------- choosing, rules 3 and 7


async def test_accepting_one_attempt_passes_the_others_over(
    make_core: Callable[..., Core], repo: Path
) -> None:
    lazy = Scripted("lazy", ["!write other.txt b\ndone", "!write third.txt c\ndone"])
    core = make_core(adapters={"mock": MockAdapter(), "lazy": lazy})
    head = git(repo, "rev-parse", "HEAD").strip()
    branches = git(repo, "branch", "--list")
    task_id = await run_task(core, repo, ["mock", "lazy", "lazy"])
    await settle(core)
    [item] = task_items(core, "open")
    roots = [a["session_id"] for a in core.state.tasks[task_id].attempts]
    reviews = {i.session_id: i for i in core.state.open_inbox() if i.kind == "review"}

    shown = core.tasks.accept(task_id, 2)
    assert shown["status"] == "closed" and (shown["outcome"], shown["chosen"]) == ("accepted", 2)
    chosen = core.state.inbox[reviews[roots[1]].id]
    assert (chosen.decision, chosen.resolved_by) == ("approve", "user")
    assert roots[1] in core.state.accepted, "accepted exactly as elam accept would"
    for other in (roots[0], roots[2]):
        passed = core.state.inbox[reviews[other].id]
        assert (passed.decision, passed.resolved_by) == ("passed_over", "user")
        assert other not in core.state.accepted
    assert (core.state.inbox[item.id].decision, core.state.inbox[item.id].status) == (
        "approve",
        "resolved",
    )
    assert [r["state"] for r in shown["attempts"]] == ["passed over", "accepted", "passed over"]
    assert core.state.open_inbox() == []
    closed = [e for e in core.store.read(types=[ev.TASK_CLOSED]) if e.task_id == task_id]
    assert [e.data["attempt"] for e in closed] == [2]

    with pytest.raises(Conflict, match="already closed: attempt 2 was accepted"):
        core.tasks.accept(task_id, 1)
    with pytest.raises(Conflict, match="already closed"):
        core.tasks.cancel(task_id)
    # Rule 7: every workspace stays, with what the attempt wrote; nothing reached the repo.
    for root in roots:
        workspace = core.state.workspaces[core.state.sessions[root].workspace_id or ""]
        assert workspace.status == "active" and Path(workspace.path).is_dir()
    assert git(repo, "rev-parse", "HEAD").strip() == head
    assert git(repo, "status", "--porcelain") == ""
    after = git(repo, "branch", "--list")
    assert all(line in after for line in branches.splitlines())
    assert after.count("elam/task-") == 3
    assert not any(e.type == ev.WORKSPACE_REMOVED for e in core.store.read(limit=10_000))


async def test_only_an_attempt_waiting_for_review_can_be_chosen(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core(adapters={"mock": MockAdapter(), "broken": Scripted("broken", ["!fail no"])})
    task_id = await run_task(core, repo, ["mock", "broken"])
    await settle(core)
    with pytest.raises(Conflict, match="attempt 2 has no open review item to accept"):
        core.tasks.accept(task_id, 2)
    with pytest.raises(NotFound, match="has no attempt 3"):
        core.tasks.accept(task_id, 3)
    with pytest.raises(NotFound, match="no such task"):
        core.tasks.accept("tsk_nope", 1)
    assert core.state.tasks[task_id].status == "settled"
    core.tasks.accept(task_id, 1)
    failed = next(i for i in core.state.inbox.values() if i.kind == "failed")
    assert failed.decision == "passed_over"


async def test_an_attempt_the_person_accepted_directly_can_still_close_the_task(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    task_id = await run_task(core, repo, ["mock", "mock"])
    await settle(core)
    first, second = (a["session_id"] for a in core.state.tasks[task_id].attempts)
    review = next(i for i in core.state.open_inbox() if i.session_id == first)
    core.sessions.resolve_inbox(review.id, "approve")
    assert core.state.tasks[task_id].status == "settled", "a direct accept leaves the task open"
    assert len(task_items(core, "open")) == 1
    core.tasks.accept(task_id, 1)
    other = next(i for i in core.state.inbox.values() if i.session_id == second)
    assert other.decision == "passed_over"
    assert core.state.tasks[task_id].chosen == 1


async def test_choosing_while_an_attempt_works_is_refused(
    make_core: Callable[..., Core], repo: Path, work: Path
) -> None:
    gate = work / "go.txt"
    slow = Scripted("slow", [f"!waitfor {gate}\n!write s.txt x\ndone"])
    core = make_core(adapters={"mock": MockAdapter(), "slow": slow})
    task_id = await run_task(core, repo, ["mock", "slow"])
    await until(lambda: any(i.kind == "review" for i in core.state.open_inbox()))
    with pytest.raises(Conflict, match=r"attempt 2 of tsk_\w+ is still working"):
        core.tasks.accept(task_id, 1)
    gate.write_text("")
    await settle(core)
    core.tasks.accept(task_id, 1)


async def test_an_attempt_its_provider_stopped_waits_but_another_can_be_chosen(
    make_core: Callable[..., Core], repo: Path
) -> None:
    reset = datetime.now(UTC) + timedelta(hours=4)
    stamp = reset.isoformat(timespec="seconds").replace("+00:00", "Z")
    held = Scripted("held", [f"!providerfail limit {stamp}"])
    core = make_core(adapters={"mock": MockAdapter(), "held": held})
    task_id = await run_task(core, repo, ["mock", "held"])
    await settle(core)
    # Its retry is still to come, so the task has not settled, and no item asks you yet.
    assert not core.tasks.settled(core.state.tasks[task_id])
    assert task_items(core) == []
    _, two = rows(core, task_id)
    assert two["failure"]["class"] == "limit"

    # A person need not wait four hours for it: choosing the other passes it over.
    shown = core.tasks.accept(task_id, 1)
    assert (shown["outcome"], shown["chosen"]) == ("accepted", 1)
    failed = next(i for i in core.state.inbox.values() if i.kind == "failed")
    assert (failed.decision, failed.resolved_by) == ("passed_over", "user")
    assert core.sessions.retry_due(reset + timedelta(minutes=5)) == []


async def test_a_cancelled_tasks_stopped_attempt_is_never_retried(
    make_core: Callable[..., Core], repo: Path
) -> None:
    held = Scripted("held", ["!providerfail signed_out"])
    core = make_core(adapters={"mock": MockAdapter(), "held": held})
    task_id = await run_task(core, repo, ["mock", "held"])
    await settle(core)
    [failed] = [i for i in core.state.open_inbox() if i.kind == "failed"]
    assert failed.data["retry_when_back"] is True

    core.tasks.cancel(task_id)
    assert core.state.inbox[failed.id].decision == "passed_over"
    # A run on the same harness that works retries nothing a person dropped.
    core.sessions.start(harness="held", prompt="it works", cwd=repo)
    await settle(core)
    assert [s.reason for s in core.state.sessions.values() if s.harness == "held"] == [
        "start",
        "start",
    ]


async def test_cancelling_stops_the_attempts_and_their_checks(
    make_core: Callable[..., Core], repo: Path, work: Path
) -> None:
    gate = work / "never.txt"
    block = f"until [ -e {work / 'go.txt'} ]; do sleep 0.02; done"
    slow = Scripted("slow", [f"!waitfor {gate} 60\nnever"])
    core = make_core(adapters={"mock": MockAdapter(), "slow": slow})
    task_id = await run_task(core, repo, ["mock", "slow"], check=plain(block, timeout=60))
    await until(lambda: core.state.running_checks())  # the first attempt's check runs
    shown = core.tasks.cancel(task_id)
    await settle(core)
    assert (shown["status"], shown["outcome"], shown["chosen"]) == ("closed", "cancelled", None)
    first, second = (a["session_id"] for a in core.state.tasks[task_id].attempts)
    assert core.state.sessions[second].status == "cancelled"
    assert [e["result"] for e in core.state.checks[first]] == ["cancelled"]
    assert core.state.open_inbox() == []
    passed = [i for i in core.state.inbox.values() if i.decision == "passed_over"]
    assert [i.session_id for i in passed] == [first], "the review the stopped check opened"
    assert task_items(core) == [], "it never settled, so no task item opened"
    for attempt in core.state.tasks[task_id].attempts:
        assert core.state.workspaces[attempt["workspace_id"]].status == "active"


async def test_a_task_settles_after_a_restart_from_what_the_log_holds(
    make_core: Callable[..., Core], repo: Path, work: Path
) -> None:
    gate = work / "never.txt"
    core = make_core()
    task_id = await run_task(core, repo, ["mock", "mock"], prompt=f"!waitfor {gate} 60\nnever")
    # A task whose daemon stopped before it had started its attempts.
    core.store.append(
        ev.TASK_CREATED,
        task_id="tsk_halfway",
        data={
            "task_id": "tsk_halfway",
            "prompt": "x",
            "repo": str(repo),
            "commit": "0" * 40,
            "attempts": [{"harness": "mock", "model": None}] * 2,
        },
    )
    roots = [a["session_id"] for a in core.state.tasks[task_id].attempts]
    await until(lambda: all(core.state.sessions[r].status == "running" for r in roots))
    # The old daemon goes without a word: only the log is left.
    for run in list(core.sessions._runs.values()):
        run.stopped = True
        core.sessions._kill(run)
    await settle(core)
    core.close()
    assert task_items(core) == []

    again = make_core()
    [item] = [i for i in task_items(again, "open") if i.data["task_id"] == task_id]
    assert [row["state"] for row in item.data["attempts"]] == ["interrupted", "interrupted"]
    halfway = again.state.tasks["tsk_halfway"]
    assert [a["error"] for a in halfway.attempts] == [
        "the daemon stopped before this attempt started"
    ] * 2
    assert any(i.data["task_id"] == "tsk_halfway" for i in task_items(again, "open"))
    again.close()
    third = make_core()
    assert len(task_items(third)) == 2, "a second restart opens nothing new"
    assert len(third.store.read(types=[ev.TASK_ATTEMPT_STARTED])) == 4


# ------------------------------------------------------------ rule 6: the prompt


async def test_an_attempt_is_never_told_about_the_task_or_the_others(
    make_core: Callable[..., Core], repo: Path
) -> None:
    one, two = Scripted("one"), Scripted("two")
    core = make_core(adapters={"mock": MockAdapter(), "one": one, "two": two})
    prompt = "!write done.txt yes\nfix the parser"
    task_id = await run_task(
        core, repo, ["one", "two"], prompt=prompt, check=plain("test -f done.txt")
    )
    await settle(core)
    task = core.state.tasks[task_id]
    handed = [request.prompt for request in one.requests + two.requests]
    assert len(handed) == 2 and handed[0] == handed[1]
    assert handed[0].endswith(prompt), "the person's words, after the check's note"
    others = [a["workspace_id"] for a in task.attempts] + [a["session_id"] for a in task.attempts]
    # Exactly what a plain run with this check is handed: the check's note, then the
    # person's words. Nothing names the task, an attempt, or another attempt's places.
    setup = checking.check_setup(plain("test -f done.txt"))
    assert setup is not None and handed[0] == checking.task_note(setup, prompt)
    for text in [*handed, *(core.state.sessions[a["session_id"]].prompt for a in task.attempts)]:
        assert task_id not in text and "attempt" not in text.lower()
        assert not any(name in text for name in others)
    for attempt in task.attempts:
        assert core.state.sessions[attempt["session_id"]].prompt == prompt


# ------------------------------------------------------- rule 4 and rule 9: the log


def test_a_log_from_before_tasks_replays_and_passed_over_folds() -> None:
    lines = (FIXTURES / "log_milestone0.jsonl").read_text().splitlines()
    events = [Event(**json.loads(line)) for line in lines]
    state = State.replay(events)
    assert state.tasks == {}
    assert all(s.task_id is None and s.attempt is None for s in state.sessions.values())

    failed = next(i for i in state.inbox.values() if i.kind == "failed")
    events.append(
        Event(
            seq=len(events) + 1,
            type=ev.INBOX_RESOLVED,
            actor="user",
            session_id=failed.session_id,
            data={"item_id": failed.id, "decision": "passed_over", "note": None},
        )
    )
    again = State.replay(events)
    item = again.inbox[failed.id]
    assert (item.status, item.decision, item.resolved_by) == ("resolved", "passed_over", "user")
    assert failed.session_id not in again.accepted
    # Task events for a task the log never created fold to nothing.
    stray = Event(seq=99, type=ev.TASK_SETTLED, task_id="tsk_none", data={})
    again.apply(stray)
    assert again.tasks == {}


async def test_the_scorecard_counts_a_passed_over_attempt_as_not_accepted(
    make_core: Callable[..., Core], repo: Path
) -> None:
    core = make_core()
    task_id = await run_task(core, repo, ["mock", "mock"])
    await settle(core)
    core.tasks.accept(task_id, 1)
    card = scorecard.scorecard(core.state)
    [row] = card["folders"][0]["agents"]
    assert (row["conversations"], row["closed"], row["accepted"], row["sent_back"]) == (2, 2, 1, 0)


# ------------------------------------------------------- rule 8 and rule 7: source


def test_the_task_lives_in_its_own_module_and_deletes_nothing() -> None:
    source = Path(__file__).parent.parent / "src" / "elamness"
    text = (source / "tasks.py").read_text()
    # It runs no git command that changes anything, and removes nothing.
    for word in ("remove(", "git_run", "rmtree", "unlink", '"push"', '"merge"', '"reset"'):
        assert word not in text, word
    # The session runner knows only that a session may carry a task id and an attempt.
    sessions = (source / "sessions.py").read_text()
    assert "ev.TASK_" not in sessions and "from .tasks" not in sessions
    assert (sessions.count("task_id"), sessions.count("attempt")) == (8, 7)
    assert "self.tasks = TaskManager(" in (source / "core.py").read_text()


# --------------------------------------------------------- through the daemon


def test_a_task_from_the_terminal(
    start_daemon: Callable[..., Running], repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from test_cli import Elam

    lazy = Scripted("lazy", [LAZY])
    running = start_daemon(adapters={"mock": MockAdapter(), "lazy": lazy})
    elam = Elam(running, capsys)
    (repo / "README.md").write_text("edited\n")
    out = elam(
        "task", "run", "-C", str(repo), "--try", "mock", "--try", "lazy:small",
        "--check", "test -f done.txt", "--check-unsandboxed", "--check-send-backs", "0", WORK,
    )  # fmt: skip
    lines = out.splitlines()
    assert lines[0].startswith("task tsk_") and "2 attempts from commit " in lines[0]
    assert lines[1].startswith(f"note: {repo} has 1 uncommitted change; no attempt has them")
    assert any(line.startswith("attempt 1  mock  started as ses_") for line in lines)
    assert any(line.startswith("attempt 2  lazy/small  started as ses_") for line in lines)
    assert "attempt 1  ended: [review] check passed; 1 changed file to review" in out
    assert "attempt 2  ended: [review] check failed" in out
    assert "needs you: [task] task settled: 1 of 2 attempts passed their check" in out
    assert "#  AGENT" in out and "SEND-BACKS" in out
    task_id = lines[0].split()[1]
    assert f"elam task accept {task_id} N   (N is one of: 1, 2)" in out
    assert f"elam task cancel {task_id}" in out and "elam diff ses_" in out

    assert task_id in elam("task", "ls")
    shown = elam("task", "show", task_id[:9])
    assert "status:   settled" in shown and "check:" in shown
    assert "attempt 1: session ses_" in shown and "(branch elam/task-" in shown

    inbox = elam("inbox")
    assert "task" in inbox and task_id in inbox
    [item] = [i for i in elam.json("inbox") if i["kind"] == "task"]
    refused = elam("accept", item["id"], code=1)
    assert f"elam task accept {task_id} N" in refused

    review = next(
        i for i in elam.json("inbox") if i["kind"] == "review" and "check passed" in i["title"]
    )
    said = elam("accept", review["id"])
    assert f"note: this is attempt 1 of {task_id}; accepting its review does not close" in said
    assert f"to choose it: elam task accept {task_id} 1" in said

    accepted = elam("task", "accept", task_id, "1")
    assert f"{task_id}: attempt 1 (mock/mock-1) accepted" in accepted
    assert "passed over: attempt 2" in accepted
    assert "nothing was merged, committed or pushed; every workspace stays as it is:" in accepted
    assert "already closed" in elam("task", "accept", task_id, "2", code=1)
    assert "closed: attempt 1 accepted" in elam("task", "ls")


def test_task_api_errors_are_plain(start_daemon: Callable[..., Running], repo: Path) -> None:
    from helpers import call

    running = start_daemon()
    auth = {"Authorization": f"Bearer {running.core.token}", "Content-Type": "application/json"}

    def post(path: str, body: Any) -> tuple[int, Any]:
        return call(running.port, "POST", path, headers=auth, body=json.dumps(body).encode())

    one = {"harness": "mock"}
    for body, status, words in (
        ({"prompt": "x", "cwd": str(repo), "attempts": [one]}, 400, "at least 2 attempts"),
        ({"prompt": "x", "cwd": str(repo), "attempts": [one] * 4}, 400, "at most 3"),
        ({"prompt": "x", "cwd": str(repo), "attempts": [{"harness": "mock", "x": 1}] * 2}, 400,
         "attempts.0.x"),
        ({"prompt": "x", "attempts": [one] * 2}, 400, "cwd"),
        ({"prompt": "x", "cwd": "/", "attempts": [one] * 2}, 400, "choose a project directory"),
    ):  # fmt: skip
        got, answer = post("/v1/tasks", body)
        assert got == status and words in answer["error"]["message"], (body, answer)
    got, answer = post("/v1/tasks/tsk_nope/accept", {"attempt": 1})
    assert got == 404 and answer["error"]["code"] == "not_found"
    got, answer = post("/v1/tasks/tsk_nope/cancel", {})
    assert got == 404
    got, answer = call(running.port, "GET", "/v1/tasks/tsk_nope", headers=auth)
    assert got == 404
    got, answer = post("/v1/tasks/tsk_nope/accept", {"attempt": "one"})
    assert got == 400
    assert running.core.state.tasks == {}
    created = running.client.request(
        "POST", "/v1/tasks", body={"prompt": WORK, "cwd": str(repo), "attempts": [one] * 2}
    )["task"]
    assert created["status"] == "running" and len(created["attempts"]) == 2
    listed = running.client.request("GET", "/v1/tasks")["tasks"]
    assert [t["id"] for t in listed] == [created["id"]]


def test_agent_text_in_the_task_item_reaches_the_terminal_as_text(
    start_daemon: Callable[..., Running], repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from test_cli import Elam

    class Loud(MockAdapter):
        name = "loud"

        def launch(self, request: RunRequest) -> Launch:
            found = super().launch(request)
            return dataclasses.replace(found, argv=[*found.argv, "--model", "m\x1b[2J\u202ex"])

    running = start_daemon(adapters={"mock": MockAdapter(), "loud": Loud()})
    elam = Elam(running, capsys)
    out = elam("task", "run", "-C", str(repo), "--try", "mock", "--try", "loud", WORK)
    shown = elam("task", "show", out.splitlines()[0].split()[1])
    inbox = elam("inbox")
    for text in (out, shown, inbox):
        assert "\x1b" not in text and "\u202e" not in text
    assert "loud/m^[[2J<U+202E>x" in shown and "loud/m^[[2J<U+202E>x" in out
    [item] = [i for i in elam.json("inbox") if i["kind"] == "task"]
    assert item["data"]["attempts"][1]["model"] == "m\x1b[2J\u202ex", "kept exactly"


def test_render_task_cells_say_dash_for_nothing() -> None:
    row = {"number": 1, "harness": "mock", "model": None, "state": "working"}
    assert render.task_cells(row) == [
        "1",
        "mock",
        "working",
        "-",
        "-",
        "0",
        "-",
        "0",
        "-",
        "-",
        "-",
    ]
    row |= {"judge": "pass", "requirements": {"total": 5, "met": 4, "not_met": 0, "unclear": 1}}
    assert render.task_cells(row)[4] == "pass (4 of 5 met)"


def test_elam_log_has_a_line_for_each_task_event() -> None:
    def line(type_: str, **data: Any) -> str | None:
        return render.event_line({"type": type_, "task_id": "tsk_1", "data": data})

    created = line(ev.TASK_CREATED, commit="a" * 40, attempts=[{}, {}], dirty=True)
    assert created == "task tsk_1  2 attempts from aaaaaaaaaaaa (uncommitted changes are in none)"
    started = line(ev.TASK_ATTEMPT_STARTED, attempt=1, harness="mock", session_id="ses_1")
    assert started == "task tsk_1  attempt 1  mock  started as ses_1"
    failed = line(ev.TASK_ATTEMPT_STARTED, attempt=2, harness="mock", model="x", error="no")
    assert failed == "task tsk_1  attempt 2  mock/x  could not start: no"
    assert line(ev.TASK_SETTLED, item_id="inb_1") == "task tsk_1  settled (inb_1)"
    assert (
        line(ev.TASK_CLOSED, outcome="accepted", attempt=2)
        == "task tsk_1  closed: attempt 2 accepted"
    )
    assert line(ev.TASK_CLOSED, outcome="cancelled") == "task tsk_1  closed: cancelled"
