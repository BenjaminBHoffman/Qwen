"""Personas: who Qwen sounds and acts like, one swappable file each (``config/personas/<name>.yaml``; Q-PERS).

A persona gives the brain its role (who it is) and reply style (how replies sound), and names the voice the speech
engine speaks with: one of Kokoro's built-in voices. A persona can also keep a recording of a voice the owner has the
rights to, for voice cloning (Q-CONV4, Q-RISK7); until a voice-cloning engine is set up, the built-in voice speaks,
and every report says so. ``voice.persona`` in ``assistant.yaml`` chooses one; ``qwen`` is the default (Q-PERS3).

Guarantees:
- Persona files are validated like every other setting: unknown keys and missing fields are named plainly. Keys an
  update retired (``voice.preset``, and ``voice.handoff_voice``, now ``voice.builtin``; see ``core/retired.py``)
  still load, and are listed in ``Persona.outdated`` so the doctor can say what to change.
- A recording is accepted only with a written statement of the right to use it (``voice.rights``), and only if it
  exists and is a known audio type. Voices of real people the owner hasn't got consent from aren't a supported use.
- Paths are relative to the persona's own folder and can't point outside it.
- ``init_personas`` copies the examples that aren't there yet and never overwrites a file.
- The Mac app creates, edits, and duplicates personas (``save_persona``, ``duplicate_persona``; Q-PERS1), and keeps
  recordings (``save_recording``; Q-PERS2): each is checked as a file loaded from disk is, written atomically, and
  never replaces another persona's file by accident. A recording is kept as ``<slug>-voice.<type>`` next to its
  persona, with what it says (``voice.transcript``), which lets voice cloning match it (Q-CONV4).
"""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..core import retired
from ..core.fsutil import write_atomic
from ..core.retired import Retired
from ..core.settings import ConfigError, Home, describe

AUDIO = (".wav", ".m4a", ".mp3", ".aiff", ".aif", ".flac")
EXAMPLES = ("qwen.yaml", "jarvis.yaml", "ultron.yaml")
_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
# Kokoro's English voices (af/am: American, bf/bm: British; f and m as the voice sounds), for the app's picker.
KOKORO_VOICES = ("af_heart", "af_alloy", "af_aoede", "af_bella", "af_jessica", "af_kore", "af_nicole", "af_nova",
                 "af_river", "af_sarah", "af_sky", "am_adam", "am_echo", "am_eric", "am_fenrir", "am_liam",
                 "am_michael", "am_onyx", "am_puck", "bf_alice", "bf_emma", "bf_isabella", "bf_lily", "bm_daniel",
                 "bm_fable", "bm_george", "bm_lewis")
MOST_RECORDING = 12 * 1024 * 1024
_TYPES = {"audio/wav": ".wav", "audio/x-wav": ".wav", "audio/wave": ".wav", "audio/mp4": ".m4a",
          "audio/x-m4a": ".m4a", "audio/m4a": ".m4a", "audio/mpeg": ".mp3", "audio/aiff": ".aiff",
          "audio/x-aiff": ".aiff", "audio/flac": ".flac", "audio/x-flac": ".flac"}


class Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PersonaVoice(Section):
    builtin: str = ""
    recording: str = ""
    rights: str = ""
    transcript: str = ""


class PersonaFile(Section):
    name: str = Field(min_length=1)
    role_prompt: str = Field(min_length=1)
    reply_style: str = ""
    voice: PersonaVoice = Field(default_factory=PersonaVoice)


