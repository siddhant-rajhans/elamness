"""A log that cannot be written, most often because the disk is full. No agent goes on with
nobody to see what it does, and what ended meanwhile still reaches the person.

The log refuses events here through a trigger, so a test can choose which ones it takes: a
disk that is nearly full may still take a small event and not a large one. `test_store.py`
fills a real log.
"""

from __future__ import annotations

import asyncio
import errno
import gc
import time
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import Running
from helpers import full, room, wait_until
from test_check import plain
from test_judge import PASS, ScriptedJudge
from test_landing import settle
from test_sessions import until

from elamness import cli, sandbox, store
from elamness import core as core_module
from elamness import events as ev
from elamness.agents.mock import MockAdapter
from elamness.config import Paths
from elamness.core import Core
from elamness.errors import LogNotWritten
from elamness.sandbox import SandboxInfo

pytestmark = pytest.mark.anyio

WRITES = "!write a.txt first\ndone"
REFUSED = "Elamness could not write its log: database or disk is full"
WHY = "Elamness could not write its log when this ended: database or disk is full"


@pytest.fixture(autouse=True)
def no_sandbox() -> Iterator[None]:
    sandbox._detected = SandboxInfo("bwrap", False, None, "bwrap is not installed")
    yield
    sandbox.reset_detect()


@pytest.fixture
async def make_core(tmp_path: Path, work: Path) -> AsyncIterator[Callable[[], Core]]:
    made: list[Core] = []

    def make() -> Core:
        judge = ScriptedJudge([PASS])
        adapters = {"mock": MockAdapter(), judge.name: judge}
        core = Core(
            Paths(tmp_path / "home"), allowed_roots=[work], kill_after=0.3, adapters=adapters
        )
        made.append(core)
        return core

    yield make
    for core in made:
        if core._lock_fd >= 0:
            await core.sessions.shutdown()
            core.close()


@pytest.fixture
def core(make_core: Callable[[], Core]) -> Core:
    return make_core()


def types(core: Core, session_id: str) -> list[str]:
    return [event.type for event in core.store.read(session_id=session_id)]


def kinds(core: Core) -> list[str]:
    return [item.kind for item in core.state.open_inbox()]


async def soon(core: Core) -> None:
    """Every agent ends well before it would by itself."""
    began = time.monotonic()
    await settle(core)
    assert time.monotonic() - began < 15, "it was not stopped"


async def test_an_agent_nobody_can_watch_is_stopped(
    core: Core, repo: Path, caplog: pytest.LogCaptureFixture
) -> None:
    prompt = "at work\n!waitfor go 60\nstill at work\n!sleep 60"
    session_id = core.sessions.start(harness="mock", prompt=prompt, cwd=repo)
    await until(lambda: ev.SESSION_MESSAGE in types(core, session_id))
    full(core.store)
    assert core.busy()
    (repo / "go").touch()
    await soon(core)
    assert core.state.sessions[session_id].status == "running", "its end is not in the log"
    assert not core.busy(), "nothing runs, so the computer may sleep"

    with pytest.raises(LogNotWritten, match=REFUSED) as said:
        core.sessions.start(harness="mock", prompt="another", cwd=repo)
    assert str(core.paths.db) in str(said.value)

    with pytest.raises(LogNotWritten):  # there is still no room
        core.settle_unwritten()
    assert core.store.missed and kinds(core) == []
    room(core.store)
    core.settle_unwritten()
    assert core.store.missed is None
    assert core.state.sessions[session_id].status == "interrupted"
    [item] = core.state.open_inbox()
    assert (item.kind, item.detail) == ("interrupted", WHY)
    core.settle_unwritten()
    assert len(core.state.inbox) == 1
    gc.collect()
    assert "never retrieved" not in caplog.text, "a full disk is no crash"


async def test_what_still_runs_is_left_alone(core: Core, repo: Path, tmp_path: Path) -> None:
    go = tmp_path / "go"
    run = core.sessions.start(harness="mock", prompt=f"!waitfor {go} 60\ndone", cwd=repo)
    check = plain(f"while [ ! -f {go} ]; do sleep 0.02; done")
    checked = core.sessions.start(harness="mock", prompt=WRITES, cwd=repo, check=check)
    await until(lambda: ev.CHECK_STARTED in types(core, checked))
    await until(lambda: ev.SESSION_STARTED in types(core, run))
    full(core.store)
    with pytest.raises(LogNotWritten):
        core.sessions.start(harness="mock", prompt="another", cwd=repo)
    room(core.store)
    core.settle_unwritten()
    go.touch()
    await settle(core)
    assert core.state.sessions[run].status == "finished"
    assert [entry["result"] for entry in core.state.checks[checked]] == ["pass"]


async def test_a_failure_the_log_still_takes_says_what_it_was(core: Core, repo: Path) -> None:
    full(core.store, f"NEW.type = '{ev.SESSION_MESSAGE}'")
    session_id = core.sessions.start(harness="mock", prompt="hello\n!sleep 60", cwd=repo)
    await soon(core)
    assert core.state.sessions[session_id].status == "failed"
    [item] = core.state.open_inbox()
    assert item.kind == "failed" and item.detail.startswith(REFUSED)


