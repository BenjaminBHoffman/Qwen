"""Answering sooner: the turn so far is recognized the moment the owner pauses (decision 48), and a reply's first
clause is said on its own as soon as it's written (decision 49)."""

from __future__ import annotations

import threading
import time
import unittest
from types import SimpleNamespace

from fakes import FakeClient, FakeServer, TempHome
from test_listening import Server, Socket
from test_patience import frame

from qwenbot.models import catalog
from qwenbot.noca.cli import Noca
from qwenbot.server.core import Core
from qwenbot.settings import Settings, render
from qwenbot.util.procs import Done
from qwenbot.voice.converse import Sentences
from qwenbot.voice.speech import TurnAudio
from qwenbot.voice.stream import FRAME_MS, SETTLE_MS, AudioSession

SPEECH = b"\x10\x00" * 16000


class EagerRecognitionTests(unittest.TestCase):
    def test_a_turn_that_ends_at_the_pause_uses_the_words_recognized_there(self):
        whole, peeked = [], []
        turn = TurnAudio(lambda wav, kind: whole.append(wav) or "whole",
                         peek=lambda wav: peeked.append(wav) or "so far")
        turn.add(SPEECH)
        turn.settle()
        turn.add(b"\x00\x00" * 4000)  # the rest of the pause
        self.assertEqual(turn.finish(), "so far")
        self.assertEqual((len(peeked), whole), (1, []))  # recognized once, at the pause

    def test_going_on_after_the_pause_recognizes_the_whole_turn_at_its_end(self):
        whole = []
        turn = TurnAudio(lambda wav, kind: whole.append(wav) or "whole turn", peek=lambda wav: "so far")
        turn.add(SPEECH)
        turn.settle()
        turn.unsettle()
        turn.add(SPEECH)
        self.assertEqual(turn.finish(), "whole turn")
        self.assertEqual(len(whole), 1)

    def test_a_failed_or_empty_recognition_at_the_pause_changes_nothing(self):
        def broken(wav):
            raise RuntimeError("speech-server is busy")

        for peek in (broken, lambda wav: ""):
            turn = TurnAudio(lambda wav, kind: "whole", peek=peek)
            turn.add(SPEECH)
            turn.settle()
            self.assertEqual(turn.finish(), "whole")

    def test_a_slow_recognition_at_the_pause_is_waited_for_only_so_long(self):
        gate = threading.Event()
        turn = TurnAudio(lambda wav, kind: "whole", peek=lambda wav: gate.wait(5) and "late")
        turn.settle_wait = 0.05
        turn.add(SPEECH)
        turn.settle()
        began = time.monotonic()
        self.assertEqual(turn.finish(), "whole")
        self.assertLess(time.monotonic() - began, 1.0)
        gate.set()

    def test_the_stream_starts_it_at_a_pause_and_drops_it_when_the_owner_goes_on(self):
        calls = []
        hearing = SimpleNamespace(add=lambda pcm: None, partial=lambda: "", finish=lambda: "", cancel=lambda: None,
                                  settle=lambda: calls.append("settle"), unsettle=lambda: calls.append("unsettle"))
        server = Server()
        server.settings.voice.eager_recognition = True  # a trial, asked for here
        server.transcriber = SimpleNamespace(listen=lambda: hearing)
        session = AudioSession(server, Socket())
        for _ in range(300 // FRAME_MS):
            session._frame(frame(0.0))
        for _ in range(600 // FRAME_MS):
            session._frame(frame(0.2))
        for _ in range(SETTLE_MS // FRAME_MS - 1):
            session._frame(frame(0.0))
        self.assertEqual(calls, [])  # not yet
        session._frame(frame(0.0))
        self.assertEqual(calls, ["settle"])
        session._frame(frame(0.2))  # they go on
        self.assertEqual(calls, ["settle", "unsettle"])
        for _ in range(SETTLE_MS // FRAME_MS):
            session._frame(frame(0.0))
        self.assertEqual(calls, ["settle", "unsettle", "settle"])


class FirstClauseTests(unittest.TestCase):
    def feed(self, text: str, **options) -> list[str]:
        cut, out = Sentences(**options), []
        for word in text.split(" "):
            out += cut.feed(word + " ")
        return out + cut.flush()

    def test_the_first_clause_comes_on_its_own_once_it_has_a_few_words(self):
        said = self.feed("Okay so tomorrow looks good, sunny and about sixty. Bring a light jacket, though.",
                         first_clause=True)
        self.assertEqual(said, ["Okay so tomorrow looks good,", "sunny and about sixty.",
                                "Bring a light jacket, though."])  # only the first clause is split off

    def test_short_openers_numbers_and_abbreviations_dont_split(self):
        self.assertEqual(self.feed("Sure, I can do that.", first_clause=True), ["Sure, I can do that."])
        self.assertEqual(self.feed("You ran 1,000 meters today, nice.", first_clause=True),
                         ["You ran 1,000 meters today,", "nice."])
        self.assertEqual(self.feed("Try a few things first, e.g., a walk.", first_clause=True),
                         ["Try a few things first,", "e.g., a walk."])

    def test_without_it_sentences_are_cut_as_before(self):
        self.assertEqual(self.feed("Okay so tomorrow looks good, sunny and about sixty."),
                         ["Okay so tomorrow looks good, sunny and about sixty."])

    def test_the_setting_is_on_by_default_and_reaches_the_brain(self):
        self.assertTrue(Settings().voice.first_clause)
        self.assertIn("first_clause: true", render(Settings()))


class FirstClauseBrainTests(TempHome):
    def test_the_brain_says_the_first_clause_first(self):
        core = Core(self.home, client=FakeClient({"brain": ["Okay so tomorrow looks good, sunny and about sixty.",
                                                            "Okay so tomorrow looks good, sunny and about sixty."]}),
                    servers={r: FakeServer(r) for r in catalog.ROLES},
                    noca=Noca("noca", runner=lambda *a, **k: Done(1, "", "")), transcriber=None, speaker=None)
        core.scheduler.release(core.scheduler.acquire("brain"))
        said = [e["text"] for e in core.brain.converse_stream("Qwen, weather tomorrow?") if e["type"] == "say"]
        self.assertEqual(said, ["Okay so tomorrow looks good,", "sunny and about sixty."])
        core.settings.voice.first_clause = False
        said = [e["text"] for e in core.brain.converse_stream("Qwen, weather tomorrow?") if e["type"] == "say"]
        self.assertEqual(said, ["Okay so tomorrow looks good, sunny and about sixty."])


if __name__ == "__main__":
    unittest.main()
