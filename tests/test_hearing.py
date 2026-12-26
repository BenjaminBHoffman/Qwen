"""Hearing "Hey Qwen" the first time, and saying "Qwen" right (decision 37)."""

from __future__ import annotations

import json
import unittest

from fakes import TempHome
from test_listening import Server, Socket

from qwenbot.voice import lexicon
from qwenbot.voice.address import Addressing
from qwenbot.voice.pronounce import Pronouncer
from qwenbot.voice.stream import AudioSession


def dictionary(path, sample):
    path.parent.mkdir(parents=True, exist_ok=True)
    words = {"hello": sample, "world": sample, **{f"word{n}": sample for n in range(4000)}}
    path.write_text(json.dumps(words), encoding="utf-8")


class LexiconTests(TempHome):
    def test_the_name_goes_into_english_dictionaries_only_in_their_own_shape_once(self):
        cache = self.home.root / "cache"
        dictionary(cache / "kokoro" / "us_gold.json", "həlˈO")
        dictionary(cache / "kokoro" / "gb_gold.json", {"DEFAULT": "həlˈəʊ"})
        dictionary(cache / "german" / "dict_de.json", "halˈoː")
        (cache / "kokoro" / "vocab_index.json").write_text(json.dumps({"hello": 1, "world": 2}))
        wanted = lexicon.entries(["Hoffman=/hˈɑfmən/", "Ben=Benn"])
        self.assertEqual(wanted, {"qwen": "kwˈɛn", "kwen": "kwˈɛn", "quen": "kwˈɛn", "hoffman": "hˈɑfmən"})
        changed = lexicon.teach(wanted, cache)
        self.assertEqual(sorted(path.name for path in changed), ["gb_gold.json", "us_gold.json"])
        us = json.loads((cache / "kokoro" / "us_gold.json").read_text(encoding="utf-8"))
        gb = json.loads((cache / "kokoro" / "gb_gold.json").read_text(encoding="utf-8"))
        self.assertEqual((us["qwen"], gb["qwen"]), ("kwˈɛn", {"DEFAULT": "kwˈɛn"}))
        self.assertNotIn("qwen", json.loads((cache / "german" / "dict_de.json").read_text(encoding="utf-8")))
        self.assertEqual(lexicon.teach(wanted, cache), [])  # already there: nothing written

    def test_the_owners_own_phonemes_for_qwen_replace_the_respelling(self):
        say = Pronouncer(lambda: ["Qwen=/tʃwˈɛn/"])
        self.assertEqual(say("Qwen here."), "Qwen here.")  # left as written, so the dictionary's entry applies
        self.assertEqual(lexicon.entries(["Qwen=/tʃwˈɛn/"])["qwen"], "tʃwˈɛn")
        self.assertEqual(Pronouncer()("Qwen here."), "Quen here.")  # without one, the respelling still helps

    def test_phoneme_entries_are_left_to_the_dictionary_and_respellings_still_apply(self):
        say = Pronouncer(lambda: ["Hoffman=/hˈɑfmən/", "Ana=Ahna"])
        self.assertEqual(say("Ben Hoffman met Ana."), "Ben Hoffman met Ahna.")


class SensitivityTests(unittest.TestCase):
    def test_the_setting_reaches_the_detector(self):
        server = Server()
        self.assertEqual(AudioSession(server, Socket()).detector.factor, 2.0)  # normal: softer voices than before
        server.settings.voice.sensitivity = "high"
        self.assertEqual(AudioSession(server, Socket()).detector.factor, 1.6)


class LearningTheNameTests(unittest.TestCase):
    def setUp(self):
        self.now = [100.0]
        self.server, self.learned = Server(), []
        self.server.learn_name = self.learned.append
        self.session = AudioSession(self.server, Socket(), clock=lambda: self.now[0])

    def hear(self, text):
        from test_listening import Hearing
        session = self.session
        session._hearing, session._barge, session._heard_ms = Hearing(text), False, 1500
        session._conversation = session._in_conversation()
        session._short, session._sessioned = session._in_short_window(), session._session_open()
        session._end_hearing()
        if session._turn is not None:
            session._turn[0].join(5)

    def test_a_repeat_with_the_name_teaches_how_recognition_heard_it(self):
        self.hear("Hey Owen, what's the weather?")
        self.assertEqual(self.server.turns, [])  # the first try wasn't heard as a call
        self.now[0] += 6
        self.hear("Hey Qwen, what's the weather?")
        self.assertEqual(self.learned, ["owen"])

    def test_only_a_repeat_of_the_same_thing_soon_after_teaches(self):
        self.hear("Hey Owen, the game is on.")
        self.now[0] += 6
        self.hear("Hey Qwen, what's the weather?")  # something else: Owen was someone in the room
        self.hear("Hey Kevin, what's the weather?")
        self.now[0] += 60
        self.hear("Hey Qwen, what's the weather?")  # too late to be a repeat
        self.hear("Hey you, what's the weather?")
        self.now[0] += 3
        self.hear("Hey Qwen, what's the weather?")  # "you" is an ordinary word, never learned
        self.assertEqual(self.learned, [])

    def test_the_candidate_is_the_word_in_the_names_place(self):
        self.assertEqual(Addressing.candidate("Okay hey Owen, lights off"), ("owen", ["lights", "off"]))
        self.assertIsNone(Addressing.candidate("So Owen called"))
        self.assertIsNone(Addressing.candidate("Hey there"))


if __name__ == "__main__":
    unittest.main()
