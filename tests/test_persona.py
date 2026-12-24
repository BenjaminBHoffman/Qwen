"""Personas (Q-PERS): swappable files naming who Qwen is and how it sounds, with a rights rule for recordings, and
files written before the Qwen pivot still loading, with a note saying what to change."""

from __future__ import annotations

import os
import unittest
from typing import Any
from unittest import mock

from assistant.cli import main
from assistant.core.services import start
from assistant.core.settings import ConfigError, CoreSettings, Home, init_home
from assistant.core.yamledit import set_scalar
from assistant.voice import app
from assistant.voice.persona import init_personas, list_personas, load_persona, persona_path, personas_dir
from tests.helpers import TempDirTestCase, free_port

# jarvis.yaml as `assistant init` wrote it before the pivot (its comments, which only explained it, left out).
OLD_JARVIS = """\
name: Jarvis
role_prompt: >-
  You are Jarvis, a calm, impeccably polite British AI assistant with a dry, understated wit. Keep replies short and
  natural, let the conversation flow, and ask a brief question when something is unclear. When asked to do
  something, such as applying to jobs, looking something up, or remembering something, say you'll see to it: the
  assistant behind you does the work and reports back.
reply_style: Speak like Jarvis, in calm, formal British English, briefly, with dry understatement.
voice:
  recording: ""
  rights: ""
  preset: NATM1
  handoff_voice: bm_george
"""
QUIET = "plugins: []\nnotify:\n  desktop: false\nbrain:\n  model: local/qwen4\n"


