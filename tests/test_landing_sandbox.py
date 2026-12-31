"""A landing's check in the real sandbox.

Skipped where this machine has no usable sandbox, and failing instead when
ELAMNESS_REQUIRE_SANDBOX=1 is set, as CI sets it. Built on the `host` fixture of
`tests/test_sandbox.py`: on Linux the sandbox mounts its scratch directory over /tmp,
so these must run with a base directory elsewhere.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from helpers import git, set_home
from test_landing import accepted, commit_on, land, leftovers, stop
from test_sandbox import fresh_detection, host, real  # noqa: F401 - fixtures used below

from elamness import sandbox
from elamness.agents.mock import MockAdapter
from elamness.config import Paths
from elamness.core import Core

pytestmark = pytest.mark.anyio


@pytest.fixture
async def core(
    host: Path,  # noqa: F811
    work: Path,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[Core]:
    empty = host / "empty-home"
    empty.mkdir()
    set_home(monkeypatch, empty)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(empty / ".config"))
    git(repo, "config", "user.name", "Person")
    git(repo, "config", "user.email", "person@example.invalid")
    made = Core(
        Paths(host / "home"), allowed_roots=[work], kill_after=0.3, adapters={"mock": MockAdapter()}
    )
    yield made
    await stop(made)


def boxed(command: str) -> dict[str, Any]:
    return {"command": command, "send_backs": 0}


async def landed_with(core: Core, repo: Path, command: str) -> Any:
    """Land a conversation whose check is `command`, with a merge, so the check runs."""
    root, _ = await accepted(core, repo, check=boxed(command))
    commit_on(repo, "other.txt", "person\n")
    return await land(core, root)


async def test_real_the_check_runs_in_the_sandbox_in_the_landings_directory(
    core: Core, repo: Path
) -> None:
    found = await landed_with(
        core, repo, 'pwd; case "$(pwd)" in */landings/lnd_*) exit 0;; esac; exit 1'
    )
    assert found.status == "landed", found.why
    assert found.check_result == "pass" and found.check_sandbox in (
        sandbox.KIND_BWRAP,
        sandbox.KIND_SEATBELT,
    )
    assert str(core.paths.landings / found.id) in found.check_output
    assert leftovers(core) == []


async def test_real_the_check_cannot_read_the_token(core: Core, repo: Path) -> None:
    found = await landed_with(core, repo, f"cat {core.paths.token}")
    assert found.status == "check_failed" and found.check_result == "fail"
    assert core.token not in found.check_output
    assert leftovers(core) == []


async def test_real_the_check_cannot_write_to_the_repositorys_git_directory(
    core: Core, repo: Path
) -> None:
    hook = repo / ".git" / "hooks" / "pre-commit"
    found = await landed_with(core, repo, f"echo x > {hook} && echo x >> .git")
    assert found.status == "check_failed"
    assert not hook.exists()
