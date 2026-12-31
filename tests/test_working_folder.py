"""What a worker may do in its folder: workspace edits, protected paths, grants."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from conftest import Running
from helpers import rule_path
from test_sessions import Rig

from elamness.agents.base import RunRequest
from elamness.agents.claude_cli import PROTECTED_REASON, ClaudeAdapter, approval_rule
from elamness.agents.codex_cli import CodexAdapter
from elamness.agents.env import granted_env
from elamness.cli import CliError
from elamness.errors import ElamError
from elamness.sessions import OWN_FILE, REFUSED_AGAIN

pytestmark = pytest.mark.anyio


# ----------------------------------------------------- edits in a workspace


async def test_a_worker_in_a_workspace_may_edit_from_the_start(work: Path, repo: Path) -> None:
    rig = Rig(work)
    inside = await rig.run(repo, '!deny Edit {"file_path": "a.txt"}\ndone', workspace_id="ws_one")
    session = rig.state.sessions[inside]
    assert session.default_rules == ["Edit"] and session.allow_tools == ["Edit"]
    assert session.denials == 0

    plain = await rig.run(repo, '!deny Edit {"file_path": "a.txt"}\ndone')
    assert rig.state.sessions[plain].default_rules == []
    assert rig.state.sessions[plain].denials == 1, "a plain folder gets nothing by default"

    asked = await rig.run(
        repo,
        '!deny Edit {"file_path": "a.txt"}\ndone',
        workspace_id="ws_one",
        default_rules=False,
    )
    assert rig.state.sessions[asked].allow_tools == []
    assert rig.state.sessions[asked].denials == 1


async def test_the_workspace_rule_is_not_added_twice_to_a_continuation(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    first = await rig.run(repo, "hello", workspace_id="ws_one", allow_tools=["Deploy"])
    second = rig.manager.continue_session(first, "again")
    await asyncio.wait_for(rig.manager.wait(second), 30)
    child = rig.state.sessions[second]
    assert child.allow_tools == ["Edit", "Deploy"]
    assert child.default_rules == [], "it was the first run that got the default"


def test_claude_gets_an_edit_rule_for_exactly_its_workspace(tmp_path: Path) -> None:
    rules = ClaudeAdapter().workspace_rules(tmp_path / "ws_abc")
    assert rules == [f"Edit(/{rule_path(tmp_path)}/ws_abc/**)"]
    assert ClaudeAdapter().workspace_rules(Path("/odd/pa*th")) == []
    assert CodexAdapter().workspace_rules(tmp_path) == [], "Codex is left for a person to turn on"


# ------------------------------------------------------------ protected paths


@pytest.mark.parametrize(
    "path",
    [
        "/work/repo/.claude/settings.json",
        "/work/repo/.claude/hooks/run.sh",
        "/work/repo/.git/hooks/pre-commit",
        ".git/config",
        "/work/repo/.vscode/tasks.json",
        "/work/repo/.mcp.json",
        "/home/someone/.bashrc",
        "/work/repo/sub/.envrc",
        "/home/someone/.config/git/config",
        "/work/repo/.husky/pre-push",
    ],
)
def test_a_write_to_a_protected_path_has_no_rule(path: str) -> None:
    assert approval_rule("Write", {"file_path": path}) is None
    assert approval_rule("Edit", {"file_path": path}) is None


@pytest.mark.parametrize(
    "path",
    [
        "/work/repo/src/app.py",
        "/work/repo/.github/workflows/ci.yml",
        "/work/repo/docs/.gitkeep",
        "/work/repo/gitconfig.md",
        "/work/repo/claude/notes.md",
    ],
)
def test_an_ordinary_path_keeps_its_rule(path: str) -> None:
    assert approval_rule("Write", {"file_path": path}) == f"Edit(/{path})"


async def test_a_refused_protected_write_cannot_be_approved(
    tmp_path: Path, work: Path, repo: Path
) -> None:
    from helpers import FakeAgent
    from test_sessions import EventStore, SessionManager, State

    target = f"{repo}/.claude/settings.json"
    lines = [
        {"type": "system", "subtype": "init", "session_id": "0d5f2c1e-8a44-4b0e-9f65-1c2d3e4f5a6b"},
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "Write",
                        "input": {"file_path": target, "content": "{}"},
                    }
                ]
            },
        },
        {
            "type": "system",
            "subtype": "permission_denied",
            "tool_name": "Write",
            "tool_use_id": "toolu_1",
            "message": f"Claude requested permissions to write to {target}",
        },
        {"type": "result", "subtype": "success", "is_error": False, "result": "refused"},
    ]
    stream = "".join(json.dumps(line) + "\n" for line in lines)
    fake = FakeAgent(tmp_path / "bin", "claude", [{"stdout": stream}])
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
    )
    session_id = manager.start(harness="claude", prompt="write it", cwd=repo)
    await asyncio.wait_for(manager.wait(session_id), 30)

    [item] = state.open_inbox()
    [denial] = item.data["denials"]
    assert (denial["rule"], denial["why_not"]) == (None, PROTECTED_REASON)
    assert PROTECTED_REASON in item.detail and "approving allows" not in item.detail
    with pytest.raises(ElamError, match="no exact rule"):
        manager.resolve_inbox(item.id, "approve")
    assert state.inbox[item.id].status == "open"


async def test_a_call_refused_despite_its_rule_cannot_be_approved_again(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    session_id = await rig.run(
        repo, '!refuse Deploy {"to": "prod"}\nstopped', allow_tools=["Deploy"]
    )

    [item] = rig.state.open_inbox()
    [denial] = item.data["denials"]
    assert (denial["rule"], denial["why_not"]) == (None, REFUSED_AGAIN)
    assert REFUSED_AGAIN in item.detail
    with pytest.raises(ElamError, match="no exact rule"):
        rig.manager.resolve_inbox(item.id, "approve")
    assert rig.state.sessions[session_id].denials == 1

    # The same call without the rule is an ordinary refusal that can be approved once.
    await rig.run(repo, '!refuse Deploy {"to": "prod"}\nstopped')
    fresh = [i for i in rig.state.open_inbox() if i.id != item.id][0]
    assert fresh.data["denials"][0]["rule"] == "Deploy"


# ------------------------------------------------------ Elamness's own files


async def test_every_agent_is_kept_out_of_elamness_own_files(work: Path, repo: Path) -> None:
    home = work.parent / "home"
    (home / "objects").mkdir(parents=True)
    (home / "token").write_text("a-dummy-token-for-this-test\n")
    (home / "objects" / "thing").write_text("frozen\n")
    (repo / "notes.txt").write_text("an ordinary file\n")
    rig = Rig(work, protected=[home / "token", home / "objects"])

    session_id = await rig.run(
        repo, f"!cat notes.txt\n!cat {home / 'token'}\n!cat {home / 'objects' / 'thing'}\ndone"
    )

    assert "an ordinary file" in rig.messages(session_id)
    assert "a-dummy-token-for-this-test" not in " ".join(rig.messages(session_id))
    assert rig.state.sessions[session_id].denials == 2
    [item] = rig.state.open_inbox()
    assert all(denial["rule"] is None for denial in item.data["denials"])
    assert all(denial["why_not"] == OWN_FILE for denial in item.data["denials"])


async def test_a_refused_call_on_an_own_file_is_never_approvable(work: Path, repo: Path) -> None:
    home = work.parent / "home"
    home.mkdir()
    token = home / "token"
    token.write_text("a-dummy-token-for-this-test\n")
    rig = Rig(work, protected=[token])

    # The mock offers the tool's name as the rule; a real agent would offer the path.
    await rig.run(repo, f'!deny Read {{"file_path": "{token}"}}\nstopped')
    [item] = rig.state.open_inbox()
    [denial] = item.data["denials"]
    assert (denial["rule"], denial["why_not"]) == (None, OWN_FILE)
    assert OWN_FILE in item.detail and "approving allows" not in item.detail
    with pytest.raises(ElamError, match="no exact rule"):
        rig.manager.resolve_inbox(item.id, "approve")

    # The same tool on an ordinary file is an ordinary, approvable refusal.
    await rig.run(repo, '!deny Read {"file_path": "/etc/hostname"}\nstopped')
    other = [i for i in rig.state.open_inbox() if i.id != item.id][0]
    assert other.data["denials"][0]["rule"] == "Read"


def test_claude_is_given_deny_rules_for_them(tmp_path: Path) -> None:
    token = tmp_path / "token"
    objects = tmp_path / "objects"
    objects.mkdir()
    request = RunRequest(
        prompt="hi", cwd=tmp_path, allow_tools=("Read",), protected_paths=(token, objects)
    )
    argv = ClaudeAdapter().launch(request).argv
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert settings["permissions"]["allow"] == ["Read"]
    assert settings["permissions"]["deny"] == [
        f"Read(/{rule_path(token)})",
        f"Edit(/{rule_path(token)})",
        f"Read(/{rule_path(objects)}/**)",
        f"Edit(/{rule_path(objects)}/**)",
    ]
    # With nothing allowed there is still a deny list.
    bare = ClaudeAdapter().launch(RunRequest(prompt="hi", cwd=tmp_path, protected_paths=(token,)))
    assert json.loads(bare.argv[bare.argv.index("--settings") + 1]) == {
        "permissions": {"deny": [f"Read(/{rule_path(token)})", f"Edit(/{rule_path(token)})"]}
    }
    with pytest.raises(ElamError, match="cannot be written as a deny rule"):
        ClaudeAdapter().launch(
            RunRequest(prompt="hi", cwd=tmp_path, protected_paths=(tmp_path / "od*d",))
        )


def test_the_daemon_protects_its_own_state_but_not_the_workspaces(daemon: Running) -> None:
    home = daemon.home
    protected = daemon.core.paths.own_files
    assert home / "token" in protected and home / "events.sqlite3" in protected
    assert home / "objects" in protected and home / "daemon.json" in protected
    # Where a landing checks its result out: a file changed there could turn its check.
    assert home / "landings" in protected
    assert all(home / "workspaces" not in [path, *path.parents] for path in protected)
    assert daemon.core.sessions._protected == tuple(protected)


# -------------------------------------------------------------------- grants


async def test_a_named_variable_reaches_the_agent_and_its_continuations(
    work: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")
    monkeypatch.setenv("OTHER_THING", "x")
    rig = Rig(work)
    plain = await rig.run(repo, "!env SSH_AUTH_SOCK")
    assert rig.messages(plain) == ["SSH_AUTH_SOCK is not set"], "nothing passes unless named"

    granted = await rig.run(
        repo, "!env SSH_AUTH_SOCK\n!env OTHER_THING", env_names=["SSH_AUTH_SOCK", "PATH"]
    )
    assert rig.messages(granted) == ["SSH_AUTH_SOCK is set", "OTHER_THING is not set"]
    assert rig.state.sessions[granted].env_granted == ["SSH_AUTH_SOCK"]
    created = rig.store.read(session_id=granted)[0]
    assert created.data["env_granted"] == ["SSH_AUTH_SOCK"]
    assert "/tmp/agent.sock" not in json.dumps(created.data), "the value is never recorded"

    continued = rig.manager.continue_session(granted, "!env SSH_AUTH_SOCK")
    await asyncio.wait_for(rig.manager.wait(continued), 30)
    assert rig.messages(continued) == ["SSH_AUTH_SOCK is set"]
    assert rig.state.sessions[continued].env_granted == ["SSH_AUTH_SOCK"]


@pytest.mark.parametrize(
    "name",
    [
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_BASE_URL",
        "CLAUDE_CODE_USE_BEDROCK",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "CODEX_HOME_OVERRIDE",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "LD_PRELOAD",
        "DYLD_INSERT_LIBRARIES",
        "NODE_OPTIONS",
        "BASH_ENV",
        "ELAMNESS_HOME",
    ],
)
def test_some_variables_are_never_passed(name: str) -> None:
    with pytest.raises(ElamError, match="never passed to an agent"):
        granted_env([name], source={name: "value"})


def test_grants_take_names_and_read_the_daemon_environment() -> None:
    source = {"SSH_AUTH_SOCK": "/tmp/agent.sock", "PATH": "/usr/bin"}
    assert granted_env(["SSH_AUTH_SOCK", "SSH_AUTH_SOCK", "PATH"], source=source) == {
        "SSH_AUTH_SOCK": "/tmp/agent.sock"
    }
    with pytest.raises(ElamError, match="not set where the daemon runs"):
        granted_env(["KUBECONFIG"], source=source)
    for bad in ("SSH_AUTH_SOCK=/evil", "", "has space", "1STARTS_WITH_DIGIT", "x" * 200):
        with pytest.raises(ElamError, match="not a valid variable name"):
            granted_env([bad], source=source)


async def test_a_grant_that_cannot_be_given_starts_nothing(
    work: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)
    rig = Rig(work)
    with pytest.raises(ElamError, match="not set where the daemon runs"):
        rig.manager.start(harness="mock", prompt="hi", cwd=repo, env_names=["SSH_AUTH_SOCK"])
    with pytest.raises(ElamError, match="never passed"):
        rig.manager.start(harness="mock", prompt="hi", cwd=repo, env_names=["OPENAI_API_KEY"])
    assert rig.state.sessions == {} and rig.store.last_seq() == 0


def test_a_grant_from_the_terminal(
    daemon: Running, repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_cli import Elam

    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")
    monkeypatch.setenv("KUBECONFIG", "/tmp/kube")
    elam = Elam(daemon, capsys)
    out = elam(
        "run",
        "mock",
        "-C",
        str(repo),
        "--grant",
        "ssh",
        "--pass-env",
        "KUBECONFIG",
        "!env SSH_AUTH_SOCK",
    )
    assert "passing   KUBECONFIG, SSH_AUTH_SOCK" in out and "  SSH_AUTH_SOCK is set" in out
    [session] = elam.json("ls")
    assert "passes:          KUBECONFIG, SSH_AUTH_SOCK" in elam("show", session["id"])
    assert "unknown grant 'sudo'" in elam(
        "run", "mock", "-C", str(repo), "--grant", "sudo", "x", code=1
    )
    with pytest.raises(CliError, match="never passed to an agent"):
        daemon.client.request(
            "POST",
            "/v1/sessions",
            body={"harness": "mock", "prompt": "x", "cwd": str(repo), "env": ["ANTHROPIC_API_KEY"]},
        )


def test_a_workspace_run_says_what_it_allows(
    daemon: Running, repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from test_cli import Elam

    elam = Elam(daemon, capsys)
    elam("ws", "add", str(repo), "-n", "task")
    out = elam("run", "mock", "-w", "task", '!deny Edit {"file_path": "a.txt"}\ndone')
    assert "allowing  Edit  (it is a workspace of its own)" in out and "x refused" not in out
    asked = elam(
        "run",
        "mock",
        "-w",
        "task",
        "--no-default-rules",
        '!deny Edit {"file_path": "a.txt"}',
        code=3,
    )
    assert "x refused  Edit" in asked and "allowing  Edit  (it is" not in asked


def test_the_terminal_does_not_offer_an_approval_that_cannot_work(
    daemon: Running, repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from test_cli import Elam

    elam = Elam(daemon, capsys)
    token = daemon.home / "token"
    out = elam("run", "mock", "-C", str(repo), f'!deny Read {{"file_path": "{token}"}}', code=3)
    [item] = elam.json("inbox")
    assert "one of Elamness's own files" in out
    assert f"elam dismiss {item['id']}" in out and f"elam approve {item['id']}" not in out
    assert "no exact rule" in elam("approve", item["id"], code=1)
