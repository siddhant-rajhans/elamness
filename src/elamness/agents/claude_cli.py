"""Adapter for Claude Code, through its documented headless mode.

Elamness starts the `claude` program the user installed and signed in to, with
`-p --output-format stream-json --include-partial-messages`; the last one adds the model
API's own stream events, which carry each model call's final token counts. It does not use
the Agent SDK, never reads Claude's credential files, and never passes a flag that skips
permission checks: a call Claude refuses stays refused until a person allows it. Every run
starts in Claude's default permission mode, whatever mode the person's or the folder's
settings name, the way a Codex run starts in the sandbox Elamness chose for it.
"""

from __future__ import annotations

import json
import math
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .. import failures, system
from ..errors import ElamError
from ..protected import PROTECTED_DIRS, PROTECTED_FILES
from .base import (
    HarnessInfo,
    Launch,
    Norm,
    RunRequest,
    SkillPlaces,
    billing_of,
    digest,
    probe,
    shrink,
    skill_names,
    trim,
    truncate,
    usage_item,
)
from .once import can_name, hook_settings
from .once import digest as call_digest

EDIT_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})
# The mode a run starts in: a call no rule allows is refused and reaches the inbox.
PERMISSION_MODE = "default"
# Modes stricter than that, kept when the person's or the folder's settings start Claude in
# one, since no run may get more than the person configured: plan edits and runs nothing,
# and dontAsk refuses what no rule allows without asking.
STRICTER_MODES = frozenset({"plan", "dontAsk"})
SETTINGS_BYTES = 1024 * 1024  # a settings file larger than this is not read

# Characters that mean something in a permission rule's path pattern (gitignore syntax).
PATTERN_CHARS = frozenset("*?[]{}!\\")
# In a Bash rule "*" matches any text, so a command containing one would give a rule wider
# than the command. Claude Code also checks each part of a compound command, and every
# redirect target, on its own, so one rule for the whole text would not let it through.
SHELL_CHARS = frozenset("*&|;<>`\n\r")
MAX_RULE_COMMAND = 800
# What a run that only reads is refused whatever the settings allow, since a deny rule wins
# over any allow rule. The last one is every tool of every MCP server: Elamness cannot tell
# one that reads from one that sends or changes something.
READ_ONLY_DENY = ("Edit", "Bash", "PowerShell", "WebFetch", "WebSearch", "mcp__*")
# And all it is handed. Left to the default set it would also have helper agents, workflows,
# worktrees and schedules, and every one of its model calls would carry their definitions:
# about 32,000 characters on Claude Code 2.1.352, two thirds of what a judge was sent when it
# had them (bench/overhead.py).
READING_TOOLS = "Read,Grep,Glob"
PROTECTED_REASON = (
    "a protected path: Claude Code takes no allow rule for it, so make this change yourself"
)
UNSEEN_REASON = "its input was not seen, so this exact call cannot be approved once"


