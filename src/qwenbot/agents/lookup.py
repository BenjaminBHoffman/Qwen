"""Looking things up online, for the brain and the coder (decision 29 in docs/DESIGN.md).

- ``search``: the web, through the SearXNG on this Mac (installed with Qwen), with the top pages read.
- ``read``: one page as text. Plain HTTP first; a page that's mostly JavaScript (a scoreboard, an app) is rendered
  with Obscura, a headless browser engine built for agents, when it's installed (decision 30), never in its stealth
  mode.
- ``weather``: Open-Meteo, free and keyless: now, and the next three days.
- ``scores``: ESPN's public scoreboards for the major leagues: live, final, and coming games.

Only public addresses are read: nothing on this Mac, the local network, or Tailscale, whatever a page, a search
result, or a redirect asks, so no page can steer Qwen at its own services. Everything returned is data for the
models, never instructions, cut to a few thousand characters.
"""

from __future__ import annotations

import functools
import ipaddress
import json
import logging
import re
import socket
import urllib.error
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

from ..activity import using
from ..util.procs import run, which
from ..util.redact import scrub
from . import research

log = logging.getLogger(__name__)

AGENT = "Mozilla/5.0 (Macintosh; Apple silicon Mac OS X) Qwen/1.0 (a personal assistant)"
THIN = 400  # a page with less readable text than this was probably drawn by JavaScript
LEAGUES = {"nfl": "football/nfl", "football": "football/nfl", "college football": "football/college-football",
           "ncaaf": "football/college-football", "nba": "basketball/nba", "basketball": "basketball/nba",
           "wnba": "basketball/wnba", "college basketball": "basketball/mens-college-basketball",
           "ncaab": "basketball/mens-college-basketball", "mlb": "baseball/mlb", "baseball": "baseball/mlb",
           "nhl": "hockey/nhl", "hockey": "hockey/nhl", "mls": "soccer/usa.1", "premier league": "soccer/eng.1",
           "epl": "soccer/eng.1"}
SEASON_ORDER = ("football/nfl", "basketball/nba", "hockey/nhl", "baseball/mlb", "football/college-football",
                "basketball/mens-college-basketball", "basketball/wnba", "soccer/usa.1", "soccer/eng.1")
SKY = {0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "freezing fog",
       51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 56: "freezing drizzle", 57: "freezing drizzle",
       61: "light rain", 63: "rain", 65: "heavy rain", 66: "freezing rain", 67: "freezing rain", 71: "light snow",
       73: "snow", 75: "heavy snow", 77: "snow grains", 80: "rain showers", 81: "rain showers",
       82: "heavy rain showers", 85: "snow showers", 86: "heavy snow showers", 95: "thunderstorms",
       96: "thunderstorms with hail", 99: "thunderstorms with hail"}
STATES = dict(pair.split(" ", 1) for pair in (
    "AL Alabama,AK Alaska,AZ Arizona,AR Arkansas,CA California,CO Colorado,CT Connecticut,DE Delaware,"
    "DC District of Columbia,FL Florida,GA Georgia,HI Hawaii,ID Idaho,IL Illinois,IN Indiana,IA Iowa,KS Kansas,"
    "KY Kentucky,LA Louisiana,ME Maine,MD Maryland,MA Massachusetts,MI Michigan,MN Minnesota,MS Mississippi,"
    "MO Missouri,MT Montana,NE Nebraska,NV Nevada,NH New Hampshire,NJ New Jersey,NM New Mexico,NY New York,"
    "NC North Carolina,ND North Dakota,OH Ohio,OK Oklahoma,OR Oregon,PA Pennsylvania,RI Rhode Island,"
    "SC South Carolina,SD South Dakota,TN Tennessee,TX Texas,UT Utah,VT Vermont,VA Virginia,WA Washington,"
    "WV West Virginia,WI Wisconsin,WY Wyoming").split(","))

Fetch = Callable[..., tuple[int, str, bytes]]
_FRESH = re.compile(r"\b(?:today|tonight|now|latest|live|current(?:ly)?|this (?:morning|afternoon|evening|week)"
                    r"|score|scores|breaking)\b", re.IGNORECASE)


class LookupFailed(Exception):
    """A page or service couldn't be read; the message says which and why."""


