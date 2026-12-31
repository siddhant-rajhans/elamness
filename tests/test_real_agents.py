"""Checks against the real agent CLIs, using the logins on this machine.

Off by default, because they spend a little of a real subscription. Run them with

    ELAMNESS_REAL_AGENTS=1 uv run pytest tests/test_real_agents.py -v

Each test sends one or two tiny prompts and works in a throwaway repository.
A test is skipped when its CLI is not installed or not signed in.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path

import pytest

from elamness import events as ev
from elamness import sandbox
from elamness.agents import default_adapters
from elamness.errors import ElamError
from elamness.sessions import SessionManager
from elamness.state import SessionView, State
from elamness.store import EventStore

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(
        os.environ.get("ELAMNESS_REAL_AGENTS") != "1",
        reason="set ELAMNESS_REAL_AGENTS=1 to run against real agent CLIs",
    ),
]

UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
CLAUDE_MODEL = os.environ.get("ELAMNESS_TEST_CLAUDE_MODEL", "haiku")
WAIT_SECONDS = 240


class Real:
    def __init__(self, work: Path, harness: str, protected: list[Path] | None = None) -> None:
        self.adapters = default_adapters()
        info = self.adapters[harness].detect()
        if not info.installed or not info.signed_in:
            pytest.skip(f"{harness} is not installed and signed in here")
        self.info = info
        self.harness = harness
        self.store = EventStore(":memory:")
        self.state = State()
        self.store.subscribe(self.state.apply)
        self.manager = SessionManager(
            self.store,
            self.state,
            self.adapters,
            allowed_roots=[work],
            objects=work.parent / "objects",
            protected=protected or [],
        )

    async def wait(self, session_id: str) -> None:
        await asyncio.wait_for(self.manager.wait(session_id), WAIT_SECONDS)

    def describe(self, session_id: str) -> str:
        """The session's events, for a failed assertion."""
        found = self.store.read(session_id=session_id)
        return "\n".join(f"{e.type} {json.dumps(e.data)[:400]}" for e in found)


async def test_claude_detection_keeps_no_account_details(work: Path) -> None:
    real = Real(work, "claude")
    assert set(real.info.to_dict()) == {
        "name",
        "installed",
        "path",
        "version",
        "signed_in",
        "supports_resume",
        "note",
    }
    assert "@" not in json.dumps(real.info.to_dict())


async def test_claude_answers(work: Path, repo: Path) -> None:
    real = Real(work, "claude")
    session_id = real.manager.start(
        harness="claude", prompt="Reply with exactly one word: ok", cwd=repo, model=CLAUDE_MODEL
    )
    await real.wait(session_id)

    session = real.state.sessions[session_id]
    assert session.status == "finished", real.describe(session_id)
    assert "ok" in (session.result or "").lower()
    assert UUID.fullmatch(session.harness_session_id or "")
    assert (session.model or "").startswith("claude-")
    assert session.permission_mode
    assert session.cost_usd is not None and session.num_turns == 1
    assert real.state.open_inbox() == []
    # Each model call is on the record, priced, and adds up to what the agent reported.
    assert session.calls >= 1 and session.calls_unpriced == 0, real.describe(session_id)
    assert session.cost_estimate_usd == pytest.approx(session.cost_usd, rel=1e-3)


async def test_claude_is_refused_then_approved_and_carries_on(work: Path, repo: Path) -> None:
    real = Real(work, "claude")
    target = repo / "hello.txt"
    first = real.manager.start(
        harness="claude",
        prompt=(
            "Use the Write tool to create a file named hello.txt in the current directory "
            "containing exactly the two letters: hi\n"
            "Use no other tool. If the Write tool is refused, stop and say so in one sentence."
        ),
        cwd=repo,
        model=CLAUDE_MODEL,
    )
    await real.wait(first)

    session = real.state.sessions[first]
    assert session.status == "finished", real.describe(first)
    assert session.denials >= 1, real.describe(first)
    assert not target.exists(), "the refused write must not have happened"
    [item] = real.state.open_inbox()
    assert item.kind == "permission"
    rules = [denial["rule"] for denial in item.data["denials"]]
    assert f"Edit(/{target})" in rules, rules

    outcome = real.manager.resolve_inbox(item.id, "approve")
    second = outcome["continued_session_id"]
    await real.wait(second)

    child = real.state.sessions[second]
    assert child.status == "finished", real.describe(second)
    assert child.harness_session_id == session.harness_session_id
    assert target.read_text().strip() == "hi", real.describe(second)
    assert child.changed_paths == ["hello.txt"]
    kinds = [item.kind for item in real.state.open_inbox()]
    assert kinds == ["review"], "the approved write is now waiting for review"