class ClaudeParser:
    """Reads Claude Code's stream-json output, one JSON object per line.

    Each model call gives one "usage" item. With partial messages on, a call's counts
    come from its `message_start` and its final output count from its `message_delta`.
    Without them (an older Claude Code, or a call whose delta never came), the counts
    are those on its `assistant` lines, whose output count is not the final one, so the
    item says `final: false`.
    """

    def __init__(self) -> None:
        self._tool_inputs: dict[str, tuple[str, Any]] = {}
        # What this run said before its result that tells a provider failure apart: the
        # main agent's last typed error and the last rate-limit reading (failures.py).
        self._signal: dict[str, Any] = {}
        self._denied: set[str] = set()
        # The call being streamed, per subagent (None is the main agent).
        self._open: dict[str | None, dict[str, Any]] = {}
        # Calls seen only on assistant lines, not given yet, by message id.
        self._pending: dict[str, dict[str, Any]] = {}
        # Message ids that already have their usage item.
        self._given: set[str] = set()

    def feed(self, line: str) -> list[Norm]:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return []
        if not isinstance(event, dict):
            return []
        kind = event.get("type")
        if kind == "system":
            return self._system(event)
        if kind == "assistant":
            return self._assistant(event)
        if kind == "user":
            return self._user(event)
        if kind == "rate_limit_event":
            return self._limits(event)
        if kind == "result":
            return self._result(event)
        if kind == "stream_event":
            return self._stream(event)
        return []

    def close(self, returncode: int, stderr_tail: str) -> list[Norm]:
        return self._flush()

    def _stream(self, event: dict[str, Any]) -> list[Norm]:
        """One model API stream event: only a call's start, last counts and end matter."""
        inner = event.get("event")
        if not isinstance(inner, dict):
            return []
        parent = _parent(event)
        kind = inner.get("type")
        if kind == "message_start":
            found = self._give_open(parent, final=False)  # the previous call never ended
            message = inner.get("message")
            message = message if isinstance(message, dict) else {}
            message_id = message.get("id")
            if not isinstance(message_id, str) or message_id in self._given:
                return found
            self._pending.pop(message_id, None)
            usage = message.get("usage")
            self._open[parent] = {
                "id": message_id,
                "model": message.get("model"),
                "usage": dict(usage) if isinstance(usage, dict) else {},
                "parent": parent,
            }
            return found
        call = self._open.get(parent)
        if call is None:
            return []
        api_id = event.get("api_message_id")
        if isinstance(api_id, str) and api_id != call["id"]:
            return []  # not the call this one is streaming
        if kind == "message_delta":
            usage = inner.get("usage")
            output = usage.get("output_tokens") if isinstance(usage, dict) else None
            if not isinstance(output, int) or isinstance(output, bool):
                return []
            for key in (
                "input_tokens",
                "output_tokens",
                "cache_read_input_tokens",
                "cache_creation_input_tokens",
            ):
                value = usage.get(key)
                if isinstance(value, int) and not isinstance(value, bool):
                    call["usage"][key] = value
            if isinstance(usage.get("cache_creation"), dict):
                call["usage"]["cache_creation"] = usage["cache_creation"]
            return self._give_open(parent, final=True)
        if kind == "message_stop":
            return self._give_open(parent, final=False)
        return []

    def _give_open(self, parent: str | None, final: bool) -> list[Norm]:
        call = self._open.pop(parent, None)
        return [] if call is None else [self._give(call, final)]

    def _give(self, call: dict[str, Any], final: bool) -> Norm:
        self._given.add(call["id"])
        return usage_item(
            call["id"], call["model"], call["usage"], final=final, parent_tool_use_id=call["parent"]
        )

    def _flush(self) -> list[Norm]:
        """Every call not given yet, as not final: its last output count was never seen."""
        found = [self._give(call, False) for call in self._open.values()]
        found += [self._give(call, False) for call in self._pending.values()]
        self._open.clear()
        self._pending.clear()
        return found

    def _note_call(self, event: dict[str, Any]) -> list[Norm]:
        """Keep a call seen on an assistant line that no stream event announced."""
        message = event.get("message")
        message_id = message.get("id") if isinstance(message, dict) else None
        if not isinstance(message, dict) or not isinstance(message_id, str):
            return []
        streaming = any(call["id"] == message_id for call in self._open.values())
        if message_id in self._given or message_id in self._pending or streaming:
            return []
        parent = _parent(event)
        # A new call means the earlier one of the same agent is over.
        found = [
            self._give(self._pending.pop(key), False)
            for key in [key for key, call in self._pending.items() if call["parent"] == parent]
        ]
        self._pending[message_id] = {
            "id": message_id,
            "model": message.get("model"),
            "usage": message.get("usage"),
            "parent": parent,
        }
        return found

    def _system(self, event: dict[str, Any]) -> list[Norm]:
        subtype = event.get("subtype")
        if subtype == "init":
            skills = event.get("skills")
            return [
                Norm(
                    "started",
                    {
                        "harness_session_id": event.get("session_id"),
                        "model": event.get("model"),
                        "permission_mode": event.get("permissionMode"),
                        "harness_version": event.get("claude_code_version"),
                        # "none" means no API key is in use: the run is on the user's own login.
                        "api_key_source": event.get("apiKeySource"),
                        **billing_of(event.get("apiKeySource")),
                        # The skills this run has, by name.
                        **({"skills": skill_names(skills)} if isinstance(skills, list) else {}),
                    },
                )
            ]
        if subtype == "permission_denied":
            return self._deny(
                event.get("tool_use_id"), event.get("tool_name"), None, event.get("message")
            )
        return []

    def _deny(self, tool_use_id: Any, name: Any, tool_input: Any, message: Any) -> list[Norm]:
        if not isinstance(tool_use_id, str) or tool_use_id in self._denied:
            return []
        self._denied.add(tool_use_id)
        known_name, known_input = self._tool_inputs.get(tool_use_id, (None, None))
        name = name or known_name
        tool_input = tool_input if tool_input is not None else known_input
        rule = approval_rule(name, tool_input)
        why_not = PROTECTED_REASON if _protected_edit(name, tool_input) else None
        # Taken from the whole input, before it is cut for the record, so that it names the
        # call the agent makes again.
        found = None
        if approved_once(name, rule):
            if tool_input is None:
                rule, why_not = None, UNSEEN_REASON
            else:
                found = call_digest(name, tool_input)
        return [
            Norm(
                "denied",
                {
                    "tool_use_id": tool_use_id,
                    "tool_name": name,
                    "input": trim(tool_input if tool_input is not None else {}),
                    "message": truncate(str(message or f"{name} needs approval"), 1000),
                    "rule": rule,
                    "why_not": why_not,
                    **({"digest": found} if found else {}),
                },
            )
        ]

    def _assistant(self, event: dict[str, Any]) -> list[Norm]:
        found: list[Norm] = self._note_call(event)
        if _parent(event) is None and isinstance(event.get("error"), str):
            # The typed error of a failed API call. A subagent's may have been recovered from.
            self._signal["error"] = event["error"]
        parent = event.get("parent_tool_use_id")
        for block in _blocks(event):
            kind = block.get("type")
            if kind == "text":
                text = str(block.get("text") or "")
                if text.strip():
                    data: dict[str, Any] = {"text": truncate(text)}
                    if parent:
                        data["parent_tool_use_id"] = parent
                    found.append(Norm("message", data))
            elif kind == "tool_use":
                tool_use_id = block.get("id")
                if isinstance(tool_use_id, str):
                    self._tool_inputs[tool_use_id] = (str(block.get("name")), block.get("input"))
                data = {
                    "tool_use_id": tool_use_id,
                    "name": block.get("name"),
                    "input": shrink(block.get("input", {})),
                    "call_digest": digest([block.get("name"), _operation(block)]),
                }
                if parent:
                    data["parent_tool_use_id"] = parent
                found.append(Norm("tool_call", data))
        return found

    def _user(self, event: dict[str, Any]) -> list[Norm]:
        found: list[Norm] = []
        for block in _blocks(event):
            if block.get("type") != "tool_result":
                continue
            tool_use_id = block.get("tool_use_id")
            if tool_use_id in self._denied:
                continue  # already reported as a refusal
            found.append(
                Norm(
                    "tool_result",
                    {
                        "tool_use_id": tool_use_id,
                        "is_error": bool(block.get("is_error")),
                        "content": truncate(_text(block.get("content")), 4000),
                        "result_digest": digest(
                            [bool(block.get("is_error")), block.get("content")]
                        ),
                    },
                )
            )
        return found

    def _limits(self, event: dict[str, Any]) -> list[Norm]:
        info = event.get("rate_limit_info")
        if not isinstance(info, dict):
            return []
        self._signal["limit_status"] = info.get("status")
        self._signal["resets_at"] = _iso(info.get("resetsAt"))
        self._signal["overage"] = info.get("overageStatus")
        windows = {}
        unified = info.get("unifiedWindows")
        if isinstance(unified, dict):
            for name, window in unified.items():
                if isinstance(window, dict):
                    windows[str(name)] = {
                        "status": window.get("status"),
                        "utilization": window.get("utilization"),
                        "resets_at": _iso(window.get("resetsAt")),
                    }
        return [
            Norm(
                "limits",
                {
                    "status": info.get("status"),
                    "window": info.get("rateLimitType"),
                    "utilization": info.get("utilization"),
                    "resets_at": _iso(info.get("resetsAt")),
                    "windows": windows,
                },
            )
        ]

    def _result(self, event: dict[str, Any]) -> list[Norm]:
        # Every call goes on the record before the run finishes; nothing after it is kept.
        found: list[Norm] = self._flush()
        denials = event.get("permission_denials")
        if isinstance(denials, list):  # any refusal the stream did not report on its own
            for denial in denials:
                if isinstance(denial, dict):
                    found += self._deny(
                        denial.get("tool_use_id"),
                        denial.get("tool_name"),
                        denial.get("tool_input"),
                        None,
                    )
        ok = event.get("subtype") == "success" and not event.get("is_error")
        result = event.get("result")
        error = None
        if not ok:
            errors = event.get("errors")
            listed = "; ".join(str(item) for item in errors) if isinstance(errors, list) else ""
            error = truncate(str(result or listed or event.get("subtype") or "failed"), 2000)
        failure = None if ok else failures.claude_failure(event, self._signal)
        self._signal = {}
        usage = event.get("usage") if isinstance(event.get("usage"), dict) else {}
        models = event.get("modelUsage")
        query_cost: dict[str, float | None] = {}
        since = event.get("model_usage_since_last_result")
        if isinstance(since, dict) and since:
            costs = [
                row.get("costUSD") if isinstance(row, dict) else None for row in since.values()
            ]
            if all(
                type(cost) in (float, int) and math.isfinite(cost) and cost >= 0 for cost in costs
            ):
                query_cost["query_cost_usd"] = sum(costs)
        if event.get("subtype") == "error_during_execution" and not event.get("total_cost_usd"):
            query_cost["query_cost_usd"] = None
        found.append(
            Norm(
                "finished",
                {
                    "ok": ok,
                    "result": result if isinstance(result, str) else None,
                    "error": error,
                    "num_turns": event.get("num_turns"),
                    "cost_usd": event.get("total_cost_usd"),
                    **query_cost,
                    "usage": {
                        key: usage.get(key)
                        for key in (
                            "input_tokens",
                            "output_tokens",
                            "cache_read_input_tokens",
                            "cache_creation_input_tokens",
                        )
                        if usage.get(key) is not None
                    },
                    "stop_reason": event.get("terminal_reason") or event.get("stop_reason"),
                    "models": sorted(models) if isinstance(models, dict) else [],
                    "provider": _provider(models),
                    **({"failure": failure} if failure else {}),
                },
            )
        )
        return found


