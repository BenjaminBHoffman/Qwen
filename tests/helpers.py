"""Stand-ins for external services, so tests never touch the network (NFR-9.1)."""

from __future__ import annotations

import json
import socket
import sys
import tempfile
import threading
import unittest
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

Answer = tuple[int, dict[str, str], Any]


@dataclass
class Recorded:
    method: str
    path: str
    headers: dict[str, str]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body)


class _QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        """A client that gave up (a timeout test) is expected; don't print a traceback for it."""


class StandIn:
    """A local HTTP server posing as an external service.

    It records every request and answers from a script: each answer is ``(status, headers, body)`` or a function of
    the recorded request returning one. Answers are used in order, and the last one repeats.
    """

    def __init__(self, *answers: Answer | Callable[[Recorded], Answer]) -> None:
        self._script = list(answers)
        self.requests: list[Recorded] = []
        self._lock = threading.Lock()

    def __enter__(self) -> StandIn:
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                owner._answer(self)

            def do_POST(self) -> None:
                owner._answer(self)

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._server = _QuietServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(5)

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def _answer(self, handler: BaseHTTPRequestHandler) -> None:
        length = int(handler.headers.get("Content-Length") or 0)
        recorded = Recorded(handler.command, handler.path, dict(handler.headers.items()), handler.rfile.read(length))
        with self._lock:
            self.requests.append(recorded)
            item = self._script.pop(0) if len(self._script) > 1 else self._script[0]
        status, headers, body = item(recorded) if callable(item) else item
        if isinstance(body, dict | list):
            data = json.dumps(body).encode()
        elif isinstance(body, str):
            data = body.encode()
        else:
            data = bytes(body)
        handler.send_response(status)
        for key, value in headers.items():
            handler.send_header(key, value)
        if not any(key.lower() == "content-type" for key in headers):
            handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)


def free_port() -> int:
    """A local port with nothing listening on it, for connection-refused tests."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def write_fake_cli(folder: Path, name: str, body: str) -> Path:
    """An executable script standing in for a command-line tool, run by this test's own Python."""
    path = folder / name
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(0o755)
    return path


def _no_exec(path: object, argv: object) -> None:
    raise AssertionError(f"A test tried to replace the test process with {path}; stand in for it instead.")


class TempDirTestCase(unittest.TestCase):
    """Gives each test a fresh temporary folder in ``self.tmp``.

    No test may replace the test process (``os.execv``): one that tries fails at once, instead of the suite turning
    into whatever program it started (found on the owner's Mac, where a test once started a real speech engine).
    """

    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch("os.execv", _no_exec))


def make_home(folder: Path, settings_yaml: str) -> Any:
    """A home folder with the given ``assistant.yaml`` and the other starter files."""
    from assistant.core.settings import Home, init_home

    home = Home(folder / "home")
    init_home(home)
    home.assistant_yaml.write_text(settings_yaml, encoding="utf-8")
    return home
