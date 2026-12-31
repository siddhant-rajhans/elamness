"""The HTTP API, against a real daemon on a loopback port."""

from __future__ import annotations

import json
import stat
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from conftest import Running
from helpers import call, full, room, wait_until

from elamness import events as ev
from elamness import system
from elamness.agents.mock import MockAdapter
from elamness.cli import CliError
from elamness.config import Paths
from elamness.core import Core
from elamness.errors import AlreadyRunning
from elamness.store import EventStore

SLEEPER = "working\n!sleep 120\nnever reached"


def _auth(running: Running, **extra: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {running.core.token}", **extra}


def _start(running: Running, repo: Path, prompt: str, **extra: Any) -> str:
    body = {"harness": "mock", "prompt": prompt, "cwd": str(repo), **extra}
    return running.client.request("POST", "/v1/sessions", body=body)["session"]["id"]


def _status(running: Running, session_id: str) -> str:
    return running.client.request("GET", f"/v1/sessions/{session_id}")["session"]["status"]


def _finish(running: Running, repo: Path, prompt: str, **extra: Any) -> str:
    session_id = _start(running, repo, prompt, **extra)
    wait_until(lambda: _status(running, session_id) not in ("starting", "running"))
    return session_id


# ----------------------------------------------------------------- the guard


def test_requests_without_the_token_are_refused(daemon: Running) -> None:
    status, body = call(daemon.port, "GET", "/v1/health")
    assert status == 401
    assert body["error"]["code"] == "unauthorized"

    for header in ("Bearer wrong", "Basic abc", f"bearer{daemon.core.token}", "Bearer "):
        status, _ = call(daemon.port, "GET", "/v1/health", headers={"Authorization": header})
        assert status == 401, header

    status, body = call(daemon.port, "GET", "/v1/health", headers=_auth(daemon))
    assert (status, body["ok"]) == (200, True)


def test_writes_without_the_token_start_nothing(daemon: Running, repo: Path) -> None:
    payload = json.dumps({"harness": "mock", "prompt": "hi", "cwd": str(repo)}).encode()
    status, _ = call(daemon.port, "POST", "/v1/sessions", body=payload)
    assert status == 401
    assert daemon.core.store.last_seq() == 0


@pytest.mark.parametrize("host", ["evil.example", "evil.example:80", "127.0.0.1.evil.example"])
def test_requests_addressed_to_another_name_are_refused(daemon: Running, host: str) -> None:
    # What a DNS-rebinding page would send: the right port, somebody else's name.
    status, body = call(daemon.port, "GET", "/v1/health", headers=_auth(daemon, Host=host))
    assert status == 403
    assert body["error"]["code"] == "forbidden_host"


@pytest.mark.parametrize("host", ["localhost", "localhost:7421", "127.0.0.1:1", "[::1]:7421"])
def test_loopback_names_are_accepted(daemon: Running, host: str) -> None:
    status, _ = call(daemon.port, "GET", "/v1/health", headers=_auth(daemon, Host=host))
    assert status == 200


def test_requests_from_other_web_origins_are_refused(daemon: Running) -> None:
    headers = _auth(daemon, Origin="https://evil.example")
    status, body = call(daemon.port, "GET", "/v1/health", headers=headers)
    assert (status, body["error"]["code"]) == (403, "forbidden_origin")

    headers = _auth(daemon, Origin=f"http://localhost:{daemon.port}")
    status, _ = call(daemon.port, "GET", "/v1/health", headers=headers)
    assert status == 200


def test_the_token_and_port_files_are_private(daemon: Running) -> None:
    for name in ("token", "daemon.json", "daemon.lock", "events.sqlite3"):
        mode = stat.S_IMODE((daemon.home / name).stat().st_mode)
        assert mode == 0o600 or system.WINDOWS, name  # test_windows.py reads its rules
    assert stat.S_IMODE(daemon.home.stat().st_mode) == 0o700 or system.WINDOWS
    recorded = json.loads((daemon.home / "daemon.json").read_text())
    assert recorded["port"] == daemon.port


def test_one_state_directory_serves_one_daemon(daemon: Running, work: Path) -> None:
    with pytest.raises(AlreadyRunning):
        Core(Paths(daemon.home), allowed_roots=[work])


# ------------------------------------------------------------------ sessions


def test_health_describes_the_daemon(daemon: Running, work: Path) -> None:
    health = daemon.client.request("GET", "/v1/health")
    assert health["ok"] is True
    assert health["home"] == str(daemon.home)
    assert str(work) in health["allowed_roots"]
    assert (health["active_sessions"], health["open_inbox"]) == (0, 0)


def test_the_mock_agent_is_listed(daemon: Running) -> None:
    harnesses = daemon.client.request("GET", "/v1/harnesses")["harnesses"]
    mock = next(h for h in harnesses if h["name"] == "mock")
    assert (mock["installed"], mock["supports_resume"]) == (True, True)


def test_a_session_runs_and_can_be_read_back(daemon: Running, repo: Path) -> None:
    created = daemon.client.request(
        "POST",
        "/v1/sessions",
        body={"harness": "mock", "prompt": "!write out.txt hi\nfinished it", "cwd": str(repo)},
    )["session"]
    assert created["status"] == "starting"
    session_id = created["id"]
    wait_until(lambda: _status(daemon, session_id) == "finished")

    detail = daemon.client.request("GET", f"/v1/sessions/{session_id}")
    assert detail["session"]["result"] == "finished it"
    assert detail["session"]["changed_paths"] == ["out.txt"]
    assert [item["kind"] for item in detail["inbox"]] == ["review"]

    listed = daemon.client.request("GET", "/v1/sessions")["sessions"]
    assert [s["id"] for s in listed] == [session_id]
    assert daemon.client.request("GET", "/v1/sessions", params={"status": "active"}) == {
        "sessions": [],
        "total": 1,
    }

    found = daemon.client.request("GET", "/v1/events", params={"session_id": session_id})
    types = [event["type"] for event in found["events"]]
    assert types[0] == ev.SESSION_CREATED
    assert types[-2:] == [ev.SESSION_FINISHED, ev.INBOX_OPENED]
    assert found["last_seq"] == found["events"][-1]["seq"]

    only = daemon.client.request(
        "GET", "/v1/events", params={"types": f"{ev.SESSION_FINISHED},{ev.INBOX_OPENED}"}
    )
    assert [event["type"] for event in only["events"]] == [ev.SESSION_FINISHED, ev.INBOX_OPENED]
    page = daemon.client.request("GET", "/v1/events", params={"after": 1, "limit": 2})
    assert [event["seq"] for event in page["events"]] == [2, 3]


def test_the_event_stream_replays_then_follows(daemon: Running, repo: Path) -> None:
    first = _finish(daemon, repo, "one")
    seen: list[dict[str, Any]] = []
    stream = daemon.client.events()
    for event in stream:  # everything so far is replayed first
        seen.append(event)
        if event["type"] == ev.SESSION_FINISHED:
            break
    assert {event["session_id"] for event in seen} == {first}

    began = time.monotonic()
    second = _start(daemon, repo, "two")  # then new events arrive as they happen
    for event in stream:
        seen.append(event)
        if event["type"] == ev.SESSION_FINISHED and event["session_id"] == second:
            break
    stream.close()
    assert time.monotonic() - began < 5, "new events must not wait for the next keepalive"
    seqs = [event["seq"] for event in seen]
    assert seqs == sorted(set(seqs)), "no event may repeat or arrive out of order"
    assert seqs == list(range(1, len(seqs) + 1)), "no event may be skipped"


def test_the_event_stream_can_start_late_and_filter(daemon: Running, repo: Path) -> None:
    first = _finish(daemon, repo, "one")
    second = _finish(daemon, repo, "two")
    last_of_first = daemon.client.request("GET", "/v1/events", params={"session_id": first})[
        "events"
    ][-1]["seq"]

    stream = daemon.client.events(after=last_of_first, session_id=second)
    got = []
    for event in stream:
        got.append(event)
        if event["type"] == ev.SESSION_FINISHED:
            break
    stream.close()
    assert {event["session_id"] for event in got} == {second}
    assert got[0]["type"] == ev.SESSION_CREATED


def test_a_refused_call_is_approved_over_the_api(daemon: Running, repo: Path) -> None:
    first = _finish(daemon, repo, '!deny Bash {"command": "make deploy"}')
    [item] = daemon.client.request("GET", "/v1/inbox")["items"]
    assert (item["kind"], item["session_id"]) == ("permission", first)

    outcome = daemon.client.request(
        "POST", f"/v1/inbox/{item['id']}/resolve", body={"decision": "approve", "note": "fine"}
    )
    second = outcome["continued_session_id"]
    wait_until(lambda: _status(daemon, second) == "finished")

    child = daemon.client.request("GET", f"/v1/sessions/{second}")["session"]
    assert (child["parent_id"], child["allow_tools"]) == (first, ["Bash"])
    assert daemon.client.request("GET", "/v1/inbox")["items"] == []
    everything = daemon.client.request("GET", "/v1/inbox", params={"status": "all"})["items"]
    assert [(i["status"], i["decision"]) for i in everything] == [("resolved", "approve")]


def test_cancel_and_continue_over_the_api(daemon: Running, repo: Path) -> None:
    session_id = _start(daemon, repo, SLEEPER)
    wait_until(lambda: _status(daemon, session_id) == "running")
    assert daemon.client.request("GET", "/v1/health")["active_sessions"] == 1

    cancelled = daemon.client.request("POST", f"/v1/sessions/{session_id}/cancel")["session"]
    assert cancelled["status"] == "cancelled"
    with pytest.raises(CliError, match="already cancelled"):
        daemon.client.request("POST", f"/v1/sessions/{session_id}/cancel")

    follow_up = daemon.client.request(
        "POST", f"/v1/sessions/{session_id}/continue", body={"prompt": "carry on"}
    )["session"]
    assert follow_up["parent_id"] == session_id
    wait_until(lambda: _status(daemon, follow_up["id"]) == "finished")


# -------------------------------------------------------------------- errors


def _post(running: Running, path: str, raw: bytes) -> tuple[int, Any]:
    headers = _auth(running, **{"Content-Type": "application/json"})
    return call(running.port, "POST", path, headers=headers, body=raw)


def test_bad_requests_get_a_clear_answer(daemon: Running, repo: Path) -> None:
    good = {"harness": "mock", "prompt": "hi", "cwd": str(repo)}
    cases: list[tuple[bytes, int, str]] = [
        (b"{not json", 400, "Invalid JSON"),
        (json.dumps({**good, "surprise": 1}).encode(), 400, "surprise"),
        (json.dumps({"harness": "mock"}).encode(), 400, "prompt"),
        (json.dumps({"harness": "mock", "prompt": "hi"}).encode(), 400, "cwd or workspace_id"),
        (json.dumps({**good, "harness": "nope"}).encode(), 400, "unknown harness"),
        (json.dumps({**good, "cwd": "/"}).encode(), 400, "refusing"),
        (json.dumps({**good, "model": "--flag"}).encode(), 400, "not a valid model"),
        (json.dumps({**good, "workspace_id": "ws_none"}).encode(), 404, "no such workspace"),
        (json.dumps({**good, "prompt": "x" * 1_100_000}).encode(), 413, "too large"),
    ]
    for raw, expected, text in cases:
        status, body = _post(daemon, "/v1/sessions", raw)
        assert status == expected, (text, body)
        assert text in body["error"]["message"], body
    assert daemon.core.store.last_seq() == 0, "a refused request must not leave events"


class Held(MockAdapter):
    """An agent whose runs cannot start here, as Codex's on a Windows without its sandbox."""

    name = "held"

    def blocked(self) -> str | None:
        return "Its sandbox is not set up."


def test_an_agent_whose_runs_cannot_start_here_is_refused_at_once(
    start_daemon: Callable[..., Running], repo: Path
) -> None:
    running = start_daemon(adapters={"mock": MockAdapter(), "held": Held()})
    fine, held = {"harness": "mock"}, {"harness": "held"}
    run = {**fine, "prompt": "hi", "cwd": str(repo)}
    task = {"prompt": "hi", "cwd": str(repo), "attempts": [fine, fine]}
    for path, body in [
        ("/v1/sessions", {**run, **held}),
        ("/v1/sessions", {**run, "judge": held}),
        ("/v1/sessions", {**run, "plan": {"planner": held, "judge": fine}}),
        ("/v1/sessions", {**run, "plan": {"planner": fine, "judge": held}}),
        ("/v1/tasks", {**task, "attempts": [fine, held]}),
        ("/v1/tasks", {**task, "judge": held}),
    ]:
        status, answer = _post(running, path, json.dumps(body).encode())
        assert (status, answer["error"]["message"]) == (400, "Its sandbox is not set up."), body
    assert running.core.store.last_seq() == 0, "nothing was started"
    # What is wrong with a judge or a plan is still said as such.
    for wrong in ({"judge": "held"}, {"plan": {"planner": "held"}}, {"plan": {"judge": 1}}):
        status, answer = _post(running, "/v1/sessions", json.dumps({**run, **wrong}).encode())
        assert status == 400 and "sandbox" not in answer["error"]["message"], answer


def test_a_log_that_cannot_be_written_is_no_internal_error(daemon: Running, repo: Path) -> None:
    good = json.dumps({"harness": "mock", "prompt": "hi", "cwd": str(repo)}).encode()
    full(daemon.core.store)
    status, body = _post(daemon, "/v1/sessions", good)
    assert (status, body["error"]["code"]) == (507, "log_not_written")
    assert "could not write its log: database or disk is full" in body["error"]["message"]
    room(daemon.core.store)
    assert _post(daemon, "/v1/sessions", good)[0] == 201


def test_missing_things_are_404_and_wrong_verbs_405(daemon: Running) -> None:
    headers = _auth(daemon)
    for method, path, expected in [
        ("GET", "/v1/sessions/ses_missing", 404),
        ("POST", "/v1/sessions/ses_missing/cancel", 404),
        ("GET", "/v1/nothing-here", 404),
        ("GET", "/index.html", 404),  # "/" is the web screen; only its fixed paths are served
        ("DELETE", "/v1/sessions", 405),
        ("GET", "/v1/events?after=soon", 400),
        ("GET", "/v1/events?after=-1", 400),
    ]:
        status, body = call(daemon.port, method, path, headers=headers)
        assert status == expected, (method, path, body)
        assert "message" in body["error"], (method, path)

    status, body = _post(daemon, "/v1/inbox/inb_missing/resolve", b'{"decision": "approve"}')
    assert status == 404


# ------------------------------------------------------------------- restart


def test_state_survives_a_restart(start_daemon: Callable[..., Running], repo: Path) -> None:
    first = start_daemon()
    finished = _finish(first, repo, "!write kept.txt x\nall kept")
    running = _start(first, repo, SLEEPER)
    wait_until(lambda: _status(first, running) == "running")
    token = first.core.token
    first.stop()
    assert not (first.home / "daemon.json").exists()

    second = start_daemon()
    assert second.core.token == token
    sessions = {s["id"]: s for s in second.client.request("GET", "/v1/sessions")["sessions"]}
    assert sessions[finished]["status"] == "finished"
    assert sessions[finished]["result"] == "all kept"
    assert sessions[running]["status"] == "interrupted"
    kinds = sorted(item["kind"] for item in second.client.request("GET", "/v1/inbox")["items"])
    assert kinds == ["interrupted", "review"]
    # The stopped daemon wrote the interruption itself; the new one must not write it again.
    interruptions = second.client.request(
        "GET", "/v1/events", params={"types": ev.SESSION_INTERRUPTED}
    )["events"]
    assert len(interruptions) == 1


def test_a_daemon_that_crashed_mid_session_is_cleaned_up_after(
    start_daemon: Callable[..., Running], tmp_path: Path, repo: Path
) -> None:
    # A daemon that was killed outright leaves a session marked as running in the log.
    home = Paths(tmp_path / "home").ensure()
    log = EventStore(home.db)
    log.append(
        ev.SESSION_CREATED,
        actor="user",
        session_id="ses_orphan",
        data={"harness": "mock", "prompt": "long job", "cwd": str(repo)},
    )
    log.append(
        ev.SESSION_STARTED,
        actor="agent",
        session_id="ses_orphan",
        data={"harness_session_id": "mock-1"},
    )
    log.close()

    running = start_daemon()
    assert _status(running, "ses_orphan") == "interrupted"
    [item] = running.client.request("GET", "/v1/inbox")["items"]
    assert (item["kind"], item["session_id"]) == ("interrupted", "ses_orphan")
    assert running.client.request("GET", "/v1/health")["active_sessions"] == 0


def test_followers_see_a_session_end_when_the_daemon_stops(daemon: Running, repo: Path) -> None:
    session_id = _start(daemon, repo, SLEEPER)
    stream = daemon.client.events(session_id=session_id)
    for event in stream:
        if event["type"] == ev.SESSION_STARTED:
            break

    daemon.daemon.stop()
    rest = [event["type"] for event in stream]  # the stream ends by itself
    assert rest[-2:] == [ev.SESSION_INTERRUPTED, ev.INBOX_OPENED]
    daemon.stop()


# -------------------------------------------------------------------- review


def test_the_diff_of_a_session_is_served(daemon: Running, repo: Path) -> None:
    session_id = _finish(daemon, repo, "!write notes.txt first draft\ndone")
    found = daemon.client.request("GET", f"/v1/sessions/{session_id}/diff")
    assert found["scope"] == "review" and not found["truncated"]
    assert found["files"] == [{"path": "notes.txt", "added": 1, "deleted": 0}]
    assert "+first draft" in found["patch"]
    this_round = daemon.client.request(
        "GET", f"/v1/sessions/{session_id}/diff", params={"scope": "round"}
    )
    assert this_round["patch"] == found["patch"]

    status, body = call(
        daemon.port, "GET", f"/v1/sessions/{session_id}/diff?scope=nonsense", headers=_auth(daemon)
    )
    assert (status, body["error"]["code"]) == (400, "bad_request")
    status, body = call(daemon.port, "GET", "/v1/sessions/ses_none/diff", headers=_auth(daemon))
    assert (status, body["error"]["code"]) == (404, "not_found")
    status, _ = call(daemon.port, "GET", f"/v1/sessions/{session_id}/diff")
    assert status == 401, "the diff is behind the token like everything else"


def test_a_running_session_has_no_diff_yet(daemon: Running, repo: Path) -> None:
    session_id = _start(daemon, repo, SLEEPER)
    wait_until(lambda: _status(daemon, session_id) == "running")
    status, body = call(
        daemon.port, "GET", f"/v1/sessions/{session_id}/diff", headers=_auth(daemon)
    )
    assert (status, body["error"]["code"]) == (409, "conflict")
    daemon.client.request("POST", f"/v1/sessions/{session_id}/cancel")


def test_work_is_sent_back_through_the_api(daemon: Running, repo: Path) -> None:
    first = _finish(daemon, repo, "!write a.txt first\ndone")
    [item] = daemon.client.request("GET", "/v1/inbox")["items"]

    with pytest.raises(CliError, match="needs a note"):
        daemon.client.request(
            "POST", f"/v1/inbox/{item['id']}/resolve", body={"decision": "send_back"}
        )
    outcome = daemon.client.request(
        "POST",
        f"/v1/inbox/{item['id']}/resolve",
        body={"decision": "send_back", "note": "add b\n!write b.txt second"},
    )
    second = outcome["continued_session_id"]
    wait_until(lambda: _status(daemon, second) not in ("starting", "running"))

    session = daemon.client.request("GET", f"/v1/sessions/{second}")["session"]
    assert (session["parent_id"], session["root_id"]) == (first, first)
    assert (session["reason"], session["round"], session["role"]) == ("sent_back", 1, "worker")
    [again] = daemon.client.request("GET", "/v1/inbox")["items"]
    assert again["data"]["paths"] == ["a.txt", "b.txt"]

    with pytest.raises(CliError, match="decision must be one of"):
        daemon.client.request(
            "POST", f"/v1/inbox/{again['id']}/resolve", body={"decision": "superseded"}
        )
