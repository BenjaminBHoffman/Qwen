"""The LaunchAgents: one per service, each a valid plist that launchd can load (spec §3.2, FR-I5, NFR-7.3)."""

from __future__ import annotations

import plistlib
import unittest
from pathlib import Path

from assistant.core.launchd import LaunchdError, Programs, agents, app_agent_note, check_plist, write_agents
from assistant.core.localmodel import SLEEP_IDLE_SECONDS
from tests.helpers import TempDirTestCase

HOME = Path("/Users/owner/assistant-home")
PROGRAMS = Programs(HOME, Path("/Users/owner/assistant/.venv/bin/assistant"), Path("/opt/homebrew/bin/llama-server"),
                    Path("/Users/owner/assistant/.venv/bin/hindsight-api"))


class AgentTests(unittest.TestCase):
    def test_the_services_that_start_at_login(self) -> None:
        found = agents(PROGRAMS, learning=True)
        self.assertEqual(sorted(found), ["com.assistant.hindsight", "com.assistant.voice"],
                         "the job runs and the brief are Qwen's own schedules now")
        for label in ("com.assistant.voice", "com.assistant.hindsight"):
            with self.subTest(label=label):
                self.assertIs(found[label]["KeepAlive"], True)
                self.assertIs(found[label]["RunAtLoad"], True)
        self.assertEqual(found["com.assistant.voice"]["ProgramArguments"][1:], ["voice", "--serve"])

    def test_every_server_listens_only_on_loopback(self) -> None:
        found = agents(PROGRAMS, learning=True, local_model="external")
        llama = found["com.assistant.llama"]["ProgramArguments"]
        self.assertEqual(llama[llama.index("--host") + 1], "127.0.0.1")
        for flag in ("--load-mode", "--lazy-mode", "-ot", "-np"):
            self.assertIn(flag, llama)
        self.assertEqual(found["com.assistant.hindsight"]["EnvironmentVariables"]["HINDSIGHT_API_HOST"], "127.0.0.1")

    def test_hindsight_is_left_out_unless_learning_is_on(self) -> None:
        self.assertNotIn("com.assistant.hindsight", agents(PROGRAMS))
        with self.assertRaises(LaunchdError):
            agents(Programs(HOME, PROGRAMS.assistant, PROGRAMS.llama_server), learning=True)


class FileTests(TempDirTestCase):
    def test_written_files_are_valid_plists_that_pass_every_check(self) -> None:
        programs = Programs(self.tmp / "home", PROGRAMS.assistant, PROGRAMS.llama_server, PROGRAMS.hindsight)
        written = write_agents(programs, self.tmp / "LaunchAgents", learning=True, local_model="external")
        self.assertEqual(len(written), 3)
        for path in written:
            with self.subTest(path=path.name):
                data = path.read_bytes()
                self.assertTrue(data.startswith(b"<?xml"))
                self.assertEqual(plistlib.loads(data)["Label"], path.stem)
                self.assertEqual(check_plist(data, path.stem), [])
                self.assertEqual(path.stat().st_mode & 0o777, 0o644)
        self.assertTrue((programs.home / "logs").is_dir())

    def test_with_the_app_the_voice_servers_agent_is_named_for_removal(self) -> None:
        self.assertEqual(app_agent_note(self.tmp), "", "nothing to say when the agent isn't there")
        (self.tmp / "com.assistant.voice.plist").write_text("x", encoding="utf-8")
        note = app_agent_note(self.tmp)
        self.assertIn("launchctl bootout gui/$(id -u)/com.assistant.voice", note)
        self.assertIn(str(self.tmp / "com.assistant.voice.plist"), note)

    def test_the_checker_catches_what_launchd_would_reject(self) -> None:
        good = agents(PROGRAMS)["com.assistant.voice"]
        cases = {
            "not a plist": b"<plist><dict><key>Label</key>",
            "wrong label": plistlib.dumps({**good, "Label": "com.other"}),
            "relative program": plistlib.dumps({**good, "ProgramArguments": ["assistant", "voice"]}),
            "tilde": plistlib.dumps({**good, "StandardOutPath": "~/logs/voice.log"}),
            "never runs": plistlib.dumps({key: value for key, value in good.items() if key != "KeepAlive"}),
        }
        for name, data in cases.items():
            with self.subTest(name=name):
                self.assertNotEqual(check_plist(data, "com.assistant.voice"), [])


class SleepTests(unittest.TestCase):
    def test_the_local_model_sleeps_when_idle_and_never_with_mtp(self) -> None:
        programs = Programs(Path("/Users/owner/assistant-home"), Path("/opt/assistant/bin/assistant"),
                            Path("/opt/homebrew/bin/llama-server"), None)
        arguments = agents(programs, local_model="external")["com.assistant.llama"]["ProgramArguments"]
        self.assertEqual(arguments[arguments.index("--sleep-idle-seconds") + 1], str(SLEEP_IDLE_SECONDS))
        self.assertNotIn("draft-mtp", arguments)
        self.assertEqual(arguments[arguments.index("--host") + 1], "127.0.0.1")
