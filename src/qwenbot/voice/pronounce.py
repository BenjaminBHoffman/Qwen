"""Text as the voice should say it (decision 35 in docs/DESIGN.md).

Found live (December 2026): speech-swift's English Kokoro front-end has no number rules, so "It's 44 degrees" came
out as "It's ex degrees"; it splits contractions its dictionary lacks at the apostrophe ("what's" as "what-s"); and it
guesses at names it doesn't know ("Qwen"). Other Kokoro front-ends had the same gaps and fixed them the same way: put
the text in words the engine reads well before it gets it. Only the spoken copy changes; the app shows the original.

What changes:
- numbers in words, with spaces rather than hyphens (the engine's dictionary has "forty" and "four", not
  "forty-four"): money, percentages, temperatures, times, ordinals, years, scores and ranges, decimals, arithmetic,
  and long digit strings read digit by digit;
- units, symbols, and abbreviations spoken ("mph", "&", "vs."); links become "a link"; emoji are dropped;
- contractions in forms the dictionary has: a same-sounding word where there is one ("it's" as "its", "you'll" as
  "yule"), the full words where not ("I'm" as "I am", "don't" as "do not");
- pronunciations: the owner's (voice.pronounce, "Word=Respelling") and Qwen's own name, "Quen".
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable

# "Quen", not "Kwen": the voice's guesser read "Kwen" as "Ken-wen" (found live, December 2026), while "qu" is how
# English spells /kw/ (queen, quest). `qwenbot voice name` tries spellings in Qwen's voice and keeps the one heard as
# its name.
PRONOUNCE = ("Qwen=Quen",)
NAME_SPELLINGS = ("Quen", "Kwen", "Quenn", "Kwenn", "Kwehn")


def choose_spelling(hear, counts) -> tuple[str | None, list[tuple[str, str, bool]]]:
    """The first of NAME_SPELLINGS that, said in Qwen's voice, recognition hears as its name: ``hear(spelling)`` is what
    the recognizer heard ("" when nothing came back, None when Qwen's core isn't running) and ``counts(text)`` whether
    that's its name. Returns the spelling (or None) and what each one tried was heard as."""
    tried: list[tuple[str, str, bool]] = []
    for spelling in NAME_SPELLINGS:
        heard = hear(spelling)
        if heard is None:
            return None, tried
        named = bool(heard) and bool(counts(heard))
        tried.append((spelling, heard, named))
        if named:
            return spelling, tried
    return None, tried


def with_spelling(pronounce: list[str], spelling: str) -> list[str]:
    """voice.pronounce with Qwen's name said as ``spelling``, every other entry kept."""
    return [*(entry for entry in pronounce if str(entry).partition("=")[0].strip().lower() != "qwen"),
            f"Qwen={spelling}"]
ONES = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve",
        "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen")
