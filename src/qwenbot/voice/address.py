"""Whether something heard is meant for Qwen (decision 28 in docs/DESIGN.md).

Qwen answers when a sentence starts with its name ("Qwen, what's on today?", "Hey Qwen, ..."), while a conversation
with it is open (a few seconds after it last spoke, or after it asked something), and speaks unprompted only to report
on the work you gave it. Everything else in the room is dropped: recognised on this Mac, found not to be for Qwen, and
never shown, logged, or sent to a model.

Speech recognition spells the name many ways ("Gwen", "Quinn", "Queen", "Q when"), so ``sounds_like`` lists them,
and the active persona's own name counts too ("Jarvis, ..."). "When" isn't one of them: sentences start with it all
the time. A sentence is addressed when its first word, after at most three openers ("hey", "okay so um", "excuse me"),
is the name. The built-in spellings always count, with any the owner (or a repeat) added in qwen.yaml on top.

The name said as an aside (``mentioned``) counts too, less surely: between commas mid-sentence ("So I was thinking,
Qwen, could you...") or after a comma at the very end ("What's the weather, Qwen?"). Such a turn goes to the brain
marked as possibly not for it, so it can stay silent if, say, a person in the room called Quinn was meant.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

SOUNDS_LIKE = ("qwen", "kwen", "gwen", "quinn", "queen", "quen", "kuen", "kwin", "qwin", "quin", "wen", "kwenn",
               "qwenn", "gwyn", "gwynn", "quenn", "gwenn", "kwan", "quan", "qwan", "cue when", "q wen")
GREETS = ("hey", "hi", "hello", "ok", "okay", "yo")  # openers that come before a name, when a name is meant
# Never learned as the name (a word recognition heard after "hey"): ordinary words, said to anyone.
COMMON = frozenset({"you", "there", "what", "when", "then", "now", "how", "wait", "well", "one", "man", "guys",
                    "dude", "so", "the", "a", "and", "i", "it", "is", "that", "this", "can", "do", "did", "look",
                    "listen", "come", "go", "stop", "babe", "honey", "mom", "dad", "everyone", "all", "yeah", "yes",
                    "no", "thanks", "thank", "sorry", "hold", "check", "let", "lets", "let's", "we", "my", "me"})
OPENERS = ("hey", "hi", "hello", "ok", "okay", "so", "oh", "yo", "um", "uh", "and", "alright", "right", "well",
           "please", "excuse me", "there", "hmm", "hm", "er", "erm", "ah", "actually", "now", "listen", "look", "oi")
STOPS = ("stop", "wait", "cancel", "be quiet", "quiet", "shush", "shut up", "hold on", "enough", "pause",
         "stop talking", "that's enough", "one sec", "one second")
# Ends close the conversation, not just the sentence: Qwen stops and waits for its name again (the brain's
# end_conversation tool catches the rest: "thanks, that's everything", "talk later").
ENDS = ("never mind", "nevermind", "forget it", "forget about it", "cancel that", "that's all", "that's it",
        "no thanks", "nothing", "all good", "i'm good", "we're done", "bye", "goodbye", "nothing else")
WAKES = ("", "wake up", "wake", "you there", "are you there")
# What a listener says to show they're following, not to take the floor (decision 45): said over Qwen, it goes on.
# Recognition writes these many ways ("Mm-hmm.", "mhm", "Uh huh"), so words are compared without punctuation.
BACKCHANNELS = frozenset({"yeah", "yep", "yup", "yes", "ya", "mm", "mmm", "hmm", "hm", "mhm", "mmhmm", "mmhm",
                          "mm hmm", "mm hm", "uh huh", "uhhuh", "uh hum", "okay", "ok", "kay", "right", "sure",
                          "got it", "i see", "cool", "nice", "wow", "oh", "ah", "aha", "true", "exactly",
                          "totally", "ha", "haha", "hah", "lol", "great", "perfect", "alright", "all right"})
_SENTENCE = re.compile(r"(?<=[.!?])\s+")
_WORDS = re.compile(r"[a-z0-9']+")


class Addressing:
    def __init__(self, names: Iterable[str] = SOUNDS_LIKE) -> None:
        cleaned = sorted({" ".join(_WORDS.findall(name.lower())) for name in (*SOUNDS_LIKE, *names)} - {""},
                         key=len, reverse=True)
        self.names = tuple(cleaned)
        spelled = "|".join(r"\W+".join(map(re.escape, name.split())) for name in cleaned) or "qwen"
        openers = "|".join(r"\s+".join(map(re.escape, opener.split())) for opener in OPENERS)
        name = rf"(?P<name>{spelled}|q[\s-]+wh?en)"
        self._start = re.compile(rf"^\W*(?:(?:{openers})\b\W*){{0,3}}{name}\b[\s,.!?:;-]*", re.IGNORECASE)
        # An aside: between commas mid-sentence, or after a comma at the very end of what was said.
        self._aside = re.compile(rf",\s*(?:hey\s+)?{name}\s*(?:,|(?P<end>[.!?]*\s*$))", re.IGNORECASE)

    def named(self, text: str) -> str | None:
        """What was said to Qwen: the text after its name, from the first sentence that starts with it ("" when the
        name was all); None when no sentence starts with the name."""
        sentences = _SENTENCE.split(" ".join(text.split()))
        for index, sentence in enumerate(sentences):
            match = self._start.match(sentence)
            if match:
                return " ".join([sentence[match.end():], *sentences[index + 1:]]).strip()
        return None

    def mentioned(self, text: str) -> bool:
        """Whether the name was said as an aside: "..., Qwen, ..." or "..., Qwen?" at the end (see the module)."""
        return self._aside.search(" ".join(text.split())) is not None

    def canonical(self, text: str, name: str = "Qwen", *, spellings: Iterable[str] = SOUNDS_LIKE) -> str:
        """``text`` with the name spelled properly where it addresses Qwen ("Gwen, what's up?" becomes "Qwen, what's
        up?"), so the brain isn't thrown by recognition's spelling. Only recognition's spellings of Qwen are changed:
        a persona's own name ("Jarvis, ...") stays."""
        sounds = {" ".join(_WORDS.findall(spelling.lower())) for spelling in (*spellings, *SOUNDS_LIKE)}

        def spelled(heard: str) -> bool:
            words = " ".join(_WORDS.findall(heard.lower()))
            return words in sounds or words.startswith("q ")

        sentences = _SENTENCE.split(" ".join(text.split()))
        for index, sentence in enumerate(sentences):
            match = self._start.match(sentence)
            if match:
                if spelled(match.group("name")):
                    sentences[index] = sentence[:match.start("name")] + name + sentence[match.end("name"):]
                break
        joined = " ".join(sentences)
        aside = self._aside.search(joined)
        if aside and spelled(aside.group("name")):
            joined = joined[:aside.start("name")] + name + joined[aside.end("name"):]
        return joined

    @staticmethod
    def candidate(text: str) -> tuple[str, list[str]] | None:
        """For a turn that wasn't for Qwen but began like a call ("hey owen, what's the weather"): the word in the
        name's place and the words after it, so that a repeat with the real name can teach it (stream.py)."""
        words = _WORDS.findall(text.lower())
        if len(words) < 2 or words[0] not in GREETS:
            return None
        index = 2 if len(words) > 2 and words[1] in GREETS else 1
        word = words[index] if index < len(words) else ""
        if not 3 <= len(word) <= 10 or word in COMMON or not word.isalpha():
            return None
        return word, words[index + 1:]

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
    def is_backchannel(text: str) -> bool:
        """A listener's "mm-hm", "yeah, right", "oh nice": at most three words, every one of them (or each pair, as
        in "uh huh") a way of saying "go on". Anything with more to it ("yeah, but the blue one") isn't."""
        words = _WORDS.findall(text.lower().replace("-", " "))
        if not 1 <= len(words) <= 3:
            return False
        index = 0
        while index < len(words):
            pair = " ".join(words[index:index + 2])
            if index + 1 < len(words) and pair in BACKCHANNELS:
                index += 2
            elif words[index] in BACKCHANNELS:
                index += 1
            else:
                return False
        return True

    @staticmethod
    def is_wake(rest: str) -> bool:
        """The name alone, or "wake up": answered with "I'm listening.", as the wake phrase is."""
        return " ".join(_WORDS.findall(rest.lower())) in WAKES

    @staticmethod
    def echo(text: str, spoken: Iterable[str], *, fragment: bool = False) -> bool:
        """Whether ``text`` is mostly words Qwen just said: its own voice, heard back through the speakers. That's a
        sentence much like one it said, or five words or more nearly all from what it said, which is a part of a long
        sentence heard back. A short reply that echoes its words ("yes, make it blue") is the owner's.

        With ``fragment``, for speech that began over Qwen's voice: up to six words, every one of them in a sentence
        it just said, are its own voice too (decision 52). Found live: holding Qwen's voice cut its echo to a word or
        three ("I'm", "It's 44"), which the rules above don't catch, and Qwen took them for the owner going on."""
        heard = set(_WORDS.findall(text.lower()))
        spoken = list(spoken)
        if fragment and 1 <= len(heard) <= 6:
            if any(heard <= set(_WORDS.findall(sentence.lower())) for sentence in spoken):
                return True
        if len(heard) < 2:
            return False
        everything: set[str] = set()
        for sentence in spoken:
            said = set(_WORDS.findall(sentence.lower()))
            everything |= said
            if said and len(heard & said) / len(heard | said) >= 0.6:
                return True
        return len(heard) >= 5 and len(heard & everything) / len(heard) >= 0.8
