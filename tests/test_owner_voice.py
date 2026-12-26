"""The owner's own voice keeps a conversation open for minutes without the name (decision 47); anyone else's, a few
seconds, as before; and a voice that isn't the owner's can't stop Qwen by talking over it."""

from __future__ import annotations

import threading
import unittest
from types import SimpleNamespace

from fakes import FakeClient, FakeServer, TempHome
from test_listening import Hearing, Server, Socket
from test_patience import frame

from qwenbot.models import catalog
from qwenbot.noca.cli import Noca
from qwenbot.server.core import Core
from qwenbot.settings import Settings, SettingsError, render
from qwenbot.util.procs import Done
from qwenbot.voice.stream import BARGE_COMMIT_MS, FRAME_MS, AudioSession
from qwenbot.voice.voiceid import VoiceID

STORY = ("Once upon a time a lighthouse keeper kept a log of every ship that passed his rock, and every night he wrote "
         "down the weather, the wind, and the names painted on their bows, until the day a ship came with no name.")


class OwnerServer(Server):
    """The stream's server, with a voiceprint: ``voice`` says whose voice each turn is."""

    def __init__(self, voice: str = "owner", enrolled: bool = True) -> None:
        super().__init__()
        self.voice_is, self.enrolled, self.checked = voice, enrolled, []
        self.lifecycle = SimpleNamespace(state="awake")
        self.settings.voice.conversation_seconds = 120.0
        self.settings.voice.barge_in = "pause"

    def owner_enrolled(self):
        return self.enrolled

    def speaker_match(self, audio):
        self.checked.append(len(audio))
        return self.voice_is if self.enrolled else "unknown"


