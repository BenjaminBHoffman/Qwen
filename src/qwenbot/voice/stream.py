"""The core's audio stream (Q-CONV1, Q-CONV6, Q-APP4, Q-APP6; decisions 170 to 176): the Mac app streams the
microphone to the core over a WebSocket on 127.0.0.1, and the core finds the owner's turns, recognizes them as they're
spoken, answers through the streaming brain, and streams Qwen's voice back, sentence by sentence.

The protocol (``GET /api/stream`` with the token as ``X-Assistant-Token``; on this Mac only):
- The app sends ``{"type": "hello", "rate": 48000, "format": "s16le" or "f32le", "channels": 1 or 2}`` first, then
  binary messages of audio in that format. Its hello may list ``"features"`` it handles (``"pause"``: holding and
  resuming what plays; ``"cue"``: listening sounds); the core sends only what the app said it can do. It sends
  ``{"type": "played", "id": n}`` when it has played sentence ``n``, ``{"type": "stop"}`` for its Stop button,
  and ``{"type": "text", "text": ...}`` for a typed request.
- The core sends ``{"type": "ready", "rate": 16000}``, then ``{"type": "state", "state": ...}`` as it changes
  (listening, hearing, thinking, speaking, or the lifecycle's dozing and asleep, when turns aren't taken).
- While the owner speaks it sends ``{"type": "heard", "text": ..., "final": false}``, and ``"final": true`` when the
  turn ends.
- For each sentence it sends ``{"type": "say", "id": n, "text": ..., "audio": true}`` and then one binary message:
  the sentence as WAV. With ``"audio": false`` the natural voice isn't ready, and the app says it with its own.
- It also sends ``{"type": "reply", "say": ..., "show": ...}`` for a whole reply's text, ``{"type": "stop"}`` (stop
  playing now), ``{"type": "pause"}`` and ``{"type": "resume"}`` (hold what plays, then carry on),
  ``{"type": "cue", "id": 0, "audio": true}`` and its WAV (a listening sound, never a caption), and
  ``{"type": "done", "timing": {...}}`` at the end of each turn.

Guarantees:
- The audio's rate, format, and channels are the app's to say, never assumed (a lesson from the owner's Mac, in
  docs/NEW_CHAT.md); it's converted here to 16 kHz mono 16-bit, smoothed before it's thinned so it doesn't alias much.
  Sending 16 kHz already (the app's converter does it best) skips the conversion.
- The room's noise is measured on the stream's first 300 ms (the quietest of it, so speech then can't deafen the
  detector; and capped) and followed while nobody speaks. A turn starts when speech has been heard over that noise
  for 60 ms, and keeps the half second before it, so the first syllable isn't lost. It ends after quiet that adapts
  (``voice.patience``, decision 40): with "normal", 700 ms after a short answer, rising with the length of what was
  said to 1.6 s, and the most whenever the words so far end mid-thought ("and", "so", "um"). Smart Turn is asked
  once a pause begins, later in a longer turn, and must be surer to end a long one. A turn is
  ``voice.longest_turn_seconds`` at most (two minutes). Times are the audio's own, so the detector doesn't depend on
  how fast messages arrive.
- While Qwen speaks, the owner talking over it holds it (decision 45): louder than usual (the app's echo cancellation
  takes most of Qwen's voice out, not all of it), for 120 ms, and Qwen's voice pauses at once. Their words then
  decide: Qwen's own voice heard back, a "mm-hm", or a voice that isn't the owner's, and it goes on where it
  paused; "stop" stops it; anything else said to it in the conversation is an interruption: the answer is
  cancelled and what they said is the next turn (Q-CONV6). Talk-over that runs on two seconds stops Qwen without
  waiting for the end. Every talk-over ends in a resume or a stop, never a voice left held. With
  ``voice.barge_in: words`` (or an app without pause), Qwen keeps talking and only the name or a stop counts, as
  before. While Qwen only thinks, nothing plays, so the usual bar applies.
- A turn that ended too soon is continued (decision 40): if the owner speaks again while Qwen is still thinking about
  their turn, before it has said anything, the answer is dropped at once and what they add joins the turn, which is
  answered whole; within a few seconds of its end, while Qwen has begun to answer, the same, once the words show it
  isn't Qwen's own voice. Nothing they said is lost, and a sound that turns out not to be words restarts the turn.
- Turns are taken only while Qwen is awake; otherwise the audio is dropped, and the app is told the state, so speech
  in the room never wakes Qwen (only the wake phrase or the Wake button does, Q-LIFE2).
- Nothing waits without limit: recognition runs on the engine's thread with a bounded backlog, a turn runs on its own
  thread, and the reader never blocks on the model.

Security assumptions: the channel is local and needs the token, which a web page can't put on a WebSocket; the audio
and the words never leave the Mac.
"""

from __future__ import annotations

import json
import logging
import math
import sys
import re
import queue
import threading
import time
from array import array
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .address import Addressing
from .pacing import CLAUSE_HOLD, Pacer, ends_sentence, pause_after, tidy
from .speechtext import for_speech
from .wsproto import BINARY, TEXT, WebSocket, WebSocketError

log = logging.getLogger(__name__)

RATE = 16_000
LONGEST_TURN = 120.0  # seconds (voice.longest_turn_seconds)
TURN_AUDIO_MOST = int(RATE * 2 * LONGEST_TURN)
FRAME_MS = 20
CONTINUE_SECONDS = 4.0  # after a turn ends, speech while Qwen has begun answering may still continue it
THINKING_CONTINUE_SECONDS = 20.0  # while Qwen thinks and has said nothing yet, speech continues the turn
FRAME_BYTES = RATE * FRAME_MS // 1000 * 2
SETTLE_MS = 160  # a pause this long starts recognizing the turn so far, ready if the turn ends there (decision 48)
ECHO_TAIL_SECONDS = 0.35  # without echo cancellation, how long Qwen's voice lingers in the room once it stops
LATE_SECONDS = 0.15  # a pause this much longer than planned, between two pieces of an answer, is logged
CUE_AFTER_MS = 3000  # a listening sound only once the owner has been talking this long (decision 50)
CUE_EVERY_SECONDS = 10.0  # and no more often than this
BARGE_COMMIT_MS = 2000  # talking over Qwen this long is an interruption: it stops without waiting for the end
SPEAKER_WAIT_SECONDS = 0.6  # after recognition, how long a turn waits to know whose voice it was (then: unknown)
PAUSE_MOST_SECONDS = 15.0  # a held voice the words never decided (a stream fault) carries on after this
CONTINUING = frozenset(("and", "but", "so", "or", "because", "um", "uh", "er", "like", "the", "a", "an", "to", "with",
                        "if", "then", "when", "that", "which"))


class Resampler:
    """The app's audio as 16 kHz mono 16-bit, whatever it sends, continuous from one message to the next: a running
    average over the samples that make up one output sample (so little aliases), then linear interpolation."""

    def __init__(self, rate: int, fmt: str = "s16le", channels: int = 1) -> None:
        if not 8_000 <= int(rate) <= 192_000:
            raise ValueError(f"A rate of {rate} Hz isn't one a microphone sends.")
        if fmt not in ("s16le", "f32le"):
            raise ValueError(f"The format must be s16le or f32le, not {fmt!r}.")
        if channels not in (1, 2):
            raise ValueError("Send one channel or two.")
        self.rate, self.format, self.channels = int(rate), fmt, channels
        self._step = self.rate / RATE
        self._width = max(1, round(self._step))
        self._size = (2 if fmt == "s16le" else 4) * channels
        self._partial = b""
        self._window: deque[float] = deque()
        self._sum = 0.0
        self._carry: list[float] = []
        self._position = 0.0

    def convert(self, data: bytes) -> bytes:
        data = self._partial + data
        usable = len(data) - len(data) % self._size
        self._partial = data[usable:]
        samples = array("h" if self.format == "s16le" else "f")
        samples.frombytes(data[:usable])
        if sys.byteorder == "big":
            samples.byteswap()
        scale = 1.0 if self.format == "s16le" else 32767.0
        values = [float(value) * scale for value in samples]
        if self.channels == 2:
            values = [(values[index] + values[index + 1]) / 2 for index in range(0, len(values) - 1, 2)]
        if self.rate == RATE:
            out = values
        else:
            smooth = []
            for value in values:
                self._window.append(value)
                self._sum += value
                if len(self._window) > self._width:
                    self._sum -= self._window.popleft()
                smooth.append(self._sum / len(self._window))
            source = self._carry + smooth
            out, position = [], self._position
            while position + 1 < len(source):
                whole = int(position)
                out.append(source[whole] + (source[whole + 1] - source[whole]) * (position - whole))
                position += self._step
            keep = int(position)
            self._carry, self._position = source[keep:], position - keep
        pcm = array("h", (max(-32768, min(32767, round(value))) for value in out))
        if sys.byteorder == "big":
            pcm.byteswap()
        return pcm.tobytes()


