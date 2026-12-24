"""The one HTTP client every outbound call uses.

Why a single module: every network call must have a timeout (NFR-4.5), responses must be size-capped so a
misbehaving server can't exhaust memory, and only ``http``/``https`` URLs may be opened (``urllib`` would otherwise
also open ``file://`` and ``ftp://``). Doing that once, here, means no adapter can forget it.

Guarantees:
- Every call takes a required ``timeout`` in seconds; there is no default that waits forever.
- Bodies over ``max_bytes`` raise ``NetError`` instead of being read into memory.
- Requests to loopback addresses (127.0.0.1, ::1, localhost) never go through a proxy, so traffic meant for the
  Mac's own services (llama-server, SearXNG, test stand-ins) can't leave the machine by way of a proxy setting.
- Redirects are followed only to http and https URLs; any other target ends the request with the redirect itself.
- HTTP error statuses are returned as responses, not raised, so each adapter decides what a status means.

Security assumptions: TLS uses the system's default trust store through ``ssl.create_default_context()``.
"""

from __future__ import annotations

import json
import ssl
import urllib.error
import urllib.request
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from http.client import HTTPMessage
from typing import IO, Any
from urllib.parse import urlsplit

DEFAULT_MAX_BYTES = 32 * 1024 * 1024
_LOOPBACK = {"127.0.0.1", "::1", "localhost"}


class NetError(Exception):
    """The request didn't produce an HTTP response: connection refused, DNS failure, timeout, or oversize body."""

    def __init__(self, message: str, *, timeout: bool = False) -> None:
        super().__init__(message)
        self.timeout = timeout


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: Mapping[str, str]
    body: bytes

    def json(self) -> Any:
        """Decode the body as JSON; raises ``ValueError`` when it isn't."""
        return json.loads(self.body.decode("utf-8"))

    def header(self, name: str) -> str | None:
        wanted = name.lower()
        for key, value in self.headers.items():
            if key.lower() == wanted:
                return value
        return None


def post_json(
    url: str,
    payload: Any,
    *,
    timeout: float,
    headers: Mapping[str, str] | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> HttpResponse:
    """POST ``payload`` as JSON and return the response, whatever its status."""
    body = json.dumps(payload).encode("utf-8")
    merged = {"Content-Type": "application/json", "Accept": "application/json", **(headers or {})}
    return request("POST", url, body=body, headers=merged, timeout=timeout, max_bytes=max_bytes)


def request(
    method: str,
    url: str,
    *,
    timeout: float,
    body: bytes | None = None,
    headers: Mapping[str, str] | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> HttpResponse:
    """Send one request. Raises ``NetError`` when no HTTP response arrives."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise NetError(f"Refusing to open {url!r}: only http and https URLs are allowed.")
    req = urllib.request.Request(url, data=body, method=method, headers=dict(headers or {}))
    opener = _opener(parts.hostname)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return HttpResponse(resp.status, dict(resp.headers.items()), _read_capped(resp, max_bytes, url))
    except urllib.error.HTTPError as exc:
        with exc:
            data = _read_capped(exc, max_bytes, url)
        return HttpResponse(exc.code, dict(exc.headers.items()) if exc.headers else {}, data)
    except TimeoutError as exc:
        raise NetError(f"{url} didn't answer within {timeout:g} s.", timeout=True) from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise NetError(f"{url} didn't answer within {timeout:g} s.", timeout=True) from exc
        raise NetError(f"Couldn't connect to {url}: {exc.reason}.") from exc
    except OSError as exc:
        raise NetError(f"Couldn't connect to {url}: {exc}.") from exc


class StreamRefused(NetError):
    """A streamed request got an HTTP status other than 200; ``status`` and ``body`` (its start) say why."""

    def __init__(self, url: str, status: int, body: bytes) -> None:
        super().__init__(f"{url} answered {status}.")
        self.status, self.body = status, body


def stream_lines(
    method: str,
    url: str,
    *,
    timeout: float,
    body: bytes | None = None,
    headers: Mapping[str, str] | None = None,
    max_line: int = 1_000_000,
) -> Iterator[str]:
    """Send one request and yield the response's lines as they arrive (server-sent events, Q-CONV1).

    ``timeout`` bounds each wait for more of the answer, not the whole of it. A status other than 200 raises
    ``StreamRefused``; no answer at all raises ``NetError``. Closing the iterator closes the connection, which is how
    a server such as llama-server is told to stop generating.
    """
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise NetError(f"Refusing to open {url!r}: only http and https URLs are allowed.")
    req = urllib.request.Request(url, data=body, method=method, headers=dict(headers or {}))
    try:
        response = _opener(parts.hostname).open(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        with exc:
            data = _read_capped(exc, 4096, url)
        raise StreamRefused(url, exc.code, data) from None
    except (TimeoutError, urllib.error.URLError, OSError) as exc:
        reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        if isinstance(reason, TimeoutError):
            raise NetError(f"{url} didn't answer within {timeout:g} s.", timeout=True) from exc
        raise NetError(f"Couldn't connect to {url}: {reason}.") from exc
    try:
        with response:
            while line := response.readline(max_line):
                yield line.decode("utf-8", "replace").rstrip("\r\n")
    except TimeoutError as exc:
        raise NetError(f"{url} stopped answering for {timeout:g} s.", timeout=True) from exc
    except OSError as exc:
        raise NetError(f"The answer from {url} broke off: {exc}.") from exc


def is_loopback(host: str) -> bool:
    return host.lower().strip("[]") in _LOOPBACK


class _HttpOnlyRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to http or https; otherwise the 3xx response is returned as it is."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        if urlsplit(newurl).scheme not in ("http", "https"):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener(host: str) -> urllib.request.OpenerDirector:
    https = urllib.request.HTTPSHandler(context=ssl.create_default_context())
    if is_loopback(host):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}), https, _HttpOnlyRedirects())
    return urllib.request.build_opener(https, _HttpOnlyRedirects())


def _read_capped(stream: Any, max_bytes: int, url: str) -> bytes:
    data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise NetError(f"{url} sent more than {max_bytes} bytes; the response was dropped.")
    return bytes(data)
