"""Listening for the wake phrase on the Mac's microphone (ported from the old project).

Why a process of its own: the phrase has to be heard while Qwen dozes or sleeps. The Mac app runs it as its own
child (``qwenbot wakeword listen --parent <app>``), so macOS counts the microphone as the app's.

Guarantees:
- Audio stays in this process: each 80 ms frame goes to the detector and is dropped.
- A detection wakes Qwen through the core's API (``POST /api/wake`` with ``listen``).
- While Qwen is speaking, detections are ignored, so Qwen can't wake itself.
- After a detection the detector is reset, and nothing more counts for two seconds: one phrase, one wake.
- Started with ``--parent``, it stops within about a second of the app ending, however the app ended.

Interfaces: sounddevice's ``InputStream(samplerate, channels, dtype, blocksize)`` and ``read(frames)`` (a live check).
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from typing import Any

import numpy as np


log = logging.getLogger(__name__)


class ResourceError(RuntimeError):
    """The core refused the wake request (it says why)."""

FRAME, RATE = 1280, 16_000
REFRACTORY = 2.0
PARENT_FRAMES = 12


class Microphone:
    """16 kHz mono 16-bit frames from the Mac's default input, through sounddevice (PortAudio)."""

    def __init__(self, device: Any = None) -> None:
        self.device = device

    def frames(self, stop: threading.Event) -> Iterator[np.ndarray]:
        import sounddevice  # type: ignore[import-not-found]

        with sounddevice.InputStream(samplerate=RATE, channels=1, dtype="int16", blocksize=FRAME,
                                     device=self.device) as stream:
            while not stop.is_set():
                data, _overflowed = stream.read(FRAME)
                yield np.asarray(data[:, 0], dtype=np.int16).copy()

    def record(self, seconds: float) -> np.ndarray:
        """``seconds`` of audio, as one array."""
        stop, taken = threading.Event(), []
        for frame in self.frames(stop):
            taken.append(frame)
            if len(taken) * FRAME >= seconds * RATE:
                stop.set()
        return np.concatenate(taken) if taken else np.zeros(0, dtype=np.int16)


class Listener:
    """Feeds the microphone to the detector, and wakes Qwen when it hears the phrase."""

    def __init__(self, detector: Any, threshold: float, *, frames: Callable[[threading.Event], Iterable[np.ndarray]],
                 remote: Any, clock: Callable[[], float] = time.monotonic,
                 say: Callable[[str], None] = print, alive: Callable[[], bool] = lambda: True) -> None:
        self._detector = detector
        self._threshold = threshold
        self._frames = frames
        self._remote = remote
        self._clock = clock
        self._say = say
        self._alive = alive
        self._quiet_until = 0.0

    def run(self, stop: threading.Event) -> int:
        """Listen until ``stop`` is set, the frames end, or ``alive`` says the app that started it is gone (checked
        about once a second); returns how many times it woke Qwen."""
        woke = 0
        for count, frame in enumerate(self._frames(stop)):
            if count % PARENT_FRAMES == 0 and not self._alive():
                self._say("The app that started this listener has quit, so it stopped.")
                stop.set()
                break
            scores = self._detector.predict(frame)
            score = max((float(value) for value in dict(scores).values()), default=0.0)
            now = self._clock()
            if score < self._threshold or now < self._quiet_until:
                continue
            self._quiet_until = now + REFRACTORY
            self._detector.reset()
            if self._remote.speaking():
                log.info("Heard the wake phrase while Qwen was speaking (score %.2f); ignored.", score)
                continue
            try:
                answer = self._remote.act("wake", listen=True, source="wakeword")
            except ResourceError as exc:
                self._say(f"Heard it (score {score:.2f}), but the voice server refused: {exc}")
                continue
            if answer is None:
                self._say(f"Heard it (score {score:.2f}), but the voice server isn't running.")
                continue
            woke += 1
            self._say(f"Heard it (score {score:.2f}); Qwen is awake.")
        return woke
