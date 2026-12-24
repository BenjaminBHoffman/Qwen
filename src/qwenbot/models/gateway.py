"""The model gateway: one OpenAI-compatible endpoint on 127.0.0.1 for every model call, Qwen's own and NOCA's
(decision 5 in docs/DESIGN.md).

Why a gateway: NOCA's router (and anything else) only needs an address; whether the model behind a request is
loaded is the scheduler's business. A request names a role (``brain``, ``orchestrator``, ``coder``, or an alias such as
``noca/planning``), and the gateway holds a lease on that role's model for exactly as long as the request runs,
loading it first if needed.

Behaviour:
- ``POST /v1/chat/completions`` and ``/v1/completions`` are forwarded to the role's llama-server, streamed back as
  they arrive when ``stream`` is set. The role's template options (reasoning effort) and sampling are filled in
  when the request doesn't set them; the request's own values win.
- ``X-Qwen-Urgent: 1`` marks the conversation: its lease is never preempted, and it may preempt background ones.
  A preempted request is cut off upstream (closing the connection stops llama-server's generation) and answered
  503 with ``"type": "qwen_preempted"``, so the caller retries later.
- ``GET /v1/models`` lists the roles; ``GET /health`` answers 200; ``GET /status`` is the scheduler's status.

Security assumptions: it listens on 127.0.0.1 only. A web page could still reach 127.0.0.1, so a request carrying an
``Origin`` header, or a body that isn't ``application/json`` (which a page can't send without a CORS preflight that
is never answered), is refused.
"""

from __future__ import annotations

import http.client
import json
import logging
import socket
import threading
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .catalog import ROLES, Spec, role_of
from .scheduler import ModelBusy, Scheduler

log = logging.getLogger(__name__)

MAX_BODY = 64 * 1024 * 1024
FORWARDED = ("/v1/chat/completions", "/v1/completions")


class Gateway:
    def __init__(self, scheduler: Scheduler, specs: Mapping[str, Spec], *, port: int, timeout: float = 1800.0,
                 acquire_timeout: float = 1500.0) -> None:
        self.scheduler, self.specs = scheduler, dict(specs)
        self.port, self.timeout, self.acquire_timeout = port, timeout, acquire_timeout
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        gateway = self

        class Handler(_Handler):
            owner = gateway

        self._server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, name="model-gateway", daemon=True)
        self._thread.start()
        log.info("The model gateway listens on 127.0.0.1:%s.", self.port)

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def engine_of(self, role: str) -> str:
        return str(getattr(self.scheduler.servers.get(role), "engine", "") or "llama.cpp")

    def prepare(self, role: str, body: dict[str, Any], engine: str = "llama.cpp") -> dict[str, Any]:
        """The request as the serving engine wants it: its model name, and the role's reasoning effort and
        sampling where the request doesn't set them (the request's own values win)."""
        spec = self.specs[role]
        prepared = dict(body)
        defaults = spec.request_options(engine)
        if engine == "splash":
            prepared["model"] = spec.hub_model
            kwargs = prepared.pop("chat_template_kwargs", None) or {}
            if "reasoning_effort" not in prepared and kwargs.get("reasoning_effort"):
                effort = str(kwargs["reasoning_effort"])
                prepared["reasoning_effort"] = "none" if effort in ("off", "none") else effort
        else:
            prepared["model"] = role
            kwargs = dict(defaults.pop("chat_template_kwargs", {}) or {})
            if "reasoning_effort" in prepared:
                kwargs.pop("enable_thinking", None)
                kwargs["reasoning_effort"] = prepared.pop("reasoning_effort")
            kwargs.update(body.get("chat_template_kwargs") or {})
            if kwargs:
                prepared["chat_template_kwargs"] = kwargs
        for key, value in defaults.items():
            prepared.setdefault(key, value)
        return prepared