TENS = ("", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety")
SCALES = ((10 ** 12, "trillion"), (10 ** 9, "billion"), (10 ** 6, "million"), (1000, "thousand"))
ORDINAL = {"one": "first", "two": "second", "three": "third", "five": "fifth", "eight": "eighth", "nine": "ninth",
           "twelve": "twelfth"}
CURRENCY = {"$": ("dollar", "dollars", "cent", "cents"), "£": ("pound", "pounds", "penny", "pence"),
            "€": ("euro", "euros", "cent", "cents")}
UNITS = {"mph": "miles per hour", "km/h": "kilometers per hour", "kph": "kilometers per hour", "km": "kilometers",
         "mi": "miles", "kg": "kilograms", "lbs": "pounds", "lb": "pounds", "ft": "feet", "cm": "centimeters",
         "mm": "millimeters", "gb": "gigabytes", "mb": "megabytes", "tb": "terabytes", "kb": "kilobytes",
         "ms": "milliseconds", "ghz": "gigahertz", "mhz": "megahertz", "x": "times", "k": "thousand"}
ABBREVIATIONS = {"vs.": "versus", "vs": "versus", "e.g.": "for example", "i.e.": "that is", "etc.": "et cetera",
                 "approx.": "about", "mr.": "mister", "mrs.": "missus", "ms.": "miz", "dr.": "doctor"}
# Contractions the engine's dictionary lacks: a word that sounds the same where there is one, else the full words.
CONTRACTIONS = {
    "it's": "its", "let's": "lets", "you're": "your", "they're": "their", "we're": "weir", "i'm": "I am",
    "i'll": "aisle", "you'll": "yule", "we'll": "wheel", "he'll": "heel", "she'll": "she will",
    "they'll": "they will", "it'll": "it will", "that'll": "that will", "i've": "I have", "you've": "you have",
    "we've": "weave", "they've": "they have", "i'd": "eyed", "you'd": "you would", "he'd": "heed",
    "she'd": "she would", "we'd": "weed", "they'd": "they would", "what's": "what is", "that's": "that is",
    "there's": "theirs", "here's": "hears", "who's": "whose", "where's": "wares", "how's": "how is",
    "he's": "he is", "she's": "she is", "don't": "do not", "doesn't": "does not", "didn't": "did not",
    "isn't": "is not", "aren't": "are not", "wasn't": "was not", "weren't": "were not", "haven't": "have not",
    "hasn't": "has not", "hadn't": "had not", "can't": "cant", "won't": "wont", "wouldn't": "would not",
    "shouldn't": "should not", "couldn't": "could not", "mustn't": "must not", "ain't": "is not",
    "o'clock": "o clock", "y'all": "you all",
}

_NUMBER = r"(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"  # grouped, so a sign before it applies to both
_URL = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F]")
_PHONE = re.compile(r"\(?\b\d{3}\)?[ .-]\d{3}-\d{4}\b")
_MONEY = re.compile(rf"([$£€])\s?({_NUMBER})(?:\s?(million|billion|trillion|thousand|k|m|bn)\b)?", re.IGNORECASE)
_TEMPERATURE = re.compile(rf"(-?{_NUMBER})\s?°(?:\s?([FC])\b)?")
_PERCENT = re.compile(rf"(-?{_NUMBER})\s?%")
_HALF = r"(?:([ap])\.\s?m\.|([ap])\s?m\b)"  # "p.m." or "pm"; a final dot is also the sentence's, so it's put back
_TIME = re.compile(rf"\b(\d{{1,2}}):(\d{{2}})(?:\s?{_HALF})?", re.IGNORECASE)
_HOUR = re.compile(rf"\b(\d{{1,2}})\s?{_HALF}", re.IGNORECASE)
_ORDINAL = re.compile(r"\b(\d+)(st|nd|rd|th)\b", re.IGNORECASE)
_RANGE = re.compile(r"\b(\d+)\s?[-–]\s?(\d+)\b")
_MATH = re.compile(rf"({_NUMBER})\s*([+×*÷=−]|/(?=\s)|\s-\s)\s*(?=-?\d)")
_TWENTY_FOUR_SEVEN = re.compile(r"\b24/7\b")
_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_FRACTION = re.compile(r"(?<![\d/])\b(\d{1,2})/(\d{1,2})\b(?![\d/])")
_JOINED = re.compile(r"(?<=[A-Za-z])(?=\d)|(?<=\d)(?=[A-Za-z])")
_UNIT = re.compile(r"\b(" + "|".join(sorted(map(re.escape, UNITS), key=len, reverse=True)) + r")\b", re.IGNORECASE)
_NUMBER_WORD = re.compile(rf"(?<![\w.])(-)?({_NUMBER})(?![\w])")
_WORD_APOSTROPHE = re.compile(r"\b([A-Za-z]+)'([A-Za-z]+)\b")