def level(frame: bytes) -> float:
    """How loud a frame of 16-bit audio is, from 0 to 1 (its root mean square)."""
    samples = array("h")
    samples.frombytes(frame[: len(frame) - len(frame) % 2])
    if sys.byteorder == "big":
        samples.byteswap()
    if not samples:
        return 0.0
    return math.sqrt(sum(sample * sample for sample in samples) / len(samples)) / 32768.0


# How soft a voice starts a turn (voice.sensitivity): the loudness it must reach over the room's noise, and at least.
SENSITIVITY = {"low": {"floor": 0.006, "factor": 3.0}, "normal": {"floor": 0.0035, "factor": 2.0},
               "high": {"floor": 0.0025, "factor": 1.6}}
# How long Qwen waits before deciding the owner has finished (voice.patience, decision 40): the quiet that ends a
# turn (``quiet_min`` after a short answer, rising ``per_ms`` for each millisecond said, to ``quiet_max``); when Smart
# Turn is first asked (``early_ms`` into a pause after a short answer, rising a tenth of what was said, to
# ``early_most``); how sure it must be to end a turn longer than LONG_TURN_MS (``sure``; 0.5 for a short one); and how
# long its "not finished" waits (``vetoed_ms``). "quick" is how it was before.
PATIENCE = {
    "quick": {"quiet_min": 550, "quiet_max": 1000, "per_ms": 0.1, "early_ms": 260, "early_most": 260, "sure": 0.5,
              "vetoed_ms": 2000},
    "normal": {"quiet_min": 700, "quiet_max": 1600, "per_ms": 0.15, "early_ms": 260, "early_most": 700, "sure": 0.75,
               "vetoed_ms": 3000},
    "patient": {"quiet_min": 900, "quiet_max": 2400, "per_ms": 0.2, "early_ms": 300, "early_most": 1000,
                "sure": 0.85, "vetoed_ms": 4000},
}
LONG_TURN_MS = 2500


class TurnDetector:
    """Finds the owner's turns in 20 ms frames (see the module): ``frame`` returns "start", "end", or ""."""

    def __init__(self, *, floor: float = 0.006, factor: float = 3.0, onset_ms: int = 60, barge_ms: int = 120,
                 barge_factor: float = 2.0, quiet_min: int = 700, quiet_max: int = 1600, per_ms: float = 0.15,
                 most_ms: int = int(LONGEST_TURN * 1000), calibrate_ms: int = 300, most_noise: float = 0.033,
                 smart: bool = False, early_ms: int = 260, early_most: int = 700, sure: float = 0.75,
                 vetoed_ms: int = 3000, min_speech_ms: int = 400) -> None:
        # Smart Turn (voice/turn.py): with ``smart``, a pause of ``early`` (``early_ms`` after a short answer, later
        # after a long one, up to ``early_most``) after at least ``min_speech_ms`` of speech returns "pause" once, so
        # the session can ask whether the turn is finished (``sure_needed``); ``veto`` (not finished) then waits up to
        # ``vetoed_ms`` of silence instead of the usual ``quiet_needed``.
        self.smart, self.early_ms, self.vetoed_ms, self.min_speech_ms = smart, early_ms, vetoed_ms, min_speech_ms
        self.early_most, self.sure = max(early_ms, early_most), sure
        self._asked = self._vetoed = False
        self.floor, self.factor, self.onset_ms, self.barge_ms = floor, factor, onset_ms, barge_ms
        self.barge_factor, self.quiet_min, self.quiet_max, self.per_ms = barge_factor, quiet_min, quiet_max, per_ms
        self.most_ms, self.most_noise = most_ms, most_noise
        self.noise = floor
        self._calibrating = calibrate_ms
        self._quietest = 1.0
        self.in_turn = False
        self._loud_run = 0
        self._turn_ms = 0
        self._last_loud = 0
        self._quiet_run = 0

    def threshold(self, guarded: bool = False) -> float:
        bar = max(self.floor, self.noise * self.factor)
        return bar * self.barge_factor if guarded else bar

    def frame(self, loudness: float, *, guarded: bool = False, words: str = "") -> str:
        """One frame's loudness; ``guarded`` while Qwen thinks or speaks; ``words``: the turn's words so far."""
        if self._calibrating > 0:
            self._calibrating -= FRAME_MS
            self._quietest = min(self._quietest, loudness)
            if self._calibrating <= 0:
                self.noise = min(self.most_noise, max(self.floor, self._quietest))
            return ""
        loud = loudness > self.threshold(guarded)
        if not self.in_turn:
            if loud:
                self._loud_run += FRAME_MS
            else:
                self._loud_run = 0
                self.noise = min(self.most_noise, max(self.floor / 2, 0.95 * self.noise + 0.05 * loudness))
            if self._loud_run >= (self.barge_ms if guarded else self.onset_ms):
                self.in_turn, self._turn_ms, self._last_loud, self._quiet_run = True, self._loud_run, self._loud_run, 0
                return "start"
            return ""
        self._turn_ms += FRAME_MS
        if loud:
            self._last_loud, self._quiet_run = self._turn_ms, 0
            self._asked = self._vetoed = False
        else:
            self._quiet_run += FRAME_MS
        needed = self.vetoed_ms if self._vetoed else self.quiet_needed(words)
        if self._quiet_run >= needed or self._turn_ms >= self.most_ms:
            self.finish()
            return "end"
        if (self.smart and not self._asked and self._quiet_run >= self.early()
                and self._last_loud >= self.min_speech_ms):
            self._asked = True
            return "pause"
        return ""

    @property
    def quiet_ms(self) -> int:
        """How long the turn has been quiet so far (0 while the owner speaks)."""
        return self._quiet_run if self.in_turn else 0

    @property
    def spoken_ms(self) -> int:
        """How far into the turn the owner last spoke."""
        return self._last_loud

    def early(self) -> float:
        """How far into a pause Smart Turn is asked: soon after a short answer, later in a long command."""
        return min(float(self.early_most), self.early_ms + self._last_loud * 0.1)

    def sure_needed(self) -> float:
        """How sure Smart Turn must be that the turn is finished: more so for a long one, which pauses mid-thought."""
        return self.sure if self._last_loud >= LONG_TURN_MS else 0.5

    def veto(self) -> None:
        """Smart Turn says the speaker isn't finished: wait longer before ending this turn."""
        self._vetoed = True

    def finish(self) -> None:
        self.in_turn, self._loud_run = False, 0
        self._asked = self._vetoed = False

    def quiet_needed(self, words: str = "") -> float:
        """The quiet that ends this turn: more after a longer one, and the most when the words end mid-thought."""
        said = words.strip()
        last = said.rstrip(",;:").split()[-1:] if said else []
        if last and not said.endswith((".", "?", "!")) and last[0].lower().strip(",") in CONTINUING:
            return float(self.quiet_max)
        return min(float(self.quiet_max), self.quiet_min + self._last_loud * self.per_ms)




