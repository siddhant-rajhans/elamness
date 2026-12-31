"""A budget for a folder: counted from when it is set, held at every start and in a run."""

from __future__ import annotations

import asyncio
import json
import math
import time
from pathlib import Path
from typing import Any

import pytest
from conftest import Running
from helpers import FAKE_COMMANDS
from test_cli import Elam
from test_codex_adapter import doctor
from test_model_calls import manager_for, run_one

from elamness import budgets, system
from elamness import events as ev
from elamness.agents.codex_cli import CodexAdapter
from elamness.agents.mock import MockAdapter
from elamness.cli import CliError
from elamness.errors import Conflict, ElamError, NotFound
from elamness.sessions import BUDGET_ITEM, SessionManager
from elamness.state import State
from elamness.store import EventStore

pytestmark = pytest.mark.anyio

ON_KEY = "!keysource ANTHROPIC_API_KEY"
ON_PLAN = "!keysource none"


def call(dollars: float, model: str = "claude-haiku-4-5") -> str:
    """A model call the mock reports, worth `dollars` at list prices ($1 per million in)."""
    tokens = round(dollars * 1_000_000)
    return "!usage " + json.dumps({"model": model, "input_tokens": tokens, "output_tokens": 0})


def prompt(*lines: str) -> str:
    return "\n".join(lines)


@pytest.fixture
def rig(tmp_path: Path, work: Path) -> tuple[EventStore, State, SessionManager]:
    return manager_for(tmp_path, work, {"mock": MockAdapter()})


async def test_calls_count_from_when_the_budget_is_set(rig: Any, repo: Path) -> None:
    store, state, manager = rig
    before = await run_one(manager, "mock", prompt(ON_KEY, call(3)), repo)
    budget = manager.set_budget(repo, 5)
    assert budget.folder == str(repo.resolve()) and budget.spent_usd == 0
    counted = await run_one(manager, "mock", prompt(ON_KEY, call(1), call(0.5)), repo)

    assert budget.spent_usd == pytest.approx(1.5)
    assert (budget.calls, budget.unpriced, budget.sessions) == (2, 0, [counted])
    assert before not in budget.sessions
    shown = budget.to_dict()
    assert shown["remaining_usd"] == pytest.approx(3.5) and shown["used_up"] is False
    assert budgets.spent_words(shown) == "$1.50 of $5.00 spent ($3.50 left)"


async def test_a_run_on_a_sign_in_is_not_counted(rig: Any, repo: Path) -> None:
    _store, _state, manager = rig
    budget = manager.set_budget(repo, 5)
    await run_one(manager, "mock", prompt(ON_PLAN, call(3)), repo)
    assert (budget.spent_usd, budget.calls) == (0, 0)
    # Billing the agent did not report is counted: it may be charged per call.
    unknown = await run_one(manager, "mock", call(2), repo)
    assert budget.spent_usd == pytest.approx(2) and budget.sessions == [unknown]


async def test_a_call_with_no_estimate_is_counted_apart(rig: Any, repo: Path) -> None:
    _store, _state, manager = rig
    budget = manager.set_budget(repo, 5)
    await run_one(
        manager, "mock", prompt(ON_KEY, call(1, model="codex-auto-review"), call(1)), repo
    )
    assert (budget.spent_usd, budget.calls, budget.unpriced) == (pytest.approx(1), 1, 1)
    words = budgets.spent_words(budget.to_dict())
    assert words.endswith("; 1 call with no estimate not counted")


async def test_no_run_starts_once_the_budget_is_used_up(rig: Any, repo: Path) -> None:
    _store, state, manager = rig
    manager.set_budget(repo / ".", 2)
    await run_one(manager, "mock", prompt(ON_KEY, call(2)), repo)
    with pytest.raises(Conflict, match="the budget for .* is used up") as refused:
        manager.start(harness="mock", prompt="more", cwd=repo)
    assert "$2.00 of $2.00 spent (used up)" in str(refused.value)
    assert "elam budget set USD -C" in str(refused.value)
    # A folder of its own is not held to another folder's budget.
    other = repo.parent / "other"
    other.mkdir()
    await run_one(manager, "mock", "hi", other)
    # Raising it lets runs start again; the count goes on from the first setting.
    raised = manager.set_budget(repo, 4)
    assert raised.spent_usd == pytest.approx(2) and len(state.budgets) == 1
    await run_one(manager, "mock", "hi", repo)


