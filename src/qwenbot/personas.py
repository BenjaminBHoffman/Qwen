"""Personas: who Qwen sounds and acts like, one YAML file each in ``~/qwen-home/personas`` (the Personas tab).

A persona has a name, a personality (it shapes how the brain talks, never what Qwen may do), a reply style, a
voice: one of Kokoro's built-in voices, optionally with a clip of a voice to clone (Qwen3-TTS through mlx-audio,
ported from the old project; the built-in voice speaks until the clone is ready, or if cloning is off), and its
traits: where each of the Customize panel's sliders sits (traits.py), with whether Grow may learn from the owner
(grow.py).

Guarantees:
- A clip is accepted only with a statement of who is speaking and why you may use the voice (``rights``), at most
  20 MB, in a format the speech engine reads; it's stored privately (chmod 600) beside the persona as
  ``<slug>-voice.<ext>``, replacing that persona's previous clip.
- Saving checks the file as loading does and writes it atomically; a new persona never overwrites another's file.
- ``import_old`` brings personas (and their recordings) over from the old project's ``~/assistant-home``, once each,
  never overwriting one that already exists here.
- Saving an existing persona changes only what's given: a field left out (the voice's speed, the traits) keeps its
  value, so the app's editor and the Customize panel can each save their own part.
"""

from __future__ import annotations

import re
import shutil
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

import yaml

from .home import Home
from .traits import neutral as neutral_traits
from .traits import quantize
from .util.fsutil import PRIVATE, write_atomic

BUILTIN_VOICES = ("af_heart", "af_bella", "af_nicole", "af_sarah", "af_sky", "am_adam", "am_michael", "am_onyx",
                  "bf_emma", "bf_isabella", "bm_george", "bm_lewis")
CLIP_TYPES = ("wav", "m4a", "mp3", "aiff", "flac")
DESIGN_PASSAGE = ("The morning light settled over the quiet harbor, and one by one the little boats began to stir as "
                  "the town woke up around them.")
MAX_CLIP = 20 * 1024 * 1024
_SLUG = re.compile(r"[^a-z0-9]+")

DEFAULT = {
    "name": "Qwen",
    "personality": "You are calm, warm, and quietly capable, honest about what you don't know and what didn't work, "
                   "and you never pretend to have done something you haven't.",
    "reply_style": "Speak plainly and warmly, in one or two short sentences.",
    "voice": {"builtin": "af_heart"},
}


class PersonaError(ValueError):
    """A persona that can't be saved or loaded as it is; the message says what to change."""


@dataclass
class Voice:
    builtin: str = "af_heart"
    clip: str = ""
    transcript: str = ""
    rights: str = ""
    speed: float = 1.0  # how fast this persona speaks, 0.7 to 1.4


ORB_COLORS = ("core", "center", "shell", "rings", "nodes", "strands", "surge", "attention")
ORB_RANGES = {"size": (0.6, 1.5), "surge_strength": (0.0, 2.0), "spin": (0.25, 2.0), "halo": (0.0, 2.0)}
ORB_SWITCHES = ("labels", "ripples", "sparks")
_HEX = re.compile(r"^#[0-9A-Fa-f]{6}$")


@dataclass
class OrbLook:
    """How this persona's orb looks (decision 59). Each part's color is "#RRGGBB", or empty for Qwen's own amber,
    which shifts with what it's doing; a chosen color still dims as Qwen dozes and brightens as it speaks."""

    core: str = ""  # the dense sphere of traces
    center: str = ""  # the white-hot nucleus and its glow
    shell: str = ""  # the looser mantle of traces around the core
    rings: str = ""  # the ring of data about its middle, and the ripples while it hears you
    nodes: str = ""  # the orbiting structures, one for each capability
    strands: str = ""  # the strands from the core to the capabilities in use
    surge: str = ""  # the surge of energy while it thinks and speaks: the beam and the sparks
    attention: str = ""  # what everything leans toward when something needs you
    size: float = 1.0  # 0.6 to 1.5 times its usual size, closed
    surge_strength: float = 1.0  # 0 (calm) to 2 (vivid): how much it lights up while it's active
    spin: float = 1.0  # 0.25 to 2 times its usual speed
    halo: float = 1.0  # 0 (none) to 2: the glow around it
    labels: bool = True  # the names of the capabilities in use around it
    ripples: bool = True  # rings spreading while it hears you
    sparks: bool = True  # sparks running along its traces and strands


