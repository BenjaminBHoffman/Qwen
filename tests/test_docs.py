"""The guides (FR-I5, FR-F3): every LaunchAgent is a valid plist, every command the setup guide gives exists, and the
example plug-in's own tests pass as part of this suite (through ``load_tests`` under unittest; pytest collects them
from ``testpaths`` in pyproject.toml instead)."""

from __future__ import annotations

import importlib.util
import plistlib
import re
import shlex
import unittest
from pathlib import Path

from assistant.cli import _parser
from assistant.core.launchd import Programs, agents, check_plist

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_TESTS = ROOT / "examples" / "notes-plugin" / "tests" / "test_notes_plugin.py"


def load_tests(loader: unittest.TestLoader, standard: unittest.TestSuite, pattern: str | None) -> unittest.TestSuite:
    spec = importlib.util.spec_from_file_location("example_notes_plugin_tests", EXAMPLE_TESTS)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    standard.addTests(loader.loadTestsFromModule(module))
    return standard


class SetupGuideTests(unittest.TestCase):
    guide = (ROOT / "docs" / "SETUP.md").read_text(encoding="utf-8")

    def test_every_launch_agent_is_a_valid_plist_and_is_in_the_guide(self) -> None:
        venv = Path("/Users/owner/assistant/.venv/bin")
        programs = Programs(Path("/Users/owner/assistant-home"), venv / "assistant",
                            Path("/opt/homebrew/bin/llama-server"), venv / "hindsight-api")
        made = {**agents(programs, learning=True), **agents(programs, local_model="external")}
        self.assertEqual(sorted(made), ["com.assistant.hindsight", "com.assistant.llama", "com.assistant.voice"])
        for label, plist in made.items():
            with self.subTest(label=label):
                data = plistlib.dumps(plist, fmt=plistlib.FMT_XML)
                self.assertEqual(check_plist(data, label), [])
                self.assertEqual(plistlib.loads(data), plist)
                self.assertIn(label, self.guide)

    def test_every_assistant_command_in_the_guide_exists(self) -> None:
        parser = _parser()
        commands = [line.strip() for line in re.findall(r"^\s*(assistant [^\n#`]*)", self.guide, re.MULTILINE)]
        commands += re.findall(r"`(assistant [^`]+)`", self.guide)
        self.assertGreater(len(set(commands)), 20)
        for line in commands:
            with self.subTest(command=line):
                words = [w for w in shlex.split(line.replace("…", "x"))[1:]]
                try:
                    parser.parse_args(words)
                except SystemExit as exc:
                    self.fail(f"`{line}` isn't a valid command (exit {exc.code})")

    def test_the_guide_has_twenty_three_numbered_steps(self) -> None:
        steps = re.findall(r"^## Step (\d+)\b", self.guide, re.MULTILINE)
        self.assertEqual([int(n) for n in steps], list(range(1, 24)))


class PluginGuideTests(unittest.TestCase):
    def test_the_plugin_guide_matches_the_example(self) -> None:
        guide = (ROOT / "docs" / "PLUGINS.md").read_text(encoding="utf-8")
        packaging = (ROOT / "examples" / "notes-plugin" / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('[project.entry-points."assistant.plugins"]', packaging)
        self.assertIn('notes = "notes_plugin:NotesPlugin"', packaging)
        for piece in ('[project.entry-points."assistant.plugins"]', "examples/notes-plugin", "Confirm", "BriefSection",
                      "quick=", "PluginContext"):
            self.assertIn(piece, guide)

    def test_requirements_cover_the_package_dependencies(self) -> None:
        wanted = (ROOT / "requirements.txt").read_text(encoding="utf-8")
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        block = pyproject.split("dependencies = [", 1)[1].split("]", 1)[0]
        for name in re.findall(r'"([A-Za-z0-9_.-]+)', block):
            self.assertIn(name, wanted)
