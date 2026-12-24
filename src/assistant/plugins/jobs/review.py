"""The review screen's logic (FR-G10), apart from the page itself, so every rule is tested without a browser.

Guarantees:
- The owner can save answers, approve, mark as applied, or skip. Approving is the only way a queued job moves on
  (FR-G9), and it keeps the approved mappings in the label cache, so the same field is never asked twice (FR-G6).
- "Remember this answer" writes into ``profile.yaml`` in place, keeping comments and layout; or fills an empty
  answer-bank entry; or adds a new one; or saves it per company. Drafts, uploads, and always-ask answers are never
  stored (FR-G10).
- The action log records which field was remembered where, never the value.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from ...core.actionlog import ActionLog
from ...core.yamledit import set_scalar
from .config import JobsPaths
from .forms import ALWAYS_ASK, Field, LabelCache
from .history import History
from .review_queue import QueueItem, ReviewQueue

Where = Literal["profile", "bank", "company"]


class ReviewError(ValueError):
    """Something the owner asked for can't be done; the message says why."""


@dataclass(frozen=True)
class Question:
    key: str
    label: str
    kind: str
    options: tuple[str, ...]
    required: bool
    value: Any
    tier: str
    source: str

    @property
    def storable(self) -> bool:
        kept = self.tier not in ("generated", "always_ask") and self.kind != "file"
        return kept and not ALWAYS_ASK.search(self.label)

    @property
    def remembered_as(self) -> tuple[Where, str] | None:
        """Where this answer goes by default: its profile field, its saved question, or a new question by label."""
        if not self.storable:
            return None
        if self.source.startswith("profile:"):
            return "profile", self.source.removeprefix("profile:")
        if self.source.startswith("bank:"):
            return "bank", self.source.removeprefix("bank:")
        return "bank", self.label


class Review:
    def __init__(self, paths: JobsPaths, *, history: History, log: ActionLog) -> None:
        self.paths = paths
        self.log = log
        self.queue = ReviewQueue(paths.queue, history=history, log=log)
        self.cache = LabelCache(paths.label_cache)

    def waiting(self) -> list[QueueItem]:
        return self.queue.items("waiting")

    def questions(self, item: QueueItem) -> list[Question]:
        return [Question(fill["key"], fill["label"], fill.get("kind", ""), tuple(fill.get("options") or ()),
                         bool(fill.get("required")), item.overrides.get(fill["key"], fill["value"]), fill["tier"],
                         fill["source"]) for fill in item.fills]

    def save(self, key: str, answers: Mapping[str, Any]) -> QueueItem:
        item = self._item(key)
        item.overrides.update(answers)
        self.log.record("jobs", "review.save", job=key, fields=len(answers))
        return self.queue.save(item)

    def unanswer(self, key: str, field_key: str) -> QueueItem:
        item = self._item(key)
        item.overrides.pop(field_key, None)
        return self.queue.save(item)

    def approve(self, key: str, answers: Mapping[str, Any] | None = None) -> QueueItem:
        item = self.queue.approve(key, answers)
        for question in self.questions(item):
            place = question.remembered_as
            if place is not None and question.source.startswith(("profile:", "bank:")):
                self.cache.put(self._field(question), place[0], place[1])
        return item

    def skip(self, key: str) -> QueueItem:
        return self.queue.skip(key)

    def mark_applied(self, key: str) -> QueueItem:
        return self.queue.mark_applied(key)

    def remember(self, key: str, field_key: str, value: str | bool, *, where: Where | None = None,
                 name: str = "") -> str:
        """Keep one answer for future applications; returns a sentence saying where it went."""
        item = self._item(key)
        question = next((q for q in self.questions(item) if q.key == field_key), None)
        if question is None:
            raise ReviewError("That question isn't part of this application.")
        default = question.remembered_as
        if default is None:
            raise ReviewError("Drafts, uploads, and always-ask answers are never stored.")
        place: Where = where or default[0]
        target = name or (default[1] if place == default[0] or place == "company" else "")
        if place == "profile":
            if not target or (default[0] != "profile" and not name):
                raise ReviewError("Choose the profile field to keep this answer in.")
            set_scalar(self.paths.profile, target.split("."), value)
            self.cache.put(self._field(question), "profile", target)
            said = f"Saved in your profile as {target}."
        else:
            question_text = target if default[0] == "bank" or name else question.label
            company = str(item.job.get("company", ""))
            keys = ["answers", question_text] if place == "bank" else ["by_company", company, question_text]
            set_scalar(self.paths.answer_bank, keys, value)
            self.cache.put(self._field(question), "bank", question_text)
            said = "Saved in your answer bank." if place == "bank" else f"Saved for {company} only."
        self.log.record("jobs", "review.remember", job=key, field=question.label, where=place)
        return said

    def _item(self, key: str) -> QueueItem:
        item = self.queue.get(key)
        if item is None:
            raise ReviewError(f"No application for {key} is in the review queue.")
        return item

    @staticmethod
    def _field(question: Question) -> Field:
        kinds = ("text", "email", "tel", "url", "number", "textarea", "select", "radio", "checkbox", "file",
                 "combobox")
        kind = question.kind if question.kind in kinds else "text"
        return Field(question.key, question.label, kind, question.required, question.options)  # type: ignore[arg-type]