@dataclass
class Persona:
    slug: str
    name: str
    personality: str
    reply_style: str
    voice: Voice = field(default_factory=Voice)
    traits: dict[str, float] = field(default_factory=neutral_traits)  # each slider, -1 to 1; 0 is its own way
    grow: bool = True  # whether it learns from what the owner asks for and how they talk
    orb: OrbLook = field(default_factory=OrbLook)  # how its orb looks (decision 59)

    def clip_path(self, home: Home) -> Path | None:
        return (home.personas / self.voice.clip) if self.voice.clip else None

    def public(self, home: Home) -> dict[str, Any]:
        data = asdict(self)
        path = self.clip_path(home)
        data["voice"]["has_clip"] = bool(path and path.exists())
        return data


def slug_of(name: str) -> str:
    return _SLUG.sub("-", name.lower()).strip("-")[:40] or "persona"


class Personas:
    def __init__(self, home: Home) -> None:
        self.home = home
        self.folder = home.personas

    def seed(self) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        if not any(self.folder.glob("*.yaml")):
            self.save({**DEFAULT}, new=True)

    def list(self) -> list[Persona]:
        found = []
        for path in sorted(self.folder.glob("*.yaml")):
            try:
                found.append(self.get(path.stem))
            except PersonaError:
                continue
        return found

    def get(self, slug: str) -> Persona:
        path = self.folder / f"{slug_of(slug)}.yaml"
        if not path.exists():
            known = ", ".join(p.stem for p in sorted(self.folder.glob("*.yaml"))) or "none"
            raise PersonaError(f"There's no persona called {slug} (there are: {known}).")
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as exc:
            raise PersonaError(f"{path.name} isn't valid YAML ({exc}).") from None
        return _build(path.stem, raw)

    def save(self, data: dict[str, Any], *, new: bool = False) -> Persona:
        slug = slug_of(str(data.get("slug") or data.get("name") or ""))
        path = self.folder / f"{slug}.yaml"
        if new and path.exists():
            name = str(data.get("name") or slug).strip()
            raise PersonaError(f"A persona called {name} already exists; choose another name.")
        old = self.get(slug) if not new and path.exists() else None
        if old is not None:  # what isn't given keeps its value
            data = _merged(asdict(old), data)
        persona = _build(slug, data)
        if old is not None:
            if not persona.voice.clip:
                persona.voice.clip, persona.voice.rights = old.voice.clip, old.voice.rights
                persona.voice.transcript = persona.voice.transcript or old.voice.transcript
        if persona.voice.clip and not persona.voice.rights.strip():
            raise PersonaError("A voice clip needs a statement of who is speaking and why you may use their voice.")
        write_atomic(path, _dump(persona))
        return persona

    def duplicate(self, slug: str, name: str) -> Persona:
        source = self.get(slug)
        copy = {**asdict(source), "name": name, "slug": slug_of(name)}
        if source.voice.clip:
            src = self.folder / source.voice.clip
            if src.exists():
                target = f"{slug_of(name)}-voice{src.suffix}"
                shutil.copyfile(src, self.folder / target)
                (self.folder / target).chmod(PRIVATE)
                copy["voice"]["clip"] = target
        return self.save(copy, new=True)

    def delete(self, slug: str, *, active: str) -> None:
        persona = self.get(slug)
        if persona.slug == slug_of(active):
            raise PersonaError("That persona is the one in use; switch to another first.")
        (self.folder / f"{persona.slug}.yaml").unlink()
        if persona.voice.clip:
            (self.folder / persona.voice.clip).unlink(missing_ok=True)

    def add_clip(self, slug: str, data: bytes, kind: str, *, transcript: str, rights: str) -> Persona:
        persona = self.get(slug)
        kind = kind.lower().lstrip(".")
        if kind not in CLIP_TYPES:
            raise PersonaError(f"Use a {', '.join(CLIP_TYPES)} file.")
        if not data or len(data) > MAX_CLIP:
            raise PersonaError("A clip must be between a few seconds and 20 MB.")
        if len(rights.strip()) < 8:
            raise PersonaError("Say who is speaking in the clip and why you may use their voice.")
        for old in self.folder.glob(f"{persona.slug}-voice.*"):
            old.unlink()
        name = f"{persona.slug}-voice.{kind}"
        write_atomic(self.folder / name, data, mode=PRIVATE)
        persona.voice = Voice(persona.voice.builtin, name, transcript.strip()[:1000], rights.strip()[:500],
                              persona.voice.speed)
        write_atomic(self.folder / f"{persona.slug}.yaml", _dump(persona))
        return persona

    def set_traits(self, slug: str, values: Mapping[str, object]) -> Persona:
        """Move sliders to where the owner put them (each -1 to 1, to the nearest notch); the others stay."""
        persona = self.get(slug)
        for key, value in values.items():
            if key not in persona.traits:
                raise PersonaError(f"There's no {key} slider; the sliders are {', '.join(persona.traits)}.")
            try:
                persona.traits[key] = quantize(value)
            except ValueError:
                raise PersonaError(f"The {key} slider takes a number from -1 to 1.") from None
        write_atomic(self.folder / f"{persona.slug}.yaml", _dump(persona))
        return persona

    def set_grow(self, slug: str, enabled: bool) -> Persona:
        persona = self.get(slug)
        persona.grow = bool(enabled)
        write_atomic(self.folder / f"{persona.slug}.yaml", _dump(persona))
        return persona

    def design_voice(self, slug: str, description: str, designer: Any) -> Persona:
        """Give a persona a voice made from a description: designed once, then kept as its clip, so every sentence
        afterwards is cloned from the same sample (decision 25)."""
        description = " ".join(description.split())
        if not 8 <= len(description) <= 400:
            raise PersonaError("Describe the voice in a sentence or two (for example: a warm, low, unhurried voice).")
        audio = designer.design(description, DESIGN_PASSAGE)
        rights = f"A synthetic voice Qwen designed from the description: {description}. Not a real person's voice."
        return self.add_clip(slug, audio, "wav", transcript=DESIGN_PASSAGE, rights=rights[:500])

    def sync(self) -> dict[str, list[str]]:
        """Each persona file up to date with this version's fields (a new one, like voice.speed, written with its
        default; an old one dropped), keeping its values; the old file stays as NAME.yaml.bak. Returns the
        personas that changed, with what changed in each."""
        changed: dict[str, list[str]] = {}
        want = _fields(Persona) - {"slug"}
        for path in sorted(self.folder.glob("*.yaml")) if self.folder.is_dir() else []:
            try:
                text = path.read_text(encoding="utf-8")
                raw = yaml.safe_load(text) or {}
                persona = _build(path.stem, raw)
            except (OSError, yaml.YAMLError, PersonaError, AttributeError):
                continue  # one it can't read stays as it is; the Personas tab says what's wrong with it
            have = _keys(raw)
            added, removed = sorted(want - have), sorted(have - want)
            if added or removed:
                path.with_name(path.name + ".bak").write_text(text, encoding="utf-8")
                path.write_text(_dump(persona), encoding="utf-8")
                changed[persona.slug] = [f"added {name}" for name in added] + [f"removed {name}" for name in removed]
        return changed

    def import_old(self, old_root: Path) -> list[str]:
        folder = Path(old_root).expanduser() / "config" / "personas"
        imported: list[str] = []
        for path in sorted(folder.glob("*.yaml")) if folder.is_dir() else []:
            try:
                raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            except (OSError, yaml.YAMLError):
                continue
            slug = slug_of(str(raw.get("name") or path.stem))
            if (self.folder / f"{slug}.yaml").exists():
                continue
            voice = raw.get("voice") or {}
            character = next((raw.get(key) for key in ("role_prompt", "personality", "system_prompt", "prompt",
                                                       "description") if raw.get(key)), "")
            data = {"name": raw.get("name") or path.stem, "personality": character,
                    "reply_style": raw.get("reply_style") or "", "voice": {"builtin": voice.get("builtin") or
                                                                           "af_heart"}}
            try:
                self.save(data, new=True)
            except PersonaError:
                continue
            recording = str(voice.get("recording") or "").strip()
            rights = str(voice.get("rights") or "").strip()
            source = folder / recording if recording else None
            if source and source.is_file() and rights:
                try:
                    self.add_clip(slug, source.read_bytes(), source.suffix, transcript=str(
                        voice.get("transcript") or ""), rights=rights)
                except PersonaError:
                    pass
            imported.append(slug)
        return imported


