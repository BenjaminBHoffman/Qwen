"""Answering queued questions by voice (FR-G11, FR-B4).

"Let's answer questions" starts a dialog over every queued question the review screen can take by voice: choices
are read out and spoken answers matched to them (spoken numbers count: "five to seven years"); text
answers are taken as said (with "at" and "dot" turned into an
email address for email fields). Skip, undo, and stop work at any point. Answers are saved to the application and
remembered as the review screen would, then the next job's questions follow.

Guarantees:
- Everything said is handled on the Mac; the dialog never calls a model (FR-B4).
- Government IDs, dates of birth, and signatures are never asked aloud; they wait for the review screen. Uploads and
  drafted answers aren't asked either. Approval still happens only in the review screen.
- An answer that matches none of the choices is asked again, never guessed (FR-G6).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from ...core.plugin import Dialog, Reply, normalize, number
from .forms import ALWAYS_ASK, match_option
from .review import Question, Review
from .review_queue import QueueItem

VOICE_KINDS = frozenset({"text", "email", "tel", "url", "number", "select", "radio", "checkbox", "combobox"})
STOP = frozenset({"stop", "cancel", "quit", "that's all", "that's enough", "enough", "done"})
SKIP = frozenset({"skip", "skip it", "next", "pass", "skip this one"})
UNDO = frozenset({"undo", "go back", "back", "undo that"})
YES = frozenset({"yes", "yeah", "yep", "sure", "i agree", "agree", "true", "checked", "check it"})
NO = frozenset({"no", "nope", "false", "don't", "do not", "unchecked"})
_UNITS = {word: value for value, word in enumerate([
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve",
    "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen"])}
_TENS = {word: value * 10 for value, word in enumerate(
    ["twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"], start=2)}
_TENS_WORDS, _DIGIT_WORDS, _UNIT_WORDS = "|".join(_TENS), "|".join(list(_UNITS)[1:10]), "|".join(_UNITS)
_NUMBER_WORDS = re.compile(rf"\b(?:({_TENS_WORDS})(?:[\s-]({_DIGIT_WORDS}))?|({_UNIT_WORDS}))\b", re.IGNORECASE)


def voice_fields(item: QueueItem, review: Review) -> list[Question]:
    """The queued questions of ``item`` that can be answered by voice and still need an answer."""
    return [q for q in review.questions(item) if q.tier in ("unresolved", "always_ask") and q.kind in VOICE_KINDS
            and not ALWAYS_ASK.search(q.label) and q.key not in item.overrides]


class AnsweringDialog(Dialog):
    def __init__(self, review: Review, items: Sequence[QueueItem]) -> None:
        self.review = review
        self.pending: list[tuple[QueueItem, Question]] = [
            (item, question) for item in items for question in voice_fields(item, review)]
        self.index = 0
        self.answered: list[tuple[QueueItem, Question]] = []
        self._done = False

    @property
    def done(self) -> bool:
        return self._done

    def start(self) -> Reply:
        if not self.pending:
            self._done = True
            return Reply("No questions are waiting for you.")
        jobs = len({item.key for item, _q in self.pending})
        count = len(self.pending)
        intro = f"There {'is' if count == 1 else 'are'} {count} question{'s' if count != 1 else ''} for {jobs} " \
                f"application{'s' if jobs != 1 else ''}. Say skip, undo, or stop at any time."
        return self._ask(intro, new_job=True)

    def handle(self, text: str) -> Reply:
        said = normalize(text).lower().strip(" .!?")
        if said in STOP:
            return self._finish("Okay.")
        if said in SKIP:
            self.index += 1
            return self._ask("Skipped.")
        if said in UNDO:
            if not self.answered:
                return Reply("There's nothing to undo yet. " + self._question_text(new_job=False))
            item, question = self.answered.pop()
            self.review.unanswer(item.key, question.key)
            self.index = self.pending.index((item, question))
            return self._ask("Undone.")
        item, question = self.pending[self.index]
        value = _interpret(question, text)
        if value is None:
            return Reply(f"I didn't catch which one. {self._choices(question)}")
        self.review.save(item.key, {question.key: value})
        if question.storable:
            self.review.remember(item.key, question.key, value)
        self.answered.append((item, question))
        self.index += 1
        return self._ask("Got it.")

    def _ask(self, prefix: str, *, new_job: bool = False) -> Reply:
        if self.index >= len(self.pending):
            return self._finish(f"{prefix} That's every question.")
        current = self.pending[self.index][0].key
        previous = self.pending[self.index - 1][0].key if self.index > 0 else ""
        return Reply(f"{prefix} {self._question_text(new_job=new_job or current != previous)}".strip())

    def _question_text(self, *, new_job: bool) -> str:
        item, question = self.pending[self.index]
        job = f"For {item.job.get('company')}'s {item.job.get('title')}: " if new_job else ""
        return f"{job}{question.label.rstrip('?')}? {self._choices(question)}".strip()

    @staticmethod
    def _choices(question: Question) -> str:
        if question.kind == "checkbox":
            return "Yes or no?"
        if not question.options:
            return ""
        if len(question.options) > 8:
            return "Say your answer, and I'll match it to the list."
        return f"The choices are {', '.join(question.options[:-1])}, or {question.options[-1]}." \
            if len(question.options) > 1 else f"The choice is {question.options[0]}."

    def _finish(self, prefix: str) -> Reply:
        self._done = True
        saved = len(self.answered)
        return Reply(f"{prefix} I saved {saved} answer{'s' if saved != 1 else ''}. Approve the applications in the "
                     "review screen when you're ready.")


def _digits(text: str) -> str:
    """Spoken numbers as digits: "five to seven years" becomes "5 to 7 years", "twenty five" becomes "25"."""
    def value(found: re.Match[str]) -> str:
        if found.group(3):
            return str(_UNITS[found.group(3).lower()])
        return str(_TENS[found.group(1).lower()] + (_UNITS[found.group(2).lower()] if found.group(2) else 0))

    return _NUMBER_WORDS.sub(value, text)


def _interpret(question: Question, text: str) -> Any:
    spoken = normalize(text).strip().rstrip(".")
    if question.kind == "checkbox":
        word = spoken.lower()
        return True if word in YES else False if word in NO else None
    if question.options:
        return match_option(spoken, question.options) or match_option(_digits(spoken), question.options)
    if question.kind == "number":
        found = number(spoken)
        return str(found) if found is not None else None
    if question.kind == "email":
        address = re.sub(r"\s+at\s+", "@", spoken.lower())
        address = re.sub(r"\s+dot\s+", ".", address).replace(" ", "")
        return address if re.fullmatch(r"[^@\s]+@[^@\s]+\.[a-z]{2,}", address) else None
    return spoken or None
