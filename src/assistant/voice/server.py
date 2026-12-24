"""The voice server: the window, its API, and every security check in front of them.

Why (FR-A, FR-D1 to FR-D5, NFR-2.1, NFR-2.2): the window is how the owner talks to the assistant from the Mac, the
iPhone, and the PC. It must be easy to reach from the owner's devices and unusable from anywhere else, including other
websites open in the owner's own browser.

Guarantees:
- It listens only on 127.0.0.1 and refuses to start on any other address; other devices reach it only through
  Tailscale Serve.
- The Host header must be 127.0.0.1 or localhost with this server's port, or the configured tailnet name. Any other
  Host, as in a DNS-rebinding trick, is refused.
- A request counts as remote when its Host is the tailnet name or it carries proxy or Tailscale identity headers
  (``X-Forwarded-For``, ``Forwarded``, ``Tailscale-User-Login``, ...). Serve adds them; a local browser never sends
  them. Whether Serve keeps the original Host isn't documented, so the decision never rests on Host alone. A remote
  request needs a valid device key and, when ``remote.allowed_logins`` is set, an allowed login. Without a key, the
  window is replaced by the pairing page.
- API calls need the per-launch token from the page, compared in constant time. A browser's Origin, when sent, must be
  this server's own, and POSTs from a browser must send one. ``/api/ask`` also takes a device key as a bearer token,
  for Siri Shortcuts. ``/api/push`` is refused for remote requests.
- Every response carries ``X-Content-Type-Options: nosniff``, ``Cache-Control: no-store``,
  ``Referrer-Policy: no-referrer``, and a Content-Security-Policy based on ``default-src 'self'``. The window's code and
  styles are separate files, so no inline script or style is allowed at all; audio may also play from ``blob:`` URLs,
  and no page may be framed.
- Uploads over 25 MB are refused before they're read.
- Reports and the pairing page are rendered with all text escaped; links go only to https:// pages and /artifacts/
  reports.
- ``data/voice.json`` (the port and token, for ``assistant brief``) is chmod 600 and removed when the server stops.
- With a lifecycle (Q-LIFE), the owner's requests, the wake phrase, and the Wake button make Qwen awake; its own
  replies don't. ``/api/lifecycle`` shows the state and takes wake, doze, and sleep (with the token, and a device key
  from other devices); ``/api/lifecycle/need`` starts a model for another program on the Mac, never for a remote one.
- Requests are attributed in the action log to ``voice`` or ``device:NAME`` (FR-D5).
- A request whose ``Accept`` asks for ``text/event-stream`` gets its answer as it's ready (Q-CONV1): server-sent
  events ``heard``, ``say`` (a sentence of the brain's answer, to speak at once), ``reply`` (a whole reply), and
  ``done`` (the state, whether to listen again, and the turn's timings). Without it the answer is one JSON object,
  as before (Siri, Terminal, older windows). A new request from the same device cancels its turn still in flight,
  and a window that hangs up stops the turn, and the model, at the next piece (Q-CONV6).
- ``/api/stream`` is the Mac app's audio channel (Q-APP6, Q6b): a WebSocket on this Mac only, with the token; the
  core finds the turns, recognizes them, answers, and streams Qwen's voice back (``voice/stream.py``). While one is
  open, pushed events say so (``app``), and the Mac's own browser window shows them without saying them, since the
  app says them; other devices' windows still do.
- ``/api/app/...`` is the Mac app's API (Q7, ``voice/appapi.py``): this Mac only, with the token, and no Origin but
  the server's own.
- Announcements (Q-NOTE): events say whether to speak, for how long to listen after, and what an approval's Approve
  and Decline answer. A window reports what it did with one (``/api/heard``: said it, will say it when free, or Got
  it), which tells the announcer whether anyone heard. ``/api/approvals`` lists what waits for the owner and
  ``/api/decide`` answers one, apart from the conversation, so a link from a notification only opens the window: the
  decision is the owner's tap there, with the token (and a device key from other devices).

Security assumptions: the token is readable only by pages from this origin, and must travel in a custom header, so
another website can neither read nor send it. Programs running as the owner on the Mac are trusted as far as the local
window goes, as with any local app; remote use always needs a device key.
"""

from __future__ import annotations

import hmac
import html
import io
import json
import logging
import re
import secrets
import threading
import time
import wave
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qs, unquote, urlsplit

from ..core.actionlog import source
from ..core.announce import KINDS, Announcement, Announcer
from ..core.artifacts import ArtifactNotFound, Artifacts
from ..core.fsutil import PRIVATE, write_json
from ..core.lifecycle import Lifecycle, ResourceError
from ..core.plugin import Reply
from ..core.redact import scrub
from ..core.remote import (
    Device,
    Devices,
    RemoteError,
    device_cookie,
    key_from_authorization,
    key_from_cookie,
    login_allowed,
)
from . import wsproto
from .engines import Speaker, Transcriber, WakeDetector
from .speech import SpeechError
from .stream import AudioSession

log = logging.getLogger(__name__)

