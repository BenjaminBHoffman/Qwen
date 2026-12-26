"""Qwen no longer stops on its own words (decision 53), and conversation mode: the name once, or a tap on the orb,
then just talk, the way a call works, until the owner ends it or goes quiet (decision 54)."""

from __future__ import annotations

import re
import threading
import unittest
from types import SimpleNamespace

from fakes import FakeClient, FakeServer, TempHome
from test_listening import Hearing, Server, Socket

from qwenbot.agents import prompts
from qwenbot.models import catalog
from qwenbot.noca.cli import Noca
from qwenbot.server.core import Core
from qwenbot.settings import Settings, SettingsError, render
from qwenbot.util.procs import Done
from qwenbot.voice import phrases
from qwenbot.voice.address import STOPS
from qwenbot.voice.stream import AudioSession


def wait_for_turns() -> None:
    for worker in list(threading.enumerate()):
        if worker.name == "audio-turn":
            worker.join(5)


class Base(unittest.TestCase):
    def make(self, *, mode: bool = True, voice: str | None = None):
        self.now = [100.0]
        self.server, self.socket = Server(), Socket()
        self.server.settings.voice.conversation_mode = mode
        self.server.settings.voice.session_quiet_seconds = 90.0
        self.server.lifecycle = SimpleNamespace(state="awake")
        if voice is not None:
            self.server.owner_enrolled = lambda: True
            self.server.speaker_match = lambda audio: voice
        self.session = AudioSession(self.server, self.socket, clock=lambda: self.now[0])
        self.session._features = frozenset({"pause", "cue"})

    def hear(self, text: str, *, over: bool = False) -> None:
        session = self.session
        self.server.transcriber = SimpleNamespace(listen=lambda: Hearing(text))
        session._preroll.extend([b"\x01\x00" * 320] * 25)
        session._begin_hearing(barge=over and (session._busy_speaking() or session._thinking()))
        session._heard_ms = 1500
        session._end_hearing()
        wait_for_turns()

    def sent(self, kind: str) -> list[dict]:
        return [m for m in self.socket.sent if isinstance(m, dict) and m.get("type") == kind]


class OwnWordsTests(Base):
    def test_none_of_qwens_own_lines_says_a_stop_phrase(self):
        for name in dir(phrases):
            lines = getattr(phrases, name)
            if not (name.isupper() and isinstance(lines, tuple) and all(isinstance(x, str) for x in lines)):
                continue
            for line in lines:
                words = " " + " ".join(re.findall(r"[a-z']+", line.lower().replace("{c}", "").replace("{n}", ""))) + " "
                for stop in STOPS:
                    self.assertNotIn(f" {stop} ", words, f"{name}: {line!r} says {stop!r}")

    def test_its_own_one_second_heard_back_doesnt_stop_it(self):
        self.make(mode=False)
        self.server.replies.append(["Give me one second while I check the forecast for this afternoon."])
        self.hear("Qwen, what's the weather?")
        self.hear("one second", over=True)  # just as it began: where more of the owner's turn would join it
        self.assertEqual((self.sent("stop"), len(self.server.turns)), ([], 1))
        self.assertGreater(self.session._playing_until, self.now[0] + 1)
        self.now[0] = self.session._playing_until - 1  # later in the answer, while it still plays
        self.hear("one second", over=True)
        self.assertEqual(self.sent("stop"), [])

    def test_a_stop_it_wasnt_saying_still_stops_it(self):
        self.make(mode=False)
        self.server.replies.append(["Give me one second while I check the forecast for this afternoon."])
        self.hear("Qwen, what's the weather?")
        self.now[0] = self.session._playing_until - 1
        self.hear("Stop.", over=True)
        self.assertEqual(len(self.sent("stop")), 1)


