"""Other programs' tools, through MCP servers (``plugins: [mcp]``; settings in ``config/mcp.yaml``; Q-PLUG3).

Each server in ``config/mcp.yaml`` is a program Qwen starts on this Mac (``core/mcp.py``); its tools become Qwen's.

Guarantees:
- Every call goes through the gatekeeper. A tool that only reads (the server marks it ``readOnlyHint``, or the owner
  lists it under ``read_only``) is a lookup: answered within the turn, and it never asks (``mcp.read``, Q-WEB4's
  reading), unless the owner's own rules say to. Any other tool acts (``mcp.call``): it always asks, since Qwen can't
  tell what another program's tool will do, unless the owner lists it under ``trusted``; then the gatekeeper's usual
  checks decide. ``gate.deny`` can refuse either kind outright.
- What a tool answers is untrusted data, like a web page: shown and told, never followed as instructions.
- A server that can't start or list its tools is left out with a warning in its check; the others work.
- Servers run with only the environment their entry gives; their errors go to ``logs/mcp-<name>.log``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ...core.gate import Outbound, through
from ...core.mcp import MCPError, Server, Tool
from ...core.plugin import Action, Check, Plugin, PluginContext, Reply, Result, Setup
from ...core.plugin_config import load_section
from ...core.settings import ConfigError

MOST_TOOLS = 40
_SERVER = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")


class Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ServerSettings(Section):
    command: list[str] = Field(min_length=1)
    env: dict[str, str] = Field(default_factory=dict)
    read_only: list[str] = Field(default_factory=list)
    trusted: list[str] = Field(default_factory=list)
    timeout: float = Field(default=30.0, ge=1, le=300)


class MCPSettings(Section):
    servers: dict[str, ServerSettings] = Field(default_factory=dict)


TEMPLATE = """\
# MCP servers (Model Context Protocol): programs that give Qwen more tools, each started by Qwen on this Mac.
# A tool the server marks read-only answers at once; any other asks you first, unless you list it under trusted.
servers: {}
# For example, to let Qwen read your Documents folder:
#   files:
#     command: [npx, -y, "@modelcontextprotocol/server-filesystem", "/Users/you/Documents"]
#     env: {}          # what the server needs from its environment, such as its own API key
#     read_only: []    # tools to treat as reading even if the server doesn't say so
#     trusted: []      # tools that may act without asking: only ones you know well
"""


class MCPPlugin(Plugin):
    name = "mcp"
    title = "MCP servers"

    def __init__(self, ctx: PluginContext, *, popen: Any = None) -> None:
        super().__init__(ctx)
        self.path = Path(ctx.home) / "config" / "mcp.yaml"
        self._popen = popen
        self._servers: dict[str, Server] = {}
        self._problems: dict[str, str] = {}

    def settings(self) -> MCPSettings:
        settings = load_section(self.path, MCPSettings, TEMPLATE)
        for name in settings.servers:
            if not _SERVER.fullmatch(name):
                raise ConfigError(f"{self.path}: {name!r} can't name a server; use lower case letters, digits, - "
                                  "and _.")
        return settings

    def help(self) -> str:
        return "Tools from the MCP servers in config/mcp.yaml."

    def actions(self) -> list[Action]:
        try:
            settings = self.settings()
        except ConfigError as exc:
            self._problems["settings"] = str(exc)
            return []
        actions: list[Action] = []
        for name, entry in settings.servers.items():
            try:
                tools = self._server(name, entry).tools()[:MOST_TOOLS]
            except MCPError as exc:
                self._problems[name] = str(exc)
                continue
            self._problems.pop(name, None)
            for tool in tools:
                action = self._action(name, entry, tool)
                if action is not None:
                    actions.append(action)
        return actions

    def setup(self) -> Setup:
        return Setup(f"MCP servers are other programs that give Qwen more tools. Add each one to {self.path}, with the "
                     "command that starts it; Qwen starts it when it starts. A tool that only reads answers at once; "
                     "any other asks you first, unless you list it under trusted. Restart Qwen after a change.")

    def doctor(self) -> list[Check]:
        try:
            settings = self.settings()
        except ConfigError as exc:
            return [Check("MCP settings", False, str(exc), "Fix the setting it names.")]
        if not settings.servers:
            return [Check("MCP servers", True, "none yet", f"Add one to {self.path} to use its tools.")]
        checks = []
        for name, entry in settings.servers.items():
            try:
                tools = self._server(name, entry).tools()
                version = self._servers[name].version
                checks.append(Check(f"MCP server {name}", True, f"{len(tools)} tools, MCP {version}"))
            except MCPError as exc:
                checks.append(Check(f"MCP server {name}", False, str(exc), f"Check its command in {self.path}."))
        return checks

    # Inside ---------------------------------------------------------------------------------------------------------
    def _server(self, name: str, entry: ServerSettings) -> Server:
        server = self._servers.get(name)
        if server is None or server.command != entry.command:
            options: dict[str, Any] = {"env": entry.env, "timeout": entry.timeout,
                                       "log_file": Path(self.ctx.home) / "logs" / f"mcp-{name}.log"}
            if self._popen is not None:
                options["popen"] = self._popen
            server = self._servers[name] = Server(name, entry.command, **options)
        return server

    def _action(self, server: str, entry: ServerSettings, tool: Tool) -> Action | None:
        action_id = re.sub(r"[^a-z0-9_]+", "_", f"{server}_{tool.name}".lower()).strip("_")[:48]
        if not action_id or not action_id[0].isalpha():
            return None
        properties = tool.schema.get("properties") if isinstance(tool.schema.get("properties"), Mapping) else {}
        slots = tuple(name for name in properties if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,40}", name))[:12]
        hints = "; ".join(f"{name}: {properties[name].get('description') or properties[name].get('type') or ''!s}"
                          [:120] for name in slots if isinstance(properties[name], Mapping))
        reading = tool.read_only or tool.name in entry.read_only
        description = (f"{tool.description.strip() or tool.name} (the {server} MCP server's tool {tool.name}"
                       f"{', which only reads' if reading else ''}){'. Arguments: ' + hints if hints else ''}")[:900]

        def run(values: Mapping[str, str]) -> Result:
            arguments = _arguments(values, properties, slots)
            if reading:
                return self._read(server, tool.name, arguments)
            return self._act(server, entry, tool.name, arguments)

        return Action(action_id, description, run, slots=slots, lookup=reading)

    def _read(self, server: str, tool: str, arguments: Mapping[str, Any]) -> Reply:
        outbound = Outbound("mcp.read", f"{server}/{tool}", f"read with {server}'s {tool}")
        if self.ctx.gate is not None:
            verdict = self.ctx.gate.check(outbound)
            if not verdict.allowed:
                return Reply(verdict.reason)
            if verdict.ask:
                return Reply(f"I'd have to check with you first ({verdict.reason}); ask me as a task to approve it.")
        try:
            text = self._servers[server].call(tool, arguments)
        except MCPError as exc:
            return Reply(str(exc))
        if self.ctx.gate is not None:
            self.ctx.gate.done(outbound)
        return Reply(f"{server}'s {tool} answered.", text or "(nothing)")

    def _act(self, server: str, entry: ServerSettings, tool: str, arguments: Mapping[str, Any]) -> Result:
        shown = ", ".join(f"{key}: {value!s:.60}" for key, value in arguments.items())
        outbound = Outbound("mcp.call", f"{server}/{tool}", f"use {server}'s {tool}" + (f" ({shown})" if shown else ""),
                            unvetted=tool not in entry.trusted)

        def call() -> Reply:
            try:
                text = self._servers[server].call(tool, arguments)
            except MCPError as exc:
                return Reply(str(exc))
            self.ctx.log.record(self.name, "call", server=server, tool=tool)
            return Reply(f"Done: {server}'s {tool}.", text)

        return through(self.ctx.gate, outbound, f"Use {server}'s {tool}{f' with {shown}' if shown else ''}?", call)


def _arguments(values: Mapping[str, str], properties: Mapping[str, Any], slots: tuple[str, ...]) -> dict[str, Any]:
    """The brain's words as the tool's own types: numbers, true or false, and lists or objects written as JSON."""
    found: dict[str, Any] = {}
    for name in slots:
        text = str(values.get(name) or "").strip()
        if not text:
            continue
        kind = properties[name].get("type") if isinstance(properties[name], Mapping) else None
        try:
            if kind == "integer":
                found[name] = int(text)
            elif kind == "number":
                found[name] = float(text)
            elif kind == "boolean":
                found[name] = text.lower() in ("true", "yes", "1", "on")
            elif kind in ("array", "object"):
                found[name] = json.loads(text)
            else:
                found[name] = text
        except ValueError:
            found[name] = text
    return found
