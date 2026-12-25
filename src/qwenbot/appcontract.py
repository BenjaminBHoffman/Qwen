"""What the Mac app reads from the core, checked against the app's own models (QwenKit's ``Models.swift``).

Why: the app decodes each answer with Swift's ``JSONDecoder`` and ``.convertFromSnakeCase``, and a non-optional field
that's missing, null, or of another kind makes the whole answer unreadable. The app then shows nothing new (the
panel stays on "Qwen's core is starting..."), with no reason anywhere. This finds such a field by its path, such as
``summary.models.roles.brain.in_use``, from the Swift source itself, so the check can't drift from the app.

Read from ``Models.swift``: each ``public struct ...: Decodable`` and its stored ``public var``/``let`` properties
(computed ones, with a body, are skipped). Types: ``String``, ``Int``, ``Double``, ``Bool``, ``T?``, ``[T]``,
``[String: T]``, and the structs themselves. Extra keys in the JSON are fine, as they are for ``JSONDecoder``.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

_STRUCT = re.compile(r"public struct (\w+)\s*:[^{]*\bDecodable\b[^{]*\{(.*?)\n\}", re.DOTALL)
_FIELD = re.compile(r"^\s*public (?:var|let) (\w+): ([^{=\n]+?)\s*$", re.MULTILINE)
Kind = tuple[Any, ...]

# The answers the app decodes, by route, with the type it decodes each as (AppModel.swift).
APP_READS: tuple[tuple[str, str], ...] = (
    ("/api/summary", "Summary"),
    ("/api/devices", "DevicesInfo"),
    ("/api/personas", "PersonaList"),
    ("/api/plugins", "[PluginInfo]"),
    ("/api/voiceid", "VoiceIDStatus"),
    ("/api/rules", "RulesInfo"),
    ("/api/chat", "ChatLog"),
    ("/api/workspace", "WorkTrail"),
)


def models(source: str) -> dict[str, list[tuple[str, Kind]]]:
    """The Decodable structs in Swift ``source``: name -> [(field, type)]."""
    found: dict[str, list[tuple[str, Kind]]] = {}
    for match in _STRUCT.finditer(source):
        # A comment after a property (`public var style: [String]?  // ...`) isn't part of its type: before this, the
        # comment hid the `?`, and an optional field was checked as a required one.
        found[match.group(1)] = [(name, parse(kind.split("//", 1)[0])) for name, kind in _FIELD.findall(match.group(2))]
    return found


def load(path: Path) -> dict[str, list[tuple[str, Kind]]]:
    return models(Path(path).read_text(encoding="utf-8"))


def parse(text: str) -> Kind:
    text = text.strip()
    if text.endswith("?"):
        return ("optional", parse(text[:-1]))
    if text.startswith("[") and text.endswith("]"):
        inner, depth = text[1:-1], 0
        for index, char in enumerate(inner):
            depth += char == "["
            depth -= char == "]"
            if char == ":" and depth == 0:
                return ("dict", parse(inner[index + 1:]))
        return ("list", parse(inner))
    return ("named", text)


def camel(key: str) -> str:
    """A JSON key as ``.convertFromSnakeCase`` turns it into a Swift property name."""
    words = key.split("_")
    if len(words) == 1:
        return key
    return words[0] + "".join(word.capitalize() for word in words[1:])


def problems(value: Any, kind: str | Kind, structs: dict[str, list[tuple[str, Kind]]], path: str = "") -> list[str]:
    """Every field in ``value`` that the app couldn't decode as ``kind`` (a Swift type), by its path."""
    found: list[str] = []
    _check(value, parse(kind) if isinstance(kind, str) else kind, structs, path or "answer", found)
    return found


def _check(value: Any, kind: Kind, structs: dict[str, list[tuple[str, Kind]]], path: str, found: list[str]) -> None:
    tag = kind[0]
    if tag == "optional":
        if value is not None:
            _check(value, kind[1], structs, path, found)
        return
    if value is None:
        found.append(f"{path}: missing or null, and the app needs it")
        return
    if tag == "list":
        if not isinstance(value, list):
            found.append(f"{path}: should be a list, not {type(value).__name__}")
            return
        for index, item in enumerate(value):
            _check(item, kind[1], structs, f"{path}[{index}]", found)
        return
    if tag == "dict":
        if not isinstance(value, dict):
            found.append(f"{path}: should be an object, not {type(value).__name__}")
            return
        for key, item in value.items():
            _check(item, kind[1], structs, f"{path}.{key}", found)
        return
    name = kind[1]
    simple = {"String": (str,), "Int": (int,), "Double": (int, float), "Float": (int, float), "Bool": (bool,)}
    if name in simple:
        wanted = simple[name]
        if (isinstance(value, bool) and bool not in wanted) or not isinstance(value, wanted):
            found.append(f"{path}: should be {name}, not {type(value).__name__} ({repr(value)[:40]})")
        return
    if name not in structs:
        return  # a type this check doesn't know (Date, URL): left to the app
    if not isinstance(value, dict):
        found.append(f"{path}: should be an object ({name}), not {type(value).__name__}")
        return
    by_property = {camel(key): key for key in value}
    for field, field_kind in structs[name]:
        key = by_property.get(field)
        if key is None:
            if field_kind[0] != "optional":
                found.append(f"{path}.{_snake(field)}: missing, and the app needs it")
            continue
        _check(value[key], field_kind, structs, f"{path}.{key}", found)


def _snake(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", name).lower()
