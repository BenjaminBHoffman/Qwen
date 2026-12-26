"""What the voice is given to say: numbers in words, contractions it can read, names said right (decision 35)."""

from __future__ import annotations

import unittest

import fakes  # noqa: F401  (puts src on the path, for running this file alone)

from qwenbot.voice.pronounce import Pronouncer


class PronounceTests(unittest.TestCase):
    def setUp(self):
        self.say = Pronouncer(lambda: ["Hoffman=Hoff man"])

    def check(self, cases):
        for written, spoken in cases.items():
            with self.subTest(written=written):
                self.assertEqual(self.say(written), spoken)

    def test_numbers_are_words_never_ex(self):
        self.check({"It's 44 degrees.": "Its forty four degrees.",
                    "43 plus 50 is 93.": "forty three plus fifty is ninety three.",
                    "43 + 50 = 93": "forty three plus fifty equals ninety three",
                    "5 - 3 = 2": "five minus three equals two", "It was -5 today.": "It was minus five today.",
                    "About 3,000,000 or 1.5 million.": "About three million or one point five million.",
                    "Version 3.14 shipped.": "Version three point one four shipped.",
                    "Use code 8675309.": "Use code eight six seven five three zero nine."})

    def test_weather_scores_money_times_and_dates(self):
        self.check({"It's 44°F, feels like 39°.": "Its forty four degrees Fahrenheit, feels like thirty nine degrees.",
                    "It's -3°C in Oslo.": "Its minus three degrees Celsius in Oslo.",
                    "Rain chance is 65%, wind 7.2 mph.":
                        "Rain chance is sixty five percent, wind seven point two miles per hour.",
                    "The Eagles lead 21-17 with 3:12 left in the 4th quarter.":
                        "The Eagles lead twenty one to seventeen with three twelve left in the fourth quarter.",
                    "It costs $12.50, or $1.2 million.":
                        "It costs twelve dollars and fifty cents, or one point two million dollars.",
                    "Just $0.99 or $1.": "Just ninety nine cents or one dollar.",
                    "Kickoff is at 1:00 PM on December 25th, 2026.":
                        "Kickoff is at one P M on December twenty fifth, twenty twenty six.",
                    "Up at 7:45 a.m. sharp.": "Up at seven forty five A M sharp.",
                    "Meet at 3 p.m.": "Meet at three P M.",
                    "The date is 2026-12-25.": "The date is December twenty fifth, twenty twenty six.",
                    "In 2005, 1905, and 2010.": "In two thousand five, nineteen oh five, and twenty ten."})

    def test_contractions_in_forms_the_voice_reads_whole(self):
        self.check({"Hey Ben, what's up?": "Hey Ben, what is up?",
                    "Don't worry, you'll be fine, they're here.": "Do not worry, yule be fine, their here.",
                    "I'm sure it's fine; I can't and won't.": "I am sure its fine; I cant and wont.",
                    "Ben's car": "Bens car"})

    def test_names_symbols_and_links(self):
        self.check({"Qwen here! I'm Qwen's voice.": "Quen here! I am Quens voice.",
                    "Qwen4 and MP3 & B2B vs. GPT5.": "Quen four and MP three and B two B versus GPT five.",
                    "Ask Ben Hoffman.": "Ask Ben Hoff man.", "Visit https://example.com/page now.": "Visit a link now.",
                    "E.g. this, Mr. Smith.": "For example this, Mister Smith.", "Half is 1/2.": "Half is one half.",
                    "We're 100% sure, it's 24/7.": "Weir one hundred percent sure, its twenty four seven."})

    def test_a_qwen_lookalike_isnt_renamed(self):
        self.assertEqual(self.say("Qwenty"), "Qwenty")


if __name__ == "__main__":
    unittest.main()


class NameSpellingTests(unittest.TestCase):
    """`qwenbot voice name`: spellings said in Qwen's voice until one is heard as its name (voice/pronounce.py)."""

    def test_the_first_spelling_heard_as_its_name_is_kept(self):
        from qwenbot.voice.pronounce import NAME_SPELLINGS, choose_spelling

        heard = {"Quen": "Hey Kenwen, what time is it?", "Kwen": "Hey Gwen, what time is it?"}
        chosen, tried = choose_spelling(lambda s: heard.get(s, ""), lambda text: "Gwen" in text)
        self.assertEqual(chosen, "Kwen")
        self.assertEqual(tried, [("Quen", "Hey Kenwen, what time is it?", False),
                                 ("Kwen", "Hey Gwen, what time is it?", True)])
        self.assertEqual(NAME_SPELLINGS[0], "Quen")

    def test_none_heard_and_no_core_are_told_apart(self):
        from qwenbot.voice.pronounce import NAME_SPELLINGS, choose_spelling

        self.assertEqual(choose_spelling(lambda s: "Hey you", lambda text: False)[1][-1][0], NAME_SPELLINGS[-1])
        self.assertEqual(choose_spelling(lambda s: None, lambda text: True), (None, []))

    def test_the_kept_spelling_replaces_only_qwens_entry(self):
        from qwenbot.voice.pronounce import with_spelling

        self.assertEqual(with_spelling(["Hoffman=/hˈɑfmən/", "qwen=Kwen"], "Quenn"),
                         ["Hoffman=/hˈɑfmən/", "Qwen=Quenn"])


class OwnersSpellingTests(unittest.TestCase):
    def test_the_owners_spelling_of_qwen_replaces_qwens_own(self):
        from qwenbot.voice.pronounce import Pronouncer

        said = Pronouncer(lambda: ["Qwen=Kwenn"])("Hey Qwen, it's Qwen.")
        self.assertIn("Kwenn", said)
        self.assertNotIn("Quen", said)
