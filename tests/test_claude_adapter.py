"""The Claude Code adapter, against recorded output and a stand-in `claude` program.

The fixtures are real `claude -p --output-format stream-json` output from Claude
Code 2.1.319, scrubbed with tools/scrub_capture.py. No test here runs Claude.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from helpers import FakeAgent, fixture

from elamness import events as ev
from elamness.agents import claude_cli
from elamness.agents.base import Norm, RunRequest, digest
from elamness.agents.claude_cli import UNSEEN_REASON, ClaudeAdapter, ClaudeParser, approval_rule
from elamness.agents.once import digest as call_digest
from elamness.errors import ElamError
from elamness.sessions import APPROVED_ONCE_NOTE, ONCE_AGAIN, ONCE_NO_HOOK, SessionManager
from elamness.state import State
from elamness.store import EventStore

FORBIDDEN = ("dangerously", "bypass", "skip-permissions", "--bare")


@pytest.fixture(autouse=True)
def own_claude_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The person's own Claude settings are an empty folder of the test's, so a mode set on
    the machine running the tests never decides one here."""
    config = tmp_path / "claude-config"
    config.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    return config


def parse(text: str) -> list[Norm]:
    parser = ClaudeParser()
    found: list[Norm] = []
    for line in text.splitlines():
        found += parser.feed(line)
    return found + parser.close(0, "")


def feed(*events: dict[str, Any]) -> list[Norm]:
    return parse("\n".join(json.dumps(event) for event in events))


# ----------------------------------------------------------- recorded output


def test_a_plain_answer() -> None:
    started, message, limits, usage, finished = parse(fixture("claude_ok.jsonl"))

    assert started == Norm(
        "started",
        {
            "harness_session_id": "00000000-0000-4000-8000-000000000001",
            "model": "claude-haiku-5-5",
            "permission_mode": "default",
            "harness_version": "2.1.319",
            "api_key_source": "none",
            "billing": "subscription",
            "billing_source": "none",
        },
    )
    assert message == Norm("message", {"text": "ok"})
    # Without partial messages the only counts are the assistant line's: not final.
    assert (usage.kind, usage.data["message_id"], usage.data["final"]) == (
        "usage",
        "msg_0001",
        False,
    )
    assert limits.kind == "limits"
    assert limits.data["status"] == "allowed_warning"
    assert (limits.data["window"], limits.data["utilization"]) == ("seven_day", 0.8)
    assert limits.data["resets_at"] == "2030-03-17T17:46:40Z"
    assert limits.data["windows"]["five_hour"]["status"] == "allowed"
    assert finished.kind == "finished"
    assert finished.data["ok"] is True
    assert finished.data["result"] == "ok"
    assert finished.data["num_turns"] == 1
    assert finished.data["cost_usd"] == pytest.approx(0.0016, abs=1e-4)
    assert finished.data["usage"]["output_tokens"] == 4
    assert finished.data["models"] == ["claude-haiku-5-5"]


def test_refused_tool_calls() -> None:
    everything = parse(fixture("claude_denied.jsonl"))
    calls = [norm.data["message_id"] for norm in everything if norm.kind == "usage"]
    assert calls == ["msg_0001", "msg_0003", "msg_0005"], "one item per call, not per line"
    found = [norm for norm in everything if norm.kind != "usage"]
    assert [norm.kind for norm in found] == [
        "started",
        "tool_call",
        "denied",
        "limits",
        "message",
        "tool_call",
        "denied",
        "message",
        "finished",
    ], "a refused call is reported once, and not again as a failed tool result"

    bash, write = (norm.data for norm in found if norm.kind == "denied")
    assert bash["tool_name"] == "Bash"
    assert bash["input"]["command"] == "printf 'hi\\n' > hello.txt && cat hello.txt"
    assert bash["rule"] is None, "a redirect and a compound command: no single exact rule"
    assert "needs approval" in bash["message"]
    assert write["tool_name"] == "Write"
    assert write["input"] == {"file_path": "/work/repo/hello.txt", "content": "hi\n"}
    assert write["rule"] == "Edit(//work/repo/hello.txt)"

    finished = found[-1].data
    assert (finished["ok"], finished["num_turns"]) == (True, 3)


# ---------------------------------------------------------- other stream shapes


def test_refusals_listed_only_in_the_result_are_still_reported() -> None:
    found = feed(
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": "could not",
            "permission_denials": [
                {"tool_name": "Bash", "tool_use_id": "toolu_1", "tool_input": {"command": "ls"}}
            ],
        }
    )
    assert [norm.kind for norm in found] == ["denied", "finished"]
    assert found[0].data["rule"] == "Bash(ls)"


