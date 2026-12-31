"""Trials through the API and the terminal, as a person meets them, against a real daemon."""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

import pytest
from conftest import Running
from helpers import wait_until
from test_cli import Elam, elam
from test_skills import skill
from test_trials import ASK, FAIL_ONCE, HELPS, sandboxed

from elamness import events as ev
from elamness import render, trials
from elamness.cli import CliError, build_parser

__all__ = ["elam", "sandboxed"]  # fixtures


@pytest.fixture
def past(elam: Elam, repo: Path) -> str:
    """A task that was solved at the second try, from the terminal and in a workspace of its
    own, as the app starts one. Returns its session."""
    elam("ws", "add", str(repo), "--name", "one")
    elam("run", "mock", "-w", "one", "--check", FAIL_ONCE, "--check-unsandboxed", ASK)
    [item] = json.loads(elam("--json", "inbox"))
    elam("accept", item["id"])
    [first, _] = json.loads(elam("--json", "ls"))[::-1]
    return first["id"]


@pytest.fixture
def tidy(tmp_path: Path) -> str:
    return str(skill(tmp_path / "shelf", body=HELPS))


def test_a_trial_from_the_terminal(elam: Elam, repo: Path, past: str, tidy: str) -> None:
    out = elam("trial", "tasks", "-C", str(repo))
    assert past in out and "2 tries" in out and "!skill tidy" in out
    assert out.endswith("try a skill on them: elam trial run SKILL\n")

    out = elam("trial", "run", tidy, "-C", str(repo))
    lines = out.split("\n")
    assert lines[0] == (
        f"skill tidy: looking for 1 past task in {repo} whose check can tell a good run from a "
        "bad one"
    )
    assert lines[1:3] == ["task 1 can be used", "ready: 4 runs of each task on each side"]
    assert "try the skill tidy: 8 runs of 1 past task" in out
    assert "(waits for your yes)" in out
    [trial] = elam.json("trial", "ls")
    assert f"  elam trial start {trial['id']}" in out
    assert f"trial  {trial['id']}  open" in elam("inbox")

    out = elam("trial", "start", trial["id"][:8])
    assert out.startswith("started\n")
    assert out.count("with the skill, run") == 4 and out.count("without the skill, run") == 4
    assert "task 1 with the skill, run 1: passed\n" in out
    assert "ended: helped\n" in out
    assert "the skill tidy helped: 4 of 4 runs passed with it, 0 of 4 without it" in out
    assert "task 1 without the skill, run 4: failed\n" in out
    rows = [row.split()[1:4] for row in out.split("TASK  SKILL    RUN  RESULT")[1].split("\n")[1:9]]
    assert rows == [
        *(["with", str(number), "passed"] for number in range(1, 5)),
        *(["without", str(number), "failed"] for number in range(1, 5)),
    ]
    [run, *_] = elam.json("trial", "show", trial["id"])["trial"]["runs"]
    said = f"{trial['id']}, task 1 {run['side']} the skill, run {run['number']}"
    assert said in elam("show", run["session_id"])
    [item] = [one for one in elam.json("inbox") if one["status"] == "open"]
    assert f"  elam dismiss {item['id']}" in out
    assert "Luck alone would give a difference this large about 1 time in 35." in elam("inbox")
    elam("dismiss", item["id"])
    assert "helped" in elam("trial", "ls")

    # The runs are listed with their trial, and only there.
    assert "of trials" not in elam("ls") and "cp_" not in elam("ls")
    assert "and 8 runs of trials, listed with each: elam trial ls" in elam("ls", "--all")
    assert "for trial trl_" in elam("log") and "ended: helped" in elam("log")


def test_a_trial_that_is_told_yes_at_once(elam: Elam, repo: Path, past: str, tidy: str) -> None:
    out = elam("trial", "run", tidy, "-C", str(repo), "--yes", "--from", past)
    assert "ready: 4 runs of each task on each side\nstarted\n" in out
    assert "ended: helped" in out


def test_approving_its_item_starts_it_and_dismissing_it_stops_it(
    elam: Elam, repo: Path, past: str, tidy: str
) -> None:
    for decision, ended in (("approve", "helped"), ("dismiss", "stopped")):
        elam("trial", "run", tidy, "-C", str(repo))
        [item] = [one for one in elam.json("inbox") if one["status"] == "open"]
        elam(decision, item["id"])
        assert elam.json("trial", "ls")[0]["id"] == item["data"]["trial_id"]
        assert ended in elam("trial", "ls").split("\n")[1]
        # What says how it ended is closed by either word, and nothing starts again.
        for one in elam.json("inbox"):
            assert elam("approve", one["id"]) == f"{one['id']}: approve\n"
        assert elam.json("inbox") == []


