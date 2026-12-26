"""The ``qwenbot`` command. The Mac app runs ``qwenbot serve`` and ``qwenbot wakeword listen``; the installer runs
the setup commands; everything else is for you in Terminal. (Not ``qwen``: Alibaba's Qwen Code installs that.)

Errors are plain sentences with exit code 2 for a setup problem, 1 for anything else; never a traceback.
"""

from __future__ import annotations

import argparse
import importlib.util
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import __version__
from . import settings as settings_module
from .home import Home
from .util import net
from .util.procs import which

Out = Callable[[str], None]


def main(argv: list[str] | None = None, *, out: Out = print) -> int:
    parser = argparse.ArgumentParser(prog="qwenbot", description="Qwen, a local voice agent for this Mac.")
    parser.add_argument("--version", action="version", version=f"qwenbot {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("serve", help="Run Qwen's core (the Mac app does this for you).")
    commands.add_parser("doctor", help="Check that everything Qwen needs is in place.")
    settings_parser = commands.add_parser("settings", help="Keep qwen.yaml and the persona files up to date.")
    settings_parser.add_subparsers(dest="settings_command", required=True).add_parser(
        "sync", help="Add this version's new settings (with their defaults) and drop old ones, keeping your values.")
    selftest = commands.add_parser("selftest", help="Use each part of Qwen once, end to end, and report (a few "
                                                    "minutes; the Qwen app must be open).")
    selftest.add_argument("--quick", action="store_true", help="skip loading the models and the long command")
    models = commands.add_parser("models", help="Download the model cores, or see their status.")
    models_sub = models.add_subparsers(dest="models_command", required=True)
    download = models_sub.add_parser("download", help="Download a core's files (resumes if interrupted).")
    download.add_argument("role", nargs="?", default="all", choices=["all", "brain", "orchestrator", "coder"])
    commands.add_parser("prepare", help="Start each model and speech engine once, so their drafts and voices download "
                                        "now (the installer runs this).")
    models_sub.add_parser("status", help="Which files are here, and where.")
    noca = commands.add_parser("noca", help="Set up or check NOCA's containment.")
    noca_sub = noca.add_subparsers(dest="noca_command", required=True)
    setup = noca_sub.add_parser("setup", help="Create the workbench VM and sandboxes (safe to run again).")
    setup.add_argument("--tag", default="", help="the NOCA release (the installer passes it)")
    noca_sub.add_parser("equip", help="Install the workbench's coding tools (once; a few minutes).")
    wake = commands.add_parser("wakeword", help="Train, test, and listen for the wake phrase.")
    wake_sub = wake.add_subparsers(dest="wake_command", required=True)
    train = wake_sub.add_parser("train", help="Make training clips with macOS's voices, then train (a few minutes).")
    train.add_argument("--if-missing", action="store_true", help="do nothing when a model for the phrase exists")
    record = wake_sub.add_parser("record", help="Record yourself, to make the wake phrase hear you better.")
    record.add_argument("kind", choices=["positive", "negative", "background"])
    record.add_argument("--count", type=int, default=10)
    wake_sub.add_parser("test", help="How often it hears the phrase, and how often it wakes for something else.")
    listen = wake_sub.add_parser("listen", help="Listen on the microphone and wake Qwen at the phrase.")
    listen.add_argument("--parent", type=int, default=0, help="stop when this process ends (the app passes itself)")
    voice = commands.add_parser("voice", help="Tune how Qwen says its own name (the Qwen app must be open).")
    voice.add_subparsers(dest="voice_command", required=True).add_parser(
        "name", help="Try spellings in Qwen's voice; keep the one recognition hears as its name.")
    old = commands.add_parser("import-old", help="Bring over the old assistant's personas and wake phrase.")
    old.add_argument("path", nargs="?", default="~/assistant-home")
    coders = commands.add_parser("coders", help="Compare coders on the same brief (Qwen's core must be running).")
    coders_sub = coders.add_subparsers(dest="coders_command", required=True)
    compare_cmd = coders_sub.add_parser("compare", help="Build one brief once per coder, then compare them.")
    compare_cmd.add_argument("title")
    compare_cmd.add_argument("brief")
    compare_cmd.add_argument("--with", dest="coders", default="glimmer,qwen4",
                             help="comma-separated: glimmer, qwen4, separate (default glimmer,qwen4)")
    report_cmd = coders_sub.add_parser("report", help="The side-by-side report for a comparison.")
    report_cmd.add_argument("group")
    say = commands.add_parser("say", help="Type something to Qwen (its core must be running).")
    say.add_argument("text")
    live = commands.add_parser("live", help="Live mode: NVIDIA's VoiceChat listens while it talks, and asks Qwen "
                                            "(on, off, or status).")
    live.add_argument("action", nargs="?", default="status", choices=["on", "off", "status"])
    commands.add_parser("live-tools", help=argparse.SUPPRESS)  # the MCP server speech voice-chat starts
    e2e = commands.add_parser("e2e", help="Give Qwen a small project, grade what it builds, and write a report "
                                          "(20 to 60 minutes; the Qwen app must be open).")
    e2e.add_argument("--grade", metavar="FOLDER", default="", help="grade a folder that's already built instead")
    e2e.add_argument("--project", metavar="ID", default="", help="grade a finished project again, without "
                                                                  "building it again")
    e2e.add_argument("--timeout", type=float, default=90.0, help="minutes to wait for the build (90)")
    project = commands.add_parser("project", help="Start a project without talking.")
    project.add_argument("title")
    project.add_argument("brief")

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.command == "serve" else logging.WARNING,
                        format="%(asctime)s %(name)s: %(message)s")
    home = Home().ensure()
    try:
        handler = {"serve": _serve, "doctor": _doctor, "selftest": _selftest, "models": _models, "noca": _noca,
                   "wakeword": _wakeword, "prepare": _prepare, "settings": _settings,
                   "import-old": _import_old, "say": _say, "project": _project, "coders": _coders,
                   "voice": _voice, "live": _live, "live-tools": _live_tools, "e2e": _e2e}[args.command]
        return handler(home, args, out)
    except settings_module.SettingsError as exc:
        out(f"Qwen's settings need fixing: {exc}")
        return 2
    except KeyboardInterrupt:
        return 130


