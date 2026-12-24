"""``assistant doctor`` (FR-I1): every check once, and every failure with its fix.

Guarantees:
- Each model is checked once, however many fallback lists name it: a tiny structured request must come back as
  valid JSON (a few output tokens, so a paid model's check costs a fraction of a cent). A Claude model only needs its
  key to be present, and a decision model's server must answer.
- The home folder, ``.env``'s permissions, the settings, the voice port, the speech engines, the active persona,
  how announcements reach the owner (Q-NOTE), and every capability's own checks follow. A broken setting is
  reported, never raised, so the doctor itself can't crash on bad configuration. Settings an update retired fail
  the settings check, naming the lines to delete or rename; nothing else waits on them.
- The exit status is 0 when everything passed and 1 otherwise.

Security assumptions: no check prints a key or a secret; only whether it exists.
"""

from __future__ import annotations

import os
import socket
import stat
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from . import net
from .decisions import DEFAULT_URL
from .fsutil import read_json
from .llm import Backend, LLMError
from .modelref import ModelRef, candidates
from .plugin import Check
from .services import Services, start
from .settings import ConfigError, Home, retired_settings

_PROBE = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"],
          "additionalProperties": False}
_FIXES = {
    "local": "Start the local model: `launchctl kickstart -k gui/$(id -u)/com.assistant.llama`.",
    "openai": "Check OPENAI_API_KEY in .env, and the account's credit.",
    "codex": "Install the Codex CLI and run `codex login`.",
}


def run_doctor(home: Home, *, out: Callable[[str], None] = print,
               backends: Mapping[str, Backend] | None = None) -> int:
    checks = [_home(home)]
    services: Services | None = None
    try:
        services = start(home, backends=backends)
        leftover = retired_settings(home)
        checks.append(Check("settings", not leftover, leftover or str(home.assistant_yaml),
                            "Delete or rename those lines; until then they're ignored, and nothing waits on them."))
    except ConfigError as exc:
        fix = "Fix the setting it names, then run `assistant doctor` again."
        checks.append(Check("settings", False, str(exc), fix))
    checks.extend(_env(home))
    if services is not None:
        checks.extend(_models(services))
        checks.append(_port(services))
        checks.extend(_speech(services))
        checks.append(_persona(services))
        checks.extend(_lifecycle(services))
        checks.extend(_announcements(services))
        if services.settings.learning.enabled:
            checks.append(_hindsight(services.settings.learning.url))
        checks.extend(Check("capabilities", False, warning, "Check `plugins:` in assistant.yaml.")
                      for warning in services.warnings)
        for plugin in services.plugins:
            try:
                checks.extend(plugin.doctor())
            except Exception as exc:
                checks.append(Check(plugin.name, False, f"Its checks failed: {exc}", "Run with -v for details."))
    for check in checks:
        out(f"{'✓' if check.ok else '✗'} {check.name}: {check.detail}")
        if not check.ok and check.fix:
            out(f"    Fix: {check.fix}")
    failures = sum(1 for check in checks if not check.ok)
    out("Everything checks out." if not failures else f"{failures} check{'s' if failures != 1 else ''} failed.")
    return 0 if not failures else 1


def _home(home: Home) -> Check:
    if not home.root.exists():
        return Check("home", False, f"{home.root} doesn't exist.", "Run `assistant init`.")
    return Check("home", True, str(home.root))


def _env(home: Home) -> list[Check]:
    if not home.env.exists():
        return [Check(".env", False, f"{home.env} doesn't exist.", "Run `assistant init`, then add OPENAI_API_KEY.")]
    mode = stat.S_IMODE(home.env.stat().st_mode)
    if mode & 0o077:
        return [Check(".env", False, f"{home.env} can be read by other users.", f"Run `chmod 600 '{home.env}'`.")]
    return [Check(".env", True, "chmod 600")]


