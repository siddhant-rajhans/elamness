"""Which of an agent's tool calls a person should see beside the diff.

A diff shows what changed in the folder. It does not show a command that ran on
another machine, a file written somewhere else, or a call to an outside tool.
This module picks those calls out so a review can list them.

It decides what is worth showing, not what is allowed. A call it treats as quiet
is still in the event log. When it cannot tell, it shows the call.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import Any

SHELL_TOOLS = frozenset({"Bash", "shell"})
EDIT_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit", "apply_patch"})
QUIET_TOOLS = frozenset(
    {
        "Read",
        "Grep",
        "Glob",
        "LS",
        "NotebookRead",
        "TodoRead",
        "TodoWrite",
        "ToolSearch",
        "WebSearch",
        "web_search",
        "Task",
        "Agent",
        "EnterPlanMode",
        "ExitPlanMode",
    }
)

# Programs that only read or print, as long as they are not redirected.
QUIET_COMMANDS = frozenset(
    {
        "ls",
        "cat",
        "head",
        "tail",
        "grep",
        "egrep",
        "fgrep",
        "wc",
        "pwd",
        "echo",
        "printf",
        "which",
        "type",
        "stat",
        "du",
        "df",
        "cd",
        "file",
        "cut",
        "tr",
        "nl",
        "column",
        "jq",
        "date",
        "whoami",
        "hostname",
        "uname",
        "id",
        "true",
        "false",
        "test",
        "[",
        "diff",
        "cmp",
        "basename",
        "dirname",
        "realpath",
        "readlink",
        "sleep",
    }
)
QUIET_GIT = frozenset(
    {
        "status",
        "log",
        "diff",
        "show",
        "rev-parse",
        "ls-files",
        "ls-tree",
        "blame",
        "describe",
        "shortlog",
        "cat-file",
        "grep",
    }
)
FIND_ACTIONS = frozenset(
    {"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprint0", "-fprintf", "-fls"}
)
# PowerShell's commands that only read or print, by the names it knows them by.
QUIET_POWERSHELL = frozenset(
    {
        *("get-content", "gc", "cat", "type"),
        *("get-childitem", "gci", "ls", "dir"),
        *("get-item", "gi"),
        *("get-location", "gl", "pwd"),
        *("set-location", "sl", "cd", "chdir"),
        *("select-string", "sls", "findstr"),
        *("select-object", "select", "sort-object", "sort", "measure-object", "measure"),
        *("format-table", "ft", "format-list", "fl", "out-string"),
        *("test-path", "resolve-path", "rvpa", "get-filehash"),
        *("write-output", "echo", "write", "write-host"),
        *("get-date", "start-sleep", "sleep", "whoami", "hostname"),
    }
)
# All that a quiet PowerShell command may be written with: nothing that starts an expression,
# a variable, a block, a call, a comment or a redirect.
PLAIN_POWERSHELL = re.compile(r"[A-Za-z0-9_\s.,:;|=*?+^~'\"/\\-]*", re.ASCII)
WRAPPERS = frozenset({"timeout", "time", "nice", "nohup", "stdbuf", "command"})
SEPARATORS = frozenset({"|", "||", "&&", ";"})
HARMLESS_REDIRECTS = ("2>/dev/null", "2> /dev/null", "2>&1")
HARMLESS_IN_POWERSHELL = ("2>$null", "2> $null", "2>&1")
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# Any other name set for a command may make it run something else, as PATH, LD_PRELOAD and
# GIT_EXTERNAL_DIFF do.
HARMLESS_NAMES = re.compile(r"(?:LANG|LC_[A-Z]+|TZ|TERM|COLUMNS|NO_COLOR)=.*|(?:GIT_)?PAGER=cat")
# Options that write a file or run another program. Git and sort take a long one cut short,
# and short ones in one word ("-uo").
SORT_WRITES = re.compile(r"-[A-Za-z]*o|--o|--co")
GIT_WRITES = re.compile(r"-[A-Za-z]*O|--out|--open|--textc|--ext(?:-|$)")
# What may stand before git's own command. A setting (-c) can name a program that git runs
# even for a status, so only those about looks pass.
GIT_PLACES = ("-C", "--git-dir", "--work-tree")
GIT_LOOKS = re.compile(r"color\.|core\.quotepath=", re.IGNORECASE)
DURATION = re.compile(r"^\d+(\.\d+)?[smhd]?$")
WHAT_LIMIT = 300


def side_effect(
    name: str, tool_input: Any, root: Path | None, where: str = "the folder's checkout"
) -> str | None:
    """A one-line description of a call worth showing beside the diff, or None.

    `root` is what the session's diff covers, and `where` its name: the checkout it runs in,
    or its folder. None when it has no diff. File edits inside are left out, because the diff
    shows them; `edits_inside` names them, for the ones it does not.
    """
    if name in QUIET_TOOLS:
        return None
    data = tool_input if isinstance(tool_input, dict) else {}
    if name in SHELL_TOOLS:
        command = data.get("command")
        if not isinstance(command, str):
            return _cut(f"{name} {_flat(tool_input)}")
        return None if _quiet_in(data.get("shell"), command) else _cut(command)
    if name in EDIT_TOOLS:
        edited = _edited_paths(data)
        if root is None or not edited:  # no diff will show this edit
            return _cut(f"{name} {', '.join(edited) or _flat(tool_input)}")
        outside = [path for path in edited if not _inside(path, root)]
        if not outside:
            return None
        return _cut(f"{name} {', '.join(outside)} (outside {where})")
    return _cut(f"{name} {_flat(tool_input)}")


def edits_inside(name: str, tool_input: Any, root: Path | None) -> list[str]:
    """The files a call edits inside `root`, relative to it."""
    if root is None or name not in EDIT_TOOLS or not isinstance(tool_input, dict):
        return []
    inside = [path for path in _edited_paths(tool_input) if _inside(path, root)]
    # The folder a file is in is resolved, as `root` is; the file itself may be a link.
    full = [Path(path) if Path(path).is_absolute() else root / path for path in inside]
    names = [(path.parent.resolve() / path.name) for path in full]
    return [path.relative_to(root).as_posix() for path in names if root in path.parents]


def not_in_the_diff(name: str, paths: list[str]) -> str:
    """An edit inside the folder that its diff does not cover."""
    return _cut(f"{name} {', '.join(paths)} (not in the diff)")


def _quiet_in(shell: Any, command: str) -> bool:
    """`quiet_command`, by the rules of the shell the command was given to, where that is
    known: the names of the shells are codex_cli's."""
    if shell in ("powershell", "pwsh"):
        return quiet_powershell(command)
    return shell != "cmd" and quiet_command(command)