def main_entry() -> None:
    sys.exit(main())


# serve and doctor -----------------------------------------------------------------------------------------------------
def _serve(home: Home, args: argparse.Namespace, out: Out) -> int:
    from .server import api
    from .server.core import Core

    core = Core(home)
    home.new_token()
    server = api.build(core)
    core.start()
    server.start()
    home.port_file.write_text(str(server.port))
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    out(f"Qwen's core is running on 127.0.0.1:{server.port}.")
    stop.wait()
    server.stop()
    core.stop()
    return 0


def _settings(home: Home, args: argparse.Namespace, out: Out) -> int:
    """``qwenbot settings sync``: qwen.yaml and the persona files with this version's settings, values kept."""
    from .personas import Personas

    synced = settings_module.sync(home)
    if synced.created:
        out(f"Wrote {home.settings_file} with every setting at its default.")
    elif synced.changed:
        changes = [f"added {name}" for name in synced.added] + [f"removed {name}" for name in synced.removed] \
            + [f"{name} back to its safer default" for name in synced.revised]
        out(f"Brought qwen.yaml up to date ({'; '.join(changes)}). Your values are kept; the old file is "
            "qwen.yaml.bak.")
    else:
        out("qwen.yaml is up to date.")
    for slug, changes in Personas(home).sync().items():
        out(f"Brought the {slug} persona up to date ({'; '.join(changes)}); the old file is {slug}.yaml.bak.")
    return 0


def _doctor(home: Home, args: argparse.Namespace, out: Out) -> int:
    from .doctor import checks, report

    text, failures = report(checks(home))
    out(text)
    return 1 if failures else 0


def _selftest(home: Home, args: argparse.Namespace, out: Out) -> int:
    from .selftest import SelfTest

    def say(line: str) -> None:  # flushed, so progress shows at once even through a pipe
        out(line)
        sys.stdout.flush()

    return 1 if SelfTest(home, out=say, quick=args.quick).run() else 0