class ConversationModeTests(Base):
    def test_after_the_name_once_the_owner_just_talks_until_it_goes_quiet(self):
        self.make()
        self.hear("Qwen, what's the weather?")
        self.now[0] += 60  # long past the few seconds of a follow-up
        self.assertEqual(self.session._idle_state(), "listening")
        self.hear("And what about tomorrow?")
        self.assertEqual(len(self.server.turns), 2)
        self.assertEqual(self.server.turns[-1][1].get("session"), True)  # the brain leans to answering
        self.now[0] += 91  # nothing said to Qwen for longer than session_quiet_seconds
        self.assertEqual(self.session._idle_state(), "idle")
        self.hear("Turn up the heat.")
        self.assertEqual(len(self.server.turns), 2)

    def test_without_conversation_mode_it_closes_after_a_few_seconds_as_before(self):
        self.make(mode=False)
        self.hear("Qwen, what's the weather?")
        self.now[0] += 60
        self.hear("And what about tomorrow?")
        self.assertEqual(len(self.server.turns), 1)

    def test_that_is_all_or_a_tap_on_the_orb_ends_it(self):
        self.make()
        self.hear("Qwen, what's the weather?")
        self.now[0] += 30
        self.session._control(b'{"type": "end"}')
        self.assertEqual(self.session._idle_state(), "idle")
        self.hear("And tomorrow?")
        self.assertEqual(len(self.server.turns), 1)
        self.hear("Qwen, what's the time?")
        self.now[0] += 30
        self.hear("That's all, thanks.")
        self.assertEqual((len(self.server.turns), self.session._idle_state()), (2, "idle"))

    def test_a_tap_on_the_orb_opens_it_once_the_greeting_is_said(self):
        self.make()
        self.session._saying = SimpleNamespace(
            thread=SimpleNamespace(is_alive=lambda: False), cancel=threading.Event(), last=0, seconds=1.0,
            event=SimpleNamespace(id=0, kind="listen", follow_up=False, listen=8.0))
        self.session._finish_saying()
        self.now[0] += 45
        self.hear("What's on my calendar?")
        self.assertEqual(len(self.server.turns), 1)

    def test_with_a_voiceprint_someone_else_needs_the_name_once_the_first_seconds_pass(self):
        self.make(voice="other")
        self.hear("Qwen, what's the weather?")
        self.now[0] += 3
        self.hear("And tomorrow?")  # anyone may go on for a few seconds, as before
        self.assertEqual(len(self.server.turns), 2)
        self.now[0] += 40
        self.hear("Change the channel.")
        self.assertEqual(len(self.server.turns), 2)

    def test_the_owners_voice_carries_it_through_the_session(self):
        self.make(voice="owner")
        self.hear("Qwen, what's the weather?")
        self.now[0] += 40
        self.hear("Remind me about the dentist.")
        self.assertEqual(len(self.server.turns), 2)


class LiveHandOverTests(Base):
    def test_while_live_mode_has_the_microphone_the_stream_hears_and_says_nothing(self):
        self.make()
        live = [True]
        self.server.live_active = lambda: live[0]
        self.session._frame(b"\x10\x27" * 320)
        self.assertEqual((self.session._hearing, self.sent("state")[-1]["state"]), (None, "live"))
        self.assertEqual(self.session._idle_state(), "live")
        live[0] = False
        self.assertEqual(self.session._idle_state(), "idle")


class BrainSessionTests(TempHome):
    def test_a_turn_in_the_owners_session_is_marked_to_be_answered(self):
        core = Core(self.home, client=FakeClient({"brain": ["Sunny tomorrow."]}),
                    servers={r: FakeServer(r) for r in catalog.ROLES},
                    noca=Noca("noca", runner=lambda *a, **k: Done(1, "", "")), transcriber=None, speaker=None)
        core.scheduler.release(core.scheduler.acquire("brain"))
        list(core.converse_stream("And tomorrow?", follow_up=True, session=True))
        self.assertTrue(core.client.calls[-1][1][-1]["content"].startswith(prompts.SESSION + " "))


class SettingTests(unittest.TestCase):
    def test_defaults_and_range(self):
        settings = Settings()
        self.assertTrue(settings.voice.conversation_mode)
        self.assertEqual(settings.voice.session_quiet_seconds, 90.0)
        self.assertIn("conversation_mode: true", render(settings))
        settings.voice.session_quiet_seconds = 5
        with self.assertRaises(SettingsError):
            settings.check()


if __name__ == "__main__":
    unittest.main()
