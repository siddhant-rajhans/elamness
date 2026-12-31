"""Provider failures: read from the agents' typed fields, held in their conversation,
retried, and never counted as the agent's own failure."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from test_sessions import Rig, until

from elamness import events as ev
from elamness import failures, render
from elamness.agents.base import Launch, Norm, RunRequest
from elamness.agents.claude_cli import ClaudeParser
from elamness.agents.codex_cli import CodexParser, read_failure
from elamness.agents.mock import MockAdapter
from elamness.errors import ElamError
from elamness.sessions import MAX_RETRIES_IN_A_ROW, OUT_OF_DATE, SessionManager
from elamness.state import State

pytestmark = pytest.mark.anyio

FIXTURES = Path(__file__).parent / "fixtures"
# The thread of the recorded Codex run with no sign-in (tests/fixtures/codex_unauthorized*).
CODEX_THREAD = "01a27df0-1516-7f82-87ad-db480df7c1ca"
RESET = "2026-12-16T21:00:00Z"
BEFORE = datetime(2026, 12, 16, 20, 59, tzinfo=UTC)
AFTER = datetime(2026, 12, 16, 21, 2, tzinfo=UTC)


def _finished(norms: list[Norm]) -> dict[str, Any]:
    [found] = [norm.data for norm in norms if norm.kind == "finished"]
    return found


def _claude(lines: list[dict[str, Any]]) -> dict[str, Any]:
    parser = ClaudeParser()
    norms: list[Norm] = []
    for line in lines:
        norms += parser.feed(json.dumps(line))
    return _finished(norms + parser.close(1, ""))


# ------------------------------------------------------------------ Claude


def test_claude_with_no_sign_in_is_not_signed_in() -> None:
    """Recorded from Claude Code 2.1.311 with an empty config folder: a typed
    `authentication_failed` with no HTTP status, because no request went out."""
    lines = (FIXTURES / "claude_no_login.jsonl").read_text().splitlines()
    finished = _claude([json.loads(line) for line in lines])
    assert finished["ok"] is False
    assert finished["error"] == "Not logged in · Please run /login"
    assert finished["failure"] == {
        "class": failures.NO_LOGIN,
        "code": "authentication_failed",
        "status": None,
        "resets_at": None,
    }


def _result(**fields: Any) -> dict[str, Any]:
    return {"type": "result", "subtype": "success", "is_error": True, **fields}


@pytest.mark.parametrize(
    ("error", "result", "expected"),
    [
        ("authentication_failed", {"api_error_status": 401}, failures.SIGNED_OUT),
        ("billing_error", {"api_error_status": 400}, failures.NO_CREDITS),
        ("oauth_org_not_allowed", {"api_error_status": 403}, failures.REFUSED),
        # A 403 is also a firewall's page, which no sign-in changes.
        ("authentication_failed", {"api_error_status": 403}, failures.UNAVAILABLE),
        ("server_error", {"api_error_status": 529}, failures.UNAVAILABLE),
        # The client types a passing capacity 429 as rate_limit too: no rejected reading.
        ("rate_limit", {"api_error_status": 429}, failures.UNAVAILABLE),
        ("invalid_request", {"terminal_reason": "prompt_too_long"}, failures.CONTEXT_FULL),
        ("invalid_request", {"api_error_status": 400}, None),
        # No API error behind it: the run's own failure, or an interrupt's cut.
        (None, {"terminal_reason": "aborted_streaming"}, None),
        (None, {"subtype": "error_during_execution", "is_error": True}, None),
        # Its own bound stopped the loop, whatever it met on the way.
        ("rate_limit", {"subtype": "error_max_turns", "api_error_status": 429}, None),
        (None, {"is_error": False}, None),
    ],
)
def test_claude_typed_failures(
    error: str | None, result: dict[str, Any], expected: str | None
) -> None:
    lines: list[dict[str, Any]] = [{"type": "system", "subtype": "init", "session_id": "s1"}]
    if error:
        lines.append(
            {
                "type": "assistant",
                "parent_tool_use_id": None,
                "error": error,
                "message": {"id": "m1", "content": [{"type": "text", "text": "API Error"}]},
            }
        )
    finished = _claude([*lines, _result(**result)])
    assert (finished.get("failure") or {}).get("class") == expected


def test_a_rejected_reading_is_a_used_up_allowance_until_its_reset() -> None:
    reading = {
        "type": "rate_limit_event",
        "rate_limit_info": {
            "status": "rejected",
            "resetsAt": 1797454800,
            "rateLimitType": "five_hour",
            "overageStatus": "rejected",
        },
    }
    error = {
        "type": "assistant",
        "parent_tool_use_id": None,
        "error": "rate_limit",
        "message": {"id": "m1", "content": [{"type": "text", "text": "limit"}]},
    }
    finished = _claude([reading, error, _result(api_error_status=429)])
    assert finished["failure"] == {
        "class": failures.LIMIT,
        "code": "rate_limit",
        "status": 429,
        "resets_at": RESET,
    }
    # On extra usage the account goes on past its plan: the 429 is a passing one.
    reading["rate_limit_info"]["overageStatus"] = "allowed"
    passing = _claude([reading, error, _result(api_error_status=429)])
    assert passing["failure"]["class"] == failures.UNAVAILABLE


def test_a_subagents_error_is_not_why_the_run_stopped() -> None:
    sub = {
        "type": "assistant",
        "parent_tool_use_id": "toolu_1",
        "error": "rate_limit",
        "message": {"id": "m2", "content": [{"type": "text", "text": "API Error"}]},
    }
    finished = _claude([sub, _result(subtype="error_during_execution")])
    assert finished["ok"] is False
    assert "failure" not in finished


def test_the_signals_of_one_run_do_not_reach_the_next_result() -> None:
    parser = ClaudeParser()
    error = {
        "type": "assistant",
        "parent_tool_use_id": None,
        "error": "billing_error",
        "message": {"id": "m1", "content": []},
    }
    first = parser.feed(json.dumps(error)) + parser.feed(json.dumps(_result()))
    assert _finished(first)["failure"]["class"] == failures.NO_CREDITS
    later = parser.feed(json.dumps(_result(subtype="error_during_execution")))
    assert "failure" not in _finished(later)


# ------------------------------------------------------------------- Codex


def _codex_home(tmp_path: Path, rollout: str | Path | None) -> Path:
    home = tmp_path / "codex-home"
    folder = home / "sessions" / "2026" / "12" / "16"
    folder.mkdir(parents=True)
    if rollout is not None:
        target = folder / f"rollout-2026-12-16T03-20-15-{CODEX_THREAD}.jsonl"
        if isinstance(rollout, Path):
            shutil.copy(rollout, target)
        else:
            target.write_text(rollout)
    return home


def _codex(home: Path) -> tuple[list[Norm], list[Norm]]:
    parser = CodexParser(home)
    seen: list[Norm] = []
    for line in (FIXTURES / "codex_unauthorized.jsonl").read_text().splitlines():
        seen += parser.feed(line)
    return seen, parser.close(1, "")


def test_codex_with_no_sign_in_is_signed_out(tmp_path: Path) -> None:
    """Recorded from Codex 0.171.0 with an empty CODEX_HOME: its stream gives only words,
    and its session log gives the typed code with the HTTP status."""
    home = _codex_home(tmp_path, FIXTURES / "codex_unauthorized_rollout.jsonl")
    seen, closed = _codex(home)
    assert not [norm for norm in seen if norm.kind == "finished"]  # it waits for the exit
    finished = _finished(closed)
    assert finished["ok"] is False
    assert finished["error"].startswith("unexpected status 401 Unauthorized")
    assert finished["failure"] == {
        "class": failures.SIGNED_OUT,
        "code": "http_connection_failed",
        "status": 401,
        "resets_at": None,
    }


def test_codex_with_no_session_log_is_an_ordinary_failure(tmp_path: Path) -> None:
    _seen, closed = _codex(_codex_home(tmp_path, None))
    finished = _finished(closed)
    assert finished["ok"] is False
    assert "failure" not in finished


def _entry(payload: dict[str, Any]) -> str:
    return json.dumps({"type": "event_msg", "payload": payload}) + "\n"


def test_only_the_codex_threads_last_turn_says_why(tmp_path: Path) -> None:
    limit = {"type": "task_complete", "error": {"codex_error_info": "usage_limit_exceeded"}}
    earlier = _entry({"type": "task_started"}) + _entry(limit)
    home = _codex_home(tmp_path, earlier + _entry({"type": "task_started"}))
    assert read_failure(home, CODEX_THREAD) is None  # the last turn never closed
    assert read_failure(home, "../../etc") is None


def test_a_used_up_codex_allowance_resets_with_its_full_windows(tmp_path: Path) -> None:
    reading = {
        "type": "token_count",
        "rate_limits": {
            "primary": {"used_percent": 100.0, "window_minutes": 300, "resets_at": 1797454800},
            "secondary": {"used_percent": 41.0, "window_minutes": 10080, "resets_at": 1797900000},
        },
    }
    limit = {"type": "task_complete", "error": {"codex_error_info": "usage_limit_exceeded"}}
    log = _entry({"type": "task_started"}) + _entry(reading) + _entry(limit)
    found = read_failure(_codex_home(tmp_path, log), CODEX_THREAD)
    assert found == {
        "class": failures.LIMIT,
        "code": "usage_limit_exceeded",
        "status": None,
        "resets_at": RESET,
    }


@pytest.mark.parametrize(
    ("info", "expected"),
    [
        ("usage_limit_exceeded", failures.LIMIT),
        ("server_overloaded", failures.UNAVAILABLE),
        ("context_window_exceeded", failures.CONTEXT_FULL),
        ("model_not_found", failures.NO_MODEL),
        ("unauthorized", failures.SIGNED_OUT),
        ({"response_stream_disconnected": {"http_status_code": 502}}, failures.UNAVAILABLE),
        ({"http_connection_failed": {"http_status_code": None}}, failures.UNAVAILABLE),
        ({"http_connection_failed": {"http_status_code": 400}}, None),
        ("sandbox_error", None),
        ({"two": {}, "codes": {}}, None),
        (None, None),
    ],
)
def test_codex_codes(info: Any, expected: str | None) -> None:
    found = failures.codex_failure(info)
    assert (found or {}).get("class") == expected


# ------------------------------------------------------------------ runner


class StubbornAdapter(MockAdapter):
    """A mock agent whose resumed runs meet the same provider failure again."""

    def __init__(self, again: str) -> None:
        self.again = again

    def launch(self, request: RunRequest) -> Launch:
        launch = super().launch(request)
        if request.resume_id:
            return dataclasses.replace(launch, stdin_text=f"{request.prompt}\n{self.again}")
        return launch


async def _settle(rig: Rig, session_id: str | None) -> None:
    assert session_id
    await asyncio.wait_for(rig.manager.wait(session_id), 30)


def _held(rig: Rig) -> list[Any]:
    return [item for item in rig.state.open_inbox() if item.kind == "failed"]


async def test_a_run_its_provider_stopped_waits_with_what_to_do(work: Path, repo: Path) -> None:
    rig = Rig(work)
    first = await rig.run(repo, "starting\n!providerfail signed_out")

    session = rig.state.sessions[first]
    assert session.status == "failed"
    assert session.failure["class"] == failures.SIGNED_OUT
    [finished] = rig.store.read(session_id=first, types=[ev.SESSION_FINISHED])
    assert finished.data["failure"]["class"] == failures.SIGNED_OUT
    [item] = _held(rig)
    assert item.title == "mock stopped: signed out"
    assert item.detail.splitlines()[0] == "Sign in again (sign in to mock again), then retry."
    assert item.data["retry"] is True
    assert item.data["retry_at"] is None  # a sign-in has no reset to wait for
    assert item.data["retry_when_back"] is True
    assert item.data["todo"] == "Sign in again (sign in to mock again), then retry."
    assert item.data["said"] == "stopped: signed_out"
    [opened] = rig.store.read(session_id=first, types=[ev.INBOX_OPENED])
    words = render.event_line(opened.model_dump()) or ""
    assert f"retry now: elam approve {item.id}" in words
    assert "retries by itself once a run on mock works again" in words


async def test_retrying_carries_on_the_same_conversation(work: Path, repo: Path) -> None:
    rig = Rig(work)
    first = await rig.run(repo, "starting\n!providerfail no_credits")
    [item] = _held(rig)

    retried = rig.manager.resolve_inbox(item.id, "approve")["continued_session_id"]
    await _settle(rig, retried)

    parent, child = rig.state.sessions[first], rig.state.sessions[retried]
    assert (child.parent_id, child.root_id) == (first, parent.root_id)
    assert child.reason == ev.REASON_RETRIED
    assert child.harness_session_id == parent.harness_session_id
    assert "out of credits" in child.prompt
    assert child.status == "finished"
    closed = rig.state.inbox[item.id]
    assert (closed.decision, closed.resolved_by) == ("approve", "user")


async def test_a_used_up_allowance_is_retried_a_minute_after_its_reset(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    first = await rig.run(repo, f"!providerfail limit {RESET}")
    [item] = _held(rig)
    assert item.data["retry_at"] == "2026-12-16T21:01:00Z"
    assert item.data["retry_when_back"] is False  # see the test after the next one

    assert rig.manager.retry_due(BEFORE) == []
    [retried] = rig.manager.retry_due(AFTER)
    await _settle(rig, retried)
    assert rig.manager.retry_due(AFTER) == []  # it starts once

    closed = rig.state.inbox[item.id]
    assert (closed.decision, closed.resolved_by) == ("approve", "system")
    assert closed.continued_session_id == retried
    assert rig.state.sessions[retried].parent_id == first
    assert rig.state.sessions[retried].status == "finished"


async def test_a_retry_waits_out_a_restart(work: Path, repo: Path) -> None:
    rig = Rig(work)
    await rig.run(repo, f"!providerfail limit {RESET}")

    # The daemon starts again over the same log: the time to retry is in the log.
    state = State()
    for event in rig.store.read():
        state.apply(event)
    rig.store.subscribe(state.apply)
    again = SessionManager(
        rig.store,
        state,
        {"mock": MockAdapter()},
        allowed_roots=[work],
        kill_after=0.3,
        objects=work.parent / "objects",
    )
    [retried] = again.retry_due(AFTER)
    await asyncio.wait_for(again.wait(retried), 30)
    assert state.sessions[retried].reason == ev.REASON_RETRIED


async def test_retries_stop_after_three_in_a_row(work: Path, repo: Path) -> None:
    rig = Rig(work)
    rig.manager = SessionManager(
        rig.store,
        rig.state,
        {"mock": StubbornAdapter(f"!providerfail limit {RESET}")},
        allowed_roots=[work],
        kill_after=0.3,
        objects=work.parent / "objects",
    )
    await rig.run(repo, f"!providerfail limit {RESET}")
    for _ in range(MAX_RETRIES_IN_A_ROW):
        [retried] = rig.manager.retry_due(AFTER)
        await _settle(rig, retried)

    [item] = _held(rig)
    assert item.data["retry"] is True
    assert (item.data["retry_at"], item.data["retry_when_back"]) == (None, False)
    assert f"{MAX_RETRIES_IN_A_ROW} times in a row" in item.detail
    assert rig.manager.retry_due(AFTER) == []


async def test_a_run_that_works_retries_the_held_runs_on_its_harness(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    held = await rig.run(repo, "!providerfail unavailable")
    [item] = _held(rig)

    await rig.run(repo, "it works again")
    await until(lambda: rig.state.inbox[item.id].status == "resolved")
    retried = rig.state.inbox[item.id].continued_session_id
    await _settle(rig, retried)
    assert rig.state.sessions[retried].parent_id == held
    assert rig.state.inbox[item.id].resolved_by == "system"


async def test_a_run_that_works_leaves_a_used_up_allowance_to_its_reset(
    work: Path, repo: Path
) -> None:
    # The run that works may draw on another model's allowance: an early retry would only
    # stop again, so a known reset is waited for.
    rig = Rig(work)
    await rig.run(repo, f"!providerfail limit {RESET}")
    [item] = _held(rig)
    assert item.detail.splitlines()[1] == "Elamness retries it by itself a minute after the reset."

    await rig.run(repo, "it works")
    assert rig.state.inbox[item.id].status == "open"
    [retried] = rig.manager.retry_due(AFTER)
    await _settle(rig, retried)


async def test_a_provider_that_did_not_answer_is_tried_again_later_each_time(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    rig.manager = SessionManager(
        rig.store,
        rig.state,
        {"mock": StubbornAdapter("!providerfail unavailable")},
        allowed_roots=[work],
        kill_after=0.3,
        objects=work.parent / "objects",
    )
    before = datetime.now(UTC).replace(microsecond=0)  # the item keeps whole seconds
    await rig.run(repo, "!providerfail unavailable")
    for minutes in (5, 15, 45):
        [item] = _held(rig)
        due = datetime.fromisoformat(item.data["retry_at"].replace("Z", "+00:00"))
        assert timedelta(minutes=minutes) <= due - before < timedelta(minutes=minutes, seconds=30)
        assert item.data["retry_when_back"] is True
        assert item.detail.splitlines()[1] == (
            f"Elamness retries it by itself in {minutes} minutes, "
            "or once a run on mock works again."
        )
        assert rig.manager.retry_due(due - timedelta(seconds=1)) == []
        before = datetime.now(UTC).replace(microsecond=0)
        [retried] = rig.manager.retry_due(due)
        await _settle(rig, retried)

    [item] = _held(rig)
    assert (item.data["retry_at"], item.data["retry_when_back"]) == (None, False)
    assert f"{MAX_RETRIES_IN_A_ROW} times in a row" in item.detail


async def test_an_item_with_a_later_run_is_closed_not_retried(work: Path, repo: Path) -> None:
    rig = Rig(work)
    first = await rig.run(repo, f"!providerfail limit {RESET}")
    [item] = _held(rig)
    follow_up = rig.manager.continue_session(first, "carry on yourself")
    await _settle(rig, follow_up)

    assert rig.manager.retry_due(AFTER) == []
    closed = rig.state.inbox[item.id]
    assert (closed.decision, closed.note, closed.resolved_by) == ("dismiss", OUT_OF_DATE, "system")
    with pytest.raises(ElamError, match="out of date|already resolved"):
        rig.manager.resolve_inbox(item.id, "approve")


async def test_an_ordinary_failure_stays_the_agents(work: Path, repo: Path) -> None:
    rig = Rig(work)
    session_id = await rig.run(repo, "!fail the build is broken")
    [item] = _held(rig)
    assert (item.title, item.data) == ("mock session failed", {})
    assert rig.state.sessions[session_id].failure is None
    assert rig.manager.resolve_inbox(item.id, "approve")["continued_session_id"] is None


async def test_a_full_context_is_named_and_stays_the_agents(work: Path, repo: Path) -> None:
    rig = Rig(work)
    await rig.run(repo, "!providerfail context_full")
    [item] = _held(rig)
    assert item.title == "mock session failed: context full"
    assert item.data["retry"] is False
    assert item.data["said"] == "stopped: context_full"
    # Approving records the decision and starts nothing: a full context is the run's own.
    assert rig.manager.resolve_inbox(item.id, "approve")["continued_session_id"] is None


async def test_what_a_held_run_said_is_cut_like_its_detail(work: Path, repo: Path) -> None:
    rig = Rig(work)
    first = await rig.run(repo, "!providerfail signed_out")
    [item] = _held(rig)
    rig.manager.resolve_inbox(item.id, "dismiss")
    # A provider's error can be as long as an agent's whole answer.
    rig.manager._open_failed(first, "mock", failures.failure(failures.SIGNED_OUT), "x" * 5000)
    [item] = _held(rig)
    assert item.data["said"] == "x" * 2000 + "... [3000 more characters]"
    assert item.detail.endswith(" more characters]")


def test_a_failure_from_a_log_is_checked() -> None:
    assert failures.failure_of({"class": "made_up"}) is None
    assert failures.failure_of({"class": "limit", "status": "429", "resets_at": 5}) == {
        "class": "limit",
        "code": None,
        "status": None,
        "resets_at": None,
    }
    assert render._finished_line({"ok": False, "error": "x", "failure": {"class": "no_login"}}) == (
        "stopped by the provider: not signed in (x)"
    )