# models -----------------------------------------------------------------------------------------------------------
def _models(home: Home, args: argparse.Namespace, out: Out) -> int:
    from .models import catalog

    specs = catalog.specs(settings_module.load(home), home)
    if args.models_command == "status":
        for spec in specs.values():
            weights = spec.weights()
            size = sum(p.stat().st_size for p in spec.folder.rglob("*.gguf")) / 1024 ** 3 if weights and spec.folder \
                else 0
            out(f"{spec.title}: " + (f"{weights.name} ({size:.1f} GB on disk)" if weights else "not downloaded"))
        return 0
    beside = Path(sys.executable).with_name("hf")
    hf = str(beside) if beside.exists() else which("hf")
    if hf is None:
        out("The Hugging Face downloader (hf) isn't installed; run the installer again.")
        return 2
    if args.role == "coder" and "coder" not in specs:
        out("No separate coder is set (Glimmer writes the code); set models.coder in qwen.yaml first.")
        return 2
    roles = list(specs) if args.role == "all" else [args.role]
    for role in roles:
        spec = specs[role]
        out(f"Downloading the {spec.title} ({spec.source}, {spec.quant})...")
        command = [hf, "download", spec.source]
        for pattern in spec.download_patterns():
            command += ["--include", pattern]
        code = subprocess.call(command)
        if code != 0 or spec.weights() is None:
            out(f"The {spec.title} didn't finish downloading (exit {code}). Run this again to resume it.")
            return 1
        out(f"   {spec.weights().name} is ready.")
    if args.role == "all":
        from .voice import turn

        out("Downloading Smart Turn (11 MB), which hears when you've finished speaking...")
        if subprocess.call([hf, "download", turn.REPO, turn.FILE]) != 0:
            out("   Smart Turn didn't download; turns will end on silence alone until it does.")
    return 0


def _prepare(home: Home, args: argparse.Namespace, out: Out) -> int:
    """Start each core once on its engine (Splash fetches its DFlash2 drafts the first time), and warm speech-swift's
    voices, so the first conversation doesn't wait for downloads."""
    from .models import catalog
    from .models.server import EngineServer
    from .voice.neural import NeuralKokoro, NeuralTranscriber, SpeakerEmbedder, SpeechServer
    from .voice.speech import pcm_wav

    settings = settings_module.load(home)
    problems = 0
    for role, spec in catalog.specs(settings, home).items():
        out(f"Starting the {spec.title} once (the first start downloads its draft model)...")
        server = EngineServer(spec, home.logs, home.data, preference=settings.models.engine)
        try:
            server.start(ready_timeout=1800)
            out(f"   Ready on {server.engine}." + (f" (Splash couldn't: {server.fallbacks['splash']})"
                                                   if "splash" in server.fallbacks else ""))
        except Exception as exc:
            out(f"   It didn't start: {exc}")
            problems += 1
        finally:
            server.stop()
    if settings.voice.engine == "neural-engine":
        speech = SpeechServer(settings.voice.speech_server_port, home.log("speech-server"))
        if not speech.start(wait=60):
            out(f"Speech on the Neural Engine isn't available: {speech.problem}")
        else:
            out("Warming the Neural Engine voices (the first use downloads them)...")
            try:
                NeuralTranscriber(speech).transcribe(pcm_wav(b"\x00\x00" * 16000), "audio/wav")
                NeuralKokoro(speech).wav("Ready.")
                SpeakerEmbedder(speech).embed(b"\x00\x00" * 32000)
                out("   Speech recognition, Kokoro, and voiceprints are ready.")
            except Exception as exc:
                out(f"   Not all of them answered yet: {exc}")
            finally:
                speech.stop()
    return 1 if problems else 0


# noca ---------------------------------------------------------------------------------------------------------------
def _noca(home: Home, args: argparse.Namespace, out: Out) -> int:
    from .noca.cli import Noca
    from .noca.setup import run_setup
    from .noca.targets import Targets

    settings = settings_module.load(home)
    noca = Noca()
    targets = Targets(lambda: settings_module.load(home), home.noca_state, noca=noca)
    if args.noca_command == "equip":
        vm = settings.noca.workbench_vm
        if not vm:
            out("There's no workbench yet; run `qwenbot noca setup` first.")
            return 1
        out("Installing the workbench's coding tools (the first time takes a few minutes)...")
        try:
            out(f"The workbench's coding tools: {targets.equip(vm)}.")
        except Exception as exc:
            out(str(exc))
            return 1
        return 0
    steps = run_setup(home, noca, targets, tag=args.tag, say=out,
                      gateway_url=f"http://127.0.0.1:{settings.models.gateway_port}")
    failed = [step for step in steps if not step.ok]
    out("NOCA is set up." if not failed else f"{len(failed)} step(s) didn't finish; run `qwenbot noca setup` again "
                                             "after fixing them.")
    return 1 if failed else 0