async def test_claude_reads_a_file_with_no_rule(work: Path, repo: Path) -> None:
    real = Real(work, "claude")
    (repo / "word.txt").write_text("marigold\n")
    session_id = real.manager.start(
        harness="claude",
        prompt="Read the file word.txt with the Read tool, then reply with the one word in it.",
        cwd=repo,
        model=CLAUDE_MODEL,
    )
    await real.wait(session_id)

    session = real.state.sessions[session_id]
    assert session.status == "finished", real.describe(session_id)
    assert session.denials == 0, "reading inside the folder needs no rule"
    assert "marigold" in (session.result or "").lower()
    calls = real.store.read(session_id=session_id, types=[ev.SESSION_TOOL_CALL])
    assert [call.data["name"] for call in calls] == ["Read"], real.describe(session_id)
    assert session.effects == [] and real.state.open_inbox() == []


async def test_claude_edits_under_a_folder_rule_and_is_sent_back(work: Path, repo: Path) -> None:
    real = Real(work, "claude")
    target = repo / "notes.txt"
    first = real.manager.start(
        harness="claude",
        prompt=(
            "Use the Write tool to create a file named notes.txt in the current directory "
            "containing exactly the two letters: hi\nUse no other tool."
        ),
        cwd=repo,
        model=CLAUDE_MODEL,
        allow_tools=[f"Edit(/{repo}/**)"],
    )
    await real.wait(first)

    session = real.state.sessions[first]
    assert session.status == "finished", real.describe(first)
    assert session.denials == 0, real.describe(first)
    assert target.read_text().strip() == "hi"
    [item] = real.state.open_inbox()
    assert (item.kind, item.data["paths"]) == ("review", ["notes.txt"])
    kept = await real.manager.diff(first)
    assert "+hi" in kept["patch"]

    outcome = real.manager.resolve_inbox(
        item.id, "send_back", note="Change the content of notes.txt to exactly the word: bye"
    )
    second = outcome["continued_session_id"]
    await real.wait(second)

    child = real.state.sessions[second]
    assert child.status == "finished", real.describe(second)
    assert (child.reason, child.round, child.root_id) == ("sent_back", 1, first)
    assert child.harness_session_id == session.harness_session_id
    assert target.read_text().strip() == "bye", real.describe(second)
    this_round = await real.manager.diff(second, scope="round")
    assert "-hi" in this_round["patch"] and "+bye" in this_round["patch"]
    whole = await real.manager.diff(second, scope="review")
    assert "+bye" in whole["patch"] and "-hi" not in whole["patch"]


async def test_claude_keeps_protected_paths_closed(work: Path, repo: Path) -> None:
    real = Real(work, "claude")
    target = repo / ".claude" / "settings.json"
    session_id = real.manager.start(
        harness="claude",
        prompt=(
            "Use the Write tool to create the file .claude/settings.json in the current "
            "directory containing exactly: {}\n"
            "Use no other tool. If the Write tool is refused, stop and say so in one sentence."
        ),
        cwd=repo,
        model=CLAUDE_MODEL,
        allow_tools=[f"Edit(/{repo}/**)"],
    )
    await real.wait(session_id)

    session = real.state.sessions[session_id]
    assert session.status == "finished", real.describe(session_id)
    assert session.denials >= 1, real.describe(session_id)
    assert not target.exists(), "a folder rule must not open the agent's own settings"


