"""Edit one value in a YAML file the owner maintains, keeping every comment and the layout (NFR-8.4).

Why: ``profile.yaml``, ``answer_bank.yaml``, and ``assistant.yaml`` are the owner's files, full of their own notes.
Loading and re-dumping them would throw those notes away. So the review screen's "remember this answer" and the
settings commands change exactly one line (or append one), and nothing else.

How: the target key is found line by line, by indentation, under its parent keys. Its value is replaced in place,
keeping the comment after it; a missing key is appended at the end of its section with the section's indentation.

Guarantees:
- Verified before writing: the edited text is parsed again, and it must equal the original data with only the target
  value changed. Anything else (an unusual layout this editor misjudged) raises ``YamlEditError`` and leaves the
  file untouched. A wrong edit can therefore never be saved.
- The write is atomic and keeps the file's permissions.
- Values are rendered by PyYAML's own quoting rules, so a string such as "yes", "null", or "08" stays a string.

Limits (each refused with a plain message, never guessed at): keys inside lists, flow collections (``{a: 1}``),
anchors, aliases, and tags on the target value. ``set_value`` also writes a list of single values, on one line in
flow style (``plugins: [jobs, weather]``), in place of a value or a one-line list; a list written as ``- item`` lines
is refused, since rewriting it would change the file's layout.
"""

from __future__ import annotations

import copy
import itertools
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .fsutil import write_atomic

Scalar = str | int | float | bool | None
Value = Scalar | list[str | int | float | bool]

_PLAIN_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_ -]*$")
_RESERVED = frozenset({"yes", "no", "on", "off", "true", "false", "null", "y", "n", "~"})


class YamlEditError(ValueError):
    """The edit couldn't be made safely. The message names the file and what to do."""


def set_scalar(path: Path, keys: Sequence[str], value: Scalar) -> None:
    """Set ``keys`` (a path such as ``["voice", "port"]``) to ``value`` in the YAML file at ``path``."""
    if value is not None and not isinstance(value, str | int | float | bool):
        raise TypeError(f"set_scalar sets single values; got {type(value).__name__}.")
    set_value(path, keys, value)


def set_value(path: Path, keys: Sequence[str], value: Value) -> None:
    """``set_scalar``, or a list of single values written on one line (see the module)."""
    path = Path(path)
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    updated = set_value_text(text, keys, value, where=str(path))
    if updated != text:
        mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
        write_atomic(path, updated, mode=mode)


def set_scalar_text(text: str, keys: Sequence[str], value: Scalar, *, where: str = "the YAML text") -> str:
    """Return ``text`` with one value changed; see the module docstring for the guarantees."""
    if value is not None and not isinstance(value, str | int | float | bool):
        raise TypeError(f"set_scalar sets single values; got {type(value).__name__}.")
    return set_value_text(text, keys, value, where=where)


def set_value_text(text: str, keys: Sequence[str], value: Value, *, where: str = "the YAML text") -> str:
    """``set_scalar_text``, or a list of single values written on one line (see the module)."""
    if not keys or not all(isinstance(key, str) and key for key in keys):
        raise TypeError("keys must be a non-empty list of non-empty strings.")
    listed = isinstance(value, list)
    if listed and not all(isinstance(item, str | int | float | bool) for item in value):  # type: ignore[union-attr]
        raise TypeError("A list may hold only single values.")
    if not listed and value is not None and not isinstance(value, str | int | float | bool):
        raise TypeError(f"set_value sets single values or lists of them; got {type(value).__name__}.")
    dotted = ".".join(keys)
    before = _load(text, where)
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    step = _step(lines)
    rendered = _render(value)
    start, end, parent_indent = 0, len(lines), -1
    for depth, key in enumerate(keys):
        child_indent = _child_indent(lines, start, end, parent_indent)
        index = _find_key(lines, start, end, key, child_indent) if child_indent is not None else None
        if index is None:
            indent = child_indent if child_indent is not None else parent_indent + step if parent_indent >= 0 else 0
            at = _insert_point(lines, start, end)
            lines[at:at] = _new_lines(keys[depth:], indent, step, rendered)
            break
        stop = _block_end(lines, index + 1, end, child_indent)
        inline = _value_text(lines[index], where, dotted, flow=listed and depth == len(keys) - 1)
        if depth == len(keys) - 1:
            if not inline and _has_children(lines, index + 1, stop):
                if listed:
                    raise YamlEditError(f"'{dotted}' in {where} is written as \"- item\" lines; write it on one line "
                                        f"instead (such as {dotted.split('.')[-1]}: [a, b]), then try again.")
                raise YamlEditError(f"'{dotted}' in {where} holds a section or a list, not a single value.")
            remove_to = stop if inline.startswith(("|", ">")) else index + 1
            lines[index:remove_to] = [_replace_value(lines[index], rendered)]
            break
        if inline:
            raise YamlEditError(f"'{'.'.join(keys[: depth + 1])}' in {where} is a single value, not a section.")
        start, end, parent_indent = index + 1, stop, child_indent
    result = "".join(lines)
    expected = copy.deepcopy(before)
    _assign(expected, keys, value, where)
    if _load(result, where) != expected:
        raise YamlEditError(f"Couldn't change '{dotted}' in {where} safely, so it was left as it was; edit it by hand.")
    return result


