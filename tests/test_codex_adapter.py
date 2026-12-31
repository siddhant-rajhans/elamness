"""The Codex adapter.

`codex_ok.jsonl` is real `codex exec --json` output from codex-cli 0.160.0,
scrubbed with tools/scrub_capture.py. The other events are written by hand from
the definitions in Codex's source (codex-rs/exec/src/exec_events.rs), because
they could not be recorded where this adapter was written. What `codex doctor`
says is described at `doctor`. No test runs Codex.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from helpers import FakeAgent, fixture

from elamness import pricing, system
from elamness.agents import codex_cli
from elamness.agents.base import Norm, RunRequest, digest
from elamness.agents.codex_cli import CallLog, CodexAdapter, CodexParser
from elamness.errors import ElamError
from elamness.sessions import SessionManager
from elamness.state import State
from elamness.store import EventStore

THREAD = "00000000-0000-4000-8000-000000000001"
FORBIDDEN = ("dangerously", "bypass", "danger-full-access", "skip-git", "approve-for-me")
# What names Codex's Windows sandbox on the command line, and what every launch here adds.
ON_WINDOWS = ["-c", 'windows.sandbox="elevated"', "-c", "windows.allow_mxc=false"]
HERE = ON_WINDOWS if system.WINDOWS else []


def doctor(
    kind: str = "elevated", state: str | None = "complete", status: str = "ok", **more: Any
) -> str:
    """What `codex doctor --json` says, cut down to its check of the sandbox. Recorded from
    codex-cli 0.180.0 on Windows 11: set up, not set up ("incomplete", a warning), no sandbox
    named ("disabled") and the one for people who are not administrators, whose name Codex
    leaves out as if it were a secret ("<redacted>"). A failing check was written by hand from
    codex-rs/cli/src/doctor/sandbox.rs."""
    details = {"approval policy": "OnRequest", "sandbox backend": kind}
    if state is not None:
        details["sandbox provisioning"] = state
    check = {"id": "sandbox.helpers", "status": status, "details": details, **more}
    return json.dumps(
        {"schemaVersion": 1, "codexVersion": "0.180.0", "checks": {"sandbox.helpers": check}}
    )


SET_UP = {"when": "doctor", "stdout": doctor()}


@pytest.fixture
def on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """The adapter takes this computer for Windows; everything else is as it is."""
    here = SimpleNamespace(WINDOWS=True, command=lambda name: system.command(name))
    monkeypatch.setattr(codex_cli, "system", here)


@pytest.fixture(autouse=True)
def own_codex_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The parser reads Codex's session logs; these tests keep it out of the real ones."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))


def parse(text: str, returncode: int = 0) -> list[Norm]:
    parser = CodexParser()
    found: list[Norm] = []
    for line in text.splitlines():
        found += parser.feed(line)
    return found + parser.close(returncode, "")


def feed(*events: dict[str, Any], returncode: int = 0) -> list[Norm]:
    return parse("\n".join(json.dumps(event) for event in events), returncode)


def item(phase: str, **fields: Any) -> dict[str, Any]:
    return {"type": f"item.{phase}", "item": fields}


def test_a_plain_answer() -> None:
    started, message, finished = parse(fixture("codex_ok.jsonl"))
    assert started == Norm("started", {"harness_session_id": THREAD})
    assert message == Norm("message", {"text": "ok"})
    assert finished.kind == "finished"
    assert (finished.data["ok"], finished.data["result"]) == (True, "ok")
    assert finished.data["usage"] == {
        "input_tokens": 14283,
        "cached_input_tokens": 12160,
        "cache_write_input_tokens": 0,
        "output_tokens": 5,
        "reasoning_output_tokens": 0,
    }


def test_a_command_that_runs() -> None:
    found = feed(
        item("started", id="item_1", type="command_execution", command="ls", status="in_progress"),
        item(
            "completed",
            id="item_1",
            type="command_execution",
            command="ls",
            aggregated_output="README.md\n",
            exit_code=0,
            status="completed",
        ),
    )
    assert found == [
        Norm(
            "tool_call",
            {
                "tool_use_id": "item_1",
                "name": "shell",
                "input": {"command": "ls"},
                "call_digest": digest(["shell", "ls"]),
            },
        ),
        Norm(
            "tool_result",
            {
                "tool_use_id": "item_1",
                "is_error": False,
                "content": "README.md\n",
                "result_digest": digest([False, 0, "README.md\n"]),
            },
        ),
    ]


POWERSHELL = "C:\\\\WINDOWS\\\\System32\\\\WindowsPowerShell\\\\v1.0\\\\powershell.exe"


@pytest.mark.parametrize(
    ("whole", "said"),
    [
        # Recorded with Codex 0.180.0, on a Mac and on Windows.
        ("/bin/zsh -lc 'ls -la'", {"command": "ls -la", "shell": "zsh"}),
        (
            f"\"{POWERSHELL}\" -Command 'Get-Content README.md; Get-ChildItem -Name'",
            {"command": "Get-Content README.md; Get-ChildItem -Name", "shell": "powershell"},
        ),
        (
            f'"{POWERSHELL}" -Command "Set-Content ..\\\\outside.txt x"',
            {"command": "Set-Content ..\\outside.txt x", "shell": "powershell"},
        ),
        # Written by hand, after Codex's source.
        (
            "/usr/bin/bash -c 'echo '\"it's\"' $HOME'",
            {"command": "echo it's $HOME", "shell": "bash"},
        ),
        (
            '"C:\\\\Program Files\\\\PowerShell\\\\7\\\\pwsh.exe" -NoProfile -Command ls',
            {"command": "ls", "shell": "pwsh"},
        ),
        ('"C:\\\\Windows\\\\System32\\\\cmd.exe" /c dir', {"command": "dir", "shell": "cmd"}),
    ],
)
def test_a_command_is_said_without_the_shell_codex_gave_it_to(
    whole: str, said: dict[str, str]
) -> None:
    [call] = feed(item("started", id="i1", type="command_execution", command=whole))
    assert call.data["input"] == said
    assert call.data["call_digest"] == digest(["shell", whole]), "counted by all of it"


@pytest.mark.parametrize(
    "whole",
    [
        "/tmp/bin/zsh -lc ls",  # a program that only has the name of a shell
        "zsh -lc ls",
        '"D:\\\\Windows\\\\System32\\\\cmd.exe" /c dir',
        "/bin/zsh -lc ls extra",
        "/bin/zsh -xlc ls",
        "/bin/zsh -lc 'ls",
        "/bin/zsh",
        "make install",
        "",
    ],
)
def test_a_command_with_any_other_program_before_it_is_said_whole(whole: str) -> None:
    [call] = feed(item("started", id="i1", type="command_execution", command=whole))
    assert call.data["input"] == {"command": whole}


def test_a_command_that_fails() -> None:
    found = feed(
        item(
            "completed",
            id="item_1",
            type="command_execution",
            command="false",
            aggregated_output="",
            exit_code=1,
            status="failed",
        )
    )
    assert [norm.kind for norm in found] == ["tool_call", "tool_result"]
    assert found[1].data["is_error"] is True


def test_a_command_codex_declines_becomes_a_refusal() -> None:
    found = feed(
        item("started", id="item_1", type="command_execution", command="rm -rf /", status="x"),
        item(
            "completed",
            id="item_1",
            type="command_execution",
            command="rm -rf /",
            status="declined",
        ),
    )
    assert [norm.kind for norm in found] == ["tool_call", "denied"]
    denied = found[1].data
    assert (denied["tool_name"], denied["input"]) == ("shell", {"command": "rm -rf /"})
    assert denied["rule"] is None, "there is no exact rule to offer for a Codex refusal"


def test_other_kinds_of_item() -> None:
    found = feed(
        item("completed", id="i1", type="reasoning", text="thinking it over"),
        item("completed", id="i2", type="todo_list", items=[{"text": "a", "completed": False}]),
        item(
            "completed",
            id="i3",
            type="file_change",
            changes=[{"path": "a.py", "kind": "update"}],
            status="completed",
        ),
        item(
            "completed",
            id="i4",
            type="mcp_tool_call",
            server="files",
            tool="read",
            arguments={"path": "a"},
            status="completed",
        ),
        item("completed", id="i5", type="web_search", query="python asyncio"),
        item("completed", id="i6", type="something_new", text="?"),
    )
    calls = [norm.data for norm in found if norm.kind == "tool_call"]
    assert [call["name"] for call in calls] == ["apply_patch", "mcp__files__read", "web_search"]
    assert calls[0]["input"] == {"changes": [{"path": "a.py", "kind": "update"}]}
    assert "thinking it over" not in json.dumps([norm.data for norm in found])


def test_a_turn_that_fails() -> None:
    found = feed(
        {"type": "thread.started", "thread_id": THREAD},
        {"type": "turn.failed", "error": {"message": "usage limit reached"}},
    )
    assert found[-1] == Norm(
        "finished", {"ok": False, "result": None, "error": "usage limit reached", "usage": {}}
    )


def test_an_error_without_a_finished_turn() -> None:
    found = feed({"type": "error", "message": "stream disconnected"}, returncode=1)
    assert [norm.kind for norm in found] == ["finished"]
    assert found[0].data["error"] == "stream disconnected"
    assert parse("") == [], "with nothing to go on, the runner reports the exit code itself"


def test_lines_that_are_not_events_are_ignored() -> None:
    assert parse('Reading additional input from stdin...\n[1]\n{"type": "turn.started"}') == []


# --------------------------------------------------------------- command line


def test_the_command_line(tmp_path: Path) -> None:
    adapter = CodexAdapter(program="/opt/codex")
    plain = adapter.launch(RunRequest(prompt="do the thing", cwd=tmp_path))
    assert plain.argv == ["/opt/codex", "exec", "--json", "--sandbox", "read-only", *HERE, "-"], (
        "the sandbox is always named, so the user's Codex settings cannot widen it"
    )
    assert plain.stdin_text == "do the thing"

    writing = adapter.launch(
        RunRequest(
            prompt="x", cwd=tmp_path, model="gpt-5.2-codex", allow_tools=("workspace-write",)
        )
    )
    assert writing.argv == [
        "/opt/codex",
        "exec",
        "--json",
        "--sandbox",
        "workspace-write",
        *HERE,
        "--model",
        "gpt-5.2-codex",
        "-",
    ]

    resumed = adapter.launch(
        RunRequest(prompt="x", cwd=tmp_path, allow_tools=("workspace-write",), resume_id=THREAD)
    )
    assert resumed.argv == [
        "/opt/codex",
        "exec",
        "resume",
        "--json",
        "-c",
        'sandbox_mode="workspace-write"',
        *HERE,
        THREAD,
        "-",
    ]
    follow_up = adapter.launch(RunRequest(prompt="x", cwd=tmp_path, resume_id=THREAD))
    assert follow_up.argv == [
        "/opt/codex",
        "exec",
        "resume",
        "--json",
        "-c",
        'sandbox_mode="read-only"',
        *HERE,
        THREAD,
        "-",
    ]
    for launch in (plain, writing, resumed, follow_up):
        assert not any(word in " ".join(launch.argv) for word in FORBIDDEN)


def test_on_windows_every_run_names_which_sandbox_too(tmp_path: Path, on_windows: None) -> None:
    adapter = CodexAdapter(program="/opt/codex")
    asked = [
        RunRequest("x", tmp_path),
        RunRequest("x", tmp_path, allow_tools=("workspace-write",)),
        RunRequest("x", tmp_path, resume_id=THREAD),
        RunRequest("x", tmp_path, read_only=True, no_tools=True),
    ]
    for request in asked:
        argv = adapter.launch(request).argv
        at = argv.index(ON_WINDOWS[1]) - 1
        assert argv[at : at + 4] == ON_WINDOWS
        assert argv.count("-c") == len({word for word in argv if "=" in word}), "each named once"
        assert not any(word in " ".join(argv) for word in FORBIDDEN)


def test_a_run_that_only_reads_starts_no_helpers_and_searches_nothing(tmp_path: Path) -> None:
    def settings(**options: Any) -> list[str]:
        argv = CodexAdapter(program="/opt/codex").launch(RunRequest("x", tmp_path, **options)).argv
        assert argv[-1] == "-" and not any(word in " ".join(argv) for word in FORBIDDEN)
        given = [argv[at + 1] for at, word in enumerate(argv) if word == "-c"]
        return [setting for setting in given if setting not in HERE]

    reading = ["agents.enabled=false", "features.multi_agent_v2=false", 'web_search="disabled"']
    assert settings(read_only=True) == reading
    assert settings(read_only=True, no_tools=True) == [
        *reading,
        "features.shell_tool=false",
        "features.unified_exec=false",
    ]
    # A planner's conversation goes on through a resume, and stays as narrow.
    assert settings(read_only=True, resume_id=THREAD) == ['sandbox_mode="read-only"', *reading]
    assert settings() == [], "a worker keeps what the person configured"


@pytest.mark.parametrize("rule", ["danger-full-access", "Bash(ls)", "read-only"])
def test_only_workspace_write_can_be_allowed(tmp_path: Path, rule: str) -> None:
    with pytest.raises(ElamError, match="codex takes one allow rule"):
        CodexAdapter().launch(RunRequest(prompt="x", cwd=tmp_path, allow_tools=(rule,)))


# ------------------------------------------------------------------ detection


def test_detection(tmp_path: Path) -> None:
    fake = FakeAgent(
        tmp_path / "bin",
        "codex",
        [SET_UP, {"stdout": "codex-cli 9.9.9\n"}, {"stderr": "Logged in using ChatGPT\n"}],
    )
    info = CodexAdapter(program=str(fake.path)).detect()
    assert (info.installed, info.signed_in, info.version) == (True, True, "9.9.9")
    assert info.note == "signed in with a ChatGPT plan"
    asked = [call["argv"] for call in fake.calls if "doctor" not in call["argv"]]
    assert asked == [["--version"], ["login", "status"]]

    signed_out = FakeAgent(
        tmp_path / "bin2", "codex", [{"stdout": "codex-cli 9.9.9\n"}, {"exit": 1}]
    )
    assert CodexAdapter(program=str(signed_out.path)).detect().signed_in is False
    assert CodexAdapter(program=str(tmp_path / "none" / "codex")).detect().installed is False


# ------------------------------------------------- its own sandbox, on Windows

NOT_SET_UP = "Codex's own Windows sandbox is not set up"


@pytest.mark.parametrize(
    ("report", "reason"),
    [
        (doctor(), None),
        (doctor(status="warning"), None),
        (doctor(state="incomplete", status="warning"), NOT_SET_UP),
        (doctor(state="failed", status="fail"), NOT_SET_UP),
        (doctor(kind="disabled", state=None), NOT_SET_UP),
        (doctor(kind="<redacted>", state=None), NOT_SET_UP),
        (doctor(kind="mxc", state=None), NOT_SET_UP),
        (
            doctor(
                status="fail",
                issues=[
                    {"severity": "warning", "cause": "something small"},
                    {"severity": "fail", "cause": "a Windows sandbox account is locked"},
                ],
            ),
            "cannot be used: a Windows sandbox account is locked",
        ),
        (doctor(status="fail"), "cannot be used: its own check of it fails"),
        ("", "Codex does not say whether"),
        ("error: unrecognized subcommand 'doctor'", "Codex does not say whether"),
        ('{"checks": {}}', "Codex does not say whether"),
        ('{"checks": {"sandbox.helpers": {"details": []}}}', "Codex does not say whether"),
        ("[]", "Codex does not say whether"),
    ],
)
def test_a_run_starts_on_windows_only_once_codex_says_its_sandbox_is_set_up(
    tmp_path: Path, on_windows: None, report: str, reason: str | None
) -> None:
    script = [{"when": "doctor", "stdout": report, "stderr": "WARN: not part of it\n"}, {}]
    fake = FakeAgent(tmp_path / "bin", "codex", script)
    blocked = CodexAdapter(program=str(fake.path)).blocked()
    if reason is None:
        assert blocked is None
    else:
        assert blocked is not None and reason in blocked
    # It is asked about the sandbox a run would name, not about the one in its settings.
    assert [call["argv"] for call in fake.calls] == [[*ON_WINDOWS, "doctor", "--json"]]


def test_codexs_yes_is_kept_for_a_while_and_its_no_is_not(
    tmp_path: Path, on_windows: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeAgent(tmp_path / "bin", "codex", [{"stdout": doctor(state="incomplete")}, SET_UP])
    script = tmp_path / "bin" / "script.json"
    adapter = CodexAdapter(program=str(fake.path))
    script.write_text(json.dumps([{"stdout": doctor(state="incomplete")}]))
    assert adapter.blocked() and adapter.blocked()
    assert len(fake.calls) == 2, "asked again, so that setting it up is noticed at once"
    script.write_text(json.dumps([{"stdout": doctor()}]))
    assert adapter.blocked() is None and adapter.blocked() is None
    assert len(fake.calls) == 3
    monkeypatch.setattr(codex_cli, "SET_UP_SECONDS", 0.0)
    adapter = CodexAdapter(program=str(fake.path))
    assert adapter.blocked() is None and adapter.blocked() is None
    assert len(fake.calls) == 5


def test_other_systems_ask_nothing_about_the_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeAgent(tmp_path / "bin", "codex", [{"stdout": ""}])
    here = SimpleNamespace(WINDOWS=False, command=lambda name: system.command(name))
    monkeypatch.setattr(codex_cli, "system", here)
    assert CodexAdapter(program=str(fake.path)).blocked() is None and fake.calls == []


def test_a_missing_sandbox_is_part_of_what_is_detected(tmp_path: Path, on_windows: None) -> None:
    script = [{"stdout": "codex-cli 9.9.9\n"}, {"stdout": "Logged in using ChatGPT\n"}]
    missing = {"when": "doctor", "stdout": doctor(state="incomplete")}
    fake = FakeAgent(tmp_path / "bin", "codex", [missing, *script])
    info = CodexAdapter(program=str(fake.path)).detect()
    assert info.signed_in is True and info.blocked and info.blocked.startswith(NOT_SET_UP)
    assert info.note == f"signed in with a ChatGPT plan. {info.blocked}"
    fine = CodexAdapter(program=str(FakeAgent(tmp_path / "b", "codex", [SET_UP, *script]).path))
    assert (fine.detect().blocked, fine.detect().note) == (None, "signed in with a ChatGPT plan")


@pytest.mark.anyio
async def test_a_run_without_that_sandbox_fails_before_codex_starts(
    tmp_path: Path, work: Path, repo: Path, on_windows: None
) -> None:
    missing = {"when": "doctor", "stdout": doctor(state="incomplete")}
    turns = [{"stdout": fixture("codex_ok.jsonl")}]
    fake = FakeAgent(tmp_path / "bin", "codex", [missing, *turns])
    store = EventStore(":memory:")
    state = State()
    store.subscribe(state.apply)
    adapters = {"codex": CodexAdapter(program=str(fake.path))}
    manager = SessionManager(
        store, state, adapters, allowed_roots=[work], objects=tmp_path / "objects", kill_after=0.3
    )
    first = manager.start(harness="codex", prompt="say ok", cwd=repo)
    await asyncio.wait_for(manager.wait(first), 30)
    assert state.sessions[first].status == "failed"
    [item] = state.open_inbox()
    assert item.kind == "failed" and NOT_SET_UP in item.detail
    assert [call["argv"][-2:] for call in fake.calls] == [["doctor", "--json"]], "nothing else ran"

    # Set up since: the next run goes through.
    (tmp_path / "bin" / "script.json").write_text(json.dumps([SET_UP, *turns]))
    second = manager.start(harness="codex", prompt="say ok", cwd=repo)
    await asyncio.wait_for(manager.wait(second), 30)
    assert state.sessions[second].status == "finished"


# ------------------------------------------------------------- whole sessions


@pytest.mark.anyio
async def test_a_session_and_its_continuation(tmp_path: Path, work: Path, repo: Path) -> None:
    fake = FakeAgent(
        tmp_path / "bin",
        "codex",
        [
            SET_UP,
            {
                "stdout": fixture("codex_ok.jsonl"),
                "stderr": "Reading additional input from stdin...\n",
            },
        ],
    )
    store = EventStore(":memory:")
    state = State()
    store.subscribe(state.apply)
    adapters = {"codex": CodexAdapter(program=str(fake.path))}
    manager = SessionManager(
        store, state, adapters, allowed_roots=[work], objects=tmp_path / "objects", kill_after=0.3
    )

    first = manager.start(harness="codex", prompt="say ok", cwd=repo)
    await asyncio.wait_for(manager.wait(first), 30)
    session = state.sessions[first]
    assert (session.status, session.result, session.harness_session_id) == (
        "finished",
        "ok",
        THREAD,
    )
    assert state.open_inbox() == []

    with pytest.raises(ElamError, match="codex takes one allow rule"):
        manager.continue_session(first, "more", extra_allow=["Bash(ls)"])
    assert len(state.sessions) == 1, "a refused request must not start a session"

    second = manager.continue_session(first, "now edit", extra_allow=["workspace-write"])
    await asyncio.wait_for(manager.wait(second), 30)
    assert state.sessions[second].status == "finished"
    runs = [call for call in fake.calls if call["argv"][0] == "exec"]
    assert [call["argv"] for call in runs] == [
        ["exec", "--json", "--sandbox", "read-only", *HERE, "-"],
        ["exec", "resume", "--json", "-c", 'sandbox_mode="workspace-write"', *HERE, THREAD, "-"],
    ]
    assert [call["stdin"] for call in runs] == ["say ok", "now edit"]
    # Each start also asks the two status commands how the run is connected.
    others = [call["argv"] for call in fake.calls if call["argv"][0] != "exec"]
    asked = sorted(argv for argv in others if "doctor" not in argv)
    assert len(others) - len(asked) == (1 if system.WINDOWS else 0), "and on Windows its sandbox"
    assert asked == [["--version"], ["--version"], ["login", "status"], ["login", "status"]]
    # This stand-in's status says nothing about a plan or a key: billing is not known.
    assert session.billing is None and session.billing_source is None


# -------------------------------------------------- each call, from the session log
#
# The log lines below are written by hand in the shape Codex 0.171.0 writes them
# ($CODEX_HOME/sessions/YYYY/MM/DD/rollout-<time>-<thread>.jsonl), checked against real logs.

HELPER = "00000000-0000-4000-8000-000000000002"
NESTED = "00000000-0000-4000-8000-000000000003"
STRANGER = "00000000-0000-4000-8000-000000000009"
ASTRA = "gpt-6.3-astra"


def _stamp(moment: float) -> str:
    return datetime.fromtimestamp(moment, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _log(home: Path, thread: str, parent: str | None = None, name: str = "15-00-00") -> Path:
    folder = home / "sessions" / "2026" / "12" / "23"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"rollout-2026-12-23T{name}-{thread}.jsonl"
    meta: dict[str, Any] = {"id": thread}
    if parent is not None:
        meta["parent_thread_id"] = parent
    _write(path, {"timestamp": _stamp(time.time()), "type": "session_meta", "payload": meta})
    return path


def _write(path: Path, *lines: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as handle:
        for line in lines:
            handle.write(json.dumps(line) + "\n")


def _counts(whole: int, cached: int, output: int, written: int = 0) -> dict[str, int]:
    """Codex's counts for one response: its input count holds the cached and written ones."""
    return {
        "input_tokens": whole,
        "cached_input_tokens": cached,
        "cache_write_input_tokens": written,
        "output_tokens": output,
        "reasoning_output_tokens": 0,
        "total_tokens": whole + output,
    }