async def test_a_call_that_uses_it_up_stops_the_run_and_puts_it_to_you(
    rig: Any, repo: Path
) -> None:
    store, state, manager = rig
    budget = manager.set_budget(repo, 5)
    started = time.monotonic()
    work = prompt(ON_KEY, call(3), call(3), "!sleep 20", "!write after.txt too late", "done")
    session_id = await run_one(manager, "mock", work, repo)

    assert time.monotonic() - started < 15, "the run was not stopped at the call"
    assert state.sessions[session_id].status == "cancelled"
    assert state.sessions[session_id].cancelled_by == "budget"
    assert not (repo / "after.txt").exists()
    [stopped] = store.read(session_id=session_id, types=[ev.SESSION_CANCELLED])
    assert stopped.data == {"by": "budget", "budget_id": budget.id, "spent_usd": 6.0, "usd": 5.0}
    [item] = [i for i in state.inbox.values() if i.kind == BUDGET_ITEM]
    assert item.session_id == session_id and item.status == "open"
    assert "is used up: $6.00 of $5.00 spent (used up)" in item.detail
    assert item.data["can_continue"] is True and item.data["folder"] == budget.folder

    # Resuming waits until the budget allows it: the item stays open.
    with pytest.raises(Conflict, match="is used up"):
        manager.resolve_inbox(item.id, "approve")
    assert state.inbox[item.id].status == "open"
    with pytest.raises(ElamError, match="resumed with approve"):
        manager.resolve_inbox(item.id, "deny")
    manager.set_budget(repo, 20)
    outcome = manager.resolve_inbox(item.id, "approve")
    resumed = outcome["continued_session_id"]
    await asyncio.wait_for(manager.wait(resumed), 30)
    assert state.sessions[resumed].parent_id == session_id
    assert state.sessions[resumed].reason == ev.REASON_RESUMED


async def test_removing_it_ends_it_and_a_new_one_counts_afresh(rig: Any, repo: Path) -> None:
    _store, state, manager = rig
    first = manager.set_budget(repo, 1)
    await run_one(manager, "mock", prompt(ON_KEY, call(1)), repo)
    assert manager.list_budgets(repo) == [first]
    manager.remove_budget(first.id)
    assert manager.list_budgets() == [] and state.live_budget(first.folder) is None
    with pytest.raises(Conflict, match="already removed"):
        manager.remove_budget(first.id)
    with pytest.raises(NotFound):
        manager.remove_budget("bud_nope")
    await run_one(manager, "mock", prompt(ON_KEY, call(1)), repo)
    second = manager.set_budget(repo, 1)
    assert second.id != first.id and second.spent_usd == 0
    assert first.removed and first.spent_usd == pytest.approx(1)


async def test_a_run_in_a_subfolder_counts_towards_its_checkout(rig: Any, repo: Path) -> None:
    _store, _state, manager = rig
    inside = repo / "src"
    inside.mkdir()
    budget = manager.set_budget(inside, 5)
    assert budget.folder == str(repo.resolve())
    await run_one(manager, "mock", prompt(ON_KEY, call(1)), inside)
    assert budget.spent_usd == pytest.approx(1)


async def test_the_count_is_the_same_after_a_restart(rig: Any, repo: Path) -> None:
    store, state, manager = rig
    await run_one(manager, "mock", prompt(ON_KEY, call(1)), repo)
    budget = manager.set_budget(repo, 3)
    await run_one(manager, "mock", prompt(ON_KEY, call(1), call(1, model="nope")), repo)
    manager.set_budget(repo, 4)
    again = State.replay(store.read())
    assert again.budgets[budget.id].to_dict() == budget.to_dict()


@pytest.mark.parametrize(
    ("value", "why"),
    [
        (0, "more than \\$0"),
        (-1, "more than \\$0"),
        (math.nan, "more than \\$0"),
        (math.inf, "more than \\$0"),
        (True, "a number of US dollars"),
        ("5", "a number of US dollars"),
        (1e9, "at most \\$100,000.00"),
    ],
)
def test_an_amount_that_is_not_a_budget_is_refused(value: Any, why: str) -> None:
    with pytest.raises(ElamError, match=why):
        budgets.check_usd(value)


def test_amounts_read_as_a_person_writes_them() -> None:
    assert budgets.usd_words(5) == "$5.00"
    assert budgets.usd_words(1234.5) == "$1,234.50"
    assert budgets.usd_words(0.0031) == "$0.0031"
    assert budgets.usd_words(0) == "$0.00"


