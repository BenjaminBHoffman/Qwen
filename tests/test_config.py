"""Settings and the home folder (NFR-8.3, NFR-2.3; spec §7.2, §7.3)."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from unittest import mock

import yaml

from assistant.core.settings import (
    ASSISTANT_YAML,
    ConfigError,
    CoreSettings,
    Home,
    init_home,
    load_dotenv,
    load_settings,
    resolve_home,
)
from tests.helpers import TempDirTestCase


class SettingsTests(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.home = Home(self.tmp / "home")
        init_home(self.home)

    def settings(self, text: str) -> CoreSettings:
        self.home.assistant_yaml.write_text(text)
        return load_settings(self.home)

    def problem(self, text: str) -> str:
        with self.assertRaises(ConfigError) as caught:
            self.settings(text)
        return str(caught.exception)

    def test_the_starter_file_holds_exactly_the_defaults(self) -> None:
        self.assertEqual(load_settings(self.home), CoreSettings())
        self.assertEqual(CoreSettings.model_validate(yaml.safe_load(ASSISTANT_YAML)), CoreSettings())
        defaults = CoreSettings()
        self.assertEqual((defaults.voice.port, defaults.tasks.max_parallel, defaults.brain.model),
                         (8765, 2, ["local/qwen4", "openai/gpt-6-luna@low"]))

    def test_problems_name_the_file_and_the_setting(self) -> None:
        cases = {
            "voice:\n  prot: 9000\n": "voice.prot isn't a setting",
            "voice:\n  port: 99999\n": "voice.port:",
            "tasks:\n  max_parallel: zero\n": "tasks.max_parallel:",
            "brain:\n  model: gpt-6-luna\n": "brain.model:",
            "brief:\n  time: 8.30am\n": "brief.time must be",
            "plugins: [Jobs!]\n": "plugins:",
            "voice: [1, 2\n": "isn't valid YAML at line",
            "- just a list\n": "must hold settings",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                message = self.problem(text)
                self.assertIn(expected, message)
                self.assertIn(str(self.home.assistant_yaml), message)

    def test_a_missing_file_says_to_run_init(self) -> None:
        self.home.assistant_yaml.unlink()
        with self.assertRaises(ConfigError) as caught:
            load_settings(self.home)
        self.assertIn("assistant init", str(caught.exception))

    def test_an_unquoted_off_still_means_no_wake_word(self) -> None:
        self.assertIsNone(self.settings("voice:\n  wake_word: off\n").voice.wake_phrase)
        self.assertEqual(self.settings("voice:\n  wake_word: hey_jarvis\n").voice.wake_phrase, "hey_jarvis")


class HomeTests(TempDirTestCase):
    def test_init_creates_the_starter_files_and_never_overwrites(self) -> None:
        home = Home(self.tmp / "home")
        created = init_home(home)
        self.assertEqual(sorted(path.name for path in created), [".env", "assistant.yaml", "contacts.yaml"])
        self.assertEqual(stat.S_IMODE(home.env.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(home.contacts.stat().st_mode), 0o600, "contacts are private too")
        home.assistant_yaml.write_text("name: Jarvis\n")
        self.assertEqual(init_home(home), [])
        self.assertEqual(home.assistant_yaml.read_text(), "name: Jarvis\n")

    def test_the_home_comes_from_the_option_then_the_environment_then_the_default(self) -> None:
        self.assertEqual(resolve_home("/tmp/a", {"ASSISTANT_HOME": "/tmp/b"}).root, Path("/tmp/a"))
        self.assertEqual(resolve_home(None, {"ASSISTANT_HOME": "/tmp/b"}).root, Path("/tmp/b"))
        self.assertEqual(resolve_home(None, {}).root, Path.home() / "assistant-home")

    def test_dotenv_fills_only_what_is_unset_and_is_kept_private(self) -> None:
        home = Home(self.tmp / "home")
        init_home(home)
        home.env.write_text("# comment\nOPENAI_API_KEY='sk-test-not-real'\nexport LOCAL_LLM_URL=http://x\nEMPTY=\n")
        os.chmod(home.env, 0o644)
        environ = {"LOCAL_LLM_URL": "http://already-set"}
        with self.assertLogs("assistant.core.settings", level="WARNING") as logs:
            values = load_dotenv(home, environ)
        self.assertEqual(environ, {"LOCAL_LLM_URL": "http://already-set", "OPENAI_API_KEY": "sk-test-not-real"})
        self.assertEqual(values["EMPTY"], "")
        self.assertEqual(stat.S_IMODE(home.env.stat().st_mode), 0o600)
        self.assertNotIn("sk-test-not-real", "".join(logs.output))
        home.env.write_text("NOT A SETTING\n")
        with mock.patch.dict(os.environ, {}), self.assertRaises(ConfigError) as caught:
            load_dotenv(home, {})
        self.assertIn("line 1", str(caught.exception))
