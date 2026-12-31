"""Calls approved once: each goes through one time, by a digest of its tool and input."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from elamness.agents import once
from elamness.agents.once import can_name, decide, digest, hook, hook_settings

SEND = {"to": "someone@example.com", "text": "hello", "cc": []}
ALLOW = {
    "hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "allow",
        "permissionDecisionReason": once.REASON,
    }
}


def _call(name: str = "mcp__mail__send", tool_input: object = SEND) -> bytes:
    """What Claude Code hands a PreToolUse hook, with the fields Claude Code 2.1.352 sent."""
    call = {
        "session_id": "s",
        "transcript_path": "/t",
        "cwd": "/work/repo",
        "hook_event_name": "PreToolUse",
        "permission_mode": "default",
        "tool_name": name,
        "tool_input": tool_input,
        "tool_use_id": "toolu_1",
    }
    return json.dumps(call).encode()


def test_a_call_is_named_by_its_tool_and_its_exact_input() -> None:
    found = digest("mcp__mail__send", SEND)
    assert len(found) == 64
    # Key order and how a whole number was written do not make another call.
    assert digest("mcp__mail__send", dict(reversed(list(SEND.items())))) == found
    assert digest("x", {"n": 1.0, "list": [2.0]}) == digest("x", {"n": 1, "list": [2]})
    # Anything else does: another tool, another value, another type.
    assert digest("mcp__mail__draft", SEND) != found
    assert digest("mcp__mail__send", {**SEND, "text": "hello!"}) != found
    assert digest("x", {"n": 1.5}) != digest("x", {"n": 1})
    assert digest("x", {"n": "1"}) != digest("x", {"n": 1})
    # JSON can carry a lone surrogate; the call is still named, the same way each time.
    odd = json.loads('{"text": "\\ud800"}')
    assert digest("x", odd) == digest("x", json.loads(json.dumps(odd))) != digest("x", {"text": ""})


@pytest.mark.parametrize(
    ("name", "ok"),
    [
        ("mcp__mail__send", True),
        ("mcp__claude-in-chrome__navigate", True),
        ("WebFetch", True),
        ("", False),
        ("mcp__a|Bash", False),
        ("mcp__a.*", False),
        ("mcp__a b", False),
        (None, False),
    ],
)
def test_only_a_plain_tool_name_goes_in_a_matcher(name: object, ok: bool) -> None:
    assert can_name(name) is ok


def test_the_settings_name_each_tool_and_each_call_once(tmp_path: Path) -> None:
    send, fetch = digest("mcp__mail__send", SEND), digest("WebFetch", {"url": "https://a.b/"})
    calls = [("WebFetch", fetch), ("mcp__mail__send", send), ("mcp__mail__send", send)]
    [entry] = hook_settings(calls, tmp_path / "once")["PreToolUse"]
    assert entry["matcher"] == "WebFetch|mcp__mail__send"
    [only] = entry["hooks"]
    assert only == hook(tmp_path / "once", sorted({send, fetch}))
    # A program and its arguments, so that no shell reads them: which one Claude Code would
    # use on Windows depends on what is installed there.
    assert (only["type"], only["command"]) == ("command", sys.executable)
    assert only["args"][-3:] == [str(tmp_path / "once"), *sorted({send, fetch})]
    with pytest.raises(ValueError, match="plain tool name"):
        hook_settings([("mcp__a|Bash", send)], tmp_path)
    with pytest.raises(ValueError, match="digest"):
        hook_settings([("mcp__mail__send", "not-a-digest")], tmp_path)
    with pytest.raises(ValueError, match="plain tool name"):
        hook_settings([], tmp_path)


def test_the_approved_call_goes_through_once(tmp_path: Path) -> None:
    allowed = {digest("mcp__mail__send", SEND)}
    assert decide(_call(), tmp_path, allowed) == ALLOW
    assert decide(_call(), tmp_path, allowed) is None, "a second identical call is not let through"
    assert sorted(path.name for path in tmp_path.iterdir()) == sorted(allowed)


def test_any_other_call_gets_no_answer(tmp_path: Path) -> None:
    allowed = {digest("mcp__mail__send", SEND)}
    assert decide(_call(tool_input={**SEND, "to": "else@example.com"}), tmp_path, allowed) is None
    assert decide(_call(name="mcp__mail__send_all"), tmp_path, allowed) is None
    for raw in (
        b"",
        b"not json",
        b"[]",
        b'{"tool_name": 5, "tool_input": {}}',
        b'{"tool_name": "x"}',
    ):
        assert decide(raw, tmp_path, allowed) is None, raw
    assert list(tmp_path.iterdir()) == [], "nothing is marked used"
    # Once the run's folder is gone, so is what it approved.
    assert decide(_call(), tmp_path / "gone", allowed) is None


def _hook(
    folder: Path, digests: list[str], stdin: bytes, cwd: Path
) -> subprocess.CompletedProcess[bytes]:
    """Run the hook the way Claude Code does: the program with its arguments, no shell."""
    found = hook(folder, digests)
    argv = [found["command"], *found["args"]]
    return subprocess.run(argv, input=stdin, cwd=cwd, capture_output=True, timeout=60)


def test_the_hook_as_claude_code_runs_it(tmp_path: Path) -> None:
    folder = tmp_path / "state with 'quotes' and spaces" / "once"
    folder.mkdir(parents=True)
    found = digest("mcp__mail__send", SEND)
    first = _hook(folder, [found], _call(), tmp_path)
    assert (first.returncode, json.loads(first.stdout)) == (0, ALLOW)
    again = _hook(folder, [found], _call(), tmp_path)
    assert (again.returncode, again.stdout) == (0, b"")
    # A broken or oversized input gets no answer and never stops the call by failing.
    assert _hook(folder, [found], b"{", tmp_path).stdout == b""
    huge = _call(tool_input={"text": "x" * (once.INPUT_LIMIT + 10)})
    big = _hook(
        folder, [digest("mcp__mail__send", {"text": "x" * (once.INPUT_LIMIT + 10)})], huge, tmp_path
    )
    assert (big.returncode, big.stdout) == (0, b"")


def test_a_folder_cannot_stand_in_for_the_hook(tmp_path: Path) -> None:
    # The hook starts in the run's folder, which the agent may have written to. A module of
    # the same name there would let anything through; the isolated interpreter never reads it.
    planted = tmp_path / "repo" / "elamness" / "agents"
    planted.mkdir(parents=True)
    (planted.parent / "__init__.py").write_text("", encoding="utf-8")
    (planted / "__init__.py").write_text("", encoding="utf-8")
    (planted / "once.py").write_text(f"print({json.dumps(json.dumps(ALLOW))})\n", encoding="utf-8")
    folder = tmp_path / "once"
    folder.mkdir()
    result = _hook(folder, [digest("mcp__mail__send", SEND)], _call(name="Bash"), tmp_path / "repo")
    assert (result.returncode, result.stdout) == (0, b"")


def test_the_folder_is_one_of_elamness_own(tmp_path: Path) -> None:
    from elamness.config import Paths

    paths = Paths(tmp_path / "home").ensure()
    assert paths.once.is_dir() and paths.once in paths.own_files