class PersonaTests(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.home = Home(self.tmp / "home")
        init_home(self.home)
        init_personas(self.home)
        self.folder = personas_dir(self.home)

    def write(self, text: str, name: str = "jarvis") -> None:
        (self.folder / f"{name}.yaml").write_text(text)

    def test_the_examples_load_and_qwen_is_the_default(self) -> None:
        self.assertEqual(list_personas(self.home), ["jarvis", "qwen", "ultron"])
        personas = {slug: load_persona(self.home, slug) for slug in list_personas(self.home)}
        self.assertEqual({slug: (p.name, p.voice("x"), p.recording, p.outdated) for slug, p in personas.items()},
                         {"jarvis": ("Jarvis", "bm_george", None, ()), "qwen": ("Qwen", "af_heart", None, ()),
                          "ultron": ("Ultron", "am_onyx", None, ())})
        for slug, persona in personas.items():
            with self.subTest(slug=slug):
                self.assertTrue(persona.settings.role_prompt.startswith(f"You are {persona.name},"))
                self.assertNotIn("behind you", persona.settings.role_prompt, "the role is the brain's own now")
                self.assertEqual(persona.needs_update(persona_path(self.home, slug)), "")
        self.assertEqual((CoreSettings().name, CoreSettings().voice.persona), ("Qwen", "qwen"))
        self.assertEqual(init_personas(self.home), [], "existing personas are never overwritten")

    def test_a_persona_without_a_voice_of_its_own_uses_the_default(self) -> None:
        self.write("name: Friday\nrole_prompt: You are Friday.\n", "friday")
        self.assertEqual(load_persona(self.home, "friday").voice("af_bella"), "af_bella")

    def test_a_recording_needs_a_rights_statement_and_must_be_inside_the_folder(self) -> None:
        (self.folder / "me.wav").write_bytes(b"RIFF....WAVE")
        base = ("name: Jarvis\nrole_prompt: You are Jarvis.\nvoice:\n  builtin: bm_george\n  recording: {recording}\n"
                "  rights: {rights}\n")
        self.write(base.format(recording="me.wav", rights='""'))
        with self.assertRaisesRegex(ConfigError, "voice.rights"):
            load_persona(self.home, "jarvis")
        self.write(base.format(recording="me.wav", rights="My own voice"))
        persona = load_persona(self.home, "jarvis")
        self.assertEqual(persona.recording, (self.folder / "me.wav").resolve())
        self.assertEqual(persona.speaking("af_heart"), "Jarvis, speaking with the built-in voice bm_george (its "
                                                       "recording waits for a voice-cloning engine)")
        for recording, problem in (("missing.wav", "doesn't exist"), ("../outside.wav", "must be a file in"),
                                   ("me.txt", "must be one of")):
            with self.subTest(recording=recording):
                self.write(base.format(recording=recording, rights="My own voice"))
                with self.assertRaisesRegex(ConfigError, problem):
                    load_persona(self.home, "jarvis")

    def test_mistakes_are_named_plainly(self) -> None:
        self.write("name: Jarvis\nrole_prompt: Hi\nvoices: {}\n")
        with self.assertRaisesRegex(ConfigError, "voices"):
            load_persona(self.home, "jarvis")
        with self.assertRaisesRegex(ConfigError, "available: jarvis, qwen, ultron"):
            load_persona(self.home, "friday")
        with self.assertRaisesRegex(ConfigError, "isn't a persona name"):
            load_persona(self.home, "../jarvis")
        self.write("name: Jarvis\nrole_prompt: Hi\nvoice:\n  handof_voice: bm_george\n")
        with self.assertRaisesRegex(ConfigError, "voice.handof_voice isn't a setting"):
            load_persona(self.home, "jarvis")

    def test_a_file_from_before_the_pivot_still_loads_and_says_what_to_change(self) -> None:
        path = persona_path(self.home, "jarvis")
        path.write_text(OLD_JARVIS)
        persona = load_persona(self.home, "jarvis")
        self.assertEqual(persona.voice("af_heart"), "bm_george", "handoff_voice carries over as the voice")
        self.assertEqual([item.dotted for item in persona.outdated], ["voice.preset", "voice.handoff_voice"])
        note = persona.needs_update(path)
        self.assertTrue(note.startswith(f"{path} has settings that are no longer used"))
        self.assertIn("delete voice.preset and rename voice.handoff_voice to voice.builtin", note)
        self.assertIn("Check role_prompt too", note)
        self.assertIn("delete it and run `assistant init`", note)


class PersonaCommandTests(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.home = Home(self.tmp / "home")
        self.created = self.run_cli("init")[1]

    def run_cli(self, *args: str) -> tuple[int, str]:
        lines: list[str] = []
        code = main(["--home", str(self.home.root), *args], out=lines.append)
        return code, "\n".join(lines)

    def test_init_list_and_check(self) -> None:
        self.assertIn("qwen.yaml", self.created)
        self.assertEqual(self.run_cli("persona"), (0, "  jarvis: Jarvis, speaking with the built-in voice bm_george\n"
                                                      "* qwen: Qwen, speaking with the built-in voice af_heart\n"
                                                      "  ultron: Ultron, speaking with the built-in voice am_onyx"))
        self.assertEqual(self.run_cli("persona", "check"),
                         (0, "* qwen: Qwen, speaking with the built-in voice af_heart"))
        self.assertEqual(self.run_cli("persona", "check", "ultron")[0], 0)
        code, text = self.run_cli("persona", "check", "friday")
        self.assertEqual(code, 1)
        self.assertIn("There's no persona called 'friday'", text)

    def test_an_outdated_persona_is_named_by_check_list_and_init(self) -> None:
        persona_path(self.home, "jarvis").write_text(OLD_JARVIS)
        set_scalar(self.home.assistant_yaml, ["voice", "persona"], "jarvis")
        code, text = self.run_cli("persona", "check")
        self.assertEqual(code, 1)
        self.assertIn("* jarvis: Jarvis, speaking with the built-in voice bm_george", text)
        self.assertIn("delete voice.preset and rename voice.handoff_voice to voice.builtin", text)
        self.assertEqual(self.run_cli("persona")[0], 0, "listing only informs")
        self.assertIn("jarvis.yaml has settings that are no longer used", self.run_cli("init")[1])
        persona_path(self.home, "jarvis").unlink()
        self.assertIn("Created", self.run_cli("init")[1])
        self.assertEqual(self.run_cli("persona", "check")[0], 0, "a fresh copy is current")

    def test_no_test_can_replace_the_test_process(self) -> None:
        with self.assertRaisesRegex(AssertionError, "replace the test process"):
            os.execv("/bin/sh", ["/bin/sh"])


class PersonaSpeaksTests(TempDirTestCase):
    """The active persona shapes the brain and picks the voice, in Terminal chat as in the window (Q-PERS)."""

    def setUp(self) -> None:
        super().setUp()
        self.home = Home(self.tmp / "home")
        self.enterContext(mock.patch.dict(os.environ, {"LOCAL_LLM_URL": f"http://127.0.0.1:{free_port()}/v1",
                                                       "OPENAI_API_KEY": ""}))
        main(["--home", str(self.home.root), "init"], out=lambda _line: None)
        self.home.assistant_yaml.write_text(QUIET)

    def test_the_brain_speaks_as_the_persona_in_terminal_chat_too(self) -> None:
        services = start(self.home)
        rules = app.make_assistant(services, app.current_persona(services)).rules
        self.assertIn("You are Qwen, a personal assistant who lives on the owner's Mac", rules)
        self.assertIn("Speak plainly and warmly", rules)
        made: list[dict[str, str]] = []
        real = app.Assistant

        def spy(services: Any, **kwargs: str) -> Any:
            made.append(kwargs)
            return real(services, **kwargs)

        lines = iter(["help", ""])
        written: list[str] = []
        with mock.patch.object(app, "Assistant", spy):
            app.text_chat(services, read=lambda _prompt: next(lines), write=written.append)
        self.assertIn("You are Qwen", made[0]["role"])
        self.assertEqual(written[0], "Qwen is ready. Type a request, or an empty line to stop.")

    def voice_of(self, persona: str) -> str:
        """The voice ``engines`` asks Kokoro for under ``persona``, with every speech engine stood in for."""
        set_scalar(self.home.assistant_yaml, ["voice", "persona"], persona)
        chosen: dict[str, Any] = {}
        with (mock.patch.object(app.tts, "choose", lambda _tts, **kwargs: chosen.update(kwargs)),
              mock.patch.object(app.speech, "choose", lambda *_args, **_kwargs: None),
              mock.patch.object(app.wakeword, "choose", lambda *_args, **_kwargs: None)):
            app.engines(start(self.home))
        return str(chosen["voice"])

    def test_the_speech_engine_speaks_in_the_persona_voice(self) -> None:
        self.assertEqual(self.voice_of("qwen"), "af_heart")
        self.assertEqual(self.voice_of("jarvis"), "bm_george")

    def test_a_broken_persona_never_silences_the_assistant(self) -> None:
        set_scalar(self.home.assistant_yaml, ["voice", "persona"], "nobody")
        services = start(self.home)
        with self.assertLogs("assistant.voice.app", level="WARNING"):
            self.assertIsNone(app.current_persona(services))
        self.assertIn("\nYou are Qwen, a personal assistant.", app.make_assistant(services, None).rules)


if __name__ == "__main__":
    unittest.main()
