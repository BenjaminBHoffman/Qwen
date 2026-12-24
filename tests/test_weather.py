"""The weather (Q-CONV8) and the Mac's location (Q-LOC1, Q-LOC2): phase Q6a."""

from __future__ import annotations

import json
import math
import stat
from typing import Any
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from assistant.cli import main
from assistant.core import net
from assistant.core.location import (
    LocationError,
    Place,
    current_location,
    find_place,
    rounded,
    save_fix,
    save_location,
)
from assistant.core.plugin import ActionLog, PluginContext
from assistant.core.settings import Home, load_settings
from assistant.plugins.weather.plugin import NO_PLACE, WeatherPlugin
from tests.helpers import TempDirTestCase, make_home

PLACED = "plugins: [weather]\nlocation:\n  place: Springfield\n  latitude: 39.78173\n  longitude: -89.65015\n"
FORECAST = {
    "current": {"time": "2026-12-22T10:00", "temperature_2m": 41.2, "apparent_temperature": 35.6, "weather_code": 61,
                "wind_speed_10m": 9.4},
    "daily": {"time": ["2026-12-22", "2026-12-23", "2026-12-24"], "weather_code": [61, 2, 3],
              "temperature_2m_max": [45.1, 50.4, 47.0], "temperature_2m_min": [33.0, 38.2, 35.9],
              "precipitation_probability_max": [80, 10, None]},
}


def answer(status: int, body: Any) -> net.HttpResponse:
    return net.HttpResponse(status, {}, json.dumps(body).encode())


class WeatherTests(TempDirTestCase):
    def plugin(self, settings: str = PLACED, reply: net.HttpResponse | None = None) -> WeatherPlugin:
        home = make_home(self.tmp, settings)
        plugin = WeatherPlugin(PluginContext(home.root, ActionLog(home.logs / "actions.jsonl")))
        self.asked: list[str] = []

        def get(method: str, url: str, **_options: Any) -> net.HttpResponse:
            self.asked.append(url)
            return reply or answer(200, FORECAST)

        plugin.get = get
        return plugin

    def test_the_weather_is_answered_at_once_from_the_forecast(self) -> None:
        plugin = self.plugin()
        [action] = plugin.actions()
        self.assertTrue(action.lookup)
        self.assertEqual(action.match("What's the weather like?"), {})
        reply = action.run(action.match("what's the weather") or {})
        self.assertEqual(reply.say, "It's 41 degrees, feeling like 36, with light rain and wind at 9 mph. Today, light "
                                    "rain, a high of 45 and a low of 33, with an 80 percent chance of rain.")
        self.assertIn("Tomorrow: partly cloudy skies, a high of 50 and a low of 38, with a 10 percent chance",
                      reply.show)
        self.assertIn("Thursday: overcast skies, a high of 47 and a low of 36.", reply.show,
                      "no chance given, none said")
        self.assertEqual(action.run(action.match("will it rain tomorrow") or {}).say,
                         "Tomorrow, partly cloudy skies, a high of 50 and a low of 38, with a 10 percent chance of "
                         "rain.")
        self.assertTrue(action.run({"day": "tonight"}).say.endswith("Tonight's low is 33 degrees."))

    def test_the_location_leaves_the_mac_rounded_and_the_units_are_the_owners(self) -> None:
        plugin = self.plugin()
        plugin.actions()[0].run({})
        query = parse_qs(urlsplit(self.asked[0]).query)
        self.assertEqual(urlsplit(self.asked[0]).netloc, "api.open-meteo.com")
        self.assertEqual((query["latitude"], query["longitude"]), (["39.78"], ["-89.65"]), "about a kilometer")
        self.assertEqual((query["temperature_unit"], query["wind_speed_unit"], query["precipitation_unit"],
                          query["timezone"], query["forecast_days"]),
                         (["fahrenheit"], ["mph"], ["inch"], ["auto"], ["7"]))
        plugin.path.write_text("units: celsius\n", encoding="utf-8")
        plugin._kept = None
        plugin.actions()[0].run({})
        query = parse_qs(urlsplit(self.asked[-1]).query)
        self.assertEqual((query["temperature_unit"], query["wind_speed_unit"]), (["celsius"], ["kmh"]))

    def test_a_forecast_is_kept_for_ten_minutes(self) -> None:
        plugin = self.plugin()
        now = [100.0]
        plugin.clock = lambda: now[0]
        run = plugin.actions()[0].run
        run({})
        now[0] += 599
        run({})
        self.assertEqual(len(self.asked), 1)
        now[0] += 2
        run({})
        self.assertEqual(len(self.asked), 2)

    def test_without_a_location_it_says_how_to_set_one(self) -> None:
        plugin = self.plugin("plugins: [weather]\n")
        self.assertEqual(plugin.actions()[0].run({}).say, NO_PLACE)
        self.assertEqual(self.asked, [])
        [check] = plugin.doctor()
        self.assertFalse(check.ok)
        self.assertIn("assistant location", check.fix)

    def test_a_failure_is_said_plainly(self) -> None:
        plugin = self.plugin(reply=answer(400, {"error": True, "reason": "Latitude must be in range"}))
        reply = plugin.actions()[0].run({})
        self.assertEqual(reply.say, "I couldn't get the weather just now.")
        self.assertIn("Latitude must be in range", reply.show)
        self.assertTrue(plugin.doctor()[0].ok)