def test_a_run_that_ends_in_an_error() -> None:
    [finished] = feed(
        {"type": "result", "subtype": "error_max_turns", "is_error": True, "num_turns": 5}
    )
    assert (finished.data["ok"], finished.data["error"]) == (False, "error_max_turns")

    [finished] = feed(
        {"type": "result", "subtype": "success", "is_error": True, "result": "Not logged in"}
    )
    assert (finished.data["ok"], finished.data["error"]) == (False, "Not logged in")


def test_tool_results_and_thinking() -> None:
    found = feed(
        {
            "type": "assistant",
            "parent_tool_use_id": "toolu_parent",
            "message": {
                "content": [
                    {"type": "thinking", "thinking": "private reasoning"},
                    {"type": "text", "text": "   "},
                    {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {"x": 1}},
                ]
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_1",
                        "content": [{"type": "text", "text": "line"}, {"type": "image"}],
                    }
                ]
            },
        },
    )
    assert [norm.kind for norm in found] == ["tool_call", "tool_result"]
    assert found[0].data["parent_tool_use_id"] == "toolu_parent"
    # The fingerprints are of the whole input and result, the image block included, which
    # the stored content shows only as "[image]".
    assert found[0].data["call_digest"] == digest(["Read", {"x": 1}])
    assert found[1].data == {
        "tool_use_id": "toolu_1",
        "is_error": False,
        "content": "line\n[image]",
        "result_digest": digest([False, [{"type": "text", "text": "line"}, {"type": "image"}]]),
    }
    assert "private reasoning" not in json.dumps([norm.data for norm in found])


def test_large_tool_inputs_are_cut_but_keep_their_keys() -> None:
    [call] = feed(
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "Write",
                        "input": {"file_path": "/work/a.txt", "content": "x" * 50_000},
                    }
                ]
            },
        }
    )
    assert call.data["input"]["file_path"] == "/work/a.txt"
    assert len(call.data["input"]["content"]) < 1_100


def test_lines_that_are_not_events_are_ignored() -> None:
    assert parse('not json\n[1, 2]\n"text"\n{"type": "something_new"}\n{"no": "type"}') == []


# ------------------------------------------------------------- approval rules


@pytest.mark.parametrize(
    ("name", "tool_input", "rule"),
    [
        ("Bash", {"command": "git status"}, "Bash(git status)"),
        ("Bash", {"command": "echo a, b"}, "Bash(echo a, b)"),
        ("Bash", {"command": "first\nsecond"}, None),
        ("Bash", {"command": "rm build/*"}, None),
        ("Bash", {"command": "ls:*"}, None),
        ("Bash", {"command": "npm test && npm run build"}, None),
        ("Bash", {"command": "make | tee build.log"}, None),
        ("Bash", {"command": "npm test > out.txt"}, None),
        ("Bash", {"command": "echo $(whoami)"}, None),
        ("Bash", {"command": "echo `whoami`"}, None),
        ("Bash", {"command": "sleep 5 &"}, None),
        ("Bash", {"command": 'python -c "print(1)"'}, 'Bash(python -c "print(1)")'),
        ("Bash", {"command": "x" * 2000}, None),
        ("Bash", {"command": "  "}, None),
        ("Write", {"file_path": "/work/repo/a.txt"}, "Edit(//work/repo/a.txt)"),
        ("Edit", {"file_path": "src/a.py"}, "Edit(src/a.py)"),
        ("NotebookEdit", {"notebook_path": "/w/n.ipynb"}, "Edit(//w/n.ipynb)"),
        ("Read", {"file_path": "/etc/hosts"}, "Read(//etc/hosts)"),
        ("Write", {"file_path": "/work/**/a.txt"}, None),
        ("Write", {"file_path": "/work/a (copy).txt"}, None),
        ("Write", {"file_path": "/work/a[b.txt"}, None),
        ("Write", {"file_path": "/work/a.txt "}, None),
        ("Write", {}, None),
        ("WebFetch", {"url": "https://example.com/docs/page"}, "WebFetch(domain:example.com)"),
        ("WebFetch", {"url": "not a url"}, None),
        ("WebSearch", {"query": "anything"}, "WebSearch"),
        ("mcp__files__read", {"path": "/x"}, "mcp__files__read"),
        ("SomeNewTool", {"anything": 1}, None),
        ("Bash", None, None),
        (None, {"command": "ls"}, None),
    ],
)
def test_the_rule_an_approval_would_add(name: Any, tool_input: Any, rule: str | None) -> None:
    assert approval_rule(name, tool_input) == rule


# --------------------------------------------------------------- command line


