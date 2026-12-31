"""Stopping the daemon by asking it to: `elam stop`, which the web screen's button and the API
do as well. What a stop does to what runs is in `test_daemon_process.py` and the files of each
part; this is about who hears what, and when the daemon refuses."""

from __future__ import annotations

import json
import shlex
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from conftest import Running
from helpers import call, wait_until
from test_cli import Elam

from elamness import cli, system
from elamness.core import in_use
from elamness.words import at_work, counted


@pytest.fixture
def elam(daemon: Running, capsys: pytest.CaptureFixture[str]) -> Elam:
    return Elam(daemon, capsys)


def ask(daemon: Running, **body: Any) -> tuple[int, Any]:
    headers = {"Authorization": f"Bearer {daemon.core.token}", "Content-Type": "application/json"}
    return call(daemon.port, "POST", "/v1/stop", headers=headers, body=json.dumps(body).encode())


def begin(daemon: Running, repo: Path) -> str:
    """A run that goes on until it is stopped."""
    body = {"harness": "mock", "prompt": "working\n!sleep 120", "cwd": str(repo)}
    session_id = str(daemon.client.request("POST", "/v1/sessions", body=body)["session"]["id"])
    wait_until(lambda: daemon.core.state.sessions[session_id].status == "running")
    return session_id


def ended(daemon: Running) -> bool:
    daemon.thread.join(timeout=20)
    return not daemon.thread.is_alive()


def test_what_is_at_work_in_words() -> None:
    nothing = {"runs": 0, "checks": 0, "landings": 0}
    assert counted(nothing) == at_work(nothing) == ""
    assert at_work({**nothing, "runs": 1}) == "1 agent is at work"
    assert at_work({**nothing, "checks": 1, "landings": 1}) == "1 check and 1 landing are at work"
    assert counted({"runs": 2, "checks": 1, "landings": 3}) == "2 agents, 1 check and 3 landings"


def test_a_daemon_with_nothing_to_do_stops_once_it_has_answered(daemon: Running) -> None:
    status, answer = ask(daemon)
    assert status == 200
    nothing = {"runs": 0, "checks": 0, "landings": 0, "trials": 0}
    assert answer == {"stopping": True, "interrupted": nothing}
    assert ended(daemon) and daemon.daemon.asked
    assert not (daemon.home / "daemon.json").exists()


def test_a_daemon_at_work_is_stopped_only_when_told_to_interrupt(
    daemon: Running, start_daemon: Callable[..., Running], repo: Path
) -> None:
    session_id = begin(daemon, repo)
    assert daemon.client.request("GET", "/v1/health")["at_work"]["runs"] == 1
    status, answer = ask(daemon)
    assert (status, answer["error"]["message"]) == (409, "not stopped: 1 agent is at work")
    assert daemon.core.state.sessions[session_id].status == "running"

    status, answer = ask(daemon, interrupt=True)
    assert (status, answer["interrupted"]["runs"]) == (200, 1)
    assert ended(daemon)
    again = start_daemon()
    assert again.core.state.sessions[session_id].status == "interrupted"
    [item] = again.client.request("GET", "/v1/inbox")["items"]
    assert (item["kind"], item["session_id"]) == ("interrupted", session_id)


def test_each_daemon_says_since_when_it_runs(
    daemon: Running, start_daemon: Callable[..., Running]
) -> None:
    first = daemon.client.request("GET", "/v1/health")["started_at"]
    assert abs((datetime.now(UTC) - datetime.fromisoformat(first)).total_seconds()) < 60
    daemon.stop()
    assert start_daemon().client.request("GET", "/v1/health")["started_at"] > first


def test_elam_stop_returns_once_the_daemon_is_gone(elam: Elam, daemon: Running, work: Path) -> None:
    assert in_use(daemon.core.paths)
    out = elam("stop")
    assert not in_use(daemon.core.paths)
    assert ended(daemon)
    first, start = out.splitlines()
    assert first == "stopped"
    # What it prints starts the same one again. Its own workspaces need no naming.
    command = start.partition("for example: ")[2]
    words = ["elam", "--home", str(daemon.home), "--port", str(daemon.port), "daemon"]
    words += ["--allow-root", str(work.resolve())]
    assert command == (subprocess.list2cmdline(words) if system.WINDOWS else shlex.join(words))
    args = cli.build_parser().parse_args(words[1:])
    assert (args.handler, args.allow_root) == (cli.cmd_daemon, [str(work.resolve())])