class OwnerVoiceTests(unittest.TestCase):
    def make(self, **options):
        self.now = [100.0]
        self.server, self.socket = OwnerServer(**options), Socket()
        self.session = AudioSession(self.server, self.socket, clock=lambda: self.now[0])
        self.session._features = frozenset({"pause"})

    def tearDown(self):
        for worker in list(threading.enumerate()):
            if worker.name == "audio-turn":
                worker.join(5)

    def hear(self, text: str, *, ms: int = 1500) -> None:
        session = self.session
        session._hearing, session._barge, session._heard_ms = Hearing(text), False, ms
        session._turn_pcm = bytearray(b"\x01\x00" * 16000 * 2)  # two seconds of a voice
        session._conversation, session._continuing = session._in_conversation(), None
        session._short, session._sessioned = session._in_short_window(), session._session_open()
        session._end_hearing()
        if session._turn is not None:
            session._turn[0].join(5)

    def sent(self, kind: str) -> list[dict]:
        return [m for m in self.socket.sent if isinstance(m, dict) and m.get("type") == kind]

    def test_your_voice_keeps_the_conversation_open_for_minutes_without_the_name(self):
        self.make()
        self.hear("Qwen, what's the weather?")
        self.now[0] += 45  # long past the few seconds anyone may go on
        self.assertFalse(self.session._in_conversation())
        self.assertEqual(self.session._idle_state(), "listening")  # the orb still says it's listening
        self.hear("And what about tomorrow?")
        self.assertEqual(self.server.turns[-1][0], "And what about tomorrow?")
        self.assertTrue(self.server.turns[-1][1]["follow_up"])  # it may still find it wasn't for it
        self.assertTrue(self.server.checked)  # whose voice it was, told beside recognition
        self.now[0] += 125  # two minutes after that answer: the name again
        self.hear("Okay, I'll call her back.")
        self.assertEqual(len(self.server.turns), 2)

    def test_a_quick_yes_minutes_in_isnt_taken_for_a_knock(self):
        self.make()
        self.hear("Qwen, should I bring an umbrella?")
        self.now[0] += 30
        self.hear("Yes.", ms=200)
        self.assertEqual(self.server.turns[-1][0], "Yes.")

    def test_someone_elses_voice_needs_the_name_after_the_first_few_seconds(self):
        self.make(voice="other")
        self.hear("Qwen, what's the weather?")
        self.now[0] += 3
        self.hear("And tomorrow?")  # within the few seconds anyone may go on, as before
        self.assertEqual(len(self.server.turns), 2)
        self.now[0] += 45
        self.hear("Turn up the heat.")
        self.assertEqual(len(self.server.turns), 2)

    def test_without_a_voiceprint_it_closes_after_a_few_seconds_as_before(self):
        self.make(enrolled=False)
        self.hear("Qwen, what's the weather?")
        self.now[0] += 45
        self.assertEqual(self.session._idle_state(), "idle")
        self.hear("And what about tomorrow?")
        self.assertEqual((len(self.server.turns), self.server.checked), (1, []))  # nothing to check against

    def test_never_mind_closes_it_for_your_voice_too_and_so_does_dozing(self):
        self.make()
        self.hear("Qwen, what's the weather?")
        self.hear("Never mind.")
        self.now[0] += 45
        self.hear("And what about tomorrow?")
        self.assertEqual(len(self.server.turns), 1)
        self.hear("Qwen, what's the weather?")
        self.server.lifecycle.state = "dozing"
        self.now[0] += 45
        self.hear("And what about tomorrow?")
        self.assertEqual(len(self.server.turns), 2)

    def test_talking_over_qwen_in_a_voice_that_isnt_yours_lets_it_go_on(self):
        self.make(voice="other")
        self.server.replies.append([STORY])
        self.hear("Qwen, tell me a story.")
        self.now[0] += 5
        self.server.transcriber = SimpleNamespace(listen=lambda: Hearing("Who wants more pasta?"))
        self.session._begin_hearing(barge=True)
        self.session._pause()
        self.session._turn_pcm = bytearray(b"\x01\x00" * 16000 * 2)
        self.session._end_hearing()
        self.assertEqual((self.sent("stop"), len(self.sent("resume")), len(self.server.turns)), ([], 1, 1))

    def test_two_seconds_of_someone_else_talking_over_it_doesnt_stop_it(self):
        self.make(voice="other")
        self.server.replies.append([STORY])
        self.hear("Qwen, tell me a story.")
        self.now[0] += 5
        self.server.transcriber = SimpleNamespace(listen=lambda: Hearing("So then I told him to take the left road."))
        for _ in range(300 // FRAME_MS):
            self.session._frame(frame(0.0))
        for _ in range((BARGE_COMMIT_MS + 200) // FRAME_MS):
            self.session._frame(frame(0.3))
        self.assertEqual((self.sent("stop"), len(self.sent("resume"))), ([], 1))  # it went on
        self.assertIsNone(self.session._hearing)  # and what they said was dropped


class Embedder:
    def __init__(self, vector):
        self.vector = vector

    def embed(self, pcm16):
        return self.vector


class SpeakerMatchTests(TempHome):
    def test_the_voiceprint_tells_the_owner_from_someone_else_and_says_when_it_cant(self):
        core = Core(self.home, client=FakeClient({}), servers={r: FakeServer(r) for r in catalog.ROLES},
                    noca=Noca("noca", runner=lambda *a, **k: Done(1, "", "")), transcriber=None, speaker=None)
        clip = b"\x01\x00" * 16000 * 2
        self.assertEqual(core.speaker_match(clip), "unknown")  # no voiceprint yet
        (core.home.data / "voiceprint.json").write_text('{"embedding": [1.0, 0.0, 0.0]}')
        core._enrolled_checked = -1e9
        core.voiceid = VoiceID(core.home.data / "voiceprint.json", Embedder([0.9, 0.1, 0.0]))
        self.assertEqual(core.speaker_match(clip), "owner")
        core.voiceid = VoiceID(core.home.data / "voiceprint.json", Embedder([0.0, 1.0, 0.0]))
        self.assertEqual(core.speaker_match(clip), "other")
        self.assertEqual(core.speaker_match(clip[:8000]), "unknown")  # a quarter of a second: too short to tell
        core.voiceid = VoiceID(core.home.data / "voiceprint.json", Embedder(None))
        self.assertEqual(core.speaker_match(clip), "unknown")  # speech-server down


class ConversationSettingTests(unittest.TestCase):
    def test_defaults_and_ranges(self):
        settings = Settings()
        self.assertEqual((settings.voice.conversation_seconds, settings.voice.owner_voice_match), (120.0, 0.4))
        text = render(settings)
        self.assertIn("conversation_seconds: 120", text)
        self.assertIn("owner_voice_match: 0.4", text)
        settings.voice.conversation_seconds = 0
        settings.check()  # off
        for name, value in (("conversation_seconds", -1), ("conversation_seconds", 4000), ("owner_voice_match", 1.5)):
            bad = Settings()
            setattr(bad.voice, name, value)
            with self.assertRaises(SettingsError, msg=name):
                bad.check()


if __name__ == "__main__":
    unittest.main()
