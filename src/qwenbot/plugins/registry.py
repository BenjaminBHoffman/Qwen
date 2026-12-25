"""Plugins: what the Plugins tab lists and what the brain can call.

This build's plugins are MCP servers (``config/mcp.yaml``; mcp.py, from the old project): programs on this Mac that
offer tools. A server's read-only tools (its ``readOnlyHint``) are offered to the brain as lookups; any other tool
is offered only once you mark it trusted in the tab, since the brain can't ask a server what a tool will change.
Qwen's own cores and services are listed too, with their status, so the tab shows everything Qwen can use.

Guarantees: a server is started only when its tools are first needed; a server that fails is shown with its reason
and never stops the others; tool results reach the brain as data, at most 8,000 characters (mcp.py).
"""

from __future__ import annotations

import logging
import re
import shlex
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ..util.fsutil import write_atomic
from .mcp import MCPError, Server, Tool

log = logging.getLogger(__name__)
_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,30}$")


@dataclass
class Entry:
    name: str
    command: list[str]
    env: dict[str, str] = field(default_factory=dict)
    enabled: bool = True
    trusted: list[str] = field(default_factory=list)


class PluginError(ValueError):
    """A plugin entry that can't be added or changed as asked; the message says why."""


class Plugins:
    def __init__(self, config: Path, logs: Path, *, core_status: Callable[[], list[dict[str, Any]]] | None = None,
                 server_factory: Callable[..., Server] = Server) -> None:
        self.config, self.logs = config, logs
        self._core_status = core_status or (lambda: [])
        self._factory = server_factory
        self._servers: dict[str, Server] = {}
        self._tools: dict[str, list[Tool]] = {}
        self._problems: dict[str, str] = {}
        self._lock = threading.RLock()
        self.entries = self._load()

    # The tab ------------------------------------------------------------------------------------------------------
    def catalog(self) -> list[dict[str, Any]]:
        listed = [{**item, "kind": "core"} for item in self._core_status()]
        for entry in self.entries:
            tools = self._tools.get(entry.name)
            listed.append({"name": entry.name, "kind": "mcp", "enabled": entry.enabled,
                           "command": shlex.join(entry.command), "problem": self._problems.get(entry.name, ""),
                           "tools": [{"name": t.name, "description": t.description[:200], "read_only": t.read_only,
                                      "trusted": t.name in entry.trusted} for t in (tools or [])]})
        return listed

    def add(self, name: str, command: str, env: dict[str, str] | None = None) -> None:
        name = name.strip().lower()
        if not _NAME.match(name):
            raise PluginError("Use a short name: lowercase letters, digits, - or _.")
        if any(entry.name == name for entry in self.entries):
            raise PluginError(f"There's already a plugin called {name}.")
        argv = shlex.split(command)
        if not argv:
            raise PluginError("Give the command that starts the MCP server, for example "
                              "`npx -y @modelcontextprotocol/server-filesystem ~/Documents`.")
        with self._lock:
            self.entries.append(Entry(name, argv, dict(env or {})))
            self._save()

    def remove(self, name: str) -> None:
        with self._lock:
            self._close(name)
            self.entries = [entry for entry in self.entries if entry.name != name]
            self._save()

    def set_enabled(self, name: str, enabled: bool) -> None:
        with self._lock:
            self._entry(name).enabled = enabled
            if not enabled:
                self._close(name)
            self._save()

    def set_trusted(self, name: str, tool: str, trusted: bool) -> None:
        with self._lock:
            entry = self._entry(name)
            entry.trusted = sorted(set(entry.trusted) - {tool} | ({tool} if trusted else set()))
            self._save()

    def refresh(self, name: str) -> None:
        """List a server's tools now (the tab's Check button); its problem, if any, is shown in the catalog."""
        self._load_tools(self._entry(name))

    # The brain ----------------------------------------------------------------------------------------------------
    def capabilities(self) -> list[tuple[str, str]]:
        """Each enabled MCP server, as a capability the orb draws: (id, name)."""
        return [(f"plugin:{_safe(entry.name)}", entry.name) for entry in self._load() if entry.enabled]

    def tools_for_brain(self) -> list[dict[str, Any]]:
        offered = []
        for entry in self.entries:
            if not entry.enabled:
                continue
            for tool in self._load_tools(entry):
                if tool.read_only or tool.name in entry.trusted:
                    offered.append({"type": "function", "function": {
                        "name": _tool_name(entry.name, tool.name),
                        "description": f"[{entry.name}] {tool.description[:300]}",
                        "parameters": tool.schema or {"type": "object", "properties": {}}}})
        return offered

    def has(self, name: str) -> bool:
        return self._find(name) is not None

    def call(self, name: str, arguments: dict[str, Any]) -> str:
        found = self._find(name)
        if found is None:
            raise PluginError(f"There's no plugin tool called {name}.")
        entry, tool = found
        if not (tool.read_only or tool.name in entry.trusted):
            raise PluginError(f"{entry.name}'s {tool.name} isn't trusted; allow it in the Plugins tab first.")
        return self._server(entry).call(tool.name, arguments)

    def close(self) -> None:
        with self._lock:
            for name in list(self._servers):
                self._close(name)

    # Inside -------------------------------------------------------------------------------------------------------
    def _find(self, name: str) -> tuple[Entry, Tool] | None:
        for entry in self.entries:
            if entry.enabled and name.startswith(f"mcp__{_safe(entry.name)}__"):
                for tool in self._tools.get(entry.name) or []:
                    if _tool_name(entry.name, tool.name) == name:
                        return entry, tool
        return None

    def _load_tools(self, entry: Entry) -> list[Tool]:
        if entry.name in self._tools:
            return self._tools[entry.name]
        try:
            tools = self._server(entry).tools()
            self._problems.pop(entry.name, None)
        except MCPError as exc:
            self._problems[entry.name] = str(exc)
            log.warning("The MCP server %s isn't available: %s", entry.name, exc)
            tools = []
        self._tools[entry.name] = tools
        return tools

    def _server(self, entry: Entry) -> Server:
        with self._lock:
            if entry.name not in self._servers:
                self._servers[entry.name] = self._factory(entry.name, entry.command, env=entry.env,
                                                          log_file=self.logs / f"mcp-{entry.name}.log")
            return self._servers[entry.name]

    def _close(self, name: str) -> None:
        server = self._servers.pop(name, None)
        self._tools.pop(name, None)
        if server is not None:
            server.close()

    def _entry(self, name: str) -> Entry:
        for entry in self.entries:
            if entry.name == name:
                return entry
        raise PluginError(f"There's no plugin called {name}.")

    def _load(self) -> list[Entry]:
        if not self.config.exists():
            return []
        try:
            raw = yaml.safe_load(self.config.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as exc:
            log.warning("config/mcp.yaml isn't valid YAML (%s); no MCP servers loaded.", exc)
            return []
        entries = []
        for item in raw.get("servers") or []:
            if isinstance(item, dict) and _NAME.match(str(item.get("name") or "")) and item.get("command"):
                command = item["command"]
                argv = shlex.split(command) if isinstance(command, str) else [str(part) for part in command]
                entries.append(Entry(str(item["name"]), argv, {str(k): str(v) for k, v in (item.get("env") or {})
                                                               .items()}, bool(item.get("enabled", True)),
                                     [str(t) for t in item.get("trusted") or []]))
        return entries

    def _save(self) -> None:
        data = {"servers": [{"name": e.name, "command": e.command, "env": e.env, "enabled": e.enabled,
                             "trusted": e.trusted} for e in self.entries]}
        write_atomic(self.config, "# MCP servers Qwen can use (the Plugins tab writes this file).\n"
                     + yaml.safe_dump(data, sort_keys=False))


def _safe(name: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "_", name)


def _tool_name(server: str, tool: str) -> str:
    return f"mcp__{_safe(server)}__{_safe(tool)}"[:64]
