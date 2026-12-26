"""Found live (decision 52): with Qwen's voice held at once, its own echo was cut to a word or three ("I'm", "It's
44"), which the echo rules didn't catch, so Qwen took them for the owner going on and started its answer again and
again. These replay what the owner heard, and the defaults that make Qwen safe again."""

from __future__ import annotations

import threading
import time
import unittest
from types import SimpleNamespace

from fakes import TempHome
from test_listening import Hearing, Server, Socket

from qwenbot import settings as settings_module
from qwenbot.voice.address import Addressing
from qwenbot.voice.speech import TurnAudio
from qwenbot.voice.stream import SPEAKER_WAIT_SECONDS, AudioSession

WEATHER = "It's 44 degrees and cloudy right now, with rain coming in later this afternoon and overnight."


class EchoLoopTests(unittest.TestCase):
    def make(self, policy: str = "pause"):
        self.now = [100.0]
        self.server, self.socket = Server(), Socket()
        self.server.settings.voice.barge_in = policy
        self.session = AudioSession(self.server, self.socket, clock=lambda: self.now[0])
        self.session._features = frozenset({"pause", "cue"})

    def tearDown(self):
        for worker in list(threading.enumerate()):
            if worker.name == "audio-turn":
                worker.join(5)

    def ask(self, text: str, reply: str) -> None:
        self.server.replies.append([reply])
        session = self.session
        session._hearing, session._barge, session._heard_ms = Hearing(text), False, 1500
        session._conversation, session._continuing = session._in_conversation(), None
        session._short, session._sessioned = session._in_short_window(), session._session_open()
        session._end_hearing()
        session._turn[0].join(5)

    def echo(self, fragment: str) -> None:
        """Qwen's voice leaks into the microphone; it holds, as it would for the owner, and the leak ends."""
        session = self.session
        self.server.transcriber = SimpleNamespace(listen=lambda: Hearing(fragment))
        session._begin_hearing(barge=session._busy_speaking() or session._thinking())
        if session._barge and session._audible():
            session._pause()
        session._end_hearing()
        for worker in list(threading.enumerate()):
            if worker.name == "audio-turn":
                worker.join(5)

    def sent(self, kind: str) -> list[dict]:
        return [m for m in self.socket.sent if isinstance(m, dict) and m.get("type") == kind]

    def test_a_word_of_its_own_greeting_doesnt_start_the_greeting_again(self):
        self.make()
        self.ask("Hey Qwen.", "I'm here, Ben.")
        self.echo("I'm")  # just after it began: where more of the owner's turn would join it (decision 40)
        self.assertEqual(len(self.server.turns), 1)  # before: answered again, and again
        self.assertEqual((self.sent("stop"), len(self.sent("resume"))), ([], 1))

    def test_the_first_words_of_its_answer_dont_restart_it_or_interrupt_it_later(self):
        self.make()
        self.ask("Qwen, what's the weather?", WEATHER)
        self.echo("It's 44")
        self.assertEqual(len(self.server.turns), 1)
        self.now[0] += 5  # later in the answer
        self.echo("rain coming in later")
        self.assertEqual((len(self.server.turns), self.sent("stop")), (1, []))
        self.assertEqual(len(self.sent("resume")), 2)

    def test_the_words_as_its_voice_said_them_count_too(self):
        self.make()
        self.server.pronounce = lambda sentence: sentence.replace("44", "forty four")
        self.ask("Qwen, what's the weather?", WEATHER)
        self.now[0] += 5
        self.echo("forty four degrees")
        self.assertEqual((len(self.server.turns), self.sent("stop")), (1, []))

    def test_a_stop_word_it_was_saying_is_its_own_voice_unless_the_voiceprint_says_its_the_owner(self):
        self.make()
        self.ask("Qwen, any tips?",
                 "Stretch first, and stop if anything hurts, because pushing through it makes it worse.")
        self.now[0] += 5
        self.echo("Stop.")  # decision 53: heard back, its own "stop" stopped it
        self.assertEqual(self.sent("stop"), [])
        self.echo("Wait.")  # a stop word it wasn't saying still stops it
        self.assertEqual(len(self.sent("stop")), 1)

    def test_the_owners_own_voice_saying_it_does_stop_it(self):
        self.make()
        self.server.owner_enrolled = lambda: True
        self.server.lifecycle = SimpleNamespace(state="awake")
        self.server.speaker_match = lambda audio: "owner"
        self.ask("Qwen, any tips?",
                 "Stretch first, and stop if anything hurts, because pushing through it makes it worse.")
        self.now[0] += 5
        self.session._preroll.extend([b"\x01\x00" * 320] * 25)  # the voice the turn began with
        self.echo("Stop.")
        self.assertEqual(len(self.sent("stop")), 1)

    def test_the_owner_saying_something_new_still_interrupts(self):
        self.make()
        self.ask("Qwen, what's the weather?", WEATHER)
        self.now[0] += 5
        self.echo("What about Saturday instead?")
        self.assertEqual(self.server.turns[-1][0], "What about Saturday instead?")

    def test_listen_decides_on_the_words_without_holding_the_voice(self):
        self.make("listen")
        self.ask("Qwen, what's the weather?", WEATHER)
        self.now[0] += 5
        self.echo("rain coming in later")
        self.assertEqual((self.sent("pause"), self.sent("stop"), len(self.server.turns)), ([], [], 1))
        self.echo("What about Saturday instead?")
        self.assertEqual((len(self.sent("stop")), self.server.turns[-1][0]), (1, "What about Saturday instead?"))

    def test_by_default_talking_over_qwen_works_as_it_did_before(self):
        self.make("words")
        self.ask("Qwen, what's the weather?", WEATHER)
        self.now[0] += 5
        self.echo("What about Saturday instead?")
        self.assertEqual((self.sent("pause"), self.sent("stop"), len(self.server.turns)), ([], [], 1))
        self.echo("Stop.")
        self.assertEqual(len(self.sent("stop")), 1)

    def test_a_slow_voiceprint_never_holds_a_turn_up_for_long(self):
        self.make("listen")
        self.server.owner_enrolled = lambda: True
        self.server.lifecycle = SimpleNamespace(state="awake")
        self.server.speaker_match = lambda audio: time.sleep(3) or "owner"
        self.ask("Qwen, what's the weather?", WEATHER)
        self.now[0] += 5
        self.session._turn_pcm = bytearray(b"\x01\x00" * 32000)
        began = time.monotonic()
        self.echo("What about Saturday instead?")
        self.assertLess(time.monotonic() - began, SPEAKER_WAIT_SECONDS + 1.0)