@dataclass(frozen=True)
class Persona:
    slug: str
    settings: PersonaFile
    recording: Path | None
    outdated: tuple[Retired, ...] = ()

    @property
    def name(self) -> str:
        return self.settings.name

    def voice(self, default: str) -> str:
        """The built-in voice this persona speaks with: its own, else ``default`` (``voice.kokoro_voice``)."""
        return self.settings.voice.builtin.strip() or default

    def speaking(self, default: str) -> str:
        """How this persona sounds, in words, for the doctor and ``assistant persona``."""
        text = f"{self.name}, speaking with the built-in voice {self.voice(default)}"
        return text + (" (its recording waits for a voice-cloning engine)" if self.recording is not None else "")

    def needs_update(self, path: Path) -> str:
        """What to change in a file written for an older version, in plain words; empty for a current file."""
        if not self.outdated:
            return ""
        return (f"{retired.describe(str(path), self.outdated)} Check role_prompt too: it now tells the brain who it "
                "is. If you never changed the file, delete it and run `assistant init` for the current version.")


def personas_dir(home: Home) -> Path:
    return home.config / "personas"


def persona_path(home: Home, slug: str) -> Path:
    return personas_dir(home) / f"{slug}.yaml"


def list_personas(home: Home) -> list[str]:
    folder = personas_dir(home)
    return sorted(path.stem for path in folder.glob("*.yaml")) if folder.is_dir() else []


def load_persona(home: Home, slug: str) -> Persona:
    folder = personas_dir(home)
    if not _NAME.fullmatch(slug):
        raise ConfigError(f"voice.persona: {slug!r} isn't a persona name (lower case letters, digits, - and _).")
    path = persona_path(home, slug)
    if not path.is_file():
        known = ", ".join(list_personas(home)) or "none yet; run `assistant init`"
        raise ConfigError(f"There's no persona called {slug!r} in {folder} (available: {known}).")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        found = retired.strip(data, retired.PERSONA)
        persona = PersonaFile.model_validate(data)
    except yaml.YAMLError:
        raise ConfigError(f"{path} isn't valid YAML. Fix it and try again.") from None
    except ValidationError as exc:
        raise ConfigError(describe(path, exc)) from None
    recording = None
    if persona.voice.recording.strip():
        recording = (folder / persona.voice.recording.strip()).resolve()
        if not recording.is_relative_to(folder.resolve()):
            raise ConfigError(f"{path}: voice.recording must be a file in {folder}.")
        if recording.suffix.lower() not in AUDIO:
            raise ConfigError(f"{path}: voice.recording must be one of {', '.join(AUDIO)}.")
        if not recording.is_file():
            raise ConfigError(f"{path}: voice.recording {recording.name} doesn't exist in {folder}.")
        if not persona.voice.rights.strip():
            raise ConfigError(f"{path}: voice.rights must say who is speaking and why you may use their voice "
                              "(for example, \"My own voice\").")
    return Persona(slug, persona, recording, tuple(found))


def init_personas(home: Home) -> list[Path]:
    folder = personas_dir(home)
    folder.mkdir(parents=True, exist_ok=True)
    created = []
    for name in EXAMPLES:
        target = folder / name
        if not target.exists():
            with resources.as_file(resources.files(__package__).joinpath("personas", name)) as source:
                shutil.copyfile(source, target)
            created.append(target)
    return created


def save_persona(home: Home, slug: str, *, name: str, role: str, style: str = "", builtin: str = "",
                 new: bool = False) -> Persona:
    """Create (``new``) or edit a persona's words and built-in voice; its recording, if any, is kept. Raises
    ``ConfigError`` with a plain reason, and leaves the file as it was, when anything is wrong."""
    if not _NAME.fullmatch(slug):
        raise ConfigError(f"{slug!r} can't be a persona's name on disk: use lower case letters, digits, - and _.")
    path = persona_path(home, slug)
    if new and path.exists():
        raise ConfigError(f"There's already a persona called {slug!r}; pick another name or edit it.")
    if not new and not path.exists():
        raise ConfigError(f"There's no persona called {slug!r} to edit.")
    builtin = builtin.strip()
    if builtin and builtin not in KOKORO_VOICES:
        raise ConfigError(f"{builtin!r} isn't one of Kokoro's voices ({', '.join(KOKORO_VOICES[:4])}, ...).")
    limits = (("The name", name, 40), ("The personality", role, 2000), ("The reply style", style, 1000))
    for label, text, most in limits:
        if len(text.strip()) > most:
            raise ConfigError(f"{label} can be at most {most} characters.")
    if not name.strip() or not role.strip():
        raise ConfigError("A persona needs a name and a personality (who it is).")
    voice = load_persona(home, slug).settings.voice if path.exists() else PersonaVoice()
    data = PersonaFile(name=" ".join(name.split()), role_prompt=role.strip(), reply_style=style.strip(),
                       voice=voice.model_copy(update={"builtin": builtin}))
    _write(path, data)
    return load_persona(home, slug)