def _record(
    response: str, model: str | None, counts: dict[str, Any], ago: float = 0
) -> dict[str, Any]:
    payload: dict[str, Any] = {"response_id": response, "usage": counts}
    if model is not None:
        payload["model"] = model
    return {
        "timestamp": _stamp(time.time() - ago),
        "type": "token_usage_record",
        "payload": payload,
    }


def _review(response: str, model: str, counts: dict[str, int]) -> dict[str, Any]:
    payload = {
        "type": "raw_response_completed",
        "response_id": response,
        "guardian": {"model": model},
        "token_usage": counts,
    }
    return {"timestamp": _stamp(time.time()), "type": "event_msg", "payload": payload}


def _settings(tier: str | None, ago: float = 0, model: str | None = None) -> dict[str, Any]:
    settings = {"service_tier": tier, **({"model": model} if model else {})}
    payload = {"type": "thread_settings_applied", "thread_settings": settings}
    return {"timestamp": _stamp(time.time() - ago), "type": "event_msg", "payload": payload}


def _turn(home: Path, during: Callable[[], None], turn: dict[str, Any] | None = None) -> list[Norm]:
    """One run of a thread: `during` writes the log while the turn is under way."""
    parser = CodexParser(home)
    time.sleep(0.005)  # a log's times are to the millisecond
    found = parser.feed(json.dumps({"type": "thread.started", "thread_id": THREAD}))
    during()
    found += parser.feed(json.dumps(item("completed", id="m", type="agent_message", text="ok")))
    usage = {"input_tokens": 1500, "cached_input_tokens": 1000, "output_tokens": 30}
    found += parser.feed(json.dumps({"type": "turn.completed", "usage": turn or usage}))
    return found + parser.close(0, "")


