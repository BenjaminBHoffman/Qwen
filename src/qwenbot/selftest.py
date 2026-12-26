"""``qwenbot selftest``: Qwen working end to end on this Mac, each part used once, the way Qwen uses it.

``qwenbot doctor`` only looks; this acts, and takes a few minutes the first time (each model loads):
1. The core answers, and every answer the app reads decodes as the app expects (appcontract.py reads the app's own
   Models.swift), so the panel can't sit on "Qwen's core is starting..." for a reason nobody sees.
2. Who Qwen answers: the running core takes "Qwen, ..." (and the name as recognition spells it, "Hey Gwen, ...") and
   ignores other speech (voice/address.py).
3. The brain and Glimmer each answer through the model gateway, on the engine serving them.
4. The workbench: running, with NOCA's services up; a command, a file written and read back, and a long command (run
   in the background and polled), all sent through NOCA Lite exactly as the coder sends them; delivery's ``multipass
   transfer``; and NOCA's router reachable from the sandbox.
5. Qwen's voice, from the words to the speakers: the core's speech makes real sound (not silence), this Mac's
   speakers play it (through ``afplay``, without the app), and the app plays a sentence the core sends it (the app's
   log, data/logs/app.log, says so). Between the three, a silent Qwen shows where the sound stops.
6. This Mac's NOCA services, speech on the Neural Engine, and the app itself (notes only: none blocks the others).

Where NOCA answers in a shape Qwen doesn't expect, the answer's keys and start are shown, so it can be fixed from the
output (docs/HANDOFF.md lists what NOCA's documentation left open). Nothing on the Mac changes, and nothing is
started there; the workbench gets a folder in /tmp, removed at the end.
"""

from __future__ import annotations

import json
import math
import re
import secrets
import struct
import sys
import tempfile
import time
from array import array
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import appcontract
from . import settings as settings_module
from . import traits
from .agents import prompts
from .personas import DEFAULT as DEFAULT_PERSONA
from .agents.workspace import FINISHED, LiteTransport, Workspace, WorkspaceError, _command_result, _field
from .home import Home
from .agents.lookup import Lookup
from .voice import lexicon
from .noca.cli import LiteResponse, Noca, NocaError
from .noca.targets import GIB, UP, Targets
from .util import net
from .util.procs import Done, run, which

Out = Callable[[str], None]
SCRATCH, FOLDER = "/tmp", "qwen-selftest"  # in the workbench VM
SAMPLE = "This is how Qwen sounds."
HEARD = "Please remind me to call my sister about the trip on Friday morning."
NAME_LINE = "Hey Qwen, what time is it?"
TOOLS = ("git", "python3", "uv", "ruff", "node", "npm", "go", "cargo", "java", "mvn", "docker", "gh", "rg", "jq",
         "sqlite3")
BUILDS = {"python": "Python", "node": "Node", "go": "Go", "rust": "Rust", "java": "Java", "docker": "Docker"}
# A small project in each language, made and tested in the workbench as the coder would (and Docker without sudo).
BUILD_CHECK = r"""cd /tmp/qwen-selftest && rm -rf builds && mkdir builds && cd builds
( mkdir py && cd py && python3 -m venv .venv &&
  printf 'import unittest\n\n\nclass Sum(unittest.TestCase):\n' > test_sum.py &&
  printf '    def test(self):\n        self.assertEqual(1 + 1, 2)\n' >> test_sum.py &&
  .venv/bin/python -m unittest -q 2>/dev/null ) && echo python-ok
( mkdir js && cd js &&
  printf "import test from 'node:test';\nimport assert from 'node:assert';\n" > sum.test.mjs &&
  printf "test('sum', () => assert.equal(1 + 1, 2));\n" >> sum.test.mjs &&
  node --test sum.test.mjs >/dev/null &&
  node -e 'process.exit(Number(process.versions.node.split(".")[0]) >= 20 ? 0 : 1)' ) && echo node-ok
echo "node-version $(node --version 2>/dev/null)"
( mkdir go && cd go && go mod init example.com/sum >/dev/null 2>&1 &&
  printf 'package sum\n\nimport "testing"\n\n' > sum_test.go &&
  printf 'func TestSum(t *testing.T) {\n\tif 1+1 != 2 {\n\t\tt.Fatal("sum")\n\t}\n}\n' >> sum_test.go &&
  go test ./... >/dev/null 2>&1 ) && echo go-ok
( cargo new --lib --vcs none -q rs && cd rs && cargo test -q >/dev/null 2>&1 ) && echo rust-ok
( mkdir java && cd java &&
  printf 'public class Sum {\n  public static void main(String[] a) {\n' > Sum.java &&
  printf '    if (1 + 1 != 2) System.exit(1);\n  }\n}\n' >> Sum.java &&
  java Sum.java >/dev/null ) && echo java-ok
docker info >/dev/null 2>docker.err && echo docker-ok || echo "docker-said $(head -c 160 docker.err | tr '\n' ' ')"
cd .. && rm -rf builds
echo builds-checked"""
APP_LINE = "This is Qwen's self-test, speaking through the app."
ADDRESSED = {"Qwen, what's on today?": True, "Hey Gwen, are you there?": True, "I told her about the trip.": False,
             "When I got home, it was raining.": False}