class _Feed:
    """An answer's events, read ahead on their own thread, so the voice can see what has already arrived and say
    it together (decision 58). The events are read in order and handed out in order; a cancelled turn stops the
    reading at the next event and closes the brain's stream there, as the loop over it did before."""

    def __init__(self, events: Any, cancel: threading.Event) -> None:
        self._events, self._cancel = events, cancel
        self._queue: queue.Queue[Any] = queue.Queue()
        self._pending: deque[Any] = deque()
        self._thread = threading.Thread(target=self._read, name="audio-turn-feed", daemon=True)
        self._thread.start()

    def _read(self) -> None:
        try:
            for event in self._events:
                self._queue.put(event)
                if self._cancel.is_set():
                    break
        except Exception:
            log.exception("A turn on the audio stream failed")
        finally:
            try:
                self._events.close()
            except Exception:
                log.debug("Closing a turn's events failed", exc_info=True)
            self._queue.put(None)

    def next(self) -> Any:
        """The next event, waiting for it; None at the end (or once the turn is cancelled)."""
        if self._pending:
            return self._pending.popleft()
        while True:
            try:
                return self._queue.get(timeout=0.25)
            except queue.Empty:
                if self._cancel.is_set():
                    return None

    def gather(self, texts: list[str], *, wait: float = 0.0) -> None:
        """Sentences already here join ``texts``; with ``wait``, the next one is waited for that long. Any other
        event stops the gathering and waits its turn."""
        deadline = time.monotonic() + wait
        while not self._pending:
            remaining = deadline - time.monotonic()
            try:
                event = self._queue.get(timeout=remaining) if remaining > 0 else self._queue.get_nowait()
            except queue.Empty:
                return
            if event is not None and event.get("type") == "say":
                texts.append(str(event["text"]))
                if wait:
                    return
            else:
                self._pending.append(event)
                return

    def close(self) -> None:
        self._thread.join(timeout=2.0)


@dataclass
class _Asked:
    """The owner's last turn being answered, so that more of it, said a moment later, can join it (decision 40)."""

    text: str
    audio: bytes
    follow_up: bool
    typed: bool
    ended: float  # when their turn ended, on the session's clock
    spoke: bool = False  # Qwen has begun saying its answer
    held_until: float = 0.0  # "wait", "hold on" while it thought: what comes next, until then, still continues it
    session: bool = False  # a follow-up in the owner's open conversation (decision 54)


@dataclass
class _Saying:
    """An announcement being said on the stream: its event, its thread, and its last sentence's number and length."""

    event: Any
    thread: threading.Thread
    cancel: threading.Event
    last: int = 0
    seconds: float = 0.0


