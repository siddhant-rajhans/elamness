"""The free demo: a change to decide on, in a project of its own, whatever is on the machine."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
from conftest import Running
from helpers import git, set_home, wait_until

from elamness import demo, sandbox, system
from elamness.agents.mock_agent import DEMO_BETTER, DEMO_NOTE, DEMO_OLD, DEMO_TASK
from elamness.cli import CliError


@pytest.fixture
def no_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    """A machine where bubblewrap is installed and held back, as Ubuntu 24.04 comes."""
    held = sandbox.SandboxInfo(sandbox.KIND_BWRAP, False, "0.9.0", "it cannot start here", "bwrap")
    monkeypatch.setattr(sandbox, "detect", lambda: held)


def _demo(daemon: Running) -> dict[str, Any]:
    return daemon.client.request("POST", "/v1/setup/demo", body={})["session"]


def _reviews(daemon: Running) -> list[dict[str, Any]]:
    found = daemon.client.request("GET", "/v1/inbox")["items"]
    return [item for item in found if item["kind"] == "review"]


def _wait_for_review(daemon: Running, after: str | None = None) -> dict[str, Any]:
    wait_until(lambda: any(item["id"] != after for item in _reviews(daemon)))
    return next(item for item in _reviews(daemon) if item["id"] != after)


def _resolve(daemon: Running, item: dict[str, Any], **decision: Any) -> None:
    daemon.client.request("POST", f"/v1/inbox/{item['id']}/resolve", body=decision)


def _patch(daemon: Running, item: dict[str, Any]) -> str:
    return daemon.client.request("GET", f"/v1/sessions/{item['session_id']}/diff")["patch"]


def test_the_demos_first_try_breaks_a_test_and_does_not_reach_the_person(daemon: Running) -> None:
    session = _demo(daemon)
    assert session["check"]["unsandboxed"] is (system.WINDOWS or not sandbox.detect().usable)
    item = _wait_for_review(daemon)
    assert item["title"] == "check passed; 1 changed file to review"
    found = daemon.client.request("GET", f"/v1/sessions/{session['id']}/conversation")
    said = [run["result"] for run in found["sessions"]]
    assert len(said) == 2 and said[0].startswith("Done:") and said[1].startswith("Fixed:")
    assert [(one["result"], one["next"]) for one in found["checks"]] == [
        ("fail", "sent_back"),
        ("pass", "review"),
    ]
    assert "AssertionError: 'Hello, None!' != 'Hello!'" in found["checks"][0]["output"]
    # The review says what the first try had left broken.
    why = item["data"]["check"]["sent_back"]
    assert (why["result"], why["tests"]["passed"], why["tests"]["failed"]) == ("fail", 0, 1)
    assert f"-    {DEMO_OLD}\n+    {DEMO_BETTER}\n" in _patch(daemon, item)
    names: dict[str, Any] = {}
    exec((Path(session["cwd"]) / "greet.py").read_text(encoding="utf-8"), names)
    assert (names["greet"]("Ada"), names["greet"]()) == ("Hello, Ada!", "Hello!")

    _resolve(daemon, item, decision="send_back", note="also say goodbye")
    second = _wait_for_review(daemon, after=item["id"])
    assert second["title"] == "check passed; 1 changed file to review"
    assert f"+{DEMO_NOTE}also say goodbye\n" in _patch(daemon, second)


@pytest.mark.usefixtures("no_sandbox")
def test_the_demo_has_its_check_where_no_sandbox_can_start(daemon: Running, repo: Path) -> None:
    session = _demo(daemon)
    assert session["check"]["unsandboxed"] is True
    _wait_for_review(daemon)
    found = daemon.client.request("GET", f"/v1/sessions/{session['id']}/conversation")
    assert [(one["result"], one["next"], one["unsandboxed"]) for one in found["checks"]] == [
        ("fail", "sent_back", True),
        ("pass", "review", True),
    ]
    # That goes for the demo alone: a check of the person's own is refused as before.
    body = {"harness": "mock", "prompt": "hello", "cwd": str(repo), "check": {"command": "true"}}
    with pytest.raises(CliError, match="the check cannot run in a sandbox here"):
        daemon.client.request("POST", "/v1/sessions", body=body)


def test_on_windows_the_demos_python_is_named_the_way_cmd_reads_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(system, "WINDOWS", True)
    monkeypatch.setattr(sys, "executable", r"C:\Users\Jane Doe\python.exe")
    assert demo.check() == {
        "command": r'"C:\Users\Jane Doe\python.exe" -B -m unittest -q',
        "unsandboxed": True,
    }


def test_the_demo_brings_back_a_change_to_decide_on(daemon: Running, repo: Path) -> None:
    session = _demo(daemon)
    folder = Path(session["cwd"])
    assert folder.name == "practice-project"
    assert folder.is_relative_to((daemon.home / "workspaces").resolve())

    item = _wait_for_review(daemon)
    runs = daemon.client.request("GET", f"/v1/sessions/{session['id']}/conversation")["sessions"]
    assert item["session_id"] == runs[-1]["id"]
    assert item["title"] == "check passed; 1 changed file to review"
    assert item["data"]["paths"] == ["greet.py"]
    assert (item["data"]["added"], item["data"]["deleted"]) == (1, 1)
    assert item["about"]["task"] == DEMO_TASK
    patch = _patch(daemon, item)
    assert f"-    {DEMO_OLD}\n+    {DEMO_BETTER}\n" in patch

    _resolve(daemon, item, decision="approve")
    assert daemon.client.request("GET", "/v1/inbox")["items"] == []

    # Nothing of the person's was touched, and the project is not offered as one of theirs.
    assert git(repo, "status", "--porcelain") == ""
    assert [path.name for path in repo.parent.iterdir()] == ["repo"]
    assert daemon.client.request("GET", "/v1/workspaces")["workspaces"] == []
    shown = daemon.client.request("GET", "/v1/folders")["folders"]
    assert [entry["name"] for entry in shown] == ["work"]


def test_a_note_sent_back_in_the_demo_shows_up_in_the_next_review(daemon: Running) -> None:
    _demo(daemon)
    first = _wait_for_review(daemon)
    _resolve(daemon, first, decision="send_back", note="also handle\nan empty name\n\nplease")
    second = _wait_for_review(daemon, after=first["id"])
    patch = _patch(daemon, second)
    assert f"+    {DEMO_BETTER}\n" in patch
    assert f"+{DEMO_NOTE}also handle an empty name please\n" in patch

    _resolve(daemon, second, decision="send_back", note="x" * 5000)
    third = _wait_for_review(daemon, after=second["id"])
    patch = _patch(daemon, third)
    assert patch.count(DEMO_NOTE) == 1, "a new note takes the place of the one before"
    assert f"+{DEMO_NOTE}{'x' * 200}\n" in patch


def test_a_follow_up_to_the_demo_is_shown_whole(daemon: Running) -> None:
    session = _demo(daemon)
    first = _wait_for_review(daemon)
    _resolve(daemon, first, decision="approve")
    more = {"prompt": "say goodbye\n\nand good night"}
    daemon.client.request("POST", f"/v1/sessions/{session['id']}/continue", body=more)
    patch = _patch(daemon, _wait_for_review(daemon, after=first["id"]))
    assert f"+{DEMO_NOTE}say goodbye and good night\n" in patch


def test_every_demo_starts_from_an_untouched_project(daemon: Running) -> None:
    one, two = _demo(daemon), _demo(daemon)
    assert one["cwd"] != two["cwd"]
    wait_until(lambda: len(_reviews(daemon)) == 2)
    assert all(item["data"]["paths"] == ["greet.py"] for item in _reviews(daemon))
    assert all(item["data"].get("shared_with") in (None, []) for item in _reviews(daemon))


def test_the_persons_git_settings_do_not_stop_the_demo(
    daemon: Running, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Commits signed with a key that is not there, hooks that refuse everything, templates
    with such a hook, no name set, and line ends git would refuse to change."""
    home = tmp_path / "person"
    template = home / "template"
    for hooks in (home / "hooks", template / "hooks"):
        hooks.mkdir(parents=True)
        for name in ("pre-commit", "commit-msg", "post-commit", "reference-transaction"):
            (hooks / name).write_text("#!/bin/sh\nexit 1\n", encoding="utf-8", newline="\n")
            (hooks / name).chmod(0o755)
    (home / ".gitconfig").write_text(
        "[user]\n\tuseConfigOnly = true\n"
        "[commit]\n\tgpgSign = true\n"
        "[gpg]\n\tprogram = no-such-program\n"
        "[core]\n\tautocrlf = true\n\tsafecrlf = true\n"
        f"\thooksPath = {(home / 'hooks').as_posix()}\n"
        f"[init]\n\ttemplateDir = {template.as_posix()}\n\tdefaultBranch = odd/name\n",
        encoding="utf-8",
    )
    set_home(monkeypatch, home)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    folder = Path(_demo(daemon)["cwd"])
    item = _wait_for_review(daemon)
    assert (item["data"]["added"], item["data"]["deleted"]) == (1, 1)
    assert (folder / ".git" / "HEAD").read_text(encoding="utf-8") == "ref: refs/heads/main\n"
    assert not (folder / ".git" / "hooks").exists()


