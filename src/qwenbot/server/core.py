"""The core process (``qwenbot serve``, which the Mac app runs as its child): every service, wired together.

    voice in/out (the app's audio stream) -> brain (Qwen4) -> tools: projects, approvals, personas, plugins
    runner -> orchestrator (Glimmer) -> coder (Cascade-3) -> workspace -> NOCA Lite -> workbench VM
    every model call -> the gateway -> the scheduler -> one llama-server per core

It also answers the audio stream's hooks (voice/stream.py, from the old project): ``transcriber``,
``converse_stream``, ``voice``, ``seconds_of``, ``lifecycle``, ``events``, ``announcer``, ``interrupted``, and
``conversation_over``.

How Qwen talks (decision 39): the active persona's sliders (personas.py), plus what Grow learned (grow.py), plus what
was asked for this conversation with Grow off, are its settings (``talk_values``). The brain gets them as prompt
lines through ``Talk``; the voice gets the pace as its speed and the volume as a gain on each sentence.
"""

from __future__ import annotations

import importlib.util
import io
import logging
import os
import pwd
import random
import threading
import time
import wave
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .. import power, settings as settings_module
from ..agents.brain import Brain
from ..agents.orchestrator import Orchestrator
from ..agents.workspace import LiteTransport, Workspace
from ..devices import Devices, key_from_authorization, key_from_cookie, login_allowed
from ..home import Home
from ..live import LiveMode
from ..voice.speechtext import for_speech
from ..lifecycle import Lifecycle
from ..models import catalog
from ..models.client import ModelClient
from ..models.gateway import Gateway
from ..models.memory import Observed
from ..models.scheduler import Scheduler, run_housekeeping
from ..models.server import EngineServer
from ..noca.cli import Noca
from ..noca.targets import Targets
from ..personas import Persona, PersonaError, Personas
from ..plugins.registry import Plugins
from ..activity import Activity, using
from ..agents.lookup import Lookup
from ..memory_review import Journal, Review
from ..rules import Facts, Rules
from .. import traits
from ..grow import Grow, Signal, signals as grow_signals, words_per_minute
from ..util.fsutil import read_json
from ..voice.neural import NeuralKokoro, NeuralTranscriber, SpeakerEmbedder, SpeechServer
from ..voice.tts import VoiceDesigner
from ..voice.turn import SmartTurn
from ..voice.address import Addressing
from ..voice.phrases import Phrases
from ..voice import lexicon
from ..voice.pronounce import Pronouncer
from ..voice.voiceid import VoiceID
from ..work.events import Event, EventFeed
from ..work.trail import Trail
from ..chat import ChatLog
from ..noca.desktop import Desktop
from ..work.gate import Gate
from ..work.runner import Runner
from ..work.store import Project, Store

log = logging.getLogger(__name__)


class Remote:
    """What http.Server asks about paired devices."""

    def __init__(self, core: Core) -> None:
        self.core = core

    def enabled(self) -> bool:
        return self.core.settings.remote.enabled

    def login_allowed(self, header: str | None) -> bool:
        return login_allowed(header, self.core.settings.remote.allowed_logins)

    def device(self, cookie: str | None, authorization: str | None) -> str | None:
        found = self.core.devices.check(key_from_cookie(cookie) or key_from_authorization(authorization))
        return found.name if found else None


class Talk:
    """How Qwen talks, for the brain: the active persona's settings, what the owner asks to change, and each turn for
    Grow to learn from."""

    def __init__(self, core: Core) -> None:
        self.core = core

    def lines(self) -> list[str]:
        return self.core.talk_lines()

    def adjust(self, word: str, count: int, lasting: bool) -> str:
        return self.core.adjust_talk(word, count, lasting)

    def observe(self, said: str, **turn: Any) -> None:
        self.core.observe_turn(said, **turn)

    def over(self) -> None:
        self.core.conversation_over()


LISTENING_SOUNDS = ("Uh-huh.", "Yeah.", "Right.", "Okay.")  # said softly while the owner thinks aloud (decision 50)
CUE_GAIN = 0.6  # how loud, against the persona's own speech


