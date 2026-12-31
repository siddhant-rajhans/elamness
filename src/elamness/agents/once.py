"""Calls a person approved once, each let through one time only.

Claude Code's permission rules name a tool and, for some tools, a pattern of what the call
does: a shell command, a path, a web domain. An MCP tool and a web search can only be named
whole, and a web fetch only by its domain, so a rule worked out for one such call would let
every later call of that tool through, whatever it sends, for the rest of the conversation.

A call approved once is matched instead by a digest of its tool and its exact input, in a
PreToolUse hook that Elamness adds to the one run that carries on. The first call with that
digest is let through and marked used in a folder of Elamness's own; any other call gets no
answer from the hook, so Claude Code's own permission check decides it as before and refuses
it unless a rule allows it. A deny rule still wins over the hook. Checked on Claude Code
2.1.352 against a local stand-in for the API, with a shell command and an MCP tool: the call
went through once, the same call again was refused, and a deny rule refused it even so.

Claude Code runs the hook as `python -I -m elamness.agents.once FOLDER DIGEST...`, isolated
so that nothing in the run's folder can stand in for this module, and started as a program
with its arguments, never as a line for a shell.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

MODULE = "elamness.agents.once"
# More than any one tool call's input: a longer one gets no answer, so it is refused.
INPUT_LIMIT = 4 * 1024 * 1024
# Tool names as Claude Code writes them, MCP tools included: mcp__<server>__<tool>.
TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,256}")
DIGEST = re.compile(r"[0-9a-f]{64}")
REASON = "approved once in Elamness"


def plain(value: Any) -> Any:
    """The value with every whole-number float written as an int, at any depth, so that
    1.0 and 1 are the same call whichever way a JSON writer put them."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {str(key): plain(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [plain(item) for item in value]
    return value


def digest(tool_name: str, tool_input: Any) -> str:
    """The one name for a call: its tool and its exact input, keys in a fixed order. A lone
    surrogate, which JSON can carry, is kept as it is rather than refused."""
    canon = json.dumps(plain(tool_input), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(f"{tool_name}\n{canon}".encode("utf-8", "surrogatepass")).hexdigest()


def can_name(tool_name: Any) -> bool:
    """True for a tool name a hook's matcher can hold as it is."""
    return isinstance(tool_name, str) and TOOL_NAME.fullmatch(tool_name) is not None


def hook(folder: Path, digests: Iterable[str]) -> dict[str, Any]:
    """What Claude Code runs before each matching call.

    With `args` it starts the program itself. Without, `command` is a line for a shell: `sh`,
    or PowerShell on Windows without Git Bash, and PowerShell prints a quoted path, such as
    one with a space in the person's name, instead of running it. Claude Code knows `args`
    since 2.1.139; an older one lets nothing through, so the call is refused as before.
    """
    words = ["-I", "-m", MODULE, str(folder), *digests]
    return {"type": "command", "command": sys.executable, "args": words}


def hook_settings(calls: Sequence[tuple[str, str]], folder: Path) -> dict[str, Any]:
    """The `hooks` part of a run's settings that lets each of these calls through once."""
    names = sorted({name for name, _ in calls})
    if not names or not all(can_name(name) for name in names):
        raise ValueError("a call approved once needs a plain tool name")
    found = sorted({found for _, found in calls})
    if not all(DIGEST.fullmatch(each) for each in found):
        raise ValueError("a call approved once is named by its digest")
    return {"PreToolUse": [{"matcher": "|".join(names), "hooks": [hook(folder, found)]}]}


def decide(raw: bytes, folder: Path, allowed: set[str]) -> dict[str, Any] | None:
    """The hook's answer to one call: let it through if it was approved and not yet used.
    None means no answer, which leaves the call to Claude Code's own permission check."""
    try:
        call = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(call, dict) or not isinstance(call.get("tool_name"), str):
        return None
    if "tool_input" not in call:
        return None
    found = digest(call["tool_name"], call["tool_input"])
    if found not in allowed:
        return None
    try:
        # Made only if it is not there yet, so two calls at once cannot both take it.
        handle = os.open(folder / found, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except OSError:  # used already, or the folder is gone
        return None
    os.close(handle)
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
            "permissionDecisionReason": REASON,
        }
    }


def main(argv: Sequence[str]) -> int:
    if len(argv) < 2:
        return 0
    folder, allowed = Path(argv[0]), {each for each in argv[1:] if DIGEST.fullmatch(each)}
    raw = sys.stdin.buffer.read(INPUT_LIMIT + 1)
    if len(raw) > INPUT_LIMIT:
        return 0
    answer = decide(raw, folder, allowed)
    if answer is not None:
        sys.stdout.write(json.dumps(answer))
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    try:
        code = main(sys.argv[1:])
    except Exception:  # noqa: BLE001 - a hook that fails answers nothing: the call is refused
        code = 0
    sys.exit(code)