def test_the_command_line(tmp_path: Path) -> None:
    adapter = ClaudeAdapter(program="/opt/claude")
    plain = adapter.launch(RunRequest(prompt="do the thing", cwd=tmp_path))
    assert plain.argv == [
        "/opt/claude",
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--include-partial-messages",
        "--permission-mode",
        "default",
    ]
    assert plain.stdin_text == "do the thing", "the prompt never goes on the command line"

    rules = ("Bash(echo a, b)", "Edit(//work/repo/a.txt)")
    full = adapter.launch(
        RunRequest(
            prompt="go on",
            cwd=tmp_path,
            model="claude-haiku-5-5",
            allow_tools=rules,
            resume_id="00000000-0000-4000-8000-000000000001",
        )
    )
    assert full.argv[8:12] == [
        "--model",
        "claude-haiku-5-5",
        "--resume",
        "00000000-0000-4000-8000-000000000001",
    ]
    assert full.argv[12] == "--settings"
    assert json.loads(full.argv[13]) == {"permissions": {"allow": list(rules)}}
    assert len(full.argv) == 14

    for launch in (plain, full):
        joined = " ".join(launch.argv)
        assert not any(word in joined for word in FORBIDDEN)

    # No run names its terminal (a model call of its own); an attempt or a judge keeps
    # no auto memory, which every worktree of one repository shares.
    assert plain.env == {"CLAUDE_CODE_DISABLE_TERMINAL_TITLE": "1"}
    alone = adapter.launch(RunRequest(prompt="x", cwd=tmp_path, independent=True))
    assert alone.env == {
        "CLAUDE_CODE_DISABLE_TERMINAL_TITLE": "1",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    }


def test_every_run_starts_in_the_default_permission_mode(tmp_path: Path) -> None:
    # A mode from the person's or the folder's settings that lets calls through unasked
    # would take them past the inbox, so every kind of run names the mode itself, once.
    adapter = ClaudeAdapter(program="/opt/claude")
    requests = [
        RunRequest(prompt="x", cwd=tmp_path),
        RunRequest(prompt="x", cwd=tmp_path, resume_id="00000000-0000-4000-8000-000000000001"),
        RunRequest(prompt="x", cwd=tmp_path, read_only=True),
        RunRequest(prompt="x", cwd=tmp_path, independent=True, allow_tools=("Bash(ls)",)),
    ]
    for request in requests:
        argv = adapter.launch(request).argv
        assert argv.count("--permission-mode") == 1
        assert argv[argv.index("--permission-mode") + 1] == "default"


def _argv(cwd: Path, **options: Any) -> list[str]:
    return ClaudeAdapter(program="/opt/claude").launch(RunRequest("x", cwd, **options)).argv


@pytest.mark.parametrize(
    ("options", "tools"),
    [
        ({}, "Read,Grep,Glob"),
        ({"no_tools": True}, ""),
        # A planner's conversation goes on through a resume, and stays as narrow.
        ({"resume_id": "00000000-0000-4000-8000-000000000001"}, "Read,Grep,Glob"),
    ],
)
def test_a_run_that_only_reads_is_handed_only_what_it_needs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: dict[str, Any], tools: str
) -> None:
    monkeypatch.setattr(claude_cli, "managed_mcp", lambda: False)
    argv = _argv(tmp_path, read_only=True, **options)
    assert argv[argv.index("--tools") + 1] == tools
    assert argv.count("--tools") == argv.count("--strict-mcp-config") == 1
    denied = json.loads(argv[argv.index("--settings") + 1])["permissions"]["deny"]
    assert {"Edit", "Bash", "mcp__*"} <= set(denied)


def test_a_worker_keeps_the_tools_the_person_configured(tmp_path: Path) -> None:
    argv = _argv(tmp_path, allow_tools=("Bash(ls)",))
    assert "--tools" not in argv and "--strict-mcp-config" not in argv
    assert "mcp__*" not in " ".join(argv)


def test_where_an_organization_sets_the_mcp_servers_only_the_rule_holds_a_judge_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Claude Code exits at start when told to leave out servers an organization put there.
    monkeypatch.setattr(claude_cli, "managed_mcp", lambda: True)
    argv = _argv(tmp_path, read_only=True, no_tools=True)
    assert "--strict-mcp-config" not in argv
    assert argv[argv.index("--tools") + 1] == ""
    assert "mcp__*" in json.loads(argv[argv.index("--settings") + 1])["permissions"]["deny"]


