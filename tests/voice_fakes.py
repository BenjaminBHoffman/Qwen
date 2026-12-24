"""Stand-ins for the assistant and its speech engines, shared by the server and browser tests (NFR-9.1)."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator, Mapping
from typing import Any

from assistant.core.actionlog import current_source
from assistant.core.plugin import Reply
from assistant.voice.engines import wav_bytes


class FakeConversation:
    """Answers from a script keyed by the request's text; anything else is echoed back."""

    def __init__(self) -> None:
        self.script: dict[str, list[Reply]] = {}
        self.calls: list[tuple[str, bool, str]] = []
        self.confirming = False
        self.waiting: list[dict[str, str]] = []
        self.decided: list[tuple[str, bool, str]] = []
        self.streamed: dict[str, list[Any]] = {}
        self.cancels: list[threading.Event | None] = []
        self.stopped: list[str] = []
        self.ended: list[tuple[str, float]] = []

    def handle(self, text: str, *, spoken: bool) -> list[Reply]:
        self.calls.append((text, spoken, current_source()))
        return self.script.get(text, [Reply(f"You said {text}.", f"**{text}**")])

    def status(self) -> Mapping[str, bool]:
        return {"busy": False, "confirming": self.confirming, "answering": False}

    def pending(self) -> list[dict[str, str]]:
        return list(self.waiting)

    def decide(self, target: str, yes: bool) -> Reply:
        self.decided.append((target, yes, current_source()))
        return Reply(f"{'Approved' if yes else 'Declined'}: {target}.")

    def stream(self, text: str, *, spoken: bool, cancel: threading.Event | None = None) -> Iterator[Any]:
        """``streamed[text]``, when set, is a list of pieces (a Reply, a Sentence, or seconds to wait); otherwise
        the scripted replies, whole."""
        self.cancels.append(cancel)
        if text not in self.streamed:
            yield from self.handle(text, spoken=spoken)
            return
        self.calls.append((text, spoken, current_source()))
        try:
            for piece in self.streamed[text]:
                if isinstance(piece, int | float):
                    if cancel is not None and cancel.wait(piece):
                        self.stopped.append(text)
                        return
                    continue
                yield piece
        finally:
            self.ended.append((text, time.monotonic()))


class FakeTranscriber:
    available = True

    def __init__(self, text: str = "find data jobs") -> None:
        self.text = text
        self.calls: list[tuple[int, str]] = []

    def transcribe(self, audio: bytes, content_type: str) -> str:
        self.calls.append((len(audio), content_type))
        return self.text


class FakeSpeaker:
    """Returns a silent WAV of ``seconds`` for every sentence, and records when each was asked for."""

    available = True

    def __init__(self, seconds: float = 0.1) -> None:
        self.seconds = seconds
        self.calls: list[tuple[str, float]] = []

    def wav(self, text: str) -> bytes:
        self.calls.append((text, time.monotonic()))
        return wav_bytes([0.0] * int(24_000 * self.seconds))


class FakeWake:
    """Hears the wake phrase in the ``wake_on``-th chunk of audio."""

    def __init__(self, wake_on: int = 2) -> None:
        self.wake_on = wake_on
        self.calls: list[tuple[str, int]] = []

    def feed(self, session: str, pcm16: bytes) -> tuple[float, bool]:
        self.calls.append((session, len(pcm16)))
        return (0.9, True) if len(self.calls) >= self.wake_on else (0.1, False)