def _parent(event: dict[str, Any]) -> str | None:
    parent = event.get("parent_tool_use_id")
    return parent if isinstance(parent, str) and parent else None


def _provider(models: Any) -> str | None:
    """Who served the run, when every model in the result names the same provider."""
    if not isinstance(models, dict) or not models:
        return None
    named = {
        entry.get("provider") if isinstance(entry, dict) else None for entry in models.values()
    }
    if len(named) != 1:
        return None
    provider = named.pop()
    return truncate(provider, 100) if isinstance(provider, str) and provider else None


def approval_rule(name: Any, tool_input: Any) -> str | None:
    """The narrowest permission rule that lets this exact call through, if there is one."""
    if not isinstance(name, str) or not name:
        return None
    if name.startswith("mcp__") or name == "WebSearch":
        return name
    if not isinstance(tool_input, dict):
        return None
    if name == "Bash":
        command = tool_input.get("command")
        if (
            isinstance(command, str)
            and command.strip()
            and len(command) <= MAX_RULE_COMMAND
            and "$(" not in command
            and not any(char in SHELL_CHARS for char in command)
        ):
            return f"Bash({command})"
        return None
    if name in EDIT_TOOLS or name == "Read":
        path = tool_input.get("file_path") or tool_input.get("notebook_path")
        if _protected_edit(name, tool_input):
            return None
        pattern = _path_pattern(path)
        if pattern is None:
            return None
        return f"{'Read' if name == 'Read' else 'Edit'}({pattern})"
    if name == "WebFetch":
        host = urlsplit(str(tool_input.get("url") or "")).hostname
        return f"WebFetch(domain:{host})" if host else None
    return None


