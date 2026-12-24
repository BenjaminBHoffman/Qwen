"""Q1's groundwork: PersonaPlex is gone, and the owner's files from before the pivot keep working, with a note saying
which lines to delete or rename (``core/retired.py``; decision 120). This module and ``core/retired.py`` are the only
places that name the retired settings, on purpose."""

from __future__ import annotations

import inspect
import io
import re
import unittest
from contextlib import redirect_stderr
from pathlib import Path

from assistant.cli import _parser
from assistant.core import retired
from assistant.core.launchd import Programs, agents
from assistant.core.retired import Retired, describe, strip
from assistant.core.settings import ConfigError, load_settings, retired_settings
from assistant.voice import server
from tests.test_cli import QUIET, CliTestCase

ROOT = Path(__file__).resolve().parents[1]
OLD = QUIET + """\
voice:
  persona: jarvis
  duplex: true                     # true turns on live, back-and-forth conversation with PersonaPlex
  duplex_url: ws://127.0.0.1:8998/api/stream
  duplex_artifact: ~/personaplex-edge-q4   # where the PersonaPlex MLX download lives
  handoff: named
"""
LINES = "delete voice.duplex, voice.duplex_url, voice.duplex_artifact and voice.handoff"


class StripTests(unittest.TestCase):
    def test_only_retired_keys_go_and_renamed_ones_carry_their_value(self) -> None:
        data = {"name": "Qwen", "voice": {"port": 1, "duplex": True, "handoff": "named"}}
        found = strip(data, retired.ASSISTANT_YAML)
        self.assertEqual([item.dotted for item in found], ["voice.duplex", "voice.handoff"])
        self.assertEqual(data, {"name": "Qwen", "voice": {"port": 1}})
        persona = {"voice": {"preset": "NATM1", "handoff_voice": "bm_george", "rights": ""}}
        strip(persona, retired.PERSONA)
        self.assertEqual(persona, {"voice": {"rights": "", "builtin": "bm_george"}})
        both = {"voice": {"builtin": "af_sky", "handoff_voice": "bm_george"}}
        strip(both, retired.PERSONA)
        self.assertEqual(both, {"voice": {"builtin": "af_sky"}}, "the new name wins")

    def test_odd_shapes_are_left_to_validation(self) -> None:
        for odd in (None, "text", [], {"voice": None}, {"voice": "loud"}, {"voice": ["duplex"]}):
            with self.subTest(odd=odd):
                self.assertEqual(strip(odd, retired.ASSISTANT_YAML), [])

    def test_the_note_names_each_line_and_no_value(self) -> None:
        note = describe("a.yaml", [Retired(("voice", "duplex")), Retired(("voice", "handoff_voice"), "builtin")])
        self.assertEqual(note, f"a.yaml has settings that are no longer used ({retired.WHY}): delete voice.duplex "
                               "and rename voice.handoff_voice to voice.builtin.")
        self.assertEqual(describe("a.yaml", []), "")


class OldSettingsTests(CliTestCase):
    def test_a_file_from_before_the_pivot_still_loads(self) -> None:
        self.run_cli("init")
        self.home.assistant_yaml.write_text(OLD)
        self.assertEqual(load_settings(self.home).voice.persona, "jarvis")
        note = retired_settings(self.home)
        self.assertIn(LINES, note)
        self.assertNotIn("~/personaplex", note, "values never appear in the note")
        self.home.assistant_yaml.write_text(OLD + "  prot: 1\n")
        with self.assertRaisesRegex(ConfigError, "voice.prot isn't a setting"):
            load_settings(self.home)

    def test_init_and_the_doctor_name_the_lines_and_quiet_once_they_go(self) -> None:
        self.run_cli("init")
        self.home.assistant_yaml.write_text(OLD)
        self.assertIn(LINES, self.run_cli("init")[1])
        text = self.run_cli("doctor")[1]
        self.assertIn(f"✗ settings: {self.home.assistant_yaml} has settings that are no longer used", text)
        self.assertIn(LINES, text)
        self.assertIn("✓ persona: Jarvis, speaking with the built-in voice bm_george", text)
        self.home.assistant_yaml.write_text(QUIET)
        self.assertIn(f"✓ settings: {self.home.assistant_yaml}", self.run_cli("doctor")[1])
        self.assertNotIn("no longer used", self.run_cli("init")[1])

    def test_a_fresh_install_has_nothing_to_retire_and_speaks_as_qwen(self) -> None:
        self.run_cli("init")
        self.assertEqual(retired_settings(self.home), "")
        self.assertIn("✓ persona: Qwen, speaking with the built-in voice af_heart", self.run_cli("doctor")[1])
        self.assertEqual(load_settings(self.home).name, "Qwen")


class PersonaPlexIsGoneTests(unittest.TestCase):
    """Q1's acceptance: no PersonaPlex code, settings, or guide is left."""

    def test_no_code_or_guide_mentions_it(self) -> None:
        allowed = {ROOT / "src" / "assistant" / "core" / "retired.py", Path(__file__).resolve()}
        files = [path for folder in ("src", "tests", "examples") for path in sorted((ROOT / folder).rglob("*"))]
        files += [ROOT / name for name in ("README.md", "pyproject.toml", "requirements.txt", "docs/SETUP.md",
                                           "docs/PLUGINS.md", "docs/architecture.mermaid", "docs/workflow.mermaid")]
        found = []
        for path in files:
            if (path in allowed or "__pycache__" in path.parts or path.suffix not in
                    (".py", ".js", ".html", ".css", ".yaml", ".md", ".mermaid", ".toml", ".txt")):
                continue
            text = path.read_text(encoding="utf-8")
            if re.search(r"personaplex|duplex", text, re.IGNORECASE) or (
                    path.suffix != ".py" and re.search(r"\bConverse\b", text)):
                found.append(str(path.relative_to(ROOT)))
        self.assertEqual(found, [])

    def test_its_command_route_worklet_and_agent_are_gone(self) -> None:
        parser = _parser()
        for words in (["duplex", "serve"], ["persona", "voices"]):
            with self.subTest(words=words), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                parser.parse_args(words)
        self.assertNotIn("duplex", inspect.signature(agents).parameters)
        programs = Programs(Path("/Users/owner/assistant-home"), Path("/opt/assistant/bin/assistant"),
                            Path("/opt/homebrew/bin/llama-server"))
        self.assertEqual(sorted(agents(programs)), ["com.assistant.voice"])
        self.assertFalse({"/api/duplex", "/duplex-worklet.js"} & {path for _method, path in server._ROUTES})
        self.assertNotIn("ws:", server.CSP, "no WebSocket is allowed until something uses one")


if __name__ == "__main__":
    unittest.main()
