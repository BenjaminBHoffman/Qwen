"""Devices that talk to Qwen (the Devices tab's first half; ported from the old project's ``core/remote.py``):
device keys, pairing codes, bearer keys, the account allow-list, and the tailnet name.

Why: the core listens only on 127.0.0.1, and Tailscale Serve brings it to the
owner's other devices over HTTPS. Inside the tailnet each device still needs its own key, so a shared or lost device
can be shut out at once without touching the others.

Guarantees:
- Pairing codes are 8 characters from an alphabet without look-alikes (no 0, O, 1, I, L, or U), shown as
  ``ABCD-EFGH``. A code lasts 10 minutes and 5 tries, works once, and is stored only as a hash in
  ``data/pairing.json`` (chmod 600). Starting a new pairing cancels the previous code.
- Device keys are 256-bit random tokens. Only their SHA-256 hashes are stored, in ``data/devices.json`` (chmod 600);
  a key is shown once, when it is made. A key is compared with every stored hash in constant time.
- ``remove`` revokes a device at once: the next request with its key fails.
- The device cookie is ``Secure; HttpOnly; SameSite=Strict`` with a one-year ``Max-Age``.
- ``login_allowed`` enforces ``remote.allowed_logins`` against the ``Tailscale-User-Login`` header, which Tailscale
  Serve sets for tailnet users and strips from incoming requests. With a list set, a request without the header (a
  tagged device, or anything that didn't come through Serve) is refused. RFC 2047-encoded values are decoded first.
- ``tailscale_hostname`` reads this Mac's MagicDNS name from ``tailscale status --json`` and explains each way that
  can fail.

Security assumptions: the identity header can be trusted only because the server listens on 127.0.0.1, so the only
way in from another device is through Serve. A program on the Mac could forge the header, which is why a device key
is always required as well. A pairing code has about 39 bits of entropy: ample against 5 tries, though not against
someone who can already read the owner's files.
"""

from __future__ import annotations

import hashlib
import logging
import hmac
import json
import re
import secrets
import shutil
import subprocess
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.header import decode_header, make_header
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from typing import Any, Literal

from .util.fsutil import PRIVATE, read_json, write_json

_log = logging.getLogger(__name__)
ALPHABET = "ABCDEFGHJKMNPQRSTVWXYZ23456789"
CODE_LENGTH = 8
PAIRING_LIFETIME = timedelta(minutes=10)
PAIRING_TRIES = 5
COOKIE_NAME = "qwen_device"
COOKIE_MAX_AGE = 365 * 24 * 60 * 60
LAST_SEEN_EVERY = timedelta(hours=1)
MAC_APP_CLI = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
_DEVICE_NAME = re.compile(r"[\w .'()-]{1,40}")

Kind = Literal["paired", "bearer"]


class RemoteError(Exception):
    """Remote access can't be set up or used as asked. The message says what to do."""


class PairingError(RemoteError):
    """A pairing code that didn't work. The message says why and what to do next."""


@dataclass(frozen=True)
class Device:
    name: str
    kind: Kind
    created: str
    last_seen: str | None = None


class Devices:
    def __init__(
        self,
        devices_path: Path,
        pairing_path: Path,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.devices_path = Path(devices_path)
        self.pairing_path = Path(pairing_path)
        self._clock = clock or (lambda: datetime.now().astimezone())
        self._lock = threading.Lock()

    def start_pairing(self) -> str:
        """A new one-time code, shown as ``ABCD-EFGH``; any earlier code stops working."""
        code = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH))
        pending = {
            "code_hash": _hash(code),
            "expires": (self._clock() + PAIRING_LIFETIME).isoformat(),
            "tries_left": PAIRING_TRIES,
        }
        with self._lock:
            write_json(self.pairing_path, pending, mode=PRIVATE)
        self._record("pairing_started")
        return f"{code[:4]}-{code[4:]}"

    def redeem(self, code: str, name: str) -> str:
        """Trade the pairing code for a device key named ``name``. Raises ``PairingError`` with the reason."""
        clean_name = _device_name(name)
        with self._lock:
            pending = read_json(self.pairing_path, None)
            if not pending:
                raise PairingError("No pairing code is waiting. Use Pair a device in the Devices tab on the Mac.")
            if self._clock() >= datetime.fromisoformat(pending["expires"]):
                self.pairing_path.unlink(missing_ok=True)
                raise PairingError("That code has expired. Get a new code from the Devices tab on the Mac.")
            if not hmac.compare_digest(_hash(_normalize_code(code)), str(pending["code_hash"])):
                tries = int(pending["tries_left"]) - 1
                if tries <= 0:
                    self.pairing_path.unlink(missing_ok=True)
                    raise PairingError(
                        "That code was entered wrongly too many times, so it's cancelled. "
                        "Get a new code from the Devices tab."
                    )
                write_json(self.pairing_path, {**pending, "tries_left": tries}, mode=PRIVATE)
                raise PairingError(f"That code isn't right. {tries} {'try' if tries == 1 else 'tries'} left.")
            devices = self._load()
            _check_free(clean_name, devices)
            self.pairing_path.unlink(missing_ok=True)
            key = self._create(clean_name, "paired", devices)
        self._record("paired", device=clean_name)
        return key

    def add(self, name: str) -> str:
        """A bearer key for a script or a Siri Shortcut. It is returned once and never stored."""
        clean_name = _device_name(name)
        with self._lock:
            devices = self._load()
            _check_free(clean_name, devices)
            key = self._create(clean_name, "bearer", devices)
        self._record("added", device=clean_name)
        return key

    def remove(self, name: str) -> bool:
        wanted = name.strip().casefold()
        with self._lock:
            devices = self._load()
            kept = [entry for entry in devices if str(entry["name"]).casefold() != wanted]
            if len(kept) == len(devices):
                return False
            self._save(kept)
        self._record("removed", device=name.strip())
        return True

    def list(self) -> list[Device]:
        with self._lock:
            return [_device(entry) for entry in self._load()]

    def check(self, key: str | None) -> Device | None:
        """The device a key belongs to, or ``None``. Every stored hash is compared, in constant time."""
        if not key:
            return None
        digest = _hash(key)
        with self._lock:
            devices = self._load()
            match: dict[str, Any] | None = None
            for entry in devices:
                if hmac.compare_digest(digest, str(entry["key_hash"])):
                    match = entry
            if match is None:
                return None
            now = self._clock()
            seen = match.get("last_seen")
            if seen is None or now - datetime.fromisoformat(seen) >= LAST_SEEN_EVERY:
                match["last_seen"] = now.isoformat(timespec="seconds")
                self._save(devices)
            return _device(match)

    def _create(self, name: str, kind: Kind, devices: list[dict[str, Any]]) -> str:
        key = secrets.token_urlsafe(32)
        created = self._clock().isoformat(timespec="seconds")
        devices.append({"name": name, "kind": kind, "key_hash": _hash(key), "created": created, "last_seen": None})
        self._save(devices)
        return key

    def _load(self) -> list[dict[str, Any]]:
        return list(read_json(self.devices_path, {"devices": []}).get("devices") or [])

    def _save(self, devices: list[dict[str, Any]]) -> None:
        write_json(self.devices_path, {"devices": devices}, mode=PRIVATE)

    def _record(self, action: str, **details: object) -> None:
        _log.info("devices: %s %s", action, details or "")


