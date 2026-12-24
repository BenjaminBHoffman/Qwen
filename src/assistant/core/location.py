"""Where the Mac is (Q-LOC1, Q-LOC2): the latest fix, from the Mac app's Core Location or from ``assistant location``,
else the `location:` setting.

Interface (Open-Meteo's geocoding documentation, open-meteo.com/en/docs/geocoding-api, checked December 22, 2026):
GET https://geocoding-api.open-meteo.com/v1/search with ``name`` ("place", or "place, country or state", where
abbreviations such as "CA" count), ``count``, and ``language``; the answer's ``results`` hold ``name``,
``latitude``, ``longitude``, ``admin1``, ``country``, and ``timezone``; errors are 400 with a ``reason``.

Guarantees:
- The coordinates leave the Mac only rounded to two decimal places, about a kilometer (``rounded``), and the place
  name only for the lookup the owner asked for.
- ``find_place`` raises ``LocationError`` with a plain reason when nothing matches or the service can't be reached.
- The latest fix is kept in ``data/location.json`` (chmod 600, written atomically), the app's from Core Location
  (Q7) or the one ``assistant location`` found, so whichever came last is used; ``current_location`` falls back to
  ``location:`` in assistant.yaml when there's no fix, and is read each time, so a new fix counts at once.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from . import net
from .fsutil import PRIVATE, read_json, write_json
from .yamledit import set_scalar

GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"


class LocationError(Exception):
    """The place couldn't be found or the service couldn't be reached; the message says which."""


@dataclass(frozen=True)
class Place:
    name: str
    latitude: float
    longitude: float
    timezone: str = ""


def rounded(latitude: float, longitude: float) -> tuple[float, float]:
    """Coordinates to about a kilometer, as they leave the Mac (Q-LOC2)."""
    return round(latitude, 2), round(longitude, 2)


def find_place(name: str, *, request: Callable[..., net.HttpResponse] = net.request) -> Place:
    """The best match for ``name``, from Open-Meteo's geocoding."""
    wanted = " ".join(name.split())
    if len(wanted) < 2:
        raise LocationError("Say the name of a town or city, such as \"Portland, OR\".")
    url = f"{GEOCODING_URL}?{urlencode({'name': wanted, 'count': 1, 'language': 'en', 'format': 'json'})}"
    try:
        response = request("GET", url, timeout=10)
    except net.NetError as exc:
        raise LocationError(f"The place search couldn't be reached ({exc}).") from None
    try:
        data = response.json()
    except ValueError:
        raise LocationError(f"The place search answered {response.status} in a shape Qwen can't read.") from None
    if response.status != 200:
        raise LocationError(f"The place search refused that: {data.get('reason') or response.status}.")
    results = data.get("results") or []
    if not results:
        raise LocationError(f"Nothing called {wanted!r} was found; try adding the state or country after a comma.")
    best = results[0]
    parts = [str(best.get(key) or "") for key in ("name", "admin1", "country")]
    label = ", ".join(dict.fromkeys(part for part in parts if part))
    return Place(label, float(best["latitude"]), float(best["longitude"]), str(best.get("timezone") or ""))


def save_location(settings_file: Path, place: Place, fix_file: Path | None = None) -> None:
    """Write the place into ``location:`` in assistant.yaml, keeping the file's comments, and make it the latest fix
    (``fix_file``, normally ``data/location.json``) so it's used at once."""
    set_scalar(settings_file, ["location", "place"], place.name)
    set_scalar(settings_file, ["location", "latitude"], place.latitude)
    set_scalar(settings_file, ["location", "longitude"], place.longitude)
    if fix_file is not None:
        save_fix(fix_file, place.latitude, place.longitude, place=place.name, source="terminal")


def save_fix(path: Path, latitude: float, longitude: float, *, place: str = "", accuracy: float | None = None,
             source: str = "app", at: datetime | None = None) -> dict[str, Any]:
    """Keep the Mac's latest fix (see the module); raises ``LocationError`` for coordinates that can't be real."""
    try:
        latitude, longitude = float(latitude), float(longitude)
    except (TypeError, ValueError):
        raise LocationError("The latitude and longitude must be numbers.") from None
    if not (math.isfinite(latitude) and math.isfinite(longitude) and -90 <= latitude <= 90
            and -180 <= longitude <= 180):
        raise LocationError("That latitude or longitude is out of range.")
    if accuracy is not None and not (math.isfinite(float(accuracy)) and float(accuracy) >= 0):
        raise LocationError("The accuracy must be a distance in meters.")
    fix = {"latitude": latitude, "longitude": longitude, "place": " ".join(str(place).split())[:120],
           "accuracy": None if accuracy is None else round(float(accuracy)), "source": source,
           "at": (at or datetime.now(UTC)).isoformat(timespec="seconds")}
    write_json(path, fix, mode=PRIVATE)
    return fix


def current_location(fix_file: Path, configured: Any) -> Any:
    """The Mac's location now: the latest fix when there is one, else ``configured`` (the settings' ``location``),
    as the same kind of object (``place``, ``latitude``, ``longitude``)."""
    fix = read_json(fix_file, None)
    if not isinstance(fix, dict):
        return configured
    try:
        latitude, longitude = float(fix["latitude"]), float(fix["longitude"])
    except (KeyError, TypeError, ValueError):
        return configured
    place = str(fix.get("place") or "")
    if not place and configured.latitude is not None and configured.longitude is not None and _near(
            (latitude, longitude), (configured.latitude, configured.longitude)):
        place = configured.place
    return configured.model_copy(update={"place": place, "latitude": latitude, "longitude": longitude})


def _near(one: tuple[float, float], other: tuple[float, float], kilometers: float = 25.0) -> bool:
    """Whether two points are within ``kilometers`` of each other (the haversine distance)."""
    lat1, lon1, lat2, lon2 = map(math.radians, (*one, *other))
    chord = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371.0 * 2 * math.asin(min(1.0, math.sqrt(chord))) <= kilometers
