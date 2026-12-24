"""Measuring the wake word (Q-WAKE3, Q-RISK4): how often it hears the phrase, and how often it wakes for anything else.

Everything goes through the detector the listener uses (openWakeWord with the trained model), 80 ms at a time, and
each clip is heard as the listener hears it: over the room's own sound (the owner's background recordings, else quiet
noise), never over digital silence, which no microphone produces and no training example has (decision 136):
- detection: the share of held-out phrase clips (other voices', and the owner's held-out recordings) whose peak score
  reaches the threshold;
- false wakes: held-out similar phrases ("queen wake up", "when", "Gwen") and ordinary speech that reach it, by clip;
- false wakes per hour of the owner's background recordings, counting at most one wake every two seconds, as the
  listener does.

For each threshold from 0.05 to 0.95 it reports all three, and it recommends the lowest (never below 0.2) that woke
for nothing in the test set and less than once in two hours of background: the one that detects the most. When none
does, it says so and recommends nothing, rather than a threshold that would fail.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np

from .wakedata import place

FRAME, RATE = 1280, 16_000
THRESHOLDS = tuple(round(0.05 * step, 2) for step in range(1, 20))
REFRACTORY = 25
MAX_PER_HOUR = 0.5
FLOOR = 0.2


@dataclass
class Report:
    positives: int
    negatives: int
    background_minutes: float
    detected: dict[float, float]
    false_wakes: dict[float, int]
    per_hour: dict[float, float]
    recommended: float | None
    closest: list[tuple[str, float]]


def frame_scores(detector: Any, samples: np.ndarray) -> np.ndarray:
    """The detector's score after each 80 ms step, from a fresh start."""
    detector.reset()
    scores = []
    for start in range(0, len(samples) - FRAME + 1, FRAME):
        found = detector.predict(samples[start: start + FRAME])
        scores.append(max((float(value) for value in dict(found).values()), default=0.0))
    return np.asarray(scores, dtype=np.float64)


def wakes(scores: np.ndarray, threshold: float, refractory: int = REFRACTORY) -> int:
    """How many times these scores would wake Qwen, at most once per ``refractory`` steps."""
    count, quiet_until = 0, -1
    for index, score in enumerate(scores):
        if score >= threshold and index > quiet_until:
            count += 1
            quiet_until = index + refractory
    return count


def evaluate(detector: Any, positives: Sequence[tuple[str, np.ndarray]], negatives: Sequence[tuple[str, np.ndarray]],
             backgrounds: Sequence[tuple[str, np.ndarray]], thresholds: Sequence[float] = THRESHOLDS, *,
             seed: int = 0) -> Report:
    rng = np.random.default_rng(seed)
    beds = [samples for _name, samples in backgrounds]

    def peak(samples: np.ndarray) -> float:
        bed = beds[int(rng.integers(len(beds)))] if beds else np.zeros(0, dtype=np.int16)
        mixed, _end = place(samples, bed, rng)
        return float(frame_scores(detector, mixed).max(initial=0.0))

    found = [peak(samples) for _name, samples in positives]
    wrong = [(name, peak(samples)) for name, samples in negatives]
    rooms = [frame_scores(detector, samples) for _name, samples in backgrounds]
    hours = sum(len(samples) for _name, samples in backgrounds) / RATE / 3600
    return summarize(found, wrong, rooms, hours, thresholds)


def summarize(found: Sequence[float], wrong: Sequence[tuple[str, float]], rooms: Sequence[np.ndarray], hours: float,
              thresholds: Sequence[float] = THRESHOLDS) -> Report:
    """The report from the peaks of the phrase clips and the others, and the background's scores step by step."""
    wrong = sorted(wrong, key=lambda item: -item[1])
    detected = {t: (sum(score >= t for score in found) / len(found) if found else 0.0) for t in thresholds}
    false_wakes = {t: sum(score >= t for _name, score in wrong) for t in thresholds}
    per_hour = {t: (sum(wakes(scores, t) for scores in rooms) / hours if hours else 0.0) for t in thresholds}
    fine = [t for t in thresholds if t >= FLOOR and false_wakes[t] == 0 and per_hour[t] <= MAX_PER_HOUR
            and detected[t] > 0]
    return Report(len(found), len(wrong), hours * 60, detected, false_wakes, per_hour, min(fine) if fine else None,
                  wrong[:3])


def describe(report: Report, current: float) -> str:
    """The report as a short table and a recommendation, for ``assistant wakeword test``."""
    lines = [f"Tested on {report.positives} phrase clips, {report.negatives} other clips, and "
             f"{report.background_minutes:.0f} minutes of background.",
             "threshold  detected  false wakes  per hour of background"]
    for threshold in sorted(report.detected):
        mark = " <" if threshold == report.recommended else ""
        lines.append(f"     {threshold:.2f}      {report.detected[threshold]:4.0%}  {report.false_wakes[threshold]:11d}"
                     f"  {report.per_hour[threshold]:8.1f}{mark}")
    if report.closest:
        lines.append("Closest false wakes: " + ", ".join(f"{name} ({score:.2f})" for name, score in report.closest))
    if report.recommended is None:
        lines.append("No threshold woke for nothing else while still hearing the phrase: record more of your voice "
                     "and your room (`assistant wakeword record`), then train again.")
    else:
        lines.append(f"Recommended threshold: {report.recommended:.2f} (now {current:.2f}); it hears "
                     f"{report.detected[report.recommended]:.0%} of the phrase clips.")
    return "\n".join(lines)
