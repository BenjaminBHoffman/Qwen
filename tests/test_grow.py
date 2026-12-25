"""Grow (decision 39): the cues it notices in how the owner talks, and the rules that keep its learning slow, capped,
visible, and undoable. A fake clock stands in for days and conversations."""

from __future__ import annotations

import json
import unittest

from fakes import TempHome

from qwenbot import grow, traits
from qwenbot.grow import GAP, Grow, Signal, signals

DAY = 86_400.0


class Clock:
    def __init__(self, start: float = 1_798_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def cues(text: str, **context) -> dict[str, tuple[int, float, str]]:
    return {(s.dimension, s.direction): (s.direction, s.weight, s.reason) for s in signals(text, **context)}


class SignalTests(unittest.TestCase):
    def test_swearing_for_emphasis_loosens_formality_and_counts_toward_salty(self):
        found = signals("This is fucking great")
        self.assertEqual(found, [Signal("formality", 1, 1.0, "swearing"), Signal("swearing", 1, 0.6, "swearing")])

    def test_swearing_at_something_broken_is_frustration_not_informality(self):
        found = {s.dimension: (s.direction, s.reason) for s in signals("this fucking thing is broken again")}
        self.assertEqual(found, {"length": (-1, "frustrated"), "energy": (-1, "frustrated"),
                                 "humor": (-1, "frustrated")})
        self.assertIn("length", {s.dimension for s in signals("what the hell, that doesn't work")})

    def test_a_recognizers_censored_word_counts_and_harmless_words_dont(self):
        self.assertIn(("swearing", 1), cues("that's f***ing amazing"))
        for innocent in ("hello there", "my class starts at nine", "assess the damage", "a bloodhound"):
            with self.subTest(innocent=innocent):
                self.assertNotIn(("swearing", 1), cues(innocent))

    def test_slang_and_how_a_message_is_typed_read_as_casual(self):
        self.assertEqual(cues("gonna grab lunch, wanna come?", typed=True)[("formality", 1)], (1, 0.8, "slang"))
        self.assertEqual(cues("Gonna grab lunch.")[("formality", 1)], (1, 0.3, "slang"))
        self.assertEqual(cues("Good morning. Could you please check the weather?")[("formality", -1)],
                         (-1, 1.0, "formal"))

    def test_laughing_counts_most_right_after_a_reply_and_a_flat_joke_counts_against(self):
        self.assertEqual(cues("hahaha", after_reply=True)[("humor", 1)], (1, 0.8, "laughed"))
        self.assertEqual(cues("haha I'm so funny")[("humor", 1)], (1, 0.3, "laughed"))
        self.assertEqual(cues("that's not funny", after_reply=True)[("humor", -1)], (-1, 1.0, "not_funny"))

    def test_asking_for_more_or_for_the_point(self):
        self.assertIn(("length", 1), cues("tell me more", after_reply=True))
        self.assertNotIn(("length", 1), cues("tell me more about Rome"))  # a new question, not about the answer
        found = cues("just get to the point")
        self.assertEqual((found[("politeness", 1)][2], found[("length", -1)][2]), ("to_the_point", "to_the_point"))
        self.assertIn(("initiative", -1), cues("just answer the question"))
        self.assertIn(("initiative", 1), cues("any ideas for dinner?"))

    def test_plain_words_asked_for_or_technical_words_used(self):
        self.assertIn(("technicality", -1), cues("in plain english please"))
        self.assertEqual(cues("the api returns json from the server")[("technicality", 1)], (1, 0.4, "technical"))
        self.assertNotIn(("technicality", 1), cues("the server is down"))  # one technical word isn't a habit

    def test_what_right_after_a_spoken_reply_slows_qwen_down(self):
        self.assertEqual(cues("Qwen, what?", after_reply=True)[("pace", -1)], (-1, 0.8, "missed"))
        self.assertIn(("pace", -1), cues("Jarvis, huh?", after_reply=True, names={"jarvis"}))
        self.assertIn(("pace", -1), cues("sorry, say that again", after_reply=True))
        self.assertNotIn(("pace", -1), cues("what?", after_reply=True, typed=True))  # typed: nothing was misheard
        self.assertNotIn(("pace", -1), cues("what?"))
        self.assertNotIn(("pace", -1), cues("what time is it", after_reply=True))

    def test_tone_cues(self):
        self.assertIn(("energy", 1), cues("awesome, let's go!!", typed=True))
        self.assertEqual({k for k in cues("that was rude")}, {("politeness", -1), ("warmth", 1)})
        self.assertIn(("warmth", 1), cues("you sound like a robot"))
        self.assertIn(("candor", 1), cues("you always agree with me"))
        self.assertEqual(signals("Qwen"), [])

    def test_how_fast_the_owner_speaks(self):
        self.assertEqual(grow.words_per_minute("one two three four five six seven eight nine ten eleven twelve", 4.7),
                         180.0)
        self.assertIsNone(grow.words_per_minute("too short", 3.0))
        self.assertIsNone(grow.words_per_minute("one two three four five six seven", 1.8))
        self.assertIsNone(grow.words_per_minute("one two three four five six seven", None))


class LearningTests(TempHome):
    def setUp(self):
        super().setUp()
        self.clock = Clock()
        self.grow = Grow(self.home.data / "grow", clock=self.clock)
        self.base = traits.neutral()

    def swear(self, times: int = 1) -> list[dict]:
        made = []
        for _ in range(times):
            self.clock.advance(30)
            made += self.grow.observe("qwen", signals("this is fucking great"), base=self.base)
        return made

    def new_conversation(self) -> None:
        self.clock.advance(GAP + 60)

    def test_a_change_needs_strong_evidence_from_two_conversations_and_says_why(self):
        self.assertEqual(self.swear(3), [])  # strong, but all in one conversation
        self.new_conversation()
        made = self.swear()
        self.assertEqual([(c["dimension"], c["delta"], c["source"]) for c in made], [("formality", 0.25, "noticed")])
        self.assertEqual(self.grow.learned("qwen")["formality"], 0.25)
        self.assertEqual(self.grow.changes("qwen")[0]["text"], "A notch toward Informal: you swear now and then")
        self.assertEqual(self.grow.notes("qwen"), {
            "formality": "Grow moved it a notch toward Informal (you swear now and then)."})

    def test_swearing_itself_needs_three_conversations(self):
        self.swear(3)
        self.new_conversation()
        self.swear(3)
        self.assertEqual(self.grow.learned("qwen")["swearing"], 0.0)
        self.new_conversation()
        self.swear()
        self.assertEqual(self.grow.learned("qwen")["swearing"], 0.25)

    def test_once_a_day_per_setting_twice_a_day_in_all_and_never_past_its_cap(self):
        for day in range(10):
            for _ in range(2):
                self.new_conversation()
                self.swear(3)
                self.grow.observe("qwen", signals("tell me more", after_reply=True) * 3, base=self.base)
                self.grow.observe("qwen", signals("Qwen, what?", after_reply=True) * 3, base=self.base)
            changes = [c for c in self.grow._load("qwen")["changes"] if c["source"] == "noticed"]
            per_day: dict[str, int] = {}
            for change in changes:
                key = f"{traits.BY_ID[change['dimension']].id}@{int((change['at'] - 1_798_000_000) // DAY)}"
                per_day[key] = per_day.get(key, 0) + 1
            self.assertTrue(all(count == 1 for count in per_day.values()), per_day)
            days = [int((c["at"] - 1_798_000_000) // DAY) for c in changes]
            self.assertTrue(all(days.count(d) <= grow.DAILY for d in set(days)))
            self.clock.advance(DAY)
        learned = self.grow.learned("qwen")
        self.assertEqual((learned["formality"], learned["swearing"], learned["length"], learned["pace"]),
                         (0.5, 0.5, 0.5, -0.25))  # two notches at most; one for the pace

    def test_the_cap_is_measured_from_where_the_owner_put_the_slider(self):
        self.base["formality"] = 0.75
        for _ in range(4):
            self.new_conversation()
            self.swear(4)
            self.clock.advance(DAY)
        self.assertEqual(traits.combine(self.base, self.grow.learned("qwen"))["formality"], 1.0)  # the end stops it
        self.assertEqual(self.grow.learned("qwen")["formality"], 0.25)

    def test_thin_evidence_fades_before_it_adds_up(self):
        for _ in range(12):  # a swear every four days, for weeks
            self.swear()
            self.clock.advance(4 * DAY)
        self.assertEqual(self.grow.changes("qwen"), [])

    def test_an_undone_change_isnt_learned_again_for_thirty_days(self):
        self.swear(3)
        self.new_conversation()
        change = self.swear()[0]
        self.grow.undo("qwen", change["id"])
        self.assertEqual(self.grow.learned("qwen")["formality"], 0.0)
        for _ in range(5):
            self.clock.advance(DAY)
            self.new_conversation()
            self.swear(3)
        self.assertEqual(self.grow.learned("qwen")["formality"], 0.0)
        self.clock.advance(30 * DAY)
        self.new_conversation()
        self.swear(3)
        self.new_conversation()
        self.swear()
        self.assertEqual(self.grow.learned("qwen")["formality"], 0.25)
        with self.assertRaises(LookupError):
            self.grow.undo("qwen", change["id"])

    def test_keep_reset_and_by_hand(self):
        self.grow.ask("qwen", "pace", 1, 1, base=self.base, keep=True)
        self.grow.ask("qwen", "length", -1, 2, base=self.base, keep=True)
        self.assertEqual(self.grow.keep("qwen")["length"], -0.5)
        self.assertEqual((self.grow.changes("qwen"), self.grow.learned("qwen")["pace"]), ([], 0.0))
        self.grow.ask("qwen", "humor", 1, 1, base=self.base, keep=True)
        self.grow.ask("qwen", "humor", 1, 1, base=self.base, keep=False)
        self.grow.reset("qwen")
        self.assertEqual((self.grow.learned("qwen")["humor"], self.grow.session("qwen")), (0.0, {}))
        self.grow.ask("qwen", "warmth", 1, 1, base=self.base, keep=True)
        self.grow.ask("qwen", "energy", 1, 1, base=self.base, keep=True)
        self.grow.replace("qwen", ["warmth"])
        self.assertEqual([c["dimension"] for c in self.grow.changes("qwen")], ["energy"])

    def test_asked_with_grow_off_lasts_for_the_conversation(self):
        outcome, now = self.grow.ask("qwen", "pace", 1, 1, base=self.base, keep=False)
        self.assertEqual((outcome, now, self.grow.changes("qwen")), ("for now", 0.25, []))
        self.grow.observe("qwen", [], base=self.base)  # the end of that same turn doesn't end it
        self.assertEqual(self.grow.session("qwen"), {"pace": 0.25})
        self.assertIn("pace", self.grow.notes("qwen"))
        self.assertTrue(self.grow.end_conversation())
        self.assertEqual((self.grow.session("qwen"), self.grow.end_conversation()), ({}, False))
        self.grow.ask("qwen", "pace", 1, 1, base=self.base, keep=False)
        self.clock.advance(60)
        self.assertFalse(self.grow.touch())  # the same conversation
        self.clock.advance(GAP + 1)
        self.assertTrue(self.grow.touch())  # ten quiet minutes: a new one
        self.assertEqual(self.grow.session("qwen"), {})

    def test_asking_past_an_end_says_so(self):
        self.base["pace"] = 1.0
        self.assertEqual(self.grow.ask("qwen", "pace", 1, 1, base=self.base, keep=True), ("limit", 1.0))
        self.assertEqual(self.grow.ask("qwen", "pace", -1, 2, base=self.base, keep=True), ("kept", 0.5))

    def test_the_owners_usual_speaking_rate(self):
        for _ in range(grow.RATES_NEEDED - 1):
            self.assertIsNone(self.grow.rate(205.0))
        self.assertEqual(self.grow.rate(200.0), Signal("pace", 1, 0.4, "fast_talker"))
        for _ in range(grow.RATES_KEPT):
            last = self.grow.rate(100.0)
        self.assertEqual(last, Signal("pace", -1, 0.4, "slow_talker"))
        for _ in range(grow.RATES_KEPT):
            last = self.grow.rate(150.0)
        self.assertIsNone(last)
        self.assertIsNone(self.grow.rate(None))

    def test_the_daily_review_moves_a_notch_each_at_most_two_and_only_its_own_dials(self):
        made = self.grow.review("qwen", {"length": -1, "volume": 1, "swearing": 1, "humor": 1, "pace": 1},
                                base=self.base)
        self.assertEqual([(c["dimension"], c["delta"], c["source"]) for c in made],
                         [("length", -0.25, "review"), ("humor", 0.25, "review")])
        self.assertEqual(self.grow.changes("qwen")[0]["text"], "A notch toward Playful: the daily review noticed it")

    def test_what_the_old_dials_learned_carries_over(self):
        made = self.grow.migrate("qwen", {"length": -1, "formality": 2, "humor": 0, "pace": 1, "junk": 3})
        self.assertEqual({c["dimension"]: c["delta"] for c in made}, {"length": -0.5, "formality": -1.0, "pace": 0.5})
        self.assertEqual(self.grow.changes("qwen")[-1]["text"],
                         "Two notches toward Brief: learned before this version")

    def test_what_the_owner_said_is_never_kept(self):
        self.grow.observe("qwen", signals("my password is hunter2, this is fucking great"), base=self.base)
        stored = (self.home.data / "grow" / "qwen.json").read_text()
        self.assertNotIn("hunter2", stored)
        self.assertNotIn("password", stored)

    def test_a_broken_file_is_a_fresh_start(self):
        (self.home.data / "grow").mkdir(parents=True, exist_ok=True)
        (self.home.data / "grow" / "qwen.json").write_text("{not json")
        with self.assertLogs("qwenbot.grow", "WARNING"):
            self.assertEqual(self.grow.changes("qwen"), [])
        self.assertEqual((self.home.data / "grow" / "qwen.json.broken").read_text(), "{not json")  # kept, aside
        (self.home.data / "grow" / "qwen.json").write_text(json.dumps({"changes": [{"dimension": "nope"}, 7]}))
        self.assertEqual(self.grow.learned("qwen"), traits.neutral())


if __name__ == "__main__":
    unittest.main()