@pytest.mark.parametrize(
    ("windows", "platform", "path"),
    [
        (False, "darwin", "/Library/Application Support/ClaudeCode/managed-mcp.json"),
        (False, "linux", "/etc/claude-code/managed-mcp.json"),
        (True, "win32", "/Programs/ClaudeCode/managed-mcp.json"),
    ],
)
def test_an_organizations_mcp_list_is_looked_for_where_claude_code_reads_it(
    monkeypatch: pytest.MonkeyPatch, windows: bool, platform: str, path: str
) -> None:
    monkeypatch.setattr(claude_cli.system, "WINDOWS", windows)
    monkeypatch.setattr(claude_cli.sys, "platform", platform)
    monkeypatch.setenv("PROGRAMFILES", "/Programs")
    there: set[Path] = set()
    monkeypatch.setattr(claude_cli.os.path, "lexists", lambda asked: Path(asked) in there)
    assert claude_cli.managed_mcp() is False
    there.add(Path(path))
    assert claude_cli.managed_mcp() is True


def test_a_run_that_only_reads_is_not_put_in_plan_mode(tmp_path: Path) -> None:
    # Plan mode tells the agent to write a plan file and to end by asking a person; a judge
    # must end with its verdict. It has no tool that mode would refuse.
    def mode(**options: Any) -> str:
        argv = _argv(tmp_path, **options)
        return argv[argv.index("--permission-mode") + 1]

    _mode_in(tmp_path, "settings.json", "plan")
    assert (mode(), mode(read_only=True), mode(read_only=True, no_tools=True)) == (
        "plan",
        "default",
        "default",
    )
    _mode_in(tmp_path, "settings.json", "dontAsk")
    assert mode(read_only=True) == "dontAsk", "it changes no answer, so it is kept"


def _mode_in(folder: Path, name: str, mode: object) -> None:
    (folder / ".claude").mkdir(parents=True, exist_ok=True)
    (folder / ".claude" / name).write_text(json.dumps({"permissions": {"defaultMode": mode}}))


def _start_mode(cwd: Path) -> str:
    argv = ClaudeAdapter(program="/opt/claude").launch(RunRequest(prompt="x", cwd=cwd)).argv
    return argv[argv.index("--permission-mode") + 1]


@pytest.mark.parametrize(
    ("user", "folder", "local", "expected"),
    [
        (None, None, None, "default"),
        (None, "plan", None, "plan"),
        (None, "dontAsk", None, "dontAsk"),
        ("plan", None, None, "plan"),
        # The first file that names a mode decides, as in Claude Code 2.1.352: the folder's
        # local file, then the folder's, then the person's own.
        (None, "plan", "dontAsk", "dontAsk"),
        (None, "plan", "acceptEdits", "default"),
        ("plan", "acceptEdits", None, "default"),
        # A looser mode is never kept.
        (None, "acceptEdits", None, "default"),
        (None, "bypassPermissions", None, "default"),
        ("bypassPermissions", None, None, "default"),
    ],
)
def test_a_stricter_mode_the_settings_name_is_kept(
    tmp_path: Path, own_claude_config: Path, user: str, folder: str, local: str, expected: str
) -> None:
    # No run may get more than the person configured, so plan and dontAsk stay.
    repo = tmp_path / "repo"
    repo.mkdir()
    if user:
        settings = {"permissions": {"defaultMode": user}}
        (own_claude_config / "settings.json").write_text(json.dumps(settings))
    if folder:
        _mode_in(repo, "settings.json", folder)
    if local:
        _mode_in(repo, "settings.local.json", local)
    assert _start_mode(repo) == expected