class FixTests(WeatherTests):
    def test_the_weather_is_for_the_latest_fix_rounded_as_it_leaves_the_mac(self) -> None:
        plugin = self.plugin()
        save_fix(Home(plugin.ctx.home).location, 39.846721, -75.711843, place="Kennett Square, Pennsylvania")
        reply = plugin.actions()[0].run({})
        query = parse_qs(urlsplit(self.asked[-1]).query)
        self.assertEqual((query["latitude"], query["longitude"]), (["39.85"], ["-75.71"]),
                         "Q-LOC2: about a kilometer, never the app's exact fix")
        self.assertNotIn("39.846721", self.asked[-1])
        self.assertTrue(reply.show.startswith("Where the Mac is (Kennett Square, Pennsylvania)"))


class LocationTests(TempDirTestCase):
    def test_a_place_is_found_by_name_and_kept_with_the_settings_comments(self) -> None:
        asked: list[str] = []

        def get(method: str, url: str, **_options: Any) -> net.HttpResponse:
            asked.append(url)
            return answer(200, {"results": [{"name": "Springfield", "latitude": 39.80172, "longitude": -89.64371,
                                             "admin1": "Illinois", "country": "United States",
                                             "timezone": "America/Chicago"}]})

        place = find_place("  Springfield,  IL ", request=get)
        self.assertEqual(place, Place("Springfield, Illinois, United States", 39.80172, -89.64371, "America/Chicago"))
        query = parse_qs(urlsplit(asked[0]).query)
        self.assertEqual((query["name"], query["count"]), (["Springfield, IL"], ["1"]))
        self.assertEqual(rounded(39.80172, -89.64371), (39.8, -89.64))
        home = make_home(self.tmp, "# mine\nlocation:\n  place: \"\"\n  latitude: null\n  longitude: null\n")
        save_location(home.assistant_yaml, place)
        self.assertEqual(load_settings(home).location.place, "Springfield, Illinois, United States")
        self.assertTrue(home.assistant_yaml.read_text(encoding="utf-8").startswith("# mine\n"))

    def test_nothing_found_and_no_service_are_explained(self) -> None:
        with self.assertRaisesRegex(LocationError, "Nothing called 'Atlantis' was found"):
            find_place("Atlantis", request=lambda *_a, **_k: answer(200, {}))

        def down(*_args: Any, **_kwargs: Any) -> net.HttpResponse:
            raise net.NetError("no network")

        with self.assertRaisesRegex(LocationError, "couldn't be reached"):
            find_place("Springfield", request=down)
        with self.assertRaisesRegex(LocationError, "name of a town"):
            find_place(" x ")

    def test_the_location_command_keeps_the_place(self) -> None:
        home = Home(self.tmp / "home")
        main(["--home", str(home.root), "init"], out=lambda _line: None)
        lines: list[str] = []
        with mock.patch("assistant.core.location.find_place", return_value=Place("Springfield, Illinois", 39.8,
                                                                                 -89.64)):
            code = main(["--home", str(home.root), "location", "Springfield,", "IL"], out=lines.append)
        self.assertEqual(code, 0)
        self.assertIn("The Mac is in Springfield, Illinois (39.80, -89.64).", lines[0])
        self.assertEqual(load_settings(home).location.latitude, 39.8)
        fix = json.loads(home.location.read_text(encoding="utf-8"))
        self.assertEqual((fix["place"], fix["latitude"], fix["source"]), ("Springfield, Illinois", 39.8, "terminal"),
                         "the latest fix now, so it's used at once")

    def test_the_latest_fix_wins_and_is_kept_privately(self) -> None:
        home = make_home(self.tmp, PLACED)
        configured = load_settings(home).location
        self.assertIs(current_location(home.location, configured), configured, "no fix yet: the setting")
        save_fix(home.location, 39.846721, -75.711843, place="Kennett Square, Pennsylvania", accuracy=35.4)
        now = current_location(home.location, configured)
        self.assertEqual((now.place, now.latitude, now.longitude), ("Kennett Square, Pennsylvania", 39.846721,
                                                                    -75.711843))
        self.assertEqual(stat.S_IMODE(home.location.stat().st_mode), 0o600)

    def test_a_fix_without_a_name_keeps_the_settings_name_only_nearby(self) -> None:
        home = make_home(self.tmp, PLACED)
        configured = load_settings(home).location
        save_fix(home.location, 39.80, -89.64)
        self.assertEqual(current_location(home.location, configured).place, "Springfield", "a kilometer or two away")
        save_fix(home.location, 40.71, -74.0)
        self.assertEqual(current_location(home.location, configured).place, "", "not Springfield in New York")

    def test_coordinates_that_cant_be_real_are_refused(self) -> None:
        for latitude, longitude in ((91, 0), (0, 181), (math.nan, 0), ("north", 0), (None, 0)):
            with self.subTest(latitude=latitude, longitude=longitude), self.assertRaises(LocationError):
                save_fix(self.tmp / "location.json", latitude, longitude)  # type: ignore[arg-type]
        self.assertFalse((self.tmp / "location.json").exists())