class AudioSession:
    """One connection of the audio stream: the reader takes turns; each turn's answer, and each announcement, runs on
    its own thread; a watcher tells the app when the lifecycle changes, and says announcements when the app is free."""

    preroll_frames = 25  # half a second before the voice starts, so the first syllable isn't lost
    shortest_ms = 300  # outside a conversation, a shorter sound (a knock, a click) isn't worth recognising
    partial_every_ms = 300
    watch_every = 0.2
    stale_seconds = 60.0

    def __init__(self, server: Any, socket: WebSocket, *, clock: Callable[[], float] = time.monotonic,
                 detector: TurnDetector | None = None) -> None:
        self.server, self.socket, self.clock = server, socket, clock
        level = str(self._voice("sensitivity", "normal"))
        patience = str(self._voice("patience", "normal"))
        self.longest = max(10.0, float(self._voice("longest_turn_seconds", LONGEST_TURN) or LONGEST_TURN))
        self.detector = detector or TurnDetector(smart=bool(getattr(server, "smart_turn_ready", False)),
                                                 most_ms=int(self.longest * 1000),
                                                 **SENSITIVITY.get(level, SENSITIVITY["normal"]),
                                                 **PATIENCE.get(patience, PATIENCE["normal"]))
        self._most_bytes = int(RATE * 2 * self.longest)
        self._asked: _Asked | None = None  # the owner's last turn, while it can still be continued
        self._continuing: _Asked | None = None  # the turn the speech being heard continues
        self._missed: tuple[float, str, list[str]] | None = None  # a call that wasn't heard as one (_learn)
        self._turn_pcm = bytearray()
        self.resampler: Resampler | None = None
        self._buffer = bytearray()
        self._preroll: deque[bytes] = deque(maxlen=self.preroll_frames)
        self._hearing: Any = None
        self._heard_ms = 0
        self._partial = ""
        self._turn: tuple[threading.Thread, threading.Event] | None = None
        self._lock = threading.RLock()
        self._send_lock = threading.Lock()
        self._sentence = 0
        self._played = 0
        self._playing_until = 0.0
        self._listen_until = 0.0  # the conversation is open until then: no name needed (decision 28)
        self._session_until = 0.0  # conversation mode: the owner's conversation stays open until then (decision 54)
        self._short = self._sessioned = False  # how the turn began: in the seconds anyone may go on; in a session
        self._was_live = False  # Live mode had the microphone and speakers (decision 55)
        self._owner_until = 0.0  # and for the owner's own voice, until then (decision 47)
        self._barge = self._conversation = self._shown = False
        self._recent: deque[str] = deque(maxlen=6)  # what Qwen said last, to know its own voice heard back
        self._pacer = Pacer()  # how fast this voice makes audio, learned as it speaks (decision 58)
        self._spoken_forms: deque[str] = deque(maxlen=6)  # the same, as the voice said it ("44" as "forty four")
        self._said: deque[tuple[int, str, threading.Event]] = deque(maxlen=64)  # each sentence sent, by turn
        self._plain = Addressing()
        self._state = ""
        self._closed = threading.Event()
        feed = getattr(server, "events", None)
        self._seen = feed.last_id if feed is not None else 0
        self._waiting: deque[tuple[float, Any]] = deque(maxlen=20)
        self._saying: _Saying | None = None
        self._features: frozenset[str] = frozenset()  # what the app said it handles, in its hello
        self._paused_at: float | None = None  # Qwen's voice is held while the owner talks over it (decision 45)
        self._committed = False  # this talk-over ran long enough to stop Qwen before it ended
        self._barge_reply = False  # this talk-over came while Qwen answered the owner (not an announcement)
        self._over_voice = False  # this talk-over began while Qwen's voice played (not while it only thought)
        self._settled = False  # the turn so far is being recognized at this pause (decision 48)
        self._cue_at, self._cue_until = -1e9, 0.0  # the last listening sound: when, and until when it plays

    # The reader --------------------------------------------------------------------------------------------------
    def run(self) -> None:
        """Serve the connection until the app closes it (or breaks the protocol)."""
        counted = False
        try:
            if not self._hello():
                return
            counted = self._count(+1)
            threading.Thread(target=self._watch, name="audio-watch", daemon=True).start()
            while (message := self.socket.receive()) is not None:
                kind, payload = message
                if kind == BINARY:
                    self._audio(payload)
                elif kind == TEXT:
                    self._control(payload)
        except WebSocketError as exc:
            log.info("The audio stream ended: %s", exc)
        finally:
            self._closed.set()
            if counted:
                self._count(-1)
            with self._lock:
                self._cancel_turn()
                if self._hearing is not None:
                    self._hearing.cancel()
                    self._hearing = None
            self.socket.close()

    def _count(self, change: int) -> bool:
        """Tell the server the app's stream opened (+1) or closed (-1), so events say the app speaks them."""
        counter = getattr(self.server, "app_stream", None)
        if not callable(counter):
            return False
        counter(change)
        return True

    def _hello(self) -> bool:
        message = self.socket.receive()
        try:
            hello = json.loads(message[1]) if message is not None and message[0] == TEXT else {}
            if hello.get("type") != "hello":
                raise ValueError("Send {\"type\": \"hello\", \"rate\": ..., \"format\": ...} first.")
            self.resampler = Resampler(int(hello.get("rate") or 0), str(hello.get("format") or "s16le"),
                                       int(hello.get("channels") or 1))
            features = hello.get("features")
            self._features = frozenset(str(item) for item in features) if isinstance(features, list) else frozenset()
            if "echo-open" in self._features:
                log.warning("The app has no echo cancellation: while Qwen speaks, nothing it hears starts a turn "
                            "(tap the orb to stop it).")
        except (ValueError, TypeError) as exc:
            self._send({"type": "error", "message": str(exc)})
            return False
        self._send({"type": "ready", "rate": RATE})
        self._set_state(self._idle_state())
        return True

    def _control(self, payload: bytes) -> None:
        try:
            message = json.loads(payload)
        except ValueError:
            return
        kind = message.get("type") if isinstance(message, dict) else None
        if kind == "played":
            number = _number(message.get("id"))
            if number <= 0:  # a listening sound (id 0): not one of Qwen's sentences
                return
            with self._lock:
                self._played = max(self._played, number)
                if number >= self._sentence:
                    self._playing_until = 0.0
        elif kind == "stop":
            with self._lock:
                self._interrupt()
        elif kind == "end":  # the orb tapped while the conversation is open: it ends (decision 54)
            with self._lock:
                self._end_conversation()
        elif kind == "ack":
            self._report(_number(message.get("id")), "ack")
        elif kind == "text" and str(message.get("text") or "").strip():
            with self._lock:
                self._start_turn(str(message["text"]).strip()[:2000], typed=True)

    def _audio(self, payload: bytes) -> None:
        assert self.resampler is not None
        self._buffer += self.resampler.convert(payload)
        while len(self._buffer) >= FRAME_BYTES:
            frame = bytes(self._buffer[:FRAME_BYTES])
            del self._buffer[:FRAME_BYTES]
            self._frame(frame)

    def _frame(self, frame: bytes) -> None:
        with self._lock:
            if getattr(self.server, "transcriber", None) is None:
                return
            if self._live():  # Live mode hears the owner through its own microphone (decision 55)
                self._enter_live()
                return
            audible = self._audible()  # the louder bar is for Qwen's own voice, heard back: only while it plays
            if self._hearing is None and "echo-open" in self._features \
                    and self.clock() < max(self._playing_until, self._cue_until) + ECHO_TAIL_SECONDS:
                # No echo cancellation (decision 62): Qwen's own voice is in the microphone while it plays, so
                # nothing heard then starts a turn. Found in the owner's logs: it heard itself and restarted its
                # answers, stayed quiet for its own words, and took them for talk-over.
                self._preroll.append(frame)
                self.detector.frame(0.0, guarded=True, words="")
                return
            cueing = self.clock() < self._cue_until  # a listening sound plays: its echo isn't the owner going on
            event = self.detector.frame(level(frame), guarded=audible or cueing, words=self._partial)
            if self._hearing is None:
                self._preroll.append(frame)
                if event == "start":  # talking over Qwen holds it at once; the words then decide (_decide)
                    self._begin_hearing(barge=self._busy_speaking() or self._thinking())
                    if self._hearing is not None and self._barge and audible:
                        self._pause()
                return
            self._hearing.add(frame)
            if len(self._turn_pcm) < self._most_bytes:
                self._turn_pcm += frame
            self._heard_ms += FRAME_MS
            if self._barge and self._paused_at is not None and not self._committed \
                    and self._heard_ms >= BARGE_COMMIT_MS:
                self._commit_barge()
                if self._hearing is None:  # not the owner's voice: Qwen went on, and this is dropped
                    return
            if self._heard_ms % self.partial_every_ms == 0:
                self._show_partial()
            if event == "":
                self._settle()
            if event == "pause":
                finished = self._turn_finished()
                if finished:
                    self.detector.finish()
                    self._end_hearing()
                elif finished is False:
                    self.detector.veto()
                    self._maybe_cue()
            elif event == "end":
                self._end_hearing()

    def _settle(self) -> None:
        """Eager recognition (decision 48): SETTLE_MS into a pause after some speech, the turn so far starts being
        recognized, so the words are ready the moment Smart Turn or the silence ends the turn; speaking again drops
        that, and the next pause starts it again. Recognizers that already stream (Parakeet on the GPU) need none."""
        if not self._voice("eager_recognition", False):  # a trial, off unless asked for (decision 52)
            return
        quiet = self.detector.quiet_ms
        if quiet == 0:
            if self._settled:
                self._settled = False
                unsettle = getattr(self._hearing, "unsettle", None)
                if callable(unsettle):
                    unsettle()
            return
        if not self._settled and quiet >= SETTLE_MS and self.detector.spoken_ms >= self.detector.min_speech_ms:
            settle = getattr(self._hearing, "settle", None)
            if callable(settle):
                self._settled = True
                settle()

    def _maybe_cue(self) -> None:
        """Now and then a soft \"uh-huh\" while the owner thinks aloud (decision 50): Smart Turn has just said they
        aren't finished, they've been talking a while, the turn is for Qwen (in the conversation, or its words
        showed the name), nothing of Qwen's plays, and the last one wasn't recent. Only for an app that plays
        them, with voice.listening_sounds on."""
        if not self._voice("listening_sounds", False) or "cue" not in self._features:
            return
        if self._barge or not (self._conversation or self._shown) or self._busy_speaking():
            return
        now = self.clock()
        if self.detector.spoken_ms < CUE_AFTER_MS or now - self._cue_at < CUE_EVERY_SECONDS:
            return
        make = getattr(self.server, "cue_audio", None)
        audio = make() if callable(make) else None
        if not audio:
            return
        self._cue_at, self._cue_until = now, now + float(self.server.seconds_of(audio))
        with self._send_lock:
            self._safe_send({"type": "cue", "id": 0, "audio": True})
            self._safe_send(audio)

    def _turn_finished(self) -> bool | None:
        """Smart Turn's view of the turn so far: True (answer now), False (wait longer), None (can't tell). A long
        turn must be surer (TurnDetector.sure_needed), since a long command pauses mid-thought."""
        try:
            chance = getattr(self.server, "turn_probability", None)
            if callable(chance):
                probability = chance(bytes(self._turn_pcm))
                return None if probability is None else probability >= self.detector.sure_needed()
            judge = getattr(self.server, "turn_finished", None)
            return judge(bytes(self._turn_pcm)) if judge is not None else None
        except Exception:
            log.exception("Smart Turn failed; this turn ends on silence")
            return None

    def _begin_hearing(self, *, barge: bool = False) -> None:
        try:
            self._hearing = self.server.transcriber.listen()
        except Exception:
            log.exception("Recognizing a turn couldn't start")
            self.detector.in_turn = False
            return
        self._heard_ms, self._partial, self._shown, self._settled = 0, "", False, False
        self._barge, self._conversation = barge, self._in_conversation()  # judged as the turn began
        self._short, self._sessioned = self._in_short_window(), self._session_open()
        self._over_voice = barge and self._busy_speaking()
        self._barge_reply, self._committed = self._over_voice and self._answering(), False
        self._continuing = self._continues()
        if self._continuing is not None:
            self._conversation = True  # the owner is finishing what they asked: their words show at once
            if not self._continuing.spoke:  # Qwen hasn't said a word yet: let them finish before it answers
                self._cancel_turn(superseded=True)
                self._send({"type": "stop"})
                self._barge = False
        self._turn_pcm = bytearray()
        for kept in self._preroll:
            self._hearing.add(kept)
            self._turn_pcm += kept
        self._preroll.clear()
        if self._conversation and not self._barge:
            self._set_state("hearing")

    def _show_partial(self) -> None:
        """The words so far, shown only once they're for Qwen: in an open conversation, or after its name."""
        partial = self._hearing.partial()
        if not partial or partial == self._partial:
            return
        self._partial = partial
        addressing = self._addressing()
        if self._conversation or addressing.named(partial) is not None or addressing.mentioned(partial):
            if not self._barge:
                self._set_state("hearing")
            self._shown = True
            self._send({"type": "heard", "text": partial, "final": False})

    def _end_hearing(self) -> None:
        """The owner's turn is over: decide what it was. However that goes, a voice held for it doesn't stay held:
        what stopped Qwen sent a stop, and anything else lets it go on where it paused (decision 45)."""
        try:
            self._turn_ended()
        finally:
            self._committed = False
            if self._paused_at is not None:
                self._resume()

    def _turn_ended(self) -> None:
        hearing, self._hearing = self._hearing, None
        audio, self._turn_pcm = bytes(self._turn_pcm), bytearray()
        barge, conversation = self._barge, self._conversation
        continuing, self._continuing = self._continuing, None
        if (continuing is None and not conversation and not barge and self._heard_ms < self.shortest_ms
                and not self._owner_window_open()):  # a quick "yes" minutes into a conversation isn't a knock
            hearing.cancel()
            self._dismiss()
            return
        began = self.clock()
        speaker = self._check_speaker(audio) if self._wants_speaker(barge, conversation) else (lambda: "unknown")
        try:
            text = hearing.finish()
        except Exception:
            log.exception("Recognizing a turn failed")
            text = ""
        if continuing is not None:
            self._continue(continuing, text, audio, barge=barge, recognized_ms=(self.clock() - began) * 1000,
                           speaker=speaker())
            return
        kind = self._decide(text, conversation=conversation or self._barge_reply, barge=barge, speaker=speaker())
        if barge:
            log.info("Talk-over while Qwen %s: %s.", "spoke" if self._over_voice else "thought", kind)
        if kind == "ignore":
            self._dismiss(text)
            return
        if kind == "resume":  # a "mm-hm" over Qwen: it goes on (_end_hearing resumes it)
            self._dismiss()
            return
        if kind in ("named", "wake"):
            self._learn(text)
        if kind in ("named", "wake", "stop", "end"):  # called by name, or answered in the conversation
            unrest = getattr(self.server, "unrest", None)
            if callable(unrest) and kind != "end":
                unrest()
        if kind in ("named", "wake", "stop", "end", "follow_up"):
            text = self._addressing().canonical(text, spellings=self._voice("name_sounds_like", ()))
        self._send({"type": "heard", "text": text, "final": True})
        if kind == "end":
            self._end_conversation()
            return
        if kind == "wake" and self._brain_warm():
            kind = "named"  # the brain greets back in its own words; a quick line only while it loads
        if kind == "stop":
            if barge:
                self._noted_interruption()
            self._interrupt()
            self._listen_until = max(self._listen_until, self.clock() + self._follow_up())
            self._set_state(self._idle_state())
            return
        if kind == "wake":
            listening = getattr(self.server, "listening", None)
            if callable(listening):
                listening()
            self._set_state(self._idle_state())
            return
        if barge:
            self._noted_interruption()
            self._interrupt()
        self._start_turn(text, recognized_ms=(self.clock() - began) * 1000, audio=audio,
                         follow_up=kind == "follow_up", session=kind == "follow_up" and self._sessioned)

    def _decide(self, text: str, *, conversation: bool, barge: bool, speaker: str = "unknown") -> str:
        """What a heard turn is: "named" (answer it), "follow_up" (in an open conversation, without the name: the
        brain answers unless it isn't for Qwen), "stop", "wake" (the name alone), or "ignore"."""
        text = text.strip()
        if not text:
            return "ignore"
        addressing = self._addressing()
        if barge and addressing.echo(text, self._echo_forms()):
            return "ignore"  # Qwen's own voice, heard back through the speakers
        if barge and self._over_voice and speaker != "owner" \
                and addressing.echo(text, self._echo_forms(), fragment=True):
            return "ignore"  # every word is in what it was just saying: its own voice, even "one sec" (decision 53)
        rest = addressing.named(text)
        if rest is not None:
            if addressing.is_end(rest):
                return "end"
            if addressing.is_stop(rest):
                return "stop"
            if addressing.is_wake(rest):
                return "stop" if barge else "wake"
            return "named"
        if (barge or conversation) and addressing.is_end(text):
            return "end"
        if (barge or conversation) and addressing.is_stop(text):
            return "stop"
        if barge:
            return self._talked_over(text, conversation=conversation, speaker=speaker)
        needs_name = bool(self._voice("needs_name", True))
        if needs_name and addressing.mentioned(text):  # the name as an aside: the brain may find it wasn't for Qwen
            return "follow_up"
        if conversation:
            if speaker == "other" and not self._short:  # someone else, in a session only the owner holds open
                return "ignore"
            return "follow_up" if needs_name else "named"
        if needs_name and speaker != "other" and self._owner_window_open():  # the owner going on, minutes later
            return "follow_up"
        lifecycle = getattr(self.server, "lifecycle", None)
        if not needs_name and lifecycle is not None and lifecycle.state == "awake":
            return "named"
        return "ignore"

    def _talked_over(self, text: str, *, conversation: bool, speaker: str = "unknown") -> str:
        """What the owner said over Qwen means (decision 45), once it isn't its own voice, its name, or a stop. A
        "mm-hm" lets it go on ("resume"), unless it was just asking something, when "yes" is an answer. A voice that
        isn't the owner's lets it go on too. In the conversation, anything else interrupts, as a follow-up the brain
        may find wasn't for it; outside one (an announcement playing), nothing changes. With voice.barge_in: words,
        only the name or a stop ever counts, as before."""
        if self._barge_policy() == "words" or not self._over_voice:  # while it only thinks, decision 40 decides
            return "ignore"
        if Addressing.is_backchannel(text) and not self._asking():
            return "resume"
        if speaker == "other" or not conversation:
            return "ignore"
        return "follow_up" if bool(self._voice("needs_name", True)) else "named"

    def _learn(self, text: str) -> None:
        """A call by name just after one that wasn't heard as a call, saying the same thing ("hey owen, what's the
        weather", then "hey qwen, what's the weather"): the word heard in the name's place is how recognition hears
        it, so it's learned (Core.learn_name), and the next time is heard the first time."""
        missed, self._missed = self._missed, None
        if missed is None or self.clock() - missed[0] > 20:
            return
        rest = self._addressing().named(text) or ""
        said, before = set(re.findall(r"[a-z0-9']+", rest.lower())), set(missed[2])
        if said or before:
            if not said or len(said & before) / len(said | before) < 0.5:
                return
        learn = getattr(self.server, "learn_name", None)
        if callable(learn):
            learn(missed[1])

    def _continues(self) -> _Asked | None:
        """The owner's turn that this speech goes on with, if any (decision 40): Qwen is still thinking about it and
        hasn't said a word, or the owner asked it to wait, or it began answering only a moment ago."""
        asked = self._asked
        if asked is None or asked.typed:
            return None
        now = self.clock()
        if asked.held_until > now:
            return asked
        since = now - asked.ended
        if self._thinking() and not asked.spoke and since <= THINKING_CONTINUE_SECONDS:
            return asked
        if self._busy_speaking() and since <= CONTINUE_SECONDS:
            return asked
        return None

    def _continue(self, asked: _Asked, text: str, audio: bytes, *, barge: bool, recognized_ms: float,
                  speaker: str = "unknown") -> None:
        """More of the owner's turn, heard after it ended: answered together with it (see the module)."""
        addressing = self._addressing()
        words = " ".join(text.split())
        if barge and (not words or addressing.echo(words, self._echo_forms())):
            self._dismiss(text)  # Qwen's own voice, or a sound: it carries on
            return
        if barge and self._over_voice and speaker != "owner" \
                and addressing.echo(words, self._echo_forms(), fragment=True):
            log.info("A fragment of Qwen's own voice, heard just after the turn; it carries on.")
            self._dismiss(text)  # found live (decisions 52, 53): this restarted or stopped the answer
            return
        if barge and self._barge_policy() != "words" and addressing.is_backchannel(words) and not self._asking():
            self._dismiss()  # "great" just as Qwen began answering: a listener's word, not more of the request
            return
        if not words:  # a cough or a click while it thought: the turn goes on as it was
            self._start_turn(asked.text, audio=asked.audio, follow_up=asked.follow_up, continues=asked.text)
            return
        kind = self._decide(words, conversation=True, barge=False)
        if kind == "end":  # "never mind": the whole of it is dropped
            self._send({"type": "heard", "text": words, "final": True})
            self._asked = None
            self._end_conversation()
            return
        if kind == "stop":
            if barge:  # "stop" while Qwen answers: it stops, as ever
                self._asked = None
                self._interrupt()
            else:  # "wait", "hold on" while it thought: what comes next still continues the turn
                asked.held_until = self.clock() + 15.0
                self._asked = asked
            self._listen_until = max(self._listen_until, self.clock() + max(15.0, self._follow_up()))
            self._set_state(self._idle_state())
            return
        rest = addressing.named(words)
        added = words if rest is None else rest
        merged = addressing.canonical(f"{asked.text} {added}".strip(), spellings=self._voice("name_sounds_like", ()))
        self._send({"type": "heard", "text": merged, "final": True})
        log.info("The owner went on after their turn ended; answering all of it.")
        if barge:
            self._interrupt(superseded=True)
        self._start_turn(merged, recognized_ms=recognized_ms, audio=asked.audio + audio, follow_up=asked.follow_up,
                         continues=asked.text, session=asked.session)

    def _noted_interruption(self) -> None:
        interrupted = getattr(self.server, "interrupted", None)
        if callable(interrupted):
            interrupted()

    def _end_conversation(self) -> None:
        """"Never mind": stop talking, forget a greeting not yet said, and wait for the name again."""
        self._interrupt()
        self._listen_until = self._owner_until = self._session_until = 0.0
        self._waiting = deque(item for item in self._waiting if item[1].kind != "listen")
        log.info("The owner ended the conversation.")
        over = getattr(self.server, "conversation_over", None)
        if callable(over):  # what was asked for this conversation alone ends with it (grow.py)
            over()
        self._set_state(self._idle_state())

    def _dismiss(self, text: str = "") -> None:
        """A turn that wasn't for Qwen: dropped, with any words already shown cleared. Only its first word is logged,
        to tune the name's spellings (voice.name_sounds_like) without keeping what was said."""
        if self._shown:
            self._send({"type": "heard", "text": "", "final": True})
        self._shown = False
        words = text.split()
        if words:
            log.info("Heard speech that wasn't for Qwen (it began %r); ignored.",
                     " ".join(word.strip(",.!?").lower()[:20] for word in words[:2]))
        candidate = self._addressing().candidate(text) if text else None
        if candidate is not None:  # kept a few seconds in memory only, never logged in full or stored
            self._missed = (self.clock(), candidate[0], candidate[1])
        if not self._busy():
            self._set_state(self._idle_state())

    # The turn ----------------------------------------------------------------------------------------------------
    def _start_turn(self, text: str, *, recognized_ms: float | None = None, typed: bool = False,
                    audio: bytes = b"", follow_up: bool = False, continues: str = "", session: bool = False) -> None:
        """Answer a turn. ``continues``: the turn it goes on with, which it replaces (decision 40)."""
        self._cancel_turn()
        cancel = threading.Event()
        asked = _Asked(text, audio, follow_up, typed, self.clock(), session=session)
        worker = threading.Thread(target=self._answer, args=(text, cancel, recognized_ms, typed, audio, follow_up),
                                  kwargs={"asked": asked, "continues": continues}, name="audio-turn", daemon=True)
        self._turn = (worker, cancel)
        self._asked = asked
        self._set_state("thinking")
        worker.start()

    def _answer(self, text: str, cancel: threading.Event, recognized_ms: float | None, typed: bool,
                audio: bytes = b"", follow_up: bool = False, *, asked: _Asked | None = None,
                continues: str = "") -> None:
        options: dict[str, Any] = {"spoken": not typed, "device": None, "recognized_ms": recognized_ms,
                                   "cancel": cancel}
        if audio:
            options["audio"] = audio
        if follow_up:
            options["follow_up"] = True
            if asked is not None and asked.session:
                options["session"] = True
        if continues:
            options["continues"] = continues
        events = self.server.converse_stream(text, **options)
        spoke = ended = False
        if bool(self._voice("steady_pace", False)):
            feed = _Feed(events, cancel)
            try:
                spoke, ended = self._paced(feed, cancel, asked)
            except Exception:
                log.exception("A turn on the audio stream failed")
            finally:
                feed.close()
            self._answered(cancel, spoke=spoke, ended=ended)
            return
        try:
            for event in events:
                if cancel.is_set():
                    break
                if event["type"] == "say":
                    spoke = self._speak(event["text"], cancel) is not None or spoke
                    if spoke and asked is not None:
                        asked.spoke = True  # its answer has begun: talking now is talking over it
                elif event["type"] == "reply":
                    self._send({"type": "reply", "say": event["say"], "show": event["show"]})
                    for sentence in _sentences(event["say"]):
                        spoke = self._speak(sentence, cancel) is not None or spoke
                    if spoke and asked is not None:
                        asked.spoke = True
                elif event["type"] == "silent":  # heard in the conversation, but not meant for Qwen
                    self._send({"type": "heard", "text": "", "final": True})
                elif event["type"] == "done":
                    ended = bool(event.get("ended"))
                    self._send({"type": "done", "timing": event["timing"], "follow_up": event["follow_up"]})
        except Exception:
            log.exception("A turn on the audio stream failed")
        finally:
            events.close()
        self._answered(cancel, spoke=spoke, ended=ended)

    def _paced(self, feed: _Feed, cancel: threading.Event, asked: _Asked | None) -> tuple[bool, bool]:
        """An answer's events in order, its words said at a steady pace (decision 58): what has already arrived is
        said together, as much as the voice can make before what plays ends; a first clause waits a moment for the
        rest of its sentence when the voice is slow. Returns whether anything was said, and whether the brain
        ended the conversation."""
        spoke = ended = False
        texts: list[str] = []
        while not cancel.is_set():
            if not texts:
                event = feed.next()
                if event is None:
                    break
                kind = event.get("type")
                if kind == "say":
                    texts.append(str(event["text"]))
                elif kind == "reply":
                    self._send({"type": "reply", "say": event["say"], "show": event["show"]})
                    texts.extend(_sentences(event["say"]))
                elif kind == "silent":  # heard in the conversation, but not meant for Qwen
                    self._send({"type": "heard", "text": "", "final": True})
                elif kind == "done":
                    ended = bool(event.get("ended"))
                    self._send({"type": "done", "timing": event["timing"], "follow_up": event["follow_up"]})
                continue
            feed.gather(texts)
            if len(texts) == 1 and not ends_sentence(texts[0]) and self._pacer.slow():
                feed.gather(texts, wait=CLAUSE_HOLD)
            count = self._pacer.take(texts, max(0.0, self._playing_until - self.clock()))
            chunk, texts = " ".join(texts[:count]), texts[count:]
            due = self._playing_until
            if self._speak(chunk, cancel) is not None:
                late = self.clock() - due
                if spoke and due > 0 and late > LATE_SECONDS:
                    log.info("Qwen's voice paused %.0f ms between sentences (the voice takes %.2f s a second).",
                             late * 1000, self._pacer.rtf)
                spoke = True
                if asked is not None:
                    asked.spoke = True  # its answer has begun: talking now is talking over it
        return spoke, ended

    def _answered(self, cancel: threading.Event, *, spoke: bool, ended: bool) -> None:
        """After an answer: the conversation closes if the brain ended it, and stays open a while if Qwen spoke."""
        with self._lock:
            if ended:  # the brain closed the conversation (end_conversation, take_a_break)
                self._listen_until = self._owner_until = self._session_until = 0.0
            elif spoke and not cancel.is_set():  # the conversation stays open a few seconds after Qwen speaks,
                asked_back = bool(self._recent) and self._recent[-1].rstrip().endswith("?")  # longer after a question
                linger = self._follow_up() * (2 if asked_back else 1)
                self._listen_until = max(self._listen_until, max(self._playing_until, self.clock()) + linger)
                owner = float(self._voice("conversation_seconds", 0.0) or 0.0)
                self._owner_until = max(self._owner_until, max(self._playing_until, self.clock()) + owner)
                self._open_session(max(self._playing_until, self.clock()))
            if not cancel.is_set() and self._hearing is None:
                self._set_state("speaking" if self._busy_speaking() else self._idle_state())

    def _speak(self, sentence: str, cancel: threading.Event) -> tuple[int, float] | None:
        """Voice one sentence and send it; returns its number and how long it plays, or ``None`` when cancelled (or
        when nothing in it is a word). With steady pace, its audio's silences are trimmed and a person's pause is
        added after it (decision 58)."""
        sentence = for_speech(sentence)  # only words: no tags, links, or markup (decision 57)
        if not any(character.isalnum() for character in sentence):
            return None
        began = time.monotonic()
        audio = self.server.voice(sentence)
        if cancel.is_set():
            return None
        if audio is not None and bool(self._voice("steady_pace", False)):
            self._pacer.record(sentence, float(self.server.seconds_of(audio)), time.monotonic() - began)
            audio = tidy(audio, pause_after(sentence))
        self._set_state("speaking")
        seconds = self.server.seconds_of(audio) if audio is not None else len(sentence.split()) / 2.5
        with self._lock:
            # Before it's sent: the app's "played" can come back at once, and must not be undone by this.
            self._playing_until = max(self._playing_until, self.clock()) + seconds
        self._recent.append(sentence)
        spoken_form = getattr(self.server, "pronounce", None)
        if callable(spoken_form):
            try:
                self._spoken_forms.append(str(spoken_form(sentence)))
            except Exception:
                log.debug("The spoken form of a sentence couldn't be made", exc_info=True)
        with self._send_lock:
            self._sentence += 1
            number = self._sentence
            self._said.append((number, sentence, cancel))
            self._safe_send({"type": "say", "id": number, "text": sentence, "audio": audio is not None})
            if audio is not None:
                self._safe_send(audio)
        return number, seconds

    def _interrupt(self, *, superseded: bool = False) -> None:
        """The owner talked over Qwen, or pressed Stop: the turn stops, and the app stops playing at once (which
        drops anything held, too). Unless a fuller turn replaces it, the brain is told what the owner heard of the
        answer before it stopped (decision 46)."""
        if not superseded and self._turn is not None:
            self._tell_heard(self._turn[1])
        self._cancel_turn(superseded=superseded)
        self._playing_until = 0.0
        self._paused_at = None
        self._send({"type": "stop"})

    def _tell_heard(self, cancel: threading.Event) -> None:
        """What the owner heard of the turn ``cancel`` belongs to, as it's cut off: the sentences the app reported
        played (read now, before the stop makes it report the rest), and the one it was partway through. Nothing
        when it had all been heard."""
        said = [(number, text) for number, text, owner in self._said if owner is cancel]
        unheard = [text for number, text in said if number > self._played]
        if not unheard:
            return
        heard = [text for number, text in said if number <= self._played]
        partly = unheard[0] if self._busy_speaking() else ""
        tell = getattr(self.server, "heard_only", None)
        if callable(tell):
            try:
                tell(cancel, heard, partly)
            except Exception:
                log.exception("Telling the brain what was heard of an answer failed")

    # Talking over Qwen (decision 45) ----------------------------------------------------------------------------
    def _barge_policy(self) -> str:
        """words (only the name or a stop), listen (decided on the words, Qwen talking on), or pause (held at once)."""
        policy = str(self._voice("barge_in", "words"))
        return policy if policy in ("words", "listen", "pause") else "words"

    def _echo_forms(self) -> list[str]:
        """What Qwen just said, as written and as its voice said it, to know its own voice heard back."""
        return [*self._recent, *self._spoken_forms]

    def _pause(self) -> None:
        """Hold Qwen's voice where it is, the moment the owner talks over it, as a person would stop mid-word to
        listen; only with an app that can, and with voice.barge_in: pause."""
        if self._paused_at is not None or self._barge_policy() != "pause" or "pause" not in self._features:
            return
        self._paused_at = self.clock()
        log.info("Holding Qwen's voice: something is being said over it.")
        self._send({"type": "pause"})

    def _resume(self) -> None:
        """Let a held voice go on. What was left of it plays later than planned by the time it was held."""
        if self._paused_at is None:
            return
        held = max(0.0, self.clock() - self._paused_at)
        self._paused_at = None
        if self._playing_until:
            self._playing_until += held
        self._send({"type": "resume"})

    def _commit_barge(self) -> None:
        """Two seconds of talking over Qwen is an interruption, not a remark: in the conversation Qwen stops now,
        rather than when they finish, and hears the rest as their turn. Over an announcement it just stays held
        until their words decide."""
        self._committed = True
        if not (self._barge_reply or self._in_conversation()):
            return
        if self._owner_enrolled() and self._check_speaker(bytes(self._turn_pcm))() == "other":
            self._hearing.cancel()  # the TV, someone else: Qwen goes on, and this is dropped
            self._hearing = None
            self.detector.finish()
            self._dismiss()
            self._resume()
            return
        self._noted_interruption()
        self._interrupt()
        self._barge, self._conversation = False, True
        self._set_state("hearing")

    def _release_stale_hold(self) -> None:
        """A voice held with no turn left to decide it (a fault somewhere) goes on rather than stay held."""
        if (self._paused_at is not None and self._hearing is None
                and self.clock() - self._paused_at > PAUSE_MOST_SECONDS):
            log.warning("Qwen's voice was held with nothing to decide it; it goes on.")
            self._resume()

    # Telling the owner's voice (decision 47) --------------------------------------------------------------------
    def _owner_enrolled(self) -> bool:
        return bool(getattr(self.server, "owner_enrolled", lambda: False)())

    def _owner_window_open(self) -> bool:
        """The owner's own voice may go on without the name: a voiceprint to tell it by, minutes since the
        conversation's last exchange, Qwen awake, and no break asked for."""
        if self.clock() >= self._owner_until or self._resting() or not self._owner_enrolled():
            return False
        lifecycle = getattr(self.server, "lifecycle", None)
        return lifecycle is None or str(lifecycle.state) == "awake"

    def _wants_speaker(self, barge: bool, conversation: bool) -> bool:
        """Whether this turn's voice matters: talk over Qwen's answer (the TV mustn't stop it), or a turn that
        only the owner's voice would let in (past the few seconds anyone may go on)."""
        if not self._owner_enrolled():
            return False
        if barge:
            return self._over_voice
        if conversation:
            return not self._short  # let in by the session alone: the TV mustn't be (decision 54)
        return self._owner_window_open()

    def _check_speaker(self, audio: bytes) -> Callable[[], str]:
        """Start telling whose voice ``audio`` is, beside recognition, so it costs no time; the result is a call
        that waits briefly for it (\"unknown\" if it can't say in time)."""
        found = ["unknown"]
        match = getattr(self.server, "speaker_match", None)
        if not callable(match) or not audio:
            return lambda: "unknown"

        def work() -> None:
            try:
                found[0] = str(match(audio))
            except Exception:
                log.exception("Telling whose voice a turn was failed")

        thread = threading.Thread(target=work, name="speaker-check", daemon=True)
        thread.start()

        def result() -> str:
            thread.join(SPEAKER_WAIT_SECONDS)
            return found[0]
        return result

    def _asking(self) -> bool:
        """Qwen's latest sentence asked something: a "yes" now answers it rather than urging it on."""
        return bool(self._recent) and self._recent[-1].rstrip().endswith("?")

    def _cancel_turn(self, *, superseded: bool = False) -> None:
        """Stop the answer being made. ``superseded``: a fuller version of the turn replaces it, so the brain keeps
        no memory of this one (brain.py)."""
        if self._turn is not None:
            if superseded:
                self._turn[1].superseded = True  # type: ignore[attr-defined]
            self._turn[1].set()
            self._turn = None

    # Announcements (Q-NOTE1 to Q-NOTE3) --------------------------------------------------------------------------
    def _watch(self) -> None:
        """Every ``watch_every`` seconds: take new events, finish and start announcements, and tell the app when the
        lifecycle wakes, dozes, sleeps, or works (the app may not be sending audio then, so no frame would)."""
        while not self._closed.wait(self.watch_every):
            try:
                reports = self._take_events()
                with self._lock:
                    if self._live():
                        self._enter_live()
                    elif self._was_live:  # Live mode handed the microphone back
                        self._was_live = False
                        self._set_state(self._idle_state())
                    self._release_stale_hold()
                    reports += self._finish_saying()
                    self._say_next()
                    if self._hearing is None and not self._busy():
                        self._set_state(self._idle_state())  # e.g. "listening" to "idle" as a conversation ends
                for report in reports:
                    self._report(*report)
            except Exception:
                log.exception("The audio stream's watch failed; it carries on.")

    def _take_events(self) -> list[tuple[int, str, float]]:
        """New events for the Mac: to say (queued, reported pending when they must wait) or just to show."""
        feed = getattr(self.server, "events", None)
        reports: list[tuple[int, str, float]] = []
        if feed is None:
            return reports
        for event in feed.after(self._seen):
            self._seen = max(self._seen, event.id)
            if event.where not in ("", "mac"):
                continue
            if event.speak and event.say.strip():
                with self._lock:
                    waits = self._hearing is not None or self._busy() or bool(self._waiting)
                    self._waiting.append((self.clock(), event))
                if waits and event.kind:
                    reports.append((event.id, "pending", 0.0))
            else:
                self._send(_shown(event, spoken=False))
        return reports

    def _say_next(self) -> None:
        """Start saying the next announcement, once nobody is talking and nothing else is being said."""
        if (not self._waiting or self._saying is not None or self._hearing is not None or self._busy()
                or self.detector.in_turn or self._resting() or self._live()):
            return
        received, event = self._waiting.popleft()
        if self.clock() - received > self.stale_seconds:
            self._send(_shown(event, spoken=False))
            return
        cancel = threading.Event()
        worker = threading.Thread(target=self._announce, args=(event, cancel), name="audio-announce", daemon=True)
        self._saying = _Saying(event, worker, cancel)
        self._turn = (worker, cancel)
        worker.start()

    def _announce(self, event: Any, cancel: threading.Event) -> None:
        self._send(_shown(event, spoken=True))
        for sentence in _sentences(event.say):
            if cancel.is_set():
                return
            spoken = self._speak(sentence, cancel)
            with self._lock:
                saying = self._saying
                if spoken is not None and saying is not None and saying.event is event:
                    saying.last, saying.seconds = spoken[0], saying.seconds + spoken[1]

    def _finish_saying(self) -> list[tuple[int, str, float]]:
        """Once an announcement has played (or was talked over), report it said; then listen for the answer, even
        while Qwen dozes, for as long as the event asks (Q-NOTE3). The app is told to listen as soon as nothing
        plays, so a microphone it had turned off while Qwen dozed is on for the answer."""
        saying = self._saying
        if saying is None or (saying.thread.is_alive() and not saying.cancel.is_set()):
            return []
        if not saying.cancel.is_set() and saying.last > self._played and self._busy_speaking():
            return []
        self._saying = None
        reports = [(saying.event.id, "spoken", saying.seconds)] if saying.event.kind else []
        if saying.cancel.is_set():
            return reports
        listen = self._follow_up() if saying.event.follow_up else float(saying.event.listen or 0.0)
        if listen > 0:
            self._listen_until = max(self._listen_until, self.clock() + listen)
        if saying.event.kind == "listen":  # "I'm listening": the owner asked to talk (decision 54)
            self._open_session(self.clock())
        return reports

    def _report(self, event_id: int, state: str, seconds: float = 0.0) -> None:
        """Tell the announcer what the app did with an announcement, as a window does through /api/heard."""
        announcer = getattr(self.server, "announcer", None)
        if announcer is None or not event_id:
            return
        try:
            announcer.heard(event_id, state, seconds)
        except Exception:
            log.exception("Telling the announcer about an announcement failed.")

    # State -------------------------------------------------------------------------------------------------------
    def _busy(self) -> bool:
        return (self._turn is not None and self._turn[0].is_alive()) or self._busy_speaking()

    def _busy_speaking(self) -> bool:
        """Qwen is in the middle of saying something: playing it, or holding it while the owner talks over it."""
        return self._paused_at is not None or self.clock() < self._playing_until

    def _audible(self) -> bool:
        """Qwen's voice is coming out of the speakers right now (not held)."""
        return self._paused_at is None and self.clock() < self._playing_until

    def _answering(self) -> bool:
        """An answer to the owner is being made or played, as opposed to an announcement or nothing."""
        if self._turn is None:
            return False
        if self._saying is not None and self._saying.thread is self._turn[0]:
            return False
        return self._turn[0].is_alive() or self._busy_speaking()

    def _thinking(self) -> bool:
        """An answer is being made and nothing of it plays yet."""
        return self._turn is not None and self._turn[0].is_alive() and not self._busy_speaking()

    def _in_conversation(self) -> bool:
        """A conversation is open (Qwen spoke a moment ago, asked something, was just woken, or the owner's session
        is open): no name needed."""
        return self._in_short_window() or self._session_open()

    def _in_short_window(self) -> bool:
        """The few seconds after Qwen speaks, when anyone may go on without the name (decision 28)."""
        return self.clock() < self._listen_until and not self._resting()

    def _session_open(self) -> bool:
        """Conversation mode (decision 54): once the owner has called Qwen (by name, the wake phrase, or a tap on
        the orb), everything said is for it, like a call, until they end it or nothing is said to it for
        voice.session_quiet_seconds. Not during a break, nor while Qwen dozes."""
        if self.clock() >= self._session_until or self._resting():
            return False
        lifecycle = getattr(self.server, "lifecycle", None)
        return lifecycle is None or str(lifecycle.state) == "awake"

    def _open_session(self, start: float) -> None:
        if bool(self._voice("conversation_mode", False)):
            quiet = float(self._voice("session_quiet_seconds", 90.0))
            self._session_until = max(self._session_until, start + quiet)

    def _live(self) -> bool:
        """Live mode has the microphone and speakers (decision 55)."""
        try:
            return bool(getattr(self.server, "live_active", lambda: False)())
        except Exception:
            return False

    def _enter_live(self) -> None:
        """Live mode took over: what Qwen was hearing or saying here stops, once, and the orb shows live."""
        if self._was_live:
            return
        self._was_live = True
        if self._hearing is not None:
            self._hearing.cancel()
            self._hearing = None
        self.detector.in_turn = False
        self._interrupt()
        self._listen_until = self._owner_until = self._session_until = 0.0
        self._set_state("live")

    def _resting(self) -> bool:
        """A break the owner asked for ("take five"): only the name counts, and announcements wait."""
        return bool(getattr(self.server, "resting", lambda: False)())

    def _brain_warm(self) -> bool:
        return bool(getattr(self.server, "brain_warm", lambda: True)())

    def _idle_state(self) -> str:
        if self._live():
            return "live"
        if self._in_conversation() or self._owner_window_open():
            return "listening"
        lifecycle = getattr(self.server, "lifecycle", None)
        state = str(lifecycle.state) if lifecycle is not None else "awake"
        return "idle" if state == "awake" else state

    def _addressing(self) -> Addressing:
        return getattr(self.server, "addressing", None) or self._plain

    def _voice(self, name: str, default: Any) -> Any:
        return getattr(getattr(getattr(self.server, "settings", None), "voice", None), name, default)

    def _follow_up(self) -> float:
        return float(self._voice("follow_up_seconds", 8.0))

    def _set_state(self, state: str) -> None:
        with self._lock:
            if state == self._state:
                return
            self._state = state
            self._send({"type": "state", "state": state})

    def _send(self, message: dict[str, Any]) -> None:
        with self._send_lock:
            self._safe_send(message)

    def _safe_send(self, message: dict[str, Any] | bytes) -> None:
        try:
            if isinstance(message, bytes):
                self.socket.send_bytes(message)
            else:
                self.socket.send_json(message)
        except (WebSocketError, OSError):
            log.info("The app went away mid-message.")


def _shown(event: Any, *, spoken: bool) -> dict[str, Any]:
    """An event as the app shows it: an announcement it's about to hear, or one only to show (quiet hours, Focus)."""
    return {"type": "event", "id": event.id, "say": event.say, "show": event.show, "kind": event.kind,
            "target": event.target, "spoken": spoken}


def _number(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _sentences(text: str) -> list[str]:
    from .converse import Sentences

    cut = Sentences()
    return [*cut.feed(text), *cut.flush()]
