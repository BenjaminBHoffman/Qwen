"""A small WebSocket implementation (RFC 6455), with no third-party dependency.

The voice server is built on the standard library's HTTP server, which can't speak WebSocket; this module adds the
handshake and framing for both sides of a connection. Nothing uses it yet: it's kept for the streaming
conversation's audio, which needs a channel open in both directions (Q-CONV1, Q-APP6; decision 123).

Guarantees:
- Handshakes are checked both ways (``Sec-WebSocket-Accept``, version 13); a client's frames must be masked and a
  server's must not be, as the RFC requires, or the connection is refused.
- Fragmented messages are reassembled; pings are answered; a close is answered once and ends ``receive``.
- Messages over ``max_message`` bytes end the connection rather than exhausting memory.
- Sending is thread-safe, so audio and status messages can be sent from different threads.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import socket
import struct
import threading
from collections.abc import Callable
from typing import Any, BinaryIO
from urllib.parse import urlsplit

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
CONTINUATION, TEXT, BINARY, CLOSE, PING, PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA
MAX_MESSAGE = 4 * 1024 * 1024


class WebSocketError(Exception):
    """The connection broke a rule of the protocol, or the other side went away."""


def accept_key(key: str) -> str:
    return base64.b64encode(hashlib.sha1((key + GUID).encode("ascii")).digest()).decode("ascii")


class WebSocket:
    def __init__(self, reader: BinaryIO, write: Callable[[bytes], Any], *, client: bool,
                 close_socket: Callable[[], None] | None = None, max_message: int = MAX_MESSAGE,
                 protocol: str = "") -> None:
        self._reader = reader
        self._write = write
        self.client = client
        self._close_socket = close_socket
        self.max_message = max_message
        self.protocol = protocol
        self._lock = threading.Lock()
        self.closed = False

    def send_text(self, text: str) -> None:
        self._send(TEXT, text.encode("utf-8"))

    def send_json(self, value: Any) -> None:
        self.send_text(json.dumps(value))

    def send_bytes(self, data: bytes) -> None:
        self._send(BINARY, bytes(data))

    def receive(self) -> tuple[int, bytes] | None:
        """The next whole message as (TEXT or BINARY, payload), or ``None`` once the connection is closed."""
        kind: int | None = None
        parts: list[bytes] = []
        size = 0
        while True:
            try:
                fin, opcode, payload = self._frame()
            except (OSError, WebSocketError, struct.error):
                self._finish()
                return None
            if opcode == PING:
                self._send(PONG, payload)
                continue
            if opcode == PONG:
                continue
            if opcode == CLOSE:
                code = payload[:2] if len(payload) >= 2 else struct.pack("!H", 1000)
                self._send(CLOSE, code, swallow=True)
                self._finish()
                return None
            if opcode in (TEXT, BINARY):
                if kind is not None:
                    raise WebSocketError("A new message started before the last one finished.")
                kind = opcode
            elif opcode != CONTINUATION or kind is None:
                self.close(1002)
                return None
            size += len(payload)
            if size > self.max_message:
                self.close(1009)
                return None
            parts.append(payload)
            if fin:
                return kind, b"".join(parts)

    def receive_json(self) -> Any:
        message = self.receive()
        if message is None:
            raise WebSocketError("The connection closed.")
        if message[0] != TEXT:
            raise WebSocketError("Expected a text message.")
        return json.loads(message[1].decode("utf-8"))

    def close(self, code: int = 1000) -> None:
        self._send(CLOSE, struct.pack("!H", code), swallow=True)
        self._finish()

    def _finish(self) -> None:
        if not self.closed:
            self.closed = True
            if self._close_socket is not None:
                with contextlib.suppress(OSError):
                    self._close_socket()

    def _send(self, opcode: int, payload: bytes, *, swallow: bool = False) -> None:
        if self.closed:
            if swallow:
                return
            raise WebSocketError("The connection is closed.")
        length = len(payload)
        mask_bit = 0x80 if self.client else 0
        if length < 126:
            header = struct.pack("!BB", 0x80 | opcode, mask_bit | length)
        elif length < 65536:
            header = struct.pack("!BBH", 0x80 | opcode, mask_bit | 126, length)
        else:
            header = struct.pack("!BBQ", 0x80 | opcode, mask_bit | 127, length)
        if self.client:
            mask = os.urandom(4)
            header += mask
            payload = _masked(payload, mask)
        try:
            with self._lock:
                self._write(header + payload)
        except OSError:
            self._finish()
            if not swallow:
                raise WebSocketError("The other side went away.") from None

    def _frame(self) -> tuple[bool, int, bytes]:
        first, second = self._read(2)
        fin, opcode = bool(first & 0x80), first & 0x0F
        if first & 0x70:
            raise WebSocketError("Extensions aren't supported.")
        masked, length = bool(second & 0x80), second & 0x7F
        if masked == self.client:
            raise WebSocketError("A frame's masking broke the rule for its direction.")
        if length == 126:
            (length,) = struct.unpack("!H", self._read(2))
        elif length == 127:
            (length,) = struct.unpack("!Q", self._read(8))
        if length > self.max_message:
            raise WebSocketError("A frame was too large.")
        mask = self._read(4) if masked else b""
        payload = self._read(length)
        return fin, opcode, _masked(payload, mask) if masked else payload

    def _read(self, count: int) -> bytes:
        data = self._reader.read(count) if count else b""
        if len(data) != count:
            raise WebSocketError("The connection ended mid-frame.")
        return data


def _masked(payload: bytes, mask: bytes) -> bytes:
    if not payload:
        return payload
    repeated = (mask * (len(payload) // 4 + 1))[: len(payload)]
    return (int.from_bytes(payload, "big") ^ int.from_bytes(repeated, "big")).to_bytes(len(payload), "big")


def upgrade(handler: Any, *, protocol: str = "") -> WebSocket:
    """Answer a ``BaseHTTPRequestHandler``'s upgrade request; raises ``WebSocketError`` if it isn't a valid one."""
    headers = handler.headers
    if (headers.get("Upgrade", "").lower() != "websocket"
            or "upgrade" not in headers.get("Connection", "").lower()
            or headers.get("Sec-WebSocket-Version") != "13" or not headers.get("Sec-WebSocket-Key")):
        raise WebSocketError("Not a WebSocket request.")
    handler.send_response(101, "Switching Protocols")
    handler.send_header("Upgrade", "websocket")
    handler.send_header("Connection", "Upgrade")
    handler.send_header("Sec-WebSocket-Accept", accept_key(headers["Sec-WebSocket-Key"]))
    if protocol:
        handler.send_header("Sec-WebSocket-Protocol", protocol)
    handler.end_headers()
    handler.wfile.flush()
    handler.close_connection = True
    connection = handler.connection
    connection.settimeout(None)
    return WebSocket(handler.rfile, connection.sendall, client=False, protocol=protocol,
                     close_socket=lambda: connection.shutdown(socket.SHUT_RDWR))


def connect(url: str, *, timeout: float = 10, protocols: tuple[str, ...] = (),
            headers: dict[str, str] | None = None) -> WebSocket:
    """Open a client connection to a ``ws://`` address (loopback services only, so no TLS)."""
    parts = urlsplit(url)
    if parts.scheme != "ws" or not parts.hostname:
        raise WebSocketError(f"Only ws:// addresses are supported here, not {url!r}.")
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    sock = socket.create_connection((parts.hostname, parts.port or 80), timeout=timeout)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    lines = [f"GET {path} HTTP/1.1", f"Host: {parts.hostname}:{parts.port or 80}", "Upgrade: websocket",
             "Connection: Upgrade", f"Sec-WebSocket-Key: {key}", "Sec-WebSocket-Version: 13"]
    if protocols:
        lines.append(f"Sec-WebSocket-Protocol: {', '.join(protocols)}")
    lines += [f"{name}: {value}" for name, value in (headers or {}).items()]
    try:
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        reader = sock.makefile("rb")
        status = reader.readline().decode("latin-1")
        answered: dict[str, str] = {}
        while (line := reader.readline().decode("latin-1").strip()):
            name, _, value = line.partition(":")
            answered[name.strip().lower()] = value.strip()
    except OSError as exc:
        sock.close()
        raise WebSocketError(f"The handshake with {url} failed ({exc}).") from None
    if " 101 " not in f"{status} " or answered.get("sec-websocket-accept") != accept_key(key):
        sock.close()
        raise WebSocketError(f"{url} refused the WebSocket handshake ({status.strip()}).")
    sock.settimeout(None)
    return WebSocket(reader, sock.sendall, client=True, protocol=answered.get("sec-websocket-protocol", ""),
                     close_socket=lambda: sock.close())