FAILED = ("couldn't", "not played", "skipped")
FAILURES = (NocaError, WorkspaceError, OSError, ValueError)


@dataclass
class Result:
    name: str
    ok: bool
    detail: str
    optional: bool = False


class SelfTest:
    def __init__(self, home: Home, *, out: Out = print, quick: bool = False, noca: Noca | None = None,
                 runner: Callable[..., Done] = run, models_swift: Path | None = None, core_url: str = "",
                 gateway_url: str = "", sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic, lookup: Any = None,
                 speech_cache: Path | None = None) -> None:
        self.home, self.out, self.quick = home, out, quick
        self.settings = settings_module.load(home)
        self.lookup = lookup or Lookup(self.settings.searxng_url)
        self.speech_cache = speech_cache or lexicon.CACHE  # where speech-swift keeps its models and dictionaries
        self.noca = noca or Noca(runner=runner)
        self.targets = Targets(lambda: self.settings, home.noca_state, runner=runner, noca=self.noca)
        self._run, self._sleep, self._clock = runner, sleep, clock
        self.models_swift = models_swift or _models_swift(home)
        self.core_url = core_url or f"http://127.0.0.1:{_port(home, self.settings)}"
        self.gateway_url = gateway_url or f"http://127.0.0.1:{self.settings.models.gateway_port}"
        self.results: list[Result] = []

    def run(self) -> int:
        """Every check, printed as it finishes; returns how many need fixing (notes don't count)."""
        self.out("Qwen's self-test: each part used once, as Qwen uses it. The first run loads both models, so allow a "
                 "few minutes.")
        if self.core():
            self.contract()
            self.addressing()
            if not self.quick:
                self.model("brain", "Brain core (Qwen4)")
                self.dials()
                self.model("orchestrator", "Orchestration core (Glimmer)")
            self.speech()
            self.voice()
        self.lookups()
        self.workbench()
        self.mac()
        self.app()
        failures = [result for result in self.results if not result.ok and not result.optional]
        self.out("\nEverything Qwen uses works." if not failures else
                 f"\n{len(failures)} to fix (the FIX lines). Paste this whole output into the chat.")
        return len(failures)

    # The core and the app's view of it ----------------------------------------------------------------------------
    def core(self) -> bool:
        try:
            status = net.request("GET", f"{self.core_url}/api/health", timeout=5).status
        except net.NetError:
            status = 0
        return self.add("Qwen's core", status == 200, "answering" if status == 200 else "not running",
                        fix="Open the Qwen app (it runs the core), then run this again; the model checks need it.")

    def contract(self) -> None:
        name = "What the app reads"
        if self.models_swift is None or not self.models_swift.is_file():
            self.add(name, False, "the app's Models.swift isn't in ~/qwen-home/app", fix="Run Install.command again.",
                     optional=True)
            return
        structs = appcontract.load(self.models_swift)
        found: list[str] = []
        for path, kind in appcontract.APP_READS:
            response = self._core("GET", path)
            if response is None or response.status != 200:
                found.append(f"{path}: " + ("no answer" if response is None else
                                            f"answered {response.status} ({_error(response)})"))
                continue
            try:
                found += appcontract.problems(response.json(), kind, structs, path)
            except ValueError:
                found.append(f"{path}: the answer isn't JSON")
        self.add(name, not found, f"all {len(appcontract.APP_READS)} answers decode as the app expects" if not found
                 else f"{len(found)} field(s) the app can't read, so its panel won't update",
                 fix="Paste these lines into the chat.", notes=found[:15])

    def addressing(self) -> None:
        name = "Who Qwen answers"
        wrong: list[str] = []
        for text, wanted in ADDRESSED.items():
            answer = self._core("POST", "/api/addressed", body={"text": text})
            try:
                got = bool(answer.json()["for_qwen"]) if answer is not None and answer.status == 200 else None
            except (ValueError, KeyError, TypeError):
                got = None
            if got is None:
                self.add(name, False, "the core didn't say", fix="Run Install.command again, then open Qwen.")
                return
            if got != wanted:
                wrong.append(f'"{text}" would be {"answered" if got else "ignored"}')
        self.add(name, not wrong, 'its name at the start of a sentence ("Qwen, ...", "Hey Gwen, ..."), and nothing '
                 "else" if not wrong else f"{len(wrong)} sentence(s) judged wrongly", fix="Paste this into the chat.",
                 notes=wrong)

    def model(self, role: str, title: str) -> None:
        self.progress(f"{title}: asking it a question (loading it first can take a minute; behind a running project, "
                      "longer)")
        began, log = self._clock(), f"~/qwen-home/data/logs/model-{role}.log"
        body: dict[str, Any] = {"model": role, "max_tokens": 400, "messages": [
            {"role": "user", "content": "This is Qwen's self-test. Answer with one word: ready."}]}
        if role == "orchestrator":  # its usual high effort spends the test's tokens thinking
            body["reasoning_effort"] = "low"
        try:
            response = net.post_json(f"{self.gateway_url}/v1/chat/completions", body, timeout=900,
                                     headers={"X-Qwen-Purpose": "self-test"})
        except net.NetError as exc:
            if exc.timeout:
                self.add(title, False, "no answer within 15 minutes", fix=f"See {log}; Activity Monitor shows whether "
                                                                         "memory ran short.")
            else:
                self.add(title, False, f"the model gateway isn't answering ({exc})",
                         fix="Open the Qwen app; the gateway is part of its core.")
            return
        seconds = self._clock() - began
        if response.status != 200:
            self.add(title, False, f"answered {response.status}: {_error(response)}", fix=f"See {log}.")
            return
        try:
            data = response.json()
        except ValueError:
            self.add(title, False, "answered with something that isn't JSON", fix=f"See {log}.")
            return
        message = ((data.get("choices") or [{}])[0] or {}).get("message") or {}
        text = " ".join(str(message.get("content") or "").split())
        thinking = str(message.get("reasoning_content") or "").strip()
        tokens = (data.get("usage") or {}).get("completion_tokens") or 0
        if not (text or thinking or tokens):
            self.add(title, False, "answered with nothing in it", fix=f"See {log}.", notes=[json.dumps(data)[:300]])
            return
        said = f'"{text[:50]}"' if text else "(still thinking when the test stopped it, which is fine)"
        self.add(title, True, f"answered in {_seconds(seconds)} on {self.engine(role)}: {said}")

    def dials(self) -> None:
        """Whether the Customize sliders reach the real brain (decision 39): one question, asked with Length all the
        way to Brief and then all the way to Thorough, in the prompt the brain itself is given, should get the shorter
        answer at Brief. Only the real model can show that the words it's given change how it talks."""
        name = "The Customize sliders, on Qwen4"
        self.progress(f"{name}: asking it one question at opposite settings")
        persona = prompts.BRAIN.format(name="Qwen", personality=DEFAULT_PERSONA["personality"],
                                       style=DEFAULT_PERSONA["reply_style"])
        said: dict[str, str] = {}
        for end, value in (("Brief", -1.0), ("Thorough", 1.0)):
            system = prompts.with_traits(persona, traits.lines(traits.clean({"length": value})))
            body = {"model": "brain", "max_tokens": 500, "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": "Why does the moon look bigger near the horizon?"}]}
            try:
                response = net.post_json(f"{self.gateway_url}/v1/chat/completions", body, timeout=900,
                                         headers={"X-Qwen-Purpose": "self-test"})
                data = response.json() if response.status == 200 else None
            except net.NetError as exc:
                self.add(name, False, f"the model gateway isn't answering ({exc})",
                         fix="Open the Qwen app; the gateway is part of its core.")
                return
            except ValueError:
                data = None
            if data is None:
                self.add(name, False, f"answered {response.status}: {_error(response)}",
                         fix="See ~/qwen-home/data/logs/model-brain.log.")
                return
            message = ((data.get("choices") or [{}])[0] or {}).get("message") or {}
            said[end] = " ".join(str(message.get("content") or "").split())
        brief, thorough = len(said["Brief"].split()), len(said["Thorough"].split())
        ok = 0 < brief < thorough
        self.add(name, ok, f"{brief} words at Brief, {thorough} at Thorough"
                 + ("" if ok else ": the slider didn't change the answer"), fix="Paste these lines into the chat.",
                 notes=[] if ok else [f'Brief: "{said["Brief"][:200]}"', f'Thorough: "{said["Thorough"][:200]}"'])

    def engine(self, role: str) -> str:
        response = self._core("GET", "/api/summary")
        try:
            roles = response.json()["models"]["roles"] if response is not None and response.status == 200 else {}
        except (ValueError, KeyError, TypeError):
            roles = {}
        return str((roles.get(role) or {}).get("engine") or "its engine")

    def speech(self) -> None:
        port = self.settings.voice.speech_server_port
        try:
            answer = net.request("GET", f"http://127.0.0.1:{port}/health", timeout=3)
            ok = answer.status == 200 and (answer.json() or {}).get("status") == "ok"
        except (net.NetError, ValueError, AttributeError):
            ok = False
        self.add("Speech on the Neural Engine", ok, "speech-server answers" if ok else "speech-server isn't answering",
                 fix="Speech falls back to the GPU meanwhile; ~/qwen-home/data/logs/speech-server.log says why.",
                 optional=True)

    def voice(self) -> None:
        name = "Qwen's voice"
        active = self._core("GET", "/api/personas")
        try:
            slug = str(active.json()["active"]) if active is not None and active.status == 200 else "qwen"
        except (ValueError, KeyError, TypeError):
            slug = "qwen"
        self.progress(f"{name}: making a sample (the first time, the voice loads)")
        sample = self._core("GET", f"/api/personas/{quote(slug)}/preview?text={quote(SAMPLE)}", timeout=180)
        if sample is None or sample.status != 200:
            self.add(name, False, "no sample: " + ("the core didn't answer" if sample is None else _error(sample)),
                     fix="~/qwen-home/data/logs/app-core.log says why; paste its last lines into the chat.")
            return
        stats = _wav_stats(sample.body)
        if stats is None or stats[0] < 0.3 or stats[2] < 0.01:
            what = "it isn't audio Qwen can read" if stats is None else f"{stats[0]:.1f} s of silence"
            self.add(name, False, f"the speech engine made {what}", fix="Paste this into the chat; "
                     "~/qwen-home/data/logs/speech-server.log may say why.")
            return
        seconds, rate, peak = stats
        self.add(name, True, f"{seconds:.1f} s of speech at {rate} Hz, peak {20 * math.log10(peak):.0f} dB")
        summary = self._core("GET", "/api/summary")
        try:
            problem = ((summary.json() or {}).get("voice") or {}).get("problem") if summary is not None else ""
        except ValueError:
            problem = ""
        if problem:  # the persona's voice isn't one speech-server has, so it speaks in the default one
            self.add("The persona's own voice", False, str(problem), fix="Pick another built-in voice for this "
                     "persona in the Personas tab.", optional=True)
        self.recognition(slug)
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "qwen-voice.wav"
            path.write_bytes(sample.body)
            device = _output_device(self._run)
            self.progress(f"This Mac's speakers: playing the sample on {device}, without the app")
            played = self._run(["afplay", str(path)], timeout=60)
        self.add("This Mac's speakers", played.ok, f'played it on {device}: you should have heard "{SAMPLE}"'
                 if played.ok else played.last_line() or "afplay couldn't play it",
                 fix="Check the output device and volume in System Settings > Sound.", optional=True)
        self.app_voice()

    def recognition(self, slug: str) -> None:
        """Recognition on clean speech: Qwen says a known sentence, and the recognizer your words go through hears it.
        If it gets this right, words it gets wrong when you talk come from the microphone, the room, or distance."""
        name = "Speech recognition (Qwen's own voice, through the recognizer)"
        sample = self._core("GET", f"/api/personas/{quote(slug)}/preview?text={quote(HEARD)}", timeout=180)
        answer = None if sample is None or sample.status != 200 else self._core(
            "POST", "/api/transcribe", raw=sample.body, kind="audio/wav", timeout=90)
        if answer is None or answer.status != 200:
            why = "the recognizer isn't installed" if answer is not None and answer.status == 503 else "no answer"
            self.add(name, False, why, fix="Run the installer again.", optional=answer is not None and
                     answer.status == 503)
            return
        try:
            heard = str(answer.json().get("text") or "")
        except ValueError:
            heard = ""
        right = _word_accuracy(HEARD, heard)
        detail = f'{right:.0%} of the words right ("{heard[:70]}")'
        self.add(name, right >= 0.85, detail + ("; so words it misses when you talk come from the microphone, the "
                                                "room, or distance" if right >= 0.85 else ""),
                 fix="The recognizer mishears even clean speech: paste this into the chat.")
        self.own_name(slug)

    def own_name(self, slug: str) -> None:
        """How the voice says "Qwen" (its dictionary, voice/lexicon.py), and how recognition hears it said."""
        found = lexicon.dictionaries(self.speech_cache)
        taught = [path for path in found if "qwen" in json.loads(path.read_text(encoding="utf-8"))]
        if taught:
            self.add("Saying its own name", True, "in speech-swift's dictionary, as one syllable (kwen)")
        else:  # the spoken spelling carries it (voice/lexicon.py): what matters is the next check, heard back
            self.add("Saying its own name", False, "not in speech-swift's dictionary, so the voice says its spoken "
                     "spelling instead" if found else "speech-swift's dictionary isn't downloaded yet, so the voice "
                     "says its spoken spelling", fix="Nothing, if the next line is ok; otherwise run `qwenbot voice "
                     "name`.", optional=True)
        name = "Hearing its own name (said in Qwen's voice)"
        sample = self._core("GET", f"/api/personas/{quote(slug)}/preview?text={quote(NAME_LINE)}", timeout=180)
        answer = None if sample is None or sample.status != 200 else self._core(
            "POST", "/api/transcribe", raw=sample.body, kind="audio/wav", timeout=90)
        try:
            heard = str(answer.json().get("text") or "") if answer is not None and answer.status == 200 else ""
            judged = self._core("POST", "/api/addressed", body={"text": heard}) if heard else None
            counts = bool(judged is not None and judged.status == 200 and judged.json().get("for_qwen"))
        except ValueError:
            heard, counts = "", False
        if not heard:
            self.add(name, False, "nothing came back from the recognizer", fix="Run Install.command again.",
                     optional=True)
            return
        self.add(name, counts, f'recognition heard "{heard[:60]}", which ' + ("counts as its name" if counts else
                 "doesn't count as its name"), fix="Run `qwenbot voice name`: it tries spellings in Qwen's voice and "
                 "keeps the one heard as its name. Then quit and reopen Qwen, and run this again.")

    def app_voice(self) -> None:
        """The core sends the app a sentence, as it does every reply; the app's log says whether it played."""
        name = "Qwen speaking through the app"
        log = self.home.logs / "app.log"
        before = log.stat().st_size if log.exists() else 0
        answer = self._core("POST", "/api/speak", body={"text": APP_LINE})
        try:
            queued = answer is not None and answer.status == 200 and bool(answer.json().get("queued"))
            why = answer.json().get("why") if answer is not None and answer.status == 200 else None
        except ValueError:
            queued, why = False, None
        if not queued:
            self.add(name, False, why or "the core wouldn't send it", fix="Open the Qwen app (it connects at once), "
                                                                          "then run this again.")
            return
        self.progress(f'{name}: you should hear Qwen say "{APP_LINE}"')
        deadline, lines = self._clock() + 45, []
        while self._clock() < deadline:
            self._sleep(1)
            lines = _new_lines(log, before)
            played = [line for line in lines if "audio: played sentence" in line]
            failed = [line for line in lines if "audio:" in line and any(word in line for word in FAILED)]
            if played or failed:
                self.add(name, not failed, "the app played it" if not failed else "the app couldn't play it",
                         fix="Paste these lines into the chat.", notes=[] if not failed else failed[-6:])
                return
        self.add(name, False, "the app didn't say it played it within 45 seconds", fix="Paste these lines into "
                 "the chat.", notes=lines[-8:] or ["The app wrote nothing to ~/qwen-home/data/logs/app.log (an app "
                                                   "built before this update doesn't keep that log)."])

    # The web ------------------------------------------------------------------------------------------------------
    def lookups(self) -> None:
        """Weather, scores, and search as the brain asks for them, then a page drawn by JavaScript (Obscura)."""
        name = "Looking things up (weather, scores, the web)"
        self.progress(f"{name}: asking Open-Meteo, ESPN, and SearXNG")
        weather = self.lookup.weather("New York, NY")
        scores = self.lookup.scores(league="nfl")
        found = self.lookup.search("weather forecast")
        broken = [what for what, ok in (("weather (Open-Meteo)", "°" in weather),
                                        ("scores (ESPN)", "ESPN" in scores or scores.startswith("No nfl games")),
                                        ("search (SearXNG)", found.startswith("- "))) if not ok]
        self.add(name, not broken, "Open-Meteo, ESPN, and SearXNG all answered" if not broken else
                 "no answer from " + ", ".join(broken), fix="Check the Mac is online; for search, run `docker start "
                 "qwen-searxng`.", notes=[] if not broken else [line[:160] for line in (weather, scores, found)])
        obscura = getattr(self.lookup, "obscura", "")
        if not obscura:
            self.add("Pages drawn by JavaScript (Obscura)", False, "not installed", fix="Run the installer again; "
                     "ordinary pages are read without it.", optional=True)
            return
        done = self._run([obscura, "fetch", "https://example.com", "--dump", "text", "--quiet"], timeout=60)
        page = done.out.lower()  # example.com's own words; its page has changed over the years
        rendered = done.ok and any(words in page for words in ("example domain", "documentation examples",
                                                                  "learn more"))
        self.add("Pages drawn by JavaScript (Obscura)", rendered,
                 "rendered a test page" if rendered else done.last_line() or
                 "no page came back", fix="Paste this into the chat; ordinary pages are read without it.",
                 optional=True)

    # The workbench ------------------------------------------------------------------------------------------------
    def workbench(self) -> None:
        colima = self._run([which("colima") or "colima", "status"], timeout=30)
        if not self.add("Colima (Docker, where NOCA's sandboxes run)", colima.ok, "running" if colima.ok else
                        colima.last_line() or "not running", fix="Run `colima start`, then run this again."):
            return
        vm = self.settings.noca.workbench_vm
        if not vm:
            self.add("Workbench VM", False, "not set up", fix="Run `qwenbot noca setup`.")
            return
        info = self.targets.vm_info(vm)
        if info.get("state") != "running":
            problem = f" ({info['problem']})" if info.get("problem") else ""
            self.add("Workbench VM", False, f"{vm} is {info.get('state')}{problem}",
                     fix="Start it from the Devices tab, or run `qwenbot noca setup`, then run this again.")
            return
        self.add("Workbench VM", True, f"{vm} is running, with {_size(self.targets.size(vm))}")
        state = self.noca.services_state(vm)
        detail = {"degraded": "degraded: desktop capture is off, and the terminal Qwen uses works"}.get(state, state)
        if not self.add("NOCA's services on the workbench", state in UP, detail or "state unknown",
                        fix="Run `qwenbot noca setup`; it starts them."):
            return
        self.lite(vm)
        sandbox = self.settings.noca.workbench_sandbox
        probe = self.noca.call("router", "probe", sandbox, check=False, timeout=120)
        self.add("NOCA's router, from the sandbox", probe.ok, probe.last_line() or ("reachable" if probe.ok else
                                                                                    "no answer"),
                 fix="Only NOCA's own screen tasks use it; Qwen's coder doesn't.", optional=True)

    def lite(self, vm: str) -> None:
        """A command, a file, delivery, and a long command, through NOCA Lite as the coder sends them."""
        transport = LiteTransport(self.noca, self.settings.noca.workbench_sandbox)
        name = "A command in the workbench, through NOCA"
        try:
            response = transport.request("terminal", "POST", "/command/execute",
                                         {"command": f"mkdir -p {FOLDER} && echo qwen-selftest-ok && uname -sm && "
                                                     "whoami", "timeout": 60, "working_directory": SCRATCH},
                                         timeout=90)
            code, output = _command_result(response)
        except FAILURES as exc:
            self.add(name, False, str(exc), fix="Paste this into the chat.", notes=getattr(exc, "__notes__", ()))
            return
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        ok = code == 0 and "qwen-selftest-ok" in lines
        if ok:
            after = lines[lines.index("qwen-selftest-ok") + 1:] + ["?", "?"]  # stderr, if any, comes after these
            where = f"ran as {after[1]} on {after[0]}"
        else:
            where = f"exit {code}: {output[-200:]!r}"
        self.add(name, ok, where, fix="Paste this into the chat.",
                 notes=_unexpected(response.body, ("output", "return_code"), "NOCA's command answer"))
        if not ok:
            return
        try:
            self.files(transport, vm)
            self.tools(transport)
            if not self.quick:
                self.builds(transport)
                self.long_command(transport)
        finally:
            try:
                transport.request("terminal", "POST", "/command/execute",
                                  {"command": f"rm -rf {FOLDER}", "timeout": 30, "working_directory": SCRATCH},
                                  timeout=60)
            except FAILURES:
                pass

    def tools(self, transport: LiteTransport) -> None:
        """The coding tools the coder relies on (decision 29), looked for as the coder would."""
        name = "The workbench's coding tools"
        listing = " ".join(TOOLS)
        try:
            response = transport.request("terminal", "POST", "/command/execute", {
                "command": f"for tool in {listing}; do command -v $tool >/dev/null || echo missing-$tool; done; "
                           "echo tools-checked", "timeout": 60, "working_directory": SCRATCH}, timeout=90)
            _, output = _command_result(response)
        except FAILURES as exc:
            self.add(name, False, str(exc), fix="Paste this into the chat.")
            return
        missing = [word[len("missing-"):] for word in output.split() if word.startswith("missing-")]
        if "tools-checked" not in output:
            self.add(name, False, "the check didn't finish", fix="Paste this into the chat.")
            return
        self.add(name, not missing, "all there: " + ", ".join(TOOLS) if not missing else
                 "missing " + ", ".join(missing), fix="Run `qwenbot noca equip`.")

    def builds(self, transport: LiteTransport) -> None:
        """Whether the coder can build and test in the workbench (decision 44): a small project in Python, Node, Go,
        Rust, and Java, each made and tested there as the coder would, and Docker used without sudo."""
        name = "Building and testing in the workbench"
        self.progress(f"{name}: a small project in each language (a minute or two)")
        try:
            response = transport.request("terminal", "POST", "/command/execute",
                                         {"command": BUILD_CHECK, "timeout": 540, "working_directory": SCRATCH},
                                         timeout=570)
            _, output = _command_result(response)
        except FAILURES as exc:
            self.add(name, False, str(exc), fix="Paste this into the chat.")
            return
        if "builds-checked" not in output:
            self.add(name, False, f"the check didn't finish: {output[-200:]!r}", fix="Paste this into the chat.")
            return
        passed = {word[:-3] for word in output.split() if word.endswith("-ok")}
        failing = [label for key, label in BUILDS.items() if key not in passed]
        node = next((line.split()[1] for line in output.splitlines()
                     if line.startswith("node-version ") and len(line.split()) > 1), "")
        names = [f"Node {node}" if label == "Node" and node else label for label in BUILDS.values()]
        docker = next((line[len("docker-said "):].strip() for line in output.splitlines()
                       if line.startswith("docker-said ")), "")
        detail = (", ".join(names[:-1]) + f", and {names[-1]} each built and tested a small project" if not failing
                  else ", ".join(failing) + " didn't build or test" + (f" (Docker said: {docker[:120]})"
                                                                         if "Docker" in failing and docker else ""))
        self.add(name, not failing, detail, fix="Run `qwenbot noca equip`, which installs what's missing, then this "
                                                "again.")

    def files(self, transport: LiteTransport, vm: str) -> None:
        folder = f"{SCRATCH}/{FOLDER}"
        text = f"Qwen's self-test {secrets.token_hex(6)}\n"
        name = "Files in the workbench (written, then read back)"
        try:
            work = Workspace(transport, folder, command_timeout=60)
            work.write("check.txt", text)
            raw = transport.request("terminal", "POST", "/file/read", {"path": f"{folder}/check.txt"}, timeout=60)
            back = work.read("check.txt")
        except FAILURES as exc:
            self.add(name, False, str(exc), fix="Paste this into the chat.", notes=getattr(exc, "__notes__", ()))
            return
        body = raw.body if isinstance(raw.body, dict) else {}
        direct = str(body.get("content", body.get("output")) or "").strip() == text.strip()
        how = "" if direct else " (through cat: NOCA's /file/read answer wasn't one Qwen recognises)"
        self.add(name, back.strip() == text.strip(), "the same text came back" + how, fix="Paste this into the chat.",
                 notes=[] if direct else _unexpected(raw.body, ("content",), "NOCA's /file/read answer", always=True))
        with tempfile.TemporaryDirectory() as scratch:
            local = Path(scratch) / "check.txt"
            moved = self.targets.multipass("transfer", f"{vm}:{folder}/check.txt", str(local), timeout=120)
            same = moved.ok and local.is_file() and local.read_text().strip() == text.strip()
            self.add("Copying from the workbench to the Mac (delivery)", same, "multipass transfer brought the file "
                     "over" if same else moved.last_line() or "the file didn't arrive",
                     fix="Delivering finished projects uses this; paste this into the chat.")

    def long_command(self, transport: LiteTransport) -> None:
        """The asynchronous path, for commands over 9.5 minutes: started, then polled until it says it finished."""
        name = "A long command (run in the background, then polled)"
        try:
            started = transport.request("terminal", "POST", "/command/execute-async",
                                        {"command": "sleep 2; echo qwen-async-ok", "timeout": 60,
                                         "working_directory": f"{SCRATCH}/{FOLDER}"}, timeout=60)
            operation = _field(started.body, "operation_id")
            if not operation:
                self.add(name, False, f"NOCA started it without an operation id (status {started.status})",
                         fix="Paste this into the chat.",
                         notes=_unexpected(started.body, ("operation_id",), "NOCA's answer", always=True))
                return
            deadline, last = self._clock() + 90, None
            while self._clock() < deadline:
                self._sleep(1.5)
                last = transport.request("terminal", "GET", f"/operation/{operation}", timeout=60)
                state = str(_field(last.body, "status") or "").lower()
                if state in FINISHED:
                    code, output = _command_result(LiteResponse(last.status, _field(last.body, "result") or last.body))
                    ok = code == 0 and "qwen-async-ok" in output
                    self.add(name, ok, f"it finished ({state})" if ok else f"{state}, exit {code}: {output[-200:]!r}",
                             fix="Paste this into the chat.",
                             notes=[] if ok else _unexpected(last.body, ("status", "result"), "the last poll",
                                                             always=True))
                    return
        except FAILURES as exc:
            self.add(name, False, str(exc), fix="Paste this into the chat.", notes=getattr(exc, "__notes__", ()))
            return
        self.add(name, False, "it never said it finished in a way Qwen recognises, so a long build would wait forever",
                 fix="Paste this into the chat.",
                 notes=_unexpected(last.body if last is not None else None, ("status",), "the last poll", always=True))

    # The Mac ------------------------------------------------------------------------------------------------------
    def mac(self) -> None:
        target = self.settings.noca.mac_target
        if not target:
            self.add("This Mac, as a NOCA target", False, "not set up", fix="Run `qwenbot noca setup`.", optional=True)
            return
        state = self.noca.services_state(target)
        self.add("This Mac, as a NOCA target", True, f"services {state or 'state unknown'}"
                 + ("" if state in UP else "; Qwen starts them when you approve a command on the Mac"), optional=True)

    def app(self) -> None:
        running = self._run(["pgrep", "-x", "Qwen"], timeout=10).ok
        self.add("The Qwen app", running, "running" if running else "not running",
                 fix="Open ~/Applications/Qwen.app.", optional=True)

    # Output and helpers -------------------------------------------------------------------------------------------
    def add(self, name: str, ok: bool, detail: str, *, fix: str = "", optional: bool = False,
            notes: Iterable[str] = ()) -> bool:
        self.results.append(Result(name, ok, detail, optional))
        mark = "ok  " if ok else "note" if optional else "FIX "
        self.out(f"  {mark} {name}: {detail}")
        if not ok and fix:
            self.out(f"         -> {fix}")
        for note in notes:
            for line in str(note).splitlines():
                self.out(f"         {line}")
        return ok

    def progress(self, text: str) -> None:
        self.out(f"  ...  {text}")

    def _core(self, method: str, path: str, *, body: dict[str, Any] | None = None, raw: bytes | None = None,
              kind: str = "", timeout: float = 60) -> net.HttpResponse | None:
        headers = {"X-Qwen-Token": self.home.token()}
        if body is not None:
            headers["Content-Type"] = "application/json"
            raw = json.dumps(body).encode()
        elif raw is not None:
            headers["Content-Type"] = kind or "application/octet-stream"
        try:
            return net.request(method, self.core_url + path, timeout=timeout, headers=headers, body=raw)
        except net.NetError:
            return None


