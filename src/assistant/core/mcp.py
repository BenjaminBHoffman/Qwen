"""A client for MCP servers (the Model Context Protocol; Q-PLUG3), over stdio: a program Qwen starts on this Mac, which
exchanges JSON-RPC 2.0 messages, one per line, on its standard input and output.

Verified December 23, 2026 (docs/DESIGN.md, the verification log): the current revision, 2026-07-28, has no
``initialize`` handshake: every request carries the protocol version and the client's capabilities in ``_meta``. A
client that also talks to older servers probes with ``server/discover`` first: a ``DiscoverResult`` (or a modern
error such as "unsupported version", -32022) means a modern server; any other error, or no answer, means an older one,
which gets ``initialize`` and ``notifications/initialized`` (2025-11-25). Results may carry ``resultType``:
"complete", or "input_required" (a server asking for more, which this client doesn't support); none means complete.

Guarantees:
- A server gets only the environment it's given, with PATH and HOME; never the owner's .env or the Keychain.
- Every request waits at most its timeout, then fails with a plain reason; a server that exits is started again at
  the next request, as the specification recommends.
- What a server writes to its standard error goes to its log file, never to the model or the owner's screen.
- Tool results are text only, cut to ``MOST_TEXT`` characters; anything else they hold is named, not passed on.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import logging
import os
import subprocess
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

MODERN = "2026-07-28"
LEGACY = "2025-11-25"
PROBE_SECONDS = 5.0
MOST_TEXT = 8000
MOST_PAGES = 20
CLIENT = {"name": "qwen", "version": "1"}
UNSUPPORTED_VERSION = -32022


class MCPError(RuntimeError):
    """An MCP server couldn't be started, didn't answer, or refused; the message says which, and why."""


@dataclass(frozen=True)
class Tool:
    """A server's tool: its name, what it does, its arguments (a JSON Schema), and whether it only reads."""

    name: str
    description: str
    schema: Mapping[str, Any] = field(default_factory=dict)
    read_only: bool = False


