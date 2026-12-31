"""Counts said in words, as the screen says them: "1 file", "3 files", never "file(s)", and
what is said in more than one place."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any


def noun(count: Any, word: str, many: str | None = None) -> str:
    """The word alone, as many as `count` says: "attempt" for 1, "attempts" otherwise.
    `many` is for a word whose plural is not the word with an s."""
    return word if count == 1 else (many or word + "s")


def plural(count: Any, word: str, many: str | None = None) -> str:
    """The count with its word: "1 file", "3 files"."""
    return f"{count} {noun(count, word, many)}"


def is_are(count: Any) -> str:
    """The verb that goes with a count: "1 session is", "2 sessions are"."""
    return "is" if count == 1 else "are"


def counted(counts: dict[str, int]) -> str:
    """What is going: "2 agents, 1 check and 1 landing". Empty when nothing is."""
    names = {"runs": "agent", "checks": "check", "landings": "landing", "trials": "trial"}
    found = [plural(counts[key], word) for key, word in names.items() if counts.get(key)]
    return " and ".join(part for part in (", ".join(found[:-1]), *found[-1:]) if part)


def at_work(counts: dict[str, int]) -> str:
    """What is going now: "1 agent is at work". Empty when nothing is."""
    said = counted(counts)
    return f"{said} {is_are(sum(counts.values()))} at work" if said else ""


def protected_words(paths: list[str], during: str = "") -> str:
    """Which protected paths appeared: "a protected path appeared during the check: .envrc"."""
    head = "a protected path" if len(paths) == 1 else "protected paths"
    return f"{head} appeared{during}: {', '.join(paths)}"


def day(when: str) -> str:
    """The day of a time in the log, by this computer's calendar: "Jan 12, 2027"."""
    moment = datetime.fromisoformat(when.replace("Z", "+00:00")).astimezone()
    return f"{moment:%b} {moment.day}, {moment.year}"


def disk(size: float) -> str:
    """Room on the disk, as a file manager counts it: "96 MB", "1.3 GB"."""
    mb = size / 1_000_000
    if mb >= 1000:
        return f"{mb / 1000:.1f} GB"
    if mb >= 10 or not mb:
        return f"{mb:.0f} MB"
    return f"{mb:.1f} MB" if mb >= 0.1 else "under 0.1 MB"


def copies_deleted(when: str) -> str:
    """Said where a diff was: when its copies were deleted."""
    return f"Elamness deleted its copies of this folder on {day(when)}"


# Versions before 2026-12-23 stored counts as "3 file(s)" in what the log keeps of their
# words: an inbox item's title, a judge's or a landing's reason.
_COUNTED = re.compile(r"\b(\d+)((?: [a-z]+){0,2}) ([a-z][a-z-]*)\(s\)")
_LISTED = re.compile(r"\b([a-z][a-z-]*)\(s\) (\d+(?:, \d+)*)")
_PROTECTED = re.compile(r"\bprotected path\(s\) appeared([^:\n]*): ([^;\n]*)")


def mend(text: Any) -> Any:
    """Words an older version stored, said as they are now: "3 changed file(s)" as
    "3 changed files", "1 tool call(s)" as "1 tool call", "point(s) 2" as "point 2".
    Only for Elamness's own words, never an agent's or a command's."""
    if not isinstance(text, str) or "(s)" not in text:
        return text
    text = _PROTECTED.sub(lambda m: protected_words(m[2].split(", "), m[1]), text)
    text = _COUNTED.sub(lambda m: f"{m[1]}{m[2]} {noun(int(m[1]), m[3])}", text)
    return _LISTED.sub(lambda m: f"{noun(m[2].count(',') + 1, m[1])} {m[2]}", text)


def mend_lines(text: Any) -> Any:
    """An inbox item's detail as `mend` says it, where only the protected paths line is
    Elamness's own: the others quote a check's output or an agent's call as they were."""
    if not isinstance(text, str) or "protected path(s)" not in text:
        return text
    return "\n".join(
        mend(line) if line.startswith("protected path(s) appeared") else line
        for line in text.split("\n")
    )
