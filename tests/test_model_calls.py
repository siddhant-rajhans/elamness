"""How a session is connected, what each model call used, and its estimated cost.

`fixtures/claude_calls.jsonl` is real `claude -p --output-format stream-json --verbose
--include-partial-messages` output from Claude Code 2.1.319 (a Haiku run that reads one
file, on a subscription sign-in), scrubbed with tools/scrub_capture.py; the scrub empties
the streamed pieces of tool input. Every other stream here is written by hand: the
variants of that capture with lines removed, the `apiKeySource` values other than
"none", the subagent call, and the Codex status output. The API-key path has never been
seen for real on the machine that recorded the capture; the mock agent stands in for it.
No test here starts a real agent.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest
from helpers import FakeAgent, fixture

from elamness import events as ev
from elamness import pricing, sessions
from elamness.agents import claude_cli
from elamness.agents.base import Norm, RunRequest
from elamness.agents.claude_cli import ClaudeAdapter, ClaudeParser
from elamness.agents.codex_cli import CodexAdapter
from elamness.agents.mock import MockAdapter
from elamness.events import Event
from elamness.sessions import SessionManager
from elamness.state import State
from elamness.store import EventStore

CAPTURE_TOTAL = 0.0007847899999999999
HAIKU = "claude-haiku-5-5"


def parse(lines: list[str]) -> list[Norm]:
    parser = ClaudeParser()
    found: list[Norm] = []
    for line in lines:
        found += parser.feed(line)
    return found + parser.close(0, "")


def capture(*, without: tuple[str, ...] = ()) -> list[str]:
    """The recorded stream, less the `stream_event` lines of the given event types."""
    kept = []
    for line in fixture("claude_calls.jsonl").splitlines():
        event = json.loads(line)
        inner = event.get("event") or {}
        if event["type"] == "stream_event" and ("*" in without or inner["type"] in without):
            continue
        kept.append(line)
    return kept


def usage_of(found: list[Norm]) -> list[dict[str, Any]]:
    return [norm.data for norm in found if norm.kind == "usage"]


def manager_for(
    tmp_path: Path, work: Path, adapters: dict[str, Any]
) -> tuple[EventStore, State, SessionManager]:
    store = EventStore(":memory:")
    state = State()
    store.subscribe(state.apply)
    manager = SessionManager(
        store, state, adapters, allowed_roots=[work], objects=tmp_path / "objects", kill_after=0.3
    )
    return store, state, manager


async def run_one(manager: SessionManager, harness: str, prompt: str, cwd: Path) -> str:
    session_id = manager.start(harness=harness, prompt=prompt, cwd=cwd)
    await asyncio.wait_for(manager.wait(session_id), 30)
    return session_id


def kinds(store: EventStore, session_id: str) -> list[Event]:
    return store.read(session_id=session_id)


# ---------------------------------------------------- rule 1: how a run is billed


@pytest.mark.parametrize(
    ("line", "billing"),
    [
        ({"apiKeySource": "none"}, {"billing": "subscription", "billing_source": "none"}),
        (
            {"apiKeySource": "ANTHROPIC_API_KEY"},
            {"billing": "api_key", "billing_source": "ANTHROPIC_API_KEY"},
        ),
        ({}, {}),
        ({"apiKeySource": None}, {}),
        ({"apiKeySource": ""}, {}),
        ({"apiKeySource": 0}, {}),
        ({"apiKeySource": ["none"]}, {}),
    ],
)
def test_billing_is_read_only_from_the_first_line(
    line: dict[str, Any], billing: dict[str, str]
) -> None:
    [started] = parse([json.dumps({"type": "system", "subtype": "init", **line})])
    said = {key: started.data[key] for key in ("billing", "billing_source") if key in started.data}
    assert said == billing, "a missing or odd value is not known, never a subscription"


@pytest.mark.parametrize(
    ("status", "billing", "source"),
    [
        ({"stderr": "Logged in using ChatGPT\n"}, "subscription", "Logged in using ChatGPT"),
        (
            {"stdout": "Logged in using an API key - sk-proj-***ABCD\n"},
            "api_key",
            "Logged in using an API key",
        ),
        ({"stdout": "Logged in\n"}, None, None),
        ({"stdout": "Logged in using ChatGPT\n", "exit": 1}, None, None),
    ],
)
def test_codex_says_how_it_is_connected_through_its_status_commands(
    tmp_path: Path, status: dict[str, Any], billing: str | None, source: str | None
) -> None:
    fake = FakeAgent(tmp_path / "bin", "codex", [{"stdout": "codex-cli 9.9.9\n"}, status])
    facts = CodexAdapter(program=str(fake.path)).connection()
    assert facts.get("harness_version") == "9.9.9"
    assert (facts.get("billing"), facts.get("billing_source")) == (billing, source)
    assert [call["argv"] for call in fake.calls] == [["--version"], ["login", "status"]]
    assert CodexAdapter(program=str(tmp_path / "none" / "codex")).connection() == {}
    assert ClaudeAdapter().connection() == {} and MockAdapter().connection() == {}


class _Connected(MockAdapter):
    """The mock, with status commands that say something, fail, or take too long."""

    def __init__(self, facts: dict[str, Any] | None, delay: float = 0.0) -> None:
        self._facts = facts
        self._delay = delay

    def connection(self) -> dict[str, Any]:
        time.sleep(self._delay)
        if self._facts is None:
            raise RuntimeError("status command broke")
        return dict(self._facts)


@pytest.mark.anyio
async def test_the_stream_wins_and_a_status_command_never_holds_up_a_run(
    tmp_path: Path, work: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    facts = {"harness_version": "9.9.9", "billing": "api_key", "billing_source": "status"}
    adapters = {
        "said": _Connected(facts),
        "broke": _Connected(None),
        "slow": _Connected(facts, delay=3.0),
        "mock": MockAdapter(),
    }
    _, state, manager = manager_for(tmp_path, work, adapters)
    monkeypatch.setattr(sessions, "CONNECTION_WAIT_SECONDS", 0.5)

    from_status = state.sessions[await run_one(manager, "said", "hi", repo)]
    assert (from_status.billing, from_status.billing_source) == ("api_key", "status")
    assert from_status.harness_version == "9.9.9"

    stream_wins = state.sessions[await run_one(manager, "said", "!keysource none\nhi", repo)]
    assert (stream_wins.billing, stream_wins.billing_source) == ("subscription", "none")

    for harness in ("broke", "slow", "mock"):
        began = time.monotonic()
        session = state.sessions[await run_one(manager, harness, "hi", repo)]
        assert session.status == "finished"
        assert (session.billing, session.billing_source) == (None, None), harness
        assert time.monotonic() - began < 2.5, "a slow status command delays a run briefly"

    on_key = state.sessions[await run_one(manager, "mock", "!keysource ANTHROPIC_API_KEY", repo)]
    assert (on_key.billing, on_key.billing_source) == ("api_key", "ANTHROPIC_API_KEY")
    assert "billing" in on_key.to_dict() and "harness_version" in on_key.to_dict()


# ------------------------------------------- rule 2: one usage item per model call


def test_one_usage_item_per_call_and_nothing_else_changes() -> None:
    streamed = parse(capture())
    plain = parse(capture(without=("*",)))

    def others(found: list[Norm]) -> list[Norm]:
        return [norm for norm in found if norm.kind != "usage"]

    assert others(streamed) == others(plain), "stream_event lines change no other item"
    assert [norm.kind for norm in others(streamed)] == [
        "started",
        "tool_call",
        "limits",
        "tool_result",
        "message",
        "finished",
    ]

    first, second = usage_of(streamed)
    assert first == {
        "message_id": "msg_0001",
        "model": HAIKU,
        "input_tokens": 2,
        "output_tokens": 115,
        "cache_read_input_tokens": 1670,
        "cache_creation_input_tokens": 3119,
        "cache_creation_5m_input_tokens": 0,
        "cache_creation_1h_input_tokens": 3119,
        "speed": "standard",
        "service_tier": "standard",
        "final": True,
    }
    assert (second["message_id"], second["output_tokens"], second["final"]) == (
        "msg_0003",
        5,
        True,
    )
    # Without partial messages: still one per call, from the assistant lines, not final.
    assert [(u["message_id"], u["output_tokens"], u["final"]) for u in usage_of(plain)] == [
        ("msg_0001", 16, False),
        ("msg_0003", 5, False),
    ]


def test_repeated_lines_of_one_call_and_a_subagents_call() -> None:
    lines = capture()
    assistant = next(line for line in lines if json.loads(line)["type"] == "assistant")
    at = lines.index(assistant)
    lines[at:at] = [assistant, assistant]  # one assistant line per content block
    sub = {
        "type": "stream_event",
        "parent_tool_use_id": "toolu_0009",
        "event": {
            "type": "message_start",
            "message": {"id": "msg_0099", "model": HAIKU, "usage": {"input_tokens": 1}},
        },
    }
    delta = {
        "type": "stream_event",
        "parent_tool_use_id": "toolu_0009",
        "event": {"type": "message_delta", "usage": {"output_tokens": 7}},
    }
    lines[1:1] = [json.dumps(sub), json.dumps(delta)]
    calls = usage_of(parse(lines))
    assert [u["message_id"] for u in calls] == ["msg_0099", "msg_0001", "msg_0003"]
    assert calls[0]["parent_tool_use_id"] == "toolu_0009"
    assert (calls[0]["output_tokens"], calls[0]["final"]) == (7, True)
    assert "parent_tool_use_id" not in calls[1]


# --------------------------------- rule 3: a call whose final count was never seen


@pytest.mark.parametrize("without", [("message_delta",), ("message_delta", "message_stop")])
def test_a_call_without_its_final_count_is_not_final_and_not_priced(
    without: tuple[str, ...],
) -> None:
    calls = usage_of(parse(capture(without=without)))
    assert [(u["message_id"], u["output_tokens"], u["final"]) for u in calls] == [
        ("msg_0001", 16, False),
        ("msg_0003", 5, False),
    ]
    assert [pricing.estimate(u["model"], u) for u in calls] == [None, None]


# -------------------------- rules 3 and 4, through the runner with a stand-in claude


@pytest.mark.anyio
@pytest.mark.parametrize(
    "without", [(), ("message_delta",), ("message_delta", "message_stop"), ("*",)]
)
async def test_every_call_is_on_the_record_before_the_run_finishes(
    tmp_path: Path, work: Path, repo: Path, without: tuple[str, ...]
) -> None:
    stream = "\n".join(capture(without=without)) + "\n"
    fake = FakeAgent(tmp_path / "bin", "claude", [{"stdout": stream}])
    store, state, manager = manager_for(
        tmp_path, work, {"claude": ClaudeAdapter(program=str(fake.path))}
    )
    session_id = await run_one(manager, "claude", "read hello.txt", repo)

    events = kinds(store, session_id)
    calls = [event for event in events if event.type == ev.SESSION_USAGE]
    assert len(calls) == 2, "pending calls are given before the result, not dropped after it"
    last_call = max(event.seq for event in calls)
    [finished] = [event for event in events if event.type == ev.SESSION_FINISHED]
    assert last_call < finished.seq
    assert [event.data["call"] for event in calls] == [1, 2]
    assert all(event.actor == "agent" for event in calls)
    assert all(event.data["prices_as_of"] == pricing.PRICES_AS_OF for event in calls)

    session = state.sessions[session_id]
    assert (session.billing, session.billing_source, session.harness_version) == (
        "subscription",
        "none",
        "2.1.319",
    )
    assert finished.data["provider"] == "firstParty"
    assert finished.data["cost_usd"] == CAPTURE_TOTAL, "what the agent reported is kept as is"
    if without:  # the final counts were never seen
        assert [event.data["final"] for event in calls] == [False, False]
        assert [event.data["cost_usd"] for event in calls] == [None, None]
        assert [event.data["cost_basis"] for event in calls] == [None, None]
        assert finished.data["cost_estimate_usd"] is None
        assert (session.calls, session.calls_not_final, session.calls_unpriced) == (2, 2, 2)
        assert session.cost_estimate_usd is None
    else:
        assert [event.data["cost_basis"] for event in calls] == ["estimate", "estimate"]
        assert finished.data["cost_estimate_usd"] == pytest.approx(CAPTURE_TOTAL, abs=1e-12)
        assert (session.calls, session.calls_not_final, session.calls_unpriced) == (2, 0, 0)
        assert session.cost_estimate_usd == pytest.approx(CAPTURE_TOTAL, abs=1e-12)
        assert session.tokens == {
            "input": 4,
            "output": 120,
            "cache_read": 6459,
            "cache_write": 3299,
        }
        assert session.prices_as_of == pricing.PRICES_AS_OF


# ------------------------------------------------- rule 5: when an estimate exists


def _call(**changes: Any) -> dict[str, Any]:
    call = {
        "input_tokens": 2,
        "output_tokens": 115,
        "cache_read_input_tokens": 1670,
        "cache_creation_input_tokens": 3119,
        "cache_creation_5m_input_tokens": 0,
        "cache_creation_1h_input_tokens": 3119,
        "speed": "standard",
        "final": True,
    }
    call.update(changes)
    return call


def test_the_capture_and_the_recorded_totals_come_out_at_the_reported_cost() -> None:
    calls = usage_of(parse(capture()))
    estimates = [pricing.estimate(u["model"], u) for u in calls]
    assert estimates == [pytest.approx(0.0006982), pytest.approx(0.00008659)]
    assert pricing.total(estimates) == pytest.approx(CAPTURE_TOTAL, abs=1e-12)

    for name, expected in (("claude_ok.jsonl", 0.00160203), ("claude_denied.jsonl", 0.00242841)):
        result = json.loads(fixture(name).splitlines()[-1])
        usage = {**result["usage"], "final": True}  # with its own one-hour split
        assert pricing.estimate(HAIKU, usage) == pytest.approx(expected, abs=1e-12)
        assert result["total_cost_usd"] == pytest.approx(expected, abs=1e-12)


@pytest.mark.parametrize(
    ("model", "changes", "priced"),
    [
        (HAIKU, {}, True),
        ("claude-haiku-5-5[1m]", {}, True),
        ("claude-haiku-5-5-20261001", {}, True),
        ("claude-opus-4-6", {"cache_creation_5m_input_tokens": 3119}, False),  # split is wrong
        ("claude-opus-4-6", {"cache_creation_1h_input_tokens": 0}, False),
        ("claude-sonnet-4-6", {}, True),
        ("gpt-6-astra", {}, True),
        ("codex-auto-review", {}, False),
        ("claude-opus-5-6", {}, True),
        ("claude-sonnet-5-6", {}, True),
        (HAIKU, {"service_tier": "standard"}, True),
        (HAIKU, {"service_tier": "priority"}, False),
        (HAIKU, {"service_tier": "batch"}, False),
        (None, {}, False),
        ("claude-haiku-9", {}, False),
        (HAIKU, {"speed": "fast"}, False),
        (HAIKU, {"cache_creation_5m_input_tokens": None}, False),
        (HAIKU, {"cache_creation_1h_input_tokens": None}, False),
        (HAIKU, {"final": False}, False),
        (HAIKU, {"final": None}, False),
        (HAIKU, {"output_tokens": None}, False),
        (HAIKU, {"input_tokens": True}, False),
        (HAIKU, {"cache_read_input_tokens": -1}, False),
        (HAIKU, {"cache_read_input_tokens": 100_000 - 2 - 3119}, True),
        (HAIKU, {"cache_read_input_tokens": 100_000 - 2 - 3119 + 1}, False),
        ("claude-haiku-4-5", {"cache_read_input_tokens": 500_000}, True),
    ],
)
def test_an_estimate_exists_only_when_the_prices_are_known(
    model: str | None, changes: dict[str, Any], priced: bool
) -> None:
    value = pricing.estimate(model, _call(**changes))
    assert (value is not None) == priced
    assert value != 0, "not known is None, never zero"


def _openai(**counts: Any) -> dict[str, Any]:
    call = {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0}
    call.update(counts, final=True)
    return call


def test_openai_prices_a_long_prompt_whole_at_its_long_rates() -> None:
    # gpt-6.2-sol: $2 in, $10 out, $0.10 cached, $2.50 to write; past 272,000 tokens in
    # (cached and written ones too) all of it costs $4, $15, $0.20 and $5.
    at_the_line = _openai(input_tokens=200_000, cache_read_input_tokens=72_000, output_tokens=1000)
    assert pricing.estimate("gpt-6.2-sol", at_the_line) == pytest.approx(0.4 + 0.0072 + 0.01)
    past = _openai(input_tokens=200_000, cache_read_input_tokens=72_000, output_tokens=1000)
    past["cache_creation_input_tokens"] = 1
    assert pricing.estimate("gpt-6.2-sol", past) == pytest.approx(0.8 + 0.0144 + 0.015 + 0.000005)
    # One price at any length, and no charge to write: a written token is plain input.
    mini = _openai(input_tokens=500_000, cache_creation_input_tokens=1000)
    assert pricing.estimate("gpt-5.4-mini", mini) == pytest.approx(0.375 + 0.00075)
    # A model with no cached price cannot price a cached token.
    assert pricing.estimate("gpt-5.5-pro", _openai(input_tokens=10)) == pytest.approx(0.0003)
    assert pricing.estimate("gpt-5.5-pro", _openai(cache_read_input_tokens=10)) is None
    assert pricing.estimate("gpt-6.2-sol-2026-11-20", _openai(input_tokens=1)) is not None
    for tier in ("priority", "flex", "fast", "batch"):
        assert pricing.estimate("gpt-6.2-sol", _openai(input_tokens=1, service_tier=tier)) is None


def test_five_minute_and_one_hour_writes_and_cache_reads_are_priced_apart() -> None:
    call = _call(
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        cache_read_input_tokens=1_000_000,
        cache_creation_input_tokens=2_000_000,
        cache_creation_5m_input_tokens=1_000_000,
        cache_creation_1h_input_tokens=1_000_000,
    )
    # input 3 + output 15 + read 0.30 + 5m write 3.75 + 1h write 6.
    assert pricing.estimate("claude-sonnet-4-6", call) == pytest.approx(28.05)
    assert pricing.total([]) is None and pricing.total([0.1, None]) is None


@pytest.mark.anyio
async def test_a_call_with_no_estimate_is_counted_as_one_never_as_zero(
    tmp_path: Path, work: Path, repo: Path
) -> None:
    store, state, manager = manager_for(tmp_path, work, {"mock": MockAdapter()})
    priced = json.dumps({"model": HAIKU, "input_tokens": 10, "output_tokens": 2})
    unknown = json.dumps({"model": "codex-auto-review", "input_tokens": 10, "output_tokens": 2})
    prompt = f"!keysource ANTHROPIC_API_KEY\n!usage {priced}\n!usage {unknown}\n!usage {priced}"
    session_id = await run_one(manager, "mock", prompt, repo)

    calls = store.read(session_id=session_id, types=[ev.SESSION_USAGE])
    assert [event.data["call"] for event in calls] == [1, 2, 3]
    assert [event.data["cost_basis"] for event in calls] == ["estimate", None, "estimate"]
    assert calls[0].data["cost_usd"] == pytest.approx(0.000002)
    assert calls[1].data["cost_usd"] is None
    [finished] = store.read(session_id=session_id, types=[ev.SESSION_FINISHED])
    assert finished.data["cost_estimate_usd"] is None
    session = state.sessions[session_id]
    assert (session.calls, session.calls_unpriced, session.cost_estimate_usd) == (3, 1, None)
    assert session.tokens == {"input": 30, "output": 6}
    assert session.billing == "api_key"

    all_priced = f"!usage {priced}\n!usage {priced}"
    again = state.sessions[await run_one(manager, "mock", all_priced, repo)]
    assert again.cost_estimate_usd == pytest.approx(0.000004)
    assert (again.calls, again.calls_unpriced, again.billing) == (2, 0, None)


# ---------------------------------------------- rule 7: logs from before this piece


def test_an_older_log_replays_with_no_calls_and_no_estimate() -> None:
    lines = fixture("log_milestone0.jsonl").splitlines()
    state = State.replay([Event(**json.loads(line)) for line in lines])
    assert state.sessions
    for session in state.sessions.values():
        assert (session.calls, session.calls_not_final, session.calls_unpriced) == (0, 0, 0)
        assert (session.cost_estimate_usd, session.prices_as_of, session.tokens) == (
            None,
            None,
            {},
        )
        assert (session.billing, session.billing_source, session.provider) == (None, None, None)


@pytest.mark.anyio
async def test_a_session_without_usage_events_has_no_calls_and_no_estimate(
    tmp_path: Path, work: Path, repo: Path
) -> None:
    store, state, manager = manager_for(tmp_path, work, {"mock": MockAdapter()})
    session_id = await run_one(manager, "mock", "hello", repo)
    assert store.read(session_id=session_id, types=[ev.SESSION_USAGE]) == []
    [finished] = store.read(session_id=session_id, types=[ev.SESSION_FINISHED])
    assert finished.data["cost_estimate_usd"] is None
    session = state.sessions[session_id]
    assert (session.calls, session.cost_estimate_usd, session.billing) == (0, None, None)
    # An old started event that named only `api_key_source` says nothing about billing.
    store.append(
        ev.SESSION_STARTED,
        actor="agent",
        session_id=session_id,
        data={"model": "m", "api_key_source": "none"},
    )
    assert state.sessions[session_id].billing is None


# --------------------------------------------- rule 8: the launch, and the prompt


@pytest.mark.parametrize("read_only", [False, True])
def test_a_launch_has_these_flags_and_no_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read_only: bool
) -> None:
    monkeypatch.setattr(claude_cli, "managed_mcp", lambda: False)
    request = RunRequest(
        prompt="--dangerously-skip-permissions please",
        cwd=tmp_path,
        model="claude-haiku-5-5",
        allow_tools=("Read",),
        resume_id="00000000-0000-4000-8000-000000000001",
        read_only=read_only,
    )
    launch = ClaudeAdapter(program="/opt/claude").launch(request)
    flags = [word for word in launch.argv if word.startswith("-")]
    assert flags == [
        "-p",
        "--output-format",
        "--verbose",
        "--include-partial-messages",
        "--permission-mode",
        "--model",
        "--resume",
        # A run that only reads is handed fewer tools than it would have, never more.
        *(["--tools", "--strict-mcp-config"] if read_only else []),
        "--settings",
    ]
    assert launch.stdin_text == request.prompt
    assert all(request.prompt not in word for word in launch.argv)
