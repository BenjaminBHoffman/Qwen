"""Found in the owner's logs (decision 62): echo cancellation never turned on, so Qwen heard itself; and the brain
unloaded soon after Qwen dozed, so first replies waited 13 to 21 s for it to load."""

from __future__ import annotations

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
from qwenbot.voice.stream import ECHO_TAIL_SECONDS, FRAME_MS, AudioSession


class EchoOpenTests(unittest.TestCase):
    def make(self, features):
        self.now = [100.0]
        self.server, self.socket = Server(), Socket()
        self.server.transcriber = SimpleNamespace(listen=lambda: Hearing("Okay, here's the weather for today."))
        self.session = AudioSession(self.server, self.socket, clock=lambda: self.now[0])
        self.session._features = frozenset(features)
        self.session._playing_until = self.now[0] + 3.0  # Qwen is speaking for three more seconds

    def loud(self, ms=600):
        for _ in range(ms // FRAME_MS):
            self.session._frame(frame(0.3))

    def test_without_echo_cancellation_nothing_heard_while_qwen_speaks_starts_a_turn(self):
        self.make({"pause", "cue", "echo-open"})
        self.loud()
        self.assertIsNone(self.session._hearing)
        self.now[0] += 3.0 + ECHO_TAIL_SECONDS + 0.05  # it has stopped, and the room is quiet again
        self.loud()
        self.assertIsNotNone(self.session._hearing)  # the owner is heard again

    def test_with_echo_cancellation_or_an_older_app_talking_over_it_is_heard_as_before(self):
        for features in ({"pause", "cue", "echo-cancelled"}, {"pause", "cue"}):
            self.make(features)
            self.loud()
            self.assertIsNotNone(self.session._hearing, features)


class BrainStaysTests(TempHome):
    def test_the_brain_stays_loaded_for_brain_idle_minutes_even_while_qwen_dozes(self):
        core = Core(self.home, client=FakeClient({}), servers={r: FakeServer(r) for r in catalog.ROLES},
                    noca=Noca("noca", runner=lambda *a, **k: Done(1, "", "")), transcriber=None, speaker=None)
        self.assertEqual(core.scheduler.idle_after["brain"], 45 * 60.0)
        self.assertEqual(core.scheduler.brain_doze_grace, 45 * 60.0)
        self.assertIn("brain_idle_minutes: 45", render(Settings()))
        bad = Settings()
        bad.models.brain_idle_minutes = 0
        with self.assertRaises(SettingsError):
            bad.check()


if __name__ == "__main__":
    unittest.main()
