"""What Qwen remembers of an answer the owner cut off (decision 46): only what they heard, with a note saying where
they cut in, so a follow-up never leans on words they didn't hear."""

from __future__ import annotations

import threading
import unittest
from types import SimpleNamespace

from fakes import FakeClient, FakeServer, TempHome, call
from test_listening import Hearing, Server, Socket

from qwenbot.agents import prompts
from qwenbot.models import catalog
from qwenbot.noca.cli import Noca
from qwenbot.server.core import Core
from qwenbot.util.procs import Done
from qwenbot.voice.stream import AudioSession

SENTENCES = ["Here's the plan for your tracker, in three parts that build on each other.",
             "First it logs each run with the date, the distance, and how long it took you.",
             "Then it adds up the week and shows how far you went compared with the week before."]


class StreamTellsWhatWasHeardTests(unittest.TestCase):
    def setUp(self):
        self.now = [100.0]
        self.server, self.socket = Server(), Socket()
        self.told: list[tuple[object, list[str], str]] = []
        self.server.heard_only = lambda cancel, heard, partly="": self.told.append((cancel, heard, partly))
        self.server.settings.voice.barge_in = "listen"  # talking over Qwen decides on the words
        self.session = AudioSession(self.server, self.socket, clock=lambda: self.now[0])

    def answer(self) -> threading.Event:
        self.server.replies.append(list(SENTENCES))
        session = self.session
        session._hearing, session._barge, session._heard_ms = Hearing("Qwen, plan my running tracker."), False, 1500
        session._conversation, session._continuing = session._in_conversation(), None
        session._short, session._sessioned = session._in_short_window(), session._session_open()
        session._end_hearing()
        session._turn[0].join(5)
        self.now[0] += 5
        return session._turn[1]

    def test_an_answer_cut_off_tells_the_brain_what_was_heard_and_what_it_was_partway_through(self):
        cancel = self.answer()
        self.session._control(b'{"type": "played", "id": 1}')  # the app finished saying the first sentence
        self.server.transcriber = SimpleNamespace(listen=lambda: Hearing("Hang on, make it weekly only."))
        self.session._begin_hearing(barge=True)
        self.session._end_hearing()
        self.assertEqual(self.told, [(cancel, SENTENCES[:1], SENTENCES[1])])

    def test_the_stop_button_counts_too_but_an_answer_heard_to_the_end_needs_nothing(self):
        cancel = self.answer()
        with self.session._lock:
            self.session._interrupt()  # the app's Stop, after nothing had finished playing
        self.assertEqual(self.told, [(cancel, [], SENTENCES[0])])
        self.told.clear()
        self.answer()
        self.session._control(b'{"type": "played", "id": 6}')
        with self.session._lock:
            self.session._interrupt()
        self.assertEqual(self.told, [])

    def test_a_turn_replaced_by_a_fuller_one_isnt_trimmed_it_is_forgotten(self):
        self.answer()
        with self.session._lock:
            self.session._interrupt(superseded=True)
        self.assertEqual(self.told, [])


class BrainKeepsWhatWasHeardTests(TempHome):
    def core(self, script):
        core = Core(self.home, client=FakeClient(script), servers={r: FakeServer(r) for r in catalog.ROLES},
                    noca=Noca("noca", runner=lambda *a, **k: Done(1, "", "")), transcriber=None, speaker=None)
        core.scheduler.release(core.scheduler.acquire("brain"))
        return core

    def test_an_answer_kept_before_it_was_cut_off_is_trimmed_to_what_was_heard(self):
        core = self.core({"brain": [" ".join(SENTENCES), "Weekly only, got it."]})
        cancel = threading.Event()
        list(core.brain.converse_stream("Qwen, plan my running tracker.", cancel=cancel))
        self.assertEqual(core.brain._history[-1][-1]["content"].split(), " ".join(SENTENCES).split())
        core.heard_only(cancel, SENTENCES[:1], SENTENCES[1])
        kept = core.brain._history[-1][-1]["content"]
        self.assertEqual(kept, f"{SENTENCES[0]} {SENTENCES[1]} {prompts.CUT_PARTWAY}")
        list(core.brain.converse_stream("Hang on, make it weekly only."))
        sent = [m["content"] for m in core.client.calls[-1][1] if m["role"] == "assistant"]
        self.assertIn(kept, sent)  # the next turn sees what the owner heard, not the whole answer
        self.assertNotIn(SENTENCES[2], " ".join(str(s) for s in sent))

    def test_an_answer_cut_off_while_it_was_still_being_made_keeps_what_was_heard(self):
        core = self.core({"brain": ["Sure."]})
        cancel = threading.Event()
        core.heard_only(cancel, [], "")  # cut off before the turn was kept
        cancel.set()
        list(core.brain.converse_stream("Qwen, plan my running tracker.", cancel=cancel))
        self.assertEqual(core.brain._history[-1][-1], {"role": "assistant", "content": prompts.CUT_IN})

    def test_tool_calls_and_results_stay_as_they_were(self):
        core = self.core({"brain": [call("weather", place="Paris"), "It's sunny in Paris. Highs near twenty."]})
        core.lookup = core.brain.lookup = SimpleNamespace(weather=lambda place: "Sunny, 20 C.")
        cancel = threading.Event()
        list(core.brain.converse_stream("Qwen, weather in Paris?", cancel=cancel))
        core.heard_only(cancel, ["It's sunny in Paris."], "")
        roles = [m["role"] for m in core.brain._history[-1]]
        self.assertEqual(roles, ["user", "assistant", "tool", "assistant"])
        self.assertTrue(core.brain._history[-1][1].get("tool_calls"))
        self.assertEqual(core.brain._history[-1][-1]["content"], f"It's sunny in Paris. {prompts.CUT_IN}")

    def test_the_brain_is_told_what_the_note_means_and_never_to_write_one(self):
        self.assertIn("Never write such a note", prompts.BRAIN)


if __name__ == "__main__":
    unittest.main()