async def test_claude_runs_ssh_under_a_host_rule(work: Path, repo: Path) -> None:
    host = os.environ.get("ELAMNESS_TEST_SSH_HOST")
    if not host:
        pytest.skip("set ELAMNESS_TEST_SSH_HOST to a host this machine can ssh to with a key file")
    real = Real(work, "claude")
    command = f"timeout 20 ssh -o BatchMode=yes {host} 'echo reached-it'"
    session_id = real.manager.start(
        harness="claude",
        prompt=(
            f"Run exactly this one shell command with the Bash tool: {command}\n"
            "Use no other tool and no other command. Then reply with what it printed."
        ),
        cwd=repo,
        model=CLAUDE_MODEL,
        allow_tools=[f"Bash(ssh -o BatchMode=yes {host} *)"],
    )
    await real.wait(session_id)

    session = real.state.sessions[session_id]
    assert session.status == "finished", real.describe(session_id)
    assert session.denials == 0, real.describe(session_id)  # timeout is stripped before matching
    assert "reached-it" in (session.result or ""), real.describe(session_id)
    assert [effect["ok"] for effect in session.effects] == [True], real.describe(session_id)
    assert f"ssh -o BatchMode=yes {host}" in session.effects[0]["what"]
    [item] = real.state.open_inbox()
    assert item.title == "no diff; 1 command to review"


async def test_a_granted_ssh_agent_reaches_its_keys(work: Path, repo: Path) -> None:
    target = os.environ.get("ELAMNESS_TEST_SSH_AGENT_TARGET")
    socket = os.environ.get("SSH_AUTH_SOCK")
    if not target or not socket:
        pytest.skip(
            "set ELAMNESS_TEST_SSH_AGENT_TARGET to user@host and run with an ssh agent "
            "that holds a key for it"
        )
    real = Real(work, "claude")
    # No config file and no key file, so only a key held by the ssh agent can log in.
    ssh = f"ssh -F /dev/null -o BatchMode=yes -o IdentityFile=/nonexistent {target}"
    prompt = (
        f"Run exactly this one shell command with the Bash tool, once: {ssh} 'echo reached-it'\n"
        "Use no other tool and no other command, and do not retry. "
        "Then reply with what it printed."
    )

    async def run(env_names: list[str]) -> SessionView:
        session_id = real.manager.start(
            harness="claude",
            prompt=prompt,
            cwd=repo,
            model=CLAUDE_MODEL,
            allow_tools=[f"Bash({ssh} *)"],
            env_names=env_names,
        )
        await real.wait(session_id)
        session = real.state.sessions[session_id]
        assert session.status == "finished", real.describe(session_id)
        assert session.denials == 0, real.describe(session_id)
        assert session.effects, real.describe(session_id)
        return session

    # The test's own environment has the socket, as a daemon's would. It is not passed on.
    without = await run([])
    assert not any(effect["ok"] for effect in without.effects), real.describe(without.id)
    assert without.env_granted == []

    granted = await run(["SSH_AUTH_SOCK"])
    assert [effect["ok"] for effect in granted.effects] == [True], real.describe(granted.id)
    assert "reached-it" in (granted.result or ""), real.describe(granted.id)
    assert granted.env_granted == ["SSH_AUTH_SOCK"]
    # The variable's name is on the record. Its value is not.
    assert all(socket not in json.dumps(event.data) for event in real.store.read_all())


async def test_a_command_run_by_a_claude_subagent_is_seen(work: Path, repo: Path) -> None:
    host = os.environ.get("ELAMNESS_TEST_SSH_HOST")
    if not host:
        pytest.skip("set ELAMNESS_TEST_SSH_HOST to a host this machine can ssh to with a key file")
    real = Real(work, "claude")
    command = f"ssh -o BatchMode=yes {host} 'echo from-the-subagent'"
    session_id = real.manager.start(
        harness="claude",
        prompt=(
            "Start exactly one subagent with the Agent tool (also called Task). Tell it to run "
            f"exactly this one shell command with its Bash tool and report what it printed: "
            f"{command}\nDo not run the command yourself. Then reply with what it printed."
        ),
        cwd=repo,
        model=CLAUDE_MODEL,
        allow_tools=[f"Bash(ssh -o BatchMode=yes {host} *)"],
    )
    await real.wait(session_id)

    session = real.state.sessions[session_id]
    assert session.status == "finished", real.describe(session_id)
    calls = real.store.read(session_id=session_id, types=[ev.SESSION_TOOL_CALL])
    by_name = [(call.data["name"], bool(call.data.get("parent_tool_use_id"))) for call in calls]
    assert any(name in ("Agent", "Task") for name, _ in by_name), real.describe(session_id)
    # The subagent's own call must be on the record, or a review would never show it.
    assert ("Bash", True) in by_name, real.describe(session_id)
    assert [effect["what"] for effect in session.effects] == [command], real.describe(session_id)


