"""Cutting a reply into sentences as it's written, so speech starts on the first one (ported from the old project's
``voice/converse.py``; the audio stream imports ``Sentences`` from here).

Guarantees: a decimal ("3.5"), a time ("4 p.m."), or a title ("Dr.") doesn't end a sentence; markdown a model writes
anyway (bullets, asterisks, headings) is taken out, since it would be read aloud; ``flush`` gives what's left.
"""

from __future__ import annotations

import re

_ENDS = re.compile(r"[.!?]+[\"')\]]*(?=\s)|\n")
_NOT_AN_END = re.compile(r"(?:\b(?:mr|mrs|ms|dr|st|vs|etc|e\.g|i\.e|a\.m|p\.m|no)|\b[a-z])\.$", re.IGNORECASE)
_MARKUP = re.compile(r"^\s*(?:[-*\u2022]|#{1,6}|\d+[.)])\s+|[*_`#]+")


def speakable(text: str) -> str:
    return " ".join(_MARKUP.sub("", text).split())


class Sentences:
    def __init__(self) -> None:
        self._buffer = ""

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
        return done

    def flush(self) -> list[str]:
        rest, self._buffer = speakable(self._buffer), ""
        return [rest] if rest else []