def test_settings_that_cannot_be_read_are_passed_over(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _mode_in(repo, "settings.json", "plan")
    # Claude Code reads a folder's settings where it starts, not in a parent folder.
    (repo / "sub").mkdir()
    assert _start_mode(repo / "sub") == "default"
    # A local file that is not JSON, names no mode as text, or is too large to be a
    # settings file leaves the folder's plan.
    local = repo / ".claude" / "settings.local.json"
    for text in ("{not json", json.dumps({"permissions": {"defaultMode": 5}}), "[]", "\ufffd"):
        local.write_text(text, encoding="utf-8")
        assert _start_mode(repo) == "plan", text
    local.write_bytes(b"\xff\xfe not text")
    assert _start_mode(repo) == "plan"
    padding = "x" * (1024 * 1024)
    local.write_text(json.dumps({"permissions": {"defaultMode": "dontAsk"}, "pad": padding}))
    assert _start_mode(repo) == "plan"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes on this system")
def test_a_pipe_in_place_of_a_settings_file_never_holds_a_launch(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".claude").mkdir(parents=True)
    os.mkfifo(repo / ".claude" / "settings.json")  # opening it to read would wait forever
    found: list[str] = []
    thread = threading.Thread(target=lambda: found.append(_start_mode(repo)), daemon=True)
    thread.start()
    thread.join(10)
    assert found == ["default"], "the launch waited on the pipe"


# ------------------------------------------------------------------ detection


def test_detection_reads_only_whether_claude_is_signed_in(tmp_path: Path) -> None:
    status = {
        "loggedIn": True,
        "authMethod": "claude.ai",
        "email": "person@example.invalid",
        "orgName": "Example Org",
        "subscriptionType": "max",
    }
    fake = FakeAgent(
        tmp_path / "bin",
        "claude",
        [{"stdout": "9.9.9 (Claude Code)\n"}, {"stdout": json.dumps(status)}],
    )
    info = ClaudeAdapter(program=str(fake.path)).detect()

    assert (info.installed, info.signed_in, info.version) == (True, True, "9.9.9")
    assert info.note == "signed in with a Claude subscription"
    assert [call["argv"] for call in fake.calls] == [["--version"], ["auth", "status"]]
    kept = json.dumps(info.to_dict())
    assert "example.invalid" not in kept and "Example Org" not in kept and "max" not in kept


def test_detection_when_signed_out_or_missing(tmp_path: Path) -> None:
    fake = FakeAgent(
        tmp_path / "bin", "claude", [{"stdout": "9.9.9\n"}, {"stdout": '{"loggedIn": false}'}]
    )
    info = ClaudeAdapter(program=str(fake.path)).detect()
    assert (info.installed, info.signed_in) == (True, False)

    missing = ClaudeAdapter(program=str(tmp_path / "nowhere" / "claude")).detect()
    assert (missing.installed, missing.signed_in) == (False, None)


# ------------------------------------------------------------- whole sessions


@pytest.mark.anyio
async def test_refusal_approval_and_continuation_through_the_daemon_core(
    tmp_path: Path, work: Path, repo: Path
) -> None:
    fake = FakeAgent(
        tmp_path / "bin",
        "claude",
        [{"stdout": fixture("claude_denied.jsonl")}, {"stdout": fixture("claude_ok.jsonl")}],
    )
    store = EventStore(":memory:")
    state = State()
    store.subscribe(state.apply)
    adapters = {"claude": ClaudeAdapter(program=str(fake.path))}
    manager = SessionManager(
        store, state, adapters, allowed_roots=[work], objects=tmp_path / "objects", kill_after=0.3
    )

    first = manager.start(harness="claude", prompt="make hello.txt", cwd=repo, model="haiku")
    await asyncio.wait_for(manager.wait(first), 30)

    session = state.sessions[first]
    assert (session.status, session.denials, session.num_turns) == ("finished", 2, 3)
    assert session.model == "claude-haiku-5-5"
    assert session.permission_mode == "default"
    assert session.cost_usd == pytest.approx(0.0024, abs=1e-4)
    assert state.limits["claude"]["status"] == "allowed_warning"
    [item] = state.open_inbox()
    assert item.kind == "permission"
    assert "approving allows: Edit(//work/repo/hello.txt)" in item.detail
    assert "Bash: " in item.detail and "no exact rule" in item.detail

    outcome = manager.resolve_inbox(item.id, "approve")
    second = outcome["continued_session_id"]
    await asyncio.wait_for(manager.wait(second), 30)
    assert state.sessions[second].status == "finished"

    start, resume = fake.calls
    assert start["argv"] == [
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--include-partial-messages",
        "--permission-mode",
        "default",
        "--model",
        "haiku",
    ]
    assert start["stdin"] == "make hello.txt"
    assert resume["argv"][:11] == [
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--include-partial-messages",
        "--permission-mode",
        "default",
        "--model",
        "haiku",
        "--resume",
        "00000000-0000-4000-8000-000000000001",
    ]
    # Only the call with an exact rule is allowed; the shell command stays refused.
    assert json.loads(resume["argv"][12]) == {
        "permissions": {"allow": ["Edit(//work/repo/hello.txt)"]}
    }
    assert "approved" in resume["stdin"]


@pytest.mark.anyio
async def test_a_claude_that_exits_with_an_error(tmp_path: Path, work: Path, repo: Path) -> None:
    fake = FakeAgent(
        tmp_path / "bin", "claude", [{"stderr": "Error: something went wrong\n", "exit": 1}]
    )
    store = EventStore(":memory:")
    state = State()
    store.subscribe(state.apply)
    adapters = {"claude": ClaudeAdapter(program=str(fake.path))}
    manager = SessionManager(
        store, state, adapters, allowed_roots=[work], objects=tmp_path / "objects", kill_after=0.3
    )

    session_id = manager.start(harness="claude", prompt="hello", cwd=repo)
    await asyncio.wait_for(manager.wait(session_id), 30)

    session = state.sessions[session_id]
    assert session.status == "failed"
    assert "exited with code 1" in (session.error or "")
    assert "something went wrong" in (session.error or "")


def test_per_result_cost_sums_models_instead_of_reusing_the_resumed_total() -> None:
    [result] = feed(
        {
            "type": "result",
            "total_cost_usd": 10,
            "model_usage_since_last_result": {
                "worker": {"costUSD": 0.2},
                "helper": {"costUSD": 0.3},
            },
        }
    )
    assert result.data["query_cost_usd"] == 0.5
    assert result.data["cost_usd"] == 10


def test_a_bash_call_counts_as_the_same_whatever_its_description() -> None:
    def call(number: int, description: str, command: str = "npm test") -> Norm:
        tool_input = {"command": command, "description": description}
        [norm] = feed(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": f"t{number}",
                            "name": "Bash",
                            "input": tool_input,
                        }
                    ]
                },
            }
        )
        return norm

    first, again = call(1, "Run the tests"), call(2, "Re-run the tests after the fix")
    assert first.data["call_digest"] == again.data["call_digest"]
    assert again.data["input"]["description"] == "Re-run the tests after the fix", "still stored"
    assert (
        call(3, "Run the tests", "npm test -- -x").data["call_digest"] != first.data["call_digest"]
    )


