"""How much of each agent plan's usage is used, from what this machine already has.

Codex writes its plan limits into its own session log after every turn
($CODEX_HOME/sessions, ~/.codex/sessions by default). Claude reports them in its
stream, and Elamness keeps the newest reading as a harness.limits event. Nothing
here makes a network call or reads a credential; a reading says when it was taken,
because it is only as fresh as the agent's last turn.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

TAIL_BYTES = 256 * 1024  # the newest reading is near the end of a session log
DAYS = 8  # a weekly window cannot be older than this
MAX_FILES = 60
CACHE_SECONDS = 15.0

_lock = threading.Lock()
_cache: dict[str, Any] = {"at": 0.0, "home": None, "value": None}

_CLAUDE_NAMES = {
    "five_hour": "5-hour",
    "seven_day": "Weekly",
    "seven_day_opus": "Weekly, Opus",
    "seven_day_sonnet": "Weekly, Sonnet",
}
_CLAUDE_MINUTES = {
    "five_hour": 5 * 60,
    "seven_day": 7 * 24 * 60,
    "seven_day_opus": 7 * 24 * 60,
    "seven_day_sonnet": 7 * 24 * 60,
}
# Pace is read only once a tenth of a window has gone, and use within one point of a straight
# line through the window counts as on pace. The idea is from Infinitary's quota notes (MIT).
PACE_FROM = 0.1
ON_PACE = 0.01


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def _iso_from_epoch(seconds: Any) -> str | None:
    try:
        moment = datetime.fromtimestamp(float(seconds), tz=UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return moment.isoformat().replace("+00:00", "Z")


def _window_name(minutes: Any, fallback: str) -> str:
    try:
        minutes = int(minutes)
    except (TypeError, ValueError):
        return fallback
    if minutes == 7 * 24 * 60:
        return "Weekly"
    if minutes % 60 == 0 and minutes < 24 * 60:
        return f"{minutes // 60}-hour"
    if minutes % (24 * 60) == 0:
        return f"{minutes // (24 * 60)}-day"
    return fallback


def _minutes(value: Any) -> int | None:
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        return None
    return minutes if minutes > 0 else None


def _moment(stamp: Any) -> datetime | None:
    if not isinstance(stamp, str) or not stamp:
        return None
    try:
        found = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return found if found.tzinfo else found.replace(tzinfo=UTC)


def pace(window: dict[str, Any], read_at: Any) -> dict[str, Any] | None:
    """How a window's use compared with its clock when the reading was taken.

    "spent": all of it is used. "ahead": more of it is used than of its time has gone, so at
    that rate it is used up at `empty_at`, before it resets. "on_pace": no more than that.
    None when the window's length, its reset or the reading's time is unknown, the reading
    was taken outside the window, or less than a tenth of the window had gone.
    """
    minutes, resets, read = (
        window.get("minutes"),
        _moment(window.get("resets_at")),
        _moment(read_at),
    )
    used = window.get("used")
    if not minutes or resets is None or read is None or not isinstance(used, int | float):
        return None
    if used >= 1:
        return {"verdict": "spent", "empty_at": None}
    length = minutes * 60.0
    left = (resets - read).total_seconds()
    if left <= 0 or left > length:
        return None
    gone = 1 - left / length
    if gone < PACE_FROM:
        return None
    if used - gone <= ON_PACE + 1e-9:  # a point exactly is on pace, whatever the rounding
        return {"verdict": "on_pace", "empty_at": None}
    # At the rate since the window began, the rest goes in (1 - used) / used of the time gone.
    began = resets - timedelta(seconds=length)
    empty = read + (read - began) * ((1 - used) / used)
    return {"verdict": "ahead", "empty_at": empty.isoformat().replace("+00:00", "Z")}


def _paced(windows: list[dict[str, Any]], read_at: Any) -> list[dict[str, Any]]:
    for window in windows:
        window["pace"] = pace(window, read_at)
    return windows


def _fraction(value: Any, scale: float) -> float | None:
    try:
        used = float(value) / scale
    except (TypeError, ValueError):
        return None
    return round(min(max(used, 0.0), 1.0), 4)


def _codex_window(data: Any, fallback: str) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    used = _fraction(data.get("used_percent"), 100.0)
    if used is None:
        return None
    return {
        "name": _window_name(data.get("window_minutes"), fallback),
        "used": used,
        "resets_at": _iso_from_epoch(data.get("resets_at")),
        "minutes": _minutes(data.get("window_minutes")),
    }


def _newest_in_file(path: Path) -> tuple[str, dict[str, Any]] | None:
    """The newest rate-limit reading in one Codex session log, read from its end."""
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - TAIL_BYTES))
            tail = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    for line in reversed(tail.splitlines()):
        if '"rate_limits"' not in line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        payload = entry.get("payload") if isinstance(entry, dict) else None
        limits = payload.get("rate_limits") if isinstance(payload, dict) else None
        if isinstance(limits, dict) and _windows(limits):
            return str(entry.get("timestamp") or ""), limits
    return None


def codex_windows(limits: dict[str, Any]) -> list[dict[str, Any]]:
    """A Codex plan reading's windows: name, used (0 to 1), resets_at, minutes."""
    return _windows(limits)


