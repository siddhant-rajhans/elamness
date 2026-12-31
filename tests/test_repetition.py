"""Calls an agent repeats exactly: counted per operation, flagged at 3 identical failures or
10 identical successes, and never stopped for it."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from conftest import Running
from test_sessions import Rig

from elamness import events as ev
from elamness.agents.base import digest
from elamness.events import Event
from elamness.repetition import FAILED_AT, WORKED_AT, Repeats
from elamness.state import State


def _call(repeats: Repeats, number: int, name: str, tool_input: Any, failed: bool, out: str):
    repeats.call({"tool_use_id": f"c{number}", "name": name, "input": tool_input})
    return repeats.result(
        {"tool_use_id": f"c{number}", "is_error": failed, "content": out}, f"t{number}"
    )


def test_a_call_that_failed_the_same_way_three_times_is_flagged_once() -> None:
    repeats = Repeats()
    flags = [_call(repeats, n, "Bash", {"command": "make"}, True, "no rule") for n in range(4)]
    assert flags[:2] == [None, None]
    assert flags[2] is not None and flags[3] is flags[2], "one flag per streak"
    assert flags[3]["count"] == 4 and flags[3]["failed"] is True
    assert (flags[3]["first_at"], flags[3]["latest_at"]) == ("t0", "t3")
    assert FAILED_AT == 3


def test_a_call_that_worked_needs_ten_identical_completions() -> None:
    repeats = Repeats()
    flags = [_call(repeats, n, "Read", {"file_path": "a.py"}, False, "x") for n in range(10)]
    assert all(flag is None for flag in flags[:9])
    assert flags[9] is not None and flags[9]["failed"] is False
    assert WORKED_AT == 10


def test_other_calls_in_between_do_not_reset_a_streak() -> None:
    repeats = Repeats()
    flagged = []
    for number in range(3):
        for name in ("A", "B", "C"):
            flag = _call(repeats, number * 3 + ord(name), name, {}, True, "boom")
            if flag:
                flagged.append(flag["name"])
    assert flagged == ["A", "B", "C"]


def test_a_changed_result_or_input_starts_again() -> None:
    repeats = Repeats()
    assert _call(repeats, 1, "Bash", {"command": "t"}, True, "1 failed") is None
    assert _call(repeats, 2, "Bash", {"command": "t"}, True, "1 failed") is None
    # The same failure in other words is a changed result: the streak starts at one.
    assert _call(repeats, 3, "Bash", {"command": "t"}, True, "2 failed") is None
    assert _call(repeats, 4, "Bash", {"command": "t"}, True, "2 failed") is None
    # The same output, but the call worked this time.
    assert _call(repeats, 5, "Bash", {"command": "t"}, False, "2 failed") is None
    assert _call(repeats, 6, "Bash", {"command": "u"}, True, "2 failed") is None
    assert _call(repeats, 7, "Bash", {"command": "t"}, True, "2 failed") is None


def test_the_digest_counts_key_order_out_and_value_types_in() -> None:
    assert digest(["E", {"a": 1, "b": 2}]) == digest(["E", {"b": 2, "a": 1}])
    assert digest(["E", {"a": 1}]) != digest(["E", {"a": "1"}])
    assert digest(["E", [1, 2]]) != digest(["E", [2, 1]])


def test_a_refused_call_is_no_part_of_a_streak() -> None:
    repeats = Repeats()
    for number in range(3):
        repeats.call({"tool_use_id": f"c{number}", "name": "Bash", "input": {}})
        repeats.refused(f"c{number}")
        flag = repeats.result({"tool_use_id": f"c{number}", "is_error": True, "content": "x"}, "")
        assert flag is None


def _fold(*events: tuple[str, dict[str, Any]]) -> State:
    state = State()
    state.apply(Event(seq=1, type=ev.SESSION_CREATED, session_id="ses_1", data={"harness": "mock"}))
    state.apply(Event(seq=2, type=ev.SESSION_STARTED, session_id="ses_1", data={}))
    for seq, (kind, data) in enumerate(events, 3):
        state.apply(Event(seq=seq, type=kind, session_id="ses_1", data=data))
    return state


def test_the_state_folds_flags_open_calls_and_the_last_output() -> None:
    events = []
    for number in range(3):
        events.append((ev.SESSION_TOOL_CALL, {"tool_use_id": f"c{number}", "name": "Edit"}))
        events.append(
            (ev.SESSION_TOOL_RESULT, {"tool_use_id": f"c{number}", "is_error": True, "content": ""})
        )
    events.append((ev.SESSION_TOOL_CALL, {"tool_use_id": "c9", "name": "Bash"}))
    state = _fold(*events)
    session = state.sessions["ses_1"]
    [flag] = session.repeating
    assert (flag["name"], flag["count"], flag["failed"]) == ("Edit", 3, True)
    assert [call["name"] for call in session.open_calls] == ["Bash"]
    assert session.last_output_at is not None
    # An old log: no digests on the events, so the stored input and content are used.
    assert "call_digest" not in events[0][1]
    state.apply(Event(seq=99, type=ev.SESSION_FINISHED, session_id="ses_1", data={"ok": True}))
    assert session.open_calls == [] and session.repeating, "a flag stays; open calls end"


pytestmark = pytest.mark.anyio


async def test_a_real_run_that_fails_the_same_call_is_flagged_and_left_running(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    prompt = "\n".join(['!toolerr Bash {"command": "npm test"}'] * 4 + ["gave up"])
    session_id = await rig.run(repo, prompt)
    session = rig.state.sessions[session_id]
    assert session.status == "finished", "a flag never stops a run"
    [flag] = session.repeating
    assert (flag["name"], flag["count"], flag["failed"]) == ("Bash", 4, True)
    assert flag["input"] == {"command": "npm test"}
    calls = rig.store.read(session_id=session_id, types=[ev.SESSION_TOOL_CALL])
    assert all(len(event.data["call_digest"]) == 32 for event in calls)
    assert not any(item.kind == "repeating" for item in rig.state.inbox.values())
    await asyncio.sleep(0)


def test_elam_run_prints_a_repeated_call_once_and_keeps_following(
    capsys: pytest.CaptureFixture[str], daemon: Running, repo: Path
) -> None:
    from elamness import cli

    prompt = "\n".join(['!toolerr Bash {"command": "npm test"}'] * 4 + ["gave up"])
    capsys.readouterr()
    code = cli.main(["--home", str(daemon.home), "run", "mock", "-C", str(repo), prompt])
    out = capsys.readouterr().out
    assert code == 0, out
    assert out.count("repeating  Bash failed 3 times the same way") == 1, out
    assert "elam cancel ses_" in out and "gave up" in out


async def test_an_open_call_is_listed_while_it_runs_and_a_refused_one_is_closed(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    session_id = rig.manager.start(
        harness="mock",
        prompt='!refuse Edit {"file": "x"}\n!slow 1.5 Bash {"command": "make"}\ndone',
        cwd=repo,
    )

    def open_names() -> list[str]:
        session = rig.state.sessions.get(session_id)
        return [call["name"] for call in session.open_calls] if session else []

    async with asyncio.timeout(20):
        while open_names() != ["Bash"]:
            await asyncio.sleep(0.01)
    # The refused Edit was closed by its refusal; only the slow call is open.
    await asyncio.wait_for(rig.manager.wait(session_id), 30)
    assert rig.state.sessions[session_id].open_calls == []