# ------------------------------------------------------------- calls approved once

SEND = {"to": "someone@example.com", "text": "hello"}


def _refused(name: str, tool_input: Any) -> Norm:
    [denied, _] = feed(
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": "could not",
            "permission_denials": [
                {"tool_name": name, "tool_use_id": "toolu_1", "tool_input": tool_input}
            ],
        }
    )
    return denied


@pytest.mark.parametrize(
    ("name", "tool_input", "named"),
    [
        ("mcp__mail__send", SEND, True),
        ("WebSearch", {"query": "elamness"}, True),
        ("WebFetch", {"url": "https://example.com/a", "prompt": "the title"}, True),
        ("Bash", {"command": "ls"}, False),
        ("Write", {"file_path": "/work/repo/a.txt", "content": "x"}, False),
    ],
)
def test_a_call_its_rule_would_say_too_little_about_is_named_by_its_digest(
    name: str, tool_input: dict[str, Any], named: bool
) -> None:
    # A rule names an MCP tool or a web search whole, and a fetch by its domain: approving
    # one such call once lets that exact call through once, by the digest of its input.
    denied = _refused(name, tool_input)
    assert denied.data["rule"] == approval_rule(name, tool_input)
    assert denied.data.get("digest") == (call_digest(name, tool_input) if named else None)


def test_the_digest_is_of_the_whole_input_before_it_is_cut() -> None:
    long = {"to": "a@b.c", "text": "x" * 50_000}
    denied = _refused("mcp__mail__send", long)
    assert denied.data["digest"] == call_digest("mcp__mail__send", long)
    assert denied.data["input"] != long, "what is stored for the record is cut"


def test_a_refusal_reported_on_its_own_is_named_by_the_whole_input_seen_before() -> None:
    # Claude Code can report a refusal as its own event, without the input; the input is
    # then the one the call was made with, kept whole when the call went by.
    long = {"to": "a@b.c", "text": "line\n" * 4_000}
    tool_use = {"type": "tool_use", "id": "toolu_7", "name": "mcp__mail__send", "input": long}
    parser = ClaudeParser()
    parser.feed(json.dumps({"type": "assistant", "message": {"content": [tool_use]}}) + "\n")
    found = parser.feed(
        json.dumps(
            {
                "type": "system",
                "subtype": "permission_denied",
                "tool_use_id": "toolu_7",
                "message": "needs approval",
            }
        )
        + "\n"
    )
    [denied] = [norm for norm in found if norm.kind == "denied"]
    assert denied.data["digest"] == call_digest("mcp__mail__send", long)
    assert denied.data["input"] != long


def test_a_call_whose_input_was_never_seen_cannot_be_approved_once() -> None:
    [denied] = feed(
        {
            "type": "system",
            "subtype": "permission_denied",
            "tool_name": "mcp__mail__send",
            "tool_use_id": "toolu_9",
            "message": "needs approval",
        }
    )
    assert (denied.data["rule"], denied.data["why_not"]) == (None, UNSEEN_REASON)
    assert "digest" not in denied.data


