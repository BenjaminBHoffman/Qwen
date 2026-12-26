"""Only words reach the voice (decision 57), and a steady pace (decision 58)."""

from __future__ import annotations

import io
import threading
import time
import unittest
import wave
from types import SimpleNamespace

from fakes import FakeClient, FakeServer, TempHome
from test_listening import Server, Socket

from qwenbot.agents import prompts
from qwenbot.models import catalog
from qwenbot.models.client import Reply
from qwenbot.noca.cli import Noca
from qwenbot.server.core import Core
from qwenbot.settings import Settings, render
from qwenbot.util.procs import Done
from qwenbot.voice.pacing import (CLAUSE_PAUSE, MAX_CHUNK_CHARS, QUESTION_PAUSE, SENTENCE_PAUSE, Pacer, pause_after,
                                  tidy)
from qwenbot.voice.speechtext import Thoughts, for_display, for_speech
from qwenbot.voice.stream import AudioSession


def clip(seconds_quiet_before: float, seconds_sound: float, seconds_quiet_after: float, rate: int = 24000) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as made:
        made.setnchannels(1)
        made.setsampwidth(2)
        made.setframerate(rate)
        made.writeframes(b"\x00\x00" * int(rate * seconds_quiet_before)
                         + (8000).to_bytes(2, "little", signed=True) * int(rate * seconds_sound)
                         + b"\x00\x00" * int(rate * seconds_quiet_after))
    return out.getvalue()


def seconds(wav: bytes) -> float:
    with wave.open(io.BytesIO(wav)) as made:
        return made.getnframes() / made.getframerate()


class WordsOnlyTests(unittest.TestCase):
    def test_tags_thinking_links_and_symbols_never_reach_the_voice(self):
        self.assertEqual(for_speech("<speak>Going quiet.</speak>"), "Going quiet.")
        self.assertEqual(for_speech("&lt;speak&gt;Hi.&lt;/speak&gt;"), "Hi.")
        self.assertEqual(for_speech('Pause <break time="500ms"/> here.'), "Pause here.")
        self.assertEqual(for_speech("<think>the user wants the weather</think>It's 44 degrees."), "It's 44 degrees.")
        self.assertEqual(for_speech("Sure. <think>still thinking"), "Sure.")
        self.assertEqual(for_speech("See [the guide](https://example.com/a) or https://example.com/b."),
                         "See the guide or a link.")
        self.assertEqual(for_speech("**Done** \U0001F389 `code` # heading"), "Done code heading")
        self.assertEqual(for_speech("It's 5 < 6, and 20% off at $5."), "It's 5 6, and 20% off at $5.")

    def test_what_is_shown_and_remembered_keeps_markdown_but_no_tags(self):
        self.assertEqual(for_display("<speak>Going **quiet**.</speak>"), "Going **quiet**.")
        self.assertEqual(for_display("<think>plan</think>Done."), "Done.")

    def test_thinking_is_taken_out_as_a_reply_streams_in_pieces(self):
        thoughts = Thoughts()
        pieces = ["Sure. <thi", "nk>the plan is", " secret.</th", "ink> It's noon. a < b"]
        said = "".join(thoughts.feed(piece) for piece in pieces) + thoughts.flush()
        self.assertEqual(" ".join(said.split()), "Sure. It's noon. a < b")
        unfinished = Thoughts()
        self.assertEqual(unfinished.feed("Okay. <think>never closed") + unfinished.flush(), "Okay. ")

    def test_the_brain_neither_says_nor_remembers_a_reply_in_tags(self):
        home = TempHome()
        home.setUp()
        self.addCleanup(home.tearDown)
        core = Core(home.home, client=FakeClient({"brain": [Reply(content="<speak>Going quiet.</speak>")]}),
                    servers={r: FakeServer(r) for r in catalog.ROLES},
                    noca=Noca("noca", runner=lambda *a, **k: Done(1, "", "")), transcriber=None, speaker=None)
        core.scheduler.release(core.scheduler.acquire("brain"))
        said = [e["text"] for e in core.converse_stream("take five") if e["type"] == "say"]
        self.assertEqual(said, ["Going quiet."])
        kept = [m["content"] for turn in core.brain._history for m in turn if m.get("role") == "assistant"]
        self.assertEqual(kept, ["Going quiet."])
        self.assertIn("never tags, SSML, or markup", prompts.BRAIN)