class Pronouncer:
    def __init__(self, pronunciations: Callable[[], Iterable[str]] = lambda: ()) -> None:
        self._pronunciations = pronunciations

    def __call__(self, text: str) -> str:
        """``text`` as the voice should say it."""
        said = text.replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
        said = _URL.sub("a link", said)
        said = self._names(said)
        said = _PHONE.sub(lambda m: _digits(re.sub(r"\D", "", m.group(0))), said)
        said = _MONEY.sub(_money, said)
        said = _TEMPERATURE.sub(_temperature, said)
        said = _EMOJI.sub("", said)
        said = _PERCENT.sub(lambda m: f"{_amount(m.group(1))} percent", said)
        said = _TIME.sub(_time, said)
        said = _HOUR.sub(lambda m: f"{_cardinal(int(m.group(1)))} {(m.group(2) or m.group(3)).upper()} M"
                         + _end_dot(m), said)
        said = _ORDINAL.sub(lambda m: _ordinal(int(m.group(1))), said)
        said = _TWENTY_FOUR_SEVEN.sub("twenty four seven", said)
        said = _DATE.sub(_date, said)
        said = _FRACTION.sub(_fraction, said)
        said = _MATH.sub(_operator, said)
        said = _RANGE.sub(lambda m: f"{m.group(1)} to {m.group(2)}", said)
        said = _JOINED.sub(" ", said)
        said = _NUMBER_WORD.sub(_number, said)
        said = _UNIT.sub(_unit, said)
        said = self._words(said)
        return " ".join(said.split())

    def _names(self, text: str) -> str:
        owners = list(self._pronunciations())
        # Any entry of the owner's for a word (a respelling, or exact phonemes) replaces Qwen's own for it. Found by a
        # check: Qwen's ran first and changed "Qwen" before the owner's "Qwen=..." could find it, so it never applied.
        owned = {str(entry).partition("=")[0].strip().lower() for entry in owners
                 if str(entry).partition("=")[2].strip()}
        defaults = [entry for entry in PRONOUNCE if entry.partition("=")[0].strip().lower() not in owned]
        for entry in (*defaults, *owners):
            word, _, respelling = str(entry).partition("=")
            word, respelling = word.strip(), respelling.strip()
            if respelling.startswith("/"):  # exact phonemes: the voice's dictionary has those (voice/lexicon.py)
                continue
            if word and respelling:
                text = re.sub(rf"(?<![A-Za-z]){re.escape(word)}(?![A-Za-z])",
                              lambda m, r=respelling: _cased(m.group(0), r), text, flags=re.IGNORECASE)
        return text

    @staticmethod
    def _words(text: str) -> str:
        for written, spoken in ABBREVIATIONS.items():
            text = re.sub(rf"(?<!\w){re.escape(written)}(?!\w)", lambda m, s=spoken: _cased(m.group(0), s), text,
                          flags=re.IGNORECASE)
        text = text.replace("&", " and ").replace("@", " at ")
        text = re.sub(r"#\s?(?=\d|[a-z]+\b)", "number ", text)

        def contraction(match: re.Match[str]) -> str:
            whole = match.group(0)
            spoken = CONTRACTIONS.get(whole.lower())
            if spoken is not None:
                return _cased(whole, spoken)
            if match.group(2).lower() == "s":  # a possessive, or "is"/"has" after a noun: say it without the mark
                return match.group(1) + "s"
            return match.group(1) + " " + match.group(2)

        return _WORD_APOSTROPHE.sub(contraction, text)


def _cased(original: str, spoken: str) -> str:
    """``spoken`` with the original's first capital (a sentence's first word stays capitalized)."""
    if original[:1].isupper() and spoken[:1].islower():
        return spoken[:1].upper() + spoken[1:]
    return spoken