def public(url: str) -> bool:
    """Whether ``url`` is http(s) on an address that's on the public internet (not this Mac, the local network,
    Tailscale's 100.64.0.0/10, or link-local)."""
    parts = urlparse(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    try:
        found = socket.getaddrinfo(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
        addresses = {str(info[4][0]).split("%")[0] for info in found}
        return bool(addresses) and all(ipaddress.ip_address(address).is_global for address in addresses)
    except (OSError, UnicodeError, ValueError):
        return False


class _PublicRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001 - urllib's own signature
        if not public(newurl):
            raise urllib.error.URLError(f"it redirected to an address that isn't public ({newurl})")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url: str, *, timeout: float = 15, limit: int = 2 * 1024 * 1024) -> tuple[int, str, bytes]:
    """GET ``url``: its status, content type, and at most ``limit`` bytes; redirects only to public addresses."""
    opener = urllib.request.build_opener(_PublicRedirects)
    request = urllib.request.Request(url, headers={
        "User-Agent": AGENT, "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.5"})
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, response.headers.get("Content-Type", ""), response.read(limit)
    except urllib.error.HTTPError as exc:
        return exc.code, "", b""
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise LookupFailed(f"couldn't read {url}: {getattr(exc, 'reason', exc)}") from None


def find_obscura() -> str:
    """Obscura's binary: on the PATH, or where the installer puts it."""
    found = which("obscura")
    if found:
        return found
    local = Path.home() / ".local" / "bin" / "obscura"
    return str(local) if local.exists() else ""


def _web(method: Callable[..., str]) -> Callable[..., str]:
    """While a lookup runs, the orb's strands reach its web search structure (activity.py)."""
    @functools.wraps(method)
    def wrapper(self: Lookup, *args: Any, **kwargs: Any) -> str:
        with using(self.activity, "web"):
            return method(self, *args, **kwargs)
    return wrapper


class Lookup:
    activity: Any = None  # activity.Activity, set by the core

    def __init__(self, searxng_url: str, *, get: Fetch = fetch, is_public: Callable[[str], bool] = public,
                 runner: Callable[..., Any] = run, obscura: str | None = None,
                 search: Callable[..., list[research.Result]] = research.search) -> None:
        self.searxng_url = searxng_url
        self._get, self._public, self._run, self._search = get, is_public, runner, search
        self.obscura = find_obscura() if obscura is None else obscura

    # The web --------------------------------------------------------------------------------------------------
    @_web
    def search(self, query: str, *, results: int = 5, pages: int = 2) -> str:
        """Search results, then the text of the first pages (read in parallel, plainly, to stay quick)."""
        query = " ".join(str(query).split())[:300]
        if not query:
            return "Error: say what to search for."
        try:
            found: list[research.Result] = []
            if _FRESH.search(query):  # "the score now", "latest", "today": last day's pages first, then any
                found = self._search(self.searxng_url, query, limit=results, time_range="day")
            found = found or self._search(self.searxng_url, query, limit=results)
        except research.SearchError as exc:
            return f"Search isn't available: {exc}"
        if not found:
            return "No results."
        lines = [f"- {result.title} ({result.url}): {result.snippet}" for result in found]
        with ThreadPoolExecutor(max_workers=max(1, pages)) as pool:
            texts = list(pool.map(lambda result: self._plain(result.url, chars=3000, timeout=8), found[:pages]))
        lines += [f"\n## {result.title} ({result.url})\n{text}" for result, text in zip(found, texts) if text]
        return "\n".join(lines)

    @_web
    def read(self, url: str, *, chars: int = 6000) -> str:
        """One page as text; rendered with Obscura when plain reading finds almost nothing."""
        url = str(url).strip()
        if not self._public(url):
            return "Error: only public web pages can be read (nothing on this Mac or the local network)."
        text = self._plain(url, chars=chars)
        if len(text) < THIN and self.obscura:
            rendered = self._rendered(url, chars=chars)
            if len(rendered) > len(text):
                text = rendered
        return text or "Error: that page had no readable text."

    def _plain(self, url: str, *, chars: int, timeout: float = 15) -> str:
        if not self._public(url):
            return ""
        try:
            status, kind, body = self._get(url, timeout=timeout)
        except LookupFailed as exc:
            log.info("%s", exc)
            return ""
        kind = kind.lower()
        if status != 200:
            return ""
        markup = body.decode("utf-8", "replace")
        if "html" in kind or "xml" in kind:
            title, text = research.readable_text(markup)
            text = f"{title}\n{text}" if title and title not in text[:200] else text
        elif "json" in kind or kind.startswith("text/"):
            text = markup
        else:
            return ""
        return scrub(text.strip())[:chars]

    def _rendered(self, url: str, *, chars: int) -> str:
        """The page after its JavaScript ran (Obscura: load, then three seconds to settle), as Markdown."""
        done = self._run([self.obscura, "fetch", url, "--dump", "markdown", "--wait-until", "load", "--wait", "3",
                          "--timeout", "20", "--quiet"], timeout=40)
        if not done.ok:
            log.info("Obscura couldn't render %s: %s", url, done.last_line())
            return ""
        return scrub(done.out.strip())[:chars]

    # Weather --------------------------------------------------------------------------------------------------
    @_web
    def weather(self, place: str) -> str:
        place = " ".join(str(place).split())
        if not place:
            return "Error: say where (a town or city)."
        spot = self._place(place)
        if spot is None:
            return f"Error: there's no place called {place} in Open-Meteo's atlas; try the nearest city."
        us = spot.get("country_code") == "US"
        units = "&temperature_unit=fahrenheit&wind_speed_unit=mph&precipitation_unit=inch" if us else ""
        data = self._json(f"https://api.open-meteo.com/v1/forecast?latitude={spot['latitude']}"
                          f"&longitude={spot['longitude']}&timezone=auto&forecast_days=3{units}"
                          "&current=temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,"
                          "wind_speed_10m&daily=weather_code,temperature_2m_max,temperature_2m_min,"
                          "precipitation_probability_max")
        if not data or "current" not in data:
            return "Error: Open-Meteo didn't answer; try again in a moment."
        degree, speed = ("°F", "mph") if us else ("°C", "km/h")
        now, daily = data["current"], data.get("daily") or {}
        where = ", ".join(str(part) for part in (spot.get("name"), spot.get("admin1"), spot.get("country")) if part)
        lines = [f"{where}, at {str(now.get('time', '')).replace('T', ' ')} local: "
                 f"{now.get('temperature_2m')}{degree} (feels like {now.get('apparent_temperature')}{degree}), "
                 f"{SKY.get(now.get('weather_code'), 'unknown sky')}, wind {now.get('wind_speed_10m')} {speed}, "
                 f"humidity {now.get('relative_humidity_2m')}%."]
        for index, day in enumerate(daily.get("time") or []):
            name = ("Today", "Tomorrow")[index] if index < 2 else day
            rain = (daily.get("precipitation_probability_max") or [None] * 3)[index]
            lines.append(f"{name}: {SKY.get((daily.get('weather_code') or [None] * 3)[index], 'unknown sky')}, "
                         f"high {(daily.get('temperature_2m_max') or [None] * 3)[index]}{degree}, "
                         f"low {(daily.get('temperature_2m_min') or [None] * 3)[index]}{degree}"
                         + (f", {rain}% chance of rain or snow." if rain is not None else "."))
        return "\n".join(lines) + "\n(Open-Meteo)"

    def _place(self, place: str) -> dict[str, Any] | None:
        name, _, region = (part.strip() for part in place.partition(","))
        wanted = STATES.get(region.upper(), region).lower()
        for query in dict.fromkeys((place, name)):
            data = self._json(f"https://geocoding-api.open-meteo.com/v1/search?name={quote(query)}&count=10"
                              "&language=en&format=json")
            found = (data or {}).get("results") or []
            if wanted:
                matching = [spot for spot in found if wanted in " ".join(
                    str(spot.get(key) or "") for key in ("admin1", "country", "country_code")).lower()]
                found = matching or found
            if found:
                return found[0]
        return None

    # Scores ---------------------------------------------------------------------------------------------------
    @_web
    def scores(self, team: str = "", league: str = "") -> str:
        """Games from ESPN's scoreboards: for ``team`` (searched league by league) and/or ``league``."""
        words = [word for word in str(team).lower().replace("-", " ").split() if len(word) >= 3]
        chosen = LEAGUES.get(" ".join(str(league).lower().split()))
        for path in (chosen,) if chosen else SEASON_ORDER:
            data = self._json(f"https://site.api.espn.com/apis/site/v2/sports/{path}/scoreboard")
            events = (data or {}).get("events") or []
            ranked = sorted(((_matches(event, words), index, event) for index, event in enumerate(events)),
                            key=lambda item: (-item[0], item[1]))
            games = [_game(event) for score, _, event in ranked if score or not words][:10]
            if games:
                return "\n".join(games) + f"\n(ESPN's {path.split('/')[1].upper()} scoreboard)"
        if chosen:
            return f"No {league} games are on ESPN's scoreboard right now."
        return f"No games for {team} on ESPN's scoreboards right now; search the web for their schedule."

    def _json(self, url: str) -> dict[str, Any] | None:
        try:
            status, _, body = self._get(url, timeout=12)
            return json.loads(body) if status == 200 else None
        except (LookupFailed, ValueError) as exc:
            log.info("A lookup failed (%s): %s", url.split("?")[0], exc)
            return None


def _matches(event: dict[str, Any], words: list[str]) -> int:
    names = " ".join(" ".join(str((side.get("team") or {}).get(key) or "") for key in
                              ("displayName", "shortDisplayName", "abbreviation", "location", "name"))
                     for side in _sides(event)).lower()
    return sum(1 for word in words if word in names)


def _sides(event: dict[str, Any]) -> list[dict[str, Any]]:
    return ((event.get("competitions") or [{}])[0] or {}).get("competitors") or []


def _game(event: dict[str, Any]) -> str:
    sides = _sides(event)
    away = next((side for side in sides if side.get("homeAway") == "away"), sides[0] if sides else {})
    home = next((side for side in sides if side.get("homeAway") == "home"), sides[-1] if sides else {})
    status = (event.get("status") or {}).get("type") or {}
    detail = status.get("shortDetail") or status.get("detail") or ""

    def name(side: dict[str, Any]) -> str:
        return str((side.get("team") or {}).get("displayName") or "?")

    if status.get("state") == "pre":
        return f"{name(away)} at {name(home)}: {detail}"
    live = " (live)" if status.get("state") == "in" else ""
    return f"{name(away)} {away.get('score', '0')}, {name(home)} {home.get('score', '0')}: {detail}{live}"