def _port(home: Home, settings: Any) -> int:
    try:
        return int(home.port_file.read_text().strip())
    except (OSError, ValueError):
        return int(settings.port)


def _models_swift(home: Home) -> Path | None:
    relative = Path("macos") / "Qwen" / "Sources" / "QwenKit" / "Models.swift"
    for root in (home.root / "app", Path(__file__).resolve().parents[2]):
        if (root / relative).is_file():
            return root / relative
    return None


def _error(response: net.HttpResponse) -> str:
    try:
        error = response.json().get("error")
    except (ValueError, AttributeError):
        return response.body[:120].decode("utf-8", "replace")
    if isinstance(error, dict):
        return str(error.get("message") or error)
    return str(error or response.body[:120].decode("utf-8", "replace"))


def _size(size: dict[str, int | None]) -> str:
    def gb(value: int | None) -> str:
        return f"{value / GIB:.0f} GB" if value else "? GB"

    return f"{size.get('cpus') or '?'} CPUs, {gb(size.get('memory'))} of memory, {gb(size.get('disk'))} of disk"


def _word_accuracy(expected: str, heard: str) -> float:
    """How many of ``expected``'s words ``heard`` got right: one less the word error rate (edit distance)."""
    want, got = re.findall(r"[a-z']+", expected.lower()), re.findall(r"[a-z']+", heard.lower())
    previous = list(range(len(got) + 1))
    for row, word in enumerate(want, 1):
        current = [row]
        for column, other in enumerate(got, 1):
            current.append(min(previous[column] + 1, current[column - 1] + 1, previous[column - 1] + (word != other)))
        previous = current
    return max(0.0, 1.0 - previous[-1] / max(1, len(want)))