MAX_UPLOAD = 25 * 1024 * 1024
APP_UPLOAD_LIMIT = 12 * 1024 * 1024
NEED_SECONDS = 600.0
LISTENING = "I'm listening."
CSP = "default-src 'self'; media-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
REMOTE_HEADERS = (
    "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "forwarded",
    "tailscale-user-login", "tailscale-user-name", "tailscale-user-profile-pic",
)
_SESSION = re.compile(r"[A-Za-z0-9-]{1,64}")
_TARGET = re.compile(r"\d{1,9}|task \d{1,9}")
_REPORT_LINK = re.compile(r"/artifacts/[A-Za-z0-9_][A-Za-z0-9_.-]*\.md")
_INLINE = re.compile(
    r"!\[(?P<alt>[^\]]*)\]\((?P<src>/artifacts/[A-Za-z0-9_][A-Za-z0-9_.-]*\.png)\)|"
    r"\[(?P<label>[^\]]+)\]\((?P<url>[^)\s]+)\)|\*\*(?P<bold>.+?)\*\*|`(?P<code>[^`]+)`|(?P<bare>https://[^\s<>()]+)"
)
ICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512"><rect width="512" height="512" rx="112" '
    'fill="#16212B"/><circle cx="256" cy="256" r="150" fill="none" stroke="#86B6E6" stroke-width="28"/>'
    '<circle cx="256" cy="256" r="64" fill="#F07196"/></svg>'
)


class Conversation(Protocol):
    """The assistant as the server sees it: requests in, replies out, its state for the quick replies, and what waits
    for the owner's approval, with a way to answer it."""

    def handle(self, text: str, *, spoken: bool) -> list[Reply]: ...

    def status(self) -> Mapping[str, bool]: ...

    def pending(self) -> list[dict[str, str]]: ...

    def decide(self, target: str, yes: bool) -> Reply: ...

    def stream(self, text: str, *, spoken: bool, cancel: threading.Event | None = None) -> Iterator[Any]: ...


@dataclass(frozen=True)
class VoiceSettings:
    name: str = "Qwen"
    port: int = 8765
    speak_replies: bool = True
    speech_rate: float = 1.0
    voice_name: str = ""
    follow_up: bool = True
    follow_up_seconds: float = 8
    barge_in: bool = True
    hands_free: bool = False
    tailnet_host: str = ""
    allowed_logins: tuple[str, ...] = ()


@dataclass(frozen=True)
class PushedEvent:
    """``speak``: say it (quiet hours and Focus only show it); ``listen``: listen this long for an answer after saying
    it; ``kind`` and ``target``: an announcement's kind, and what an approval's Approve and Decline answer."""

    id: int
    at: str
    say: str
    show: str
    follow_up: bool
    where: str = ""
    kind: str = ""
    speak: bool = True
    target: str = ""
    listen: float = 0.0
    app: bool = False


class EventFeed:
    """Events for the window to pick up (finished tasks, notifications, the brief), the latest 200."""

    def __init__(self, keep: int = 200) -> None:
        self._lock = threading.Lock()
        self._events: deque[PushedEvent] = deque(maxlen=keep)
        self._last = 0

    def push(self, say: str, show: str = "", follow_up: bool = False, where: str = "", *, kind: str = "",
             speak: bool = True, target: str = "", listen: float = 0.0, app: bool = False) -> PushedEvent:
        with self._lock:
            self._last += 1
            event = PushedEvent(self._last, datetime.now().astimezone().isoformat(timespec="seconds"), say, show,
                                follow_up, where, kind, speak, target, listen, app)
            self._events.append(event)
            return event

    def after(self, event_id: int) -> list[PushedEvent]:
        with self._lock:
            return [event for event in self._events if event.id > event_id]

    @property
    def last_id(self) -> int:
        with self._lock:
            return self._last