class Server:
    """One MCP server, started on first use. Safe from any thread: requests are matched to answers by their id."""

    def __init__(self, name: str, command: Sequence[str], *, env: Mapping[str, str] | None = None,
                 log_file: Path | None = None, timeout: float = 30.0,
                 popen: Callable[..., Any] = subprocess.Popen) -> None:
        if not command:
            raise MCPError(f"The MCP server {name!r} has no command.")
        self.name, self.command, self.timeout = name, list(command), timeout
        self._env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", ""),
                     **dict(env or {})}
        self._log_file, self._popen = log_file, popen
        self._process: Any = None
        self._lock = threading.RLock()
        self._write = threading.Lock()
        self._waiting: dict[int, tuple[threading.Event, list[dict[str, Any]]]] = {}
        self._ids = itertools.count(1)
        self.version = ""
        self._tools: list[Tool] | None = None

    # The protocol ---------------------------------------------------------------------------------------------------
    def tools(self) -> list[Tool]:
        """The server's tools (listed once, page by page; a restart lists them again)."""
        with self._lock:
            self._ensure()
            if self._tools is None:
                found: list[Tool] = []
                cursor: str | None = None
                for _page in range(MOST_PAGES):
                    result = self._request("tools/list", {"cursor": cursor} if cursor else {})
                    for item in result.get("tools") or []:
                        if isinstance(item, Mapping) and isinstance(item.get("name"), str):
                            hints = item.get("annotations") if isinstance(item.get("annotations"), Mapping) else {}
                            schema = item.get("inputSchema") if isinstance(item.get("inputSchema"), Mapping) else {}
                            found.append(Tool(item["name"], str(item.get("description") or ""), schema,
                                              hints.get("readOnlyHint") is True))
                    cursor = result.get("nextCursor") if isinstance(result.get("nextCursor"), str) else None
                    if not cursor:
                        break
                self._tools = found
            return list(self._tools)

    def call(self, tool: str, arguments: Mapping[str, Any]) -> str:
        """Call a tool; its text, or ``MCPError`` with the server's own words when the tool failed."""
        with self._lock:
            self._ensure()
        result = self._request("tools/call", {"name": tool, "arguments": dict(arguments)})
        texts = []
        for item in result.get("content") or []:
            if not isinstance(item, Mapping):
                continue
            if item.get("type") == "text":
                texts.append(str(item.get("text") or ""))
            else:
                texts.append(f"[{item.get('type', 'something')} from {self.name}, not shown]")
        if not texts and result.get("structuredContent") is not None:
            texts.append(json.dumps(result["structuredContent"], ensure_ascii=False))
        text = "\n".join(texts).strip()[:MOST_TEXT]
        if result.get("isError"):
            raise MCPError(f"{self.name}'s {tool} failed: {text or 'it gave no reason'}")
        return text

    def close(self) -> None:
        """Stop the server: close its input, then wait, then terminate it (the specification's order)."""
        with self._lock:
            process, self._process = self._process, None
            self._tools = None
        if process is None:
            return
        with contextlib.suppress(OSError, ValueError):
            process.stdin.close()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=3)

    # Inside ---------------------------------------------------------------------------------------------------------
    def _ensure(self) -> None:
        """Start the server if it isn't running, and find out which protocol it speaks."""
        if self._process is not None and self._process.poll() is None:
            return
        if self._process is not None:
            log.info("The MCP server %s stopped; starting it again", self.name)
            self._tools = None
        def launch(errors: Any) -> Any:
            return self._popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
                               env=self._env)

        try:
            if self._log_file is None:
                self._process = launch(subprocess.DEVNULL)
            else:
                self._log_file.parent.mkdir(parents=True, exist_ok=True)
                with self._log_file.open("ab") as errors:  # the child keeps its own copy of the file
                    self._process = launch(errors)
        except OSError as exc:
            raise MCPError(f"The MCP server {self.name} couldn't start ({exc.strerror or type(exc).__name__}); "
                           "check its command in config/mcp.yaml.") from None
        self.version = ""
        threading.Thread(target=self._read, args=(self._process,), name=f"mcp-{self.name}", daemon=True).start()
        self._negotiate()

    def _negotiate(self) -> None:
        try:
            found = self._request("server/discover", {}, timeout=PROBE_SECONDS, version=MODERN)
        except _Answered as exc:
            if exc.code == UNSUPPORTED_VERSION:
                supported = (exc.data or {}).get("supported") if isinstance(exc.data, Mapping) else None
                raise MCPError(f"{self.name} speaks MCP {', '.join(map(str, supported or [])) or 'another version'}, "
                               f"and Qwen speaks {MODERN} and {LEGACY}.") from None
            found = None
        except MCPError:
            found = None
        if found is not None:
            versions = found.get("supportedVersions") or []
            if MODERN not in versions:
                raise MCPError(f"{self.name} speaks MCP {', '.join(map(str, versions))}, and Qwen speaks {MODERN} "
                               f"and {LEGACY}.")
            self.version = MODERN
            return
        answer = self._request("initialize", {"protocolVersion": LEGACY, "capabilities": {}, "clientInfo": CLIENT},
                               version="")
        self.version = str(answer.get("protocolVersion") or LEGACY)
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _request(self, method: str, params: Mapping[str, Any], *, timeout: float | None = None,
                 version: str | None = None) -> dict[str, Any]:
        version = self.version if version is None else version
        body = dict(params)
        if version and version != LEGACY and not version.startswith("2024") and not version.startswith("2025"):
            body["_meta"] = {"io.modelcontextprotocol/protocolVersion": version,
                             "io.modelcontextprotocol/clientCapabilities": {},
                             "io.modelcontextprotocol/clientInfo": CLIENT}
        number = next(self._ids)
        done: tuple[threading.Event, list[dict[str, Any]]] = (threading.Event(), [])
        self._waiting[number] = done
        try:
            self._send({"jsonrpc": "2.0", "id": number, "method": method, "params": body})
            if not done[0].wait(self.timeout if timeout is None else timeout):
                raise MCPError(f"{self.name} didn't answer {method} in time.")
        finally:
            self._waiting.pop(number, None)
        message = done[1][0]
        if "error" in message:
            error = message["error"] if isinstance(message["error"], Mapping) else {}
            raise _Answered(self.name, method, error)
        result = message.get("result")
        if not isinstance(result, dict):
            raise MCPError(f"{self.name} answered {method} without a result.")
        if result.get("resultType", "complete") != "complete":
            raise MCPError(f"{self.name} needs more from Qwen to answer that ({result.get('resultType')}), which "
                           "Qwen can't give yet.")
        return result

    def _send(self, message: Mapping[str, Any]) -> None:
        line = json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n"
        process = self._process
        if process is None:
            raise MCPError(f"{self.name} isn't running.")
        try:
            with self._write:
                process.stdin.write(line.encode("utf-8"))
                process.stdin.flush()
        except (OSError, ValueError):
            raise MCPError(f"{self.name} stopped while Qwen was talking to it.") from None

    def _read(self, process: Any) -> None:
        """Answers go to whoever waits for them; a server's own requests are answered (ping) or refused."""
        for raw in process.stdout:
            try:
                message = json.loads(raw)
            except ValueError:
                log.warning("The MCP server %s wrote a line that isn't JSON", self.name)
                continue
            if not isinstance(message, dict):
                continue
            number = message.get("id")
            if "method" in message:
                if number is not None:
                    reply: dict[str, Any] = ({"result": {}} if message["method"] == "ping" else
                                             {"error": {"code": -32601, "message": "Qwen doesn't support that."}})
                    with contextlib.suppress(MCPError):
                        self._send({"jsonrpc": "2.0", "id": number, **reply})
                continue
            waiting = self._waiting.get(number) if isinstance(number, int) else None
            if waiting is not None:
                waiting[1].append(message)
                waiting[0].set()


class _Answered(MCPError):
    """The server answered with an error: its code and data, for the negotiation."""

    def __init__(self, server: str, method: str, error: Mapping[str, Any]) -> None:
        self.code = error.get("code") if isinstance(error.get("code"), int) else 0
        self.data = error.get("data")
        super().__init__(f"{server} refused {method}: {error.get('message') or 'no reason given'}")