def _build(slug: str, raw: dict[str, Any]) -> Persona:
    if not isinstance(raw, dict):
        raise PersonaError("A persona file holds `key: value` lines.")
    name = str(raw.get("name") or "").strip()
    if not name or len(name) > 40:
        raise PersonaError("A persona needs a name of 1 to 40 characters.")
    personality = " ".join(str(raw.get("personality") or "").split())
    style = " ".join(str(raw.get("reply_style") or "").split())
    if len(personality) > 2000 or len(style) > 400:
        raise PersonaError("Keep the personality under 2,000 characters and the reply style under 400.")
    voice_raw = raw.get("voice") if isinstance(raw.get("voice"), dict) else {}
    builtin = str(voice_raw.get("builtin") or "af_heart")
    if builtin not in BUILTIN_VOICES:
        raise PersonaError(f"{builtin} isn't one of the built-in voices ({', '.join(BUILTIN_VOICES)}).")
    clip = str(voice_raw.get("clip") or "")
    if clip and ("/" in clip or clip.startswith(".")):
        raise PersonaError("A clip is a file name next to the persona, not a path.")
    try:
        speed = float(voice_raw.get("speed") or 1.0)
    except (TypeError, ValueError):
        raise PersonaError("A voice's speed is a number, like 1.0 (0.7 to 1.4).") from None
    if not 0.7 <= speed <= 1.4:
        raise PersonaError("A voice's speed is between 0.7 (slow) and 1.4 (quick).")
    voice = Voice(builtin, clip, str(voice_raw.get("transcript") or ""), str(voice_raw.get("rights") or ""), speed)
    given = raw.get("traits")
    if given is not None and not isinstance(given, dict):
        raise PersonaError("A persona's traits are `name: number` lines, each from -1 to 1.")
    values = neutral_traits()
    for key, value in (given or {}).items():
        if key in values:  # one this version doesn't have is dropped by sync
            try:
                values[key] = quantize(value)
            except ValueError:
                raise PersonaError(f"traits.{key} is a number from -1 to 1 (0 is the persona's own way).") from None
    grow = raw.get("grow", True)
    if not isinstance(grow, bool):
        raise PersonaError("grow is true or false: whether the persona learns from you.")
    orb = _orb(raw.get("orb") if isinstance(raw.get("orb"), dict) else {})
    return Persona(slug_of(slug or name), name, personality, style, voice, values, grow, orb)