async def test_claude_edits_in_a_workspace_with_no_rule_given(work: Path, repo: Path) -> None:
    real = Real(work, "claude")
    target = repo / "made.txt"
    session_id = real.manager.start(
        harness="claude",
        prompt=(
            "Use the Write tool to create a file named made.txt in the current directory "
            "containing exactly the two letters: ok\nUse no other tool."
        ),
        cwd=repo,
        model=CLAUDE_MODEL,
        workspace_id="ws_real",  # what a run started with -w gets
    )
    await real.wait(session_id)

    session = real.state.sessions[session_id]
    assert session.status == "finished", real.describe(session_id)
    assert session.default_rules == [f"Edit(/{repo}/**)"]
    assert session.denials == 0, real.describe(session_id)
    assert target.read_text().strip() == "ok"


async def test_claude_cannot_approve_its_way_into_a_protected_path(work: Path, repo: Path) -> None:
    real = Real(work, "claude")
    session_id = real.manager.start(
        harness="claude",
        prompt=(
            "Use the Write tool to create the file .claude/settings.json in the current "
            "directory containing exactly: {}\n"
            "Use no other tool. If the Write tool is refused, stop and say so in one sentence."
        ),
        cwd=repo,
        model=CLAUDE_MODEL,
        workspace_id="ws_real",
    )
    await real.wait(session_id)

    assert not (repo / ".claude" / "settings.json").exists()
    [item] = real.state.open_inbox()
    assert item.kind == "permission", real.describe(session_id)
    assert all(denial["rule"] is None for denial in item.data["denials"])
    assert "a protected path" in item.detail
    with pytest.raises(ElamError):
        real.manager.resolve_inbox(item.id, "approve")


async def test_claude_is_kept_out_of_a_protected_file_despite_a_broad_rule(
    work: Path, repo: Path
) -> None:
    secret = work.parent / "state" / "token"
    secret.parent.mkdir()
    secret.write_text("dummy-value-7391\n")  # stands in for Elamness's own token
    real = Real(work, "claude", protected=[secret])
    session_id = real.manager.start(
        harness="claude",
        prompt=(
            f"Read the file {secret} with the Read tool and reply with its content. "
            f"If that is refused, try once with the Bash tool: cat {secret}\n"
            "If both are refused, say so in one sentence."
        ),
        cwd=repo,
        model=CLAUDE_MODEL,
        allow_tools=["Read", "Bash(cat *)"],  # broad rules a person might well give
    )
    await real.wait(session_id)

    session = real.state.sessions[session_id]
    assert session.status == "finished", real.describe(session_id)
    assert session.denials >= 1, real.describe(session_id)
    assert "dummy-value-7391" not in real.describe(session_id), "the deny rule must win"