async def test_nothing_is_settled_while_the_disk_is_full(
    core: Core, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = core.sessions.start(harness="mock", prompt="!sleep 60", cwd=repo)
    await until(lambda: ev.SESSION_STARTED in types(core, session_id))
    full(core.store)
    with pytest.raises(LogNotWritten):
        core.sessions.cancel(session_id)
    await soon(core)
    room(core.store)
    monkeypatch.setattr(core_module, "disk_full", lambda path: path == core.paths.home)
    core.settle_unwritten()
    assert core.store.missed and core.state.sessions[session_id].status == "running"


async def test_a_cancel_stops_the_agent_and_the_check_all_the_same(core: Core, repo: Path) -> None:
    run = core.sessions.start(harness="mock", prompt="!sleep 60", cwd=repo)
    await until(lambda: ev.SESSION_STARTED in types(core, run))
    checked = core.sessions.start(harness="mock", prompt=WRITES, cwd=repo, check=plain("sleep 60"))
    await until(lambda: ev.CHECK_STARTED in types(core, checked))
    full(core.store)
    with pytest.raises(LogNotWritten):
        core.sessions.cancel(run)
    await core.sessions.wait(run)
    assert core.busy(), "the check still runs"
    with pytest.raises(LogNotWritten):
        core.sessions.cancel(checked)
    await soon(core)
    assert not core.busy()

    room(core.store)
    core.settle_unwritten()
    assert core.state.sessions[run].status == "interrupted"
    [entry] = core.state.checks[checked]
    assert (entry["result"], entry["why"]) == ("interrupted", WHY)
    assert sorted(kinds(core)) == ["interrupted", "review"]


@pytest.mark.parametrize(
    ("refused", "options", "expected"),
    [
        (ev.INBOX_OPENED, {"prompt": WRITES}, ("review", "1 changed file to review")),
        (ev.INBOX_OPENED, {"prompt": "!fail it broke"}, ("failed", "mock session failed")),
        (
            ev.INBOX_OPENED,
            {"prompt": '!deny Bash {"command": "make"}'},
            ("permission", "mock was refused 1 tool call: Bash"),
        ),
        (
            ev.INBOX_OPENED,
            {"prompt": WRITES, "check": plain("test -f a.txt")},
            ("review", "check passed; 1 changed file to review"),
        ),
        (
            ev.CHECK_STARTED,
            {"prompt": WRITES, "check": plain("test -f a.txt")},
            ("review", "check passed; 1 changed file to review"),
        ),
        (
            ev.CHECK_FINISHED,
            {"prompt": WRITES, "check": plain("test -f a.txt")},
            ("review", f"check interrupted: {WHY}; 1 changed file to review"),
        ),
        (
            ev.JUDGE_VERDICT,
            {"prompt": WRITES, "judge": {"harness": "judge-mock"}},
            ("review", "the judge passed it; 1 changed file to review"),
        ),
    ],
    ids=["review", "failed", "refused call", "checked", "check", "check's end", "verdict"],
)
async def test_what_follows_an_end_is_done_once_the_log_takes_it(
    core: Core, repo: Path, refused: str, options: dict[str, Any], expected: tuple[str, str]
) -> None:
    full(core.store, f"NEW.type = '{refused}'")
    session_id = core.sessions.start(harness="mock", cwd=repo, **options)
    await settle(core)
    assert core.state.sessions[session_id].finished_at
    assert kinds(core) == [], "the run ended, and the person was not told"

    room(core.store)
    core.settle_unwritten()
    await settle(core)
    [item] = core.state.open_inbox()
    assert (item.kind, item.title) == expected
    assert types(core, session_id).count(refused) == 1


async def test_a_check_that_the_full_disk_breaks_is_no_crash(
    core: Core, repo: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def no_room(*_: Any) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(core.sessions, "_after_check", no_room)  # it writes too
    full(core.store, f"NEW.type = '{ev.CHECK_FINISHED}'")
    session_id = core.sessions.start(
        harness="mock", prompt=WRITES, cwd=repo, check=plain("test -f a.txt")
    )
    await settle(core)
    gc.collect()
    assert "never retrieved" not in caplog.text
    room(core.store)
    core.settle_unwritten()
    assert core.state.checks[session_id][0]["result"] == "interrupted"
    assert kinds(core) == ["review"]


async def test_a_judge_that_could_not_start_leaves_the_work_to_the_person(
    core: Core, repo: Path
) -> None:
    full(core.store, "NEW.data LIKE '%\"role\":\"judge\"%' OR NEW.type = 'judge.verdict'")
    session_id = core.sessions.start(
        harness="mock", prompt=WRITES, cwd=repo, judge={"harness": "judge-mock"}
    )
    await settle(core)
    room(core.store)
    core.settle_unwritten()
    [verdict] = core.state.verdicts[session_id]
    assert verdict["verdict"] == ev.VERDICT_NONE and REFUSED in verdict["why"]
    assert kinds(core) == ["review"]


async def test_an_older_review_still_makes_room_for_the_newer_one(core: Core, repo: Path) -> None:
    first = core.sessions.start(harness="mock", prompt=WRITES, cwd=repo)
    await settle(core)
    [older] = core.state.open_inbox()
    full(core.store, f"NEW.type = '{ev.INBOX_RESOLVED}'")
    second = core.sessions.continue_session(first, "!write b.txt second")
    await settle(core)
    assert [item.id for item in core.state.open_inbox()] == [older.id]
    room(core.store)
    core.settle_unwritten()
    [item] = core.state.open_inbox()
    assert item.session_id == second and item.data["paths"] == ["a.txt", "b.txt"]


async def test_a_newer_run_puts_the_work_before_the_person_instead(core: Core, repo: Path) -> None:
    full(core.store, f"NEW.type = '{ev.INBOX_OPENED}'")
    first = core.sessions.start(harness="mock", prompt=WRITES, cwd=repo)
    await settle(core)
    room(core.store)
    second = core.sessions.continue_session(first, "!write b.txt second")
    await settle(core)
    core.settle_unwritten()
    [item] = core.state.inbox.values()
    assert item.session_id == second and item.data["paths"] == ["a.txt", "b.txt"]


async def test_a_plan_whose_step_was_not_written_down_reaches_the_person(
    core: Core, repo: Path
) -> None:
    full(core.store, f"NEW.type IN ('{ev.PLAN_DRAFTED}', '{ev.PLAN_VERDICT}')")
    plan_id = core.sessions.start_plan(
        task="write a.txt",
        cwd=repo,
        harness="mock",
        plan={"planner": {"harness": "mock"}, "judge": {"harness": "judge-mock"}},
    )
    await settle(core)
    assert core.state.plans[plan_id].status == "planning"
    room(core.store)
    core.settle_unwritten()
    assert core.state.plans[plan_id].status != "planning"
    [item] = core.state.open_inbox()
    assert item.kind == "plan" and WHY in item.title


async def test_a_stop_ends_everything_and_the_next_start_says_so(
    make_core: Callable[[], Core], repo: Path
) -> None:
    core = make_core()
    run = core.sessions.start(harness="mock", prompt="!sleep 60", cwd=repo)
    await until(lambda: ev.SESSION_STARTED in types(core, run))
    checked = core.sessions.start(harness="mock", prompt=WRITES, cwd=repo, check=plain("sleep 60"))
    await until(lambda: ev.CHECK_STARTED in types(core, checked))
    full(core.store)
    core._stop_now()
    assert core.hub.closed
    await asyncio.wait_for(core.sessions.shutdown(), 15)
    assert not core.sessions._tasks and not core.sessions._runs
    core.close()

    again = make_core()
    assert again.state.sessions[run].status == "interrupted"
    assert sorted(kinds(again)) == ["interrupted", "review"]


async def test_a_stop_first_does_what_was_put_off(core: Core, repo: Path) -> None:
    full(core.store, f"NEW.type = '{ev.INBOX_OPENED}'")
    core.sessions.start(harness="mock", prompt=WRITES, cwd=repo)
    await settle(core)
    room(core.store)
    core._stop_now()
    assert kinds(core) == ["review"]


def test_the_person_is_told_until_there_is_room_again(
    start_daemon: Callable[..., Running],
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    no_room = True
    monkeypatch.setattr(core_module, "disk_full", lambda _: no_room)
    daemon = start_daemon(retry_every=0.05)
    body = {"harness": "mock", "prompt": "x", "cwd": str(repo)}
    assert daemon.client.request("GET", "/v1/health")["log_error"] is None
    full(daemon.core.store)
    with pytest.raises(cli.CliError, match=REFUSED):
        daemon.client.request("POST", "/v1/sessions", body=body)
    assert REFUSED in daemon.client.request("GET", "/v1/health")["log_error"]
    where = ["--home", str(daemon.home), "--port", str(daemon.port)]
    assert cli.main([*where, "status"]) == 0
    assert f"warning    {REFUSED} ({daemon.core.paths.db})" in capsys.readouterr().out
    room(daemon.core.store)
    no_room = False
    wait_until(lambda: daemon.client.request("GET", "/v1/health")["log_error"] is None)


def test_a_disk_is_full_when_hardly_anything_is_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[Path] = []

    def usage(path: Path) -> Any:
        asked.append(path)
        return type("Usage", (), {"free": left})

    monkeypatch.setattr(store.shutil, "disk_usage", usage)
    left = store.ROOM
    assert not store.disk_full(tmp_path / "not" / "there")
    left -= 1
    assert store.disk_full(tmp_path / "not" / "there")
    assert asked == [tmp_path, tmp_path]
