"""The persona's sliders (decision 39): their values, the lines they give the brain, and what they do to the voice."""

from __future__ import annotations

import io
import math
import re
import struct
import unittest
import wave

import fakes  # noqa: F401  (puts src on the path)

from qwenbot import traits


def tone(loud: float, *, width: int = 2, seconds: float = 0.2) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as clip:
        clip.setnchannels(1)
        clip.setsampwidth(width)
        clip.setframerate(24_000)
        if width == 2:
            frames = b"".join(struct.pack("<h", int(loud * 32767 * math.sin(n / 7)))
                              for n in range(int(24_000 * seconds)))
        else:
            frames = bytes(int(128 + loud * 127 * math.sin(n / 7)) for n in range(int(24_000 * seconds)))
        clip.writeframes(frames)
    return buffer.getvalue()


def peak(wav: bytes) -> float:
    with wave.open(io.BytesIO(wav)) as clip:
        frames = clip.readframes(clip.getnframes())
    return max(abs(value) for (value,) in struct.iter_unpack("<h", frames)) / 32767


class ValueTests(unittest.TestCase):
    def test_values_snap_to_the_nine_notches_and_stay_in_range(self):
        self.assertEqual([traits.quantize(v) for v in (0.1, 0.13, -0.4, 0.875, 3, -7, "0.5")],
                         [0.0, 0.25, -0.5, 1.0, 1.0, -1.0, 0.5])
        self.assertEqual(str(traits.quantize(-0.1)), "0.0")  # never -0.0 in a file or an answer
        for wrong in (True, None, "loud", float("nan"), float("inf")):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                traits.quantize(wrong)

    def test_unknown_names_are_dropped_and_layers_add_up_within_range(self):
        cleaned = traits.clean({"formality": 0.6, "sparkle": 1, "humor": "lots"})
        self.assertEqual((cleaned["formality"], cleaned["humor"], "sparkle" in cleaned), (0.5, 0.0, False))
        self.assertEqual(set(cleaned), {d.id for d in traits.DIMENSIONS})
        total = traits.combine({"pace": 0.75}, {"pace": 0.5}, None, {"length": -0.25})
        self.assertEqual((total["pace"], total["length"]), (1.0, -0.25))

    def test_ids_have_no_underscores_and_every_end_has_its_own_word(self):
        # The app decodes the values as [String: Double] with convertFromSnakeCase, which converts such keys too.
        self.assertFalse([d.id for d in traits.DIMENSIONS if not re.fullmatch(r"[a-z]+", d.id)])
        words = [pole.word for d in traits.DIMENSIONS for pole in (d.low, d.high)]
        self.assertEqual(len(words), len(set(words)))
        self.assertEqual(set(traits.GROUPS), {"Manner", "Thinking", "Voice"})

    def test_an_end_is_found_by_its_word_or_a_usual_synonym(self):
        self.assertEqual(traits.toward("informal")[0].id, "formality")
        self.assertEqual(traits.toward("Casual")[1], 1)
        self.assertEqual((traits.toward("shorter")[0].id, traits.toward("shorter")[1]), ("length", -1))
        self.assertEqual(traits.toward("quicker")[0].id, "pace")
        with self.assertRaisesRegex(ValueError, "the ways to go are: polite, bold"):
            traits.toward("sparkly")

    def test_where_a_value_sits_in_words(self):
        formality = traits.BY_ID["formality"]
        self.assertEqual(traits.describe(formality, 0), "the middle")
        self.assertEqual(traits.describe(formality, 0.25), "a notch toward Informal")
        self.assertEqual(traits.describe(formality, -0.75), "three notches toward Formal")