def _calls(found: list[Norm]) -> list[dict[str, Any]]:
    return [norm.data for norm in found if norm.kind == "usage"]


def test_each_call_is_read_from_the_session_log_before_the_turn_finishes(tmp_path: Path) -> None:
    home = tmp_path / "codex-home"

    def during() -> None:
        log = _log(home, THREAD)
        _write(log, _settings("default"), _record("r1", ASTRA, _counts(1500, 1000, 30)))
        _write(log, _record("r2", ASTRA, _counts(2000, 1400, 12, written=100)))

    found = _turn(home, during)
    assert [norm.kind for norm in found] == ["started", "usage", "usage", "message", "finished"]
    first, second = _calls(found)
    assert first == {
        "message_id": "r1",
        "model": ASTRA,
        "input_tokens": 500,  # what was not cached
        "output_tokens": 30,
        "cache_read_input_tokens": 1000,
        "cache_creation_input_tokens": 0,
        "cache_creation_5m_input_tokens": None,
        "cache_creation_1h_input_tokens": None,
        "speed": None,
        "service_tier": "default",
        "final": True,
    }
    # 500 in at $8, 1,000 cached at $0.40 and 30 out at $40 a million.
    assert pricing.estimate(ASTRA, first) == pytest.approx(0.0056)
    # A written token costs the 30-minute write price, $10, and is not also plain input.
    assert (second["input_tokens"], second["cache_creation_input_tokens"]) == (500, 100)
    assert pricing.estimate(ASTRA, second) == pytest.approx(0.00604)
    assert found[-1].data["ok"] is True