def _seconds(value: float) -> str:
    return f"{value:.1f} s" if value < 10 else f"{value:.0f} s"


def _wav_stats(data: bytes) -> tuple[float, int, float] | None:
    """A WAV's length in seconds, its rate, and its peak (0 to 1); None when it isn't 16-bit or float WAV."""
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return None
    offset, form = 12, None
    while offset + 8 <= len(data):
        name, size = data[offset:offset + 4], int.from_bytes(data[offset + 4:offset + 8], "little")
        start = offset + 8
        if name == b"fmt " and size >= 16:
            code, channels, rate = struct.unpack_from("<HHI", data, start)
            form = (code, max(1, channels), rate, struct.unpack_from("<H", data, start + 14)[0])
        elif name == b"data" and form is not None:
            code, channels, rate, bits = form
            body = data[start:start + size]
            if bits == 16 and code in (1, 0xFFFE):
                samples, scale = array("h"), 32768.0
            elif bits == 32 and code in (3, 0xFFFE):
                samples, scale = array("f"), 1.0
            else:
                return None
            samples.frombytes(body[:len(body) - len(body) % samples.itemsize])
            if sys.byteorder == "big":
                samples.byteswap()
            peak = max((abs(value) for value in samples), default=0) / scale
            return (len(samples) / channels / rate if rate else 0.0), int(rate), float(peak)
        offset = start + size + size % 2
    return None