def duplicate_persona(home: Home, source: str, slug: str, name: str) -> Persona:
    """A copy of ``source`` called ``name``, recording and all (Q-PERS1)."""
    original = load_persona(home, source)
    copy = save_persona(home, slug, name=name, role=original.settings.role_prompt,
                        style=original.settings.reply_style, builtin=original.settings.voice.builtin, new=True)
    if original.recording is not None:
        voice = original.settings.voice
        save_recording(home, slug, original.recording.read_bytes(), original.recording.suffix, voice.rights,
                       voice.transcript)
        copy = load_persona(home, slug)
    return copy


def save_recording(home: Home, slug: str, data: bytes, kind: str, rights: str, transcript: str = "") -> Persona:
    """Keep a recording of a voice for ``slug`` (Q-PERS2): ``kind`` is a file suffix (".m4a") or a content type
    ("audio/mp4"); ``rights`` must say who is speaking and why the owner may use their voice."""
    persona = load_persona(home, slug)
    suffix = _TYPES.get(kind.split(";")[0].strip().lower(), kind.lower() if kind.startswith(".") else "")
    if suffix not in AUDIO:
        raise ConfigError(f"Send the recording as one of {', '.join(AUDIO)}.")
    if not data or len(data) > MOST_RECORDING:
        raise ConfigError(f"A recording must be a file of at most {MOST_RECORDING // (1024 * 1024)} MB.")
    if suffix == ".wav" and not (data[:4] == b"RIFF" and data[8:12] == b"WAVE"):
        raise ConfigError("That isn't a WAV file.")
    if not " ".join(rights.split()):
        raise ConfigError("Say who is speaking and why you may use their voice (for example, \"My own voice\").")
    folder = personas_dir(home)
    for old in folder.glob(f"{slug}-voice.*"):
        old.unlink()
    write_atomic(folder / f"{slug}-voice{suffix}", data, mode=0o600)
    voice = persona.settings.voice.model_copy(update={"recording": f"{slug}-voice{suffix}",
                                                       "rights": " ".join(rights.split())[:300],
                                                       "transcript": " ".join(transcript.split())[:1000]})
    _write(persona_path(home, slug), persona.settings.model_copy(update={"voice": voice}))
    return load_persona(home, slug)


def forget_recording(home: Home, slug: str) -> Persona:
    """Back to the built-in voice: the recording is deleted, with its rights statement and transcript."""
    persona = load_persona(home, slug)
    if persona.recording is not None:
        persona.recording.unlink(missing_ok=True)
    voice = persona.settings.voice.model_copy(update={"recording": "", "rights": "", "transcript": ""})
    _write(persona_path(home, slug), persona.settings.model_copy(update={"voice": voice}))
    return load_persona(home, slug)


def _write(path: Path, data: PersonaFile) -> None:
    body = data.model_dump(mode="json")
    voice = {key: value for key, value in body.pop("voice").items() if value}
    text = ("# A persona (Q-PERS): who Qwen sounds and acts like. Written by the Qwen app; edit it here or there.\n"
            + yaml.safe_dump({**body, "voice": voice}, sort_keys=False, allow_unicode=True, width=100))
    write_atomic(path, text)