class TidyTests(unittest.TestCase):
    def test_the_voices_own_silence_is_trimmed_and_a_persons_pause_added(self):
        made = tidy(clip(0.4, 1.0, 0.6), SENTENCE_PAUSE)
        self.assertAlmostEqual(seconds(made), 0.025 + 1.0 + 0.025 + SENTENCE_PAUSE, places=2)

    def test_the_pause_follows_the_words(self):
        self.assertEqual(pause_after("Is it raining?"), QUESTION_PAUSE)
        self.assertEqual(pause_after("It is."), SENTENCE_PAUSE)
        self.assertEqual(pause_after("Okay, so tomorrow looks good,"), CLAUSE_PAUSE)
        self.assertEqual(pause_after('He said "no."'), SENTENCE_PAUSE)

    def test_anything_that_isnt_plain_speech_comes_back_as_it_was(self):
        self.assertEqual(tidy(b"not a wav", 0.3), b"not a wav")
        quiet = clip(0.5, 0.0, 0.0)
        self.assertEqual(tidy(quiet, 0.3), quiet)


class PacerTests(unittest.TestCase):
    def test_what_is_ready_is_said_together_only_as_far_as_the_voice_keeps_up(self):
        pacer = Pacer()
        texts = ["Sure.", "It's 44 degrees and cloudy.", "Rain later."]
        self.assertEqual(pacer.take(texts, ahead=5.0), 1)  # no voice measured yet: one at a time
        pacer.record("It's 44 degrees and cloudy right now.", seconds=2.5, took=0.25)
        self.assertEqual(pacer.take(texts, ahead=0.0), 1)  # nothing playing: start at once
        self.assertEqual(pacer.take(texts, ahead=3.0), 3)
        slow = Pacer()
        for _ in range(6):
            slow.record("It's 44 degrees and cloudy right now.", seconds=2.5, took=2.0)
        self.assertTrue(slow.slow())
        self.assertEqual(slow.take(texts, ahead=1.0), 1)  # it couldn't make more in time
        long = ["word " * 50, "word " * 10]
        self.assertEqual(pacer.take(long, ahead=60.0), 1 if len(long[0]) + len(long[1]) > MAX_CHUNK_CHARS else 2)


class PacedStreamTests(unittest.TestCase):
    def make(self, reply, *, took=0.0):
        self.server, self.socket = Server(), Socket()
        self.server.settings.voice.steady_pace = True
        self.server.replies.append(reply)

        def voice(sentence):
            time.sleep(took)
            return clip(0.2, max(0.3, len(sentence) / 14.0), 0.3)

        self.server.voice = voice
        self.server.seconds_of = seconds
        self.session = AudioSession(self.server, self.socket)
        self.session._pacer.record("It's 44 degrees and cloudy right now.", seconds=2.5, took=0.2)

    def said(self):
        return [m["text"] for m in self.socket.sent if isinstance(m, dict) and m.get("type") == "say"]

    def answer(self):
        cancel = threading.Event()
        self.session._answer("what's the weather", cancel, None, False)

    def test_sentences_that_have_arrived_are_said_together_with_tidy_audio(self):
        self.make(["It's 44 degrees.", "Rain comes later.", "Take a coat."])
        self.answer()
        said = self.said()
        self.assertEqual(" ".join(said), "It's 44 degrees. Rain comes later. Take a coat.")
        self.assertLess(len(said), 3)  # what was ready went together
        wavs = [m for m in self.socket.sent if isinstance(m, bytes)]
        self.assertTrue(all(seconds(w) < len(t) / 14.0 + 0.4 for w, t in zip(wavs, said)))  # no voice-made gaps

    def test_tags_are_never_said_or_shown(self):
        self.make(["<speak>Going quiet.</speak>"])
        self.answer()
        self.assertEqual(self.said(), ["Going quiet."])

    def test_the_end_of_the_answer_still_closes_or_opens_the_conversation(self):
        self.make(["Bye for now."])
        self.server.ends = True
        self.answer()
        done = [m for m in self.socket.sent if isinstance(m, dict) and m.get("type") == "done"]
        self.assertEqual(len(done), 1)
        self.assertEqual(self.session._listen_until, 0.0)

    def test_a_cancelled_answer_says_nothing_more(self):
        self.make(["One.", "Two.", "Three."], took=0.05)
        cancel = threading.Event()
        worker = threading.Thread(target=self.session._answer, args=("count", cancel, None, False))
        worker.start()
        time.sleep(0.02)
        cancel.set()
        worker.join(5)
        self.assertLessEqual(len(self.said()), 1)


class SettingTests(unittest.TestCase):
    def test_steady_pace_is_on(self):
        self.assertTrue(Settings().voice.steady_pace)
        self.assertIn("steady_pace: true", render(Settings()))


if __name__ == "__main__":
    unittest.main()