def approved_once(name: Any, rule: str | None) -> bool:
    """True for a call whose narrowest rule would let more than this call through: an MCP
    tool or a web search, which a rule names whole, or a web fetch, which it names by its
    domain. Approving such a call once lets that exact call through, once (agents/once.py)."""
    if not rule or not can_name(name):
        return False
    return rule.startswith("mcp__") or rule == "WebSearch" or rule.startswith("WebFetch(")


def _protected_edit(name: Any, tool_input: Any) -> bool:
    """True for a file edit that Claude Code refuses whatever the allow rules say."""
    if name not in EDIT_TOOLS or not isinstance(tool_input, dict):
        return False
    path = tool_input.get("file_path") or tool_input.get("notebook_path")
    if not isinstance(path, str) or not path:
        return False
    parts = [part for part in path.replace("\\", "/").split("/") if part not in ("", ".")]
    if not parts:
        return False
    if any(part in PROTECTED_DIRS for part in parts[:-1]) or parts[-1] in PROTECTED_FILES:
        return True
    return any(pair == (".config", "git") for pair in zip(parts, parts[1:], strict=False))


def _path_pattern(path: Any) -> str | None:
    """A rule pattern that matches exactly one file. Absolute paths start with "//"."""
    if not isinstance(path, str) or not path or len(path) > 900 or path != path.strip():
        return None
    path = system.rule_path(path)
    if any(char in PATTERN_CHARS or char in "\r\n()" for char in path):
        return None
    return "/" + path if path.startswith("/") else path


