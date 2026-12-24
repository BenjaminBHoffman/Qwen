"""Tests for the example notes capability; the main suite runs them too (tests/test_docs.py)."""

from __future__ import annotations

import stat
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from assistant.core.notify import Notifier
from assistant.core.plugin import PluginContext, load_plugins
from assistant.core.services import start
from assistant.core.settings import Home, init_home
from assistant.voice.assistant import Assistant
from notes_plugin import NotesPlugin


class NotesPluginTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = Home(self.tmp / "home")
        init_home(self.home)
        self.home.assistant_yaml.write_text("plugins: [notes]\nnotify:\n  desktop: false\n")
        self.services = start(self.home, backends={}, builtin={"notes": NotesPlugin}, notifier=Notifier(desktop=False))
        self.assistant = Assistant(self.services)

    def say(self, text: str) -> str:
        return self.assistant.handle(text)[0].say

    def test_quick_patterns_need_no_model(self) -> None:
        self.assertEqual(self.say("note buy oat milk"), "Noted.")
        self.assertEqual(self.say("take a note that the dentist is on Friday"), "Noted.")
        reply = self.assistant.handle("read my notes")[0]
        self.assertEqual((reply.say, reply.show), ("You have 2 notes.",
                                                   "- buy oat milk\n- the dentist is on Friday"))

    def test_clearing_waits_for_a_yes(self) -> None:
        self.say("note one")
        self.assertEqual(self.say("clear my notes"), "Delete all 1 note. Should I go ahead?")
        self.assertEqual(self.say("no"), "Okay, I kept your notes.")
        self.say("clear my notes")
        self.assertEqual(self.say("yes"), "All your notes are deleted.")
        self.assertEqual(self.say("read my notes"), "You don't have any notes yet.")

    def test_its_own_storage_brief_state_and_goals(self) -> None:
        self.assertIn("0 of 3", self.say("set a goal to write 3 notes by Friday"))
        self.say("note water the plants")
        plugin = self.services.plugins[0]
        assert isinstance(plugin, NotesPlugin)
        self.assertEqual(stat.S_IMODE(plugin.path.stat().st_mode), 0o600)
        section = plugin.brief(datetime.now().astimezone() - timedelta(days=1))
        assert section is not None
        self.assertEqual((section.title, section.show), ("Notes", "- water the plants"))
        self.assertEqual(plugin.state(), "1 note written")
        self.assertIn("1 of 3", self.say("what are my goals"))

    def test_it_loads_from_its_entry_point(self) -> None:
        class EntryPoint:
            name = "notes"

            def load(self) -> type[NotesPlugin]:
                return NotesPlugin

        ctx = PluginContext(home=self.home.root, log=self.services.log)
        loaded = load_plugins(["notes"], ctx, builtin={}, entry_points=lambda: [EntryPoint()])
        self.assertEqual(([p.name for p in loaded.plugins], loaded.warnings), (["notes"], []))


if __name__ == "__main__":
    unittest.main()
