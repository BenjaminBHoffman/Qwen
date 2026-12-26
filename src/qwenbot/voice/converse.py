"""Cutting a reply into sentences as it's written, so speech starts on the first one (ported from the old project's
``voice/converse.py``; the audio stream imports ``Sentences`` from here).

Guarantees: a decimal ("3.5"), a time ("4 p.m."), or a title ("Dr.") doesn't end a sentence; markdown a model writes
anyway (bullets, asterisks, headings) is taken out, since it would be read aloud; ``flush`` gives what's left.
With ``first_clause`` (decision 49), a reply's first clause is given on its own as soon as it's written ("Okay so
tomorrow looks good,"), so speech starts before the whole first sentence is: only the first, only after a few
words, and never at a number's comma ("1,000") or an abbreviation ("e.g.,").
"""

from __future__ import annotations

import re

from .speechtext import for_speech

_ENDS = re.compile(r"[.!?]+[\"')\]]*(?=\s)|\n")
_NOT_AN_END = re.compile(r"(?:\b(?:mr|mrs|ms|dr|st|vs|etc|e\.g|i\.e|a\.m|p\.m|no)|\b[a-z])\.$", re.IGNORECASE)
_CLAUSE = re.compile(r"[,;:\u2014\u2013](?=\s)|\s[-\u2014\u2013](?=\s)")
FIRST_CLAUSE_WORDS = 4  # words before the first clause may end, so "Well," isn't said on its own
_MARKUP = re.compile(r"^\s*(?:[-*\u2022]|#{1,6}|\d+[.)])\s+|[*_`#]+")


def speakable(text: str) -> str:
    """Words to say: markdown, tags, links, and symbols out (speechtext.for_speech, decision 57)."""
    return for_speech(_MARKUP.sub("", text))


class Sentences:
    def __init__(self, *, first_clause: bool = False) -> None:
        self._buffer = ""
        self._first = first_clause  # the reply's first clause may still be given on its own

    def feed(self, text: str) -> list[str]:
        self._buffer += text
        done, start = [], 0
        for found in _ENDS.finditer(self._buffer):
            piece = self._buffer[start:found.end()]
            if found.group() != "\n" and _NOT_AN_END.search(piece.rstrip()):
                continue
            if speakable(piece):
                done.append(speakable(piece))
            start = found.end()
        self._buffer = self._buffer[start:]
        if self._first and not done:
            done += self._clause()
        if done:
            self._first = False
        return done

    def _clause(self) -> list[str]:
        for found in _CLAUSE.finditer(self._buffer):
            piece = self._buffer[:found.end()]
            if len(piece.split()) < FIRST_CLAUSE_WORDS or _NOT_AN_END.search(piece.rstrip()[:-1]):
                continue
            self._buffer = self._buffer[found.end():]
            return [speakable(piece)] if speakable(piece) else []
        return []

    def flush(self) -> list[str]:
        rest, self._buffer = speakable(self._buffer), ""
        return [rest] if rest else []