def quiet_powershell(command: str) -> bool:
    """True when a PowerShell command only reads or prints. Unsure means False."""
    for harmless in HARMLESS_IN_POWERSHELL:
        command = command.replace(harmless, " ")
    if not PLAIN_POWERSHELL.fullmatch(command) or re.search(r"[\\/]{2}", command):
        return False  # the second: a share, on another machine, that Windows signs in to
    # Split inside quotes too: that can only make more parts, and each has to be quiet.
    for part in re.split(r"[;|\r\n]", command):
        words = part.replace("'", "").replace('"', "").split()
        if words and words[0].lower() == "git":
            if not _quiet_git(words[1:]):
                return False
        elif words and words[0].lower() not in QUIET_POWERSHELL:
            return False
    return True


def quiet_command(command: str) -> bool:
    """True when a shell command only reads or prints. Unsure means False."""
    if "`" in command or "$(" in command or "<(" in command or ">(" in command:
        return False
    for line in command.splitlines():
        text = line
        for harmless in HARMLESS_REDIRECTS:
            text = text.replace(harmless, " ")
        try:
            lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
            lexer.whitespace_split = True
            tokens = list(lexer)
        except ValueError:
            return False
        part: list[str] = []
        for token in [*tokens, ";"]:
            if token in SEPARATORS:
                if part and not _quiet_simple(part):
                    return False
                part = []
            elif token and set(token) <= set("();<>|&"):
                return False  # a redirect, a background job or a subshell
            else:
                part.append(token)
    return True


def _quiet_simple(tokens: list[str]) -> bool:
    words = list(tokens)
    while words and ASSIGNMENT.match(words[0]):
        if not HARMLESS_NAMES.fullmatch(words.pop(0)):
            return False
    while words and words[0] in WRAPPERS:
        wrapper = words.pop(0)
        while words and words[0].startswith("-"):
            if words.pop(0) != "-p" and wrapper == "time":
                return False  # it can write its times to a file
        if wrapper == "timeout" and words and DURATION.match(words[0]):
            words.pop(0)
    if not words:
        return True
    program, rest = words[0].rsplit("/", 1)[-1], words[1:]
    if program == "git":
        return _quiet_git(rest)
    if program == "find":
        return not any(word in FIND_ACTIONS for word in rest)
    if program == "sort":
        return not any(SORT_WRITES.match(word) for word in rest)
    if program == "uniq":
        return sum(1 for word in rest if not word.startswith("-")) <= 1
    return program in QUIET_COMMANDS


def _quiet_git(rest: list[str]) -> bool:
    words = list(rest)
    while words and words[0].startswith("-"):
        option = words.pop(0)
        looks = option == "-c" and words and GIT_LOOKS.match(words[0])
        if looks or (option in GIT_PLACES and words):
            words.pop(0)
        elif option not in ("--no-pager", "-P", "--no-optional-locks"):
            return False
    if any(GIT_WRITES.match(word) for word in words):
        return False
    return bool(words) and words[0] in QUIET_GIT


def _edited_paths(data: dict[str, Any]) -> list[str]:
    found: list[str] = []
    for key in ("file_path", "notebook_path", "path"):
        value = data.get(key)
        if isinstance(value, str) and value:
            found.append(value)
    changes = data.get("changes")
    if isinstance(changes, list):
        for change in changes:
            path = change.get("path") if isinstance(change, dict) else None
            if isinstance(path, str) and path:
                found.append(path)
    return found


def _inside(path: str, root: Path | None) -> bool:
    if root is None:
        return False
    try:
        target = Path(path)
        resolved = (target if target.is_absolute() else root / target).resolve()
    except (OSError, ValueError):
        return False
    return resolved == root or root in resolved.parents


def _flat(value: Any) -> str:
    if isinstance(value, dict):
        return " ".join(f"{key}={_flat(item)}" for key, item in value.items())
    return " ".join(str(value).split())


def _cut(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= WHAT_LIMIT else text[: WHAT_LIMIT - 3] + "..."
