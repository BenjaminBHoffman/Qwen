"""Strip secrets from text before any model reads it (NFR-1.3).

Why: emails, web pages, and the owner's own requests can carry one-time codes, card numbers, ID numbers, and links
with session tokens. None of these help a model do its job, and any of them could leak through a provider's logs
or be echoed into a reply. So every piece of untrusted or personal text goes through ``scrub()`` before it is put
into a prompt.

What it removes (each rule has tests):
- one-time codes within seven words (in the same sentence) of words such as "code", "verification", "OTP",
  "passcode", or "PIN": 4 to 8 digits, ``123 456``,
  ``G-123456``, or 6 to 8 capital letters and digits with at least one digit. They become ``[CODE]``;
- card numbers: 13 to 19 digits, optionally grouped with spaces or dashes, that pass the Luhn check. ``[CARD]``;
- SSN-format ID numbers, ``123-45-6789`` or ``123 45 6789``. ``[ID]``;
- in links: the values of secret-looking query parameters (token, key, code, sig, session, password, ...), values
  that are long opaque strings whatever their name, passwords in the user-info part, and long opaque path segments.
  They become ``REDACTED``, and the link stays a working shape;
- API keys with well-known prefixes, standalone opaque tokens of 32 characters or more, and passwords written
  after "password". ``[SECRET]``.

What it keeps: dates, salaries, phone numbers (also with spaces), job IDs (``Job ID 4012345``, ``Req #12345``),
the UUIDs that Lever and Ashby use as public job IDs, and readable URL slugs such as Workday's
``Senior-Data-Engineer_R12345``.

Security assumptions: this is a filter for accidental leaks, tuned to over-redact near trigger words rather than
under-redact. It is not the main privacy control: personal values never go to a model at all (NFR-1.1), and
verification codes are read by code, never by a model (FR-G7).
"""

from __future__ import annotations

import re
from urllib.parse import unquote_plus, urlsplit, urlunsplit

CODE = "[CODE]"
CARD = "[CARD]"
ID_NUMBER = "[ID]"
SECRET = "[SECRET]"
REDACTED = "REDACTED"

_URL = re.compile(r"https?://[^\s<>\"'`\])}]+", re.IGNORECASE)
_TRAILING_PUNCTUATION = ".,;:!?"

_API_KEY = re.compile(
    r"\b(?:sk-(?:proj-|ant-)?[A-Za-z0-9_\-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|xox[abprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_\-]{35})"
)
_PASSWORD = re.compile(
    r"(?i)\b(?:password|passwd|pwd)\b(?P<sep>\s*[:=]\s*|\s+(?:is|was)\s*:?\s*|\s+)(?P<value>[^\s\[]\S*)"
)
_STANDALONE_TOKEN = re.compile(r"(?<![\w\-+=])[A-Za-z0-9_\-+=]{32,}(?![\w\-+=])")
_CARD = re.compile(
    r"(?<![\d-])(?:\d{13,19}|\d{4}([ -])\d{4}\1\d{4}\1\d{4}(?:\1\d{1,3})?|\d{4}([ -])\d{6}\2\d{4,5})(?![\d-])"
)
_SSN = re.compile(r"(?<![\d-])(?:\d{3}-\d{2}-\d{4}|\d{3} \d{2} \d{4})(?![\d-])")
_CODE_CANDIDATE = re.compile(
    r"(?<![\w$#/.:-])(?<!\d )(?:\d{4,8}|\d{3}[ -]\d{3}|[A-Z]-\d{4,8}|(?=[A-Z0-9]*\d)(?=[A-Z0-9]*[A-Z])[A-Z0-9]{6,8})"
    r"(?![\w%/:]|[.-]\d| \d)"
)
_WORD = re.compile(r"[A-Za-z0-9#$]+")
_SENTENCE_END = re.compile(r"[.!?](?:\s|$)|\n")
_WINDOW_WORDS = 7
_TRIGGERS = frozenset({"code", "codes", "otp", "passcode", "pin", "verification", "verify", "2fa", "mfa"})
_PROTECTING_LABELS = frozenset(
    {"id", "no", "number", "req", "requisition", "job", "order", "ref", "reference", "zip", "postal", "ext", "tel",
     "phone", "salary", "year", "room", "suite", "unit"}
)
_SECRET_PARAM_PARTS = frozenset(
    {"token", "key", "code", "sig", "signature", "session", "sess", "sid", "password", "passwd", "pwd", "pass",
     "secret", "auth", "otp", "nonce", "jwt", "credential", "credentials", "hash", "ticket", "apikey"}
)
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_TOKEN_CHARS = re.compile(r"[A-Za-z0-9_\-.=~%+]+")


