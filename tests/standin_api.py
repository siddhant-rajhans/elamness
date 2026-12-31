"""A stand-in for the model APIs, on the loopback interface, for real agent CLIs.

Claude Code and Codex can each be pointed at another address in their own settings, so a
real `claude` or `codex` can run a whole turn against this instead of a paid API: it answers
every model request with one short reply and the token counts it is given, and keeps the
requests it saw. Nothing leaves the machine and nothing is spent.

It speaks just enough of two wire formats: Anthropic's Messages API (`POST /v1/messages`,
streamed or not) and OpenAI's Responses API (`POST /v1/responses`, streamed), as the CLIs'
own sources read them. It is a test helper, not a model: every answer is the same text,
unless a `script` is given, which decides each Messages API answer from the request.
"""

from __future__ import annotations

import json
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

Turn = str | tuple[str, dict[str, Any]]


@dataclass(frozen=True)
class Refusal:
    """An answer that is an API error, for a script to give."""

    status: int
    kind: str
    message: str


# What a script answers: a text, content blocks ({"type": "tool_use", "name", "input"} or
# {"type": "text", "text"}), or an error.
Answer = str | list[dict[str, Any]] | Refusal
Script = Callable[[dict[str, Any]], Answer]


class _Server(ThreadingHTTPServer):
    """A program that is stopped drops its connections: no fault here, and not worth a word."""

    def handle_error(self, request: Any, client_address: Any) -> None:
        if not isinstance(sys.exc_info()[1], ConnectionError):
            super().handle_error(request, client_address)


class StandIn:
    """`with StandIn(...) as api:` serves on `api.url` until the block ends.

    `turns` scripts the model in Claude Code's loop: each streamed request of that loop (one
    that offers Bash or ToolSearch, which a tool's own model call, such as a web search's,
    does not) takes the next turn, a (tool name, input) pair asking for that call, or a text
    that ends the turn. A tool the request does not offer yet (an MCP tool, a web search or fetch,
    which Claude Code 2.1.352 defers) is first loaded with ToolSearch, as a model does,
    without taking the turn. Once the turns run out, every answer is `text`.

    `codex_turns` does the same for Codex, whose models call its tools from a short script
    (its `exec` tool, codex-cli 0.180.0): each turn is such a script, made with `run_command`
    or `patch`, or a text in a list of its own that ends the turn.
    """

    def __init__(
        self,
        text: str = "ok",
        anthropic_usage: dict[str, Any] | None = None,
        openai_usage: dict[str, Any] | None = None,
        script: Script | None = None,
        turns: list[Turn] | None = None,
        codex_turns: list[str | list[str]] | None = None,
    ) -> None:
        self.text = text
        self.script = script
        self.turns = list(turns or [])
        self.codex_turns = list(codex_turns or [])
        self.anthropic_usage = anthropic_usage or {"input_tokens": 1000, "output_tokens": 10}
        self.openai_usage = openai_usage or {"input_tokens": 1000, "output_tokens": 10}
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._server = _Server(("127.0.0.1", 0), _handler(self))
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def __enter__(self) -> StandIn:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._server.shutdown()
        self._server.server_close()

    def seen(self, path: str, body: dict[str, Any]) -> int:
        with self._lock:
            self.requests.append({"path": path, "body": body})
            return len(self.requests)

    def block(self, body: dict[str, Any], number: int) -> dict[str, Any]:
        """The content block that answers one request: the next turn, or text."""
        offered = {t.get("name") for t in body.get("tools") or [] if isinstance(t, dict)}
        with self._lock:
            loop = bool(offered & {"Bash", "ToolSearch"}) and body.get("stream")
            turn = self.turns[0] if self.turns and loop else None
            if isinstance(turn, tuple):
                name, tool_input = turn
                if name not in offered and not _loaded(body, name) and "ToolSearch" in offered:
                    tool_input, name = {"query": f"select:{name}"}, "ToolSearch"
                else:
                    self.turns.pop(0)
                return {
                    "type": "tool_use",
                    "id": f"toolu_standin_{number:04d}",
                    "name": name,
                    "input": tool_input,
                }
            if turn is not None:
                self.turns.pop(0)
            return {"type": "text", "text": turn if turn is not None else self.text}

    def item(self, number: int) -> dict[str, Any]:
        """The item that answers one Responses API request: the next Codex turn, or text."""
        with self._lock:
            turn = self.codex_turns.pop(0) if self.codex_turns else [self.text]
        if isinstance(turn, str):
            return {
                "type": "custom_tool_call",
                "id": f"ctc_standin_{number:04d}",
                "call_id": f"call_standin_{number:04d}",
                "name": "exec",
                "input": turn,
                "status": "completed",
            }
        return {
            "type": "message",
            "id": f"msg_standin_{number:04d}",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": turn[0], "annotations": []}],
        }

    def model_calls(self) -> list[dict[str, Any]]:
        """The requests that asked a model for an answer."""
        wanted = ("/v1/messages", "/v1/responses")
        with self._lock:
            return [r for r in self.requests if r["path"].split("?")[0].endswith(wanted)]


def run_command(line: str, **more: Any) -> str:
    """A Codex turn that runs one command line and hands the model its output."""
    call = json.dumps({"cmd": line, **more})
    return f"const r = await tools.exec_command({call}); text(r);"


def patch(text: str) -> str:
    """A Codex turn that applies one patch."""
    return f"text(await tools.apply_patch({json.dumps(text)}));"


def _loaded(body: dict[str, Any], name: str) -> bool:
    """Whether ToolSearch already loaded this tool earlier in the conversation."""
    found = False

    def walk(value: Any) -> None:
        nonlocal found
        if isinstance(value, dict):
            if value.get("type") == "tool_reference" and name in value.values():
                found = True
            for inner in value.values():
                walk(inner)
        elif isinstance(value, list):
            for inner in value:
                walk(inner)

    walk(body.get("messages"))
    return found


