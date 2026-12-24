"""``assistant wakeword``: make clips, record, train, test, and listen for "Qwen wake up" (Q-WAKE1 to Q-WAKE3).

Every command is plain about what it needs: ``say`` (macOS), the ``speech`` and ``wakeword`` extras for openWakeWord,
onnx, and sounddevice, and the clips the earlier steps make. Nothing here leaves the Mac.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import shutil
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

from ..core.lifecycle import RemoteLifecycle
from ..core.settings import Home, load_settings
from ..core.yamledit import set_scalar
from . import wakedata, wakeeval, waketrain
from .listener import Microphone
from .wakeword import MODEL_NAME, PHRASE, detector, model_target

Out = Callable[[str], None]
INSTALL = "run `pip install -e '.[speech,wakeword]'`"


def register(commands: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    wake = commands.add_parser("wakeword", help="Train, test, and listen for \"Qwen wake up\".",
                               description="Train, test, and listen for \"Qwen wake up\".")
    sub = wake.add_subparsers(dest="wakeword_command", required=True)

    def add(name: str, handler: Callable[..., int], text: str) -> argparse.ArgumentParser:
        parser = sub.add_parser(name, help=text, description=text)
        parser.set_defaults(handler=handler)
        return parser

    clips = add("clips", _clips, "Have macOS's voices say the phrase and similar ones, for training and testing.")
    clips.add_argument("--voices", type=int, default=0, help="use only this many voices (default: every English one)")
    clips.add_argument("--sounds-like", default=wakedata.SOUNDS_LIKE, help="how the voices are asked to say it")
    record = add("record", _record, "Record yourself saying the phrase, other words, or your room's background.")
    record.add_argument("kind", choices=wakedata.KINDS)
    record.add_argument("--count", type=int, default=10, help="how many takes of the phrase or other words")
    record.add_argument("--seconds", type=float, default=0, help="seconds per take (2), or of background (120)")
    add("train", _train, "Train the \"Qwen wake up\" model from the clips (a few minutes).")
    test = add("test", _test, "Measure how often it hears the phrase, and how often it wakes for something else.")
    test.add_argument("--save", action="store_true", help="save the recommended threshold as voice.wake_threshold")
    listen = add("listen", _listen, "Listen on this Mac's microphone and wake Qwen at the phrase (Ctrl-C stops).")
    listen.add_argument("--parent", type=int, default=0,
                        help="stop when this process ends (the Qwen app passes its own)")


def _clips(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    say = shutil.which("say")
    if say is None:
        out("This needs macOS's `say` command, so it runs only on the Mac.")
        return 1
    chosen = wakedata.voices(say)[: args.voices or None]
    if not chosen:
        out("No English voices are installed; add some in System Settings > Accessibility > Spoken Content.")
        return 1
    out(f"Having {len(chosen)} voices say the clips (this takes a few minutes)...")
    written, kept = wakedata.generate(home.data, say=say, chosen=chosen, sounds_like=args.sounds_like)
    out(f"Wrote {written} clips ({kept} were already there) in {wakedata.folder(home.data) / 'generated'}.")
    out("Next: record yourself (`assistant wakeword record positive`, and `background` for your room), then "
        "`assistant wakeword train`.")
    return 0


def _record(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    if importlib.util.find_spec("sounddevice") is None:
        out(f"Recording needs sounddevice: {INSTALL}.")
        return 1
    target = wakedata.folder(home.data) / "recorded" / args.kind
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    microphone = Microphone()
    if args.kind == "background":
        seconds = args.seconds or 120
        out(f"Recording your room for {seconds:.0f} seconds: carry on as usual; talking and the TV help.")
        wakedata.write(target / f"room-{stamp}.wav", microphone.record(seconds))
        out(f"Saved it in {target}.")
        return 0
    prompt = f"say \"{PHRASE}\"" if args.kind == "positive" else "say something else, such as \"queen\" or \"Gwen\""
    for take in range(1, args.count + 1):
        ask(f"Take {take} of {args.count}: press Return, then {prompt}. ")
        wakedata.write(target / f"take-{stamp}-{take:02d}.wav", microphone.record(args.seconds or 2.0))
    out(f"Saved {args.count} takes in {target}.")
    return 0


def _train(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    missing = [name for name in ("openwakeword", "onnx", "onnxruntime") if importlib.util.find_spec(name) is None]
    if missing:
        out(f"Training needs {', '.join(missing)}: {INSTALL}.")
        return 1
    data = home.data
    positives = [wakedata.read(path) for path in _training(data, "positive")]
    negatives = [wakedata.read(path) for path in _training(data, "negative")]
    beds = [wakedata.read(path) for path in wakedata.clips(data, "recorded", "background")]
    if len(positives) < 20 or len(negatives) < 20:
        out(f"There are {len(positives)} phrase clips and {len(negatives)} others to learn from; run "
            "`assistant wakeword clips` (and record a few takes) first.")
        return 1
    out(f"Reading {len(positives) + len(negatives)} clips through openWakeWord's features (a few minutes)...")
    x, y = waketrain.collect([(clip, True) for clip in positives] + [(clip, False) for clip in negatives], beds,
                             waketrain.feature_extractor())
    order = np.random.default_rng(1).permutation(len(y))
    split = len(y) // 5
    held, kept = order[:split], order[split:]
    network = waketrain.train(x[kept], y[kept], held=(x[held], y[held]))
    target = data / "wakewords" / f"{MODEL_NAME}.onnx"
    partial = target.with_suffix(".part.onnx")
    waketrain.export(network, partial, MODEL_NAME)
    difference = waketrain.verify(partial, network, x[held][:200])
    if difference > 1e-3:
        partial.unlink(missing_ok=True)
        out(f"The exported model disagreed with the trained one by {difference:.4f}, so nothing was saved.")
        return 1
    partial.replace(target)
    waketrain.save_details(target.with_suffix(".json"), {
        "phrase": PHRASE, "trained": datetime.now(UTC).isoformat(timespec="seconds"),
        "examples": {"with the phrase": int((y == 1).sum()), "without": int((y == 0).sum())},
        "background minutes": round(sum(len(bed) for bed in beds) / wakedata.RATE / 60, 1),
    })
    out(f"Saved {target}. Measuring it on the clips it didn't learn from:")
    return _test(home, argparse.Namespace(save=False), out, ask)


def _test(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    settings = load_settings(home)
    target = model_target(settings.voice.wake_phrase or MODEL_NAME, home)
    if target is None:
        out("There's no \"Qwen wake up\" model yet: run `assistant wakeword clips`, then `assistant wakeword train`.")
        return 1
    if importlib.util.find_spec("openwakeword") is None:
        out(f"Testing needs openWakeWord: {INSTALL}.")
        return 1
    data = home.data
    named = {kind: [(path.name, wakedata.read(path)) for source in ("generated", "recorded")
                    for path in wakedata.clips(data, source, kind) if wakedata.held_out(path)]
             for kind in ("positive", "negative")}
    rooms = wakedata.clips(data, "recorded", "background")
    report = wakeeval.evaluate(detector(target), named["positive"], named["negative"],
                               [(path.name, wakedata.read(path)) for path in ([p for p in rooms if wakedata.held_out(p)]
                                                                               or rooms)])
    out(wakeeval.describe(report, settings.voice.wake_threshold))
    if args.save and report.recommended is not None:
        set_scalar(home.assistant_yaml, ["voice", "wake_threshold"], report.recommended)
        out(f"Saved voice.wake_threshold: {report.recommended:.2f}; restart the voice server and the listener.")
    return 0


def _listen(home: Home, args: argparse.Namespace, out: Out, ask: Callable[[str], str]) -> int:
    settings = load_settings(home)
    name = settings.voice.wake_phrase or MODEL_NAME
    target = model_target(name, home)
    if target is None:
        out("There's no \"Qwen wake up\" model yet: run `assistant wakeword clips`, then `assistant wakeword train`.")
        return 1
    missing = [module for module in ("openwakeword", "sounddevice") if importlib.util.find_spec(module) is None]
    if missing:
        out(f"Listening needs {', '.join(missing)}: {INSTALL}.")
        return 1
    from .listener import Listener

    parent = int(getattr(args, "parent", 0) or 0)
    listener = Listener(detector(target), settings.voice.wake_threshold, frames=Microphone().frames,
                        remote=RemoteLifecycle(home.voice), say=out,
                        alive=(lambda: os.getppid() == parent) if parent else (lambda: True))
    out(f"Listening for \"{name.replace('_', ' ')}\" on this Mac's microphone (Ctrl-C stops).")
    stop = threading.Event()
    try:
        listener.run(stop)
    except KeyboardInterrupt:
        stop.set()
    return 0


def _training(data: Path, kind: str) -> list[Path]:
    return [path for source in ("generated", "recorded") for path in wakedata.clips(data, source, kind)
            if not wakedata.held_out(path)]
