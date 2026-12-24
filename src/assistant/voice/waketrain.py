"""Training the "Qwen wake up" model on the Mac (Q-WAKE1; decision 134).

Why not openWakeWord's own trainer: in 2026 it fails out of the box on Python 3.12 (no piper-phonemize wheels,
torchaudio changes, moved configuration keys), and it needs Piper, PyTorch, and about 20 GB of downloads. This trains
the same kind of model, a small classifier on openWakeWord's frozen speech features, with numpy alone, from clips that
macOS's own voices say and the owner's recordings (``wakedata.py``).

How:
1. Every clip is fed through openWakeWord's own feature extractor (``AudioFeatures``), 80 ms at a time, exactly as the
   listener feeds it; after each step, the last 16 feature frames (about 1.3 s) are one example.
2. Examples whose window ends just after the phrase ends are positive. Everything else is negative: the first half of
   the phrase ("Qwen wa"), the similar phrases, speech, and the room. Windows inside the phrase's second half are
   left out, since the phrase isn't finished there.
3. A two-layer network (1536, 32, 1) is trained with Adam on a cross-entropy where positives are weighted to balance
   the classes and false wakes cost three times more; the epoch that does best on held-back examples is kept.
4. It's exported as ONNX in the shape openWakeWord loads (input 1 x 16 x 96, output 1 x 1, verified against its
   model.py), checked against the numpy network, and only then saved, with its metadata, in the home folder.

Guarantees: the same clips give the same model (every random choice is seeded); nothing leaves the Mac.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from .wakedata import place

FRAME = 1280
WINDOW, FEATURES, HIDDEN = 16, 96, 32
WARMUP = WINDOW + 5
POSITIVE_STEPS = 4


@dataclass
class Network:
    """The trained classifier, with its input scaling folded into the first layer."""

    w1: np.ndarray
    b1: np.ndarray
    w2: np.ndarray
    b2: np.ndarray

    def scores(self, windows: np.ndarray) -> np.ndarray:
        flat = windows.reshape(len(windows), -1).astype(np.float64)
        hidden = np.maximum(flat @ self.w1 + self.b1, 0.0)
        return 1.0 / (1.0 + np.exp(-np.clip((hidden @ self.w2 + self.b2)[:, 0], -30, 30)))


def feature_extractor() -> Any:
    """openWakeWord's own feature extractor, made the way its ``Model`` makes it (verified in its model.py)."""
    import openwakeword  # type: ignore[import-not-found]
    from openwakeword.utils import AudioFeatures  # type: ignore[import-not-found]

    openwakeword.utils.download_models()
    return AudioFeatures(inference_framework="onnx")


def windows(samples: np.ndarray, features: Any, *,
            phrase: tuple[int, int] | None = None) -> Iterator[tuple[np.ndarray, int]]:
    """Each step's last 16 feature frames, with its label. ``phrase`` is (start, end) in samples, when there is one."""
    features.reset()
    for fed, start in enumerate(range(0, len(samples) - FRAME + 1, FRAME), start=1):
        features(samples[start: start + FRAME])
        if fed < WARMUP:
            continue
        end = start + FRAME
        window = np.asarray(features.get_features(WINDOW), dtype=np.float32).reshape(WINDOW, FEATURES)
        if phrase is None:
            yield window, 0
            continue
        begin, finish = phrase
        if finish <= end < finish + POSITIVE_STEPS * FRAME:
            yield window, 1
        elif end <= begin + (finish - begin) // 2:
            yield window, 0


def collect(items: Sequence[tuple[np.ndarray, bool]], beds: Sequence[np.ndarray], features: Any, *, seed: int = 0,
            copies: int = 4) -> tuple[np.ndarray, np.ndarray]:
    """Examples from clips (``(samples, holds the phrase)``), each placed over background ``copies`` times, at random
    positions, levels, and loudness, plus every background alone. Four copies, not two, took held-out detection from
    88% to 100% and the nearest false wake from 0.53 to 0.18 in the tests' measurement (decision 134)."""
    rng = np.random.default_rng(seed)
    found: list[np.ndarray] = []
    labels: list[int] = []
    for audio, positive in items:
        for _ in range(copies):
            bed = beds[int(rng.integers(len(beds)))] if beds else np.zeros(0, dtype=np.int16)
            mixed, end = place(audio, bed, rng)
            for window, label in windows(mixed, features, phrase=(end - len(audio), end) if positive else None):
                found.append(window)
                labels.append(label)
    for bed in beds:
        for window, label in windows(bed, features):
            found.append(window)
            labels.append(label)
    if not found:
        return np.zeros((0, WINDOW, FEATURES), dtype=np.float32), np.zeros(0, dtype=np.int8)
    return np.stack(found), np.asarray(labels, dtype=np.int8)