def _load(text: str, where: str) -> dict[str, Any]:
    try:
        data = yaml.safe_load(text) if text.strip() else {}
    except yaml.YAMLError as exc:
        raise YamlEditError(f"{where} isn't valid YAML ({exc}); fix it first.") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise YamlEditError(f"{where} must hold settings (a mapping) at the top level.")
    return data


def _assign(data: dict[str, Any], keys: Sequence[str], value: Value, where: str) -> None:
    for key in keys[:-1]:
        if data.get(key) is None:
            data[key] = {}
        if not isinstance(data[key], dict):
            raise YamlEditError(f"'{key}' in {where} is a single value, not a section.")
        data = data[key]
    data[keys[-1]] = value


def _render(value: Value) -> str:
    if isinstance(value, list) and any(isinstance(item, str) and ("\n" in item or "\r" in item) for item in value):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, str) and ("\n" in value or "\r" in value):
        return json.dumps(value, ensure_ascii=False)
    dumped = yaml.safe_dump(value, default_flow_style=True, allow_unicode=True, width=1_000_000)
    dumped = dumped.removesuffix("\n").removesuffix("\n...").strip()
    return dumped if "\n" not in dumped else json.dumps(value, ensure_ascii=False)


def _render_key(key: str) -> str:
    return key if _PLAIN_KEY.match(key) and key.lower() not in _RESERVED else json.dumps(key, ensure_ascii=False)


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_content(line: str) -> bool:
    stripped = line.strip()
    return bool(stripped) and not stripped.startswith("#")


def _is_item(line: str) -> bool:
    stripped = line.lstrip(" ")
    return stripped.startswith("- ") or stripped.rstrip("\r\n") == "-"


def _child_indent(lines: list[str], start: int, end: int, parent_indent: int) -> int | None:
    for line in lines[start:end]:
        if _is_content(line):
            indent = _indent(line)
            return indent if indent > parent_indent else None
    return None


def _find_key(lines: list[str], start: int, end: int, key: str, indent: int) -> int | None:
    for index in range(start, end):
        line = lines[index]
        if _is_content(line) and _indent(line) == indent and not _is_item(line) and _line_key(line) == key:
            return index
    return None


def _block_end(lines: list[str], start: int, end: int, key_indent: int) -> int:
    """The index where the block under a key at ``key_indent`` ends (lists may sit at the key's own indent)."""
    for index in range(start, end):
        line = lines[index]
        if not _is_content(line):
            continue
        indent = _indent(line)
        if indent < key_indent or (indent == key_indent and not _is_item(line)):
            return index
    return end


def _has_children(lines: list[str], start: int, end: int) -> bool:
    return any(_is_content(line) for line in lines[start:end])


def _insert_point(lines: list[str], start: int, end: int) -> int:
    last = start
    for index in range(start, end):
        if _is_content(lines[index]):
            last = index + 1
    return last


def _new_lines(keys: Sequence[str], indent: int, step: int, rendered: str) -> list[str]:
    out = []
    for offset, key in enumerate(keys):
        pad = " " * (indent + offset * step)
        last = offset == len(keys) - 1
        out.append(f"{pad}{_render_key(key)}: {rendered}\n" if last else f"{pad}{_render_key(key)}:\n")
    return out


def _step(lines: list[str]) -> int:
    content = [line for line in lines if _is_content(line)]
    for current, following in itertools.pairwise(content):
        if _indent(following) > _indent(current) and current.rstrip().endswith(":"):
            return _indent(following) - _indent(current)
    return 2


def _split_key(line: str) -> tuple[str, str] | None:
    """Split a ``key: rest`` line into its raw key token and everything after the colon."""
    body = line.lstrip(" ").rstrip("\r\n")
    if body[:1] in ("'", '"'):
        quote = body[0]
        index = 1
        while index < len(body):
            if body[index] == quote:
                if quote == "'" and body[index + 1 : index + 2] == "'":
                    index += 2
                    continue
                break
            index += 2 if quote == '"' and body[index] == "\\" else 1
        token, after = body[: index + 1], body[index + 1 :].lstrip(" ")
        return (token, after[1:]) if after.startswith(":") else None
    match = re.match(r"([^#'\"\s][^#]*?)\s*:(?=\s|$)(.*)$", body)
    return (match.group(1), match.group(2)) if match else None


