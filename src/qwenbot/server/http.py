"""The core's HTTP server, on 127.0.0.1 only (``port`` in qwen.yaml).

Two audiences, told apart by more than one check each:
- The Mac app (``/api/...``): the Host must be ``127.0.0.1:<port>`` or ``localhost:<port>``, there must be no
  ``Origin`` (web pages always send one), and ``X-Qwen-Token`` must match this launch's token (``data/token``,
  chmod 600; compared in constant time). ``/api/health`` alone needs nothing.
- Paired phones and PCs (``/remote...``), only with ``remote.enabled``: they arrive through Tailscale Serve, so the
  Host is this Mac's ``*.ts.net`` name; every route but the page and pairing needs a device key (a cookie, from
  pairing; devices.py), and ``remote.allowed_logins`` is checked against Tailscale's identity header.
Nothing here listens beyond this Mac: Tailscale Serve (never Funnel) is the only way in from another device.
"""

from __future__ import annotations

import hmac
import json
import logging
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

log = logging.getLogger(__name__)

MAX_BODY = 25 * 1024 * 1024


class HttpError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class Request:
    method: str
    path: str
    query: dict[str, str]
    headers: Any
    body: bytes = b""
    device: str = ""
    params: dict[str, str] = field(default_factory=dict)

    def json(self) -> dict[str, Any]:
        if not self.body:
            return {}
        try:
            value = json.loads(self.body)
        except ValueError:
            raise HttpError(400, "The body must be JSON.") from None
        if not isinstance(value, dict):
            raise HttpError(400, "The body must be a JSON object.")
        return value


@dataclass
class Response:
    status: int = 200
    body: bytes = b""
    content_type: str = "application/json"
    headers: dict[str, str] = field(default_factory=dict)

    @staticmethod
    def of(value: Any, status: int = 200) -> Response:
        return Response(status, json.dumps(value, default=str).encode())


Handler = Callable[[Request], Any]


class Router:
    def __init__(self) -> None:
        self._routes: list[tuple[str, re.Pattern[str], Handler, str]] = []

    def add(self, method: str, pattern: str, handler: Handler, *, audience: str = "app") -> None:
        regex = re.compile("^" + re.sub(r"<(\w+)>", r"(?P<\1>[^/]+)", pattern) + "$")
        self._routes.append((method, regex, handler, audience))

    def find(self, method: str, path: str) -> tuple[Handler, dict[str, str], str] | None:
        allowed = False
        for verb, regex, handler, audience in self._routes:
            match = regex.match(path)
            if match:
                allowed = True
                if verb == method:
                    return handler, match.groupdict(), audience
        if allowed:
            raise HttpError(405, f"{method} isn't allowed here.")
        return None


class Server:
    def __init__(self, router: Router, *, port: int, token: Callable[[], str],
                 remote: Callable[[], Any] | None = None, websocket: Callable[[Any], None] | None = None) -> None:
        self.router, self.port = router, port
        self._token, self._remote, self._websocket = token, remote, websocket
        self._http: ThreadingHTTPServer | None = None

    def start(self) -> None:
        owner = self

        class Bound(_Handler):
            server_owner = owner

        self._http = ThreadingHTTPServer(("127.0.0.1", self.port), Bound)
        self._http.daemon_threads = True
        self.port = self._http.server_address[1]
        threading.Thread(target=self._http.serve_forever, name="core-http", daemon=True).start()
        log.info("Qwen's core listens on 127.0.0.1:%s.", self.port)

    def stop(self) -> None:
        if self._http is not None:
            self._http.shutdown()
            self._http.server_close()

    # Checks ---------------------------------------------------------------------------------------------------------
    def check_app(self, headers: Any) -> None:
        host = (headers.get("Host") or "").lower()
        if host not in (f"127.0.0.1:{self.port}", f"localhost:{self.port}"):
            raise HttpError(403, "This is only for the Mac app.")
        if headers.get("Origin"):
            raise HttpError(403, "Requests from web pages aren't accepted here.")
        given = headers.get("X-Qwen-Token") or ""
        expected = self._token()
        if not expected or not hmac.compare_digest(given.encode(), expected.encode()):
            raise HttpError(401, "The token is missing or out of date; restart the app.")

    def check_remote(self, request: Request, *, need_device: bool) -> None:
        remote = self._remote() if self._remote else None
        if remote is None or not remote.enabled():
            raise HttpError(404, "Remote access is off; turn it on in the Devices tab on the Mac.")
        host = (request.headers.get("Host") or "").split(":")[0].lower()
        if not host.endswith(".ts.net"):
            raise HttpError(403, "Open this through your tailnet's address for the Mac.")
        if not remote.login_allowed(request.headers.get("Tailscale-User-Login")):
            raise HttpError(403, "Your Tailscale account isn't allowed to use Qwen.")
        if need_device:
            device = remote.device(request.headers.get("Cookie"), request.headers.get("Authorization"))
            if device is None:
                raise HttpError(401, "This device isn't paired; pair it from the Devices tab on the Mac.")
            request.device = device


class _Handler(BaseHTTPRequestHandler):
    server_owner: Server
    protocol_version = "HTTP/1.1"
    server_version = "Qwen"

    def log_message(self, format: str, *args: Any) -> None:
        log.debug("http: " + format, *args)

    def do_GET(self) -> None:
        self._serve("GET")

    def do_POST(self) -> None:
        self._serve("POST")

    def do_DELETE(self) -> None:
        self._serve("DELETE")

    def _serve(self, method: str) -> None:
        owner = self.server_owner
        parts = urlsplit(self.path)
        try:
            found = owner.router.find(method, parts.path)
            if found is None:
                raise HttpError(404, "There's nothing here.")
            handler, params, audience = found
            request = Request(method, parts.path, {k: v[-1] for k, v in parse_qs(parts.query).items()},
                              self.headers, params=params)
            if audience == "app":
                owner.check_app(self.headers)
            elif audience in ("remote", "remote-open"):
                owner.check_remote(request, need_device=audience == "remote")
            if audience == "websocket":
                owner.check_app(self.headers)
                if owner._websocket is not None:
                    owner._websocket(self)
                return
            request.body = self._body()
            result = handler(request)
            response = result if isinstance(result, Response) else Response.of(result if result is not None else
                                                                               {"ok": True})
        except HttpError as exc:
            response = Response.of({"error": str(exc)}, exc.status)
        except (ValueError, KeyError, LookupError) as exc:
            response = Response.of({"error": str(exc).strip("'\"")}, 400)
        except Exception as exc:
            log.exception("%s %s failed", method, parts.path)
            response = Response.of({"error": f"Something went wrong: {exc}"}, 500)
        self._send(response)

    def _body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise HttpError(413, "That's too big.")
        return self.rfile.read(length) if length else b""

    def _send(self, response: Response) -> None:
        try:
            self.send_response(response.status)
            self.send_header("Content-Type", response.content_type)
            self.send_header("Content-Length", str(len(response.body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for name, value in response.headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(response.body)
        except OSError:
            pass