def _cardinal(n: int) -> str:
    if n < 0:
        return "minus " + _cardinal(-n)
    if n < 20:
        return ONES[n]
    if n < 100:
        return TENS[n // 10] + (f" {ONES[n % 10]}" if n % 10 else "")
    if n < 1000:
        return f"{ONES[n // 100]} hundred" + (f" {_cardinal(n % 100)}" if n % 100 else "")
    for value, word in SCALES:
        if n >= value:
            return f"{_cardinal(n // value)} {word}" + (f" {_cardinal(n % value)}" if n % value else "")
    return str(n)


def _ordinal(n: int) -> str:
    words = _cardinal(n).split()
    last = words[-1]
    if last in ORDINAL:
        words[-1] = ORDINAL[last]
    elif last.endswith("y"):
        words[-1] = last[:-1] + "ieth"
    else:
        words[-1] = last + "th"
    return " ".join(words)


def _year(n: int) -> str:
    if 2000 <= n <= 2009:
        return "two thousand" + (f" {ONES[n - 2000]}" if n > 2000 else "")
    high, low = divmod(n, 100)
    if low == 0:
        return f"{_cardinal(high)} hundred"
    return f"{_cardinal(high)} {'oh ' + ONES[low] if low < 10 else _cardinal(low)}"


def _digits(digits: str) -> str:
    return " ".join(ONES[int(digit)] for digit in digits)


def _amount(written: str) -> str:
    """A number as words: decimals as "point" and digits; a sign as "minus"; thousands separators ignored."""
    negative = written.startswith("-")
    whole, _, fraction = written.lstrip("-").replace(",", "").partition(".")
    words = _cardinal(int(whole or "0"))
    if fraction:
        words += " point " + _digits(fraction)
    return ("minus " if negative else "") + words


def _number(match: re.Match[str]) -> str:
    sign, written = match.group(1) or "", match.group(2)
    plain = written.replace(",", "")
    if "." not in plain and "," not in written and len(plain) >= 7:
        return ("minus " if sign else "") + _digits(plain)  # an ID or a code: digit by digit
    if not sign and "," not in written and "." not in plain and len(plain) == 4 and (
            1100 <= int(plain) <= 1999 or 2000 <= int(plain) <= 2099):
        return _year(int(plain))
    return _amount(sign + written)


def _money(match: re.Match[str]) -> str:
    one, many, cent, cents = CURRENCY[match.group(1)]
    amount, scale = match.group(2).replace(",", ""), (match.group(3) or "").lower()
    if scale:
        scale = {"k": "thousand", "m": "million", "bn": "billion"}.get(scale, scale)
        return f"{_amount(amount)} {scale} {many}"
    whole, _, fraction = amount.partition(".")
    units, part = int(whole or "0"), int((fraction + "0")[:2]) if fraction else 0
    said = [] if units == 0 and part else [f"{_cardinal(units)} {one if units == 1 else many}"]
    if part:
        said.append(f"{_cardinal(part)} {cent if part == 1 else cents}")
    return " and ".join(said)


def _temperature(match: re.Match[str]) -> str:
    scale = {"F": " Fahrenheit", "C": " Celsius"}.get((match.group(2) or "").upper(), "")
    value = match.group(1)
    return f"{_amount(value)} {'degree' if value in ('1', '-1') else 'degrees'}{scale}"


def _time(match: re.Match[str]) -> str:
    hour, minute, half = int(match.group(1)), int(match.group(2)), match.group(3) or match.group(4)
    if hour > 23 or minute > 59:
        return match.group(0)
    said = _cardinal(hour) + (" o clock" if minute == 0 and not half else "" if minute == 0 else
                              f" oh {ONES[minute]}" if minute < 10 else f" {_cardinal(minute)}")
    return said + (f" {half.upper()} M" if half else "") + _end_dot(match)


MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December")


def _date(match: re.Match[str]) -> str:
    year, month, day = (int(part) for part in match.groups())
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return match.group(0)
    return f"{MONTHS[month - 1]} {_ordinal(day)}, {_year(year) if 1100 <= year <= 2099 else _cardinal(year)}"


def _fraction(match: re.Match[str]) -> str:
    top, bottom = int(match.group(1)), int(match.group(2))
    named = {(1, 2): "one half", (1, 4): "one quarter", (3, 4): "three quarters", (1, 3): "one third",
             (2, 3): "two thirds"}
    if (top, bottom) in named:
        return named[(top, bottom)]
    return f"{_cardinal(top)} over {_cardinal(bottom)}" if bottom else match.group(0)


def _end_dot(match: re.Match[str]) -> str:
    """The full stop of "p.m." back, when it also ended the sentence (at the end, or before a capital)."""
    if not match.group(0).endswith("."):
        return ""
    rest = match.string[match.end():]
    return "." if not rest.strip() or re.match(r"\s+[A-Z]", rest) else ""


def _operator(match: re.Match[str]) -> str:
    sign = match.group(2).strip()
    word = {"+": "plus", "×": "times", "*": "times", "÷": "divided by", "/": "divided by", "=": "equals",
            "−": "minus", "-": "minus"}[sign]
    return f"{match.group(1)} {word} "


def _unit(match: re.Match[str]) -> str:
    """A unit after a number ("8 mph"), spoken; the same letters elsewhere are left alone."""
    start = match.start()
    before = match.string[:start].rstrip()
    if not before or not before.split()[-1].isalpha() or before.split()[-1] not in _SPOKEN_NUMBERS:
        return match.group(0)
    return UNITS[match.group(1).lower()]


_SPOKEN_NUMBERS = frozenset((*ONES, *TENS[2:], "hundred", "thousand", "million", "billion", "trillion", "first",
                             "second", "third", "half"))