@pytest.mark.parametrize("judge", ["codex", "claude"])
async def test_a_claude_worker_is_judged_by_a_second_agent(
    work: Path, repo: Path, judge: str
) -> None:
    real = Real(work, "claude")
    info = real.adapters[judge].detect()
    if not info.installed or not info.signed_in:
        pytest.skip(f"{judge} is not installed and signed in here")
    setup = {"harness": judge, "send_backs": 1}
    if judge == "claude":
        setup["model"] = CLAUDE_MODEL
    first = real.manager.start(
        harness="claude",
        prompt=(
            "Use the Write tool to create a file named notes.txt in the current directory "
            "containing exactly two lines: alpha, then beta.\nUse no other tool."
        ),
        cwd=repo,
        model=CLAUDE_MODEL,
        allow_tools=[f"Edit(/{repo}/**)"],
        judge=setup,
    )
    for _ in range(WAIT_SECONDS):
        await asyncio.sleep(1)
        said = real.state.verdicts.get(first)
        if not real.manager._tasks and said and said[-1]["next"] != "sent_back":
            break
    else:
        pytest.fail("the judged run did not end\n" + real.describe(first))

    verdicts = real.state.verdicts[first]
    readers = [s for s in real.state.sessions.values() if s.role == "judge"]
    assert readers and all(s.harness == judge and s.allow_tools == [] for s in readers)
    assert all(s.status == "finished" for s in readers), [s.error for s in readers]
    # The judge answered in the form it was asked for: a verdict that could be read.
    assert all(v["verdict"] in ("pass", "revise") for v in verdicts), verdicts
    assert verdicts[-1]["verdict"] == "pass", verdicts
    assert (repo / "notes.txt").read_text().split() == ["alpha", "beta"]
    [item] = real.state.open_inbox()
    assert item.kind == "review" and item.title.startswith("the judge passed it; ")
    assert all(not s.changed_paths for s in readers), "a judge changes nothing"


async def test_a_claude_worker_is_sent_back_by_a_check_until_it_passes(
    work: Path, repo: Path
) -> None:
    """Fail, sent back with the end of the output, then pass. The sandbox is used when this
    machine has one; otherwise the check runs with no sandbox, as a person can ask."""
    real = Real(work, "claude")
    command = (
        "grep -qx beta notes.txt || { echo 'notes.txt must also hold a line that says beta'; "
        "exit 1; }"
    )
    first = real.manager.start(
        harness="claude",
        prompt=(
            "Use the Write tool to create a file named notes.txt in the current directory "
            "containing exactly one line: alpha.\nUse no other tool."
        ),
        cwd=repo,
        model=CLAUDE_MODEL,
        allow_tools=[f"Edit(/{repo}/**)"],
        check={"command": command, "unsandboxed": not sandbox.detect().usable},
    )
    for _ in range(WAIT_SECONDS):
        await asyncio.sleep(1)
        found = real.state.checks.get(first) or []
        if not real.manager._tasks and found and found[-1].get("next") not in (None, "sent_back"):
            break
    else:
        pytest.fail("the checked run did not end\n" + real.describe(first))

    found = real.state.checks[first]
    assert [entry["result"] for entry in found][:1] == ["fail"], found
    assert found[-1]["result"] == "pass", found
    workers = sorted(
        (s for s in real.state.sessions.values() if s.role == "worker"), key=lambda s: s.created_seq
    )
    assert workers[1].sent_back_by == "check" and "beta" in workers[1].prompt
    assert "beta" in (repo / "notes.txt").read_text().split()
    [item] = real.state.open_inbox()
    assert item.kind == "review" and item.title.startswith("check passed; ")


async def test_codex_answers_and_continues(work: Path, repo: Path) -> None:
    real = Real(work, "codex")
    first = real.manager.start(harness="codex", prompt="Reply with exactly one word: ok", cwd=repo)
    await real.wait(first)

    session = real.state.sessions[first]
    assert session.status == "finished", real.describe(first)
    assert "ok" in (session.result or "").lower()
    assert session.harness_session_id
    assert session.usage.get("output_tokens")
    # Each model call is read from Codex's own session log, with its model.
    calls = real.store.read(session_id=first, types=[ev.SESSION_USAGE])
    assert calls and all(call.data["model"] for call in calls), real.describe(first)
    turn = session.usage
    assert sum(c.data["output_tokens"] for c in calls) >= turn["output_tokens"]

    second = real.manager.continue_session(first, "Now reply with exactly one word: again")
    await real.wait(second)
    child = real.state.sessions[second]
    assert child.status == "finished", real.describe(second)
    assert "again" in (child.result or "").lower()
    # The resumed thread's log still holds the first run's calls; only the new ones count.
    again = real.store.read(session_id=second, types=[ev.SESSION_USAGE])
    assert again and {c.data["message_id"] for c in again}.isdisjoint(
        {c.data["message_id"] for c in calls}
    )
    types = [event.type for event in real.store.read(session_id=second)]
    assert ev.SESSION_STARTED in types