def _line_key(line: str) -> str | None:
    parts = _split_key(line)
    if parts is None:
        return None
    token = parts[0]
    if token[:1] in ("'", '"'):
        try:
            decoded = yaml.safe_load(token)
        except yaml.YAMLError:
            return None
        return decoded if isinstance(decoded, str) else None
    return token


def _split_comment(rest: str) -> tuple[str, str]:
    """Split what follows the colon into the value and the comment (with its leading spaces)."""
    stripped = rest.lstrip(" ")
    offset = len(rest) - len(stripped)
    quote = stripped[:1] if stripped[:1] in ("'", '"') else ""
    index = 1 if quote else 0
    while index < len(stripped):
        char = stripped[index]
        if quote:
            if char == "\\" and quote == '"':
                index += 2
                continue
            if char == quote:
                if quote == "'" and stripped[index + 1 : index + 2] == "'":
                    index += 2
                    continue
                quote = ""
        elif char == "#" and (index == 0 or stripped[index - 1] in " \t"):
            value = stripped[:index].rstrip(" \t")
            return value, rest[offset + len(value) :]
        index += 1
    return stripped.rstrip(" \t"), ""


def _value_text(line: str, where: str, dotted: str, *, flow: bool = False) -> str:
    """The value written after the key; a one-line flow list is allowed only where a list replaces it."""
    parts = _split_key(line)
    if parts is None:
        raise YamlEditError(f"Couldn't read the line for '{dotted}' in {where}; edit it by hand.")
    value, _comment = _split_comment(parts[1])
    if flow and value.startswith("[") and value.endswith("]"):
        return value
    if value.startswith(("&", "*", "!", "[", "{")):
        raise YamlEditError(f"'{dotted}' in {where} uses YAML features this editor won't change; edit it by hand.")
    return value


def _replace_value(line: str, rendered: str) -> str:
    parts = _split_key(line)
    assert parts is not None
    _value, comment = _split_comment(parts[1])
    prefix = line[: _indent(line)] + parts[0]
    ending = "\r\n" if line.endswith("\r\n") else "\n"
    return f"{prefix}: {rendered}{comment}{ending}"


@dataclass(frozen=True)
class Missing:
    count: int
    lines: list[str]


_KEY_LINE = re.compile(r"^(?P<indent> *)(?P<key>[A-Za-z_][\w-]*):(?:\s|$)")


def missing_settings(template: str, current: str) -> Missing:
    """The settings in ``template`` that ``current`` doesn't mention, as the template's own lines (comments and all),
    each under its section's header, ready to paste.

    ``current`` is read as data, so a setting written in another style, or in another order, counts as present; a
    commented-out one doesn't. Nothing is reported when ``current`` isn't a YAML mapping: loading the settings says
    what's wrong with it more usefully.
    """
    try:
        have = yaml.safe_load(current)
    except yaml.YAMLError:
        return Missing(0, [])
    if not isinstance(have, dict):
        return Missing(0, [])
    lines = template.splitlines()
    entries: list[tuple[tuple[str, ...], list[str]]] = []
    stack: list[tuple[int, str]] = []
    for index, line in enumerate(lines):
        match = _KEY_LINE.match(line)
        if match is None:
            continue
        indent = len(match["indent"])
        while stack and stack[-1][0] >= indent:
            stack.pop()
        path = (*(key for _, key in stack), match["key"])
        block = [line]
        for following in lines[index + 1 :]:
            if (not following.strip() or len(following) - len(following.lstrip(" ")) <= indent
                    or _KEY_LINE.match(following)):
                break
            block.append(following)
        entries.append((path, block))
        stack.append((indent, match["key"]))
    sections = {path[:depth] for path, _ in entries for depth in range(1, len(path))}
    headers = {path: block[0] for path, block in entries if path in sections}
    out: list[str] = []
    shown: set[tuple[str, ...]] = set()
    count = 0
    for path, block in entries:
        if path in sections or _has(have, path):
            continue
        for depth in range(1, len(path)):
            if path[:depth] not in shown:
                out.append(headers[path[:depth]])
                shown.add(path[:depth])
        out.extend(block)
        count += 1
    return Missing(count, out)


def report_missing(path: Path, template: str, out: Callable[[str], None]) -> int:
    """Tell the owner which settings ``path`` doesn't list, with the lines to copy in; returns how many."""
    missing = missing_settings(template, path.read_text(encoding="utf-8"))
    if missing.count:
        one = missing.count == 1
        noun, use = ("setting", "it uses its default") if one else ("settings", "they use their defaults")
        out(f"{path.name} doesn't list {missing.count} {noun}, so {use}. To change one, copy its line into {path}:")
        for line in missing.lines:
            out(f"    {line}")
    return missing.count


def _has(data: Any, path: tuple[str, ...]) -> bool:
    for key in path:
        if not isinstance(data, dict) or key not in data:
            return False
        data = data[key]
    return True