def test_a_resumed_thread_counts_only_this_runs_calls_at_its_newest_tier(tmp_path: Path) -> None:
    home = tmp_path / "codex-home"
    log = _log(home, THREAD)
    _write(log, _settings("fast", ago=600), _record("old", ASTRA, _counts(9, 0, 9), ago=600))

    def during() -> None:
        _write(log, _record("r1", ASTRA, _counts(10, 0, 1)))
        _write(log, _settings("default"), _record("r2", ASTRA, _counts(10, 0, 1)))

    first, second = _calls(_turn(home, during))
    assert (first["message_id"], first["service_tier"]) == ("r1", "fast")
    assert pricing.estimate(ASTRA, first) is None, "fast mode has prices of its own"
    assert (second["message_id"], second["service_tier"]) == ("r2", "default")
    assert pricing.estimate(ASTRA, second) is not None


def test_helper_agents_calls_count_and_other_sessions_do_not(tmp_path: Path) -> None:
    home = tmp_path / "codex-home"

    def during() -> None:
        _write(_log(home, THREAD), _record("main", ASTRA, _counts(10, 0, 1)))
        _write(_log(home, HELPER, THREAD, "15-00-05"), _record("helper", ASTRA, _counts(10, 0, 1)))
        nested = _log(home, NESTED, HELPER, "15-00-09")
        _write(nested, _record("nested", "gpt-6.2-sol", _counts(10, 0, 1)))
        _write(_log(home, STRANGER, None, "15-00-07"), _record("other", ASTRA, _counts(10, 0, 1)))

    calls = _calls(_turn(home, during))
    assert sorted(call["message_id"] for call in calls) == ["helper", "main", "nested"]


