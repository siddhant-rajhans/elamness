"""Checks run in the real sandbox.

Skipped where this machine has no usable sandbox, and failing instead when
ELAMNESS_REQUIRE_SANDBOX=1 is set, as CI sets it. They are built on the `host`
fixture of `tests/test_sandbox.py`: on Linux the sandbox mounts its scratch
directory over /tmp, so these must run with a base directory elsewhere.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from test_judge import settle
from test_sandbox import fresh_detection, host, real  # noqa: F401 - fixtures used below
from test_sessions import Rig

from elamness import sandbox

pytestmark = pytest.mark.anyio
SECRET = "token-the-check-must-not-see"


def _rig(base: Path) -> tuple[Rig, Path]:
    state = base / "state"
    state.mkdir()
    (state / "token").write_text(SECRET)
    return Rig(base / "work", state_home=state), state


async def _checked(rig: Rig, repo: Path, prompt: str, command: str, **extra: Any) -> dict:
    first = rig.manager.start(
        harness="mock", prompt=prompt, cwd=repo, check={"command": command, **extra}
    )
    await settle(rig)
    return rig.state.checks[first][0]


async def test_real_a_check_passes_in_the_sandbox(host: Path, repo: Path) -> None:  # noqa: F811
    rig, _ = _rig(host)
    entry = await _checked(rig, repo, "!write done.txt yes\ndone", "test -f done.txt")
    assert entry["result"] == "pass", entry
    assert entry["sandbox"] in (sandbox.KIND_BWRAP, sandbox.KIND_SEATBELT)
    assert entry["unsandboxed"] is False
    [item] = rig.state.open_inbox()
    assert item.title.startswith("check passed; ")


async def test_real_a_check_cannot_read_the_state_directory(host: Path, repo: Path) -> None:  # noqa: F811
    rig, state = _rig(host)
    entry = await _checked(rig, repo, "hi", f"cat {state}/token", send_backs=0)
    assert entry["result"] == "fail", entry
    assert SECRET not in entry["output"]


async def test_real_a_check_cannot_plant_a_git_hook(host: Path, repo: Path) -> None:  # noqa: F811
    rig, _ = _rig(host)
    entry = await _checked(rig, repo, "hi", "echo x > .git/hooks/pre-commit", send_backs=0)
    assert entry["result"] == "fail", entry
    assert not (repo / ".git" / "hooks" / "pre-commit").exists()


async def test_real_a_protected_path_a_check_makes_stops_the_loop(
    host: Path,  # noqa: F811
    repo: Path,
) -> None:
    rig, _ = _rig(host)
    entry = await _checked(rig, repo, "hi", "mkdir .claude", send_backs=3)
    # On Linux it can be made, and is found afterwards; on macOS it cannot be made.
    if (repo / ".claude").exists():
        assert (entry["result"], entry["appeared"]) == ("tampered", [".claude"])
    else:
        assert entry["result"] == "fail"
    if entry["result"] == "tampered":
        assert len([s for s in rig.state.sessions.values() if s.role == "worker"]) == 1
