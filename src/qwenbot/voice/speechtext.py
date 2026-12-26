"""Only words reach the voice (decision 57).

Found on the owner's Mac (December 2026): Qwen said "<speak>Going quiet.</speak>" aloud, tags and all. The brain had
wrapped its reply in SSML, and nothing between the model and the voice took tags out: only markdown's bullets and
asterisks, and the <silent> tag. Markup a voice is handed is read out or garbled, and so are links, code, and emoji,
whether the model wrote them or copied them from a web page. So everything said passes through ``for_speech``:
a model's thinking (<think>...</think>, even unfinished) goes entirely; any other tag goes and its words stay; HTML
entities are decoded first, so an escaped tag goes too; links keep their words and bare URLs become "a link"; code,
markdown, and symbols that aren't punctuation go. ``for_display`` does the same for what's shown and remembered,
keeping markdown. ``Thoughts`` takes thinking out of a reply as it streams, across the pieces it arrives in.
"""

from __future__ import annotations

import html
import re
import unicodedata

_THINKING = r"(?:think|thinking|thought|reasoning|analysis|scratchpad)"
_THOUGHT = re.compile(rf"<\s*({_THINKING})\b[^>]*>.*?<\s*/\s*\1\s*>", re.IGNORECASE | re.DOTALL)
_THOUGHT_LEFT_OPEN = re.compile(rf"<\s*{_THINKING}\b[^>]*>.*\Z", re.IGNORECASE | re.DOTALL)
_THOUGHT_OPEN = re.compile(rf"<\s*{_THINKING}\b[^>]*>", re.IGNORECASE)
_THOUGHT_CLOSE = re.compile(rf"<\s*/\s*{_THINKING}\s*>", re.IGNORECASE)
_TAG = re.compile(r"<\s*/?\s*[A-Za-z][\w:.-]*(?:\s[^<>]*)?/?\s*>")
_CODE_BLOCK = re.compile(r"```.*?(?:```|\Z)", re.DOTALL)
_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_URL = re.compile(r"(?:\bhttps?://|\bwww\.)[^\s<>()]*[^\s<>().,;:!?'\"]", re.IGNORECASE)
_BULLET = re.compile(r"(?m)^\s*(?:[-*+\u2022]|\d+[.)]|#{1,6})\s+")
_MARKS = re.compile(r"[*_`#~]+|^\s*>\s?", re.MULTILINE)
_KEPT_SYMBOLS = set("$%&+=@/'\"-.,;:!?()\u00b0\u20ac\u00a3\u00a5")


def for_speech(text: str) -> str:
    """``text`` as words to say: no thinking, tags, links, code, markdown, or emoji."""
    text = html.unescape(str(text))
    text = _THOUGHT.sub(" ", text)
    text = _THOUGHT_LEFT_OPEN.sub(" ", text)
    text = _CODE_BLOCK.sub(" ", text)
    text = _LINK.sub(r"\1", text)
    text = _URL.sub("a link", text)
    text = _TAG.sub(" ", text)
    text = _BULLET.sub("", text)
    text = _MARKS.sub("", text)
    text = text.replace("|", ", ")
    text = "".join(character for character in text if _sayable(character))
    return " ".join(text.split())


def for_display(text: str) -> str:
    """``text`` as shown in captions and the Chat tab, and kept in the brain's memory: no thinking and no tags (so
    a reply in tags doesn't teach the next one to use them), markdown kept."""
    text = _THOUGHT.sub(" ", str(text))
    text = _THOUGHT_LEFT_OPEN.sub(" ", text)
    text = _TAG.sub("", text)
    return text.strip()


def _sayable(character: str) -> bool:
    if character.isalnum() or character.isspace() or character in _KEPT_SYMBOLS:
        return True
    category = unicodedata.category(character)
    return category.startswith("P")  # other punctuation (dashes, curly quotes) the voice pauses on


class Thoughts:
    """Takes a model's thinking out of a reply as it streams: everything from <think> to </think>, across pieces.
    A "<" near the end of a piece is held back until it's clear whether it begins such a tag."""

    def __init__(self) -> None:
        self._inside = False
        self._held = ""

    def feed(self, piece: str) -> str:
        text, self._held = self._held + piece, ""
        shown: list[str] = []
        while text:
            if self._inside:
                close = _THOUGHT_CLOSE.search(text)
                if close is None:
                    self._held = text[-24:]  # a closing tag may be split across pieces
                    break
                text, self._inside = text[close.end():], False
                continue
            opening = _THOUGHT_OPEN.search(text)
            if opening is not None:
                shown.append(text[:opening.start()])
                text, self._inside = text[opening.end():], True
                continue
            cut = text.rfind("<")
            if cut != -1 and ">" not in text[cut:] and len(text) - cut < 24:
                shown.append(text[:cut])
                self._held = text[cut:]
            else:
                shown.append(text)
            break
        return "".join(shown)

    def flush(self) -> str:
        """What's left at the end of the reply: held text that turned out not to be a tag; unfinished thinking goes."""
        rest = "" if self._inside else self._held
        self._inside, self._held = False, ""
        return rest
