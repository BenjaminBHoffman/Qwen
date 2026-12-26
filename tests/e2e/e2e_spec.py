"""The project the end-to-end test gives Qwen (decision 60), and a reference implementation to grade it against.

The project is small enough to finish in well under an hour, yet exact enough to grade without a person: a word
frequency tool, as a library and a command line, with a precise definition of a word, of the order, and of every
error. The reference here follows the brief to the letter; the checks run Qwen's build and this side by side.
"""

from __future__ import annotations

import random
import re
from collections import Counter

TITLE = "Word frequency CLI (e2e test)"
PACKAGE = "wordfreq"

BRIEF = """\
Build a small Python 3 library and command-line tool called wordfreq that reports the most frequent words in a text.

1. Layout: a package folder wordfreq/ at the project root, with __init__.py and __main__.py, so that
   `python -m wordfreq` runs the tool from the project root. Use only Python's standard library.
2. Library: wordfreq.top_words(text, n=10, min_length=1) returns a list of (word, count) tuples.
   - A word is a match of the regular expression [^\\W_]+(?:'[^\\W_]+)* in the text: letters or digits, with
     apostrophes allowed inside a word ("don't" and "rock'n'roll" are one word each; a leading or trailing
     apostrophe isn't part of it). Underscores separate words.
   - Words are compared after str.casefold(), and returned casefolded.
   - Only words of at least min_length characters (after casefolding) count.
   - The list is sorted by count, highest first; equal counts are in alphabetical order (plain string comparison).
   - At most n entries. n and min_length must be at least 1; otherwise raise ValueError.
3. Command line: python -m wordfreq [FILE] [--top N] [--min-length L] [--json]
   - Reads FILE as UTF-8, replacing bytes that aren't valid UTF-8, or standard input when FILE is left out or is -.
   - Prints one line per word: the word, a tab, the count.
   - --top N (default 10) and --min-length L (default 1); --json prints a JSON array of
     {"word": ..., "count": ...} objects, in the same order, instead of the lines.
   - A FILE that's missing or can't be read prints an error that names the file to standard error and exits with
     status 2. A --top or --min-length that isn't a whole number of at least 1 exits with status 2.
   - Empty input prints nothing (with --json, an empty array []) and exits with status 0.
4. Speed: a 5 MB text file takes under 5 seconds.
5. Tests: unit tests for the library and the command line in tests/, run with `python -m pytest`.
6. A README.md that says what it does, how to run it, and shows an example of each option.
"""

WORD = re.compile(r"[^\W_]+(?:'[^\W_]+)*")


def top_words(text: str, n: int = 10, min_length: int = 1) -> list[tuple[str, int]]:
    """The reference: exactly what the brief asks for."""
    if n < 1 or min_length < 1:
        raise ValueError("n and min_length must be at least 1")
    counts: Counter[str] = Counter()
    for match in WORD.findall(text):
        word = match.casefold()
        if len(word) >= min_length:
            counts[word] += 1
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:n]


def lines(text: str, n: int = 10, min_length: int = 1) -> str:
    """The command line's expected output, as text."""
    return "".join(f"{word}\t{count}\n" for word, count in top_words(text, n, min_length))


def as_json(text: str, n: int = 10, min_length: int = 1) -> list[dict[str, object]]:
    return [{"word": word, "count": count} for word, count in top_words(text, n, min_length)]


# Examples with their answers written out, each about one rule of the brief.
EXAMPLES: list[tuple[str, str, int, int, list[tuple[str, int]]]] = [
    ("counts, case, ties", "The cat and the hat. The end.", 3, 1, [("the", 3), ("and", 1), ("cat", 1)]),
    ("apostrophes", "Don't stop, don't! 'Quoted' words", 10, 1,
     [("don't", 2), ("quoted", 1), ("stop", 1), ("words", 1)]),
    ("one word with inner apostrophes", "rock'n'roll ROCK'N'ROLL rock", 5, 1, [("rock'n'roll", 2), ("rock", 1)]),
    ("min_length", "a bb ccc bb a", 10, 2, [("bb", 2), ("ccc", 1)]),
    ("ties alphabetical", "b a c b a c", 2, 1, [("a", 2), ("b", 2)]),
    ("unicode letters", "Café café CAFÉ naïve", 5, 1, [("café", 3), ("naïve", 1)]),
    ("digits", "x2 x2 42", 5, 1, [("x2", 2), ("42", 1)]),
    ("underscores split words", "under_score under", 5, 1, [("under", 2), ("score", 1)]),
    ("empty", "", 5, 1, []),
    ("punctuation only", "... !!! --", 5, 1, []),
]

SAMPLE = """\
It was the best of times, it was the worst of times; it was the age of wisdom, it was the age of foolishness.
Don't count the apostrophes twice: don't, DON'T, and 'don't' are the same word. Café and CAFÉ too.
The end_of the line: numbers like 42 and x2 count as words, and so does rock'n'roll.
"""

VOCAB = ("the", "The", "THE", "cat", "cats", "don't", "Don't", "o'clock", "'quoted'", "rock'n'roll", "a", "I",
         "it's", "naïve", "café", "Café", "x2", "42", "under_score", "co-op", "e-mail", "end.", "end,", "!!",
         "...", "über", "Straße", "an", "and", "be", "word", "words", "Word")
_GAPS = (" ", " ", " ", "\n", "\t", ", ", ". ", "; ", " - ")


def random_text(rng: random.Random, words: int) -> str:
    return "".join(rng.choice(VOCAB) + rng.choice(_GAPS) for _ in range(words))


def random_cases(count: int = 300, seed: int = 60) -> list[dict[str, object]]:
    """Texts, n, and min_length for the library, with the reference's answer to each."""
    rng = random.Random(seed)
    cases = []
    for _ in range(count):
        text = random_text(rng, rng.randint(0, 80))
        n, min_length = rng.randint(1, 8), rng.randint(1, 5)
        cases.append({"text": text, "n": n, "min_length": min_length,
                      "expected": [list(pair) for pair in top_words(text, n, min_length)]})
    return cases


def big_text(size: int = 5_000_000, seed: int = 61) -> str:
    """About ``size`` bytes of text, the same every time."""
    rng = random.Random(seed)
    chunk = random_text(rng, 4000)
    repeat = max(1, size // max(1, len(chunk.encode("utf-8"))))
    return chunk * repeat
