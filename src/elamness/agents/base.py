"""What every harness adapter provides.

An adapter knows three things about one agent CLI: how to tell whether it is
installed and signed in, how to start it, and how to read its output stream.
It never reads the CLI's credential files and never passes a flag that skips
the CLI's own permission checks.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from ..errors import ElamError
from .env import child_env

TEXT_LIMIT = 16_000
PAYLOAD_LIMIT = 4_000

# Values that end up on an agent's command line. Nothing here may start with "-",
# so a client can never smuggle in a flag such as one that skips permission checks.
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,127}")
_ALLOW_RULE = re.compile(r"[A-Za-z][^\x00\r\n]{0,999}")
_HARNESS_SESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


@dataclass(frozen=True)
class HarnessInfo:
    name: str
    installed: bool
    path: str | None = None
    version: str | None = None
    signed_in: bool | None = None
    supports_resume: bool = False
    note: str | None = None
    # What keeps its runs from starting here although it is installed and signed in, in words
    # that say what to do about it (see `Adapter`).
    blocked: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass(frozen=True)
class RunRequest:
    prompt: str
    cwd: Path
    model: str | None = None
    allow_tools: tuple[str, ...] = ()
    resume_id: str | None = None
    # Elamness's own files. An agent has no business reading or changing them.
    protected_paths: tuple[Path, ...] = ()
    # A judge or a planner: it reads and answers, and must not change or run anything.
    read_only: bool = False
    # A judge on a result, which is read-only too: all it may judge by is in its prompt, so it
    # is handed no tool at all. A planner and a plan's judge do read the code.
    no_tools: bool = False
    # A task attempt or a judge: it neither reads nor adds to notes that other runs keep,
    # such as Claude Code's auto memory, which every worktree of one repository shares.
    # Attempts side by side are then each their own work, and a judge reads no worker's.
    independent: bool = False
    # Calls a person approved once, for this run only: (tool name, digest of the call). They
    # go in as a hook that lets each through one time (agents/once.py), never as a rule.
    once: tuple[tuple[str, str], ...] = ()
    # Where that hook marks a call used: a folder of Elamness's own, made for this run.
    once_dir: Path | None = None
    # For a run of a skill trial (trials.py): a folder beside the project that the agent may
    # read, and whose skills it has too; and the installed skills this run goes without.
    beside: Path | None = None
    skills_off: tuple[str, ...] = ()


@dataclass(frozen=True)
class Launch:
    argv: list[str]
    stdin_text: str | None = None
    env: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Norm:
    """One normalized event from a harness stream.

    kind is one of: started, message, tool_call, tool_result, denied, limits, usage,
    finished. A "usage" item is one model call and what it used (see `usage_item`).
    A "denied" item carries a "rule": what must be allowed for the same call to pass
    next time, in the harness's own syntax, or None when no exact rule exists.
    """

    kind: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SkillPlaces:
    """Where an agent looks for skills, and how one run can have a skill or go without it."""

    # In a project, relative to its top, and the person's own, which every project has.
    project: str
    person: tuple[Path, ...]
    # Whether a run can have skills from a folder beside the project (RunRequest.beside), so
    # that nothing is put into the project, and whether one that is installed can be switched
    # off for a single run (RunRequest.skills_off).
    beside: bool = False
    switches: bool = False
    # Whether it runs in a git repository only.
    needs_git: bool = False


class StreamParser(Protocol):
    def feed(self, line: str) -> list[Norm]: ...

    def close(self, returncode: int, stderr_tail: str) -> list[Norm]: ...


class Adapter(Protocol):
    """An agent CLI. It may also set `cost_covers_conversation = True` when the cost it
    reports for a resumed run is the whole conversation's so far, not that run's.

    And it may have `blocked() -> str | None`: why no run of it can start on this computer
    now, in words for a person, or None. It is asked before each run, off the event loop,
    because the agent's own program may have to answer; a run it gives a reason for does not
    start.

    And `skill_places() -> SkillPlaces`, without which no skill can be tried with it."""

    name: str
    supports_resume: bool

    def detect(self) -> HarnessInfo: ...

    def launch(self, request: RunRequest) -> Launch: ...

    def parser(self) -> StreamParser: ...

    def workspace_rules(self, workspace: Path) -> list[str]:
        """Allow rules a worker gets from the start in a workspace of its own."""
        ...

    def connection(self) -> dict[str, Any]:
        """How a run is connected, for what the agent's own stream does not say.

        Keys, each only when known: `harness_version`, `billing` ("subscription" or
        "api_key") and `billing_source` (the agent's own word for it). It runs off the
        event loop when a session starts, and must be quick and never raise.
        """
        ...


SUBSCRIPTION = "subscription"
API_KEY = "api_key"


def billing_of(key_source: Any) -> dict[str, str]:
    """How a run is billed, from the key source the agent itself reported.

    "none" means the agent uses no API key: the run is on the person's own sign-in. Any
    other word names where its API key came from. Anything else is not known, and then
    nothing is said: a missing value never counts as a subscription.
    """
    if not isinstance(key_source, str) or not key_source.strip():
        return {}
    source = truncate(key_source, 200)
    if key_source == "none":
        return {"billing": SUBSCRIPTION, "billing_source": source}
    return {"billing": API_KEY, "billing_source": source}


def _tokens(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def usage_item(
    message_id: Any,
    model: Any,
    usage: Any,
    *,
    final: bool,
    parent_tool_use_id: Any = None,
) -> Norm:
    """One "usage" item: what one model call used, with the API's own names for counts.

    `final` is false when the output count may not be the last one the call reported.
    """
    usage = usage if isinstance(usage, dict) else {}
    split = usage.get("cache_creation")
    split = split if isinstance(split, dict) else {}
    data: dict[str, Any] = {
        "message_id": message_id if isinstance(message_id, str) else None,
        "model": truncate(model, 200) if isinstance(model, str) else None,
        "input_tokens": _tokens(usage.get("input_tokens")),
        "output_tokens": _tokens(usage.get("output_tokens")),
        "cache_read_input_tokens": _tokens(usage.get("cache_read_input_tokens")),
        "cache_creation_input_tokens": _tokens(usage.get("cache_creation_input_tokens")),
        "cache_creation_5m_input_tokens": _tokens(
            usage.get("cache_creation_5m_input_tokens", split.get("ephemeral_5m_input_tokens"))
        ),
        "cache_creation_1h_input_tokens": _tokens(
            usage.get("cache_creation_1h_input_tokens", split.get("ephemeral_1h_input_tokens"))
        ),
        "speed": truncate(usage["speed"], 100) if isinstance(usage.get("speed"), str) else None,
        "service_tier": truncate(usage["service_tier"], 100)
        if isinstance(usage.get("service_tier"), str)
        else None,
        "final": final,
    }
    if isinstance(parent_tool_use_id, str) and parent_tool_use_id:
        data["parent_tool_use_id"] = parent_tool_use_id
    return Norm("usage", data)


def check_model(model: str | None) -> str | None:
    if model is None:
        return None
    if not _MODEL.fullmatch(model):
        raise ElamError(f"not a valid model name: {model!r}")
    return model


def check_allow_rule(rule: str) -> str:
    if not _ALLOW_RULE.fullmatch(rule):
        raise ElamError(f"not a valid allow rule: {rule!r}")
    return rule


def check_harness_session(value: str | None) -> str | None:
    """Session ids come from the agent's own output; they are checked like any other input."""
    if value is None:
        return None
    if not _HARNESS_SESSION.fullmatch(value):
        raise ElamError("the agent reported a session id that cannot be passed back to it")
    return value


def truncate(text: str, limit: int = TEXT_LIMIT) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"... [{len(text) - limit} more characters]"


def compact(value: Any, limit: int = PAYLOAD_LIMIT) -> Any:
    """Keep small payloads as they are; replace large ones with a truncated preview."""
    try:
        encoded = json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return truncate(str(value), limit)
    if len(encoded) <= limit:
        return value
    return {"truncated": True, "preview": encoded[:limit]}


def trim(value: Any, limit: int = 1_000) -> Any:
    """Keep the shape of a payload but cut long strings, so its keys stay readable."""
    if isinstance(value, str):
        return truncate(value, limit)
    if isinstance(value, dict):
        return {str(key): trim(item, limit) for key, item in list(value.items())[:50]}
    if isinstance(value, list):
        return [trim(item, limit) for item in value[:50]]
    return value


def digest(value: Any) -> str:
    """A fingerprint of a tool call's whole input, or of its whole result, taken before
    either is shortened for the log, so an exact repeat can be told from any other call.
    Keys are sorted; the order inside a list and the type of each value both count."""
    encoded = json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str
    )
    return hashlib.sha256(encoded.encode("utf-8", "surrogatepass")).hexdigest()[:32]


def shrink(value: Any) -> Any:
    """What is stored for a tool's input: readable keys, bounded size."""
    return compact(trim(value), 8_000)


def skill_names(said: list[Any]) -> list[str]:
    """The skills an agent says a run has, by name, bounded like everything it says."""
    return [truncate(name, 200) for name in said[:500] if isinstance(name, str)]


def probe(argv: list[str], timeout: float = 10.0, *, errors: bool = True) -> tuple[int, str]:
    """Run a short status command with the agent environment. Returns (code, output), the
    output with what it wrote to its error stream unless that is not wanted."""
    try:
        done = subprocess.run(  # noqa: S603 - argv is built by the adapter, no shell
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if errors else subprocess.DEVNULL,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=child_env(),
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 127, ""
    return done.returncode, done.stdout