class VoiceServer:
    def __init__(
        self,
        conversation: Conversation,
        *,
        settings: VoiceSettings,
        devices: Devices,
        artifacts: Artifacts,
        state_path: Path | None = None,
        transcriber: Transcriber | None = None,
        speaker: Speaker | None = None,
        wake: WakeDetector | None = None,
        lifecycle: Lifecycle | None = None,
        clock: Callable[[], float] = time.monotonic,
        host: str = "127.0.0.1",
    ) -> None:
        if host != "127.0.0.1":
            raise ValueError(
                "The voice server listens only on 127.0.0.1; other devices reach it through Tailscale Serve."
            )
        self.conversation = conversation
        self.settings = settings
        self.devices = devices
        self.artifacts = artifacts
        self.state_path = state_path
        self.transcriber = transcriber
        self.speaker = speaker
        self.wake = wake
        self.lifecycle = lifecycle
        self.announcer: Announcer | None = None
        self.app_api: Any = None
        self.request_stop: Callable[[], None] | None = None
        self._app_streams = 0
        self._inflight: dict[str, threading.Event] = {}
        self._lock = threading.Lock()
        self._clock = clock
        self._speaking_until = 0.0
        self._speech_lock = threading.Lock()
        self.token = secrets.token_urlsafe(32)
        self.events = EventFeed()
        self._static = {name: _resource(name)
                        for name in ("page.html", "page.css", "page.js", "wake-worklet.js", "icon.png")}
        self._httpd = _Server(("127.0.0.1", settings.port), self)
        self._thread: threading.Thread | None = None
        self._stopped = False

    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1])

    def start(self) -> None:
        if self.state_path is not None:
            write_json(self.state_path, {"port": self.port, "token": self.token}, mode=PRIVATE)
        self._thread = threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.1},
                                        name="voice server", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stop serving and remove voice.json. Safe to call more than once."""
        if self._stopped:
            return
        self._stopped = True
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(5)
        if self.state_path is not None:
            self.state_path.unlink(missing_ok=True)

    def push(self, say: str, show: str = "", follow_up: bool = False, where: str = "", *, kind: str = "",
             speak: bool = True, target: str = "", listen: float = 0.0) -> PushedEvent:
        """Tell the windows something (the announcer's way out, and "I'm listening."). ``where="mac"`` makes only the
        window on the Mac act on it (speak, then listen); the others just show it."""
        return self.events.push(say, show, follow_up, where, kind=kind, speak=speak, target=target, listen=listen,
                                app=self.app_connected)

    def app_stream(self, change: int) -> None:
        """The Mac app's audio stream opened (+1) or closed (-1)."""
        with self._lock:
            self._app_streams = max(0, self._app_streams + change)

    @property
    def app_connected(self) -> bool:
        """Whether the Mac app's audio stream is open, so the app says announcements on the Mac."""
        with self._lock:
            return self._app_streams > 0

    def spoke(self, seconds: float) -> None:
        """Qwen is saying a sentence this long, after any it's still saying (the window plays them in turn)."""
        with self._speech_lock:
            self._speaking_until = max(self._speaking_until, self._clock()) + max(seconds, 0.0)
        if self.lifecycle is not None:
            self.lifecycle.talk_for(max(seconds, 0.0))

    @property
    def speaking(self) -> bool:
        """Whether Qwen is speaking now; the wake listener ignores the phrase meanwhile (Q-WAKE2)."""
        with self._speech_lock:
            return self._clock() < self._speaking_until

    @property
    def speech_ready(self) -> bool:
        """Speech can be recognized: the model is loaded, or the lifecycle can load it on the first recording."""
        engine = self.transcriber
        if engine is None:
            return False
        if getattr(engine, "available", False):
            return True
        return self.lifecycle is not None and hasattr(engine, "unload") and not getattr(engine, "problem", "")

    def touch(self, device: Device | None) -> None:
        """The owner asked for something, so Qwen is awake (Q-LIFE2), and they've answered what was just announced
        (Q-NOTE3). Qwen's own replies never call this."""
        if self.lifecycle is not None:
            self.lifecycle.interaction(f"device:{device.name}" if device else "the Mac")
        if self.announcer is not None:
            self.announcer.owner_active()

    def warm_voice(self) -> None:
        """Start loading the voice again after a sleep; this sentence uses the device's own voice meanwhile."""
        if self.lifecycle is not None and self.speaker is not None and hasattr(self.speaker, "start"):
            self.speaker.start()

    def voice(self, text: str) -> bytes | None:
        """A sentence in the natural voice as WAV, counted as Qwen speaking; ``None`` when the voice isn't ready, so
        the device says it with its own (and the voice starts loading again)."""
        if not self.voice_ready:
            self.warm_voice()
            return None
        speaker = self.speaker
        assert speaker is not None
        try:
            audio = speaker.wav(text)
        except Exception:
            log.exception("Voicing a sentence failed")
            return None
        if not audio:
            return None
        self.spoke(wav_seconds(audio))
        return audio

    @staticmethod
    def seconds_of(audio: bytes) -> float:
        return wav_seconds(audio)

    @property
    def voice_ready(self) -> bool:
        return self.speaker is not None and bool(getattr(self.speaker, "available", False))

    @property
    def wake_ready(self) -> bool:
        return self.settings.hands_free and self.wake is not None

    def host_allowed(self, host: str) -> bool:
        local = {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}
        tailnet = self.settings.tailnet_host.lower()
        return host in local or (bool(tailnet) and host in (tailnet, f"{tailnet}:443"))

    def is_remote(self, host: str, headers: Message) -> bool:
        tailnet = self.settings.tailnet_host.lower()
        if tailnet and host in (tailnet, f"{tailnet}:443"):
            return True
        return any(headers.get(name) is not None for name in REMOTE_HEADERS)

    def expected_origin(self, host: str, remote: bool) -> str:
        return f"https://{self.settings.tailnet_host.lower()}" if remote else f"http://{host}"

    def state(self) -> dict[str, bool]:
        try:
            status = dict(self.conversation.status())
        except Exception:
            log.exception("Reading the conversation's state failed")
            status = {}
        return {
            "busy": bool(status.get("busy")), "confirming": bool(status.get("confirming")),
            "answering": bool(status.get("answering")), "speech": self.speech_ready, "tts": self.voice_ready,
            "wake": self.wake_ready, "speaking": self.speaking,
        }

    def converse_stream(self, text: str, *, spoken: bool, device: Device | None, recognized_ms: float | None = None,
                        cancel: threading.Event | None = None) -> Iterator[dict[str, Any]]:
        """One turn as events (see the module), ending with ``done``; never raises into the writer. ``cancel``
        stops it (the audio stream's own); a new turn from the same device stops it too."""
        self.touch(device)
        key = device.name if device else ""
        cancel = cancel or threading.Event()
        with self._lock:
            earlier = self._inflight.get(key)
            if earlier is not None:
                earlier.set()
            self._inflight[key] = cancel
        began, first, follow_up = self._clock(), None, False
        try:
            if recognized_ms is not None:
                yield {"type": "heard", "text": text}
            with source(f"device:{device.name}" if device else "voice"):
                pieces = self.conversation.stream(text, spoken=spoken, cancel=cancel)
                try:
                    for piece in pieces:
                        first = self._clock() - began if first is None else first
                        if isinstance(piece, Reply):
                            follow_up = piece.follow_up
                            if piece.say or piece.show:
                                yield {"type": "reply", "say": piece.say, "show": piece.show,
                                       "follow_up": piece.follow_up}
                        else:
                            follow_up = False
                            yield {"type": "say", "text": str(getattr(piece, "text", piece))}
                finally:
                    close = getattr(pieces, "close", None)
                    if callable(close):
                        close()
        except Exception:
            log.exception("The conversation failed on a request")
            yield {"type": "reply", "say": "Sorry, something went wrong on the Mac.",
                   "show": "The details are in the assistant's log.", "follow_up": False}
        finally:
            with self._lock:
                if self._inflight.get(key) is cancel:
                    del self._inflight[key]
        timing = {"first_ms": round((first or 0.0) * 1000), "total_ms": round((self._clock() - began) * 1000)}
        if recognized_ms is not None:
            timing["recognized_ms"] = round(recognized_ms)
        log.info("A turn: first words after %d ms, done after %d ms%s.", timing["first_ms"], timing["total_ms"],
                 f", heard in {timing['recognized_ms']} ms" if "recognized_ms" in timing else "")
        yield {"type": "done", "state": self.state(), "follow_up": follow_up, "timing": timing}

    def converse(self, text: str, *, spoken: bool, device: Device | None) -> dict[str, Any]:
        self.touch(device)
        try:
            with source(f"device:{device.name}" if device else "voice"):
                replies = list(self.conversation.handle(text, spoken=spoken))
        except Exception:
            log.exception("The conversation failed on a request")
            replies = [Reply("Sorry, something went wrong on the Mac.", "The details are in the assistant's log.")]
        return {
            "heard": text,
            "replies": [{"say": r.say, "show": r.show, "follow_up": r.follow_up} for r in replies],
            "state": self.state(),
        }

    def window_page(self) -> str:
        config = {
            "token": self.token, "name": self.settings.name, "speak": self.settings.speak_replies,
            "speech_rate": self.settings.speech_rate, "voice_name": self.settings.voice_name,
            "follow_up": self.settings.follow_up, "follow_up_seconds": self.settings.follow_up_seconds,
            "barge_in": self.settings.barge_in, "after": self.events.last_id, "state": self.state(),
            "lifecycle": self.lifecycle is not None,
        }
        page = self._static["page.html"].decode("utf-8")
        return page.replace("{{title}}", html.escape(self.settings.name)).replace("{{config}}", _script_json(config))

    def pairing_page(self, error: str = "") -> str:
        problem = f'<p class="error" role="alert">{html.escape(error)}</p>' if error else ""
        body = (
            "<h1>Pair this device</h1><p>On the Mac, run <code>assistant devices pair</code> and enter the code it "
            f"shows.</p>{problem}<form method=\"post\" action=\"/pair\"><label>Code <input name=\"code\" "
            "autocomplete=\"one-time-code\" autocapitalize=\"characters\" required maxlength=\"9\" "
            "placeholder=\"ABCD-EFGH\"></label><label>Name for this device "
            "<input name=\"name\" required maxlength=\"40\" "
            "placeholder=\"iPhone\"></label><button type=\"submit\">Pair</button></form>"
        )
        return _shell("Pair this device", body)

    def document_page(self, name: str, markdown: str) -> str:
        title = next((line[2:].strip() for line in markdown.splitlines() if line.startswith("# ")), name)
        return _shell(title, f'<p><a href="/">Back to {html.escape(self.settings.name)}</a></p>'
                             f"<article>{render_markdown(markdown)}</article>")

    def static(self, name: str) -> bytes:
        return self._static[name]

    def manifest(self) -> bytes:
        return json.dumps({
            "name": self.settings.name, "short_name": self.settings.name, "start_url": "/", "scope": "/",
            "display": "standalone", "background_color": "#16212B", "theme_color": "#16212B",
            "icons": [{"src": "/icon.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
                      {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}],
        }).encode("utf-8")


def wav_seconds(data: bytes) -> float:
    """How long a WAV plays; 0 when it can't be read."""
    try:
        with wave.open(io.BytesIO(data)) as clip:
            return clip.getnframes() / float(clip.getframerate() or 1)
    except (wave.Error, EOFError):
        return 0.0


def render_markdown(markdown: str) -> str:
    """The small Markdown subset reports use, as HTML with every piece of text escaped.

    Headings (#, ##, ###), "- " lists, paragraphs, code blocks, **bold**, `code`, and links. A link is kept only when
    it goes to an https:// page or an /artifacts/ report; anything else stays as plain, escaped text.
    """
    out: list[str] = []
    paragraph: list[str] = []
    in_list = in_code = False

    def close() -> None:
        nonlocal in_list
        if paragraph:
            out.append(f"<p>{'<br>'.join(paragraph)}</p>")
            paragraph.clear()
        if in_list:
            out.append("</ul>")
            in_list = False

    for line in markdown.splitlines():
        if line.startswith("```"):
            if in_code:
                out.append("</code></pre>")
            else:
                close()
                out.append("<pre><code>")
            in_code = not in_code
            continue
        if in_code:
            out.append(html.escape(line) + "\n")
            continue
        heading = re.match(r"(#{1,3})\s+(.*)", line)
        if heading:
            close()
            level = len(heading.group(1))
            out.append(f"<h{level}>{_inline(heading.group(2))}</h{level}>")
        elif line.startswith(("- ", "* ")):
            if paragraph:
                out.append(f"<p>{'<br>'.join(paragraph)}</p>")
                paragraph.clear()
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{_inline(line[2:])}</li>")
        elif not line.strip():
            close()
        else:
            if in_list:
                out.append("</ul>")
                in_list = False
            paragraph.append(_inline(line.strip()))
    if in_code:
        out.append("</code></pre>")
    close()
    return "".join(out)


def _inline(text: str) -> str:
    parts: list[str] = []
    position = 0
    for found in _INLINE.finditer(text):
        parts.append(html.escape(text[position : found.start()]))
        if found["src"] is not None:
            parts.append(f'<img src="{html.escape(found["src"])}" alt="{html.escape(found["alt"])}" loading="lazy">')
        elif found["label"] is not None:
            url = found["url"]
            parts.append(_link(found["label"], url) if _safe_url(url) else html.escape(found.group(0)))
        elif found["bold"] is not None:
            parts.append(f"<strong>{html.escape(found['bold'])}</strong>")
        elif found["code"] is not None:
            parts.append(f"<code>{html.escape(found['code'])}</code>")
        else:
            url = found["bare"]
            trailing = ""
            while url and url[-1] in ".,;:!?":
                url, trailing = url[:-1], url[-1] + trailing
            parts.append(_link(url, url) + html.escape(trailing))
        position = found.end()
    parts.append(html.escape(text[position:]))
    return "".join(parts)


def _safe_url(url: str) -> bool:
    return url.startswith("https://") or bool(_REPORT_LINK.fullmatch(url))


def _link(label: str, url: str) -> str:
    outside = ' rel="noopener noreferrer" target="_blank"' if url.startswith("https://") else ""
    return f'<a href="{html.escape(url)}"{outside}>{html.escape(label)}</a>'


def _shell(title: str, body: str) -> str:
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
        'content="width=device-width, initial-scale=1"><title>' + html.escape(title) + '</title><link rel="icon" '
        'href="/icon.svg" type="image/svg+xml"><link rel="stylesheet" href="/page.css"></head><body><main '
        'class="plain">' + body + "</main></body></html>"
    )


def _script_json(value: Any) -> str:
    """JSON that is safe inside a <script> element: no character can end the element early."""
    return json.dumps(value).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def _same(given: str, expected: str) -> bool:
    return hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))