def test_without_git_the_demo_says_why_and_leaves_nothing(
    daemon: Running, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(system, "git", lambda: ["no-such-git"])
    with pytest.raises(CliError, match="practice project could not be made: git could not be run"):
        _demo(daemon)
    assert list((daemon.home / "workspaces").iterdir()) == []
    assert daemon.core.state.sessions == {}


def test_a_project_that_cannot_be_made_is_an_answer_not_a_crash(
    daemon: Running, monkeypatch: pytest.MonkeyPatch
) -> None:
    (daemon.home / "workspaces" / "demo_x").write_text("in the way", encoding="utf-8")
    monkeypatch.setattr(demo, "new_id", lambda prefix: f"{prefix}_x")
    with pytest.raises(CliError, match="the practice project could not be made: .*demo_x"):
        _demo(daemon)
    assert daemon.core.state.sessions == {}


def test_a_demo_that_may_not_start_leaves_no_project(start_daemon: Any, repo: Path) -> None:
    daemon = start_daemon(max_active=1)
    body = {"harness": "mock", "prompt": "!sleep 30", "cwd": str(repo)}
    busy = daemon.client.request("POST", "/v1/sessions", body=body)["session"]["id"]
    with pytest.raises(CliError, match="already running"):
        _demo(daemon)
    assert list((daemon.home / "workspaces").iterdir()) == []
    daemon.client.request("POST", f"/v1/sessions/{busy}/cancel", body={})


def test_the_demos_words_change_nothing_in_another_project(daemon: Running, repo: Path) -> None:
    """Typed as a task of the person's own, they are only words."""
    (repo / "greet.py").write_text("def greet(name):\n    return name\n", encoding="utf-8")
    body = {"harness": "mock", "prompt": demo.DEMO_TASK, "cwd": str(repo)}
    made = daemon.client.request("POST", "/v1/sessions", body=body)["session"]["id"]
    wait_until(lambda: daemon.core.state.sessions[made].status == "finished")
    assert daemon.core.state.sessions[made].changed_paths == []
    assert "no practice project" in str(daemon.core.state.sessions[made].result)