def _orb(raw: dict[str, Any]) -> OrbLook:
    """An orb's look from a persona file or the app: anything left out keeps Qwen's own."""
    look = OrbLook()
    for name in ORB_COLORS:
        value = str(raw.get(name) or "").strip()
        if value and not _HEX.match(value):
            raise PersonaError(f"orb.{name} is a color like #FFB347, or empty for Qwen's own.")
        setattr(look, name, value.upper())
    for name, (low, high) in ORB_RANGES.items():
        if raw.get(name) is None:
            continue
        try:
            number = float(raw[name])
        except (TypeError, ValueError):
            raise PersonaError(f"orb.{name} is a number from {low:g} to {high:g}.") from None
        if not low <= number <= high:
            raise PersonaError(f"orb.{name} is a number from {low:g} to {high:g}.")
        setattr(look, name, round(number, 2))
    for name in ORB_SWITCHES:
        if raw.get(name) is None:
            continue
        if not isinstance(raw[name], bool):
            raise PersonaError(f"orb.{name} is true or false.")
        setattr(look, name, raw[name])
    return look


def _merged(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    """``new`` over ``old``, part by part: the voice and the traits are merged too, not replaced whole."""
    merged = {**old, **{key: value for key, value in new.items() if key not in ("voice", "traits", "orb")}}
    for part in ("voice", "traits", "orb"):
        given = new.get(part)
        if isinstance(given, dict):
            merged[part] = {**(old.get(part) or {}), **given}
        elif given is not None:
            merged[part] = given
    return merged


def _fields(kind: type, prefix: str = "") -> set[str]:
    """The dotted field names a persona file holds: its own, and its voice's."""
    found: set[str] = set()
    for item in fields(kind):
        if item.name == "voice":
            found |= {f"{prefix}voice.{part.name}" for part in fields(Voice)}
        elif item.name == "traits":
            found |= {f"{prefix}traits.{name}" for name in neutral_traits()}
        elif item.name == "orb":
            found |= {f"{prefix}orb.{part.name}" for part in fields(OrbLook)}
        else:
            found.add(f"{prefix}{item.name}")
    return found


def _keys(raw: Any, prefix: str = "") -> set[str]:
    found: set[str] = set()
    for key, value in (raw.items() if isinstance(raw, dict) else []):
        if isinstance(value, dict):
            found |= _keys(value, f"{prefix}{key}.")
        else:
            found.add(f"{prefix}{key}")
    return found


def _dump(persona: Persona) -> str:
    data = asdict(persona)
    data.pop("slug")
    header = ("# A Qwen persona. The personality shapes how Qwen talks, never what it may do. A voice clip needs a\n"
              "# statement of who is speaking and why you may use their voice (voice.rights). traits: where each of\n"
              "# the Customize panel's sliders sits, -1 to 1 in quarters (0 is the persona's own way); grow: whether\n"
              "# it learns from what you ask for and how you talk; orb: how its orb looks (colors are #RRGGBB,\n"
              "# empty for Qwen's own amber).\n")
    return header + yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