def _resource(name: str) -> bytes:
    return resources.files(__package__).joinpath(name).read_bytes()


class _HttpError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], app: VoiceServer) -> None:
        self.app = app
        super().__init__(address, _Handler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        log.debug("A connection to the voice server ended with an error", exc_info=True)


class _Handler(BaseHTTPRequestHandler):
    server: _Server
    protocol_version = "HTTP/1.1"
    server_version = "assistant"
    sys_version = ""

    def log_message(self, format: str, *args: Any) -> None:
        log.debug("%s %s", self.command, urlsplit(self.path).path)

    def do_GET(self) -> None:
        self._dispatch()

    def do_POST(self) -> None:
        self._dispatch()

    @property
    def app(self) -> VoiceServer:
        return self.server.app

    def _dispatch(self) -> None:
        self.route = urlsplit(self.path).path
        try:
            self.host = (self.headers.get("Host") or "").strip().lower()
            if not self.app.host_allowed(self.host):
                raise _HttpError(403, "This address isn't allowed here.")
            self.remote = self.app.is_remote(self.host, self.headers)
            handler = _ROUTES.get((self.command, self.route))
            if handler is not None:
                handler(self)
            elif self.command == "GET" and self.route.startswith("/artifacts/"):
                self._artifact()
            elif self.command in ("GET", "POST") and self.route.startswith("/api/app/"):
                self._app_call()
            else:
                raise _HttpError(404, "There's nothing here.")
        except _HttpError as exc:
            self.close_connection = True
            self._error(exc.status, str(exc))
        except Exception:
            log.exception("The voice server failed on %s %s", self.command, self.route)
            self.close_connection = True
            self._error(500, "Something went wrong on the Mac; the details are in the assistant's log.")

    def _allowed_login(self) -> None:
        if not login_allowed(self.headers.get("Tailscale-User-Login"), self.app.settings.allowed_logins):
            raise _HttpError(403, "This Tailscale account isn't allowed to use the assistant.")

    def _paired_device(self) -> Device | None:
        """For a remote request, the device its cookie belongs to (after the allow-list); ``None`` when local."""
        if not self.remote:
            return None
        self._allowed_login()
        device = self.app.devices.check(key_from_cookie(self.headers.get("Cookie")))
        if device is None:
            raise _HttpError(401, "Pair this device first: open the assistant's address and enter a pairing code.")
        return device

    def _origin(self, *, required: bool) -> None:
        origin = self.headers.get("Origin")
        if not origin:
            if required:
                raise _HttpError(403, "Requests from a browser must say which page they come from.")
            return
        if origin.lower() != self.app.expected_origin(self.host, self.remote):
            raise _HttpError(403, "Requests from other sites aren't allowed.")

    def _api(self, *, post: bool) -> Device | None:
        self._origin(required=post)
        if not _same(self.headers.get("X-Assistant-Token") or "", self.app.token):
            raise _HttpError(401, "This page is out of date; reload it.")
        return self._paired_device()

    def _read(self, limit: int) -> bytes:
        raw = self.headers.get("Content-Length")
        if raw is None:
            raise _HttpError(411, "Send a Content-Length header.")
        try:
            length = int(raw)
        except ValueError:
            raise _HttpError(400, "The Content-Length header isn't a number.") from None
        if length < 0:
            raise _HttpError(400, "The Content-Length header can't be negative.")
        if length > limit:
            raise _HttpError(413, f"That's larger than the limit of {limit} bytes.")
        return self.rfile.read(length)

    def _json(self, limit: int = 65_536) -> dict[str, Any]:
        try:
            value = json.loads(self._read(limit) or b"{}")
        except ValueError:
            raise _HttpError(400, "That isn't valid JSON.") from None
        if not isinstance(value, dict):
            raise _HttpError(400, "Send a JSON object.")
        return value

    def _send(self, status: int, body: bytes, content_type: str, headers: Mapping[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, value: Any) -> None:
        self._send(status, json.dumps(value).encode("utf-8"), "application/json")

    def _streams(self) -> bool:
        return "text/event-stream" in (self.headers.get("Accept") or "")

    def _send_events(self, events: Iterator[dict[str, Any]]) -> None:
        """Server-sent events, each written as it comes; the connection closes after, so no length is needed. A
        window that hangs up (an interruption) ends the turn: the events are closed, which stops the model."""
        self.send_response(200)
        for name, value in (("Content-Type", "text/event-stream; charset=utf-8"), ("Cache-Control", "no-store"),
                            ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"),
                            ("Content-Security-Policy", CSP), ("Connection", "close")):
            self.send_header(name, value)
        self.end_headers()
        self.close_connection = True
        try:
            for event in events:
                self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
                self.wfile.flush()
        except OSError:
            log.info("The window hung up mid-answer, so the turn stopped.")
        finally:
            close = getattr(events, "close", None)
            if callable(close):
                close()

    def _send_page(self, status: int, page: str) -> None:
        self._send(status, page.encode("utf-8"), "text/html; charset=utf-8")

    def _error(self, status: int, message: str) -> None:
        if getattr(self, "route", "").startswith("/api/"):
            self._send_json(status, {"error": message})
        else:
            self._send_page(status, _shell(self.app.settings.name, f"<h1>{status}</h1><p>{html.escape(message)}</p>"))

    def _window(self) -> None:
        if self.remote:
            self._allowed_login()
            if self.app.devices.check(key_from_cookie(self.headers.get("Cookie"))) is None:
                self._send_page(200, self.app.pairing_page())
                return
        self._send_page(200, self.app.window_page())

    def _file(self, name: str, content_type: str, *, public: bool) -> None:
        if not public:
            self._paired_device()
        self._send(200, self.app.static(name), content_type)

    def _pair(self) -> None:
        if not self.remote:
            raise _HttpError(404, "Pairing is for other devices; this Mac doesn't need it.")
        self._allowed_login()
        self._origin(required=True)
        form = parse_qs(self._read(4096).decode("utf-8", "replace"))
        try:
            key = self.app.devices.redeem((form.get("code") or [""])[0], (form.get("name") or [""])[0])
        except RemoteError as exc:
            self._send_page(400, self.app.pairing_page(str(exc)))
            return
        self._send(303, b"", "text/plain; charset=utf-8", {"Location": "/", "Set-Cookie": device_cookie(key)})

    def _events(self) -> None:
        self._api(post=False)
        try:
            after = int((parse_qs(urlsplit(self.path).query).get("after") or ["0"])[0])
        except ValueError:
            after = 0
        events = self.app.events.after(after)
        lifecycle = self.app.lifecycle.state if self.app.lifecycle is not None else ""
        self._send_json(200, {"events": [asdict(event) for event in events], "last": self.app.events.last_id,
                              "lifecycle": lifecycle})

    def _state(self) -> None:
        self._api(post=False)
        self._send_json(200, self.app.state())

    def _say(self) -> None:
        device = self._api(post=True)
        text = str(self._json().get("text") or "").strip()[:2000]
        if not text:
            raise _HttpError(400, "There's nothing to say.")
        if self._streams():
            self._send_events(self.app.converse_stream(text, spoken=False, device=device))
            return
        self._send_json(200, self.app.converse(text, spoken=False, device=device))

    def _audio(self) -> None:
        device = self._api(post=True)
        if not self.app.speech_ready:
            raise _HttpError(
                503, "Speech recognition isn't set up on the Mac; type instead, or run `assistant doctor`."
            )
        self.app.touch(device)
        audio = self._read(MAX_UPLOAD)
        transcriber = self.app.transcriber
        assert transcriber is not None
        began = time.monotonic()
        try:
            kind = self.headers.get("Content-Type") or "application/octet-stream"
            heard = transcriber.transcribe(audio, kind).strip()
        except Exception as exc:
            log.exception("Transcribing a recording failed")
            detail = " ".join(str(exc).split())[:160]
            why = detail if isinstance(exc, SpeechError) else f"{type(exc).__name__}: {detail}"
            raise _HttpError(502, f"Speech recognition failed on that recording ({scrub(why)}); please try "
                                  "again.") from None
        recognized = (time.monotonic() - began) * 1000
        if not heard:
            self._send_json(200, {"heard": "", "replies": [{"say": "I didn't catch that.", "show": "",
                                                              "follow_up": False}], "state": self.app.state()})
            return
        if self._streams():
            self._send_events(self.app.converse_stream(heard, spoken=True, device=device, recognized_ms=recognized))
            return
        self._send_json(200, self.app.converse(heard, spoken=True, device=device))

    def _tts(self) -> None:
        self._api(post=True)
        text = str(self._json().get("text") or "").strip()[:600]
        audio = self.app.voice(text) if text else None
        if not audio:
            raise _HttpError(503, "The natural voice isn't available for that; the window will use the system voice.")
        self._send(200, audio, "audio/wav")

    def _wake(self) -> None:
        self._api(post=True)
        if not self.app.wake_ready:
            raise _HttpError(404, "Hands-free listening is off.")
        session = self.headers.get("X-Session") or ""
        if not _SESSION.fullmatch(session):
            raise _HttpError(400, "Send an X-Session header with the window's session ID.")
        pcm = self._read(1_048_576)
        detector = self.app.wake
        assert detector is not None
        score, woke = detector.feed(session, pcm)
        if woke and self.app.lifecycle is not None:
            self.app.lifecycle.wake("the wake phrase")
        self._send_json(200, {"score": round(float(score), 3), "wake": bool(woke)})

    def _ask(self) -> None:
        self._origin(required=False)
        key = key_from_authorization(self.headers.get("Authorization"))
        device = self.app.devices.check(key) if key else None
        if self.remote:
            self._allowed_login()
            if device is None:
                raise _HttpError(401, "Send a device key from `assistant devices add` as Authorization: Bearer <key>.")
        elif device is None and not _same(self.headers.get("X-Assistant-Token") or "", self.app.token):
            raise _HttpError(401, "Send a device key as a bearer token, or the local token.")
        text = str(self._json().get("text") or "").strip()[:2000]
        if not text:
            raise _HttpError(400, "There's nothing to ask.")
        replies = self.app.converse(text, spoken=False, device=device)["replies"]
        self._send_json(200, {
            "say": " ".join(reply["say"] for reply in replies if reply["say"]).strip(),
            "show": "\n\n".join(reply["show"] or reply["say"] for reply in replies).strip(),
        })

    def _push(self) -> None:
        """Another program on the Mac tells the owner something (``assistant brief``): an announcement like any."""
        if self.remote:
            raise _HttpError(403, "Pushing to the window works only on the Mac itself.")
        self._origin(required=False)
        if not _same(self.headers.get("X-Assistant-Token") or "", self.app.token):
            raise _HttpError(401, "The token doesn't match the running voice server.")
        body = self._json()
        say, show = str(body.get("say") or "")[:2000], str(body.get("show") or "")[:20_000]
        if self.app.announcer is not None:
            kind = str(body.get("kind") or "info")
            self.app.announcer.announce(Announcement(say, show, kind=kind if kind in KINDS else "info"))
            self._send_json(200, {"announced": True})
            return
        event = self.app.push(say, show, bool(body.get("follow_up")))
        self._send_json(200, {"id": event.id})

    def _audio_stream(self) -> None:
        """The Mac app's audio channel (Q-APP6; see ``voice/stream.py``): this Mac only, with the token."""
        if self.remote:
            raise _HttpError(403, "The audio stream is for the Mac app on this Mac.")
        self._origin(required=False)
        if not _same(self.headers.get("X-Assistant-Token") or "", self.app.token):
            raise _HttpError(401, "The token doesn't match the running voice server.")
        if not self.app.speech_ready or not callable(getattr(self.app.transcriber, "listen", None)):
            raise _HttpError(503, "Speech recognition isn't set up on the Mac; run `assistant doctor`.")
        try:
            socket = wsproto.upgrade(self)
        except wsproto.WebSocketError as exc:
            raise _HttpError(400, str(exc)) from None
        AudioSession(self.app, socket).run()

    def _app_call(self) -> None:
        """The Mac app's own API (``voice/appapi.py``): this Mac only, with the token."""
        from .appapi import AppApiError

        if self.remote:
            raise _HttpError(403, "This part of the API is for the Qwen app on the Mac.")
        self._origin(required=False)
        if not _same(self.headers.get("X-Assistant-Token") or "", self.app.token):
            raise _HttpError(401, "The token doesn't match the running voice server.")
        api = self.app.app_api
        if api is None:
            raise _HttpError(404, "The app's API isn't running in this voice server.")
        kind = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if self.command == "POST" and kind.startswith("audio/"):
            body: dict[str, Any] = {"audio": self._read(APP_UPLOAD_LIMIT), "type": kind}
        else:
            body = self._json() if self.command == "POST" else {}
        query = {key: values[0] for key, values in parse_qs(urlsplit(self.path).query).items()}
        try:
            value = api.call(self.command, self.route, body, query)
        except AppApiError as exc:
            raise _HttpError(exc.status, str(exc)) from None
        self._send_json(200, value)

    def _heard(self) -> None:
        """A window says what it did with an announcement: ``spoken`` (for ``seconds``), ``pending``, or ``ack``."""
        self._api(post=True)
        body = self._json()
        state = str(body.get("state") or "")
        if state not in ("pending", "spoken", "ack"):
            raise _HttpError(400, "Say spoken, pending, or ack.")
        try:
            event, seconds = int(body.get("id") or 0), float(body.get("seconds") or 0.0)
        except (TypeError, ValueError):
            raise _HttpError(400, "Send the event's id, and seconds as a number.") from None
        known = self.app.announcer.heard(event, state, seconds) if self.app.announcer is not None else False
        self._send_json(200, {"known": known})

    def _approvals(self) -> None:
        self._api(post=False)
        try:
            waiting = list(self.app.conversation.pending())
        except Exception:
            log.exception("Listing what waits for approval failed")
            waiting = []
        self._send_json(200, {"approvals": waiting})

    def _decide(self) -> None:
        """Approve or decline one waiting thing: the owner's tap in the window, never a link by itself."""
        device = self._api(post=True)
        body = self._json()
        target, answer = " ".join(str(body.get("target") or "").split()).lower(), str(body.get("answer") or "")
        if answer not in ("approve", "decline") or not _TARGET.fullmatch(target):
            raise _HttpError(400, "Send a target such as \"3\" or \"task 5\", and approve or decline.")
        try:
            with source(f"device:{device.name}" if device else "voice"):
                reply = self.app.conversation.decide(target, answer == "approve")
        except Exception:
            log.exception("Deciding %s failed", target)
            reply = Reply("Sorry, something went wrong on the Mac.", "The details are in the assistant's log.")
        self._send_json(200, {"replies": [{"say": reply.say, "show": reply.show, "follow_up": False}],
                              "state": self.app.state()})

    def _lifecycle(self) -> None:
        self._api(post=False)
        self._send_json(200, self._the_lifecycle().snapshot())

    def _lifecycle_act(self) -> None:
        """Wake, doze, or sleep: from the window or app (with an Origin), or from Terminal (token only)."""
        self._origin(required=False)
        if not _same(self.headers.get("X-Assistant-Token") or "", self.app.token):
            raise _HttpError(401, "The token doesn't match the running voice server.")
        device = self._paired_device()
        lifecycle = self._the_lifecycle()
        body = self._json()
        action = str(body.get("action") or "")
        who = f"device:{device.name}" if device else "the Mac"
        if action == "wake":
            lifecycle.wake(who)
            if body.get("listen"):
                self.app.push(LISTENING, follow_up=True, where="mac")
        elif action in ("doze", "sleep"):
            lifecycle.sleep(who, full=action == "sleep")
        else:
            raise _HttpError(400, "Say wake, doze, or sleep.")
        self._send_json(200, lifecycle.snapshot())

    def _lifecycle_need(self) -> None:
        """Another program on the Mac needs a model: start it, keep it for ten minutes, answer once it's ready."""
        if self.remote:
            raise _HttpError(403, "Only programs on the Mac itself can ask for a model.")
        self._origin(required=False)
        if not _same(self.headers.get("X-Assistant-Token") or "", self.app.token):
            raise _HttpError(401, "The token doesn't match the running voice server.")
        lifecycle = self._the_lifecycle()
        name = str(self._json().get("resource") or "local")
        if name not in ("local", "planner", "speech", "voice"):
            raise _HttpError(400, "Ask for local, planner, speech, or voice.")
        try:
            lifecycle.lease(name, NEED_SECONDS)
        except ResourceError as exc:
            raise _HttpError(503, str(exc)) from None
        self._send_json(200, {"ready": True})

    def _the_lifecycle(self) -> Lifecycle:
        if self.app.lifecycle is None:
            raise _HttpError(404, "The lifecycle is off (lifecycle.enabled: false in assistant.yaml).")
        return self.app.lifecycle

    def _artifact(self) -> None:
        self._paired_device()
        name = unquote(self.route[len("/artifacts/") :])
        if name.endswith(".png"):
            try:
                self._send(200, self.app.artifacts.image(name), "image/png")
            except ArtifactNotFound:
                raise _HttpError(404, "There's no picture by that name.") from None
            return
        try:
            markdown = self.app.artifacts.load(name)
        except ArtifactNotFound:
            raise _HttpError(404, "There's no report by that name.") from None
        self._send_page(200, self.app.document_page(name, markdown))


_ROUTES: dict[tuple[str, str], Callable[[_Handler], None]] = {
    ("GET", "/"): _Handler._window,
    ("GET", "/health"): lambda handler: handler._send_json(200, {"ok": True}),
    ("GET", "/manifest.webmanifest"): lambda handler: handler._send(200, handler.app.manifest(),
                                                                     "application/manifest+json"),
    ("GET", "/icon.svg"): lambda handler: handler._send(200, ICON_SVG.encode("utf-8"), "image/svg+xml"),
    ("GET", "/icon.png"): lambda handler: handler._file("icon.png", "image/png", public=True),
    ("GET", "/page.css"): lambda handler: handler._file("page.css", "text/css; charset=utf-8", public=True),
    ("GET", "/page.js"): lambda handler: handler._file("page.js", "text/javascript; charset=utf-8", public=False),
    ("GET", "/wake-worklet.js"): lambda handler: handler._file("wake-worklet.js", "text/javascript; charset=utf-8",
                                                                public=False),
    ("POST", "/pair"): _Handler._pair,
    ("GET", "/api/events"): _Handler._events,
    ("GET", "/api/state"): _Handler._state,
    ("POST", "/api/say"): _Handler._say,
    ("POST", "/api/audio"): _Handler._audio,
    ("POST", "/api/tts"): _Handler._tts,
    ("POST", "/api/wake"): _Handler._wake,
    ("POST", "/api/ask"): _Handler._ask,
    ("POST", "/api/push"): _Handler._push,
    ("POST", "/api/heard"): _Handler._heard,
    ("GET", "/api/stream"): _Handler._audio_stream,
    ("GET", "/api/approvals"): _Handler._approvals,
    ("POST", "/api/decide"): _Handler._decide,
    ("GET", "/api/lifecycle"): _Handler._lifecycle,
    ("POST", "/api/lifecycle"): _Handler._lifecycle_act,
    ("POST", "/api/lifecycle/need"): _Handler._lifecycle_need,
}