class LineTests(unittest.TestCase):
    def test_only_sliders_away_from_the_middle_strongest_first_and_not_the_voices(self):
        values = traits.clean({"formality": 0.25, "length": -1, "pace": 1, "volume": -1})
        self.assertEqual(traits.lines(values), [
            "Length: all the way to Brief (one short sentence, always).",
            "Formality: a little toward Informal (relaxed: contractions, everyday words, and slang where it fits).",
        ])
        self.assertEqual(traits.lines(traits.neutral()), [])

    def test_each_notch_of_length_says_how_long(self):
        said = [traits.lines(traits.clean({"length": notch / 4}))[0] for notch in (1, 2, 3, 4)]
        self.assertIn("up to four sentences", said[0])
        self.assertIn("four or five sentences", said[1])
        self.assertIn("five to seven sentences", said[2])
        self.assertIn("no lists", said[3])

    def test_swearing_never_at_the_owner_and_a_rule_outranks_it(self):
        values = traits.clean({"swearing": 0.5})
        self.assertEqual(traits.lines(values), [
            "Swearing: toward Salty (swear casually now and then, the way the owner does); never at the owner, "
            "and never slurs or insults."])
        self.assertEqual(traits.lines(values, swearing=False), [])
        self.assertEqual(traits.lines(traits.clean({"swearing": -0.5}), swearing=False),
                         ["Swearing: toward Clean (no swearing, not even mild words)."])

    def test_which_rules_forbid_swearing(self):
        for rule in ("Never swear.", "No profanity, please", "don't curse around my kids", "Avoid bad language",
                     "Stop cussing"):
            with self.subTest(rule=rule):
                self.assertTrue(traits.forbids_swearing([rule]))
        for rule in ("You can swear if you like", "Never move the cursor", "Never use technical language",
                     "Call me Ben"):
            with self.subTest(rule=rule):
                self.assertFalse(traits.forbids_swearing([rule]))

    def test_the_review_gets_only_the_dials_it_may_move(self):
        said = traits.review_dials()
        self.assertIn("formality (-1 formal, 1 informal)", said)
        self.assertIn("pace (-1 slower, 1 faster)", said)
        for kept_out in ("swearing", "volume", "candor", "warmth", "imagination"):
            self.assertNotIn(kept_out, said)


class VoiceTests(unittest.TestCase):
    def test_pace_changes_the_speed_about_nine_percent_a_notch(self):
        self.assertEqual(traits.speed_factor(traits.neutral()), 1.0)
        self.assertAlmostEqual(traits.speed_factor({"pace": 1}), math.sqrt(2))
        self.assertAlmostEqual(traits.speed_factor({"pace": -0.25}), 0.917, places=3)

    def test_volume_is_a_gain_from_minus_12_to_plus_6_decibels(self):
        self.assertEqual(traits.gain({}), 1.0)
        self.assertAlmostEqual(traits.gain({"volume": -1}), 0.251, places=3)
        self.assertAlmostEqual(traits.gain({"volume": 1}), 1.995, places=3)

    def test_quieter_scales_and_louder_never_clips(self):
        clip = tone(0.6)
        self.assertAlmostEqual(peak(traits.louder(clip, 0.5)), 0.3, places=2)
        self.assertLessEqual(peak(traits.louder(clip, 2.0)), 0.97 + 1e-3)
        self.assertAlmostEqual(peak(traits.louder(tone(0.2), 2.0)), 0.4, places=2)
        self.assertIs(traits.louder(clip, 1.0), clip)

    def test_what_isnt_a_16_bit_wav_comes_back_as_it_was(self):
        eight_bit = tone(0.5, width=1)
        self.assertEqual(traits.louder(eight_bit, 0.5), eight_bit)
        self.assertEqual(traits.louder(b"not audio", 0.5), b"not audio")

    def test_the_voices_names_say_their_accent_and_voice(self):
        self.assertEqual(traits.voice_choices(["af_heart", "bm_george", "zz_odd", "plain"]), [
            {"name": "af_heart", "accent": "American", "gender": "Female"},
            {"name": "bm_george", "accent": "British", "gender": "Male"}])

    def test_a_designed_accent_is_described_with_the_personas_warmth_and_energy(self):
        values = traits.clean({"warmth": 0.75, "energy": -0.5})
        self.assertEqual(traits.describe_voice("irish", "female", values),
                         "A female voice with a natural Irish accent, warm and friendly, calm and unhurried, speaking "
                         "clearly.")
        self.assertEqual(traits.describe_voice("Southern US", "Male", traits.neutral()),
                         "A male voice with a natural Southern US accent, speaking clearly.")
        with self.assertRaisesRegex(ValueError, "pick one of these accents"):
            traits.describe_voice("Martian", "female", values)
        with self.assertRaisesRegex(ValueError, "female or male"):
            traits.describe_voice("Irish", "robot", values)


if __name__ == "__main__":
    unittest.main()
