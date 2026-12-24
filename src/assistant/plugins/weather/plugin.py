"""The weather (Q-CONV8): Open-Meteo's forecast for where the Mac is, with no account, within the lookup budget.

Interface (Open-Meteo's documentation, open-meteo.com/en/docs, checked December 22, 2026): GET
https://api.open-meteo.com/v1/forecast with ``latitude``, ``longitude``, ``current`` and ``daily`` variable lists,
``timezone`` (required with daily values; ``auto`` finds it from the coordinates), ``temperature_unit``,
``wind_speed_unit``, ``precipitation_unit``, and ``forecast_days``. The answer has a ``current`` object and
``daily`` arrays with a ``time`` array; weather codes are WMO's (``CODES``); errors are 400 with a ``reason``.

Guarantees:
- The Mac's location (the latest fix, from the Mac app or ``assistant location``, else ``location:`` in
  assistant.yaml) leaves the Mac rounded to about a kilometer (Q-LOC2), and only to Open-Meteo. Without one, the
  answer says how to set it.
- "What's the weather" and "will it rain tomorrow" are answered at once, without a model. As a lookup, the whole
  week goes back to the brain, which answers anything else ("do I need an umbrella on Friday?").
- A forecast is kept for ten minutes, so the questions of one conversation don't each ask again.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from datetime import date
from typing import Any, Literal
from urllib.parse import urlencode

from pydantic import BaseModel, ConfigDict

from ...core import net
from ...core.location import current_location, rounded
from ...core.plugin import Action, Check, Plugin, PluginContext, Reply
from ...core.plugin_config import load_section
from ...core.settings import ConfigError, Home, load_settings

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
KEEP_SECONDS = 600
NO_PLACE = ("I don't know where the Mac is yet. Let the Qwen app use your location, or say where in Terminal: "
            "assistant location \"your town, state\".")
TEMPLATE = """\
# The weather (Q-CONV8). Where the Mac is comes from the Qwen app, `assistant location`, or `location:`.
units: fahrenheit                  # or celsius
"""
CODES = {0: "clear skies", 1: "mostly clear skies", 2: "partly cloudy skies", 3: "overcast skies", 45: "fog",
         48: "freezing fog", 51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 56: "light freezing drizzle",
         57: "freezing drizzle", 61: "light rain", 63: "rain", 65: "heavy rain", 66: "light freezing rain",
         67: "freezing rain", 71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains",
         80: "light showers", 81: "showers", 82: "violent showers", 85: "light snow showers",
         86: "heavy snow showers", 95: "thunderstorms", 96: "thunderstorms with hail",
         97: "heavy thunderstorms", 99: "thunderstorms with heavy hail"}
_CURRENT = "temperature_2m,apparent_temperature,weather_code,wind_speed_10m"
_DAILY = "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max"


class WeatherSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    units: Literal["fahrenheit", "celsius"] = "fahrenheit"


class WeatherPlugin(Plugin):
    name = "weather"
    title = "Weather"

    def __init__(self, ctx: PluginContext) -> None:
        super().__init__(ctx)
        self.path = ctx.home / "config" / "weather.yaml"
        self.get: Callable[..., net.HttpResponse] = net.request
        self.clock: Callable[[], float] = time.monotonic
        self._kept: tuple[float, tuple[Any, ...], Mapping[str, Any]] | None = None

    def settings(self) -> WeatherSettings:
        return load_section(self.path, WeatherSettings, TEMPLATE)

    def actions(self) -> list[Action]:
        day = r"(?: (?P<day>today|tonight|tomorrow))?"
        return [Action(
            "forecast", "Say the weather now and for the coming week, where the Mac is (the weather, will it rain "
            "tomorrow, how cold is it)", slots=("day",), run=self._forecast, lookup=True,
            quick=(rf"(?:what'?s|how'?s|what is|how is) the weather(?: like)?{day}", rf"(?:the )?weather{day}",
                   rf"(?:will|is) it (?:going to )?rain{day}"))]

    def doctor(self) -> list[Check]:
        try:
            self.settings()
            place = self._where()
        except ConfigError as exc:
            return [Check("weather", False, str(exc), "Fix the setting it names.")]
        if place.latitude is None or place.longitude is None:
            return [Check("weather", False, "the Mac's location isn't set, so the weather can't be looked up",
                          'Let the Qwen app use your location, or run `assistant location "your town, state"`.')]
        return [Check("weather", True, f"for {place.place or 'the Mac'}, from Open-Meteo")]

    def _where(self) -> Any:
        """Where the Mac is now (Q-LOC1): the latest fix, else the setting."""
        home = Home(self.ctx.home)
        return current_location(home.location, load_settings(home).location)

    def _forecast(self, slots: Mapping[str, str]) -> Reply:
        location = self._where()
        if location.latitude is None or location.longitude is None:
            return Reply(NO_PLACE)
        units = self.settings().units
        try:
            data = self._fetch(rounded(location.latitude, location.longitude), units)
        except (net.NetError, ValueError, KeyError) as exc:
            return Reply("I couldn't get the weather just now.", str(exc))
        week = _week(data)
        wanted = str(slots.get("day") or "").lower()
        if wanted == "tomorrow" and len(week) > 1:
            say = f"Tomorrow, {week[1]}"
        elif wanted == "tonight" and week:
            say = f"{_now(data)} Tonight's low is {_degrees(data['daily']['temperature_2m_min'][0])}."
        else:
            say = f"{_now(data)} Today, {week[0]}" if week else _now(data)
        days = [f"{_day_name(day, index)}: {line}" for index, (day, line) in
                enumerate(zip(data["daily"]["time"], week, strict=False))]
        where = f"Where the Mac is ({location.place})" if location.place else "Where the Mac is"
        return Reply(say, "\n".join([f"{where}: {_now(data)}", *days]))

    def _fetch(self, point: tuple[float, float], units: str) -> Mapping[str, Any]:
        key = (*point, units)
        if self._kept is not None and self._kept[1] == key and self.clock() - self._kept[0] < KEEP_SECONDS:
            return self._kept[2]
        metric = units == "celsius"
        query = {"latitude": point[0], "longitude": point[1], "current": _CURRENT, "daily": _DAILY,
                 "timezone": "auto", "forecast_days": 7, "temperature_unit": units,
                 "wind_speed_unit": "kmh" if metric else "mph", "precipitation_unit": "mm" if metric else "inch"}
        response = self.get("GET", f"{FORECAST_URL}?{urlencode(query)}", timeout=4)
        data = response.json()
        if response.status != 200:
            raise ValueError(f"Open-Meteo answered {response.status}: {data.get('reason') or 'no reason given'}")
        data["_wind"] = "km/h" if metric else "mph"
        self._kept = (self.clock(), key, data)
        return data


def _degrees(value: Any) -> str:
    return f"{round(float(value))} degrees"


def _now(data: Mapping[str, Any]) -> str:
    current = data["current"]
    feels = round(float(current["apparent_temperature"]))
    feeling = f", feeling like {feels}" if abs(feels - float(current["temperature_2m"])) >= 3 else ""
    return (f"It's {_degrees(current['temperature_2m'])}{feeling}, with "
            f"{CODES.get(int(current['weather_code']), 'unsettled weather')} and wind at "
            f"{round(float(current['wind_speed_10m']))} {data.get('_wind', 'mph')}.")


def _week(data: Mapping[str, Any]) -> list[str]:
    daily = data["daily"]
    lines = []
    for code, high, low, rain in zip(daily["weather_code"], daily["temperature_2m_max"], daily["temperature_2m_min"],
                                     daily["precipitation_probability_max"], strict=False):
        chance = f", with {_a(round(float(rain)))} percent chance of rain" if rain is not None else ""
        lines.append(f"{CODES.get(int(code), 'unsettled weather')}, a high of {round(float(high))} and a low of "
                     f"{round(float(low))}{chance}.")
    return lines


def _a(number: int) -> str:
    """"a 10", "an 80": the article as the number is said."""
    said = str(number)
    return f"an {said}" if said in ("8", "11", "18") or (said.startswith("8") and len(said) in (2, 3)) else f"a {said}"


def _day_name(day: str, index: int) -> str:
    if index == 0:
        return "Today"
    if index == 1:
        return "Tomorrow"
    return f"{date.fromisoformat(day):%A}"
