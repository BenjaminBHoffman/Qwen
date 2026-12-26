"""Listening to longer commands (decision 40): how long a pause ends a turn, Smart Turn asked later and surer in a long
one, turns up to two minutes, more of a turn said after it ended joining it, the name said as an aside, and words
shown while the owner still speaks. The audio stream is driven frame by frame or turn by turn, on a test clock."""

from __future__ import annotations

import struct
import threading
import time
import unittest
from types import SimpleNamespace

from fakes import FakeClient, FakeServer, TempHome
from test_listening import Hearing, Server, Socket

from qwenbot.models import catalog
from qwenbot.noca.cli import Noca
from qwenbot.server.core import Core
from qwenbot.util import net
from qwenbot.util.procs import Done
from qwenbot.voice.address import Addressing
from qwenbot.voice.neural import NeuralTranscriber
from qwenbot.voice.speech import TurnAudio
from qwenbot.voice.stream import FRAME_MS, PATIENCE, AudioSession, TurnDetector


def frame(loudness: float) -> bytes:
    """20 ms of 16 kHz audio, exactly ``loudness`` loud."""
    value = int(loudness * 32768)
    return struct.pack(f"<{320}h", *([value] * 320))


def quiet_after(detector: TurnDetector, speech_ms: int, most: int = 400) -> int:
    """How many milliseconds of quiet end a turn of ``speech_ms`` of speech, with nothing asked of Smart Turn."""
    for _ in range(speech_ms // FRAME_MS):
        detector.frame(0.2)
    for count in range(1, most + 1):
        if detector.frame(0.0) == "end":
            return count * FRAME_MS
    return -1


class PatienceTests(unittest.TestCase):
    def test_how_long_a_pause_ends_a_turn_for_each_patience(self):
        found = {}
        for name, preset in PATIENCE.items():
            short = quiet_after(TurnDetector(calibrate_ms=0, **preset), 400)
            long = quiet_after(TurnDetector(calibrate_ms=0, **preset), 9000)
            found[name] = (short, long)
        self.assertEqual(found["quick"], (600, 1000))  # as it was: 550 ms and a little, up to a second
        self.assertEqual(found["normal"], (760, 1600))
        self.assertEqual(found["patient"], (980, 2400))

    def test_smart_turn_is_asked_later_and_must_be_surer_in_a_long_turn(self):
        short, long = TurnDetector(smart=True, calibrate_ms=0), TurnDetector(smart=True, calibrate_ms=0)
        for _ in range(40):
            short.frame(0.2)
        for _ in range(250):
            long.frame(0.2)
        asked = {}
        for name, detector in (("short", short), ("long", long)):
            for count in range(1, 100):
                if detector.frame(0.0) == "pause":
                    asked[name] = count * FRAME_MS
                    break
        self.assertEqual(asked, {"short": 340, "long": 700})
        self.assertEqual((short.sure_needed(), long.sure_needed()), (0.5, 0.75))

    def test_a_turn_runs_two_minutes_unless_the_setting_says_otherwise(self):
        detector = TurnDetector(calibrate_ms=0)
        events = [detector.frame(0.2) for _ in range(120_000 // FRAME_MS + 2)]
        self.assertNotIn("end", events[:30_000 // FRAME_MS])  # well past the 30 s it used to be
        self.assertEqual((events.index("end") + 1) * FRAME_MS, 120_000)  # from the first sound of it
        server = Server()
        server.settings.voice.longest_turn_seconds = 45
        session = AudioSession(server, Socket())
        self.assertEqual((session.detector.most_ms, session._most_bytes), (45_000, 45 * 32_000))

    def test_the_settings_reach_the_detector(self):
        server = Server()
        server.settings.voice.patience = "patient"
        self.assertEqual(AudioSession(server, Socket()).detector.quiet_max, 2400)
        server.settings.voice.patience = "nonsense"
        self.assertEqual(AudioSession(server, Socket()).detector.quiet_max, 1600)


class SmartTurnInTheStreamTests(unittest.TestCase):
    """A pause in a long command that Smart Turn is only 60% sure ends it: answered after a short one, not after a
    long one, which waits for a longer quiet instead."""

    def run_turn(self, speech_ms: int) -> int:
        server = Server()
        server.transcriber = SimpleNamespace(listen=lambda: Hearing("Qwen, make me a tool."))
        server.smart_turn_ready = True
        server.turn_probability = lambda pcm: 0.6
        session = AudioSession(server, Socket())
        for _ in range(15):  # the room, measured
            session._frame(frame(0.001))
        for _ in range(speech_ms // FRAME_MS):
            session._frame(frame(0.05))
        for count in range(1, 400):
            session._frame(frame(0.0))
            if server.turns:
                if session._turn is not None:
                    session._turn[0].join(5)
                return count * FRAME_MS
        return -1

    def test_a_short_answer_is_answered_at_once_and_a_long_command_waits(self):
        self.assertEqual(self.run_turn(1000), 360)
        self.assertEqual(self.run_turn(4000), 3000)


class ThinkingServer(Server):
    """A brain that takes its time: each turn waits until let go (or cancelled) before it answers."""

    def __init__(self) -> None:
        super().__init__()
        self.go = threading.Event()
        self.cancels: list[threading.Event] = []

    def converse_stream(self, text, **options):
        self.turns.append((text, options))
        cancel = options.get("cancel")
        self.cancels.append(cancel)
        while not self.go.is_set() and not cancel.is_set():
            time.sleep(0.002)
        if cancel.is_set():
            return
        for item in self.replies.pop(0) if self.replies else ["On it."]:
            yield {"type": "say", "text": item}
        yield {"type": "done", "timing": {}, "follow_up": True, "ended": False}


class ContinuingTests(unittest.TestCase):
    first = "Qwen, make me a tool that tracks my running times"

    def setUp(self):
        self.now = [100.0]
        self.server, self.socket = ThinkingServer(), Socket()
        self.session = AudioSession(self.server, self.socket, clock=lambda: self.now[0])

    def tearDown(self):
        self.server.go.set()
        self.settle()

    def settle(self):
        for worker in list(threading.enumerate()):
            if worker.name == "audio-turn":
                worker.join(5)

    def end_turn(self, text: str, *, typed: bool = False) -> None:
        """The owner's turn ends with ``text`` heard; Qwen starts thinking (and, here, keeps thinking)."""
        if typed:
            self.session._start_turn(text, typed=True)
            return
        session = self.session
        session._hearing, session._barge, session._heard_ms = Hearing(text), False, 2000
        session._conversation, session._continuing = session._in_conversation(), None
        session._short, session._sessioned = session._in_short_window(), session._session_open()
        session._end_hearing()

    def speak_again(self, text: str) -> None:
        """The owner starts speaking again (as the reader would begin hearing), then that speech ends."""
        session = self.session
        self.server.transcriber = SimpleNamespace(listen=lambda: Hearing(text))
        session._begin_hearing(barge=session._busy_speaking() or session._thinking())
        self.began = list(self.states())
        session._end_hearing()

    def states(self) -> list[str]:
        return [m["state"] for m in self.socket.sent if isinstance(m, dict) and m.get("type") == "state"]

    def sent(self, kind: str) -> list[dict]:
        return [m for m in self.socket.sent if isinstance(m, dict) and m.get("type") == kind]

    def test_going_on_while_qwen_thinks_joins_the_turn_and_is_answered_whole(self):
        self.end_turn(self.first)
        self.assertTrue(self.session._thinking())
        self.now[0] += 1.5
        self.speak_again("and it should save them to a CSV file")
        self.assertEqual(self.began[-1], "hearing")  # Qwen stopped thinking to listen the moment they went on
        first_cancel = self.server.cancels[0]
        self.assertTrue(first_cancel.is_set())
        self.assertTrue(getattr(first_cancel, "superseded", False))  # the brain keeps no memory of the fragment
        merged = f"{self.first} and it should save them to a CSV file"
        self.assertEqual([text for text, _ in self.server.turns], [self.first, merged])
        self.assertEqual(self.server.turns[1][1]["continues"], self.first)
        self.assertEqual(self.sent("heard")[-1], {"type": "heard", "text": merged, "final": True})
        self.server.go.set()
        self.settle()
        self.assertEqual(self.sent("say")[-1]["text"], "On it.")

    def test_a_sound_that_isnt_words_lets_the_turn_go_on_as_it_was(self):
        self.end_turn(self.first)
        self.speak_again("")
        self.assertEqual([text for text, _ in self.server.turns], [self.first, self.first])

    def test_never_mind_drops_the_whole_turn(self):
        self.end_turn(self.first)
        self.speak_again("never mind")
        self.assertEqual(len(self.server.turns), 1)
        self.assertTrue(self.server.cancels[0].is_set())
        self.assertFalse(self.session._in_conversation())

    def test_hold_on_waits_for_the_rest(self):
        self.end_turn(self.first)
        self.speak_again("hold on")
        self.assertEqual(len(self.server.turns), 1)  # nothing answered yet
        self.now[0] += 8
        self.speak_again("for my bike rides too")
        self.assertEqual(self.server.turns[-1][0], f"{self.first} for my bike rides too")

    def test_speech_while_a_typed_request_is_thought_about_isnt_joined_to_it(self):
        self.end_turn("Qwen, what's on today?", typed=True)
        self.speak_again("Did you feed the cat?")  # to someone else in the room
        self.assertEqual(len(self.server.turns), 1)
        self.assertFalse(self.server.cancels[0].is_set())

    def test_going_on_just_after_qwen_began_answering_joins_too_but_its_own_voice_doesnt(self):
        self.server.go.set()
        answer = ("Sure, I can make that for you, with a log of every run and a weekly total that shows how far "
                  "you went.")  # long enough to still be saying it a few seconds on
        self.server.replies = [[answer], [answer]]
        self.end_turn(self.first)
        self.settle()
        self.assertTrue(self.session._busy_speaking())
        self.now[0] += 1
        self.speak_again("Sure I can make that for you with a log")  # its own voice, heard back
        self.assertEqual(len(self.server.turns), 1)
        self.now[0] += 1
        self.speak_again("and make the charts blue")
        self.settle()
        self.assertEqual(self.server.turns[-1][0], f"{self.first} and make the charts blue")
        self.assertTrue(self.sent("stop"))  # Qwen stopped to take in the rest
        self.now[0] += 5  # still saying its new answer, but well after that turn ended
        self.assertTrue(self.session._busy_speaking())
        self.server.settings.voice.barge_in = "words"  # as before decision 45: talking over it, without the
        self.speak_again("and the tables green")      # name, is nothing
        self.settle()
        self.assertEqual(len(self.server.turns), 2)
        self.server.settings.voice.barge_in = "pause"  # now: in the conversation, it yields to the owner
        self.speak_again("and the tables green")
        self.settle()
        self.assertEqual(self.server.turns[-1][0], "and the tables green")
        self.assertTrue(self.server.turns[-1][1]["follow_up"])  # the brain may still find it wasn't for it

    def test_while_qwen_thinks_the_usual_bar_hears_the_owner(self):
        self.server.transcriber = SimpleNamespace(listen=lambda: Hearing(""))
        for _ in range(15):
            self.session._frame(frame(0.001))
        bar = self.session.detector.threshold()
        self.end_turn(self.first)
        for _ in range(5):  # louder than the usual bar, softer than the one for talking over Qwen's voice
            self.session._frame(frame(bar * 1.5))
        self.assertIsNotNone(self.session._hearing)


class ConversationTests(unittest.TestCase):
    def setUp(self):
        self.now = [100.0]
        self.server, self.socket = Server(), Socket()
        self.session = AudioSession(self.server, self.socket, clock=lambda: self.now[0])

    def hear(self, text: str) -> None:
        session = self.session
        session._hearing, session._barge, session._heard_ms = Hearing(text), False, 1500
        session._conversation, session._continuing = session._in_conversation(), None
        session._short, session._sessioned = session._in_short_window(), session._session_open()
        session._end_hearing()
        if session._turn is not None:
            session._turn[0].join(5)

    def test_after_a_question_the_conversation_stays_open_twice_as_long(self):
        self.server.replies = [["What should I call it?"], ["It's noon."]]
        self.hear("Qwen, make me a tool")
        self.assertAlmostEqual(self.session._listen_until, 100 + 5 / 2.5 + 16)
        self.now[0] += 30
        self.hear("Qwen, what time is it")
        self.assertAlmostEqual(self.session._listen_until, 130 + 2 / 2.5 + 8)

    def test_the_name_as_an_aside_reaches_the_brain_which_may_stay_silent(self):
        self.hear("What's the weather like this weekend, Gwen?")
        self.assertEqual(self.server.turns[0][0], "What's the weather like this weekend, Qwen?")
        self.assertTrue(self.server.turns[0][1]["follow_up"])
        self.now[0] += 60  # the conversation has closed
        self.hear("Did you call Quinn about Saturday?")
        self.assertEqual(len(self.server.turns), 1)

    def test_more_openers_before_the_name(self):
        for said in ("Okay so um Qwen, what's up?", "Excuse me Qwen, what time is it?", "Hey there Gwen, hi"):
            with self.subTest(said=said):
                self.assertIsNotNone(Addressing().named(said))

    def test_the_built_in_spellings_count_whatever_qwen_yaml_lists(self):
        addressing = Addressing(["owen"])  # an owner's list, written before more spellings were built in
        self.assertEqual(addressing.named("Gwen, what's the weather?"), "what's the weather?")
        self.assertEqual(addressing.named("Owen, what's the weather?"), "what's the weather?")


class WordsWhileSpeakingTests(unittest.TestCase):
    def test_a_glance_gives_words_while_the_owner_speaks_and_the_turn_is_still_recognized_whole(self):
        glances: list[int] = []

        def peek(wav: bytes) -> str:
            glances.append(len(wav))
            return "Qwen, make me" if len(glances) == 1 else "Qwen, make me a tool that"

        audio = TurnAudio(lambda wav, kind: "Qwen, make me a tool that tracks runs.", peek=peek)
        audio.add(b"\0\0" * 16_000)
        self.assertEqual((glances, audio.partial()), ([], ""))  # a second in: too soon to tell
        audio.add(b"\0\0" * 8_000)
        self.assertTrue(wait_for(lambda: audio.partial() == "Qwen, make me"))
        audio.add(b"\0\0" * 24_000)  # three seconds: twice as long as the first glance, so another
        self.assertTrue(wait_for(lambda: audio.partial() == "Qwen, make me a tool that"))
        self.assertEqual(audio.finish(), "Qwen, make me a tool that tracks runs.")
        self.assertEqual(len(glances), 2)

    def test_a_failed_glance_changes_nothing(self):
        def peek(wav: bytes) -> str:
            raise RuntimeError("the server is busy")

        audio = TurnAudio(lambda wav, kind: "Qwen, hi.", peek=peek)
        audio.add(b"\0\0" * 32_000)
        time.sleep(0.05)
        self.assertEqual((audio.partial(), audio.finish()), ("", "Qwen, hi."))

    def test_the_neural_engines_glance_never_falls_back_to_the_gpu(self):
        def post(*args, **kwargs):
            raise net.NetError("speech-server is busy")

        transcriber = NeuralTranscriber(SimpleNamespace(post=post, problem=""))
        self.assertEqual(transcriber.glance(b"RIFF"), "")
        self.assertEqual(transcriber.engine, "neural-engine")
        self.assertIsInstance(transcriber.listen(), TurnAudio)


class SupersededTests(TempHome):
    def test_a_fragment_the_owner_went_on_with_leaves_no_memory(self):
        core = Core(self.home, client=FakeClient({"brain": ["Sure."]}),
                    servers={r: FakeServer(r) for r in catalog.ROLES},
                    noca=Noca("noca", runner=lambda *a, **k: Done(1, "", "")), transcriber=None, speaker=None)
        core.scheduler.release(core.scheduler.acquire("brain"))
        cancel = threading.Event()
        cancel.superseded = True  # type: ignore[attr-defined]
        cancel.set()
        list(core.brain.converse_stream("Qwen, make me a tool that", cancel=cancel))
        self.assertEqual(core.brain._history, [])
        self.assertEqual(core.journal.since(0), [])


def wait_for(condition, seconds: float = 2.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.005)
    return condition()


if __name__ == "__main__":
    unittest.main()
