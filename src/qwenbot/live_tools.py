"""``qwenbot live-tools``: the MCP server ``speech voice-chat`` starts for Live mode (decision 55), on stdin and
stdout, one JSON-RPC message per line. Two tools, as GPT-Live's front can only delegate or end the call: ask_qwen
hands the owner's request to Qwen's brain through the running core (it looks things up, remembers, and starts
projects as always) and returns the answer to say, in ASCII; end_call ends Live mode."""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Callable
from typing import Any, BinaryIO

from . import __version__
from .home import Home
from .live import ascii_text
from .util import net

log = logging.getLogger(__name__)

PROTOCOL = "2025-06-18"
ANSWER_LIMIT = 420  # characters: VoiceChat replays a result token by token before it speaks again
TOOLS = [
    {"name": "ask_qwen",
     "description": "Ask Qwen's main brain, which can look things up, see the owner's projects, notes, and memory, "
                    "and start work. Use it for anything current, personal, or to do. Pass the owner's request in "
                    "their own words; it returns the answer to tell them.",
     "inputSchema": {"type": "object", "properties": {
         "request": {"type": "string", "description": "The owner's request, in their own words."}},
         "required": ["request"]}},
    {"name": "end_call",
     "description": "End the live call: the owner is done, or wants the normal voice back.",
     "inputSchema": {"type": "object", "properties": {}}},
]


def serve(home: Home, *, read: BinaryIO | None = None, write: BinaryIO | None = None,
          ask: Callable[[str], str] | None = None, end: Callable[[], str] | None = None) -> int:
    """Answer MCP requests until stdin closes (speech voice-chat ended)."""
    source, sink = read or sys.stdin.buffer, write or sys.stdout.buffer
    ask = ask or (lambda text: _core(home, "/api/live/ask", {"text": text}).get("reply", ""))
    end = end or (lambda: _core(home, "/api/live", {"on": False}).get("said", ""))
    for raw in source:
        try:
            message = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(message, dict) or "id" not in message:
            continue  # a notification (initialized, cancelled): nothing to answer
        reply = _answer(message, ask, end)
        sink.write((json.dumps({"jsonrpc": "2.0", "id": message["id"], **reply}) + "\n").encode("utf-8"))
        sink.flush()
    return 0


def _answer(message: dict[str, Any], ask: Callable[[str], str], end: Callable[[], str]) -> dict[str, Any]:
    method, params = message.get("method"), message.get("params") or {}
    if method == "initialize":
        version = str(params.get("protocolVersion") or PROTOCOL)
        return {"result": {"protocolVersion": version, "capabilities": {"tools": {}},
                           "serverInfo": {"name": "qwen", "version": __version__}}}
    if method == "ping":
        return {"result": {}}
    if method == "tools/list":
        return {"result": {"tools": TOOLS}}
    if method == "tools/call":
        name, arguments = params.get("name"), params.get("arguments") or {}
        try:
            if name == "ask_qwen":
                request = str(arguments.get("request") or "").strip()
                if not request:
                    return _text("Say what the owner asked.", error=True)
                answer = ascii_text(ask(request), limit=ANSWER_LIMIT)
                return _text(answer or "Qwen had nothing to add.")
            if name == "end_call":
                end()
                return _text("The call ends in a moment; say goodbye now.")
        except Exception as exc:  # the core is down, or slow: VoiceChat says so in its own words
            log.warning("A Live mode tool failed: %s", exc)
            return _text("Qwen's main brain couldn't be reached just now.", error=True)
        return {"error": {"code": -32602, "message": f"No tool called {name}."}}
    return {"error": {"code": -32601, "message": f"Unknown method {method}."}}


def _text(text: str, *, error: bool = False) -> dict[str, Any]:
    return {"result": {"content": [{"type": "text", "text": ascii_text(text)}], "isError": error}}


def _core(home: Home, path: str, body: dict[str, Any]) -> dict[str, Any]:
    from .cli import CoreLink  # the CLI's way to the running core (its port file, else qwen.yaml's)

    response = net.post_json(CoreLink(home)._url(path), body, timeout=120, headers={"X-Qwen-Token": home.token()})
    data = response.json()
    return data if isinstance(data, dict) else {}