def test_a_record_with_no_model_takes_the_model_its_thread_was_set_to(tmp_path: Path) -> None:
    """Codex 0.171.0 leaves the model out of a record for a provider that is not OpenAI's;
    a helper agent's thread has settings of its own."""
    home = tmp_path / "codex-home"
    counts = _counts(10, 0, 1)

    def during() -> None:
        main = _log(home, THREAD)
        _write(main, _settings("default", model=ASTRA), _record("main", None, counts))
        helper = _log(home, HELPER, THREAD, "15-00-05")
        _write(helper, _settings("default", model="gpt-6.2-sol"), _record("helper", None, counts))

    calls = {call["message_id"]: call["model"] for call in _calls(_turn(home, during))}
    assert calls == {"main": ASTRA, "helper": "gpt-6.2-sol"}


def test_the_reviewers_calls_count_once_each(tmp_path: Path) -> None:
    home = tmp_path / "codex-home"
    counts = _counts(300, 0, 20)

    def during() -> None:
        log = _log(home, THREAD)
        _write(log, _review("g1", "gpt-5.6-luna", counts))  # some reviews have no record
        _write(
            log,
            _review("g2", "codex-auto-review", counts),
            _record("g2", "codex-auto-review", counts),
        )

    calls = _calls(_turn(home, during))
    assert [(call["message_id"], call["model"]) for call in calls] == [
        ("g1", "gpt-5.6-luna"),
        ("g2", "codex-auto-review"),
    ]
    assert pricing.estimate("gpt-5.6-luna", calls[0]) == pytest.approx(0.000084)
    assert pricing.estimate("codex-auto-review", calls[1]) is None  # not on any price list


