"""Live mode (decision 55): a full-duplex front for the conversation, the way GPT-Live works.

GPT-Live is two parts: a voice model that listens and talks at once, and a backend model it hands anything needing
reasoning or tools to; the voice model can only delegate or end the call. Live mode does the same on this Mac:
NVIDIA's Nemotron VoiceChat 11B, run by speech-swift's ``speech voice-chat`` (its own microphone and speakers, with
Apple's echo cancellation, as one AVAudioEngine), holds the conversation, and through an MCP server
(``qwenbot live-tools``, two tools) it asks Qwen's brain, which looks things up, remembers, and starts projects as
it always does, or ends the call. Qwen's own audio stream steps aside while it runs (voice/stream.py).

What it gives up, for now: VoiceChat speaks in its own voice (no persona's), English only, and takes a few seconds
for a delegated question; the 11B model needs about 9 GB more memory while it runs. It's off until asked for ("go
live", ``qwenbot live on``) and ends with "goodbye", a tap on the orb, ``qwenbot live off``, or after
live.max_minutes.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import threading
import time
import unicodedata
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .home import Home
from .util.fsutil import write_atomic
from .util.procs import which

log = logging.getLogger(__name__)

TOOLS = ("ask_qwen", "end_call")  # VoiceChat shows the model at most five
CHECK_SECONDS = 30  # how long `speech voice-chat --help` may take, to tell whether this speech-swift has it
RECHECK_SECONDS = 300  # a failed check is tried again after this long (the owner may have upgraded)
_PUNCTUATION = {"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": " - ",
                "\u2026": "...", "\u00b0": " degrees", "\u00a0": " "}


def ascii_text(text: str, limit: int = 0) -> str:
    """VoiceChat takes ASCII only, in its prompt and in tool results: curly quotes and dashes become plain ones,
    accents are dropped, and anything else that isn't ASCII goes; ``limit`` cuts at a word."""
    for fancy, plain in _PUNCTUATION.items():
        text = text.replace(fancy, plain)
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    text = " ".join(text.split())
    if limit and len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0].rstrip(",;:") + "..."
    return text