def scrub(text: str) -> str:
    """Return ``text`` with secrets replaced by placeholders. Idempotent: scrubbing twice changes nothing more."""
    if not text:
        return text
    out: list[str] = []
    last = 0
    for match in _URL.finditer(text):
        out.append(_scrub_prose(text[last : match.start()]))
        url = match.group(0)
        trailing = ""
        while url and url[-1] in _TRAILING_PUNCTUATION:
            trailing = url[-1] + trailing
            url = url[:-1]
        out.append(scrub_url(url) + trailing)
        last = match.end()
    out.append(_scrub_prose(text[last:]))
    return "".join(out)


def scrub_url(url: str) -> str:
    """Redact secret query values, user-info passwords, opaque fragments, and opaque path segments."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return REDACTED
    netloc = parts.netloc
    if "@" in netloc:
        netloc = f"{REDACTED}@{netloc.rsplit('@', 1)[1]}"
    path = "/".join(REDACTED if _is_opaque(seg, 24) else seg for seg in parts.path.split("/"))
    query = _scrub_query(parts.query)
    fragment = parts.fragment
    if "=" in fragment:
        fragment = _scrub_query(fragment)
    elif _is_opaque(fragment, 24):
        fragment = REDACTED
    return urlunsplit((parts.scheme, netloc, path, query, fragment))


def luhn_ok(digits: str) -> bool:
    """The Luhn checksum that every payment card number satisfies."""
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2 == 1:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def _scrub_prose(text: str) -> str:
    if not text:
        return text
    text = _API_KEY.sub(SECRET, text)
    text = _PASSWORD.sub(_password_replacement, text)
    text = _STANDALONE_TOKEN.sub(lambda m: SECRET if _is_opaque(m.group(0), 32) else m.group(0), text)
    text = _CARD.sub(_card_replacement, text)
    text = _SSN.sub(ID_NUMBER, text)
    return _CODE_CANDIDATE.sub(lambda m: CODE if _near_trigger(m.string, m.start(), m.end()) else m.group(0), text)


def _password_replacement(match: re.Match[str]) -> str:
    value = match.group("value")
    core = value.rstrip(_TRAILING_PUNCTUATION) or value
    looks_secret = (
        any(c.isdigit() for c in core)
        or any(not c.isalnum() for c in core)
        or (any(c.isupper() for c in core[1:]) and any(c.islower() for c in core))
    )
    if not looks_secret:
        return match.group(0)
    head = match.group(0)[: match.start("value") - match.start(0)]
    return head + SECRET + value[len(core) :]


def _card_replacement(match: re.Match[str]) -> str:
    digits = re.sub(r"\D", "", match.group(0))
    return CARD if 13 <= len(digits) <= 19 and luhn_ok(digits) else match.group(0)


def _near_trigger(text: str, start: int, end: int) -> bool:
    """A trigger word within seven words on either side, in the same sentence, and no protecting label first."""
    if start > 0 and text[start - 1] in "#$":
        return False
    before_text = _SENTENCE_END.split(text[max(0, start - 90) : start])[-1]
    after_text = _SENTENCE_END.split(text[end : end + 90])[0]
    before = _WORD.findall(before_text)[-_WINDOW_WORDS:]
    if before and before[-1].lower() in _PROTECTING_LABELS:
        return False
    after = _WORD.findall(after_text)[:_WINDOW_WORDS]
    return any(word.lower() in _TRIGGERS for word in (*before, *after))


def _scrub_query(query: str) -> str:
    """Redact secret values while leaving every other parameter exactly as written."""
    if not query:
        return query
    pieces = []
    for piece in query.split("&"):
        key, sep, value = piece.partition("=")
        if not sep:
            pieces.append(REDACTED if _is_opaque(unquote_plus(key), 24) else piece)
        elif value and (_is_secret_param(unquote_plus(key)) or _is_opaque(unquote_plus(value), 24)):
            pieces.append(f"{key}={REDACTED}")
        else:
            pieces.append(piece)
    return "&".join(pieces)


def _is_secret_param(key: str) -> bool:
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key)
    parts = [p for p in re.split(r"[_\-.\[\]]+", spaced.lower()) if p]
    return any(part in _SECRET_PARAM_PARTS for part in parts) or key.lower() in _SECRET_PARAM_PARTS


def _is_opaque(value: str, min_length: int) -> bool:
    """Whether ``value`` looks like a random token rather than a word, slug, number, or UUID."""
    if len(value) < min_length or not _TOKEN_CHARS.fullmatch(value) or _UUID.fullmatch(value):
        return False
    if not any(c.isdigit() for c in value):
        return False
    pieces = [p for p in re.split(r"[-_.~]+", value) if p]
    words = [p for p in pieces if p.isalpha() and len(p) >= 3]
    if len(words) >= 2 and len(words) * 2 >= len(pieces):
        return False
    mixed_case = any(c.isupper() for c in value) and any(c.islower() for c in value)
    longest_lower = max((len(run) for run in re.findall(r"[a-z]+", value)), default=0)
    return mixed_case or longest_lower <= 4
