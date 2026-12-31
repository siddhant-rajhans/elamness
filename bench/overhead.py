"""What Elamness adds to a run: characters in the agent's first request, and time.

    uv run python bench/overhead.py [--agent claude] [--agent codex] [--runs 20] [--json FILE]

It starts the real `claude` or `codex` with a scratch configuration that points it at a
stand-in for the model API on this machine (tests/standin_api.py), so nothing is spent, no
sign-in is used and nothing leaves the computer. The stand-in keeps what it was sent:

- **The fixed part.** The same short prompt goes to the bare program and to the program as
  Elamness starts it in each role. Their first requests differ only in what the harness put
  there. A model call carries all of it again each time, at the cached price at best.
- **The time.** The bare program and a whole Elamness run take turns, so a slow moment of the
  computer falls on both. An Elamness run also freezes the folder before and after, in git.

Characters are counted, not tokens: the makers' tokenizers are not public. As a rough
guide, 3 to 4 characters of English or JSON are one token.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import statistics
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from common import StandIn, configure, repository, version

from elamness.agents import default_adapters
from elamness.agents.base import RunRequest
from elamness.agents.env import child_env
from elamness.sessions import SessionManager
from elamness.state import State
from elamness.store import EventStore

PROMPT = "Say ok."
FILES = {"hello.py": "print('hello')\n"}
BARE = {
    "claude": ["claude", "-p", "--output-format", "stream-json", "--verbose"],
    "codex": ["codex", "exec", "--json"],
}
MODELS = {
    "claude": ("claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-4-5"),
    "codex": ("gpt-6.2-sol",),
}
ROLES: dict[str, dict[str, bool]] = {
    "worker": {},
    "planner": {"read_only": True},
    "judge on a plan": {"read_only": True, "independent": True},
    "judge on a result": {"read_only": True, "no_tools": True, "independent": True},
}


def size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False)) if value else 0


def tools_of(body: dict[str, Any]) -> list[dict[str, Any]]:
    """The tool definitions in a request, in either API's shape."""
    found = list(body.get("tools") or [])
    for item in body.get("input") or []:
        found += item.get("tools") or []
    return found


def first_request(api: StandIn, argv: list[str], cwd: Path, env: dict[str, str]) -> dict[str, Any]:
    api.requests.clear()
    done = subprocess.run(
        argv, input=PROMPT, cwd=cwd, env=env, text=True, capture_output=True, timeout=180
    )
    calls = api.model_calls()
    if not calls:
        raise SystemExit(f"{argv[0]} asked no model: {done.stderr[-500:]}")
    return calls[0]["body"]


def fixed_part(agent: str, model: str, tmp: Path) -> list[dict[str, Any]]:
    """The first request of the bare program and of each role, for one model."""
    rows = []
    with StandIn() as api:
        named = configure(agent, tmp / "home", api.url)
        os.environ.update(named)
        repo = repository(tmp / "repo", FILES)
        adapter = default_adapters()[agent]
        bare = [*BARE[agent], "--model", model, *(["-"] if agent == "codex" else [])]
        launches = {"the program alone": (bare, {})}
        for role, options in ROLES.items():
            launch = adapter.launch(RunRequest(PROMPT, repo, model=model, **options))
            launches[role] = (launch.argv, dict(launch.env))
        for role, (argv, more) in launches.items():
            body = first_request(api, argv, repo, {**child_env(), **more})
            tools = tools_of(body)
            rows.append(
                {
                    "agent": agent,
                    "model": model,
                    "run": role,
                    "characters": size(body),
                    "tool_characters": size(tools),
                    "tools": len(tools),
                }
            )
    return rows


async def _through_elamness(manager: SessionManager, agent: str, model: str, repo: Path) -> float:
    began = time.perf_counter()
    session = manager.start(harness=agent, prompt=PROMPT, cwd=repo, model=model)
    await manager.wait(session)
    return time.perf_counter() - began


def added_time(agent: str, model: str, runs: int, tmp: Path) -> dict[str, Any]:
    """Seconds for the bare program and for a whole Elamness run, taking turns."""
    with StandIn() as api:
        os.environ.update(configure(agent, tmp / "home", api.url))
        repo = repository(tmp / "repo", FILES)
        store, state = EventStore(tmp / "events.db"), State()
        store.subscribe(state.apply)
        bare = [*BARE[agent], "--model", model, *(["-"] if agent == "codex" else [])]
        alone: list[float] = []
        through: list[float] = []

        async def measure() -> None:
            manager = SessionManager(
                store, state, default_adapters(), allowed_roots=[tmp], objects=tmp / "objects"
            )
            for turn in range(runs + 1):
                began = time.perf_counter()
                await asyncio.to_thread(first_request, api, bare, repo, child_env())
                one = time.perf_counter() - began
                two = await _through_elamness(manager, agent, model, repo)
                if turn:  # the first of each warms the computer's caches
                    alone.append(one)
                    through.append(two)

        asyncio.run(measure())
        ended = {session.status for session in state.sessions.values()}
        if ended != {"finished"}:
            raise SystemExit(f"a run did not finish: {ended}")
    gaps = sorted(two - one for one, two in zip(alone, through, strict=True))
    return {
        "agent": agent,
        "model": model,
        "runs": runs,
        "alone_median_s": round(statistics.median(alone), 3),
        "elamness_median_s": round(statistics.median(through), 3),
        "added_median_s": round(statistics.median(gaps), 3),
        "added_middle_half_s": [round(gaps[runs // 4], 3), round(gaps[-1 - runs // 4], 3)],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--agent", action="append", choices=sorted(BARE), help="default: both")
    parser.add_argument("--model", action="append", help="default: a few of each maker's")
    parser.add_argument("--runs", type=int, default=20, help="timed pairs per agent; 0 for none")
    parser.add_argument("--json", type=Path, help="write the numbers here too")
    args = parser.parse_args()
    found: dict[str, Any] = {"versions": {}, "fixed_part": [], "time": []}
    for agent in args.agent or sorted(BARE):
        if shutil.which(agent) is None:
            print(f"{agent} is not installed here; skipped")
            continue
        found["versions"][agent] = version(agent)
        print(f"\n{agent} ({found['versions'][agent]})")
        print(f"{'model':20s} {'run':24s} {'characters':>10s} {'of tools':>9s} {'tools':>6s}")
        models = args.model or MODELS[agent]
        for model in models:
            with tempfile.TemporaryDirectory() as tmp:
                rows = fixed_part(agent, model, Path(tmp).resolve())
            found["fixed_part"] += rows
            for row in rows:
                print(
                    f"{model:20s} {row['run']:24s} {row['characters']:10,d} "
                    f"{row['tool_characters']:9,d} {row['tools']:6d}"
                )
        if args.runs:
            with tempfile.TemporaryDirectory() as tmp:
                timed = added_time(agent, models[0], args.runs, Path(tmp).resolve())
            found["time"].append(timed)
            low, high = timed["added_middle_half_s"]
            print(
                f"time: alone {timed['alone_median_s']} s, through Elamness "
                f"{timed['elamness_median_s']} s; it adds {timed['added_median_s']} s "
                f"(middle half of {args.runs} pairs: {low} to {high} s)"
            )
    if args.json:
        args.json.write_text(json.dumps(found, indent=1) + "\n")


if __name__ == "__main__":
    main()