def test_calls_approved_once_go_in_as_a_hook_never_as_a_rule(tmp_path: Path) -> None:
    found = call_digest("mcp__mail__send", SEND)
    folder = tmp_path / "state" / "once" / "onc_1"
    request = RunRequest(
        prompt="x",
        cwd=tmp_path,
        allow_tools=("Bash(ls)",),
        once=(("mcp__mail__send", found),),
        once_dir=folder,
    )
    adapter = ClaudeAdapter(program="/opt/claude")
    argv = adapter.launch(request).argv
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert settings["permissions"] == {"allow": ["Bash(ls)"]}
    [entry] = settings["hooks"]["PreToolUse"]
    assert entry["matcher"] == "mcp__mail__send"
    [hook] = entry["hooks"]
    assert hook["command"] == sys.executable
    assert hook["args"] == ["-I", "-m", "elamness.agents.once", str(folder), found]
    for wrong in (replace(request, read_only=True), replace(request, once_dir=None)):
        with pytest.raises(ElamError, match="only to a worker run"):
            adapter.launch(wrong)
    with pytest.raises(ElamError, match="plain tool name"):
        adapter.launch(replace(request, once=(("mcp__a|Bash", found),)))
    plain = adapter.launch(replace(request, once=(), once_dir=None)).argv
    assert "hooks" not in json.loads(plain[plain.index("--settings") + 1])


def _claude_lines(*denied: tuple[str, dict[str, Any]]) -> str:
    """A whole Claude Code run whose result lists these refused calls."""
    session = "00000000-0000-4000-8000-0000000000aa"
    rows = [
        {
            "type": "system",
            "subtype": "init",
            "cwd": "/work/repo",
            "session_id": session,
            "model": "claude-haiku-5-5",
            "permissionMode": "default",
            "claude_code_version": "2.1.352",
            "apiKeySource": "none",
        },
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": "done",
            "session_id": session,
            "num_turns": 1,
            "total_cost_usd": 0.0001,
            "permission_denials": [
                {"tool_name": name, "tool_use_id": f"toolu_{n}", "tool_input": tool_input}
                for n, (name, tool_input) in enumerate(denied)
            ],
        },
    ]
    return "\n".join(json.dumps(row) for row in rows) + "\n"


def _rig(
    tmp_path: Path, work: Path, script: list[dict[str, Any]]
) -> tuple[FakeAgent, EventStore, State, SessionManager]:
    fake = FakeAgent(tmp_path / "bin", "claude", script)
    store = EventStore(":memory:")
    state = State()
    store.subscribe(state.apply)
    manager = SessionManager(
        store,
        state,
        {"claude": ClaudeAdapter(program=str(fake.path))},
        allowed_roots=[work],
        objects=tmp_path / "objects",
        kill_after=0.3,
        state_home=tmp_path / "state",
    )
    return fake, store, state, manager


def _first_hook(call: dict[str, Any]) -> list[str]:
    """The arguments of the hook a run was given: ..., its folder, then the digests."""
    return _settings(call)["hooks"]["PreToolUse"][0]["hooks"][0]["args"]


def _settings(call: dict[str, Any]) -> dict[str, Any]:
    argv = call["argv"]
    return json.loads(argv[argv.index("--settings") + 1]) if "--settings" in argv else {}


@pytest.mark.anyio
async def test_an_mcp_call_approved_once_goes_to_the_next_run_only(
    tmp_path: Path, work: Path, repo: Path
) -> None:
    fake, store, state, manager = _rig(
        tmp_path,
        work,
        [
            {"stdout": _claude_lines(("mcp__mail__send", SEND), ("Bash", {"command": "ls"}))},
            {"stdout": _claude_lines()},
        ],
    )
    first = manager.start(harness="claude", prompt="mail them", cwd=repo)
    await asyncio.wait_for(manager.wait(first), 30)
    [item] = state.open_inbox()
    mail, bash = item.data["denials"]
    found = call_digest("mcp__mail__send", SEND)
    assert (mail["rule"], mail["digest"]) == ("mcp__mail__send", found)
    assert (bash["rule"], "digest" in bash) == ("Bash(ls)", False)
    assert "approving lets this exact call through once; approving for the folder, " in item.detail
    assert "every call of mcp__mail__send" in item.detail
    assert "approving allows: Bash(ls)" in item.detail

    second = manager.resolve_inbox(item.id, "approve")["continued_session_id"]
    await asyncio.wait_for(manager.wait(second), 30)
    resume = fake.calls[1]
    settings = _settings(resume)
    # The shell command's rule stays with the conversation; the MCP tool is never allowed.
    assert settings["permissions"] == {"allow": ["Bash(ls)"]}
    [entry] = settings["hooks"]["PreToolUse"]
    words = _first_hook(resume)
    assert (entry["matcher"], words[-1]) == ("mcp__mail__send", found)
    assert Path(words[-2]).parent == tmp_path / "state" / "once"
    assert not Path(words[-2]).exists(), "what a run approved once ends with it"
    assert APPROVED_ONCE_NOTE in resume["stdin"]
    assert state.sessions[second].allow_tools == ["Bash(ls)"]
    [created] = [e for e in store.read(types=[ev.SESSION_CREATED]) if e.session_id == second]
    assert created.data["approved_once"] == ["mcp__mail__send"]

    # A later run of the conversation is not given the call again.
    third = manager.continue_session(second, "and the rest")
    await asyncio.wait_for(manager.wait(third), 30)
    assert "hooks" not in _settings(fake.calls[2])
    assert APPROVED_ONCE_NOTE not in fake.calls[2]["stdin"]


