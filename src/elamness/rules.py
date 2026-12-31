"""Allow rules saved for a folder, in a form that does not name one run's own path.

A rule saved from a run in one worktree must work in the next worktree of the
same repository, and must never point the next run back at the old one. So a
path inside the run's own folder is stored with the placeholder {folder} in
place of that folder, and put back with the new run's folder when it starts.

Claude Code writes an absolute path in a rule as "//abs/path". Only that form,
right after the rule's opening parenthesis, is rewritten. A rule naming a path
outside the folder, or no path at all, is stored as it is.
"""

from __future__ import annotations

import re
from pathlib import Path

from . import system
from .agents.base import check_allow_rule
from .errors import ElamError
from .render import hidden_characters

PLACEHOLDER = "{folder}"
SOURCES = frozenset({"approval", "added"})
# {folder} is only ever a whole folder: right after "(", and followed by "/", ")" or the end.
_PLACED = re.compile(r"\(\{folder\}(?=[/)]|$)")
_PATTERN_CHARS = frozenset("*?[]{}!\\()\r\n")


def check_shown(rule: str) -> str:
    """Refuse to save a rule holding characters a screen does not show as they are.

    A direction override or a zero width character can make a rule read as one command
    and match another (the "Trojan Source" trick). Such a call can still be approved
    once, for the run it came from; it is never saved for later runs in the folder.
    """
    hidden = hidden_characters(rule)
    if hidden:
        raise ElamError(
            f"a rule with hidden characters ({', '.join(hidden)}) is never saved for a "
            "folder; approve the call once instead"
        )
    return rule


def stored_form(rule: str, root: Path | str) -> str:
    """The rule as it is saved: a path inside `root` written relative to {folder}."""
    check_allow_rule(rule)
    if PLACEHOLDER in rule:
        raise ElamError(f"a rule from an approval cannot already hold {PLACEHOLDER}: {rule!r}")
    inside = re.compile(re.escape("(/" + system.rule_path(str(root))) + r"(?=[/)]|$)")
    return inside.sub(lambda _match: "(" + PLACEHOLDER, rule)


def check_stored(rule: str) -> str:
    """Refuse a stored rule that is not a valid rule, or uses {folder} anywhere odd."""
    check_allow_rule(rule)
    if PLACEHOLDER in _PLACED.sub("\x00", rule):  # a valid rule never holds "\x00"
        raise ElamError(
            f"{PLACEHOLDER} may only start a path, as in Edit({PLACEHOLDER}/src/**): {rule!r}"
        )
    return rule


def expand(rule: str, root: Path | str) -> str:
    """The stored rule as a run in `root` gets it, checked again like any other rule."""
    check_stored(rule)
    if _PLACED.search(rule) and any(char in _PATTERN_CHARS for char in system.rule_path(str(root))):
        # In a rule these characters are a pattern, so the rule would cover more than
        # the one folder it was saved for.
        raise ElamError(
            f"a saved rule cannot be used in {root}: its path has a character "
            "that means a pattern inside a rule"
        )
    return check_allow_rule(_PLACED.sub(lambda _match: "(/" + system.rule_path(str(root)), rule))
