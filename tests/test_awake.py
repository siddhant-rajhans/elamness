"""Keeping the Mac awake: held while anything runs, let go a minute after, never on its own
after it was ended three times, and a real caffeinate on a Mac."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import Running
from helpers import wait_until

from elamness import cli, system
from elamness.awake import MAX_LOST, KeepAwake, caffeinate_argv

HOLDER = [sys.executable, "-c", "import time; time.sleep(600)"]


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_held_while_busy_and_let_go_a_minute_after() -> None:
    clock = Clock()
    awake = KeepAwake(argv=HOLDER, clock=clock, release_after=60)
    try:
        awake.update(False)
        assert not awake.holding, "nothing runs, nothing held"
        awake.update(True)
        assert awake.holding and awake.to_dict()["holding"] is True
        first = awake._process
        clock.now = 30
        awake.update(False)
        clock.now = 80
        awake.update(False)
        assert awake.holding, "the gap between a worker and its check keeps the hold"
        awake.update(True)
        assert awake._process is first, "taken once, not again"
        clock.now = 100
        awake.update(False)
        clock.now = 160
        awake.update(False)
        assert not awake.holding
        assert first is not None and first.poll() is not None, "the holder ended"
    finally:
        awake.release()


def test_a_hold_someone_ends_is_taken_again_but_not_past_three_times() -> None:
    awake = KeepAwake(argv=HOLDER)
    try:
        for _ in range(MAX_LOST):
            awake.update(True)
            assert awake._process is not None
            awake._process.kill()
            awake._process.wait()
        awake.update(True)
        assert not awake.holding
        assert "ended by itself 3 times" in str(awake.to_dict()["why_not"])
        assert awake.to_dict()["on"] is False
    finally:
        awake.release()


def test_off_or_missing_holds_nothing_and_says_why() -> None:
    off = KeepAwake(enabled=False, argv=HOLDER)
    off.update(True)
    assert not off.holding and off.to_dict()["why_not"] == "turned off with --allow-sleep"
    missing = KeepAwake(find=lambda: None)
    missing.update(True)
    assert not missing.holding
    assert missing.to_dict()["why_not"] == (
        "it needs caffeinate on macOS or systemd-inhibit on Linux"
    )
    broken = KeepAwake(argv=["/nonexistent/caffeinate"])
    broken.update(True)
    assert not broken.holding and "cannot start" in str(broken.to_dict()["why_not"])


def test_the_holder_gets_the_allowlisted_environment() -> None:
    awake = KeepAwake(
        argv=[
            sys.executable,
            "-c",
            "import os, sys; sys.exit(0 if 'SECRET_X' in os.environ else 7)",
        ]
    )
    os.environ["SECRET_X"] = "1"
    try:
        awake.update(True)
        assert awake._process is not None
        assert awake._process.wait(timeout=10) == 7
    finally:
        del os.environ["SECRET_X"]
        awake.release()


def test_the_daemon_holds_while_a_run_goes_and_status_says_so(
    start_daemon: Callable[..., Running], repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    running = start_daemon(keep_awake=KeepAwake(argv=HOLDER, release_after=0.2), awake_every=0.05)
    awake = running.core.awake
    assert not running.core.busy()
    started = running.client.request(
        "POST",
        "/v1/sessions",
        body={"harness": "mock", "prompt": "!sleep 3\ndone", "cwd": str(repo)},
    )["session"]
    wait_until(lambda: awake.holding, timeout=15)
    capsys.readouterr()
    assert cli.main(["--home", str(running.home), "status"]) == 0
    assert "sleep      kept awake now, while agents run" in capsys.readouterr().out
    wait_until(lambda: running.core.state.sessions[started["id"]].status == "finished", timeout=30)
    wait_until(lambda: not awake.holding, timeout=15)
    running.stop()
    assert not awake.holding


@pytest.mark.skipif(caffeinate_argv() is None, reason="caffeinate is on macOS only")
def test_a_real_caffeinate_holds_an_assertion_and_ends_with_the_process_it_watches() -> None:
    watched = subprocess.Popen(HOLDER)
    awake = KeepAwake(argv=caffeinate_argv(watched.pid))
    try:
        awake.update(True)
        assert awake._process is not None
        pid = awake._process.pid

        def asserted() -> bool:
            out = subprocess.run(
                ["/usr/bin/pmset", "-g", "assertions"], capture_output=True, timeout=20
            ).stdout.decode("utf-8", "replace")
            return any(
                f"pid {pid}(caffeinate)" in line and "PreventUserIdleSystemSleep" in line
                for line in out.splitlines()
            )

        wait_until(asserted, timeout=15)
        watched.kill()
        watched.wait()
        # -w: the hold ends with the process it watches, as it would with a killed daemon.
        wait_until(
            lambda: awake._process is not None and awake._process.poll() is not None, timeout=15
        )
    finally:
        awake.release()
        if watched.poll() is None:
            watched.kill()


@pytest.mark.skipif(
    system.WINDOWS or system.stay_awake(1) is None,
    reason="systemd-inhibit is on Linux with systemd only",
)
def test_a_real_inhibitor_is_listed_and_ends_with_the_process_it_watches() -> None:
    # A container can have the command and no login service to answer it.
    try:
        asked = subprocess.run(
            ["systemd-inhibit", "--list", "--no-pager"], capture_output=True, timeout=10
        )
    except subprocess.TimeoutExpired:
        pytest.skip("no login service answers here")
    if asked.returncode:
        pytest.skip("no login service answers here")
    watched = subprocess.Popen(HOLDER)
    awake = KeepAwake(argv=system.stay_awake(watched.pid))
    try:
        awake.update(True)

        def listed() -> bool:
            out = subprocess.run(
                ["systemd-inhibit", "--list", "--no-pager"], capture_output=True, timeout=20
            ).stdout.decode("utf-8", "replace")
            return "Elamness" in out

        try:
            wait_until(listed, timeout=15)
        except AssertionError:
            if not awake.holding:
                pytest.skip("this session may not take an inhibitor")
            raise
        watched.kill()
        watched.wait()
        wait_until(lambda: not awake.holding, timeout=15)
    finally:
        awake.release()
        if watched.poll() is None:
            watched.kill()


@pytest.mark.skipif(not system.WINDOWS, reason="Windows only")
def test_a_real_hold_on_windows_is_known_to_windows_and_let_go() -> None:
    awake = KeepAwake()

    def requests() -> str:
        done = subprocess.run(["powercfg", "/requests"], capture_output=True, timeout=20)
        if done.returncode:
            pytest.skip("powercfg /requests needs an administrator")
        return done.stdout.decode("utf-8", "replace").lower()

    try:
        awake.update(True)
        wait_until(lambda: "python" in requests(), timeout=15)
        assert awake.holding
        awake.release()
        wait_until(lambda: "python" not in requests(), timeout=15)
    finally:
        awake.release()
