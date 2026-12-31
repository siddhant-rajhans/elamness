"""Usage readings: Codex's from its own session log, Claude's from Elamness's record."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest
from conftest import Running

from elamness import usage


def _log(path: Path, lines: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))


def _token_count(stamp: str, five: float, week: float) -> dict[str, Any]:
    return {
        "timestamp": stamp,
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "rate_limits": {
                "primary": {"used_percent": five, "window_minutes": 300, "resets_at": 1795380000},
                "secondary": {
                    "used_percent": week,
                    "window_minutes": 10080,
                    "resets_at": 1795900000,
                },
                "plan_type": "plus",
            },
        },
    }


def test_codex_reading_is_the_newest_in_the_newest_log(tmp_path: Path) -> None:
    now = time.time()
    day = time.strftime("%Y/%m/%d", time.localtime(now))
    older = tmp_path / "sessions" / day / "rollout-a.jsonl"
    newer = tmp_path / "sessions" / day / "rollout-b.jsonl"
    _log(older, [_token_count("2026-11-22T10:00:00Z", 50.0, 20.0)])
    _log(
        newer,
        [
            _token_count("2026-11-22T10:30:00Z", 3.0, 31.0),
            _token_count("2026-11-22T11:00:00Z", 7.0, 32.0),
            {"type": "turn_context", "payload": {}},
        ],
    )
    os.utime(older, (now - 600, now - 600))
    os.utime(newer, (now - 60, now - 60))

    found = usage.codex_reading(tmp_path, now=now)

    assert found is not None
    assert found["harness"] == "codex"
    assert found["read_at"] == "2026-11-22T11:00:00Z"
    assert [(w["name"], w["used"]) for w in found["windows"]] == [
        ("5-hour", 0.07),
        ("Weekly", 0.32),
    ]
    assert all(w["resets_at"].endswith("Z") for w in found["windows"])
    assert found["plan"] == "plus"


def test_codex_reading_skips_logs_without_a_reading_and_old_logs(tmp_path: Path) -> None:
    assert usage.codex_reading(tmp_path) is None
    _log(
        tmp_path / "sessions" / "2020" / "01" / "01" / "old.jsonl",
        [_token_count("2020-01-01T00:00:00Z", 1, 1)],
    )
    assert usage.codex_reading(tmp_path) is None

    now = time.time()
    day = time.strftime("%Y/%m/%d", time.localtime(now))
    _log(
        tmp_path / "sessions" / day / "api-key-run.jsonl",
        [{"type": "event_msg", "payload": {"type": "token_count"}}],
    )
    assert usage.codex_reading(tmp_path, now=now) is None


@pytest.mark.parametrize(
    "broken", ["not json", '{"payload": {"rate_limits": {"primary": {"used_percent": "x"}}}}']
)
def test_codex_reading_ignores_broken_lines(tmp_path: Path, broken: str) -> None:
    now = time.time()
    day = time.strftime("%Y/%m/%d", time.localtime(now))
    path = tmp_path / "sessions" / day / "rollout.jsonl"
    _log(path, [_token_count("2026-11-22T09:00:00Z", 12.0, 40.0)])
    with path.open("a") as handle:
        handle.write(broken + "\n")
    found = usage.codex_reading(tmp_path, now=now)
    assert found is not None and found["windows"][0]["used"] == 0.12


def test_claude_reading_comes_from_the_recorded_event() -> None:
    recorded = {
        "harness": "claude",
        "status": "allowed",
        "windows": {
            "five_hour": {"utilization": 0.01, "resets_at": "2026-11-22T22:10:00Z"},
            "seven_day": {"utilization": 0.74, "resets_at": "2026-11-24T23:00:00Z"},
            "odd": "not a window",
        },
        "seen_at": "2026-11-22T17:15:00Z",
    }
    found = usage.claude_reading(recorded)
    assert found is not None
    assert found["read_at"] == "2026-11-22T17:15:00Z"
    assert [(w["name"], w["used"]) for w in found["windows"]] == [
        ("5-hour", 0.01),
        ("Weekly", 0.74),
    ]
    assert usage.claude_reading(None) is None
    assert usage.claude_reading({"windows": {}}) is None


def test_the_api_lists_readings(
    daemon: Running, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    day = time.strftime("%Y/%m/%d", time.localtime(now))
    _log(
        tmp_path / "sessions" / day / "rollout.jsonl",
        [_token_count("2026-11-22T11:00:00Z", 7.0, 32.0)],
    )
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    body = daemon.client.request("GET", "/v1/limits")
    codex = [reading for reading in body["limits"] if reading["harness"] == "codex"]
    assert codex and [w["used"] for w in codex[0]["windows"]] == [0.07, 0.32]
    assert all(
        0.0 <= window["used"] <= 1.0 for reading in body["limits"] for window in reading["windows"]
    )


def test_claude_reading_uses_a_named_single_window_without_duplicating_unified_usage() -> None:
    reading = {"window": "five_hour", "utilization": 0.21}
    found = usage.claude_reading(reading)
    assert found and [(w["name"], w["used"]) for w in found["windows"]] == [("5-hour", 0.21)]
    found = usage.claude_reading({**reading, "windows": {"five_hour": {"utilization": 0.42}}})
    assert found and [(w["name"], w["used"]) for w in found["windows"]] == [("5-hour", 0.42)]


def test_a_window_s_pace_is_read_from_the_reading_alone() -> None:
    window = {"used": 0.5, "minutes": 300, "resets_at": "2026-12-16T10:00:00Z"}
    # 05:00 to 10:00; at 06:00 a fifth of the time is gone and half the use: at that rate the
    # other half goes in the next hour.
    assert usage.pace(window, "2026-12-16T06:00:00Z") == {
        "verdict": "ahead",
        "empty_at": "2026-12-16T07:00:00Z",
    }
    assert usage.pace({**window, "used": 0.21}, "2026-12-16T06:00:00Z") == {
        "verdict": "on_pace",
        "empty_at": None,
    }, "within a point of the clock"
    assert usage.pace({**window, "used": 1.0}, "2026-12-16T06:00:00Z")["verdict"] == "spent"
    assert usage.pace(window, "2026-12-16T05:20:00Z") is None, "too early in the window to say"
    assert usage.pace(window, "2026-12-16T11:00:00Z") is None, "read after it reset"
    assert usage.pace({**window, "minutes": None}, "2026-12-16T06:00:00Z") is None


def test_both_readings_carry_each_window_s_length_and_pace(tmp_path: Path) -> None:
    found = usage.claude_reading(
        {
            "windows": {"seven_day": {"utilization": 0.9, "resets_at": "2026-12-20T00:00:00Z"}},
            "seen_at": "2026-12-16T00:00:00Z",
        }
    )
    assert found is not None
    [weekly] = found["windows"]
    assert weekly["minutes"] == 7 * 24 * 60
    assert weekly["pace"]["verdict"] == "ahead", "90% used with three days gone of seven"
    now = time.time()
    log = tmp_path / "sessions" / time.strftime("%Y/%m/%d", time.localtime(now)) / "r.jsonl"
    _log(log, [_token_count("2026-11-22T11:00:00Z", 7.0, 32.0)])
    codex = usage.codex_reading(tmp_path, now=now)
    assert codex is not None
    assert [w["minutes"] for w in codex["windows"]] == [300, 10080]
    assert all("pace" in w for w in codex["windows"])
