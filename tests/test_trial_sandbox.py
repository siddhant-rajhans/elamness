"""A whole trial in the real sandbox: its checks, and the command that gets a copy ready.

`tests/test_trials.py` runs a trial's commands with no sandbox, so it cannot say what the
sandbox makes of a fresh copy, which lies in the state directory. Here nothing is replaced,
and on Windows cmd.exe reads the lines.

Skipped where this machine has no usable sandbox, and failing instead when
ELAMNESS_REQUIRE_SANDBOX=1 is set, as CI sets it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from helpers import git
from test_skills import skill
from test_tasks import settle
from test_trials import HELPS, Bench, stop

from elamness import sandbox, system
from elamness.agents.mock import MockAdapter
from elamness.config import Paths
from elamness.core import Core

if system.WINDOWS:
    from test_sandbox_windows import host

    # Needs what the setup makes. Then it says what the scripted agent has to do, which that
    # does when it is sent back.
    CHECK = "type ready.txt || exit 9 & echo !write done.txt ok& if not exist done.txt exit 1"
    SETUP = (
        'type "{token}" >nul 2>&1 && exit 7'
        ' || (if not exist "%npm_config_cache%" mkdir "%npm_config_cache%")'
        ' & echo x>> "%npm_config_cache%\\seen"'
        ' && copy /y "%npm_config_cache%\\seen" ready.txt >nul'
    )
else:
    from test_sandbox import fresh_detection, host, real  # noqa: F401 - fixtures used below

    CHECK = "cat ready.txt || exit 9; echo '!write done.txt ok'; test -f done.txt"
    SETUP = (
        'cat "{token}" && exit 7; mkdir -p "$npm_config_cache"'
        ' && echo x >> "$npm_config_cache/seen" && cp "$npm_config_cache/seen" ready.txt'
    )

pytestmark = pytest.mark.anyio


@pytest.fixture
async def bench(host: Path) -> AsyncIterator[Bench]:  # noqa: F811
    """A project whose check needs what git ignores, with one task done in it."""
    repo = host / "project"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / ".gitignore").write_text("ready.txt\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "first")
    (repo / "ready.txt").write_text("x\n", encoding="utf-8")
    core = Core(Paths(host / "home"), allowed_roots=[repo], adapters={"mock": MockAdapter()})
    try:
        core.sessions.start(
            harness="mock", prompt="!skill tidy\ndone", cwd=repo, check={"command": CHECK}
        )
        await settle(core)
        [item] = core.state.open_inbox()
        assert item.kind == "review", item.title
        core.sessions.resolve_inbox(item.id, "approve")
        git(repo, "clean", "-q", "-f", "-d")
        yield Bench(core, repo, host / "shelf")
    finally:
        await stop(core)


async def test_real_a_trial_runs_in_the_sandbox(bench: Bench) -> None:
    core, given = bench.core, str(skill(bench.shelf, body=HELPS))
    lacking = await bench.begin(given)
    assert lacking.status == "impossible"
    assert "(--setup)" in bench.said(lacking), "it says what a fresh copy needs"

    trial = await bench.begin(given, setup=SETUP.format(token=core.paths.token), go=True)
    assert (trial.status, (trial.result or {}).get("word")) == ("finished", "helped"), bench.said(
        trial
    )
    checks = [core.state.checks[run["session_id"]][0] for run in trial.runs]
    assert {check["sandbox"] for check in checks} == {sandbox.detect().kind}
    # What the setup fetched for one copy was there for the next.
    seen = sorted(check["output"].count("x") for check in checks)
    assert len(set(seen)) == len(checks) == 8, seen

    assert git(bench.repo, "status", "--porcelain") == ""
    assert (bench.repo / "ready.txt").read_text(encoding="utf-8") == "x\n"
    assert not [path for path in core.paths.workspaces.rglob("ready.txt")]
    assert not core.trials._fetched