def _sse(event: str, data: dict[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()


def _blocks(answer: str | list[dict[str, Any]], number: int) -> list[dict[str, Any]]:
    """An answer as content blocks, each tool call with an id of its own."""
    if isinstance(answer, str):
        return [{"type": "text", "text": answer}]
    return [
        {"id": f"toolu_standin_{number:04d}_{at}", **block}
        if block.get("type") == "tool_use"
        else block
        for at, block in enumerate(answer)
    ]


def _messages(
    api: StandIn, number: int, body: dict[str, Any], answer: str | list[dict[str, Any]]
) -> tuple[bytes, str]:
    """One Messages API answer: the stream Claude Code reads, or the plain message."""
    model = str(body.get("model") or "claude-haiku-4-5")
    blocks = _blocks(answer, number)
    stop = "tool_use" if any(block["type"] == "tool_use" for block in blocks) else "end_turn"
    usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
        "service_tier": "standard",
        **api.anthropic_usage,
    }
    message = {
        "id": f"msg_standin_{number:04d}",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {**usage, "output_tokens": 1},
    }
    if not body.get("stream"):
        whole = {
            **message,
            "content": blocks,
            "stop_reason": stop,
            "usage": usage,
        }
        return json.dumps(whole).encode(), "application/json"
    out = _sse("message_start", {"type": "message_start", "message": message})
    for at, block in enumerate(blocks):
        if block["type"] == "tool_use":
            opened = {**block, "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
        else:
            opened = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": block["text"]}
        for kind, more in (
            ("content_block_start", {"content_block": opened}),
            ("content_block_delta", {"delta": delta}),
            ("content_block_stop", {}),
        ):
            out += _sse(kind, {"type": kind, "index": at, **more})
    end = {"stop_reason": stop, "stop_sequence": None}
    final = {
        key: usage[key]
        for key in (
            "input_tokens",
            "output_tokens",
            "cache_creation_input_tokens",
            "cache_read_input_tokens",
        )
    }
    out += _sse("message_delta", {"type": "message_delta", "delta": end, "usage": final})
    out += _sse("message_stop", {"type": "message_stop"})
    return out, "text/event-stream"


def _responses(api: StandIn, number: int, body: dict[str, Any]) -> tuple[bytes, str]:
    """One Responses API answer, streamed the way Codex reads it."""
    model = str(body.get("model") or "gpt-6.2-sol")
    response_id = f"resp_standin_{number:04d}"
    counts = {
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "output_tokens": 0,
        "reasoning_output_tokens": 0,
    }
    counts.update(api.openai_usage)
    usage = {
        "input_tokens": counts["input_tokens"],
        "input_tokens_details": {"cached_tokens": counts["cached_input_tokens"]},
        "output_tokens": counts["output_tokens"],
        "output_tokens_details": {"reasoning_tokens": counts["reasoning_output_tokens"]},
        "total_tokens": counts["input_tokens"] + counts["output_tokens"],
    }
    response = {
        "id": response_id,
        "object": "response",
        "status": "in_progress",
        "model": model,
        "output": [],
    }
    item = api.item(number)
    said = "".join(part["text"] for part in item.get("content") or [])
    empty = {"content": []} if item["type"] == "message" else {"input": ""}
    out = _sse("response.created", {"type": "response.created", "response": response})
    out += _sse(
        "response.output_item.added",
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {**item, "status": "in_progress", **empty},
        },
    )
    if said:
        out += _sse(
            "response.output_text.delta",
            {
                "type": "response.output_text.delta",
                "item_id": item["id"],
                "output_index": 0,
                "content_index": 0,
                "delta": said,
            },
        )
    out += _sse(
        "response.output_item.done",
        {"type": "response.output_item.done", "output_index": 0, "item": item},
    )
    done = {**response, "status": "completed", "output": [item], "usage": usage}
    out += _sse("response.completed", {"type": "response.completed", "response": done})
    return out, "text/event-stream"


def _handler(api: StandIn) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_: object) -> None:  # quiet
            return

        def _send(self, status: int, payload: bytes, kind: str, model: str | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(payload)))
            if model is not None:
                # The model that answered, as OpenAI's API names it in a header of its own.
                self.send_header("openai-model", model)
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:  # noqa: N802
            api.seen(self.path, {})
            if self.path.split("?")[0].endswith("/models"):
                self._send(
                    200,
                    json.dumps({"object": "list", "data": [], "models": []}).encode(),
                    "application/json",
                )
                return
            self._send(
                404, b'{"error": {"type": "not_found", "message": "stand-in"}}', "application/json"
            )

        def do_HEAD(self) -> None:  # noqa: N802
            self._send(200, b"", "text/plain")

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                body = {}
            path = self.path.split("?")[0]
            number = api.seen(self.path, body if isinstance(body, dict) else {})
            if path.endswith("/messages/count_tokens"):
                self._send(200, b'{"input_tokens": 100}', "application/json")
            elif path.endswith("/messages"):
                answer = api.script(body) if api.script else [api.block(body, number)]
                if isinstance(answer, Refusal):
                    error = {"type": answer.kind, "message": answer.message}
                    payload = json.dumps({"type": "error", "error": error}).encode()
                    self._send(answer.status, payload, "application/json")
                else:
                    self._send(200, *_messages(api, number, body, answer))
            elif path.endswith("/responses"):
                model = str(body.get("model") or "gpt-6.2-sol")
                self._send(200, *_responses(api, number, body), model=model)
            else:
                self._send(
                    404,
                    b'{"error": {"type": "not_found", "message": "stand-in"}}',
                    "application/json",
                )

    return Handler
