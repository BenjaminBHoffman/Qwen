"""A stand-in MCP server for tests/test_mcp.py: ``python fake_mcp.py MODE REQUESTS_FILE``.

MODE is "modern" (2026-07-28: answers server/discover, wants _meta on every request), "legacy" (2025-11-25: refuses
server/discover, needs initialize first), "silent" (legacy, and says nothing to server/discover, as some old servers
do), or "future" (modern, but only a later version). Every request it gets is appended to REQUESTS_FILE, one JSON
object per line; tools: read_note (read-only), write_note, fail, and env (the names of its environment variables).
"""

import json
import os
import sys

MODE, REQUESTS = sys.argv[1], sys.argv[2]
NOTES = {"groceries": "eggs, milk, coffee"}
TOOLS = [
    {"name": "read_note", "description": "Read a note by its title.", "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "properties": {"title": {"type": "string", "description": "the note's title"}}}},
    {"name": "write_note", "description": "Write a note.",
     "inputSchema": {"type": "object", "properties": {"title": {"type": "string"}, "body": {"type": "string"},
                                                      "pinned": {"type": "boolean"}, "copies": {"type": "integer"}}}},
    {"name": "fail", "description": "Always fails.", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "env", "description": "Lists the environment's names.", "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "properties": {}}},
]
initialized = False


def send(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def result(number, value):
    send({"jsonrpc": "2.0", "id": number, "result": {"resultType": "complete", **value} if MODE == "modern"
          else value})


def error(number, code, message, data=None):
    send({"jsonrpc": "2.0", "id": number, "error": {"code": code, "message": message,
                                                    **({"data": data} if data else {})}})


for line in sys.stdin:
    message = json.loads(line)
    with open(REQUESTS, "a") as out:
        out.write(json.dumps(message) + "\n")
    method, number, params = message.get("method"), message.get("id"), message.get("params") or {}
    if number is None:
        if method == "notifications/initialized":
            initialized = True
        continue
    if method == "server/discover":
        if MODE == "modern":
            result(number, {"supportedVersions": ["2026-07-28"], "capabilities": {"tools": {}}})
        elif MODE == "future":
            error(number, -32022, "Unsupported protocol version", {"supported": ["2027-03-01"]})
        elif MODE == "legacy":
            error(number, -32601, "Method not found")
        continue
    if MODE == "modern":
        meta = params.get("_meta") or {}
        if meta.get("io.modelcontextprotocol/protocolVersion") != "2026-07-28" or \
                "io.modelcontextprotocol/clientCapabilities" not in meta:
            error(number, -32602, "Invalid params: _meta is missing")
            continue
    elif method == "initialize":
        result(number, {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}},
                        "serverInfo": {"name": "fake", "version": "1"}})
        send({"jsonrpc": "2.0", "id": "server-1", "method": "ping"})
        continue
    elif not initialized:
        error(number, -32002, "Not initialized")
        continue
    if method == "tools/list":
        cursor = params.get("cursor")
        page = TOOLS[2:] if cursor == "page-2" else TOOLS[:2]
        result(number, {"tools": page, **({} if cursor else {"nextCursor": "page-2"})})
    elif method == "tools/call":
        name, arguments = params.get("name"), params.get("arguments") or {}
        if name == "read_note":
            result(number, {"content": [{"type": "text", "text": NOTES.get(arguments.get("title"), "no such note")}]})
        elif name == "write_note":
            NOTES[arguments.get("title", "")] = arguments.get("body", "")
            result(number, {"content": [{"type": "text", "text": f"wrote {json.dumps(arguments, sort_keys=True)}"},
                                        {"type": "image", "data": "AAAA", "mimeType": "image/png"}]})
        elif name == "fail":
            result(number, {"content": [{"type": "text", "text": "the disk is full"}], "isError": True})
        elif name == "env":
            result(number, {"content": [{"type": "text", "text": " ".join(sorted(os.environ))}]})
        else:
            error(number, -32602, f"Unknown tool {name}")
    else:
        error(number, -32601, "Method not found")