@pytest.mark.anyio
async def test_the_same_call_refused_again_in_that_run_says_so_and_can_be_approved_again(
    tmp_path: Path, work: Path, repo: Path
) -> None:
    other = {**SEND, "to": "else@example.com"}
    fake, _store, state, manager = _rig(
        tmp_path,
        work,
        [
            {"stdout": _claude_lines(("mcp__mail__send", SEND))},
            {
                "hooked": [{"tool_name": "mcp__mail__send", "tool_input": SEND}],
                "stdout": _claude_lines(("mcp__mail__send", SEND), ("mcp__mail__send", other)),
            },
            # The third time, an agent that runs no hooks.
            {"stdout": _claude_lines(("mcp__mail__send", SEND))},
        ],
    )
    first = manager.start(harness="claude", prompt="mail them", cwd=repo)
    await asyncio.wait_for(manager.wait(first), 30)
    [item] = state.open_inbox()
    second = manager.resolve_inbox(item.id, "approve")["continued_session_id"]
    await asyncio.wait_for(manager.wait(second), 30)

    [again] = state.open_inbox()
    same, new = again.data["denials"]
    found, other_found = call_digest("mcp__mail__send", SEND), call_digest("mcp__mail__send", other)
    # A repeat of the call let through once says so, and stays approvable: the next run gets a
    # fresh folder, so approving it again lets it through again.
    assert (same["rule"], same["digest"], same["note"]) == ("mcp__mail__send", found, ONCE_AGAIN)
    assert (new["rule"], new["digest"], "note" in new) == ("mcp__mail__send", other_found, False)
    assert ONCE_AGAIN in again.detail
    third = manager.resolve_inbox(again.id, "approve")["continued_session_id"]
    await asyncio.wait_for(manager.wait(third), 30)
    words = _first_hook(fake.calls[2])
    assert words[-2:] == sorted([found, other_found])
    assert Path(words[-3]) != Path(_first_hook(fake.calls[1])[-2])
    # Nothing let the call through that time, so approving it once again would only loop.
    [last] = state.open_inbox()
    [denial] = last.data["denials"]
    assert (denial["rule"], denial["note"]) == ("mcp__mail__send", ONCE_NO_HOOK)


@pytest.mark.anyio
async def test_approving_always_allows_the_tool_and_saves_its_rule(
    tmp_path: Path, work: Path, repo: Path
) -> None:
    fake, _store, state, manager = _rig(
        tmp_path,
        work,
        [{"stdout": _claude_lines(("mcp__mail__send", SEND))}, {"stdout": _claude_lines()}],
    )
    first = manager.start(harness="claude", prompt="mail them", cwd=repo)
    await asyncio.wait_for(manager.wait(first), 30)
    [item] = state.open_inbox()
    outcome = manager.resolve_inbox(item.id, "approve", always=True)
    await asyncio.wait_for(manager.wait(outcome["continued_session_id"]), 30)
    settings = _settings(fake.calls[1])
    assert settings == {"permissions": {"allow": ["mcp__mail__send"]}}
    assert APPROVED_ONCE_NOTE not in fake.calls[1]["stdin"]
    assert [rule["rule"] for rule in outcome["saved_rules"]] == ["mcp__mail__send"]


def test_what_a_stopped_daemon_approved_once_is_removed(tmp_path: Path, work: Path) -> None:
    folder = tmp_path / "state" / "once"
    (folder / "onc_old").mkdir(parents=True)
    (folder / "onc_old" / "used").write_text("", encoding="utf-8")
    (folder / "stray").write_text("", encoding="utf-8")
    _rig(tmp_path, work, [{"stdout": ""}])
    assert folder.is_dir() and list(folder.iterdir()) == []
