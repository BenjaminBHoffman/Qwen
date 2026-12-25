"""Who Qwen answers (decision 28): its name at the start of a sentence, an open conversation, and its own updates;
everything else in the room is dropped. The audio stream is driven turn by turn, with a clock the test controls."""

from __future__ import annotations

import threading
import unittest
from types import SimpleNamespace

from fakes import FakeClient, FakeServer, TempHome

from qwenbot.agents import brain as brain_module
from qwenbot.models import catalog
from qwenbot.noca.cli import Noca
from qwenbot.server.core import Core
from qwenbot.util.procs import Done
from qwenbot.voice.address import Addressing
from qwenbot.voice.stream import AudioSession


class AddressingTests(unittest.TestCase):
    def setUp(self):
        self.addressing = Addressing(["qwen", "gwen", "quinn", "jarvis"])

    def test_the_name_at_the_start_of_a_sentence_and_nothing_else(self):
        named = self.addressing.named
        self.assertEqual(named("Qwen, what's the time?"), "what's the time?")
        self.assertEqual(named("Hey Gwen, are you there?"), "are you there?")
        self.assertEqual(named("That's nice. Qwen, remind me later."), "remind me later.")
        self.assertEqual(named("Jarvis, status report."), "status report.")
        self.assertEqual(named("Qwen."), "")
        for other in ("When I got home it was raining.", "I told Qwen about it.", "Qwenty one.", "The quinn."):
            self.assertIsNone(named(other), other)

    def test_stops_wakes_and_qwens_own_voice(self):
        self.assertTrue(self.addressing.is_stop("Stop."))
        self.assertTrue(self.addressing.is_stop("Wait, wait."))
        self.assertFalse(self.addressing.is_stop("Stop the music in the kitchen now."))
        self.assertTrue(self.addressing.is_wake("wake up."))
        self.assertTrue(self.addressing.echo("the weather is sunny today", ["The weather today is sunny."]))
        self.assertFalse(self.addressing.echo("can you stop", ["The weather today is sunny."]))


class Hearing:
    def __init__(self, text: str, partial: str = "") -> None:
        self.text, self.words_so_far = text, partial
        self.finished = self.cancelled = False

    def add(self, pcm: bytes) -> None:
        pass

    def partial(self) -> str:
        return self.words_so_far

    def finish(self) -> str:
        self.finished = True
        return self.text

    def cancel(self) -> None:
        self.cancelled = True


class Server:
    """What the audio stream asks of the core, recording every turn that reaches the brain."""

    def __init__(self) -> None:
        self.transcriber = SimpleNamespace(listen=lambda: Hearing(""))
        self.lifecycle = SimpleNamespace(state="dozing")
        self.settings = SimpleNamespace(voice=SimpleNamespace(follow_up_seconds=8.0, needs_name=True))
        self.turns: list[tuple[str, dict]] = []
        self.replies: list[list[str]] = []
        self.woken = 0

    def converse_stream(self, text, **options):
        self.turns.append((text, options))
        for item in self.replies.pop(0) if self.replies else ["It's noon."]:
            yield {"type": "silent"} if item == "<silent>" else {"type": "say", "text": item}
        yield {"type": "done", "timing": {}, "follow_up": True}

    def voice(self, sentence):
        return None

    def seconds_of(self, audio):
        return 1.0

    def listening(self):
        self.woken += 1


class Socket:
    def __init__(self) -> None:
        self.sent: list[object] = []

    def send_json(self, message) -> None:
        self.sent.append(message)

    def send_bytes(self, data) -> None:
        self.sent.append(data)

    def receive(self):
        return None

    def close(self) -> None:
        pass


