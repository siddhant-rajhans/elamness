"""Allow rules saved for a folder: saving, replaying, removing, and who gets them."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from conftest import Running
from helpers import fixture, git, rule_path, wait_until
from test_cli import Elam
from test_judge import PASS, judged, judges, run_judged, settle, workers
from test_sessions import SLEEPER, Rig

from elamness import events as ev
from elamness.cli import CliError
from elamness.errors import Conflict, ElamError
from elamness.events import Event
from elamness.rules import check_stored, expand, stored_form
from elamness.sessions import MAX_ALLOW_RULES
from elamness.state import State

pytestmark = pytest.mark.anyio


def worktree(rig: Rig, repo: Path, name: str) -> Path:
    """A real worktree of `repo` under the allowed root, recorded as a workspace."""
    path = repo.parent / "workspaces" / f"ws_{name}"
    path.parent.mkdir(exist_ok=True)
    git(repo, "worktree", "add", "-q", "-b", f"elam/{name}", str(path))
    rig.store.append(
        ev.WORKSPACE_CREATED,
        workspace_id=f"ws_{name}",
        data={"name": name, "repo": str(repo), "path": str(path), "branch": f"elam/{name}"},
    )
    return path


def deny_path(path: Path) -> str:
    """A mock call refused unless the rule for exactly this absolute path was allowed."""
    return f"!deny Edit(/{rule_path(path)}) {{}}\ndone"


async def approve_always(rig: Rig, item_id: str) -> dict[str, Any]:
    outcome = rig.manager.resolve_inbox(item_id, "approve", always=True)
    await asyncio.wait_for(rig.manager.wait(str(outcome["continued_session_id"])), 30)
    return outcome


# ------------------------------------------------------------- the stored form


def test_a_path_inside_the_run_root_is_stored_against_the_folder() -> None:
    root = "/home/a/ws_1"
    assert stored_form("Edit(//home/a/ws_1/src/x.py)", root) == "Edit({folder}/src/x.py)"
    assert stored_form("Edit(//home/a/ws_1)", root) == "Edit({folder})"
    assert stored_form("Read(//home/a/ws_10/x.py)", root) == "Read(//home/a/ws_10/x.py)"
    assert stored_form("Read(//etc/hosts)", root) == "Read(//etc/hosts)"
    assert stored_form("Bash(npm test)", root) == "Bash(npm test)"
    assert stored_form("mcp__github__create_issue", root) == "mcp__github__create_issue"
    assert expand("Edit({folder}/src/x.py)", "/home/b/ws_2") == "Edit(//home/b/ws_2/src/x.py)"
    assert expand("Bash(npm test)", "/home/b/ws_2") == "Bash(npm test)"


@pytest.mark.parametrize("rule", ["Edit({folder}x/**)", "Bash(echo {folder})", "Read(x{folder}/y)"])
def test_the_placeholder_may_only_start_a_path(rule: str) -> None:
    with pytest.raises(ElamError, match="may only start a path"):
        check_stored(rule)


# ----------------------------------------------------- the nine rules, in order


@pytest.mark.parametrize("odd", ["/work/re[po]", "/work/a*b", "/work/x{y}", "/work/q?"])
def test_a_folder_whose_path_reads_as_a_pattern_gets_no_saved_path_rule(odd: str) -> None:
    with pytest.raises(ElamError, match="means a pattern inside a rule"):
        expand("Edit({folder}/src/x.py)", odd)
    # A rule that names no path in the folder is not affected.
    assert expand("Bash(npm test)", odd) == "Bash(npm test)"


async def test_saved_rules_reach_workers_only(work: Path, repo: Path) -> None:
    rig = Rig(work)
    judged(rig, [PASS])
    rig.manager.save_rule(repo, "mock", "Deploy")
    rig.manager.save_rule(repo, "judge-mock", "Deploy")

    direct = rig.manager.start(harness="judge-mock", prompt="x", cwd=repo, role="judge")
    await settle(rig)
    assert rig.state.sessions[direct].allow_tools == []
    assert rig.state.sessions[direct].saved_rules == []

    await run_judged(rig, repo)
    [worker], readers = workers(rig), judges(rig)
    assert worker.saved_rules == ["Deploy"] and worker.allow_tools == ["Deploy"]
    assert all(r.allow_tools == [] and r.saved_rules == [] for r in readers)


async def test_a_continuation_does_not_get_saved_rules_again(work: Path, repo: Path) -> None:
    rig = Rig(work)
    alpha = rig.manager.save_rule(repo, "mock", "Alpha")
    first = await rig.run(repo, "hello")
    assert rig.state.sessions[first].saved_rules == ["Alpha"]

    rig.manager.remove_rule(alpha.id)
    rig.manager.save_rule(repo, "mock", "Beta")
    second = rig.manager.continue_session(first, "again")
    await asyncio.wait_for(rig.manager.wait(second), 30)
    child = rig.state.sessions[second]
    assert child.allow_tools == ["Alpha"], "it carries its parent's rules, and only those"
    assert child.saved_rules == []


async def test_a_rule_from_one_worktree_names_the_next_worktree(work: Path, repo: Path) -> None:
    rig = Rig(work)
    old = worktree(rig, repo, "one")
    new = worktree(rig, repo, "two")
    first = await rig.run(old, deny_path(old / "src" / "x.py"), workspace_id="ws_one")
    [item] = rig.state.open_inbox()
    assert item.session_id == first
    await approve_always(rig, item.id)

    [saved] = rig.store.read(types=[ev.RULES_SAVED])
    assert saved.data["rule"] == "Edit({folder}/src/x.py)"
    assert saved.data["folder"] == str(repo)
    assert str(old) not in json.dumps(saved.data)

    second = await rig.run(new, deny_path(new / "src" / "x.py"), workspace_id="ws_two")
    session = rig.state.sessions[second]
    assert session.saved_rules == [f"Edit(/{rule_path(new)}/src/x.py)"]
    assert session.denials == 0
    assert not any(str(old) in rule for rule in session.allow_tools)


async def test_a_rule_is_replayed_only_for_its_harness(work: Path, repo: Path) -> None:
    rig = Rig(work)
    rig.manager.save_rule(repo, "missing", "Deploy")
    other = await rig.run(repo, "!deny Deploy {}\ndone")
    assert rig.state.sessions[other].saved_rules == []
    assert rig.state.sessions[other].denials == 1

    rig.manager.save_rule(repo, "mock", "Deploy")
    same = await rig.run(repo, "!deny Deploy {}\ndone")
    assert rig.state.sessions[same].saved_rules == ["Deploy"]
    assert rig.state.sessions[same].denials == 0


async def test_a_rule_is_replayed_only_inside_its_folder(work: Path, repo: Path) -> None:
    rig = Rig(work)
    sibling = work / "sibling"
    sibling.mkdir()
    (repo / "sub").mkdir()
    rig.manager.save_rule(repo, "mock", "Deploy")

    for elsewhere in (sibling, work):
        session_id = await rig.run(elsewhere, "hello")
        assert rig.state.sessions[session_id].saved_rules == [], elsewhere
    inside = await rig.run(repo / "sub", "hello")
    assert rig.state.sessions[inside].saved_rules == ["Deploy"]


async def test_a_removed_rule_is_not_replayed_and_stays_in_the_log(work: Path, repo: Path) -> None:
    rig = Rig(work)
    saved = rig.manager.save_rule(repo, "mock", "Deploy")
    rig.manager.remove_rule(saved.id)
    session_id = await rig.run(repo, "hello")
    assert rig.state.sessions[session_id].saved_rules == []

    log = rig.store.read(types=[ev.RULES_SAVED, ev.RULES_REMOVED])
    assert [(e.type, e.actor, e.data["rule_id"]) for e in log] == [
        (ev.RULES_SAVED, "user", saved.id),
        (ev.RULES_REMOVED, "user", saved.id),
    ]
    assert rig.state.rules[saved.id].removed
    assert rig.manager.list_rules() == []
    with pytest.raises(Conflict, match="already removed"):
        rig.manager.remove_rule(saved.id)


async def test_always_saves_exactly_the_rules_the_approval_adds(work: Path, repo: Path) -> None:
    rig = Rig(work)
    first = await rig.run(
        repo, "!deny Edit {}\n!refuse Deploy {}\n!deny Lint {}\ndone", allow_tools=["Deploy"]
    )
    [item] = rig.state.open_inbox()
    outcome = await approve_always(rig, item.id)

    saved = list(rig.state.rules.values())
    assert sorted(rule.rule for rule in saved) == ["Edit", "Lint"]
    assert all(
        (r.folder, r.harness, r.source, r.item_id) == (str(repo), "mock", "approval", item.id)
        for r in saved
    )
    assert [rule["rule"] for rule in outcome["saved_rules"]] == ["Edit", "Lint"]
    assert rig.state.sessions[first].saved_rules == []


async def test_an_ordinary_approval_saves_nothing(work: Path, repo: Path) -> None:
    rig = Rig(work)
    await rig.run(repo, '!deny Deploy {"to": "prod"}\nwaiting')
    [item] = rig.state.open_inbox()
    outcome = rig.manager.resolve_inbox(item.id, "approve")
    await asyncio.wait_for(rig.manager.wait(outcome["continued_session_id"]), 30)

    # The rule went to that one conversation, as it always did, and nowhere else.
    assert rig.manager.list_rules() == [] and "saved_rules" not in outcome
    assert rig.store.read(types=[ev.RULES_SAVED]) == []
    later = await rig.run(repo, '!deny Deploy {"to": "prod"}\nwaiting')
    assert rig.state.sessions[later].denials == 1 and rig.state.sessions[later].saved_rules == []


async def test_a_failed_approval_saves_nothing(work: Path, repo: Path) -> None:
    rig = Rig(work, max_active=1)
    await rig.run(repo, "!refuse Deploy {}\ndone", allow_tools=["Deploy"])
    [no_rule] = rig.state.open_inbox()
    with pytest.raises(ElamError, match="no exact rule"):
        rig.manager.resolve_inbox(no_rule.id, "approve", always=True)
    rig.manager.resolve_inbox(no_rule.id, "dismiss")

    await rig.run(repo, "!deny Edit {}\ndone")
    [blocked] = rig.state.open_inbox()
    busy = rig.manager.start(harness="mock", prompt=SLEEPER, cwd=repo)
    with pytest.raises(Conflict, match="already running"):
        rig.manager.resolve_inbox(blocked.id, "approve", always=True)
    assert rig.state.rules == {}
    assert rig.store.read(types=[ev.RULES_SAVED]) == []
    assert rig.state.inbox[blocked.id].status == "open"
    rig.manager.cancel(busy)
    await asyncio.wait_for(rig.manager.wait(busy), 30)

    with pytest.raises(ElamError, match="always only goes with approving"):
        rig.manager.resolve_inbox(blocked.id, "deny", always=True)


async def test_a_rule_with_hidden_characters_is_approved_once_but_never_saved(
    work: Path, repo: Path
) -> None:
    rig = Rig(work, max_active=1)
    # A rule holding a right-to-left override reads as one command and can match another.
    sly = "Bash(echo\u202ehi)"  # the mock takes the rule up to the first space
    await rig.run(repo, f"!deny {sly} {{}}\ndone")
    [item] = rig.state.open_inbox()
    with pytest.raises(ElamError, match=r"hidden characters \(<U\+202E>\)"):
        rig.manager.resolve_inbox(item.id, "approve", always=True)
    assert rig.state.inbox[item.id].status == "open"
    assert rig.store.read(types=[ev.RULES_SAVED]) == []
    # Once, for the run it came from, it can still be approved.
    outcome = rig.manager.resolve_inbox(item.id, "approve")
    await asyncio.wait_for(rig.manager.wait(str(outcome["continued_session_id"])), 30)
    assert rig.state.inbox[item.id].status == "resolved"
    # Nor can a person type one in for the folder.
    with pytest.raises(ElamError, match="hidden characters"):
        rig.manager.save_rule(repo, "mock", sly)
    with pytest.raises(ElamError, match=r"\(\^I\)"):
        rig.manager.save_rule(repo, "mock", "Bash(printf a\tb)")
    assert rig.manager.list_rules() == []


async def test_always_is_refused_on_a_review_item(work: Path, repo: Path) -> None:
    rig = Rig(work)
    await rig.run(repo, "!write a.txt hi\ndone")
    [review] = rig.state.open_inbox()
    with pytest.raises(ElamError, match="always only goes with approving"):
        rig.manager.resolve_inbox(review.id, "approve", always=True)
    assert rig.state.inbox[review.id].status == "open"


def test_a_rule_saved_in_one_workspace_reaches_the_next(
    daemon: Running, repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    elam = Elam(daemon, capsys)
    elam("ws", "add", str(repo), "-n", "first")
    out = elam("run", "mock", "-w", "first", "!deny Deploy {}\ndone", code=3)
    assert "x refused  Deploy" in out
    [item] = daemon.client.request("GET", "/v1/inbox")["items"]
    out = elam("approve", item["id"], "--always")
    assert f"saved     Deploy  for {repo}" in out

    elam("ws", "add", str(repo), "-n", "second")
    out = elam("run", "mock", "-w", "second", "!deny Deploy {}\ndone")
    assert "allowing  Deploy  (saved for this folder)" in out
    assert "x refused" not in out
    [newest, *_rest] = elam.json("ls")
    assert newest["saved_rules"] == ["Deploy"] and newest["denials"] == 0
    assert "started with rules saved for its folder:\n  Deploy" in elam("show", newest["id"])


@pytest.mark.parametrize("rule", ["-rf", "Bash(ls)\nEdit", "", "Edit({folder}x)"])
async def test_a_rule_that_fails_the_check_is_refused_when_saved(
    work: Path, repo: Path, rule: str
) -> None:
    rig = Rig(work)
    with pytest.raises(ElamError):
        rig.manager.save_rule(repo, "mock", rule)
    assert rig.store.read(types=[ev.RULES_SAVED]) == []


# ------------------------------------------------------------- around the edges


async def test_saved_rules_count_toward_the_cap(work: Path, repo: Path) -> None:
    rig = Rig(work)
    for number in range(MAX_ALLOW_RULES):
        rig.manager.save_rule(repo, "mock", f"Tool{number}")
    await rig.run(repo, "hello")  # exactly at the cap
    with pytest.raises(ElamError, match="elam rules ls"):
        rig.manager.start(harness="mock", prompt="x", cwd=repo, allow_tools=["One"])


async def test_saved_rules_come_after_the_workspace_rule_and_before_the_given_ones(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    path = worktree(rig, repo, "one")
    rig.manager.save_rule(repo, "mock", "Deploy")
    session_id = await rig.run(path, "hello", workspace_id="ws_one", allow_tools=["Deploy", "Lint"])
    session = rig.state.sessions[session_id]
    assert session.allow_tools == ["Edit", "Deploy", "Lint"]
    assert (session.default_rules, session.saved_rules) == (["Edit"], ["Deploy"])


async def test_saving_the_same_rule_twice_keeps_one(work: Path, repo: Path) -> None:
    rig = Rig(work)
    first = rig.manager.save_rule(repo, "mock", "Deploy")
    again = rig.manager.save_rule(repo / ".", "mock", "Deploy")
    assert first.id == again.id
    assert len(rig.store.read(types=[ev.RULES_SAVED])) == 1


async def test_a_rule_added_by_hand_in_a_worktree_belongs_to_its_repository(
    work: Path, repo: Path
) -> None:
    rig = Rig(work)
    path = worktree(rig, repo, "one")
    saved = rig.manager.save_rule(path, "mock", f"Edit(/{rule_path(path)}/docs/**)")
    assert (saved.folder, saved.rule) == (str(repo), "Edit({folder}/docs/**)")
    assert [rule.id for rule in rig.manager.list_rules(path)] == [saved.id]
    assert [rule.id for rule in rig.manager.list_rules(repo / "sub")] == [saved.id]
    assert rig.manager.list_rules(work) == []


def test_a_log_from_before_saved_rules_replays_with_none() -> None:
    lines = fixture("log_milestone0.jsonl").splitlines()
    state = State.replay(Event.model_validate_json(line) for line in lines if line.strip())
    assert state.rules == {}
    assert state.sessions and all(s.saved_rules == [] for s in state.sessions.values())


def test_rules_through_the_api_and_elam(
    daemon: Running, repo: Path, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    elam = Elam(daemon, capsys)
    assert "no saved rules" in elam("rules", "ls")
    out = elam("rules", "add", "-C", str(repo), "mock", "Bash(npm test)")
    assert f"saved for {repo} (mock): Bash(npm test)" in out
    [saved] = elam.json("rules", "ls", "-C", str(repo))
    assert elam.json("rules", "ls", "-C", str(work)) == []
    assert "Bash(npm test)" in elam("rules", "ls")

    with pytest.raises(CliError, match="unknown harness"):
        daemon.client.request(
            "POST", "/v1/rules", body={"folder": str(repo), "harness": "nope", "rule": "X"}
        )
    with pytest.raises(CliError, match="outside the allowed roots"):
        daemon.client.request(
            "POST", "/v1/rules", body={"folder": str(work.parent), "harness": "mock", "rule": "X"}
        )
    session = daemon.client.request(
        "POST", "/v1/sessions", body={"harness": "mock", "prompt": "hi", "cwd": str(repo)}
    )["session"]
    assert session["saved_rules"] == ["Bash(npm test)"]
    wait_until(
        lambda: (
            daemon.client.request("GET", f"/v1/sessions/{session['id']}")["session"]["status"]
            == "finished"
        )
    )

    assert "removed" in elam("rules", "rm", saved["id"])
    assert elam.json("rules", "ls") == []
    with pytest.raises(CliError, match="no such saved rule"):
        daemon.client.request("DELETE", "/v1/rules/rul_nothing")
    assert "rule rul_" in elam("log", "-n", "0")
