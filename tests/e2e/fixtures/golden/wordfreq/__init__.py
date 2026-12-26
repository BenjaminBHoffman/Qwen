"""wordfreq: the most frequent words in a text, as a library (top_words) and a command line (python -m wordfreq)."""

from __future__ import annotations

import re
from collections import Counter

WORD = re.compile(r"[^\W_]+(?:'[^\W_]+)*")


def top_words(text: str, n: int = 10, min_length: int = 1) -> list[tuple[str, int]]:
    """The ``n`` most frequent words of ``text`` with their counts, most frequent first, ties alphabetical.

    Words are casefolded, and only those of at least ``min_length`` characters count.
    """
    if n < 1 or min_length < 1:
        raise ValueError("n and min_length must be at least 1")
    counts = Counter(word for word in (match.casefold() for match in WORD.findall(text)) if len(word) >= min_length)
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:n]
