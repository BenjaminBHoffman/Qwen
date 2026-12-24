"""Settings an update removed, and how to tell the owner about them (Q1; Qwen spec section 1).

Why: every settings section rejects unknown keys, so a typo such as ``voice.prot`` is reported instead of silently
ignored. An update that removes a setting would turn the owner's own, once-valid lines into that same error and stop
every command until the file is edited. A retired setting isn't a typo: it's known, it's harmless, and the owner can
delete it at leisure. So it's dropped before validation, everything keeps working, and ``assistant init`` and
``assistant doctor`` say which lines to delete or rename.

This is the one module that knows the retired names. They are the settings of PersonaPlex, the live-conversation
model that the Qwen design removed (decisions 98 to 110 and 120 in ``docs/DESIGN.md``).

Guarantees:
- ``strip`` removes only the retired keys it's given, from loaded YAML data, and returns those it found in a stable
  order; nothing else in the data changes. A renamed key carries its value to its new name, unless the new name is
  set too, in which case the new one wins.
- ``describe`` is one plain sentence naming each line to delete or rename, never a value from the file.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

WHY = "PersonaPlex, the live conversation it set up, was removed from the design"


@dataclass(frozen=True)
class Retired:
    """A removed setting: its dotted path, and its new name when it was renamed rather than dropped."""

    path: tuple[str, ...]
    renamed_to: str = ""

    @property
    def dotted(self) -> str:
        return ".".join(self.path)


ASSISTANT_YAML = (
    Retired(("voice", "duplex")),
    Retired(("voice", "duplex_url")),
    Retired(("voice", "duplex_artifact")),
    Retired(("voice", "handoff")),
)
PERSONA = (
    Retired(("voice", "preset")),
    Retired(("voice", "handoff_voice"), renamed_to="builtin"),
)


def strip(data: Any, retired: Sequence[Retired]) -> list[Retired]:
    """Remove each retired key from ``data`` (a loaded YAML mapping, changed in place); returns those found."""
    found = []
    for item in retired:
        *parents, key = item.path
        section = data
        for parent in parents:
            section = section.get(parent) if isinstance(section, dict) else None
        if not isinstance(section, dict) or key not in section:
            continue
        value = section.pop(key)
        if item.renamed_to and item.renamed_to not in section:
            section[item.renamed_to] = value
        found.append(item)
    return found


def describe(where: str, found: Sequence[Retired]) -> str:
    """Which lines of ``where`` to delete or rename, and why; empty when nothing was found."""
    if not found:
        return ""
    dropped = [item.dotted for item in found if not item.renamed_to]
    renamed = [f"{item.dotted} to {'.'.join((*item.path[:-1], item.renamed_to))}" for item in found
               if item.renamed_to]
    steps = []
    if dropped:
        steps.append(f"delete {_join(dropped)}")
    if renamed:
        steps.append(f"rename {_join(renamed)}")
    return f"{where} has settings that are no longer used ({WHY}): {' and '.join(steps)}."


def _join(names: Sequence[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"
