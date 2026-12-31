"""Harness adapters: one small module per agent CLI."""

from __future__ import annotations

from .base import Adapter, HarnessInfo, Launch, Norm, RunRequest, StreamParser
from .claude_cli import ClaudeAdapter
from .codex_cli import CodexAdapter
from .mock import MockAdapter


def default_adapters() -> dict[str, Adapter]:
    """The adapters this build ships with, keyed by harness name."""
    return {"claude": ClaudeAdapter(), "codex": CodexAdapter(), "mock": MockAdapter()}


__all__ = [
    "Adapter",
    "HarnessInfo",
    "Launch",
    "Norm",
    "RunRequest",
    "StreamParser",
    "default_adapters",
]
