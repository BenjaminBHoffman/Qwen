"""Talking over Qwen (decision 45): its voice is held the moment the owner talks over it, and their words decide
whether it goes on or stops. The audio stream is driven frame by frame or turn by turn, on a test clock."""

from __future__ import annotations

import threading
import unittest
from types import SimpleNamespace

from test_listening import Hearing, Server, Socket
from test_patience import frame

from qwenbot.settings import Settings, SettingsError, render
from qwenbot.voice.address import Addressing
from qwenbot.voice.stream import BARGE_COMMIT_MS, FRAME_MS, PAUSE_MOST_SECONDS, AudioSession

STORY = ("Once upon a time a lighthouse keeper kept a log of every ship that passed his rock, and every night he wrote "
         "down the weather, the wind, and the names painted on their bows, until the day a ship came with no name.")


class TalkingOverTests(unittest.TestCase):
    def setUp(self):
        self.now = [100.0]
        self.server, self.socket = Server(), Socket()
        self.server.settings.voice.barge_in = "pause"
        self.noted = []
        self.server.interrupted = lambda: self.noted.append(True)
        self.session = AudioSession(self.server, self.socket, clock=lambda: self.now[0])
        self.session._features = frozenset({"pause"})

    def tearDown(self):
        self.settle()

    def settle(self):
        for worker in list(threading.enumerate()):
            if worker.name == "audio-turn":
                worker.join(5)

    def sent(self, kind: str) -> list[dict]:
        return [m for m in self.socket.sent if isinstance(m, dict) and m.get("type") == kind]

    def ask(self, text: str = "Qwen, tell me a story.", reply: str = STORY) -> None:
        """The owner asks, by name; Qwen answers and is still saying it a while later."""
        self.server.replies.append([reply])
        session = self.session
        session._hearing, session._barge, session._heard_ms = Hearing(text), False, 1500
        session._conversation, session._continuing = session._in_conversation(), None
        session._short, session._sessioned = session._in_short_window(), session._session_open()
        session._end_hearing()
        self.settle()
        self.now[0] += 5  # well past the moment where more words would join the question (decision 40)
        self.assertTrue(session._busy_speaking())

    def talk_over(self, text: str) -> None:
        """The owner starts talking while Qwen speaks (as the reader begins hearing them), then stops."""
        session = self.session
        self.server.transcriber = SimpleNamespace(listen=lambda: Hearing(text))
        session._begin_hearing(barge=session._busy_speaking() or session._thinking())
        if session._barge and session._audible():
            session._pause()
        holds = "pause" in session._features and self.server.settings.voice.barge_in == "pause"
        self.assertEqual(self.sent("pause") != [], holds)
        session._end_hearing()
        self.settle()

    def test_the_voice_is_held_the_moment_the_owner_talks_over_it(self):
        self.ask()
        self.server.transcriber = SimpleNamespace(listen=lambda: Hearing("Mm-hmm."))
        for _ in range(300 // FRAME_MS):  # a moment of the room's quiet, which the detector measures first
            self.session._frame(frame(0.0))
        for _ in range(140 // FRAME_MS):  # louder than Qwen's own voice heard back, for 140 ms
            self.session._frame(frame(0.3))
        self.assertEqual(len(self.sent("pause")), 1)  # held at once, before a word is known
        self.assertFalse(self.session._audible())
        self.assertTrue(self.session._busy_speaking())  # still mid-answer, only held
        for _ in range(2000 // FRAME_MS):
            self.session._frame(frame(0.0))
        self.assertEqual((len(self.sent("resume")), self.sent("stop")), (1, []))  # "mm-hmm": it goes on

    def test_a_listeners_word_lets_it_go_on(self):
        self.ask()
        until = self.session._playing_until
        self.now[0] += 1.5
        self.session._pause()
        self.now[0] += 1.0  # held for a second
        self.talk_over("Yeah, right.")
        self.assertEqual((self.sent("stop"), len(self.server.turns), self.noted), ([], 1, []))
        self.assertEqual(len(self.sent("resume")), 1)
        self.assertGreater(self.session._playing_until, until)  # what's left plays later by the time it was held

    def test_its_own_voice_heard_back_lets_it_go_on(self):
        self.ask()
        self.talk_over("a lighthouse keeper kept a log of every ship that passed his rock")
        self.assertEqual((self.sent("stop"), len(self.server.turns), len(self.sent("resume"))), ([], 1, 1))

    def test_in_the_conversation_anything_else_interrupts_as_a_follow_up(self):
        self.ask()
        self.talk_over("Actually, make it a scary one.")
        self.assertEqual(len(self.sent("stop")), 1)
        self.assertEqual(self.sent("resume"), [])  # stopped, never resumed
        self.assertEqual(self.server.turns[-1][0], "Actually, make it a scary one.")
        self.assertTrue(self.server.turns[-1][1]["follow_up"])  # it may find this wasn't for it, and stay quiet
        self.assertEqual(self.noted, [True])  # a cue for Grow, toward briefer answers

    def test_yes_answers_a_question_rather_than_urging_it_on(self):
        self.ask(reply="I can make it a scary one, with a storm and a ghost ship and a keeper who hears knocking at "
                       "the door every night. Want that?")
        self.talk_over("Yes.")
        self.assertEqual(len(self.sent("stop")), 1)
        self.assertEqual(self.server.turns[-1][0], "Yes.")

    def test_stop_stops_it(self):
        self.ask()
        self.talk_over("Stop.")
        self.assertEqual((len(self.sent("stop")), len(self.server.turns), self.sent("resume")), (1, 1, []))

    def test_over_an_announcement_outside_a_conversation_nothing_changes(self):
        self.session._playing_until = self.now[0] + 5  # an update being said, no conversation open
        self.talk_over("Can you grab the door?")
        self.assertEqual((self.sent("stop"), self.server.turns, len(self.sent("resume"))), ([], [], 1))

    def test_two_seconds_of_talking_over_stops_it_without_waiting_for_the_end(self):
        self.ask()
        self.server.transcriber = SimpleNamespace(listen=lambda: Hearing("No wait, I meant the one about the ship."))
        for _ in range(300 // FRAME_MS):
            self.session._frame(frame(0.0))
        for _ in range((BARGE_COMMIT_MS + 200) // FRAME_MS):
            self.session._frame(frame(0.3))
        self.assertEqual(len(self.sent("stop")), 1)  # stopped while they're still talking
        self.assertEqual(self.session._state, "hearing")
        self.assertEqual(len(self.server.turns), 1)  # their turn isn't over yet
        for _ in range(3000 // FRAME_MS):
            self.session._frame(frame(0.0))
        self.settle()
        self.assertEqual(self.server.turns[-1][0], "No wait, I meant the one about the ship.")
        self.assertEqual(len(self.sent("stop")), 1)

    def test_an_app_that_cant_hold_its_voice_hears_the_same_decision_later(self):
        self.session._features = frozenset()
        self.ask()
        self.talk_over("Actually, make it a scary one.")
        self.assertEqual(self.sent("pause"), [])
        self.assertEqual(len(self.sent("stop")), 1)  # once the words are in
        self.assertEqual(self.server.turns[-1][0], "Actually, make it a scary one.")

    def test_with_barge_in_words_only_the_name_or_a_stop_counts(self):
        self.server.settings.voice.barge_in = "words"
        self.ask()
        self.talk_over("Actually, make it a scary one.")
        self.assertEqual((self.sent("pause"), self.sent("stop"), len(self.server.turns)), ([], [], 1))

    def test_a_held_voice_nothing_decides_goes_on_after_a_while(self):
        self.ask()
        self.session._pause()
        self.session._release_stale_hold()
        self.assertEqual(self.sent("resume"), [])  # not yet
        self.now[0] += PAUSE_MOST_SECONDS + 1
        self.session._release_stale_hold()
        self.assertEqual(len(self.sent("resume")), 1)

    def test_the_apps_hello_says_what_it_can_do(self):
        class Hello(Socket):
            def __init__(self, hello):
                super().__init__()
                self.hello = hello

            def receive(self):
                hello, self.hello = self.hello, None
                return None if hello is None else (1, hello)  # wsproto.TEXT

        for hello, features in (('{"type": "hello", "rate": 16000, "features": ["pause"]}', {"pause"}),
                                ('{"type": "hello", "rate": 16000}', set())):
            session = AudioSession(self.server, Hello(hello.encode()), clock=lambda: self.now[0])
            self.assertTrue(session._hello())
            self.assertEqual(set(session._features), features)


class ListenersWordTests(unittest.TestCase):
    def test_what_counts_as_a_listeners_word(self):
        for said in ("Mm-hmm.", "mhm", "Uh huh.", "Yeah, right.", "Oh nice!", "okay", "I see.", "haha", "All right."):
            self.assertTrue(Addressing.is_backchannel(said), said)
        for said in ("yeah but the blue one", "no", "stop", "Can you grab the door?", "", "okay okay okay okay"):
            self.assertFalse(Addressing.is_backchannel(said), said)


class BargeInSettingTests(unittest.TestCase):
    def test_words_is_the_default_listen_and_pause_are_asked_for_and_nothing_else_is_allowed(self):
        self.assertEqual(Settings().voice.barge_in, "words")  # decision 52: as it was, until asked
        self.assertIn('barge_in: "words"', render(Settings()))
        settings = Settings()
        for policy in ("listen", "pause"):
            settings.voice.barge_in = policy
            settings.check()
        settings.voice.barge_in = "shout"
        with self.assertRaises(SettingsError):
            settings.check()


if __name__ == "__main__":
    unittest.main()