def test_budgets_through_the_api_and_elam(
    daemon: Running, repo: Path, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    elam = Elam(daemon, capsys)
    assert "no budgets" in elam("budget", "ls")
    out = elam("budget", "set", "-C", str(repo), "5")
    assert f"budget for {repo.resolve()}: $0.00 of $5.00 spent ($5.00 left)" in out
    [shown] = elam.json("budget", "ls", "-C", str(repo))
    assert shown["usd"] == 5 and shown["used_up"] is False
    assert elam.json("budget", "ls", "-C", str(work)) == []
    assert "$5.00" in elam("budget", "ls")
    with pytest.raises(CliError, match="more than \\$0"):
        daemon.client.request("POST", "/v1/budgets", body={"folder": str(repo), "usd": 0})
    with pytest.raises(CliError, match="outside the allowed roots"):
        daemon.client.request(
            "POST", "/v1/budgets", body={"folder": str(repo.parent.parent), "usd": 1}
        )
    out = elam("budget", "rm", "-C", str(repo))
    assert "removed; runs in" in out
    assert elam.json("budget", "ls") == []
    assert "no budget is set" in elam("budget", "rm", "-C", str(repo), code=1)


def test_the_inbox_says_what_a_budget_or_quiet_item_takes() -> None:
    from elamness.cli import _next_steps

    budget = {"id": "inb_1", "kind": "budget", "data": {"folder": "/work/repo"}}
    assert _next_steps(budget) == [
        "elam budget set USD -C /work/repo   (raise it first)",
        "elam approve inb_1   (resumes the run; or dismiss to leave it stopped)",
    ]
    quiet = {"id": "inb_2", "kind": "quiet", "data": {}}
    assert _next_steps(quiet) == ["elam deny inb_2   (stops the run; or dismiss to keep waiting)"]


async def test_a_judge_stopped_at_the_budget_leaves_the_work_to_you(work: Path, repo: Path) -> None:
    from test_judge import judged, judges, run_judged, workers
    from test_sessions import Rig

    rig = Rig(work)
    budget = rig.manager.set_budget(repo, 1)
    judged(rig, [prompt(ON_KEY, call(2), "!sleep 20", "!say VERDICT: PASS")])
    await run_judged(rig, repo, prompt=prompt(ON_PLAN, "!write a.txt done", "done"))

    [worker] = workers(rig)
    [judge] = judges(rig)
    assert worker.billing == "subscription" and budget.sessions == [judge.id]
    assert judge.status == "cancelled"
    [verdict] = rig.store.read(session_id=worker.id, types=[ev.JUDGE_VERDICT])
    assert verdict.data["verdict"] == ev.VERDICT_NONE
    assert "the judge was stopped: the budget for" in verdict.data["why"]
    open_items = [i for i in rig.state.inbox.values() if i.status == "open"]
    assert [(i.kind, i.session_id) for i in open_items] == [("review", worker.id)]


# A stand-in for `codex` on an API key: it answers the status commands, and for a run it
# prints the stream and writes the session log the way Codex 0.171.0 does, with one call of
# half a million tokens in and one by its reviewer, which has no list price. Past 272,000
# tokens in, gpt-6.2-sol costs its long-prompt price, $4 a million: $2.
_CODEX_ON_A_KEY = """#!{python}
import json, os, sys
from datetime import datetime, timezone
from pathlib import Path

args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli 0.171.0")
    sys.exit(0)
if args[:2] == ["login", "status"]:
    print("Logged in using an API key")
    sys.exit(0)
if "doctor" in args:
    print({doctor!r})
    sys.exit(0)
sys.stdin.read()
thread = "00000000-0000-4000-8000-0000000000aa"


def stamp():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def say(event):
    print(json.dumps(event), flush=True)


say({{"type": "thread.started", "thread_id": thread}})
folder = Path(os.environ["CODEX_HOME"]) / "sessions" / "2026" / "12" / "23"
folder.mkdir(parents=True, exist_ok=True)
counts = {{"input_tokens": 500000, "cached_input_tokens": 0, "output_tokens": 0}}
review = {{"type": "raw_response_completed", "response_id": "g1",
          "guardian": {{"model": "codex-auto-review"}}, "token_usage": counts}}
settings = {{"type": "thread_settings_applied", "thread_settings": {{"service_tier": "default"}}}}
lines = [
    {{"timestamp": stamp(), "type": "session_meta", "payload": {{"id": thread}}}},
    {{"timestamp": stamp(), "type": "event_msg", "payload": settings}},
    {{"timestamp": stamp(), "type": "token_usage_record",
     "payload": {{"response_id": "r1", "model": "gpt-6.2-sol", "usage": counts}}}},
    {{"timestamp": stamp(), "type": "event_msg", "payload": review}},
]
log = folder / ("rollout-2026-12-23T15-00-00-" + thread + ".jsonl")
log.write_text("".join(json.dumps(line) + "\\n" for line in lines))
say({{"type": "item.completed", "item": {{"id": "m", "type": "agent_message", "text": "done"}}}})
say({{"type": "turn.completed", "usage": counts}})
"""


async def test_a_codex_run_on_an_api_key_counts_each_call(
    tmp_path: Path, work: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    program = tmp_path / "bin" / "codex"
    program.parent.mkdir()
    program.write_text(_CODEX_ON_A_KEY.format(python=sys.executable, doctor=doctor()))
    program.chmod(0o755)
    if system.WINDOWS:  # a script is no program there; conftest.py reads this
        FAKE_COMMANDS[str(program)] = [sys.executable, str(program)]
    _store, state, manager = manager_for(
        tmp_path, work, {"codex": CodexAdapter(program=str(program))}
    )
    budget = manager.set_budget(repo, 5)

    session_id = await run_one(manager, "codex", "tidy the readme", repo)
    session = state.sessions[session_id]
    assert (session.status, session.billing) == ("finished", "api_key")
    assert (session.calls, session.calls_unpriced) == (2, 1)
    assert (budget.spent_usd, budget.calls, budget.unpriced) == (pytest.approx(2), 1, 1)
    words = budgets.spent_words(budget.to_dict())
    assert words == "$2.00 of $5.00 spent ($3.00 left); 1 call with no estimate not counted"