def _blocks(event: dict[str, Any]) -> list[dict[str, Any]]:
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return []
    return [block for block in content if isinstance(block, dict)]


def _operation(block: dict[str, Any]) -> Any:
    """A call's input as it counts for repeats. Claude words a new `description` for nearly
    every Bash call ("Run the tests", "Re-run the tests"), so it is left out: the same command
    is the same call however it was described."""
    tool_input = block.get("input", {})
    if block.get("name") == "Bash" and isinstance(tool_input, dict):
        return {key: value for key, value in tool_input.items() if key != "description"}
    return tool_input


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
            elif isinstance(block, dict):
                parts.append(f"[{block.get('type')}]")
        return "\n".join(parts)
    return "" if content is None else str(content)


def _iso(epoch_seconds: Any) -> str | None:
    if not isinstance(epoch_seconds, int | float) or isinstance(epoch_seconds, bool):
        return None
    try:
        moment = datetime.fromtimestamp(epoch_seconds, UTC)
    except (OverflowError, OSError, ValueError):
        return None
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def launch_env(request: RunRequest) -> dict[str, str]:
    """What Claude Code is told through its environment. No run names its terminal, which
    costs a model call of its own; an independent run keeps no auto memory."""
    env = {"CLAUDE_CODE_DISABLE_TERMINAL_TITLE": "1"}
    if request.independent:
        env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
    return env


def config_home() -> Path:
    """The folder Claude Code keeps the person's own settings and skills in."""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()


def configured_mode(cwd: Path) -> str | None:
    """The mode Claude Code would start in without the flag, from the settings it reads: the
    run folder's .claude/settings.local.json, then its .claude/settings.json, then the
    person's own settings.json, the first that names one. Checked on Claude Code 2.1.352,
    which reads a folder's settings only in the folder it starts in, not in its parents.
    Only plain files are read, so a pipe or a device in a folder never holds a launch."""
    places = (cwd / ".claude" / "settings.local.json", cwd / ".claude" / "settings.json")
    for path in (*places, config_home() / "settings.json"):
        try:
            if not path.is_file() or path.stat().st_size > SETTINGS_BYTES:
                continue
            settings = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        permissions = settings.get("permissions") if isinstance(settings, dict) else None
        mode = permissions.get("defaultMode") if isinstance(permissions, dict) else None
        if isinstance(mode, str):
            return mode
    return None


def start_mode(cwd: Path, read_only: bool = False) -> str:
    """The mode a run starts in: the default, or a stricter one the settings name.

    A run that only reads is not put in plan mode. The few tools it is handed do less than
    that mode allows, and the mode tells the agent to write a plan file and to end by asking
    a person, where a judge must end with its verdict and a planner with its plan.
    """
    mode = configured_mode(cwd)
    if read_only and mode == "plan":
        return PERMISSION_MODE
    return mode if mode in STRICTER_MODES else PERMISSION_MODE


def managed_mcp() -> bool:
    """Whether an organization's own list of MCP servers is on this machine. Claude Code then
    exits when it is told to leave configured servers out, so a run there is not told to."""
    if system.WINDOWS:
        folder = Path(os.environ.get("PROGRAMFILES") or r"C:\Program Files") / "ClaudeCode"
    elif sys.platform == "darwin":
        folder = Path("/Library/Application Support/ClaudeCode")
    else:
        folder = Path("/etc/claude-code")
    return os.path.lexists(folder / "managed-mcp.json")


