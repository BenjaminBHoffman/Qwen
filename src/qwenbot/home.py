"""The home folder: every file Qwen keeps, in one place (``$QWEN_HOME``, default ``~/qwen-home``).

Why one place: the installer, the core, the app, and the tests must agree on every path, and a test must be able to
point all of them at a temporary folder (tests never touch the real home).

Layout:
    config/qwen.yaml       settings (written from a commented template; see settings.py)
    config/mcp.yaml         MCP servers added in the Plugins tab
    personas/               one YAML per persona, with its voice clips beside it
    models/<role>/          the GGUF files the installer downloaded
    data/                   state: qwen.db (projects), devices.json, pairing.json, token, events
    data/logs/              every process's log
    data/wakewords/         the trained wake-phrase model

Security assumptions: the folder belongs to the owner; secrets in it (the API token, device-key hashes) are chmod 600.
"""

from __future__ import annotations

import os
import secrets
from pathlib import Path

from .util.fsutil import PRIVATE, write_atomic

ENV = "QWEN_HOME"
DEFAULT = "~/qwen-home"


class Home:
    def __init__(self, root: Path | str | None = None) -> None:
        self.root = Path(root or os.environ.get(ENV) or DEFAULT).expanduser()
        self.config = self.root / "config"
        self.personas = self.root / "personas"
        self.models = self.root / "models"
        self.data = self.root / "data"
        self.logs = self.data / "logs"
        self.wakewords = self.data / "wakewords"
        self.settings_file = self.config / "qwen.yaml"
        self.mcp_file = self.config / "mcp.yaml"
        self.memory_file = self.config / "memory.md"
        self.rules_file = self.config / "rules.json"
        self.db = self.data / "qwen.db"
        self.devices = self.data / "devices.json"
        self.pairing = self.data / "pairing.json"
        self.token_file = self.data / "token"
        self.port_file = self.data / "port"
        self.observed = self.data / "observed-memory.json"
        self.noca_state = self.data / "noca.json"

    def ensure(self) -> Home:
        for folder in (self.config, self.personas, self.models, self.data, self.logs, self.wakewords):
            folder.mkdir(parents=True, exist_ok=True)
        return self

    def new_token(self) -> str:
        """A fresh token for this launch of the core: the app reads it from the file (chmod 600); a web page can't."""
        token = secrets.token_urlsafe(32)
        write_atomic(self.token_file, token, mode=PRIVATE)
        return token

    def token(self) -> str:
        try:
            return self.token_file.read_text().strip()
        except OSError:
            return ""

    def model_dir(self, role: str) -> Path:
        return self.models / role

    def log(self, name: str) -> Path:
        return self.logs / f"{name}.log"
