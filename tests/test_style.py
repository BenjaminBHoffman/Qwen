"""The four dials of decision 36 (style.py), kept for the one-time migration into persona sliders (decision 39),
and the journal note an interruption leaves for the daily review."""

from __future__ import annotations

import unittest

from fakes import FakeClient, FakeServer, TempHome

from qwenbot.models import catalog
from qwenbot.noca.cli import Noca
from qwenbot.server.core import Core
from qwenbot.style import Style
from qwenbot.util.procs import Done


class StyleTests(TempHome):
    def test_dials_move_a_step_at_a_time_and_stop_at_the_ends(self):
        style = Style(self.home.config / "style.json")
        for _ in range(3):
            style.adjust("length", -1)
        style.adjust("pace", 1)
        self.assertEqual(style.dials()["length"], -2)
        self.assertEqual(style.lines(), ["Keep answers very short: one sentence when it will do.",
                                         "Speak a little quicker."])
        self.assertEqual(style.lines(with_pace=False), ["Keep answers very short: one sentence when it will do."])
        self.assertAlmostEqual(style.speed(), 1.08)
        style.reset()
        self.assertEqual((style.lines(), style.speed()), ([], 1.0))
        with self.assertRaises(ValueError):
            style.adjust("volume", 1)


class ReviewStyleTests(TempHome):
    # The decision-36 dials (Core.style, Review(style=...)) gave way to persona sliders and Grow in decision 39;
    # their behaviour is tested in test_customize.py (asking in any words, pages can't change it, the Rules
    # tab, and the daily review seeing interruptions). What's left here still applies.
    def test_interrupting_qwen_is_noted_for_the_review(self):
        core = Core(self.home, client=FakeClient({}), servers={r: FakeServer(r) for r in catalog.ROLES},
                    noca=Noca("noca", runner=lambda *a, **k: Done(1, "", "")), transcriber=None, speaker=None)
        core.interrupted()
        self.assertEqual([t.get("note") for t in core.journal.since(0)], ["the owner cut this reply short"])


if __name__ == "__main__":
    unittest.main()