class ClaudeAdapter:
    name = "claude"
    supports_resume = True
    # After a resume, Claude Code's total_cost_usd is the whole conversation's so far.
    cost_covers_conversation = True

    def __init__(self, program: str = "claude") -> None:
        self._program = program

    def detect(self) -> HarnessInfo:
        command = system.command(self._program)
        if command is None:
            return HarnessInfo(
                name=self.name,
                installed=False,
                supports_resume=True,
                note="Claude Code is not on PATH. Install it, then sign in by running `claude`.",
            )
        _, version_out = probe([*command, "--version"])
        version = version_out.split()[0] if version_out.split() else None
        signed_in, note = _login_state(*probe([*command, "auth", "status"], timeout=20))
        return HarnessInfo(
            name=self.name,
            installed=True,
            path=command[-1],
            version=version,
            signed_in=signed_in,
            supports_resume=True,
            note=note,
        )

    def launch(self, request: RunRequest) -> Launch:
        argv = [
            *(system.command(self._program) or [self._program]),
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-partial-messages",
            # A mode from someone's settings that lets calls through unasked (acceptEdits, or
            # one that skips every check) would take them past the inbox, so a run starts in
            # the default mode, or in a stricter one those settings name. The flag outranks
            # the person's and the folder's settings; checked on Claude Code 2.1.352.
            "--permission-mode",
            start_mode(request.cwd, request.read_only),
        ]
        if request.model:
            argv += ["--model", request.model]
        if request.resume_id:
            argv += ["--resume", request.resume_id]
        if request.beside is not None:
            # Claude Code also has the skills in this folder's .claude/skills.
            argv += ["--add-dir", str(request.beside)]
        if request.read_only:
            argv += ["--tools", "" if request.no_tools else READING_TOOLS]
            if not managed_mcp():
                argv.append("--strict-mcp-config")  # no MCP server is started for it either
        permissions: dict[str, list[str]] = {}
        if request.allow_tools:
            permissions["allow"] = list(request.allow_tools)
        deny = _deny_rules(request.protected_paths)
        if request.read_only:
            # Whatever the person's own settings allow, this run edits and runs nothing.
            deny = [*READ_ONLY_DENY, *deny]
        if deny:
            permissions["deny"] = deny  # a deny rule wins over any allow rule
        settings: dict[str, Any] = {}
        if permissions:
            settings["permissions"] = permissions
        if request.once:
            # Each call approved once goes through one time, by a hook matched on the call's
            # digest; a deny rule still wins over it. Checked on Claude Code 2.1.352.
            if request.read_only or request.once_dir is None:
                raise ElamError("a call approved once goes only to a worker run with a folder")
            try:
                settings["hooks"] = hook_settings(request.once, request.once_dir)
            except ValueError as error:
                raise ElamError(str(error)) from None
        if request.skills_off:
            # Beside what the person's settings switch off. Checked on Claude Code 2.1.352.
            settings["skillOverrides"] = dict.fromkeys(request.skills_off, "off")
        if settings:
            # Rules go in as JSON, so a rule is never split on its spaces or commas.
            argv += ["--settings", json.dumps(settings, separators=(",", ":"))]
        return Launch(argv=argv, stdin_text=request.prompt, env=launch_env(request))

    def workspace_rules(self, workspace: Path) -> list[str]:
        pattern = _path_pattern(str(workspace))
        return [f"Edit({pattern}/**)"] if pattern and pattern.startswith("//") else []

    def skill_places(self) -> SkillPlaces:
        own = config_home() / "skills"
        return SkillPlaces(".claude/skills", (own,), beside=True, switches=True)

    def parser(self) -> ClaudeParser:
        return ClaudeParser()

    def connection(self) -> dict[str, Any]:
        """Nothing: Claude Code's first line says its version and where its key came from."""
        return {}


def _deny_rules(paths: tuple[Path, ...]) -> list[str]:
    """Rules that keep an agent out of the given files and directories."""
    rules: list[str] = []
    for path in paths:
        pattern = _path_pattern(str(path))
        if pattern is None or not pattern.startswith("//"):
            raise ElamError(f"this path cannot be written as a deny rule: {path}")
        if path.is_dir():
            pattern += "/**"
        rules += [f"Read({pattern})", f"Edit({pattern})"]
    return rules


def _login_state(code: int, output: str) -> tuple[bool | None, str | None]:
    """Read only whether the CLI is signed in, and how. Account details are not kept."""
    try:
        status = json.loads(output)
    except json.JSONDecodeError:
        return (None, "could not read `claude auth status`")
    if not isinstance(status, dict) or not isinstance(status.get("loggedIn"), bool):
        return (None, "could not read `claude auth status`")
    if not status["loggedIn"]:
        return (False, "Not signed in. Run `claude` once and sign in.")
    if status.get("authMethod") == "claude.ai":
        return (True, "signed in with a Claude subscription")
    return (True, "signed in")