def test_elam_stop_is_content_when_no_daemon_runs(
    elam: Elam, daemon: Running, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    daemon.stop()
    assert elam("stop") == f"no daemon is running for {daemon.home}\n"
    assert elam.json("stop") == {"stopping": False}
    never = tmp_path / "never"
    assert cli.main(["--home", str(never), "stop"]) == 0
    assert not never.exists()


def test_elam_stop_waits_for_a_daemon_that_is_ending_already(
    elam: Elam, daemon: Running, monkeypatch: pytest.MonkeyPatch
) -> None:
    daemon.stop()
    left = [True, True, False]
    monkeypatch.setattr(cli, "in_use", lambda _: left.pop(0))
    assert "no daemon is running" in elam("stop")
    assert left == []


def test_elam_stop_leaves_a_daemon_at_work_alone_unless_told_now(
    elam: Elam, daemon: Running, repo: Path
) -> None:
    session_id = begin(daemon, repo)
    out = elam("stop", code=1)
    assert out == "elam: not stopped: 1 agent is at work. To interrupt that too: elam stop --now\n"
    assert daemon.core.state.sessions[session_id].status == "running"
    out = elam("stop", "--now")
    assert "interrupted 1 agent: what was done so far waits in the inbox" in out
    assert "landing" not in out
    assert ended(daemon)


def answers(monkeypatch: pytest.MonkeyPatch, health: dict[str, Any], stop: Any = None) -> None:
    def request(self: object, method: str, path: str, **more: object) -> Any:
        return health if path == "/v1/health" else stop

    monkeypatch.setattr(cli.Client, "request", request)


def test_a_landing_that_was_cut_off_is_asked_for_again(
    elam: Elam, daemon: Running, monkeypatch: pytest.MonkeyPatch
) -> None:
    health = daemon.client.request("GET", "/v1/health")
    interrupted = {"runs": 0, "checks": 0, "landings": 2}
    answers(monkeypatch, health, {"stopping": True, "interrupted": interrupted})
    monkeypatch.setattr(cli, "in_use", lambda _: False)
    out = elam("stop", "--now")
    assert "interrupted 2 landings: ask for it again with elam land" in out
    assert "waits in the inbox" not in out


def test_a_trial_that_was_cut_off_goes_on_by_itself(
    elam: Elam, daemon: Running, monkeypatch: pytest.MonkeyPatch
) -> None:
    health = daemon.client.request("GET", "/v1/health")
    interrupted = {"runs": 0, "checks": 0, "landings": 0, "trials": 1}
    answers(monkeypatch, health, {"stopping": True, "interrupted": interrupted})
    monkeypatch.setattr(cli, "in_use", lambda _: False)
    out = elam("stop", "--now")
    assert "interrupted 1 trial: it goes on when the daemon runs again" in out
    assert "waits in the inbox" not in out and "elam land" not in out


def test_elam_stop_says_when_it_takes_too_long(
    elam: Elam, daemon: Running, monkeypatch: pytest.MonkeyPatch
) -> None:
    health = daemon.client.request("GET", "/v1/health")
    answers(monkeypatch, health, {"stopping": True, "interrupted": health["at_work"]})
    monkeypatch.setattr(cli, "STOP_TIMEOUT", 0.1)
    assert "was asked to stop and is still ending" in elam("stop", code=1)


def test_an_older_daemon_is_stopped_where_it_runs(
    elam: Elam, daemon: Running, monkeypatch: pytest.MonkeyPatch
) -> None:
    health = daemon.client.request("GET", "/v1/health")
    del health["at_work"]
    answers(monkeypatch, {**health, "version": "0.1.0"})
    out = elam("stop", code=1)
    assert "the daemon is of Elamness 0.1.0, which cannot be asked to stop" in out
    assert "Ctrl-C where it runs" in out
