"""What the benchmarks share: real agent programs on a stand-in for the model API."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

from standin_api import Refusal, StandIn  # noqa: E402

from elamness import system  # noqa: E402
from elamness.agents.env import child_env  # noqa: E402

__all__ = [
    "KEY",
    "Refusal",
    "StandIn",
    "configure",
    "position",
    "program",
    "repository",
    "version",
]

KEY = "sk-standin-local-not-a-key"


def program(agent: str) -> list[str]:
    """The words that start an agent's program, found the way Elamness finds it."""
    return system.command(agent) or [agent]


def configure(
    agent: str, home: Path, url: str, more: dict[str, str] | None = None
) -> dict[str, str]:
    """A scratch configuration on a made-up key, and the variable that names it. `more` are
    variables Claude Code sets for itself."""
    home.mkdir()
    if agent == "claude":
        env = {
            "ANTHROPIC_BASE_URL": url,
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "DISABLE_AUTOUPDATER": "1",
            **(more or {}),
        }
        settings = {"apiKeyHelper": f"echo {KEY}", "env": env}
        (home / "settings.json").write_text(json.dumps(settings))
        return {"CLAUDE_CONFIG_DIR": str(home)}
    (home / "config.toml").write_text(
        'model_provider = "standin"\n\n[model_providers.standin]\nname = "Stand-in"\n'
        f'base_url = "{url}/v1"\nwire_api = "responses"\nrequires_openai_auth = true\n'
    )
    named = {"CODEX_HOME": str(home)}
    subprocess.run(
        [*program("codex"), "login", "--with-api-key"],
        input=KEY + "\n",
        env={**child_env(), **named},
        text=True,
        capture_output=True,
        check=True,
        timeout=60,
    )
    return named


def repository(folder: Path, files: dict[str, str], unseen: str = "") -> Path:
    """A git repository with one commit: these files and what the folder already holds, apart
    from the name in `unseen`, which git is told not to look at."""
    folder.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text, encoding="utf-8", newline="\n")
    git = ["git", "-C", str(folder), "-c", "user.name=bench"]
    git += ["-c", "user.email=bench@example.invalid", "-c", "commit.gpgsign=false"]
    git += ["-c", "core.autocrlf=false"]
    subprocess.run([*git, "init", "-q"], check=True)
    if unseen:
        (folder / ".git" / "info").mkdir(exist_ok=True)
        (folder / ".git" / "info" / "exclude").write_text(f"/{unseen}/\n")
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "start"], check=True)
    return folder


def position(body: dict[str, Any]) -> tuple[int, int]:
    """Which prompt a conversation is at, and how many times the agent has called tools since."""
    turn = step = 0
    for message in body.get("messages") or []:
        if message.get("role") != "assistant":
            continue
        content = message.get("content")
        if content and any(block.get("type") == "tool_use" for block in content):
            step += 1
        else:
            turn, step = turn + 1, 0
    return turn, step


def version(agent: str) -> str:
    """What the program says its version is."""
    done = subprocess.run(
        [*program(agent), "--version"], capture_output=True, text=True, timeout=30
    )
    return done.stdout.strip()