def test_counts_that_do_not_add_up_are_a_call_with_no_estimate(tmp_path: Path) -> None:
    home = tmp_path / "codex-home"
    odd = _counts(10, 20, 1)  # more cached than came in

    def during() -> None:
        _write(
            _log(home, THREAD),
            _record("odd", ASTRA, odd),
            _record("bad", ASTRA, {"input_tokens": True}),
        )

    calls = _calls(_turn(home, during))
    assert [call["input_tokens"] for call in calls] == [None, None]
    assert [pricing.estimate(ASTRA, call) for call in calls] == [None, None]


def test_long_lines_and_half_written_ones(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(codex_cli, "READ_BYTES", 64)
    monkeypatch.setattr(codex_cli, "LONGEST_LINE", 400)
    home = tmp_path / "codex-home"
    log = _log(home, THREAD)
    calls = CallLog(home, time.time() - 1)
    calls.follow(THREAD)
    output = {"type": "function_call_output", "output": '"token_usage_record" ' + "x" * 2000}
    _write(log, {"timestamp": _stamp(time.time()), "type": "response_item", "payload": output})
    _write(log, _record("r1", ASTRA, _counts(10, 0, 1)))
    half = json.dumps(_record("r2", ASTRA, _counts(10, 0, 1))) + "\n"
    with log.open("a", encoding="utf-8") as handle:
        handle.write(half[:40])
    assert [norm.data["message_id"] for norm in calls.read(force=True)] == ["r1"]
    with log.open("a", encoding="utf-8") as handle:
        handle.write(half[40:])
    assert [norm.data["message_id"] for norm in calls.read(force=True)] == ["r2"]
    assert calls.read(force=True) == []


def test_the_turns_own_count_keeps_what_was_written_to_the_cache(tmp_path: Path) -> None:
    turn = {
        "input_tokens": 100,
        "cached_input_tokens": 0,
        "cache_write_input_tokens": 40,
        "output_tokens": 2,
    }
    found = _turn(tmp_path / "codex-home", lambda: None, turn)
    assert found[-1].data["usage"] == turn
    assert _calls(found) == [], "no log, no calls: never a made-up one"


def test_codex_takes_no_call_approved_once(tmp_path: Path) -> None:
    request = RunRequest(
        prompt="x", cwd=tmp_path, once=(("mcp__mail__send", "0" * 64),), once_dir=tmp_path
    )
    with pytest.raises(ElamError, match="approved once"):
        CodexAdapter().launch(request)
