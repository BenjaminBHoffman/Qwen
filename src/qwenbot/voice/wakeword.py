"""The wake phrase: openWakeWord, on the Mac (ported from the old project).

``wake_phrase`` in qwen.yaml names the model: ``qwen_wake_up`` once it's trained here (``qwenbot wakeword train`` writes
``data/wakewords/qwen_wake_up.onnx``), or one of openWakeWord's pre-trained phrases such as ``hey jarvis``. openWakeWord
loads a model file by its path and names its score after the file (verified in its model.py).

Verified against openWakeWord's documentation: ``Model(wakeword_models=["hey_jarvis"], inference_framework="onnx")``
after a one-time ``openwakeword.utils.download_models()``; ``predict(frame)`` takes 16 kHz 16-bit audio (80 ms frames,
1,280 samples) and returns a score per model.

Guarantees: each window session gets its own detector state (at most 4 kept), fed in 80 ms frames; a score at or
above the threshold wakes it, and that session's state is reset so one "hey Jarvis" can't wake it twice. A failing
model scores 0 and is logged, never crashing the server. openWakeWord's pre-trained models are for personal,
non-commercial use.
"""

from __future__ import annotations

import importlib.util
import logging
import threading
from collections import OrderedDict
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .speech import _Background

if TYPE_CHECKING:
    from ..home import Home

log = logging.getLogger(__name__)
FRAME = 1280
SESSIONS = 4
PRETRAINED = frozenset({"hey_jarvis", "alexa", "hey_mycroft", "hey_rhasspy"})


def model_name(phrase: str) -> str:
    return "_".join(phrase.strip().lower().replace(",", " ").split())


def model_target(phrase: str, home: Home | None = None) -> str | None:
    """What openWakeWord loads for the wake phrase: the model trained here (``data/wakewords/<phrase>.onnx``), else
    one of openWakeWord's pre-trained phrases; ``None`` when the phrase still has to be trained."""
    slug = model_name(phrase)
    if home is not None and (home.wakewords / f"{slug}.onnx").is_file():
        return str(home.wakewords / f"{slug}.onnx")
    return slug if slug in PRETRAINED else None


def detector(target: str) -> Any:
    """An openWakeWord detector for a model file or a pre-trained model's name (``predict`` and ``reset``)."""
    import openwakeword  # type: ignore[import-not-found]
    from openwakeword.model import Model  # type: ignore[import-not-found]

    openwakeword.utils.download_models()
    return Model(wakeword_models=[target], inference_framework="onnx")


class WakeWord(_Background):
    name = "openWakeWord"

    def __init__(self, phrase: str, *, threshold: float = 0.5, factory: Callable[[], Any] | None = None,
                 target: str | None = None) -> None:
        self.phrase = phrase.strip().lower().replace(" ", "_")
        self.threshold = threshold
        self.target = target or self.phrase

        def make() -> Any:
            return factory() if factory is not None else detector(self.target)

        self._make = make
        super().__init__(make)
        self._sessions: OrderedDict[str, Any] = OrderedDict()
        self._lock = threading.Lock()

    def feed(self, session: str, pcm16: bytes) -> tuple[float, bool]:
        try:
            import numpy as np

            detector = self._detector(session)
            samples = np.frombuffer(pcm16[: len(pcm16) // 2 * 2], dtype=np.int16)
            best = 0.0
            for start in range(0, len(samples) - FRAME + 1, FRAME):
                scores = detector.predict(samples[start : start + FRAME])
                best = max(best, max((float(v) for v in dict(scores).values()), default=0.0))
        except Exception:
            log.exception("The wake word detector failed")
            return 0.0, False
        woke = best >= self.threshold
        if woke:
            with self._lock:
                self._sessions.pop(session, None)
        return best, woke

    def _detector(self, session: str) -> Any:
        self.model(wait=0)
        with self._lock:
            if session in self._sessions:
                self._sessions.move_to_end(session)
                return self._sessions[session]
            detector = self._make()
            self._sessions[session] = detector
            while len(self._sessions) > SESSIONS:
                self._sessions.popitem(last=False)
            return detector


def choose(phrase: str | None, *, threshold: float, installed: Callable[[str], bool] | None = None,
           home: Home | None = None) -> WakeWord | None:
    have = installed or (lambda module: importlib.util.find_spec(module) is not None)
    if not phrase or not have("openwakeword"):
        return None
    target = model_target(phrase, home)
    if target is None:
        log.warning("The \"%s\" model isn't trained yet; run `qwenbot wakeword train`.", phrase)
        return None
    return WakeWord(phrase, threshold=threshold, target=target)
