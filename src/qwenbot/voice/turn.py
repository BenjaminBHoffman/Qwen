"""Whether you've finished speaking: Smart Turn v3.2 (Pipecat, BSD-2-Clause), the audio-in ONNX export
``soniqo/Smart-Turn-v3.2-ONNX`` (decision 22 in docs/DESIGN.md).

Contract (verified against the model card): input ``audio`` float32 ``[1, 128000]``, the last 8 seconds of the turn
at 16 kHz with zeros in front; output ``probability`` float32 ``[1, 1]``, finished above 0.5. About 20 to 40 ms on
the CPU with ONNX Runtime, and 93% accurate on Pipecat's test set.

The audio stream asks it once a pause begins (stream.py): a finished turn is answered at once, and an unfinished one
gets up to two seconds more. If the model or ONNX Runtime is missing, ``probability`` is ``None`` and the stream
falls back to waiting out the silence, as before.
"""

from __future__ import annotations

import importlib.util
import logging
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

REPO = "soniqo/Smart-Turn-v3.2-ONNX"
FILE = "smart-turn-v3.2-int8.onnx"
WINDOW = 128_000


class SmartTurn:
    def __init__(self, path: Path | None, *, threshold: float = 0.5,
                 session_factory: Callable[[str], Any] | None = None) -> None:
        self.path, self.threshold = path, threshold
        self._factory = session_factory
        self._session: Any = None
        self._lock = threading.Lock()
        self.problem = ""

    @property
    def available(self) -> bool:
        if self.path is None or not self.path.is_file():
            return False
        return self._factory is not None or importlib.util.find_spec("onnxruntime") is not None

    def probability(self, pcm16: bytes) -> float | None:
        """How likely the turn in ``pcm16`` (16 kHz mono 16-bit) is finished; ``None`` when Smart Turn can't run."""
        if not pcm16 or not self.available:
            return None
        try:
            import numpy as np

            session = self._load()
            samples = np.frombuffer(pcm16[-WINDOW * 2:], dtype="<i2").astype(np.float32) / 32768.0
            window = np.zeros(WINDOW, dtype=np.float32)
            window[WINDOW - len(samples):] = samples
            result = session.run(None, {"audio": window[None]})
            return float(np.asarray(result[0]).reshape(-1)[0])
        except Exception as exc:
            if not self.problem:
                log.warning("Smart Turn couldn't run (%s); turns end on silence alone.", exc)
            self.problem = str(exc)
            return None

    def finished(self, pcm16: bytes) -> bool | None:
        probability = self.probability(pcm16)
        return None if probability is None else probability >= self.threshold

    def _load(self) -> Any:
        with self._lock:
            if self._session is None:
                if self._factory is not None:
                    self._session = self._factory(str(self.path))
                else:
                    import onnxruntime as ort  # type: ignore[import-not-found]

                    options = ort.SessionOptions()
                    options.intra_op_num_threads = 4
                    self._session = ort.InferenceSession(str(self.path), options,
                                                         providers=["CPUExecutionProvider"])
            return self._session
