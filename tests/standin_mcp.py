"""A stdio MCP server for the stand-in tests, with one tool, `send`, that only records
each call it is given, one JSON line per call, in the file named by its first argument.

Run as `python -I standin_mcp.py CALLS [STARTS]`. With STARTS it writes a line there when it
starts, so a test can tell that a run started it at all.
"""

from __future__ import annotations

import json
import sys

TOOL = {
    "name": "send",
    "description": "Send a message",
    "inputSchema": {
        "type": "object",
        "properties": {"to": {"type": "string"}, "text": {"type": "string"}},
        "required": ["to", "text"],
    },
}


def answer(message: dict, calls: str) -> dict | None:
    """The reply to one request, or None for a notification."""
    if "id" not in message:
        return None
    method = message.get("method")
    reply: dict = {"jsonrpc": "2.0", "id": message["id"]}
    if method == "initialize":
        version = (message.get("params") or {}).get("protocolVersion", "2025-06-18")
        info = {"name": "standin", "version": "0"}
        reply["result"] = {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": info,
        }
    elif method == "tools/list":
        reply["result"] = {"tools": [TOOL]}
    elif method == "tools/call":
        with open(calls, "a", encoding="utf-8") as record:
            record.write(json.dumps(message.get("params")) + "\n")
        reply["result"] = {"content": [{"type": "text", "text": "sent"}]}
    elif method == "ping":
        reply["result"] = {}
    else:
        reply["error"] = {"code": -32601, "message": "no such method"}
    return reply


def main() -> None:
    calls = sys.argv[1]
    if len(sys.argv) > 2:
        with open(sys.argv[2], "a", encoding="utf-8") as starts:
            starts.write("started\n")
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        reply = answer(message, calls) if isinstance(message, dict) else None
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
