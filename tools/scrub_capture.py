"""Turn a raw capture of an agent's output stream into a fixture that is safe to commit.

    python tools/scrub_capture.py RAW.jsonl --cwd /where/the/agent/ran > tests/fixtures/NAME.jsonl

Ids, paths and account-specific values are replaced with stable stand-ins, and
fields the parsers do not read are dropped. Read the result before committing it.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
PREFIXED_ID = re.compile(r"\b(toolu|msg|req|item|call)_[A-Za-z0-9]{6,}\b")

# The only fields kept from Claude Code's first line; the rest describes the machine.
INIT_KEYS = (
    "type",
    "subtype",
    "cwd",
    "session_id",
    "model",
    "permissionMode",
    "claude_code_version",
    "apiKeySource",
    "output_style",
    "uuid",
)
DROP_KEYS = frozenset(
    {"request_id", "wire_tool_inputs", "wire_ingest_context", "signature", "timestamp"}
)
# Plan limits are personal; the fixture keeps their shape with made-up numbers.
FAKE_LIMITS = {
    "status": "allowed_warning",
    "resetsAt": 1900000000,
    "rateLimitType": "seven_day",
    "utilization": 0.8,
    "surpassedThreshold": 0.75,
    "unifiedWindows": {
        "five_hour": {"utilization": 0.25, "resetsAt": 1899990000, "status": "allowed"},
        "seven_day": {
            "utilization": 0.8,
            "resetsAt": 1900000000,
            "status": "allowed_warning",
            "surpassedThreshold": 0.75,
        },
    },
}


class Scrubber:
    def __init__(self, cwd: str) -> None:
        self._cwd = cwd.rstrip("/")
        self._home = str(Path.home())
        self._uuids: dict[str, str] = {}
        self._ids: dict[str, str] = {}

    def _uuid(self, match: re.Match[str]) -> str:
        known = self._uuids.setdefault(match.group(0), str(len(self._uuids) + 1))
        return f"00000000-0000-4000-8000-{int(known):012d}"

    def _id(self, match: re.Match[str]) -> str:
        known = self._ids.setdefault(match.group(0), str(len(self._ids) + 1))
        return f"{match.group(1)}_{int(known):04d}"

    def text(self, value: str) -> str:
        if self._cwd:
            value = value.replace(self._cwd, "/work/repo")
        value = value.replace(self._home, "/home/user")
        value = UUID.sub(self._uuid, value)
        return PREFIXED_ID.sub(self._id, value)

    def walk(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, list):
            return [self.walk(item) for item in value]
        if isinstance(value, dict):
            return {
                self.text(key): self.walk(item)
                for key, item in value.items()
                if key not in DROP_KEYS
            }
        return value

    def line(self, event: dict[str, Any]) -> dict[str, Any]:
        if event.get("type") == "system" and event.get("subtype") == "init":
            event = {key: event[key] for key in INIT_KEYS if key in event}
        if event.get("type") == "rate_limit_event":
            event = {**event, "rate_limit_info": FAKE_LIMITS}
        if event.get("type") == "stream_event":
            event = _blank_partial_input(event)
        return self.walk(event)


def _blank_partial_input(event: dict[str, Any]) -> dict[str, Any]:
    """Empty the pieces of a tool's input that `--include-partial-messages` streams.

    They split paths and ids across lines, where no replacement can find them, and no
    parser reads them: the whole input arrives again on the `assistant` line.
    """
    inner = event.get("event")
    delta = inner.get("delta") if isinstance(inner, dict) else None
    if not isinstance(delta, dict) or "partial_json" not in delta:
        return event
    return {**event, "event": {**inner, "delta": {**delta, "partial_json": ""}}}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("capture", type=Path)
    parser.add_argument("--cwd", default="", help="the directory the agent ran in")
    args = parser.parse_args()
    scrubber = Scrubber(args.cwd)
    for raw in args.capture.read_text(encoding="utf-8").splitlines():
        if raw.strip():
            print(json.dumps(scrubber.line(json.loads(raw)), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
