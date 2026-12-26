"""Teaching the voice exact pronunciations (decision 37 in docs/DESIGN.md).

speech-swift's English Kokoro looks a word up in its pronunciation dictionary first, and only for a word it doesn't
know asks a neural guesser, which reads spelling the English way: so "Qwen" came out "Q-wen", and the respelling
"Kwen" was a guess too. Its Swift API can add dictionary entries; its server can't. The server loads the dictionary
from its model cache when it starts, so Qwen adds its entries to that file: Qwen's own name, its respelling, and the
owner's ``voice.pronounce`` entries written as "Word=/phonemes/".

Found live (December 2026): on the owner's Mac the dictionaries were there but held no entry for "qwen" after Qwen had
started, so the edit didn't stay (speech-swift may restore a file it downloaded, or the write failed). Qwen's spoken
spelling ("Quen", voice/pronounce.py) doesn't depend on it, and ``qwenbot voice name`` proves a spelling in Qwen's own
voice; the dictionary is a bonus when it takes.

Guarantees: only files in speech-swift's cache that are English pronunciation dictionaries (a JSON object from
lowercase words, with "hello" and "world" in it) are touched; only the given entries are added or updated, in the
file's own shape (phonemes, or phonemes by part of speech); every write is atomic. A model downloaded again simply
gets the entries again at the next start.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from pathlib import Path

from ..util.fsutil import write_atomic

log = logging.getLogger(__name__)

CACHE = Path.home() / "Library" / "Caches" / "qwen3-speech"
NAME = {"qwen": "kwˈɛn", "kwen": "kwˈɛn", "quen": "kwˈɛn"}  # one syllable, rhyming with "when"
OTHER_LANGUAGES = ("_de", "-de", "german", "_fr", "_es", "_it", "_ja", "_zh", "_pt", "_hi", "dict_de")


def entries(pronounce: Iterable[str]) -> dict[str, str]:
    """Qwen's name, plus the owner's "Word=/phonemes/" entries (respellings, "Word=Respelling", aren't phonemes)."""
    found = dict(NAME)
    for entry in pronounce:
        word, _, said = str(entry).partition("=")
        word, said = word.strip().lower(), said.strip()
        if word and " " not in word and len(said) > 2 and said.startswith("/") and said.endswith("/"):
            found[word] = said[1:-1].strip()
    return found


def dictionaries(cache: Path = CACHE) -> list[Path]:
    """speech-swift's English pronunciation dictionaries in its cache."""
    if not cache.is_dir():
        return []
    found = []
    for path in sorted(cache.rglob("*.json")):
        name = path.name.lower()
        if any(mark in name for mark in OTHER_LANGUAGES) or not any(
                mark in name for mark in ("dict", "gold", "silver", "lexicon")):
            continue
        try:
            if path.stat().st_size < 50_000:
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        if isinstance(data, dict) and "hello" in data and "world" in data:
            found.append(path)
    return found


def teach(wanted: dict[str, str], cache: Path = CACHE) -> list[Path]:
    """Add ``wanted`` (word to phonemes) to each English dictionary; the files that changed."""
    changed = []
    for path in dictionaries(cache):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        sample = data.get("hello")
        dirty = False
        for word, phonemes in wanted.items():
            value: object = {"DEFAULT": phonemes} if isinstance(sample, dict) else phonemes
            if data.get(word) != value:
                data[word] = value
                dirty = True
        if dirty:
            write_atomic(path, json.dumps(data, ensure_ascii=False, separators=(",", ":")))
            changed.append(path)
            log.info("Taught the voice %d pronunciation(s) in %s.", len(wanted), path.name)
    return changed