# wakeword -----------------------------------------------------------------------------------------------------------
def _wakeword(home: Home, args: argparse.Namespace, out: Out) -> int:
    settings = settings_module.load(home)
    phrase = settings.wake_phrase
    needs = {"train": ("openwakeword", "onnx", "onnxruntime", "numpy"), "record": ("sounddevice",),
             "test": ("openwakeword",), "listen": ("openwakeword", "sounddevice")}[args.wake_command]
    missing = [module for module in needs if importlib.util.find_spec(module) is None]
    if missing:
        out(f"This needs {', '.join(missing)}; run the installer again.")
        return 2
    from .voice import wakedata, wakeeval, waketrain
    from .voice.listener import Listener, Microphone
    from .voice.wakeword import detector, model_name, model_target

    if args.wake_command == "record":
        target = wakedata.folder(home.data) / "recorded" / args.kind
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        microphone = Microphone()
        if args.kind == "background":
            out("Recording your room for two minutes: carry on as usual.")
            wakedata.write(target / f"room-{stamp}.wav", microphone.record(120))
            return 0
        prompt = f'say "{phrase}"' if args.kind == "positive" else "say something else"
        for take in range(1, args.count + 1):
            input(f"Take {take} of {args.count}: press Return, then {prompt}. ")
            wakedata.write(target / f"take-{stamp}-{take:02d}.wav", microphone.record(2.0))
        out(f"Saved {args.count} takes. Run `qwenbot wakeword train` again to use them.")
        return 0
    if args.wake_command == "train":
        if args.if_missing and model_target(phrase, home) is not None:
            out(f"There's already a model for \"{phrase}\".")
            return 0
        say = shutil.which("say")
        if say is None:
            out("Training uses macOS's voices (`say`), so it runs only on the Mac.")
            return 2
        voices = wakedata.voices(say)
        sounds_like = settings.voice.wake_sounds_like.strip() or phrase
        out(f"Having {len(voices)} of macOS's voices say \"{phrase}\" and near misses (a few minutes)...")
        written, kept = wakedata.generate(home.data, say=say, chosen=voices, sounds_like=sounds_like)
        out(f"   {written} new clips, {kept} kept.")
        return _train(home, phrase, out, wakedata, waketrain, model_name)
    target = model_target(phrase, home)
    if target is None:
        out(f"There's no model for \"{phrase}\" yet; run `qwenbot wakeword train`.")
        return 2
    if args.wake_command == "test":
        data = home.data
        named = {kind: [(path.name, wakedata.read(path)) for source in ("generated", "recorded")
                        for path in wakedata.clips(data, source, kind) if wakedata.held_out(path)]
                 for kind in ("positive", "negative")}
        rooms = wakedata.clips(data, "recorded", "background")
        report = wakeeval.evaluate(detector(target), named["positive"], named["negative"],
                                   [(path.name, wakedata.read(path)) for path in rooms])
        out(wakeeval.describe(report, settings.voice.wake_threshold))
        return 0
    parent = int(args.parent or 0)
    listener = Listener(detector(target), settings.voice.wake_threshold, frames=Microphone().frames,
                        remote=CoreLink(home), say=out,
                        alive=(lambda: os.getppid() == parent) if parent else (lambda: True))
    out(f"Listening for \"{phrase}\" (Ctrl-C stops).")
    stop = threading.Event()
    listener.run(stop)
    return 0


def _train(home: Home, phrase: str, out: Out, wakedata: Any, waketrain: Any, model_name: Callable[[str], str]
           ) -> int:
    import numpy as np

    data = home.data

    def training(kind: str) -> list[Path]:
        return [p for source in ("generated", "recorded") for p in wakedata.clips(data, source, kind)
                if not wakedata.held_out(p)]

    positives = [wakedata.read(p) for p in training("positive")]
    negatives = [wakedata.read(p) for p in training("negative")]
    beds = [wakedata.read(p) for p in wakedata.clips(data, "recorded", "background")]
    if len(positives) < 20 or len(negatives) < 20:
        out(f"Only {len(positives)} clips of the phrase and {len(negatives)} others: add English voices in System "
            "Settings > Accessibility > Spoken Content, then train again.")
        return 1
    out(f"Training on {len(positives) + len(negatives)} clips...")
    x, y = waketrain.collect([(c, True) for c in positives] + [(c, False) for c in negatives], beds,
                             waketrain.feature_extractor())
    order = np.random.default_rng(1).permutation(len(y))
    split = len(y) // 5
    held, kept = order[:split], order[split:]
    network = waketrain.train(x[kept], y[kept], held=(x[held], y[held]))
    name = model_name(phrase)
    target = home.wakewords / f"{name}.onnx"
    partial = target.with_suffix(".part.onnx")
    waketrain.export(network, partial, name)
    if waketrain.verify(partial, network, x[held][:200]) > 1e-3:
        partial.unlink(missing_ok=True)
        out("The exported model disagreed with the trained one, so nothing was saved; train again.")
        return 1
    partial.replace(target)
    waketrain.save_details(target.with_suffix(".json"), {"phrase": phrase, "trained": datetime.now(UTC).isoformat()})
    out(f"Saved the \"{phrase}\" model. `qwenbot wakeword test` measures it; recording yourself "
        "(`qwenbot wakeword record positive`) makes it better.")
    return 0


