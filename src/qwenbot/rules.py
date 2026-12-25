"""The owner's standing rules, and the facts Qwen keeps (decision 26 in docs/DESIGN.md).

A rule is how Qwen should behave from now on, in the owner's words: "never use emoji", "call me Ben", "write projects
in TypeScript". It applies to the conversation (the brain), to projects (the orchestrator and the coder), or to
everything. Rules live in ``config/rules.json``, are listed and edited in the app's Rules tab, and reach the models as
instructions on every turn, outside the ``<data>`` that the models treat as information only.

Facts are what the owner asked Qwen to remember ("my sister is Ana"), a line ``- fact`` each in ``config/memory.md``;
they reach the brain as data.

Guarantees:
- Rules come only from the owner: the Rules tab, or the brain's add_rule tool, which its instructions restrict to what
  the owner said in this conversation. The brain says each rule back as it saves it, and the tab shows them all.
- A rule shapes how Qwen talks and builds; it never changes what needs the owner's approval (the gate doesn't read
  rules, and the brain's instructions say so).
- At most 100 rules, each 3 to 300 characters; the same rule twice is refused; every write is atomic.
"""

from __future__ import annotations

import re
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

from .util.fsutil import read_json, write_atomic, write_json

SCOPES = ("everything", "conversation", "projects")
MOST_RULES = 100
_WORD = re.compile(r"[a-z0-9']+")
_FILLER = frozenset({"the", "a", "an", "rule", "rules", "about", "that", "this", "my", "to", "of", "and", "i", "you",
                     "me", "for", "in", "on", "with", "it", "is", "be", "please", "remove", "delete", "forget", "drop",
                     "one", "say", "saying", "says"})


class RuleError(ValueError):
    """A rule that can't be saved or found as given; the message says why, for the owner or the brain."""


@dataclass
class Rule:
    id: str
    text: str
    applies_to: str = "everything"
    source: str = "app"
    created: float = 0.0


class Rules:
    def __init__(self, path: Path, *, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path)
        self._clock = clock
        self._lock = threading.Lock()

    def list(self) -> list[Rule]:
        data = read_json(self.path, {"rules": []})
        found: list[Rule] = []
        for item in (data.get("rules") if isinstance(data, dict) else None) or []:
            if not isinstance(item, dict) or not str(item.get("text") or "").strip():
                continue
            scope = str(item.get("applies_to") or "everything")
            found.append(Rule(str(item.get("id") or secrets.token_hex(3)), _clean(item["text"]),
                              scope if scope in SCOPES else "everything", str(item.get("source") or "app"),
                              float(item.get("created") or 0.0)))
        return found

    def texts(self, scope: str) -> list[str]:
        """What the models follow for ``scope`` ("conversation" or "projects"): its rules and those for everything."""
        return [rule.text for rule in self.list() if rule.applies_to in ("everything", scope)]

    def add(self, text: str, applies_to: str = "everything", *, source: str = "app") -> Rule:
        text, scope = _clean(text), (applies_to or "everything").strip().lower()
        if scope not in SCOPES:
            raise RuleError(f"A rule applies to the conversation, projects, or everything, not {applies_to!r}.")
        if not 3 <= len(text) <= 300:
            raise RuleError("A rule is a sentence of 3 to 300 characters.")
        with self._lock:
            rules = self.list()
            if any(rule.text.casefold() == text.casefold() for rule in rules):
                raise RuleError(f"That rule is already saved: {text}")
            if len(rules) >= MOST_RULES:
                raise RuleError(f"There are already {MOST_RULES} rules; remove some in the Rules tab first.")
            rule = Rule(secrets.token_hex(3), text, scope, str(source)[:20], self._clock())
            self._save([*rules, rule])
        return rule

    def remove(self, which: str) -> Rule:
        """Remove the rule with this id, or the one these words match best."""
        with self._lock:
            rules = self.list()
            rule = _find(rules, which)
            self._save([kept for kept in rules if kept.id != rule.id])
        return rule

    def _save(self, rules: list[Rule]) -> None:
        write_json(self.path, {"rules": [asdict(rule) for rule in rules]})


class Facts:
    """What the owner asked Qwen to remember, a line ``- fact`` each in ``config/memory.md``."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def list(self) -> list[str]:
        if not self.path.exists():
            return []
        return [line[2:].strip() for line in self.path.read_text(encoding="utf-8").splitlines()
                if line.startswith("- ") and line[2:].strip()]

    def add(self, fact: str) -> str:
        fact = _clean(fact)[:300]
        if not fact:
            raise RuleError("There's nothing to remember in that.")
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(f"- {fact}\n")
        return fact

    def forget(self, fact: str) -> bool:
        wanted = _clean(fact).casefold()
        with self._lock:
            facts = self.list()
            kept = [item for item in facts if item.casefold() != wanted]
            if len(kept) == len(facts):
                return False
            write_atomic(self.path, "".join(f"- {item}\n" for item in kept))
        return True


def _clean(text: object) -> str:
    return " ".join(str(text).split()).strip()


def _find(rules: list[Rule], which: str) -> Rule:
    which = _clean(which)
    for rule in rules:
        if rule.id == which or (which and which.casefold() == rule.text.casefold()):
            return rule
    wanted = set(_WORD.findall(which.lower())) - _FILLER
    best, score = None, 0
    for rule in rules:
        overlap = len(wanted & set(_WORD.findall(rule.text.lower())))
        if overlap > score:
            best, score = rule, overlap
    if best is None or score < min(2, len(wanted)):
        raise RuleError("No saved rule matches that; list_rules shows them, and so does the Rules tab.")
    return best