def _models(services: Services) -> list[Check]:
    names: list[str] = list(candidates(services.settings.brain.model))
    names += list(candidates(services.settings.planner.model))
    for plugin in services.plugins:
        try:
            names += plugin.models()
        except Exception:
            continue
    checks = []
    for name in dict.fromkeys(names):
        ref = ModelRef.parse(name)
        if ref.provider == "anthropic":
            present = bool(os.environ.get("ANTHROPIC_API_KEY"))
            checks.append(Check(name, present, "ANTHROPIC_API_KEY is set" if present else "no ANTHROPIC_API_KEY",
                                "Add ANTHROPIC_API_KEY to .env, or take the Claude model out of the settings."))
            continue
        if ref.is_decision_model:
            checks.append(_decision_server())
            continue
        try:
            answer = services.llm.structured(name, system="Reply with ok set to true.", prompt="Health check.",
                                             schema=_PROBE, parse=_ok, step="doctor", max_output_tokens=16, timeout=60)
        except LLMError as exc:
            checks.append(Check(name, False, str(exc), _fix(services, ref.provider)))
            continue
        checks.append(Check(name, answer is not None, "answered with valid JSON" if answer else
                            "answered, but not with the JSON it was asked for", _fix(services, ref.provider)))
    return checks


def _fix(services: Services, provider: str) -> str:
    lifecycle = services.settings.lifecycle
    if provider == "local" and lifecycle.enabled and lifecycle.local_model == "managed":
        return ("The voice server starts the local model when it's needed: check that it runs "
                "(`launchctl kickstart -k gui/$(id -u)/com.assistant.voice`), and see logs/llama.err.log.")
    return _FIXES.get(provider, "See docs/SETUP.md.")


def _lifecycle(services: Services) -> list[Check]:
    """Who runs the local model, and the running voice server's state (Q-LIFE; decision 129)."""
    from .lifecycle import RemoteLifecycle, ResourceError
    from .localmodel import LlamaServer, find_llama_server, local_port

    settings = services.settings.lifecycle
    if not settings.enabled:
        return [Check("lifecycle", True, "off: the models stay loaded all the time")]
    checks = []
    if settings.local_model == "managed":
        port, binary = local_port(), find_llama_server()
        if port is None:
            checks.append(Check("local model", False, "LOCAL_LLM_URL doesn't point at this Mac, so Qwen can't run it",
                                "Point LOCAL_LLM_URL at 127.0.0.1, or set lifecycle.local_model: external."))
        elif binary is None:
            checks.append(Check("local model", False, "llama-server isn't installed", "Run `brew install llama.cpp`."))
        else:
            server = LlamaServer([binary], port=port, logs=services.home.logs, pid_file=services.home.llama_pid)
            if server.running() and server.external:
                checks.append(Check("local model", False, f"a llama-server that Qwen didn't start answers on port "
                                    f"{port} (usually the old com.assistant.llama LaunchAgent), so Qwen can't stop it "
                                    "when it dozes", "Unload it: `launchctl bootout gui/$(id -u)/com.assistant.llama`"
                                    ", or set lifecycle.local_model: external to keep it."))
    from .launchd import retired_agents

    retired = retired_agents(Path.home() / "Library" / "LaunchAgents")
    if retired:
        checks.append(Check("schedules", False, retired.split(":")[0], retired.split(" with:", 1)[-1].strip()))
    source = services.settings.planner.glimmer.strip()
    if source:
        missing = source.endswith(".gguf") and not Path(source).expanduser().is_file()
        checks.append(Check("planner", not missing, f"{source} isn't there" if missing else
                            "Muse Glimmer 1.5, started when a plan needs it",
                            "Download it as docs/SETUP.md says, or fix planner.glimmer in assistant.yaml."))
    try:
        snapshot = RemoteLifecycle(services.home.voice).snapshot()
    except ResourceError:
        snapshot = None
    checks.append(Check("lifecycle", True, f"{snapshot.get('state')}: {snapshot.get('why')}" if snapshot else
                        "the voice server isn't running; it starts the models when they're needed"))
    return checks


def _announcements(services: Services, focus: Callable[[], Any] | None = None) -> list[Check]:
    """How announcements reach the owner (Q-NOTE1 to 4): said first, then notified; quiet hours; the Mac's Focus.

    Focus that can't be read isn't a failure: quiet hours still keep Qwen quiet, and what Terminal may read says
    little about what the voice server may, so the detail says what to grant instead."""
    from .announce import QuietHours
    from .focus import focus_state

    settings, notify = services.settings.announce, services.settings.notify
    quiet = QuietHours.parse(settings.quiet_hours).describe()
    checks = [Check("announcements", True, f"said aloud first, then a notification after {settings.listen_seconds:g} "
                    f"seconds without an answer; quiet hours: {quiet}")]
    if not notify.desktop and not notify.ntfy_topic:
        checks.append(Check("notifications", False, "both notify.desktop and notify.ntfy_topic are off, so an "
                            "announcement nobody hears reaches nobody", "Set notify.desktop: true in assistant.yaml, "
                            "or a private notify.ntfy_topic."))
    if settings.focus:
        state = (focus or focus_state)()
        detail = (f"on ({state.name or 'a Focus'}), so Qwen keeps quiet" if state.on else "off" if state.on is False
                  else f"not known here ({state.why})")
        checks.append(Check("focus", True, detail))
    return checks