class _Handler(BaseHTTPRequestHandler):
    owner: Gateway
    protocol_version = "HTTP/1.0"
    server_version = "QwenGateway"

    def log_message(self, format: str, *args: Any) -> None:
        log.debug("gateway: " + format, *args)

    def do_GET(self) -> None:
        if self.path == "/health":
            self._json(200, {"ok": True})
        elif self.path == "/v1/models":
            self._json(200, {"object": "list", "data": [{"id": role, "object": "model", "owned_by": "qwen",
                                                          "title": self.owner.specs[role].title}
                                                         for role in ROLES if role in self.owner.specs]})
        elif self.path == "/status":
            self._json(200, self.owner.scheduler.status())
        else:
            self._error(404, "There's nothing here.")

    def do_POST(self) -> None:
        if self.headers.get("Origin"):
            self._error(403, "Requests from web pages aren't accepted.")
            return
        if not (self.headers.get("Content-Type") or "").lower().startswith("application/json"):
            self._error(415, "Send JSON (Content-Type: application/json).")
            return
        path = self.path.split("?", 1)[0]
        if path not in FORWARDED:
            self._error(404, f"{path} isn't served here; use /v1/chat/completions.")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= MAX_BODY:
                raise ValueError
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            self._error(400, "The body must be a JSON object.")
            return
        role = role_of(str(body.get("model") or ""), self.owner.specs)
        if role is None or role not in self.owner.specs:
            self._error(404, f"No model called {body.get('model')!r}; use brain, orchestrator, or coder.")
            return
        urgent = self.headers.get("X-Qwen-Urgent") == "1"
        purpose = (self.headers.get("X-Qwen-Purpose") or "")[:80]
        try:
            lease = self.owner.scheduler.acquire(role, purpose=purpose, preemptible=not urgent, urgent=urgent,
                                                 timeout=self.owner.acquire_timeout)
        except ModelBusy as exc:
            self._error(503, str(exc), kind="qwen_busy")
            return
        try:
            self._forward(role, path, self.owner.prepare(role, body, self.owner.engine_of(role)), lease)
        finally:
            self.owner.scheduler.release(lease)

    def _forward(self, role: str, path: str, body: dict[str, Any], lease: Any) -> None:
        spec = self.owner.specs[role]
        connection = http.client.HTTPConnection("127.0.0.1", spec.port, timeout=self.owner.timeout)
        finished = threading.Event()
        held: dict[str, socket.socket] = {}

        def watch() -> None:
            # http.client hands an HTTP/1.0 connection's socket to the response and forgets it, so the socket is
            # captured right after the request is sent; shutting it down stops llama-server's generation.
            while not finished.is_set():
                if lease.cancel.wait(0.2):
                    sock = held.get("sock")
                    if not finished.is_set() and sock is not None:
                        try:
                            sock.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass
                    return

        threading.Thread(target=watch, name="gateway-watch", daemon=True).start()
        try:
            connection.request("POST", path, body=json.dumps(body).encode(),
                               headers={"Content-Type": "application/json"})
            if connection.sock is not None:
                held["sock"] = connection.sock
            upstream = connection.getresponse()
            if body.get("stream"):
                self.send_response(upstream.status)
                self.send_header("Content-Type", upstream.getheader("Content-Type") or "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self._sent_headers = True
                while chunk := upstream.readline(1_000_000):
                    self.wfile.write(chunk)
                    self.wfile.flush()
                if lease.preempted:
                    self._sse_error("preempted")
            else:
                data = upstream.read()
                if lease.preempted:
                    raise OSError("preempted")
                self.send_response(upstream.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        except (OSError, http.client.HTTPException) as exc:
            if lease.preempted:
                self._try_error(503, "The conversation needed the memory; try this request again shortly.",
                                kind="qwen_preempted", stream=bool(body.get("stream")))
            else:
                self._try_error(502, f"The {spec.title} stopped answering ({exc}).", stream=bool(body.get("stream")))
        finally:
            finished.set()
            connection.close()

    def _try_error(self, status: int, message: str, *, kind: str = "qwen_upstream", stream: bool) -> None:
        try:
            if stream and getattr(self, "_sent_headers", False):
                self._sse_error(message, kind=kind)
            else:
                self._error(status, message, kind=kind)
        except OSError:
            pass

    def _sse_error(self, message: str, *, kind: str = "qwen_preempted") -> None:
        payload = json.dumps({"error": {"message": message, "type": kind}})
        self.wfile.write(f"data: {payload}\n\n".encode())
        self.wfile.flush()

    def _json(self, status: int, value: Any) -> None:
        data = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _error(self, status: int, message: str, *, kind: str = "qwen_request") -> None:
        self._json(status, {"error": {"message": message, "type": kind}})