class CoreLink:
    """What the wake listener asks the running core: is Qwen speaking, and wake up."""

    def __init__(self, home: Home) -> None:
        self.home = home

    def _url(self, path: str) -> str:
        try:
            port = int(self.home.port_file.read_text().strip())
        except (OSError, ValueError):
            port = settings_module.load(self.home).port
        return f"http://127.0.0.1:{port}{path}"

    def speaking(self) -> bool:
        try:
            response = net.request("GET", self._url("/api/speaking"), timeout=2,
                                   headers={"X-Qwen-Token": self.home.token()})
            return bool(response.json().get("speaking")) if response.status == 200 else False
        except (net.NetError, ValueError):
            return False

    def act(self, action: str, *, listen: bool = False, source: str = "") -> dict[str, Any] | None:
        body: dict[str, Any] = {"listen": listen, **({"source": source} if source else {})}
        try:
            response = net.post_json(self._url(f"/api/{action}"), body, timeout=5,
                                     headers={"X-Qwen-Token": self.home.token()})
        except net.NetError:
            return None
        return response.json() if response.status == 200 else None


# voice name --------------------------------------------------------------------------------------------------------
def _voice(home: Home, args: argparse.Namespace, out: Out) -> int:
    """``qwenbot voice name``: each of a few spellings said in Qwen's voice ("Hey Quen, what time is it?") and heard
    back through the recognizer, as the self-test does; the first heard as its name is kept in voice.pronounce."""
    from urllib.parse import quote

    from .voice.pronounce import choose_spelling, with_spelling

    settings = settings_module.load(home)
    link = CoreLink(home)
    headers = {"X-Qwen-Token": home.token()}

    def hear(spelling: str) -> str | None:
        line = quote(f"Hey {spelling}, what time is it?")
        try:
            sample = net.request("GET", link._url(f"/api/personas/{quote(settings.persona)}/preview?text={line}"),
                                 timeout=180, headers=headers)
            if sample.status != 200:
                return ""
            heard = net.request("POST", link._url("/api/transcribe"), body=sample.body, timeout=90,
                                headers={**headers, "Content-Type": "audio/wav"})
            return str(heard.json().get("text") or "") if heard.status == 200 else ""
        except (net.NetError, ValueError):
            return None

    def counts(text: str) -> bool:
        try:
            judged = net.post_json(link._url("/api/addressed"), {"text": text}, timeout=10, headers=headers)
            return judged.status == 200 and bool(judged.json().get("for_qwen"))
        except (net.NetError, ValueError):
            return False

    out("Saying its name a few ways in Qwen's voice, and listening to each (a minute or so)...")
    chosen, tried = choose_spelling(hear, counts)
    for spelling, heard, named in tried:
        out(f'  "{spelling}": heard as "{heard[:50]}"' + (", its name" if named else ""))
    if not tried:
        out("Qwen's core isn't running; open the Qwen app first.")
        return 1
    if chosen is None:
        out("Recognition didn't hear any of them as its name. Add how it was heard to voice.name_sounds_like in "
            "qwen.yaml, or paste this into the chat.")
        return 1
    settings_module.update(home, {"voice.pronounce": with_spelling(list(settings.voice.pronounce), chosen)})
    out(f'Kept: Qwen says its name as "{chosen}". Quit Qwen (its menu bar item) and open it again to use it.')
    return 0