def _ok(data: dict[str, Any]) -> dict[str, Any]:
    if data.get("ok") is not True:
        raise ValueError("ok wasn't true")
    return data


def _decision_server() -> Check:
    url = os.environ.get("KEV_URL") or DEFAULT_URL
    try:
        response = net.request("GET", f"{url.rstrip('/')}/health", timeout=5)
    except net.NetError as exc:
        return Check("decision models", False, str(exc),
                     "Start Kev: `llama serve -hf ggml-org/Kev-4B-GGUF --port 9931`, or set KEV_URL.")
    return Check("decision models", response.status == 200, f"{url} answered {response.status}",
                 "Start the Kev server; see docs/SETUP.md.")


def _speech(services: Services) -> list[Check]:
    """Speech recognition, the voice, and the wake word if it's on (FR-I1), by what's installed."""
    import importlib.util
    import shutil

    voice = services.settings.voice

    def have(module: str) -> bool:
        return importlib.util.find_spec(module) is not None

    engine = ("Parakeet" if voice.speech_engine in ("auto", "parakeet") and have("parakeet_mlx") else
              "Whisper" if voice.speech_engine in ("auto", "whisper") and have("faster_whisper") else "")
    checks = [Check("speech recognition", bool(engine) and shutil.which("ffmpeg") is not None,
                    f"{engine}, with ffmpeg" if engine and shutil.which("ffmpeg") else
                    "ffmpeg isn't installed" if engine else "no engine is installed; typing still works",
                    "Run `brew install ffmpeg` and `pip install parakeet-mlx` (or faster-whisper).")]
    natural = voice.tts in ("auto", "kokoro") and have("mlx_audio")
    checks.append(Check("voice", natural or voice.tts == "system",
                        "Kokoro" if natural else "the Mac's own voices" if voice.tts == "system" else
                        "Kokoro isn't installed; the window uses the Mac's own voices",
                        "Run `pip install mlx-audio` for the natural voice."))
    if voice.wake_phrase:
        from ..voice.wakeword import model_target

        target = model_target(voice.wake_phrase, services.home)
        if not have("openwakeword"):
            checks.append(Check("wake word", False, "openWakeWord isn't installed", "Run `pip install openwakeword`."))
        elif target is None:
            checks.append(Check("wake word", False, f"the model for \"{voice.wake_phrase}\" isn't trained yet",
                                "Run `assistant wakeword clips`, then `assistant wakeword train` (docs/SETUP.md)."))
        else:
            trained = " (trained on this Mac)" if target.endswith(".onnx") else ""
            checks.append(Check("wake word", True, f"{voice.wake_phrase}{trained}"))
    return checks


def _hindsight(url: str) -> Check:
    try:
        net.request("GET", url, timeout=5)
    except net.NetError as exc:
        return Check("learning", False, f"Hindsight isn't reachable at {url} ({exc}).",
                     "Start it: `launchctl kickstart -k gui/$(id -u)/com.assistant.hindsight`.")
    return Check("learning", True, f"Hindsight answers at {url}")


def _port(services: Services) -> Check:
    port = services.settings.voice.port
    with socket.socket() as sock:
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            state = read_json(services.home.voice, None)
            if state and int(state.get("port", 0)) == port:
                return Check("voice port", True, f"{port} is in use by the assistant's own voice server")
            return Check("voice port", False, f"Port {port} is in use by another program.",
                         "Stop that program, or choose another voice.port in assistant.yaml.")
    return Check("voice port", True, f"{port} is free")


def _persona(services: Services) -> Check:
    """The active persona loads, and its file is current (Q-PERS3; decision 120)."""
    from ..voice.persona import load_persona, persona_path

    voice = services.settings.voice
    try:
        persona = load_persona(services.home, voice.persona)
    except ConfigError as exc:
        return Check("persona", False, str(exc), "Fix the persona file, or set voice.persona to another one.")
    outdated = persona.needs_update(persona_path(services.home, voice.persona))
    if outdated:
        return Check("persona", False, outdated, "Edit the file as it says, then run `assistant persona check`.")
    return Check("persona", True, persona.speaking(voice.kokoro_voice))