def _windows(limits: dict[str, Any]) -> list[dict[str, Any]]:
    found = (
        _codex_window(limits.get("primary"), "5-hour"),
        _codex_window(limits.get("secondary"), "Weekly"),
    )
    return [window for window in found if window]


def _recent_logs(root: Path, now: float) -> list[Path]:
    today = datetime.fromtimestamp(now)
    found: list[tuple[float, Path]] = []
    for back in range(DAYS):
        day = today - timedelta(days=back)
        folder = root / f"{day:%Y}" / f"{day:%m}" / f"{day:%d}"
        if not folder.is_dir():
            continue
        for path in folder.glob("*.jsonl"):
            try:
                found.append((path.stat().st_mtime, path))
            except OSError:
                continue
    found.sort(reverse=True)
    return [path for _, path in found[:MAX_FILES]]


def codex_reading(home: Path | None = None, now: float | None = None) -> dict[str, Any] | None:
    """Codex's newest plan reading, or None when it has not run here this week."""
    root = (home or codex_home()) / "sessions"
    if not root.is_dir():
        return None
    for path in _recent_logs(root, now if now is not None else time.time()):
        found = _newest_in_file(path)
        if found is None:
            continue
        stamp, limits = found
        return {
            "harness": "codex",
            "read_at": stamp or None,
            "windows": _paced(_windows(limits), stamp),
            "plan": limits.get("plan_type") if isinstance(limits.get("plan_type"), str) else None,
            "source": "Codex's session log",
        }
    return None


def claude_reading(recorded: dict[str, Any] | None) -> dict[str, Any] | None:
    """The newest reading Elamness recorded from a Claude run, in the same shape."""
    if not isinstance(recorded, dict):
        return None
    windows = []
    for name, window in (recorded.get("windows") or {}).items():
        if not isinstance(window, dict):
            continue
        used = _fraction(window.get("utilization"), 1.0)
        if used is None:
            continue
        windows.append(
            {
                "name": _CLAUDE_NAMES.get(str(name), str(name).replace("_", " ")),
                "used": used,
                "resets_at": window.get("resets_at"),
                "minutes": _CLAUDE_MINUTES.get(str(name)),
            }
        )
    # Some CLI versions emit a single named limit instead of unifiedWindows.
    single = recorded.get("window")
    used = _fraction(recorded.get("utilization"), 1.0)
    if isinstance(single, str) and single and used is not None:
        name = _CLAUDE_NAMES.get(single, single.replace("_", " "))
        if all(window["name"] != name for window in windows):
            windows.append(
                {
                    "name": name,
                    "used": used,
                    "resets_at": recorded.get("resets_at"),
                    "minutes": _CLAUDE_MINUTES.get(single),
                }
            )
    if not windows:
        return None
    return {
        "harness": "claude",
        "read_at": recorded.get("seen_at"),
        "windows": _paced(windows, recorded.get("seen_at")),
        "status": recorded.get("status"),
        "source": "the newest Claude run through Elamness",
    }


def readings(
    limits_by_harness: dict[str, dict[str, Any]], home: Path | None = None
) -> list[dict[str, Any]]:
    """Every agent's newest reading. The Codex log scan is cached for a few seconds."""
    home = home or codex_home()
    with _lock:
        fresh = time.monotonic() - _cache["at"] < CACHE_SECONDS and _cache["home"] == home
        codex = _cache["value"] if fresh else None
        if not fresh:
            codex = codex_reading(home)
            _cache.update(at=time.monotonic(), home=home, value=codex)
    found = [codex, claude_reading(limits_by_harness.get("claude"))]
    return [reading for reading in found if reading]
