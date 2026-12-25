"""Local web search (the owner's SearXNG container) and reading pages, for the orchestrator's design work (ported from
the old project's research plug-in).

Verified against SearXNG's search API documentation: ``GET /search?q=…&format=json``, and a format that isn't
enabled in ``settings.yml`` answers 403 Forbidden.

Guarantees:
- Results keep only http and https links, without duplicates, at most ``limit``.
- A page's readable text comes from its ``<article>``, else its ``<main>``, else its ``<body>``, without scripts,
  styles, menus, headers, footers, asides, or forms; it's scrubbed of secrets and capped. Pages are read in
  parallel, at most 2 MB each, with a 15-second timeout; a page that fails is simply left out.
- Everything read is untrusted data for the model.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import quote_plus

from ..util import net
from ..util.redact import scrub

SKIP = frozenset({"script", "style", "noscript", "nav", "header", "footer", "aside", "form", "svg", "template",
                  "iframe", "button", "select"})
BLOCKS = frozenset({"p", "div", "li", "br", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "section", "article", "main",
                    "pre", "blockquote", "dd", "dt"})


class SearchError(RuntimeError):
    """SearXNG couldn't answer; the message says how to fix it."""


@dataclass(frozen=True)
class Result:
    title: str
    url: str
    snippet: str


@dataclass(frozen=True)
class Page:
    title: str
    url: str
    text: str


def search(base_url: str, query: str, *, limit: int = 8, time_range: str = "",
           get: Callable[..., net.HttpResponse] = net.request) -> list[Result]:
    """``time_range`` (day, week, month, year) asks for recent pages only, where the engines support it."""
    url = f"{base_url.rstrip('/')}/search?q={quote_plus(query)}&format=json"
    if time_range:
        url += f"&time_range={quote_plus(time_range)}"
    try:
        response = get("GET", url, timeout=20)
    except net.NetError as exc:
        raise SearchError(f"SearXNG isn't reachable at {base_url} ({exc}). Start it with `docker start qwen-searxng` "
                          "(the installer created it).") from None
    if response.status == 403:
        raise SearchError("SearXNG answered 403: its JSON format is off. Run the installer again to "
                          "rewrite its settings, then `docker restart qwen-searxng`.")
    if response.status != 200:
        raise SearchError(f"SearXNG answered {response.status}.")
    try:
        items = response.json().get("results") or []
    except (ValueError, AttributeError):
        raise SearchError("SearXNG's reply wasn't JSON.") from None
    found: list[Result] = []
    seen: set[str] = set()
    for item in items:
        link = str(item.get("url") or "")
        if not re.match(r"https?://", link) or link in seen:
            continue
        seen.add(link)
        found.append(Result(" ".join(str(item.get("title") or link).split()), link,
                            " ".join(str(item.get("content") or "").split())))
        if len(found) >= limit:
            break
    return found


def readable_text(markup: str) -> tuple[str, str]:
    """The page's title and readable text."""
    parser = _Reader()
    parser.feed(markup)
    parser.close()
    for name in ("article", "main", "body", "all"):
        text = parser.text(name)
        if len(text) >= 200 or name == "all":
            return parser.title.strip(), text
    return parser.title.strip(), ""


def read_pages(results: Sequence[Result], *, chars: int = 6000, workers: int = 3,
               get: Callable[..., net.HttpResponse] = net.request) -> list[Page]:
    def read(result: Result) -> Page | None:
        try:
            response = get("GET", result.url, timeout=15, max_bytes=2 * 1024 * 1024,
                           headers={"Accept": "text/html,application/xhtml+xml"})
        except net.NetError:
            return None
        kind = (response.header("Content-Type") or "").lower()
        if response.status != 200 or ("html" not in kind and "text/plain" not in kind):
            return None
        markup = response.body.decode("utf-8", "replace")
        title, text = readable_text(markup) if "html" in kind else ("", markup)
        text = scrub(text)[:chars]
        return Page(title or result.title, result.url, text) if text.strip() else None

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        return [page for page in pool.map(read, results) if page is not None]


class _Reader(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self._in_title = False
        self._skipping = 0
        self._open: list[str] = []
        self._parts: dict[str, list[str]] = {"article": [], "main": [], "body": [], "all": []}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in SKIP:
            self._skipping += 1
        elif tag == "title":
            self._in_title = True
        if tag in ("article", "main", "body"):
            self._open.append(tag)
        if tag in BLOCKS:
            self._add("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in SKIP and self._skipping:
            self._skipping -= 1
        elif tag == "title":
            self._in_title = False
        if tag in ("article", "main", "body") and tag in self._open:
            self._open.remove(tag)
        if tag in BLOCKS:
            self._add("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        elif not self._skipping:
            self._add(data)

    def _add(self, text: str) -> None:
        self._parts["all"].append(text)
        for name in set(self._open):
            self._parts[name].append(text)

    def text(self, name: str) -> str:
        joined = "".join(self._parts[name])
        lines = (" ".join(line.split()) for line in joined.splitlines())
        return "\n".join(line for line in lines if line)