def device_cookie(key: str) -> str:
    """The ``Set-Cookie`` value that keeps a paired device signed in for a year."""
    return f"{COOKIE_NAME}={key}; Path=/; Max-Age={COOKIE_MAX_AGE}; Secure; HttpOnly; SameSite=Strict"


def key_from_cookie(header: str | None) -> str | None:
    if not header:
        return None
    jar: SimpleCookie = SimpleCookie()
    try:
        jar.load(header)
    except CookieError:
        return None
    morsel = jar.get(COOKIE_NAME)
    return morsel.value if morsel is not None and morsel.value else None


def key_from_authorization(header: str | None) -> str | None:
    if not header:
        return None
    scheme, _, value = header.strip().partition(" ")
    return (value.strip() or None) if scheme.lower() == "bearer" else None


def login_allowed(header: str | None, allowed: Sequence[str]) -> bool:
    """Whether ``Tailscale-User-Login`` passes ``remote.allowed_logins``; an empty list allows everyone."""
    wanted = [entry.strip().casefold() for entry in allowed if entry.strip()]
    if not wanted:
        return True
    if not header:
        return False
    return _decode(header).strip().casefold() in wanted


def tailscale_hostname(
    *,
    binary: str | None = None,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    timeout: float = 10,
) -> str:
    """This Mac's tailnet name, such as ``mac.tail1234.ts.net``, from ``tailscale status --json``."""
    command = binary or shutil.which("tailscale") or (MAC_APP_CLI if Path(MAC_APP_CLI).exists() else None)
    if command is None:
        raise RemoteError("Tailscale isn't installed. Install it from https://tailscale.com/download and sign in.")
    try:
        done = run([command, "status", "--json"], capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError as exc:
        raise RemoteError(f"Couldn't run '{command}'. Install Tailscale from https://tailscale.com/download.") from exc
    except subprocess.TimeoutExpired as exc:
        raise RemoteError(f"Tailscale didn't answer within {timeout:g} s. Is the Tailscale app running?") from exc
    try:
        status = json.loads(done.stdout)
    except ValueError as exc:
        raise RemoteError(
            "Tailscale's status couldn't be read. Open the Tailscale app and check it's connected."
        ) from exc
    state = status.get("BackendState") if isinstance(status, dict) else None
    if state != "Running":
        hint = {"NeedsLogin": "sign in", "NeedsMachineAuth": "approve this Mac in the Tailscale admin console"}
        raise RemoteError(
            f"Tailscale isn't connected (it reports {state or 'nothing'}). Open the Tailscale app and "
            f"{hint.get(str(state), 'connect it')}, then run this again."
        )
    tailnet = status.get("CurrentTailnet") or {}
    if tailnet.get("MagicDNSEnabled") is False:
        raise RemoteError("MagicDNS is off, and Tailscale Serve needs it. Turn it on in the admin console's DNS page.")
    name = str((status.get("Self") or {}).get("DNSName") or "").rstrip(".")
    if not name:
        raise RemoteError("Tailscale didn't report a name for this Mac. Turn on MagicDNS in the admin console.")
    return name.lower()


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _normalize_code(code: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", code).upper()


def _device_name(name: str) -> str:
    clean = " ".join(name.split())
    if not _DEVICE_NAME.fullmatch(clean):
        raise RemoteError("A device name is 1 to 40 letters, digits, spaces, or . ' ( ) -, such as \"iPhone\".")
    return clean


def _check_free(name: str, devices: list[dict[str, Any]]) -> None:
    if any(str(entry["name"]).casefold() == name.casefold() for entry in devices):
        raise RemoteError(f"A device called '{name}' already exists. Pick another name, or remove it first.")


def _device(entry: dict[str, Any]) -> Device:
    return Device(str(entry["name"]), entry["kind"], str(entry["created"]), entry.get("last_seen"))


def _decode(value: str) -> str:
    try:
        return str(make_header(decode_header(value)))
    except (ValueError, LookupError, UnicodeDecodeError):
        return value
