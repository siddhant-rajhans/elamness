"""Calls an agent makes again and again: the same tool with the same input, giving the same
result each time.

The idea and both numbers come from Infinitary (github.com/infinitary-labs/infinitary-apps,
docs/tool-repetition.md, MIT licence), which counts exact completed operations, not whether
the work is useful. A call that failed is flagged when it has failed the same way three
times (the first try and two unchanged repeats). A call that worked needs ten identical
completions, because three identical reads or polls are usually ordinary work.

A streak is counted per operation (a tool and its whole input). Other calls in between do
not reset it, so failing A, B and C in turn flags A on its third failure. A changed result
starts that operation's streak again at one. Nothing is stopped and nothing is opened in
the inbox: the run is flagged where the person looks at it, and the person decides. A test
whose output changes from run to run (a timing line, say) is not a repeat by this measure.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .agents.base import digest

FAILED_AT = 3
WORKED_AT = 10


@dataclass
class _Streak:
    name: str
    input: Any
    result: str
    failed: bool
    count: int
    first_at: str
    flag: dict[str, Any] | None = None


class Repeats:
    """One run's calls, fed in the order the log holds them."""

    def __init__(self) -> None:
        self._calls: dict[str, tuple[str, str, Any]] = {}  # call id -> (operation, name, input)
        self._streaks: dict[str, _Streak] = {}

    def call(self, data: dict[str, Any]) -> None:
        """A tool call the agent made. Its result comes later, under the same id."""
        call_id = data.get("tool_use_id")
        if not isinstance(call_id, str):
            return
        name = str(data.get("name") or "?")
        # A log written before calls carried a digest has only the stored input.
        operation = data.get("call_digest") or digest([name, data.get("input")])
        self._calls[call_id] = (str(operation), name, data.get("input"))

    def refused(self, call_id: Any) -> None:
        """A call that was refused never completed, so it is no part of any streak."""
        self._calls.pop(str(call_id), None)

    def result(self, data: dict[str, Any], at: str) -> dict[str, Any] | None:
        """Count one completed call. Returns its flag when this result makes or extends one:
        a new flag when its streak reaches the mark, the same flag with a higher count after."""
        found = self._calls.pop(str(data.get("tool_use_id")), None)
        if found is None:
            return None
        operation, name, tool_input = found
        failed = bool(data.get("is_error"))
        result = str(data.get("result_digest") or digest([failed, data.get("content")]))
        streak = self._streaks.get(operation)
        if streak is None or streak.result != result:
            streak = _Streak(name, tool_input, result, failed, 0, at)
            self._streaks[operation] = streak
        streak.count += 1
        if streak.flag is None and streak.count < (FAILED_AT if failed else WORKED_AT):
            return None
        if streak.flag is None:
            streak.flag = {
                "name": streak.name,
                "input": streak.input,
                "failed": streak.failed,
                "count": streak.count,
                "first_at": streak.first_at,
                "latest_at": at,
            }
        else:
            streak.flag.update(count=streak.count, latest_at=at)
        return streak.flag
