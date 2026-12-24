"""Talking to Qwen from Terminal over the audio stream (Q6b): what the Mac app (Q7) will do, for trying the stream on
the Mac before the app exists (``assistant talk``).

Guarantees:
- The microphone is captured at 16 kHz mono 16-bit by PortAudio (sounddevice, as the wake listener does), and the
  stream is told exactly that.
- Qwen's sentences play one after another with ``afplay`` (macOS), and the core is told as each one ends. A sentence
  without the natural voice is said by macOS's ``say``. When the core says stop (the owner talked over Qwen), the
  sentence playing stops at once and the rest are dropped.
- Terminal has no echo cancellation (the app has Apple's), so over speakers Qwen may hear itself: use headphones.
- Nothing is kept: each sentence's file is removed once it's played.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..core.fsutil import read_json
from . import wsproto
from .wsproto import TEXT

HEADPHONES = "Talking to Qwen. Use headphones: Terminal can't keep Qwen's voice out of the microphone. Ctrl-C ends it."


class Player:
    """Plays sentences in order on its own thread, telling the core as each one ends; ``stop`` ends them all."""

    def __init__(self, played: Callable[[int], None], *,
                 play: Callable[[str], Any] = lambda path: subprocess.Popen(["afplay", path]),
                 speak: Callable[[str], Any] = lambda text: subprocess.Popen(["say", text])) -> None:
        self._played, self._play, self._speak = played, play, speak
        self._queue: deque[tuple[int, bytes | None, str]] = deque()
        self._ready = threading.Condition()
        self._current: Any = None
        self._closed = False
        threading.Thread(target=self._run, name="player", daemon=True).start()

    def add(self, sentence: int, audio: bytes | None, text: str) -> None:
        with self._ready:
            self._queue.append((sentence, audio, text))
            self._ready.notify()

    def stop(self) -> None:
        with self._ready:
            self._queue.clear()
            current = self._current
        if current is not None:
            current.terminate()

    def close(self) -> None:
        with self._ready:
            self._closed = True
            self._ready.notify()
        self.stop()

    def _run(self) -> None:
        while True:
            with self._ready:
                while not self._queue and not self._closed:
                    self._ready.wait()
                if self._closed:
                    return
                sentence, audio, text = self._queue.popleft()
            path = ""
            if audio is not None:
                handle, path = tempfile.mkstemp(suffix=".wav")
                with os.fdopen(handle, "wb") as file:
                    file.write(audio)
            try:
                process = self._play(path) if path else self._speak(text)
                with self._ready:
                    self._current = process
                process.wait()
            finally:
                with self._ready:
                    self._current = None
                if path:
                    os.unlink(path)
            self._played(sentence)


def talk(voice_state: Path, out: Callable[[str], None], *, microphone: Any = None,
         connect: Callable[..., wsproto.WebSocket] = wsproto.connect, player: Any = None,
         stop: threading.Event | None = None) -> int:
    """Talk until Ctrl-C (or ``stop``): the microphone to the core, and Qwen's voice back."""
    state = read_json(voice_state, None)
    if not state:
        out("The voice server isn't running. Start it (`assistant voice --serve`, or its LaunchAgent), then try again.")
        return 1
    try:
        socket = connect(f"ws://127.0.0.1:{int(state['port'])}/api/stream",
                         headers={"X-Assistant-Token": str(state["token"])})
    except (wsproto.WebSocketError, OSError, KeyError, ValueError) as exc:
        out(f"Couldn't open the audio stream: {exc}")
        return 1
    stopping = stop or threading.Event()
    playing = player or Player(lambda sentence: socket.send_json({"type": "played", "id": sentence}))
    socket.send_json({"type": "hello", "rate": 16_000, "format": "s16le", "channels": 1})
    out(HEADPHONES)
    threading.Thread(target=_listen, args=(socket, playing, out, stopping), name="talk-reader", daemon=True).start()
    if microphone is None:
        from .listener import Microphone

        microphone = Microphone()
    try:
        for frame in microphone.frames(stopping):
            if stopping.is_set():
                break
            socket.send_bytes(frame.tobytes())
    except KeyboardInterrupt:
        pass
    finally:
        stopping.set()
        playing.close()
        socket.close()
    return 0


def _listen(socket: wsproto.WebSocket, player: Any, out: Callable[[str], None], stopping: threading.Event) -> None:
    saying: dict[str, Any] | None = None
    try:
        while (message := socket.receive()) is not None:
            kind, payload = message
            if kind != TEXT:
                if saying is not None:
                    player.add(saying["id"], payload, saying["text"])
                    saying = None
                continue
            event = json.loads(payload)
            if event.get("type") == "heard" and event.get("final") and event.get("text"):
                out(f"You: {event['text']}")
            elif event.get("type") == "say":
                out(f"Qwen: {event['text']}")
                if event.get("audio"):
                    saying = event
                else:
                    player.add(event["id"], None, event["text"])
            elif event.get("type") == "event" and not event.get("spoken") and event.get("say"):
                out(f"Qwen (on screen only): {event['say']}")
            elif event.get("type") == "stop":
                player.stop()
            elif event.get("type") == "state" and event.get("state") in ("dozing", "asleep"):
                out(f"Qwen is {event['state']}: say \"Qwen wake up\" or run `assistant wake`.")
            elif event.get("type") == "error":
                out(f"The stream refused that: {event.get('message')}")
    except wsproto.WebSocketError:
        pass
    finally:
        stopping.set()
