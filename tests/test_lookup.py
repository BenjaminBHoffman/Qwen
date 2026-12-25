"""Looking things up: the web, pages (with Obscura for JavaScript-drawn ones), weather, scores, and nothing private."""

from __future__ import annotations

import json
import unittest

from fakes import FakeClient, FakeServer, TempHome, call

from qwenbot.agents import lookup as lookup_module
from qwenbot.agents.coder import Coder
from qwenbot.agents.lookup import Lookup, public
from qwenbot.agents.research import Result
from qwenbot.models import catalog
from qwenbot.noca.cli import Noca
from qwenbot.server.core import Core
from qwenbot.util.procs import Done
from qwenbot.voice.phrases import LOOKING

HTML = "<html><head><title>Eagles news</title></head><body><article>" + "<p>The Eagles won again today.</p>" * 30 + \
       "</article></body></html>"
SHELL = "<html><head><title>Scoreboard</title></head><body><div id='app'></div><script>load()</script></body></html>"
PLACES = {"results": [
    {"name": "Kennett Square", "admin1": "Pennsylvania", "country": "United States", "country_code": "US",
     "latitude": 39.8468, "longitude": -75.7116}]}
FORECAST = {"current": {"time": "2026-12-24T18:00", "temperature_2m": 38.1, "apparent_temperature": 33.0,
                        "relative_humidity_2m": 81, "weather_code": 3, "wind_speed_10m": 7.2},
            "daily": {"time": ["2026-12-24", "2026-12-25", "2026-12-26"], "weather_code": [3, 71, 0],
                      "temperature_2m_max": [42.0, 36.5, 40.1], "temperature_2m_min": [30.2, 27.0, 25.9],
                      "precipitation_probability_max": [20, 65, 5]}}


def scoreboard(*games):
    events = []
    for away, away_score, home, home_score, state, detail in games:
        events.append({"status": {"type": {"state": state, "shortDetail": detail}}, "competitions": [{"competitors": [
            {"homeAway": "away", "score": away_score, "team": {"displayName": away, "shortDisplayName": away.split()[-1]}},
            {"homeAway": "home", "score": home_score, "team": {"displayName": home, "shortDisplayName": home.split()[-1]}},
        ]}]})
    return {"events": events}


class Web:
    """The internet, as a dictionary from URL prefixes to (status, content type, body)."""

    def __init__(self, pages):
        self.pages, self.asked = pages, []

    def __call__(self, url, *, timeout):
        self.asked.append(url)
        for prefix, (status, kind, body) in self.pages.items():
            if url.startswith(prefix):
                return status, kind, body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body)).encode()
        return 404, "", b""


def make(pages, **kwargs):
    return Lookup("http://127.0.0.1:47630", get=Web(pages), is_public=lambda url: url.startswith("https://"), **kwargs)


class PublicAddressTests(unittest.TestCase):
    def test_only_the_public_internet_is_read(self):
        for private in ("http://127.0.0.1:47600/api/summary", "http://localhost/", "http://192.168.68.20/",
                        "http://100.101.2.3/", "http://169.254.1.1/", "file:///etc/passwd", "ftp://8.8.8.8/"):
            self.assertFalse(public(private), private)
        self.assertTrue(public("https://8.8.8.8/"))

    def test_a_redirect_to_this_mac_is_refused(self):
        handler = lookup_module._PublicRedirects()
        with self.assertRaises(lookup_module.urllib.error.URLError):
            handler.redirect_request(None, None, 302, "Found", {}, "http://127.0.0.1:47600/api/summary")

    def test_reading_a_private_page_is_refused_before_anything_is_fetched(self):
        web = Web({})
        found = Lookup("x", get=web).read("http://127.0.0.1:47600/api/summary")
        self.assertIn("only public web pages", found)
        self.assertEqual(web.asked, [])