class FragmentRuleTests(unittest.TestCase):
    def test_a_fragment_is_its_own_voice_only_when_every_word_is_in_what_it_said(self):
        said = ["I'm here, Ben.", WEATHER]
        for heard in ("I'm", "It's 44", "here Ben", "later this afternoon"):
            self.assertTrue(Addressing.echo(heard, said, fragment=True), heard)
        for heard in ("Saturday", "What about Saturday", "it's raining here"):
            self.assertFalse(Addressing.echo(heard, said, fragment=True), heard)
        self.assertFalse(Addressing.echo("I'm", said))  # without fragment, one word is never its own voice


class EagerRecognitionLimitTests(unittest.TestCase):
    def test_only_one_recognition_at_a_pause_runs_at_once(self):
        gate, calls = threading.Event(), []
        turn = TurnAudio(lambda wav, kind: "whole", peek=lambda wav: calls.append(1) or gate.wait(5) and "so far")
        turn.add(b"\x10\x00" * 16000)
        turn.settle()
        turn.unsettle()
        turn.settle()  # the first is still running: not started again
        gate.set()
        time.sleep(0.05)
        self.assertEqual(len(calls), 1)

    def test_the_stream_doesnt_start_it_unless_asked(self):
        calls = []
        hearing = SimpleNamespace(settle=lambda: calls.append("settle"), unsettle=lambda: calls.append("unsettle"))
        session = AudioSession(Server(), Socket())
        session._hearing = hearing
        session.detector.in_turn, session.detector._quiet_run, session.detector._last_loud = True, 400, 900
        session._settle()
        self.assertEqual(calls, [])


class RevisedDefaultsTests(TempHome):
    def test_sync_moves_the_shipped_values_that_misbehaved_and_keeps_chosen_ones(self):
        settings_module.save(self.home, settings_module.Settings())
        text = self.home.settings_file.read_text()
        text = text.replace('barge_in: "words"', 'barge_in: "pause"').replace("listening_sounds: false",
                                                                          "listening_sounds: true")
        self.home.settings_file.write_text(text)
        synced = settings_module.sync(self.home)
        self.assertEqual(synced.revised, ["voice.barge_in", "voice.listening_sounds"])
        loaded = settings_module.load(self.home)
        self.assertEqual((loaded.voice.barge_in, loaded.voice.listening_sounds), ("words", False))
        self.assertTrue(self.home.settings_file.with_name("qwen.yaml.bak").exists())
        settings_module.update(self.home, {"voice.barge_in": "listen"})
        self.assertEqual(settings_module.sync(self.home).revised, [])  # a choice of the owner's is kept
        self.assertEqual(settings_module.load(self.home).voice.barge_in, "listen")


if __name__ == "__main__":
    unittest.main()
