"""Whether something heard is meant for Qwen (decision 28 in docs/DESIGN.md).

Qwen answers when a sentence starts with its name ("Qwen, what's on today?", "Hey Qwen, ..."), while a conversation
with it is open (a few seconds after it last spoke, or after it asked something), and speaks unprompted only to report
on the work you gave it. Everything else in the room is dropped: recognised on this Mac, found not to be for Qwen, and
never shown, logged, or sent to a model.

Speech recognition spells the name many ways ("Gwen", "Quinn", "Queen", "Q when"), so ``sounds_like`` lists them,
and the active persona's own name counts too ("Jarvis, ..."). "When" isn't one of them: sentences start with it all
the time. A sentence is addressed when its first word, after at most two openers ("hey", "okay so"), is the name.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

SOUNDS_LIKE = ("qwen", "kwen", "gwen", "quinn", "queen", "quen", "kuen", "kwin", "qwin", "quin")
OPENERS = ("hey", "hi", "hello", "ok", "okay", "so", "oh", "yo", "um", "uh", "and", "alright", "right", "well",
           "please")
STOPS = ("stop", "wait", "cancel", "be quiet", "quiet", "shush", "shut up", "hold on", "enough", "pause",
         "stop talking", "that's enough", "one sec", "one second")
# Ends close the conversation, not just the sentence: Qwen stops and waits for its name again (the brain's
# end_conversation tool catches the rest: "thanks, that's everything", "talk later").
ENDS = ("never mind", "nevermind", "forget it", "forget about it", "cancel that", "that's all", "that's it",
        "no thanks", "nothing", "all good", "i'm good", "we're done", "bye", "goodbye", "nothing else")
WAKES = ("", "wake up", "wake", "you there", "are you there")
_SENTENCE = re.compile(r"(?<=[.!?])\s+")
_WORDS = re.compile(r"[a-z0-9']+")


class Addressing:
    def __init__(self, names: Iterable[str] = SOUNDS_LIKE) -> None:
        cleaned = sorted({" ".join(_WORDS.findall(name.lower())) for name in names} - {""}, key=len, reverse=True)
        self.names = tuple(cleaned)
        spelled = "|".join(r"\W+".join(map(re.escape, name.split())) for name in cleaned) or "qwen"
        openers = "|".join(map(re.escape, OPENERS))
        self._start = re.compile(rf"^\W*(?:(?:{openers})\b\W*){{0,2}}(?P<name>{spelled}|q[\s-]+wh?en)\b[\s,.!?:;-]*",
                                 re.IGNORECASE)

    def named(self, text: str) -> str | None:
        """What was said to Qwen: the text after its name, from the first sentence that starts with it ("" when the
        name was all); None when no sentence starts with the name."""
        sentences = _SENTENCE.split(" ".join(text.split()))
        for index, sentence in enumerate(sentences):
            match = self._start.match(sentence)
            if match:
                return " ".join([sentence[match.end():], *sentences[index + 1:]]).strip()
        return None

    def canonical(self, text: str, name: str = "Qwen", *, spellings: Iterable[str] = SOUNDS_LIKE) -> str:
        """``text`` with the name spelled properly where it addresses Qwen ("Gwen, what's up?" becomes "Qwen, what's
        up?"), so the brain isn't thrown by recognition's spelling. Only recognition's spellings of Qwen are changed:
        a persona's own name ("Jarvis, ...") stays."""
        sounds = {" ".join(_WORDS.findall(spelling.lower())) for spelling in (*spellings, *SOUNDS_LIKE)}
        sentences = _SENTENCE.split(" ".join(text.split()))
        for index, sentence in enumerate(sentences):
            match = self._start.match(sentence)
            if match:
                heard = " ".join(_WORDS.findall(match.group("name").lower()))
                if heard in sounds or heard.startswith("q "):
                    sentences[index] = sentence[:match.start("name")] + name + sentence[match.end("name"):]
                break
        return " ".join(sentences)

    @staticmethod
    def is_end(text: str) -> bool:
        """A short "never mind", "that's all", "bye": the conversation is over."""
        words = _WORDS.findall(text.lower())
        if not 1 <= len(words) <= 4:
            return False
        said = " " + " ".join(words) + " "
        return any(f" {phrase} " in said for phrase in ENDS)

    @staticmethod
    def is_stop(text: str) -> bool:
        """A short "stop", "wait", "never mind": said while Qwen talks, it stops Qwen without asking the brain."""
        words = _WORDS.findall(text.lower())
        if not 1 <= len(words) <= 3:
            return False
        said = " " + " ".join(words) + " "
        return any(f" {phrase} " in said for phrase in STOPS)

    @staticmethod
    def is_wake(rest: str) -> bool:
        """The name alone, or "wake up": answered with "I'm listening.", as the wake phrase is."""
        return " ".join(_WORDS.findall(rest.lower())) in WAKES

    @staticmethod
    def echo(text: str, spoken: Iterable[str]) -> bool:
        """Whether ``text`` is mostly words Qwen just said: its own voice, heard back through the speakers."""
        heard = set(_WORDS.findall(text.lower()))
        if len(heard) < 2:
            return False
        for sentence in spoken:
            said = set(_WORDS.findall(sentence.lower()))
            if said and len(heard & said) / len(heard | said) >= 0.6:
                return True
        return False