class PageTests(unittest.TestCase):
    def test_a_normal_page_is_read_plainly(self):
        runs = []
        found = make({"https://news.example": (200, "text/html", HTML)},
                     runner=lambda *a, **k: runs.append(a) or Done(0, "", ""), obscura="/bin/obscura").read(
            "https://news.example/eagles")
        self.assertIn("The Eagles won again today.", found)
        self.assertEqual(runs, [])

    def test_a_page_drawn_by_javascript_is_rendered_with_obscura(self):
        runs = []

        def obscura(args, **kwargs):
            runs.append(args)
            return Done(0, "# Scoreboard\nEagles 21, Texans 17, 4th quarter", "")

        found = make({"https://scores.example": (200, "text/html", SHELL)}, runner=obscura,
                     obscura="/Users/b/.local/bin/obscura").read("https://scores.example/nfl")
        self.assertIn("Eagles 21, Texans 17", found)
        self.assertEqual(runs[0][:3], ["/Users/b/.local/bin/obscura", "fetch", "https://scores.example/nfl"])
        self.assertIn("markdown", runs[0])
        self.assertNotIn("--stealth", runs[0])

    def test_search_gives_results_then_the_top_pages(self):
        asked = []

        def search(base, query, limit, time_range=""):
            asked.append(time_range)
            return [] if time_range else [Result("Eagles beat Texans", "https://news.example/a", "A late touchdown."),
                                          Result("Box score", "https://other.example/b", "Stats.")]

        found = make({"https://news.example": (200, "text/html", HTML)}, search=search).search("eagles texans score")
        self.assertEqual(asked, ["day", ""])  # a live question: the last day's pages first, then any
        self.assertIn("- Eagles beat Texans (https://news.example/a): A late touchdown.", found)
        self.assertIn("## Eagles beat Texans (https://news.example/a)", found)


class WeatherAndScoresTests(unittest.TestCase):
    def test_the_weather_for_a_town_and_state_in_fahrenheit(self):
        web = Web({"https://geocoding-api.open-meteo.com": (200, "application/json", PLACES),
                   "https://api.open-meteo.com": (200, "application/json", FORECAST)})
        found = Lookup("x", get=web).weather("Kennett Square, PA")
        self.assertIn("Kennett Square, Pennsylvania, United States", found)
        self.assertIn("38.1°F (feels like 33.0°F), overcast, wind 7.2 mph", found)
        self.assertIn("Tomorrow: light snow, high 36.5°F, low 27.0°F, 65% chance", found)
        self.assertIn("temperature_unit=fahrenheit", web.asked[-1])

    def test_a_live_game_by_team_found_on_the_right_scoreboard(self):
        web = Web({"https://site.api.espn.com/apis/site/v2/sports/football/nfl": (200, "application/json", scoreboard(
            ("Dallas Cowboys", "10", "New York Giants", "3", "post", "Final"),
            ("Houston Texans", "17", "Philadelphia Eagles", "21", "in", "Q4 - 3:12")))})
        found = Lookup("x", get=web).scores("Eagles Texans")
        self.assertTrue(found.startswith("Houston Texans 17, Philadelphia Eagles 21: Q4 - 3:12 (live)"))
        self.assertNotIn("Cowboys", found)
        self.assertEqual(len(web.asked), 1)  # the NFL first, and that was enough

    def test_a_league_alone_lists_its_games(self):
        web = Web({"https://site.api.espn.com/apis/site/v2/sports/basketball/nba": (200, "application/json", scoreboard(
            ("Boston Celtics", "0", "Miami Heat", "0", "pre", "12/25 - 12:00 PM EST")))})
        found = Lookup("x", get=web).scores(league="NBA")
        self.assertIn("Boston Celtics at Miami Heat: 12/25 - 12:00 PM EST", found)


class LookingUpInConversationTests(TempHome):
    def test_the_brain_says_it_is_looking_then_answers_from_what_it_found(self):
        core = Core(self.home, client=FakeClient({"brain": [call("weather", place="Kennett Square, PA"),
                                                            "It's 38 and overcast."]}),
                    servers={r: FakeServer(r) for r in catalog.ROLES},
                    noca=Noca("noca", runner=lambda *a, **k: Done(1, "", "")), transcriber=None, speaker=None)
        core.scheduler.release(core.scheduler.acquire("brain"))
        core.lookup = core.brain.lookup = type("L", (), {"weather": lambda self, place: f"{place}: 38°F, overcast"})()
        said = [e["text"] for e in core.brain.converse_stream("what's the weather") if e["type"] == "say"]
        self.assertEqual(said[1:], ["It's 38 and overcast."])
        self.assertIn(said[0], [line.format(n="", c="") for line in LOOKING])  # a varied "one sec" first
        tool = [m["content"] for m in core.brain._history[-1] if m["role"] == "tool"]
        self.assertEqual(tool, ["Kennett Square, PA: 38°F, overcast"])

    def test_the_coder_can_look_up_documentation(self):
        found = []
        lookup = type("L", (), {"search": lambda self, q: found.append(q) or "- Docs (https://docs.example): use -k"})()
        coder = Coder(None, lambda *a: None, lookup=lookup)
        answer = coder._execute(None, type("C", (), {"error": None, "name": "search_web",
                                                     "arguments": {"query": "pytest select tests"}})())
        self.assertEqual((found, answer), (["pytest select tests"], "- Docs (https://docs.example): use -k"))


if __name__ == "__main__":
    unittest.main()