class LiveMode:
    """Starts, watches, and stops ``speech voice-chat`` for Live mode."""

    def __init__(self, home: Home, settings: Callable[[], Any], *,
                 persona: Callable[[], tuple[str, str, str]] = lambda: ("Qwen", "", ""),
                 busy: Callable[[], bool] = lambda: False, qwenbot: str = "",
                 popen: Callable[..., Any] = subprocess.Popen, run: Callable[..., Any] = subprocess.run,
                 find: Callable[[str], str | None] = which, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.home, self._settings, self._persona, self._busy = home, settings, persona, busy
        self._qwenbot = qwenbot or self._own_command()
        self._popen, self._run, self._find, self._clock, self._sleep = popen, run, find, clock, sleep
        self._lock = threading.Lock()
        self._process: Any = None
        self._started_at = 0.0
        self._starting = False
        self._generation = 0  # stop() moves it on, so a start still waiting for quiet doesn't happen after all
        self._checked: tuple[float, str] | None = None  # when readiness was last checked, and what was missing
        self.last_problem = ""

    # Readiness -------------------------------------------------------------------------------------------------
    def command(self) -> str | None:
        return self._find(str(self._settings().live.command))

    def ready(self) -> str:
        """Empty when Live mode can start; otherwise what's missing, as a sentence for the owner."""
        path = self.command()
        if path is None:
            return "Live mode needs speech-swift's speech command; the installer adds it (brew install speech)."
        now = self._clock()
        if self._checked is not None and (not self._checked[1] or now - self._checked[0] < RECHECK_SECONDS):
            return self._checked[1]
        try:
            done = self._run([path, "voice-chat", "--help"], capture_output=True, text=True, timeout=CHECK_SECONDS)
            told = f"{done.stdout or ''}{done.stderr or ''}"
            problem = "" if "--mcp-config" in told else (
                "Live mode needs a newer speech-swift (brew upgrade speech): this one's voice-chat can't use tools.")
        except (OSError, subprocess.SubprocessError) as exc:
            problem = f"speech voice-chat didn't start ({exc})."
        self._checked = (now, problem)
        return problem

    # Running ---------------------------------------------------------------------------------------------------
    def active(self) -> bool:
        with self._lock:
            return self._running()

    def starting(self) -> bool:
        with self._lock:
            return self._starting

    def start(self) -> str:
        """Start Live mode once nothing of Qwen's own voice plays, so the brain's "okay, going live" is heard
        first. Returns a sentence for the brain (or the owner) about what happens."""
        with self._lock:
            if self._running() or self._starting:
                return "Live mode is already on."
        problem = self.ready()
        if problem:
            return problem
        with self._lock:
            self._starting, generation = True, self._generation
        threading.Thread(target=self._start_when_quiet, args=(generation,), name="live-start", daemon=True).start()
        return ("Live mode starts as soon as this is said: a new voice that listens while it talks. Say goodbye "
                "to it, or tap the orb, to come back.")

    def stop(self, *, after: float = 0.0) -> bool:
        """End Live mode (after ``after`` seconds, so a goodbye is heard); whether it was on."""
        if after > 0:
            was = self.active() or self.starting()
            threading.Thread(target=lambda: (self._sleep(after), self.stop()), name="live-stop", daemon=True).start()
            return was
        with self._lock:
            process, self._process = self._process, None
            was_starting, self._starting = self._starting, False
            self._generation += 1
        if process is None or process.poll() is not None:
            return was_starting
        try:
            process.terminate()
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        except OSError:
            pass
        log.info("Live mode is off.")
        return True

    def status(self) -> dict[str, Any]:
        problem = self.ready()
        return {"active": self.active(), "starting": self.starting(), "ready": not problem,
                "problem": problem or self.last_problem, "log": str(self.home.log("live"))}

    def prompt(self) -> str:
        """VoiceChat's system prompt: who it is, and when to ask Qwen (ASCII, as VoiceChat requires)."""
        name, owner, personality = self._persona()
        owner = owner or "the owner"
        first = personality.split(". ")[0].strip().rstrip(".") if personality else ""
        parts = [f"You are {name}, {owner}'s assistant, on a live voice call with {owner}.",
                 f"{first}." if first else "",
                 "Talk the way people talk on a call: short, natural replies of a sentence or two.",
                 f"You don't know anything current or personal: {owner}'s projects, files, calendar, notes, or "
                 "memories, the news, the weather, prices, or any fact you aren't sure of. For any of that, and for "
                 f"anything to look up, remember, build, or do, call ask_qwen with {owner}'s request in their own "
                 "words, say a few words while you wait, then tell them the answer in your own words.",
                 f"When {owner} is done, or asks for the normal voice back, say a short goodbye and call end_call."]
        return ascii_text(" ".join(part for part in parts if part), limit=1500)

    # Inside ----------------------------------------------------------------------------------------------------
    def _running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def _start_when_quiet(self, generation: int) -> None:
        try:
            deadline = self._clock() + 15
            self._sleep(0.5)  # the reply that said it's starting is on its way to the speakers
            while self._busy() and self._clock() < deadline:
                self._sleep(0.2)
            with self._lock:
                if generation != self._generation:  # stopped while it waited
                    return
            self._launch()
        except Exception as exc:
            log.exception("Live mode couldn't start")
            self.last_problem = f"Live mode couldn't start: {exc}"
        finally:
            with self._lock:
                if generation == self._generation:
                    self._starting = False

    def _launch(self) -> None:
        settings = self._settings().live
        path = self.command()
        if path is None:
            raise RuntimeError("speech isn't installed")
        argv = [path, "voice-chat", "--plain", "--model", str(settings.model), "--system-prompt", self.prompt(),
                "--mcp-config", str(self._mcp_config()), "--mcp-write-policy", "allow",
                "--mcp-timeout-seconds", str(int(settings.tool_timeout_seconds))]
        log_path = self.home.log("live")
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "ab") as out:
            process = self._popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                  start_new_session=True)
        with self._lock:
            self._process, self._started_at, self.last_problem = process, self._clock(), ""
        log.info("Live mode is on: speech voice-chat (pid %s); its output goes to %s.", getattr(process, "pid", "?"),
                 log_path)
        threading.Thread(target=self._watch, args=(process,), name="live-watch", daemon=True).start()

    def _watch(self, process: Any) -> None:
        """Until it ends: past live.max_minutes it's stopped; if it stops by itself with an error, the owner can
        find out why (the status, and the end of live.log)."""
        limit = float(self._settings().live.max_minutes) * 60.0
        while process.poll() is None:
            if self._clock() - self._started_at > limit:
                log.info("Live mode ran for its %g minutes; ending it.", limit / 60.0)
                self.stop()
                return
            self._sleep(1.0)
        code = process.poll()
        with self._lock:
            ours = self._process is process
            if ours:
                self._process = None
        if ours and code not in (0, None):
            self.last_problem = (f"Live mode stopped by itself (exit {code}); the end of {self.home.log('live')} "
                                 "says why.")
            log.warning("%s", self.last_problem)

    def _mcp_config(self) -> Path:
        """The tools speech voice-chat may give VoiceChat: Qwen's two, unless live.mcp_config names a file of the
        owner's own. The fields follow speech-swift's documented ones (a stdio server's command, args, and env, and
        the enabledTools VoiceChat sees); its child servers get only PATH, HOME, and a few others, so the home
        folder is passed explicitly."""
        own = str(self._settings().live.mcp_config or "").strip()
        if own:
            return Path(own).expanduser()
        path = self.home.config / "live-mcp.json"
        config = {"servers": {"qwen": {"command": self._qwenbot, "args": ["live-tools"],
                                       "env": {"QWEN_HOME": str(self.home.root)}, "enabledTools": list(TOOLS)}}}
        path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(path, json.dumps(config, indent=2) + "\n")
        return path

    @staticmethod
    def _own_command() -> str:
        beside = Path(sys.executable).with_name("qwenbot")
        return str(beside) if beside.exists() else (which("qwenbot") or "qwenbot")