def _output_device(run_command: Callable[..., Done]) -> str:
    """The Mac's default output device, by name, from system_profiler."""
    done = run_command(["system_profiler", "SPAudioDataType", "-json"], timeout=60)
    try:
        groups = json.loads(done.out).get("SPAudioDataType") or [] if done.ok else []
    except ValueError:
        groups = []
    for group in groups:
        for device in (group.get("_items") or []) if isinstance(group, dict) else []:
            if isinstance(device, dict) and device.get("coreaudio_default_audio_output_device") == "spaudio_yes":
                return str(device.get("_name") or "the default output")
    return "the default output"


def _new_lines(log: Path, offset: int) -> list[str]:
    """The lines a log gained after ``offset`` bytes."""
    try:
        with open(log, "rb") as handle:
            handle.seek(offset)
            return [line.strip() for line in handle.read().decode("utf-8", "replace").splitlines() if line.strip()]
    except OSError:
        return []


def _unexpected(body: Any, keys: tuple[str, ...], what: str, *, always: bool = False) -> list[str]:
    """A note showing ``body`` when it lacks ``keys`` (or ``always``), for fixing Qwen against NOCA's real answers."""
    have = set(body) if isinstance(body, dict) else set()
    if not always and all(key in have for key in keys):
        return []
    shown = json.dumps(body, default=str)[:300]
    return [f"{what} had {sorted(have) if have else type(body).__name__}: {shown}"]