# import-old, say, project ------------------------------------------------------------------------------------------
def _import_old(home: Home, args: argparse.Namespace, out: Out) -> int:
    """The old assistant's personas (with their voice recordings), its trained "Qwen wake up" model, and your own
    wake-phrase recordings, so nothing you made there has to be made again. Nothing here is ever overwritten."""
    from .personas import Personas

    old = Path(args.path).expanduser()
    personas = Personas(home)
    imported = personas.import_old(old)
    personas.seed()
    out(f"Personas brought over: {', '.join(imported)}." if imported else "No new personas to bring over.")
    copied = 0
    for name in ("qwen_wake_up.onnx", "qwen_wake_up.json"):
        source, target = old / "data" / "wakewords" / name, home.wakewords / name
        if source.is_file() and not target.exists():
            shutil.copy2(source, target)
            copied += 1
    if copied:
        out("Brought over the \"Qwen wake up\" model you trained before.")
    recorded = old / "data" / "wakeword" / "recorded"
    takes = 0
    for source in recorded.rglob("*.wav") if recorded.is_dir() else []:
        target = home.data / "wakeword" / "recorded" / source.relative_to(recorded)
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            takes += 1
    if takes:
        out(f"Brought over {takes} of your own wake-phrase recordings (they improve retraining).")
    return 0


def _e2e(home: Home, args: argparse.Namespace, out: Out) -> int:
    """``qwenbot e2e``: the end-to-end orchestration test (decision 60), from the installed copy's tests/e2e."""
    import os
    import sys

    folder = Path(os.environ.get("QWEN_E2E_SUITE") or home.root / "app" / "tests" / "e2e").expanduser()
    if not (folder / "e2e_suite.py").is_file():
        out(f"The end-to-end test isn't in {folder}; run the installer again (or set QWEN_E2E_SUITE).")
        return 2
    sys.path.insert(0, str(folder))
    import e2e_suite  # type: ignore[import-not-found]

    return e2e_suite.main(home=home.root, grade=args.grade, project=args.project, timeout_minutes=args.timeout,
                          out=out)


def _live(home: Home, args: argparse.Namespace, out: Out) -> int:
    """``qwenbot live on|off|status``: Live mode, through the running core."""
    body = {} if args.action == "status" else {"on": args.action == "on"}
    reply = _call(home, "/api/live", body)
    if reply is None:
        out("Qwen's core isn't running; open the Qwen app first.")
        return 1
    if reply.get("said"):
        out(str(reply["said"]))
    state = "on" if reply.get("active") else "starting" if reply.get("starting") else "off"
    out(f"Live mode is {state}." + (f" {reply['problem']}" if reply.get("problem") else ""))
    return 0


def _live_tools(home: Home, args: argparse.Namespace, out: Out) -> int:
    from .live_tools import serve

    return serve(home)


def _say(home: Home, args: argparse.Namespace, out: Out) -> int:
    reply = _call(home, "/api/say", {"text": args.text})
    if reply is None:
        out("Qwen's core isn't running; open the Qwen app first.")
        return 1
    out(reply.get("reply") or reply.get("error") or "")
    return 0


def _project(home: Home, args: argparse.Namespace, out: Out) -> int:
    reply = _call(home, "/api/projects", {"title": args.title, "brief": args.brief})
    if reply is None:
        out("Qwen's core isn't running; open the Qwen app first.")
        return 1
    out(f"Started {reply.get('title')} ({reply.get('id')})." if "id" in reply else reply.get("error", ""))
    return 0


def _coders(home: Home, args: argparse.Namespace, out: Out) -> int:
    if args.coders_command == "compare":
        reply = _call(home, "/api/coders/compare", {"title": args.title, "brief": args.brief,
                                                    "coders": args.coders.split(",")})
        if reply is None:
            out("Qwen's core isn't running; open the Qwen app first.")
            return 1
        if "group" not in reply:
            out(reply.get("error", "The comparison didn't start."))
            return 1
        out(f"Queued comparison {reply['group']}. `qwenbot coders report {reply['group']}` shows how it's going.")
        return 0
    link = CoreLink(home)
    try:
        response = net.request("GET", link._url(f"/api/coders/compare/{args.group}"), timeout=30,
                               headers={"X-Qwen-Token": home.token()})
        data = response.json()
    except (net.NetError, ValueError):
        out("Qwen's core isn't running; open the Qwen app first.")
        return 1
    out(data.get("markdown") or data.get("error", ""))
    return 0 if response.status == 200 else 1


def _call(home: Home, path: str, body: dict[str, Any]) -> dict[str, Any] | None:
    link = CoreLink(home)
    try:
        response = net.post_json(link._url(path), body, timeout=600, headers={"X-Qwen-Token": home.token()})
        return response.json()
    except (net.NetError, ValueError):
        return None