class Core:
    def __init__(self, home: Home | None = None, *, client: Any = None, servers: dict[str, Any] | None = None,
                 noca: Noca | None = None, transcriber: Any = "auto", speaker: Any = "auto") -> None:
        self.home = (home or Home()).ensure()
        if self.home.settings_file.exists():  # a setting added in an update shows up in the file to edit
            try:
                synced = settings_module.sync(self.home)
                if synced.changed:
                    log.info("Brought qwen.yaml up to date: added %s; removed %s; back to safer defaults: %s.",
                             ", ".join(synced.added) or "none", ", ".join(synced.removed) or "none",
                             ", ".join(synced.revised) or "none")
            except settings_module.SettingsError as exc:
                log.warning("%s", exc)
        self.settings = settings_module.load(self.home)
        if not self.home.settings_file.exists():
            settings_module.save(self.home, self.settings)
        self.stop_event = threading.Event()
        specs = catalog.specs(self.settings, self.home)
        self.specs = specs
        self.servers = servers or {role: EngineServer(spec, self.home.logs, self.home.data,
                                                      preference=self.settings.models.engine)
                                   for role, spec in specs.items()}
        self.scheduler = Scheduler(specs, self.servers, budget_gb=self.settings.models.budget_gb,
                                   observed=Observed(self.home.observed))
        self.gateway = Gateway(self.scheduler, specs, port=self.settings.models.gateway_port)
        self.client = client or ModelClient(self.gateway.url)
        self.store = Store(self.home.db)
        self.events = EventFeed()
        self.chat = ChatLog()  # the Chat tab's transcript: this session only, in memory (decision 41)
        self.events.listeners.append(self._chat_update)
        self.announcer = self.events
        self.gate = Gate(self.store, self.events, lambda: self.settings.noca.mac_approval)
        self.rules = Rules(self.home.rules_file)
        self.grow = Grow(self.home.data / "grow")  # what each persona learned (decision 39)
        self._volume = 1.0  # the active persona's loudness, as a gain on each sentence
        self.facts = Facts(self.home.memory_file)
        self.activity = Activity()
        self.phrases = Phrases(self.owner)  # Qwen's own quick lines, varied (voice/phrases.py)
        self.pronounce = Pronouncer(lambda: self.settings.voice.pronounce)  # text as the voice should say it
        self.resting_until = 0.0  # a break the owner asked for ("take five"): see rest()
        self.lookup = Lookup(self.settings.searxng_url)
        self.lookup.activity = self.activity
        self.journal = Journal(self.home.data / "conversations")
        self.review = Review(self.journal, self.facts, self.client, self.home.data / "memory-review.json",
                             nudge=self.review_nudge)
        self.noca = noca or Noca()
        self.targets = Targets(lambda: self.settings, self.home.noca_state, noca=self.noca)
        # The workspace window (decision 43): the workbench's desktop through a tunnel the core keeps open, and the
        # trail of what Qwen runs and writes there, in memory for this session only.
        self.desktop = Desktop(self.noca, self.home.logs, port=lambda: self.settings.noca.desktop_port,
                               address=lambda vm: str(self.targets.vm_info(vm).get("address") or ""))
        self.trail = Trail()
        self.events.listeners.append(self._trail_update)
        work = self.settings.work
        self.orchestrator = Orchestrator(self.client, self.store, self.gate, self.events,
                                         max_milestones=work.max_milestones, review_rounds=work.review_rounds,
                                         coder_turns=work.coder_turns, command_timeout=work.command_timeout,
                                         search=self._search, deliver=self._deliver, rules=self.rules.texts,
                                         lookup=self.lookup, activity=self.activity)
        self.runner = Runner(self.store, self.events, self.orchestrator, self.workspace_for,
                             low_battery=lambda: power.low_battery(self.settings.lifecycle.battery_floor_percent),
                             floor=lambda: self.settings.lifecycle.battery_floor_percent,
                             power=power.PowerAssertion(), gate=self.gate, mac_workspace_for=self.mac_workspace_for)
        self.runner.activity = self.activity  # Mac commands light the orb's Mac structure
        self.personas = Personas(self.home)
        for slug, changes in self.personas.sync().items():
            log.info("Brought the %s persona up to date: %s.", slug, "; ".join(changes))
        self.personas.seed()
        self._carry_over_dials()
        self.plugins = Plugins(self.home.mcp_file, self.home.logs, core_status=self.core_plugins)
        self.devices = Devices(self.home.devices, self.home.pairing)
        self.remote = Remote(self)
        self.lifecycle = Lifecycle(lambda: self.settings)
        self.brain = Brain(self.client, store=self.store, runner=self.runner, gate=self.gate,
                           personas=self.personas, settings=lambda: self.settings, persona_changed=self.use_persona,
                           devices=self.devices_text, plugins=self.plugins, rules=self.rules, facts=self.facts,
                           lookup=self.lookup, journal=self.journal, activity=self.activity,
                           phrases=self.phrases, rest=self.rest, owner=self.owner, style=Talk(self),
                           brain_ready=lambda: self.scheduler.status()["roles"]["brain"]["state"] == "loaded",
                           live=self.set_live)
        self.speech_server = SpeechServer(self.settings.voice.speech_server_port, self.home.log("speech-server"))
        self.transcriber = self._transcriber() if transcriber == "auto" else transcriber
        self.speaker = self._speaker() if speaker == "auto" else speaker
        self.smart_turn = SmartTurn(self._smart_turn_file(), threshold=0.5) if self.settings.voice.smart_turn \
            else None
        self.voiceid = VoiceID(self.home.data / "voiceprint.json", SpeakerEmbedder(self.speech_server),
                               threshold=self.settings.voice.voice_id_threshold)
        self.designer = VoiceDesigner(self.settings.voice.design_model)
        self.brain.voice_check = self.voice_check
        self._enrolled, self._enrolled_checked = False, -1e9
        self._cue_lock = threading.Lock()  # the listening sounds, made in the persona's voice (decision 50)
        self._cues: list[bytes] = []
        self._cue_generation, self._cue_making = 0, False
        self._cue_key: tuple[Any, ...] = ()
        self.live = LiveMode(self.home, lambda: self.settings, persona=self._live_persona, busy=self.speaking)
        self.scheduler.keep = self._model_needed  # Glimmer stays while a project runs (decision 51)
        self.scheduler.idle_after = self._idle_after()
        self.scheduler.brain_doze_grace = self._idle_after()["brain"]
        self.streams = 0
        self._speaking_until = 0.0
        self._persona_name, self._listened_at = "", -1e9
        self._addressing_key: tuple[str, ...] = ()
        self._addressing = Addressing()
        self.lifecycle.on_change(self._presence_changed)
        self.use_persona(self.settings.persona, save=False)

    # Running ----------------------------------------------------------------------------------------------------
    def start(self) -> None:
        self.gateway.start()
        self.runner.start()
        self.lifecycle.run(self.stop_event)
        run_housekeeping(self.scheduler, self.stop_event)
        self.teach_voice()  # before speech-server starts: it reads its dictionary once, at start
        for engine in (self.transcriber, self.speaker):
            if engine is not None:
                engine.start()
        if self.settings.noca.workbench_vm:  # Colima, for NOCA's sandboxes, from the start (after a restart too)
            threading.Thread(target=self._docker, name="colima", daemon=True).start()

    def _docker(self) -> None:
        try:
            self.targets.docker_ready()
        except Exception as exc:
            log.warning("Colima isn't running, so NOCA's sandboxes can't run yet: %s", exc)

    def stop(self) -> None:
        self.stop_event.set()
        self.live.stop()
        self.desktop.stop()
        self.runner.shutdown()
        self.gateway.stop()
        self.plugins.close()
        self.scheduler.unload_all()
        self.speech_server.stop()

    def reload_settings(self) -> None:
        self.settings = settings_module.load(self.home)
        self.scheduler.budget_gb = self.settings.models.budget_gb
        self.scheduler.idle_after = self._idle_after()
        self.scheduler.brain_doze_grace = self._idle_after()["brain"]

    # Memory: Glimmer only while there's work (decision 51) ---------------------------------------------------------
    def _model_needed(self, role: str) -> bool:
        """Whether a background model is still needed though idle a while: a project is running."""
        return role in ("orchestrator", "coder") and self.runner.current is not None

    def _idle_after(self) -> dict[str, float]:
        """How long Glimmer (and a separate coder) stays loaded after its last request with no project running."""
        seconds = float(self.settings.models.orchestrator_idle_minutes) * 60.0
        # Found in the owner's logs (decision 62): the brain unloaded 30 s after Qwen dozed, or after 10 idle
        # minutes, and a dozen first replies then waited 13 to 21 s for it to load again.
        brain = float(self.settings.models.brain_idle_minutes) * 60.0
        return {"orchestrator": seconds, "coder": seconds, "brain": brain}

    # The audio stream's hooks -----------------------------------------------------------------------------------
    def converse_stream(self, text: str, *, spoken: bool = True, device: str | None = None,
                        recognized_ms: float | None = None, cancel: threading.Event | None = None,
                        audio: bytes = b"", follow_up: bool = False, continues: str = "",
                        session: bool = False) -> Iterator[dict[str, Any]]:
        """One turn through the brain, recorded in the Chat tab as it goes. ``continues``: the turn this one goes on
        with (the stream heard more of it, decision 40), whose message it revises rather than adds to."""
        if not follow_up:  # a follow-up keeps Qwen awake only if it turns out to be for Qwen
            self.lifecycle.touch()
        if self.grow.touch():  # a new conversation: what was asked for the last one alone has ended
            self.apply_voice()
        kind = "phone" if device else "spoken" if spoken else "typed"
        mine = reply = 0
        if continues and self.chat.revise(self.chat.last("you"), text):
            mine = self.chat.last("you")
        elif not follow_up:  # a follow-up appears once Qwen answers it: it may not have been for Qwen at all
            mine = self.chat.add("you", text, kind)
        silent = False
        for event in self.brain.converse_stream(text, spoken=spoken, device=device, recognized_ms=recognized_ms,
                                                cancel=cancel, audio=audio, follow_up=follow_up,
                                                session=session):
            silent = silent or event["type"] == "silent"
            said = event.get("text") if event["type"] == "say" else event.get("say") if event["type"] == "reply" else ""
            if said and not (cancel is not None and cancel.is_set()):
                if not mine:
                    mine = self.chat.add("you", text, kind)
                if reply:
                    self.chat.extend(reply, str(said))
                else:
                    reply = self.chat.add("qwen", str(said))
            yield event
        if not silent:
            self.lifecycle.touch()

    def reply(self, text: str, **options: Any) -> str:
        """A whole reply as text, for a typed request (the app without its stream, ``qwenbot say``) or the phone's page:
        through ``converse_stream``, so it's in the Chat tab and keeps Qwen awake like any other turn."""
        return " ".join(e["text"] for e in self.converse_stream(text, **options) if e["type"] == "say")

    def _chat_update(self, event: Event) -> None:
        """An announcement, as Qwen says or shows it: in the Chat tab too."""
        self.chat.add("qwen", event.show or event.say, "update")

    def _trail_update(self, event: Event) -> None:
        """A project's announcement (a milestone, a question, an approval) on the workspace window's trail too."""
        if event.kind != "listen":
            self.trail.add("note", event.show or event.say)

    def open_desktop(self, target: str, *, view_only: bool = True) -> dict[str, Any]:
        """The workbench's desktop for the workspace window: the VM running (its desktop and noVNC come up with it;
        NOCA's services and Colima aren't needed to watch, so a cold start stays within the app's wait), the tunnel to
        it open, and the link that shows it. Raises TargetError or DesktopError saying why not."""
        vm = self.targets.workbench(target)
        self.targets.boot(vm)
        return self.desktop.open(vm, view_only=view_only)

    # Who Qwen answers (decision 28) -----------------------------------------------------------------------------
    @property
    def addressing(self) -> Addressing:
        """Qwen's names as recognition spells them (voice.name_sounds_like), the name in qwen.yaml, and the active
        persona's."""
        names = (*self.settings.voice.name_sounds_like, self.settings.name, self._persona_name)
        if names != self._addressing_key:
            self._addressing_key, self._addressing = names, Addressing(names)
        return self._addressing

    def listening(self) -> None:
        """Say "I'm listening." and open the conversation: once, though the wake phrase and the stream both heard
        it."""
        now = time.monotonic()
        if now - self._listened_at < 4.0:
            return
        self._listened_at = now
        self.lifecycle.wake()
        self.events.add("listen", self.phrases.greeting(), speak=True,
                        listen=float(self.settings.voice.follow_up_seconds))

    def owner(self) -> str:
        """The owner's first name, for greetings and the brain: qwen.yaml's ``owner``, or the Mac account's name."""
        named = str(getattr(self.settings, "owner", "") or "").strip()
        if not named:
            try:
                named = pwd.getpwuid(os.getuid()).pw_gecos.split(",")[0]
            except (KeyError, OSError):
                named = ""
        return " ".join(named.split()[:1])

    def teach_voice(self) -> list[str]:
        """Qwen's name, and the owner's "Word=/phonemes/" pronunciations, in the voice's own dictionary
        (voice/lexicon.py); the files that changed."""
        try:
            return [str(path) for path in lexicon.teach(lexicon.entries(self.settings.voice.pronounce))]
        except OSError as exc:
            log.warning("Couldn't add the pronunciations to the voice's dictionary: %s", exc)
            return []

    def learn_name(self, heard: str) -> None:
        """Recognition heard the name as ``heard`` (the stream saw a repeat): from now on that counts as Qwen's name."""
        spellings = list(self.settings.voice.name_sounds_like)
        if heard in spellings:
            return
        self.settings = settings_module.update(self.home, {"voice.name_sounds_like": [*spellings, heard]})
        log.info("Learned that speech recognition hears Qwen's name as %r.", heard)

    def brain_warm(self) -> bool:
        """Whether the brain can answer at once (loaded), so a greeting can come from it rather than a quick line."""
        return bool(self.brain._brain_ready())

    # A break ("take five") ----------------------------------------------------------------------------------------
    def rest(self, minutes: float) -> str:
        """Quiet for ``minutes``: no announcements (they're shown instead), no conversation without the name, and the
        models may unload. Calling Qwen by name ends it early (the stream calls unrest)."""
        self.resting_until = time.monotonic() + minutes * 60
        self.lifecycle.doze()
        log.info("Taking a %g-minute break, as asked.", minutes)
        return f"Resting for {minutes:g} minutes; your name wakes me. Say a few words, at most."

    def heard_only(self, cancel: threading.Event, heard: list[str], partly: str = "") -> None:
        """The stream cut an answer off: the brain keeps only what the owner heard of it (decision 46)."""
        self.brain.heard_only(cancel, heard, partly)

    def interrupted(self) -> None:
        """The owner cut Qwen off: noted for the daily review, and a cue for Grow, both toward briefer answers."""
        try:
            self.journal.note("the owner cut this reply short")
        except OSError:
            pass
        persona = self.persona()
        if persona.grow:
            self._learned(self.grow.observe(persona.slug, [Signal("length", -1, 1.0, "cut_off")], base=persona.traits))

    def resting(self) -> bool:
        return time.monotonic() < self.resting_until

    def unrest(self) -> None:
        if self.resting_until:
            log.info("Called by name: the break is over.")
        self.resting_until = 0.0

    # Smart Turn and voice ID ------------------------------------------------------------------------------------
    @property
    def smart_turn_ready(self) -> bool:
        return self.smart_turn is not None and self.smart_turn.available

    def turn_finished(self, pcm16: bytes) -> bool | None:
        return self.smart_turn.finished(pcm16) if self.smart_turn is not None else None

    def turn_probability(self, pcm16: bytes) -> float | None:
        """How likely Smart Turn thinks the owner has finished; the stream decides how sure is sure enough."""
        return self.smart_turn.probability(pcm16) if self.smart_turn is not None else None

    def owner_enrolled(self) -> bool:
        """Whether there's a voiceprint to tell the owner by (read at most every few seconds: the stream asks often)."""
        now = time.monotonic()
        if now - self._enrolled_checked > 5.0:
            self._enrolled, self._enrolled_checked = self.voiceid.enrolled, now
        return self._enrolled

    def speaker_match(self, audio: bytes) -> str:
        """Who said ``audio``, as far as the voiceprint can tell (decision 47): \"owner\", \"other\", or \"unknown\"
        (no voiceprint, too short to tell, or speech-server unavailable)."""
        if not self.owner_enrolled():
            return "unknown"
        score = self.voiceid.similarity(audio)
        if score is None:
            return "unknown"
        return "owner" if score >= self.settings.voice.owner_voice_match else "other"

    def voice_check(self, audio: bytes) -> tuple[bool, str]:
        """Whether a spoken approval may count: always when voice ID isn't set up, else only in your voice."""
        if not self.voiceid.enrolled:
            return True, ""
        ok, score, reason = self.voiceid.check(audio)
        log.info("Voice ID: %s (similarity %.2f)", "match" if ok else "no match", score)
        return ok, reason

    @staticmethod
    def _smart_turn_file() -> Path | None:
        from ..voice import turn

        folder = catalog.snapshot(turn.REPO, catalog.hub_cache())
        return folder / turn.FILE if folder is not None else None

    def voice(self, sentence: str) -> bytes | None:
        if self.speaker is None:
            return None
        try:
            words = for_speech(sentence)  # only words reach the voice (decision 57)
            if not any(character.isalnum() for character in words):
                return None
            audio = self.speaker.wav(self.pronounce(words))  # numbers in words, names said right (decision 35)
        except Exception:
            log.exception("Speaking a sentence failed")
            return None
        if audio and abs(self._volume - 1.0) > 1e-3:  # the volume slider (decision 39)
            audio = traits.louder(audio, self._volume)
        if audio:
            now = time.monotonic()
            self._speaking_until = max(self._speaking_until, now) + self.seconds_of(audio)
        return audio

    # Live mode (decision 55) --------------------------------------------------------------------------------------
    def live_active(self) -> bool:
        """Live mode has the microphone and speakers: the app's stream steps aside."""
        return self.live.active()

    def set_live(self, on: bool) -> str:
        """Turn Live mode on or off (the brain's live_mode tool, the API, VoiceChat's end_call)."""
        if on:
            return self.live.start()
        was = self.live.stop(after=1.5)  # its goodbye is heard first
        return "Live mode is ending." if was else "Live mode isn't on."

    def live_ask(self, text: str) -> str:
        """What VoiceChat delegated: answered by the brain as a spoken turn (so it's written to be said), and in
        the Chat tab."""
        return self.reply(text, spoken=True)

    def _live_persona(self) -> tuple[str, str, str]:
        try:
            persona = self.personas.get(self.settings.persona)
            return persona.name, self.owner(), persona.personality
        except Exception:
            return self.settings.name, self.owner(), ""

    def cue_audio(self) -> bytes | None:
        """A soft listening sound (\"uh-huh\") in the persona's voice, quieter than speech (decision 50); None until
        they've been made, which the first call starts in the background, so the stream never waits on a voice."""
        with self._cue_lock:
            cues, generation = self._cues, self._cue_generation
            if not cues and not self._cue_making and self.speaker is not None:
                self._cue_making = True
                threading.Thread(target=self._make_cues, args=(generation,), name="listening-sounds",
                                 daemon=True).start()
        return random.choice(cues) if cues else None

    def _make_cues(self, generation: int) -> None:
        made: list[bytes] = []
        try:
            for text in LISTENING_SOUNDS:
                audio = self.speaker.wav(text) if self.speaker is not None else None
                if audio:
                    made.append(traits.louder(audio, self._volume * CUE_GAIN))
        except Exception:
            log.exception("The listening sounds couldn't be made")
        with self._cue_lock:
            self._cue_making = False
            if generation == self._cue_generation:
                self._cues = made

    def speaking(self) -> bool:
        """Whether Qwen's voice is (about to be) playing: the wake listener ignores the phrase meanwhile."""
        return time.monotonic() < self._speaking_until + 0.5

    @staticmethod
    def seconds_of(audio: bytes) -> float:
        try:
            with wave.open(io.BytesIO(audio)) as clip:
                return clip.getnframes() / float(clip.getframerate() or 1)
        except (wave.Error, EOFError):
            return 1.0

    def app_stream(self, change: int) -> None:
        self.streams = max(0, self.streams + change)

    # Personas ---------------------------------------------------------------------------------------------------
    def use_persona(self, slug: str, *, save: bool = True) -> None:
        try:
            persona = self.personas.get(slug)
        except PersonaError:
            persona = self.personas.list()[0]
        values = self.talk_values(persona)
        self._volume = traits.gain(values)
        if self.speaker is not None:
            clip = persona.clip_path(self.home)
            self.speaker.use(voice=persona.voice.builtin, recording=clip if clip and clip.exists() else None,
                             transcript=persona.voice.transcript, speed=self.speed_of(persona, values))
        voice = (persona.voice.builtin, persona.voice.transcript, str(persona.clip_path(self.home) or ""),
                 round(self.speed_of(persona, values), 3), round(self._volume, 3))
        with self._cue_lock:  # listening sounds in an old voice are made again, but only when the voice changed
            if voice != self._cue_key:
                self._cues, self._cue_generation, self._cue_key = [], self._cue_generation + 1, voice
        if self.settings.voice.listening_sounds:
            self.cue_audio()  # made now, in the background, rather than in the middle of the owner's turn
        changed = bool(self._persona_name) and persona.name != self._persona_name
        self._persona_name = persona.name
        if changed:  # the last few exchanges were in the old persona's manner, and the brain would carry it on
            self.brain.forget_conversation()
        if save and persona.slug != self.settings.persona:
            self.settings = settings_module.update(self.home, {"persona": persona.slug})

    def persona(self) -> Persona:
        """The persona in use (the first there is, if the one in qwen.yaml is gone)."""
        try:
            return self.personas.get(self.settings.persona)
        except PersonaError:
            return self.personas.list()[0]

    def apply_voice(self) -> None:
        """The active persona's voice again, with its settings as they are now (a slider moved, Grow learned)."""
        self.use_persona(self.settings.persona, save=False)

    # How Qwen talks (decision 39) ------------------------------------------------------------------------------
    def talk_values(self, persona: Persona | None = None) -> dict[str, float]:
        """A persona's settings now: where the owner put its sliders, what Grow learned, and this conversation's."""
        persona = persona or self.persona()
        return traits.combine(persona.traits, self.grow.learned(persona.slug), self.grow.session(persona.slug))

    def talk_lines(self) -> list[str]:
        """The settings away from the middle, as lines for the brain; a rule against swearing outranks its slider."""
        return traits.lines(self.talk_values(), swearing=not traits.forbids_swearing(self.rules.texts("conversation")))

    @staticmethod
    def speed_of(persona: Persona, values: dict[str, float]) -> float:
        return max(0.6, min(1.6, persona.voice.speed * traits.speed_factor(values)))

    def adjust_talk(self, word: str, count: int, lasting: bool) -> str:
        """The owner asked to talk differently (the brain's adjust_style): what changed, for the brain to say."""
        dimension, direction = traits.toward(word)
        persona = self.persona()
        end = dimension.pole(direction).label
        if lasting:  # "from now on": the slider itself moves, as if by hand, from where it is now
            now = self.talk_values(persona)[dimension.id]
            target = traits.quantize(now + direction * count * traits.NOTCH)
            if target == now:
                return f"It's already all the way to {end}. Say so in a few words."
            self.personas.set_traits(persona.slug, {dimension.id: target})
            self.grow.replace(persona.slug, [dimension.id])
            self.apply_voice()
            return (f"Done, from now on: {dimension.title} is {traits.describe(dimension, target)}, set as if by hand. "
                    "Say what changed in a few words.")
        outcome, now = self.grow.ask(persona.slug, dimension.id, direction, count, base=persona.traits,
                                     keep=persona.grow)
        if outcome == "limit":
            return f"It's already all the way to {end}. Say so in a few words."
        self.apply_voice()
        where = traits.describe(dimension, now)
        if outcome == "kept":
            return f"Done: {dimension.title} is {where}, and Grow keeps it. Say what changed in a few words."
        return (f"Done for this conversation: {dimension.title} is {where}. Grow is off for {persona.name}, so it "
                "lasts until the conversation ends unless the owner says it's from now on. Say what changed in a few "
                "words.")

    def observe_turn(self, said: str, *, spoken: bool = False, seconds: float | None = None,
                     after_reply: bool = False, adjusted: set[str] | None = None) -> None:
        """A turn the owner had with Qwen, for Grow to learn from, when the persona's Grow is on."""
        persona = self.persona()
        if not persona.grow:
            return
        names = {word for name in (persona.name, self.settings.name) for word in name.lower().split()}
        cues = grow_signals(said, typed=not spoken, after_reply=after_reply, names=names)
        if spoken:
            pace = self.grow.rate(words_per_minute(said, seconds))
            if pace is not None:
                cues.append(pace)
        self._learned(self.grow.observe(persona.slug, cues, base=persona.traits, skip=adjusted or ()))

    def conversation_over(self) -> None:
        """The conversation ended ("never mind", end_conversation, a break, dozing): what was asked for it alone
        ends too."""
        if self.grow.end_conversation():
            self.apply_voice()

    def review_nudge(self, steps: dict[str, int]) -> list[dict[str, Any]]:
        """The daily review's steps, for the active persona, when its Grow is on."""
        persona = self.persona()
        if not persona.grow:
            return []
        return self._learned(self.grow.review(persona.slug, steps, base=persona.traits))

    def persona_view(self, persona: Persona) -> dict[str, Any]:
        """A persona as the Personas tab shows it: its file, with its settings now, Grow's changes, and their notes."""
        data = persona.public(self.home)
        data["effective"] = self.talk_values(persona)
        data["changes"] = self.grow.changes(persona.slug)
        data["notes"] = self.grow.notes(persona.slug)
        return data

    def set_traits(self, slug: str, values: dict[str, Any]) -> Persona:
        """The owner moved sliders by hand: those win over what Grow learned for them."""
        before = dict(self.personas.get(slug).traits)
        persona = self.personas.set_traits(slug, values)
        moved = [key for key, value in persona.traits.items() if value != before.get(key)]
        if moved:
            self.grow.replace(persona.slug, moved)
        self._if_active(persona.slug)
        return persona

    def keep_changes(self, slug: str) -> Persona:
        """What Grow learned becomes where the sliders are."""
        persona = self.personas.get(slug)
        added = self.grow.keep(persona.slug)
        persona = self.personas.set_traits(persona.slug, traits.combine(persona.traits, added))
        self._if_active(persona.slug)
        return persona

    def _learned(self, made: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if made:
            self.apply_voice()
        return made

    def _if_active(self, slug: str) -> None:
        if slug == self.persona().slug:
            self.apply_voice()

    def _carry_over_dials(self) -> None:
        """The four dials of earlier versions (config/style.json) become changes to the active persona, once."""
        old = self.home.config / "style.json"
        if not old.exists():
            return
        raw = read_json(old, {})
        dials = raw.get("dials") if isinstance(raw, dict) else None
        learned = {key: int(value) for key, value in (dials or {}).items()
                   if isinstance(value, (int, float)) and not isinstance(value, bool) and int(value)}
        try:
            if learned:
                made = self.grow.migrate(self.persona().slug, learned)
                log.info("Carried over %d setting(s) Qwen learned before this version.", len(made))
            old.rename(old.with_name("style.json.migrated"))
        except (OSError, PersonaError) as exc:
            log.warning("Couldn't carry over what the old talking dials learned: %s", exc)

    # Workspaces -------------------------------------------------------------------------------------------------
    def workspace_for(self, project: Project) -> Workspace:
        if self.settings.noca.workbench_vm:  # NOCA's services don't come back by themselves when the VM boots
            self.targets.ready(self.settings.noca.workbench_vm)
            self._equip(self.settings.noca.workbench_vm, project)
        transport = LiteTransport(self.noca, self.settings.noca.workbench_sandbox)
        return Workspace(transport, f"{self.vm_home(transport)}/qwen/{project.slug}",
                         command_timeout=self.settings.work.command_timeout,
                         trail=self.trail.recorder(project.title))

    def _equip(self, vm: str, project: Project) -> None:
        """The coding tools, before the first project of a workbench that hasn't got them (the installer usually
        did it); a failure is logged, and the project goes on with what's there."""
        if self.targets.equipped(vm):
            return
        self.events.add("progress", "Setting up the workbench's coding tools first; that takes a few minutes, once.",
                        target=project.id, speak=False)
        try:
            self.targets.equip(vm)
        except Exception as exc:
            log.warning("%s", exc)

    def mac_workspace_for(self, project: Project) -> Workspace:
        if not project.delivered_to:
            raise RuntimeError(f"{project.title} isn't on the Mac yet.")
        if self.settings.noca.mac_target:  # NOCA's launchd jobs on the Mac end at logout and restart
            self.targets.ready(self.settings.noca.mac_target, vm=False)
        return Workspace(LiteTransport(self.noca, self.settings.noca.mac_sandbox), project.delivered_to,
                         command_timeout=self.settings.work.command_timeout,
                         trail=self.trail.recorder(f"{project.title} (on your Mac)"))

    def vm_home(self, transport: LiteTransport) -> str:
        known = self.targets.state.get("vm_home")
        if known:
            return str(known)
        code, output = Workspace(transport, "/").run('printf %s "$HOME"', timeout=30)
        home = output.strip() if code == 0 and output.strip().startswith("/") else "/home/ubuntu"
        self.targets.remember(vm_home=home)
        return home

    def _deliver(self, project: Project) -> str:
        transport = LiteTransport(self.noca, self.settings.noca.workbench_sandbox)
        source = f"{self.vm_home(transport)}/qwen/{project.slug}"
        where = self.targets.deliver(self.settings.noca.workbench_vm, source,
                                     Path(self.settings.work.deliver_to).expanduser(), project.slug)
        return str(where)

    def _search(self, query: str) -> str:
        return self.lookup.search(query)  # public pages only (lookup.py)

    # What the tabs show -----------------------------------------------------------------------------------------
    def core_plugins(self) -> list[dict[str, Any]]:
        roles = self.scheduler.status()["roles"]
        listed = [{"name": info["title"], "enabled": True, "problem": info["problem"],
                   "detail": f"{info['state']} on {info['engine'] or self.settings.models.engine}, about "
                             f"{info['size_gb']:g} GB"} for info in roles.values()]
        engine = getattr(self.transcriber, "engine", "gpu") if self.transcriber is not None else "off"
        listed.append({"name": "Speech", "enabled": self.transcriber is not None, "problem": self.speech_server.problem,
                       "detail": "Neural Engine (speech-swift)" if engine == "neural-engine" else "GPU (in-process)"})
        listed.append({"name": "Smart Turn", "enabled": self.smart_turn_ready, "problem": "",
                       "detail": "decides when you've finished speaking"})
        listed.append({"name": "Voice ID", "enabled": self.voiceid.enrolled, "problem": "",
                       "detail": "spoken approvals only in your voice; your voice keeps conversations open"
                       if self.voiceid.enrolled else "not set up (Devices tab)"})
        listed.append({"name": "Workbench (NOCA)", "enabled": bool(self.settings.noca.workbench_vm), "problem": "",
                       "detail": "isolated VM where projects are built"})
        listed.append({"name": "Web search (SearXNG)", "enabled": True, "problem": "",
                       "detail": self.settings.searxng_url})
        cloning = self.speaker is not None and getattr(self.speaker, "cloner", None) is not None
        listed.append({"name": "Voice cloning", "enabled": cloning, "problem": "",
                       "detail": self.settings.voice.cloning_model or "off"})
        return listed

    def devices_text(self) -> str:
        paired = ", ".join(device.name for device in self.devices.list()) or "none"
        machines = "; ".join(f"{t['name']}: {t['state']}" for t in self.targets.list())
        return f"Paired devices: {paired}. Machines Qwen works on: {machines}."

    # Inside -----------------------------------------------------------------------------------------------------
    def _presence_changed(self, state: str) -> None:
        self.scheduler.set_presence(state)
        if state == "awake":
            for engine in (self.transcriber, self.speaker):
                if engine is not None:
                    engine.start()
        if state in ("dozing", "asleep"):
            self.conversation_over()
        # A quiet moment: review the day. (``current`` is a property: calling it raised here on every doze, so the
        # review never ran, and falling asleep never unloaded the voices or forgot the conversation.)
        if state in ("dozing", "asleep") and self.runner.current is None:
            threading.Thread(target=self._review_memory, name="memory-review", daemon=True).start()
        if state == "asleep":
            self.brain.forget_conversation()
            for engine in (self.transcriber, self.speaker):
                if engine is not None:
                    engine.unload()

    def _review_memory(self) -> None:
        try:
            if self.review.due():
                with using(self.activity, "memory"):
                    self.review.run()
        except Exception:
            log.exception("The daily memory review failed")

    def _transcriber(self) -> Any:
        from ..voice import speech

        voice = self.settings.voice

        def gpu() -> Any:
            return speech.choose(voice.stt, parakeet_model=voice.parakeet_model, whisper_model=voice.whisper_model)

        if voice.engine == "neural-engine" and self.speech_server.installed:
            return NeuralTranscriber(self.speech_server, fallback=gpu)
        return gpu()

    def _speaker(self) -> Any:
        from ..voice import tts

        voice = self.settings.voice
        if voice.engine == "neural-engine" and self.speech_server.installed:
            def gpu_kokoro() -> Any:
                if importlib.util.find_spec("mlx_audio") is None:
                    return None
                return tts.KokoroSpeaker(voice.kokoro_model, voice="af_heart", speed=voice.speech_rate)

            cloner = None
            if voice.cloning_model.strip() and importlib.util.find_spec("mlx_audio") is not None:
                cloner = tts.CloningSpeaker(voice.cloning_model)
            return tts.PersonaSpeaker(NeuralKokoro(self.speech_server, speed=voice.speech_rate, fallback=gpu_kokoro),
                                      cloner)
        return tts.choose(voice.tts, model_name=voice.kokoro_model, voice="af_heart", speed=voice.speech_rate,
                          cloning_model=voice.cloning_model)
