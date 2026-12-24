"""Notifications: the Mac app's own, else macOS banners; and ntfy.sh on the owner's phone when a topic is set (FR-E5,
Q-NOTE3, Q7).

Interface (ntfy's publishing documentation, docs.ntfy.sh/publish, checked December 22, 2026): ``Title``,
``Priority``, and ``Click`` (the address a tap opens) are headers; ``Actions`` holds up to three buttons, separated by
semicolons, the short form of an opening button being ``view, <label>, <url>, clear=true``. A header that isn't
ASCII may be encoded as RFC 2047.

Guarantees:
- While the Mac app is connected (it asked for its news within the last few seconds, and said it may post
  notifications), a notification is handed to the app (``AppNotices``), which shows it natively, with Approve and
  Decline for an approval; no banner is posted then, so nothing shows twice. The app's buttons answer through the
  voice server's API, with its token, as a tap in the window does.
- Otherwise banners go through ``osascript`` with the title and message passed as arguments, never spliced into the
  script, so no text can break out of it. They have no buttons.
- ntfy messages are posted to ``https://ntfy.sh/<topic>`` with a 10 s timeout; anyone who knows the topic can read
  it, so the topic should be long and private.
- Buttons only ever open an address (``view``): ntfy's ``http`` buttons would carry a key through ntfy.sh, so none is
  sent, and a link can't do anything by itself.
- ``send`` never raises: it returns the problems it met, so a failing channel never stops the work that called it.

Security assumptions: callers pass text meant for the owner's eyes (replies, summaries), never secrets or codes.
"""

from __future__ import annotations

import base64
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from typing import Any
from urllib.parse import quote

from . import net

NTFY_URL = "https://ntfy.sh"
FRESH_SECONDS = 5.0
_SCRIPT = ["-e", "on run argv", "-e", "display notification (item 1 of argv) with title (item 2 of argv)", "-e",
           "end run"]


class AppNotices:
    """Notifications waiting for the Mac app to pick up (the latest 50), and whether it's there to pick them up.

    The app asks for its news about once a second (``seen``), saying whether macOS lets it post notifications; it
    counts as connected for ``fresh`` seconds after. Every method is safe from any thread."""

    def __init__(self, keep: int = 50, *, fresh: float = FRESH_SECONDS,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._lock = threading.Lock()
        self._kept: deque[dict[str, Any]] = deque(maxlen=keep)
        self._last = 0
        self._fresh, self._clock = fresh, clock
        self._seen: float | None = None
        self._can_post = False

    def seen(self, can_post: bool) -> None:
        with self._lock:
            self._seen, self._can_post = self._clock(), can_post

    def connected(self) -> bool:
        with self._lock:
            return self._can_post and self._seen is not None and self._clock() - self._seen < self._fresh

    def add(self, title: str, message: str, *, urgent: bool = False, kind: str = "", target: str = "") -> int:
        with self._lock:
            self._last += 1
            self._kept.append({"id": self._last, "title": title[:120], "message": message[:2000], "urgent": urgent,
                               "kind": kind, "target": target})
            return self._last

    def after(self, number: int) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in self._kept if item["id"] > number]

    @property
    def last_id(self) -> int:
        with self._lock:
            return self._last


class Notifier:
    def __init__(
        self,
        *,
        desktop: bool = True,
        ntfy_topic: str | None = None,
        ntfy_url: str = NTFY_URL,
        osascript: str = "osascript",
        run: Callable[..., Any] = subprocess.run,
        request: Callable[..., net.HttpResponse] = net.request,
        app: AppNotices | None = None,
    ) -> None:
        self.desktop = desktop
        self.ntfy_topic = ntfy_topic
        self.app = app
        self._ntfy_url = ntfy_url.rstrip("/")
        self._osascript = osascript
        self._run = run
        self._request = request

    def send(self, title: str, message: str, *, link: str = "", urgent: bool = False,
             actions: Sequence[tuple[str, str]] = (), kind: str = "", target: str = "") -> list[str]:
        """Post to the Mac app or a banner and, with a topic, a push; ``actions`` are (label, address) buttons for the
        push; ``kind`` and ``target`` let the app offer Approve and Decline for an approval."""
        problems = []
        if self.desktop and self.app is not None and self.app.connected():
            self.app.add(title, message, urgent=urgent, kind=kind, target=target)
        elif self.desktop:
            try:
                done = self._run([self._osascript, *_SCRIPT, message[:400], title[:80]], capture_output=True,
                                 text=True, timeout=10, check=False)
                if done.returncode != 0:
                    problems.append("macOS didn't show the notification; check System Settings > Notifications.")
            except (OSError, subprocess.TimeoutExpired):
                problems.append("macOS notifications aren't available here (osascript didn't run).")
        if self.ntfy_topic:
            headers = {"Title": _header(title[:80]), "Priority": "high" if urgent else "default"}
            if link:
                headers["Click"] = link
            buttons = [f"view, {_label(label)}, {url}, clear=true" for label, url in actions[:3]
                       if url.startswith("https://") and not any(mark in url for mark in ",; ")]
            if buttons:
                headers["Actions"] = "; ".join(buttons)
            try:
                response = self._request("POST", f"{self._ntfy_url}/{quote(self.ntfy_topic, safe='')}", timeout=10,
                                         body=message[:2000].encode("utf-8"), headers=headers)
                if response.status != 200:
                    problems.append(f"ntfy.sh answered {response.status}; check notify.ntfy_topic.")
            except net.NetError as exc:
                problems.append(f"ntfy.sh couldn't be reached: {exc}")
        return problems


def _header(value: str) -> str:
    """A header value ntfy reads whatever its characters: RFC 2047's base64 form when it isn't plain ASCII."""
    if value.isascii():
        return value
    return f"=?UTF-8?B?{base64.b64encode(value.encode('utf-8')).decode('ascii')}?="


def _label(label: str) -> str:
    """A button label that can't break the Actions header: no commas or semicolons, at most 40 characters."""
    return " ".join(label.replace(",", " ").replace(";", " ").split())[:40] or "Open"