def test_a_trial_that_cannot_be_made_says_why(elam: Elam, repo: Path, tidy: str) -> None:
    elam("run", "mock", "-C", str(repo), "no check here")
    refused = elam("trial", "run", tidy, "-C", str(repo), code=1)
    assert "no past task in this folder can be run again" in refused
    out = elam("trial", "tasks", "-C", str(repo))
    assert f"no past task in {repo} can be run again" in out
    assert "1 other conversation cannot be: there was no check, and only a check can say" in out
    for said in (refused, out):  # what both say to type is a command that works
        [line] = [line for line in said.splitlines() if "elam run" in line]
        words = shlex.split(line[line.index("elam run") :])
        asked = build_parser().parse_args(words[1:])
        assert (asked.harness, asked.check, asked.prompt) == (
            "claude",
            "pytest -q",
            ["fix the parser"],
        )
    elam("run", "mock", "-C", str(repo), "--check", "true", "--check-unsandboxed", "easy")
    out = elam("trial", "run", tidy, "-C", str(repo), code=1)
    assert f"task 1 cannot be used: {trials.PASSES_ALREADY}" in out
    assert "the skill tidy could not be tried" in out
    assert "no trial matches 'trl_nope'" in elam("trial", "show", "trl_nope", code=1)


def test_a_trial_can_be_stopped_from_the_terminal(
    elam: Elam, repo: Path, past: str, tidy: str
) -> None:
    out = elam("trial", "run", tidy, "-C", str(repo), "--detach")
    trial_id = out.strip()
    wait_until(lambda: elam.json("trial", "show", trial_id)["trial"]["status"] == "ready")
    out = elam("trial", "cancel", trial_id)
    assert "the trial of the skill tidy was stopped" in out
    assert "elam dismiss" not in out and "elam trial" not in out, "nothing is left to do"
    assert "has already ended" in elam("trial", "start", trial_id, code=1)


def test_the_api_of_trials(daemon: Running, elam: Elam, repo: Path, past: str, tidy: str) -> None:
    client = daemon.client
    skill(repo / ".claude" / "skills", name="neat")
    found = client.request("GET", "/v1/past-tasks", params={"cwd": str(repo)})
    assert found["folder"] == str(repo) and found["others"] == {}
    neat = {"harness": "mock", "name": "neat", "description": "Tidies code"}
    assert [one for one in found["skills"] if one["harness"] == "mock"] == [neat]
    [task] = found["tasks"]
    assert (task["session_id"], task["solved"], task["tries"]) == (past, True, 2)
    with pytest.raises(CliError, match="give cwd"):
        client.request("GET", "/v1/past-tasks")
    with pytest.raises(CliError, match="extra"):
        client.request("POST", "/v1/trials", body={"cwd": "x", "skill": "y", "extra": 1})

    made = client.request("POST", "/v1/trials", body={"cwd": str(repo), "skill": tidy})["trial"]
    trial_id = made["id"]
    assert made["status"] == "preparing" and made["skill"]["name"] == "tidy"

    def now() -> dict[str, Any]:
        return client.request("GET", f"/v1/trials/{trial_id}")

    wait_until(lambda: now()["trial"]["status"] == "ready")
    detail = now()
    assert [item["kind"] for item in detail["inbox"]] == ["trial"]
    [item] = client.request("GET", "/v1/inbox")["items"]
    assert (item["id"], item["about"]["folder"]) == (detail["inbox"][0]["id"], "repo")
    assert detail["trial"]["estimate"]["runs"] == 8
    client.request("POST", f"/v1/trials/{trial_id}/start")
    wait_until(lambda: now()["trial"]["status"] == "finished", timeout=60)
    trial = now()["trial"]
    assert trial["sides"]["with"]["passed"] == 4 and trial["sides"]["without"]["passed"] == 0
    assert {run["status"] for run in trial["runs"]} == {"finished"}
    listed = client.request("GET", "/v1/trials")["trials"]
    assert [one["id"] for one in listed] == [trial_id] and "runs" not in listed[0]
    assert client.request("GET", "/v1/trials", params={"at_work": 1})["trials"] == []
    # A list of the newest leaves the runs out, and its total does too; the whole log has them.
    newest = client.request("GET", "/v1/sessions", params={"newest": 50})
    assert len(newest["sessions"]) == newest["total"] == 2
    assert client.request("GET", "/v1/sessions")["total"] == 10


def test_what_each_event_of_a_trial_says() -> None:
    def said(kind: str, actor: str = "system", **data: Any) -> str:
        event = {"type": kind, "actor": actor, "data": {"trial_id": "trl_1", **data}}
        words = render.trial_event_words(event)
        assert render.event_line(event) == f"trial trl_1  {words}"
        return words

    assert said(ev.TRIAL_TASK_TRIED, task=2, fits=False, why="no") == "task 2 cannot be used: no"
    assert said(ev.TRIAL_STARTED, actor="user") == "started"
    assert said(ev.TRIAL_STARTED) == "goes on"
    run = {"task": 1, "side": "without", "number": 3}
    assert said(ev.TRIAL_RUN_COUNTED, **run, outcome="no_answer", why="stopped") == (
        "task 1 without the skill, run 3: no answer: stopped"
    )
    assert said(ev.TRIAL_PAUSED, why="signed out", until=None) == "waits: signed out"
    assert "; goes on by itself at " in said(
        ev.TRIAL_PAUSED, why="limit", until="2027-01-01T10:00:00Z"
    )
    assert said(ev.TRIAL_FINISHED, outcome="impossible", why="no task") == (
        "ended: could not be tried: no task"
    )
    assert said(ev.TRIAL_FINISHED, outcome="finished", result={"word": "no_difference"}) == (
        "ended: no difference"
    )
