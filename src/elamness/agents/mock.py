"""Adapter for the built-in mock agent."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from .. import failures
from .base import (
    HarnessInfo,
    Launch,
    Norm,
    RunRequest,
    SkillPlaces,
    billing_of,
    compact,
    digest,
    skill_names,
    truncate,
    usage_item,
)


class MockParser:
    def __init__(self) -> None:
        self._finished = False
        self._model: Any = None
        self._calls = 0

    def feed(self, line: str) -> list[Norm]:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return []
        kind = event.get("type")
        if kind == "start":
            self._model = event.get("model")
            data = {"harness_session_id": event.get("session"), "model": event.get("model")}
            if "key_source" in event:  # only when a test asked the mock to report one
                data.update(billing_of(event.get("key_source")))
            if "permission_mode" in event:
                data["permission_mode"] = event.get("permission_mode")
            if isinstance(event.get("skills"), list):
                data["skills"] = skill_names(event["skills"])
            return [Norm("started", data)]
        if kind == "usage":
            self._calls += 1
            return [
                usage_item(
                    event.get("message_id") or f"mock-call-{self._calls}",
                    event.get("model") or self._model,
                    event,
                    final=event.get("final", True) is True,
                    parent_tool_use_id=event.get("parent_tool_use_id"),
                )
            ]
        if kind == "message":
            return [Norm("message", {"text": truncate(str(event.get("text", "")))})]
        if kind == "tool":
            return [
                Norm(
                    "tool_call",
                    {
                        "tool_use_id": event.get("id"),
                        "name": event.get("name"),
                        "input": compact(event.get("input", {})),
                        "call_digest": digest([event.get("name"), event.get("input", {})]),
                    },
                )
            ]
        if kind == "tool_result":
            return [
                Norm(
                    "tool_result",
                    {
                        "tool_use_id": event.get("id"),
                        "is_error": bool(event.get("is_error")),
                        "content": truncate(str(event.get("content", "")), 4000),
                        "result_digest": digest(
                            [bool(event.get("is_error")), event.get("content", "")]
                        ),
                    },
                )
            ]
        if kind == "denied":
            return [
                Norm(
                    "denied",
                    {
                        "tool_use_id": event.get("id"),
                        "tool_name": event.get("name"),
                        "input": compact(event.get("input", {})),
                        "message": str(event.get("message", "")),
                        "rule": str(event["name"]) if event.get("name") else None,
                    },
                )
            ]
        if kind == "finish":
            self._finished = True
            return [
                Norm(
                    "finished",
                    {
                        "ok": bool(event.get("ok")),
                        "result": event.get("result"),
                        "error": event.get("error"),
                        "usage": event.get("usage") or {},
                        "cost_usd": event.get("cost_usd"),
                        "provider": event.get("provider"),
                        **(
                            {"failure": failure}
                            if (failure := failures.failure_of(event.get("failure")))
                            else {}
                        ),
                    },
                )
            ]
        return []

    def close(self, returncode: int, stderr_tail: str) -> list[Norm]:
        return []


class MockAdapter:
    name = "mock"
    supports_resume = True
    permission_mode = "default"

    def detect(self) -> HarnessInfo:
        return HarnessInfo(
            name=self.name,
            installed=True,
            path=sys.executable,
            version="built-in",
            signed_in=None,
            supports_resume=True,
            note="Built-in stand-in agent for tests and demos; spends nothing.",
        )

    def launch(self, request: RunRequest) -> Launch:
        argv = [sys.executable, "-m", "elamness.agents.mock_agent"]
        if request.resume_id:
            argv += ["--resume", request.resume_id]
        if request.model:
            argv += ["--model", request.model]
        for tool in request.allow_tools:
            argv += ["--allow", tool]
        for path in request.protected_paths:
            argv += ["--protect", str(path)]
        if request.read_only:
            argv.append("--read-only")
        if request.beside is not None:
            argv += ["--beside", str(request.beside)]
        for name in request.skills_off:
            argv += ["--skill-off", name]
        # As Claude Code is told, so that a test can see it with !env.
        env = {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"} if request.independent else {}
        return Launch(argv=argv, stdin_text=request.prompt, env=env)

    def workspace_rules(self, workspace: Path) -> list[str]:
        return ["Edit"]

    def skill_places(self) -> SkillPlaces:
        return SkillPlaces(".claude/skills", (), beside=True, switches=True)

    def parser(self) -> MockParser:
        return MockParser()

    def connection(self) -> dict[str, Any]:
        """Nothing: what the mock reports about itself is in its own stream."""
        return {}
