"""Tests for wordfreq: the library and the command line."""

import json
import subprocess
import sys
import unittest
from pathlib import Path

from wordfreq import top_words

ROOT = Path(__file__).resolve().parents[1]


def run(*args, stdin=b""):
    return subprocess.run([sys.executable, "-m", "wordfreq", *args], input=stdin, capture_output=True, cwd=ROOT)


class LibraryTests(unittest.TestCase):
    def test_counts_case_and_ties(self):
        self.assertEqual(top_words("The cat and the hat. The end.", 3), [("the", 3), ("and", 1), ("cat", 1)])

    def test_apostrophes_stay_inside_words(self):
        self.assertEqual(top_words("Don't stop, don't! 'Quoted'"), [("don't", 2), ("quoted", 1), ("stop", 1)])

    def test_min_length(self):
        self.assertEqual(top_words("a bb ccc bb a", min_length=2), [("bb", 2), ("ccc", 1)])

    def test_n_below_one_is_refused(self):
        with self.assertRaises(ValueError):
            top_words("a", 0)


class CommandLineTests(unittest.TestCase):
    def test_standard_input_and_top(self):
        done = run("--top", "1", stdin=b"b a b")
        self.assertEqual((done.returncode, done.stdout.decode()), (0, "b\t2\n"))

    def test_json(self):
        done = run("--json", stdin=b"x y x")
        self.assertEqual(json.loads(done.stdout), [{"word": "x", "count": 2}, {"word": "y", "count": 1}])

    def test_missing_file_exits_2(self):
        done = run("nope.txt")
        self.assertEqual(done.returncode, 2)
        self.assertIn("nope.txt", done.stderr.decode())

    def test_bad_top_exits_2(self):
        self.assertEqual(run("--top", "0", stdin=b"a").returncode, 2)


if __name__ == "__main__":
    unittest.main()