class StreamTests(unittest.TestCase):
    def setUp(self):
        self.now = [100.0]
        self.server, self.socket = Server(), Socket()
        self.session = AudioSession(self.server, self.socket, clock=lambda: self.now[0])

    def hear(self, text: str, *, barge: bool = False, ms: int = 1200) -> Hearing:
        """A turn of ``text`` ends, as the reader would end it; waits for any answer to finish."""
        hearing = Hearing(text)
        session = self.session
        session._hearing, session._barge, session._heard_ms = hearing, barge, ms
        session._conversation = session._in_conversation()
        session._end_hearing()
        if session._turn is not None:
            session._turn[0].join(5)
        return hearing

    def sent(self, kind: str) -> list[dict]:
        return [m for m in self.socket.sent if isinstance(m, dict) and m.get("type") == kind]

    def test_speech_without_the_name_is_dropped_unseen(self):
        self.hear("I told her we'd be there by six.")
        self.assertEqual(self.server.turns, [])
        self.assertEqual([m["text"] for m in self.sent("heard")], [])  # never shown

    def test_the_name_starts_a_conversation_that_stays_open_for_a_few_seconds(self):
        self.hear("Qwen, what time is it?")
        self.assertEqual(self.server.turns, [("Qwen, what time is it?", self.server.turns[0][1])])
        self.assertNotIn("follow_up", self.server.turns[0][1])
        self.assertEqual(self.sent("say")[0]["text"], "It's noon.")
        self.assertTrue(self.session._in_conversation())
        self.hear("And tomorrow?")  # no name needed while it's open
        self.assertEqual(self.server.turns[1][0], "And tomorrow?")
        self.assertTrue(self.server.turns[1][1]["follow_up"])
        self.now[0] += 30  # the conversation has ended
        self.hear("Okay, I'll call her back.")
        self.assertEqual(len(self.server.turns), 2)

    def test_a_follow_up_the_brain_finds_isnt_for_qwen_is_left_unsaid(self):
        self.hear("Qwen, what time is it?")
        self.server.replies = [["<silent>"]]
        said = len(self.sent("say"))
        until = self.session._listen_until
        self.hear("Yeah, put it on the table.")
        self.assertEqual(len(self.sent("say")), said)  # nothing spoken
        self.assertEqual(self.sent("heard")[-1]["text"], "")  # what was shown is cleared
        self.assertEqual(self.session._listen_until, until)  # and the conversation isn't lengthened

    def test_talking_over_qwen_stops_it_only_when_told_to(self):
        self.session._playing_until = self.now[0] + 5  # Qwen is speaking
        self.hear("Can you grab the door?", barge=True)
        self.assertEqual(self.sent("stop"), [])
        self.hear("Stop.", barge=True)
        self.assertEqual(len(self.sent("stop")), 1)
        self.assertEqual(self.server.turns, [])
        self.session._playing_until = self.now[0] + 5
        self.hear("Qwen, what's the weather?", barge=True)
        self.assertEqual(len(self.sent("stop")), 2)
        self.assertEqual(self.server.turns[-1][0], "Qwen, what's the weather?")

    def test_qwens_own_voice_heard_back_is_ignored(self):
        self.session._recent.append("Qwen here, the weather is sunny today.")
        self.session._playing_until = self.now[0] + 5
        self.hear("Qwen here the weather is sunny today", barge=True)
        self.assertEqual((self.sent("stop"), self.server.turns), ([], []))

    def test_the_name_alone_is_answered_with_im_listening(self):
        self.hear("Hey Qwen.")
        self.assertEqual((self.server.woken, self.server.turns), (1, []))

    def test_a_knock_outside_a_conversation_isnt_even_recognised(self):
        hearing = self.hear("", ms=200)
        self.assertTrue(hearing.cancelled)
        self.assertFalse(hearing.finished)

    def test_words_appear_only_once_they_are_for_qwen(self):
        session = self.session
        session._hearing, session._conversation, session._barge = Hearing("", partial="so then we"), False, False
        session._show_partial()
        self.assertEqual(self.sent("heard"), [])
        session._hearing = Hearing("", partial="Qwen, what's")
        session._show_partial()
        self.assertEqual(self.sent("heard")[-1]["text"], "Qwen, what's")
        self.assertEqual(session._state, "hearing")

    def test_without_needs_name_everything_is_answered_while_awake(self):
        self.server.settings.voice.needs_name = False
        self.server.lifecycle.state = "awake"
        self.hear("What's for dinner?")
        self.assertEqual(self.server.turns[0][0], "What's for dinner?")


class BrainSilenceTests(TempHome):
    def core(self, script, *, warm=True):
        core = Core(self.home, client=FakeClient(script), servers={r: FakeServer(r) for r in catalog.ROLES},
                    noca=Noca("noca", runner=lambda *a, **k: Done(1, "", "")), transcriber=None, speaker=None)
        if warm:
            core.scheduler.release(core.scheduler.acquire("brain"))
        return core

    def test_a_follow_up_that_isnt_for_qwen_is_neither_said_nor_remembered(self):
        core = self.core({"brain": ["<silent>"]})
        events = list(core.brain.converse_stream("Yeah, put it on the table.", follow_up=True))
        self.assertEqual([e["type"] for e in events], ["silent", "done"])
        self.assertEqual(core.brain._history, [])
        self.assertTrue(core.client.calls[-1][1][-1]["content"].startswith("[heard, not addressed by name] "))

    def test_a_follow_up_for_qwen_is_answered_and_remembered(self):
        core = self.core({"brain": ["Tomorrow is sunny."]})
        said = [e["text"] for e in core.brain.converse_stream("And tomorrow?", follow_up=True) if e["type"] == "say"]
        self.assertEqual(said, ["Tomorrow is sunny."])
        self.assertEqual(len(core.brain._history), 1)

    def test_a_cold_brain_doesnt_announce_itself_for_a_follow_up(self):
        core = self.core({"brain": ["<silent>"]}, warm=False)
        events = list(core.brain.converse_stream("mm-hmm", follow_up=True))
        self.assertNotIn("One moment, I'm waking up.", [e.get("text") for e in events])

    def test_only_an_opening_like_silent_is_held_back(self):
        opening = brain_module._Opening(True)
        self.assertEqual(opening.feed("Sure"), ("Sure", False))  # passed on at once
        opening = brain_module._Opening(True)
        self.assertEqual(opening.feed(" <si"), ("", False))
        self.assertEqual(opening.feed("lence>"), ("", True))
        opening = brain_module._Opening(True)
        self.assertEqual(opening.feed("<b"), ("<b", False))


class CoreListeningTests(TempHome):
    def make(self):
        return Core(self.home, client=FakeClient({}), servers={r: FakeServer(r) for r in catalog.ROLES},
                    noca=Noca("noca", runner=lambda *a, **k: Done(1, "", "")), transcriber=None, speaker=None)

    def test_im_listening_is_said_once_when_the_wake_phrase_and_the_stream_both_hear_it(self):
        core = self.make()
        core.listening()
        core.listening()
        self.assertEqual([e.say for e in core.events.recent(10) if e.kind == "listen"], ["I'm listening."])
        self.assertEqual(core.lifecycle.state, "awake")

    def test_the_active_personas_name_counts_too(self):
        core = self.make()
        core.personas.save({"name": "Jarvis", "personality": "Formal.", "voice": {"builtin": "bm_george"}}, new=True)
        self.assertIsNone(core.addressing.named("Jarvis, status."))
        core.use_persona("jarvis")
        self.assertEqual(core.addressing.named("Jarvis, status."), "status.")
        self.assertEqual(core.addressing.named("Qwen, status."), "status.")  # Qwen's own name still works


if __name__ == "__main__":
    unittest.main()
