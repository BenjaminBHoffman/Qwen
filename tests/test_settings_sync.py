"""qwen.yaml and the persona files keep up with the settings each version has: new ones appear with their defaults,
old ones go, and the owner's values stay."""

from __future__ import annotations

import argparse

import yaml
from fakes import FakeClient, FakeServer, TempHome

from qwenbot import cli
from qwenbot import settings as settings_module
from qwenbot.models import catalog
from qwenbot.noca.cli import Noca
from qwenbot.personas import Personas
from qwenbot.server.core import Core
from qwenbot.util.procs import Done


class SettingsSyncTests(TempHome):
    def old_file(self):
        """A qwen.yaml from an earlier version: no voice.sensitivity or voice.pronounce, and a setting since removed."""
        raw = yaml.safe_load(settings_module.render(settings_module.Settings()))
        raw["name"] = "Jarvis"
        raw["voice"]["follow_up_seconds"] = 12.0
        del raw["voice"]["sensitivity"], raw["voice"]["pronounce"]
        raw["voice"]["old_setting"] = True
        self.home.settings_file.write_text(yaml.safe_dump(raw), encoding="utf-8")

    def test_new_settings_appear_old_ones_go_and_values_stay(self):
        self.old_file()
        synced = settings_module.sync(self.home)
        self.assertEqual((synced.added, synced.removed), (["voice.pronounce", "voice.sensitivity"],
                                                          ["voice.old_setting"]))
        raw = yaml.safe_load(self.home.settings_file.read_text(encoding="utf-8"))
        self.assertEqual((raw["voice"]["sensitivity"], raw["voice"]["pronounce"]), ("normal", []))
        self.assertNotIn("old_setting", raw["voice"])
        self.assertEqual((raw["name"], raw["voice"]["follow_up_seconds"]), ("Jarvis", 12.0))
        self.assertIn("old_setting", (self.home.config / "qwen.yaml.bak").read_text(encoding="utf-8"))
        self.assertIn("sensitivity:", self.home.settings_file.read_text(encoding="utf-8"))  # with its comment line
        self.assertFalse(settings_module.sync(self.home).changed)  # already up to date: nothing written

    def test_a_missing_file_is_written_and_a_broken_one_left_alone(self):
        self.assertTrue(settings_module.sync(self.home).created)
        self.home.settings_file.write_text("voice: [unclosed", encoding="utf-8")
        with self.assertRaisesRegex(settings_module.SettingsError, "isn't valid YAML"):
            settings_module.sync(self.home)
        self.assertEqual(self.home.settings_file.read_text(encoding="utf-8"), "voice: [unclosed")

    def test_the_file_lists_every_setting_there_is(self):
        written = yaml.safe_load(settings_module.render(settings_module.Settings()))
        self.assertEqual(settings_module._paths(written, settings_module.Settings),
                         settings_module._paths(None, settings_module.Settings))

    def test_sensitivity_must_be_one_of_three(self):
        settings = settings_module.Settings()
        settings.voice.sensitivity = "max"
        with self.assertRaisesRegex(settings_module.SettingsError, "low, normal, high"):
            settings.check()

    def test_the_command_says_what_changed_and_the_personas_follow(self):
        self.old_file()
        personas = Personas(self.home)
        personas.save({"name": "Ultron", "personality": "Menacing.", "voice": {"builtin": "am_onyx"}}, new=True)
        path = self.home.personas / "ultron.yaml"
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        del raw["voice"]["speed"]
        path.write_text(yaml.safe_dump(raw), encoding="utf-8")
        said: list[str] = []
        self.assertEqual(cli._settings(self.home, argparse.Namespace(settings_command="sync"), said.append), 0)
        self.assertIn("added voice.pronounce; added voice.sensitivity; removed voice.old_setting", said[0])
        self.assertIn("Brought the ultron persona up to date (added voice.speed)", said[1])
        self.assertEqual(yaml.safe_load(path.read_text(encoding="utf-8"))["voice"]["speed"], 1.0)
        said.clear()
        cli._settings(self.home, argparse.Namespace(settings_command="sync"), said.append)
        self.assertEqual(said, ["qwen.yaml is up to date."])

    def test_the_core_brings_the_file_up_to_date_as_it_starts(self):
        self.old_file()
        Core(self.home, client=FakeClient({}), servers={r: FakeServer(r) for r in catalog.ROLES},
             noca=Noca("noca", runner=lambda *a, **k: Done(1, "", "")), transcriber=None, speaker=None)
        self.assertIn("sensitivity:", self.home.settings_file.read_text(encoding="utf-8"))