def train(x: np.ndarray, y: np.ndarray, *, held: tuple[np.ndarray, np.ndarray] | None = None, seed: int = 0,
          epochs: int = 40, batch: int = 256, rate: float = 1e-3, false_wake_cost: float = 3.0,
          decay: float = 1e-4) -> Network:
    """The network for these examples; the epoch with the lowest loss on ``held`` (else on ``x``) is kept."""
    if not (y == 1).any() or not (y == 0).any():
        raise ValueError("Training needs examples both with and without the phrase.")
    rng = np.random.default_rng(seed)
    flat = x.reshape(len(x), -1).astype(np.float64)
    mean, std = flat.mean(axis=0), flat.std(axis=0) + 1e-6
    scaled = (flat - mean) / std
    size = scaled.shape[1]
    params = {"w1": rng.normal(0.0, math.sqrt(2 / size), (size, HIDDEN)), "b1": np.zeros(HIDDEN),
              "w2": rng.normal(0.0, math.sqrt(2 / HIDDEN), (HIDDEN, 1)), "b2": np.zeros(1)}
    first = {name: np.zeros_like(value) for name, value in params.items()}
    second = {name: np.zeros_like(value) for name, value in params.items()}
    weight = _weights(y, false_wake_cost)
    check = held if held is not None and len(held[1]) else (x, y)
    check_x = (check[0].reshape(len(check[0]), -1).astype(np.float64) - mean) / std
    check_w = _weights(check[1], false_wake_cost) if (check[1] == 1).any() and (check[1] == 0).any() else None
    best, best_loss, step = dict(params), math.inf, 0
    for _ in range(epochs):
        order = rng.permutation(len(scaled))
        for start in range(0, len(scaled), batch):
            index = order[start: start + batch]
            grads = _gradients(params, scaled[index], y[index].astype(np.float64), weight[index], decay)
            step += 1
            for name, grad in grads.items():
                first[name] = 0.9 * first[name] + 0.1 * grad
                second[name] = 0.999 * second[name] + 0.001 * grad * grad
                corrected = first[name] / (1 - 0.9 ** step)
                params[name] = params[name] - rate * corrected / (np.sqrt(second[name] / (1 - 0.999 ** step)) + 1e-8)
        loss = _loss(params, check_x, check[1].astype(np.float64), check_w)
        if loss < best_loss:
            best, best_loss = {name: value.copy() for name, value in params.items()}, loss
    return Network(w1=(best["w1"] / std[:, None]).astype(np.float32),
                   b1=(best["b1"] - (mean / std) @ best["w1"]).astype(np.float32),
                   w2=best["w2"].astype(np.float32), b2=best["b2"].astype(np.float32))


def export(network: Network, path: Path, name: str) -> None:
    """Write the network as an ONNX model openWakeWord can load (needs the ``onnx`` package)."""
    import onnx  # type: ignore[import-not-found]
    from onnx import TensorProto, helper, numpy_helper  # type: ignore[import-not-found]

    graph = helper.make_graph(
        [helper.make_node("Flatten", ["x"], ["flat"], axis=1),
         helper.make_node("Gemm", ["flat", "w1", "b1"], ["hidden"]),
         helper.make_node("Relu", ["hidden"], ["active"]),
         helper.make_node("Gemm", ["active", "w2", "b2"], ["logit"]),
         helper.make_node("Sigmoid", ["logit"], ["score"])],
        name,
        [helper.make_tensor_value_info("x", TensorProto.FLOAT, [1, WINDOW, FEATURES])],
        [helper.make_tensor_value_info("score", TensorProto.FLOAT, [1, 1])],
        initializer=[numpy_helper.from_array(getattr(network, part).astype(np.float32), part)
                     for part in ("w1", "b1", "w2", "b2")],
    )
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 13)], producer_name="assistant")
    model.ir_version = 8
    onnx.checker.check_model(model)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    onnx.save(model, str(path))


def verify(path: Path, network: Network, sample: np.ndarray) -> float:
    """The largest difference between the ONNX model's scores and the network's on ``sample``, after checking the
    shapes openWakeWord reads (it takes the frame count from the input's second dimension)."""
    import onnxruntime  # type: ignore[import-not-found]

    session = onnxruntime.InferenceSession(str(path), providers=["CPUExecutionProvider"])
    given, made = session.get_inputs()[0], session.get_outputs()[0]
    if list(given.shape) != [1, WINDOW, FEATURES] or list(made.shape) != [1, 1]:
        raise ValueError(f"The model's shapes are {given.shape} and {made.shape}, not [1, 16, 96] and [1, 1].")
    expected = network.scores(sample)
    got = [float(session.run(None, {given.name: window[None].astype(np.float32)})[0][0][0]) for window in sample]
    return float(np.max(np.abs(np.asarray(got) - expected))) if len(sample) else 0.0


def save_details(path: Path, details: dict[str, Any]) -> None:
    Path(path).write_text(json.dumps(details, indent=2) + "\n", encoding="utf-8")


def _weights(y: np.ndarray, false_wake_cost: float) -> np.ndarray:
    positives, negatives = int((y == 1).sum()), int((y == 0).sum())
    weight = np.where(y == 1, negatives / max(positives, 1), false_wake_cost).astype(np.float64)
    return weight / weight.mean()


def _forward(params: dict[str, np.ndarray], x: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    before = x @ params["w1"] + params["b1"]
    hidden = np.maximum(before, 0.0)
    logit = (hidden @ params["w2"] + params["b2"])[:, 0]
    return before, hidden, 1.0 / (1.0 + np.exp(-np.clip(logit, -30, 30)))


def _gradients(params: dict[str, np.ndarray], x: np.ndarray, y: np.ndarray, weight: np.ndarray,
               decay: float) -> dict[str, np.ndarray]:
    before, hidden, score = _forward(params, x)
    error = (weight * (score - y) / len(x))[:, None]
    back = (error @ params["w2"].T) * (before > 0)
    return {"w1": x.T @ back + decay * params["w1"], "b1": back.sum(axis=0),
            "w2": hidden.T @ error + decay * params["w2"], "b2": error.sum(axis=0)}


def _loss(params: dict[str, np.ndarray], x: np.ndarray, y: np.ndarray, weight: np.ndarray | None) -> float:
    _before, _hidden, score = _forward(params, x)
    score = np.clip(score, 1e-7, 1 - 1e-7)
    each = -(y * np.log(score) + (1 - y) * np.log(1 - score))
    return float(np.mean(each * weight) if weight is not None else np.mean(each))
