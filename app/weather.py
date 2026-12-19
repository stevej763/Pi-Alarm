"""Current weather from Open-Meteo (free, no API key), refreshed in the background for the screen."""
from __future__ import annotations

import json
import logging
import threading
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Optional

log = logging.getLogger(__name__)

GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
REFRESH_SECONDS = 15 * 60
RETRY_SECONDS = 2 * 60

# WMO weather codes -> (description, icon). Icons: sun, partly, cloud, fog, rain, snow, storm.
_CODES = {
    0: ("Clear", "sun"), 1: ("Mostly clear", "sun"), 2: ("Partly cloudy", "partly"), 3: ("Cloudy", "cloud"),
    45: ("Fog", "fog"), 48: ("Freezing fog", "fog"),
    51: ("Light drizzle", "rain"), 53: ("Drizzle", "rain"), 55: ("Heavy drizzle", "rain"),
    56: ("Freezing drizzle", "rain"), 57: ("Freezing drizzle", "rain"),
    61: ("Light rain", "rain"), 63: ("Rain", "rain"), 65: ("Heavy rain", "rain"),
    66: ("Freezing rain", "rain"), 67: ("Freezing rain", "rain"),
    71: ("Light snow", "snow"), 73: ("Snow", "snow"), 75: ("Heavy snow", "snow"), 77: ("Snow grains", "snow"),
    80: ("Showers", "rain"), 81: ("Showers", "rain"), 82: ("Heavy showers", "rain"),
    85: ("Snow showers", "snow"), 86: ("Snow showers", "snow"),
    95: ("Thunderstorm", "storm"), 96: ("Thunderstorm", "storm"), 99: ("Thunderstorm", "storm"),
}


def describe(code: int) -> tuple:
    return _CODES.get(code, ("Unknown", "cloud"))


@dataclass(frozen=True)
class Location:
    name: str
    latitude: float
    longitude: float


@dataclass(frozen=True)
class Weather:
    location: str
    temperature: float
    code: int
    is_day: bool
    high: float
    low: float
    rain_chance: Optional[int]
    fetched_at: datetime

    @property
    def description(self) -> str:
        return describe(self.code)[0]

    @property
    def icon(self) -> str:
        return describe(self.code)[1]


class WeatherError(Exception):
    pass


def _get_json(url: str, params: dict) -> dict:
    full = f"{url}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(full, headers={"User-Agent": "radio-alarm"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.load(resp)


def geocode(query: str, get_json: Callable[[str, dict], dict] = _get_json) -> Location:
    """Look up a place name ("Leeds", "Leeds, GB") and return its coordinates."""
    name, _, country = (part.strip() for part in query.partition(","))
    try:
        data = get_json(GEOCODE_URL, {"name": name, "count": 10, "format": "json"})
    except Exception as e:
        raise WeatherError(f"Couldn't reach the weather service: {e}") from e
    results = data.get("results") or []
    if country:  # "Leeds, GB" / "Leeds, United Kingdom" picks the right Leeds
        c = country.casefold()
        results = [r for r in results if c in (str(r.get("country_code", "")).casefold(),
                                               str(r.get("country", "")).casefold(),
                                               str(r.get("admin1", "")).casefold())] or results
    if not results:
        raise WeatherError(f"Couldn't find a place called {query!r}")
    r = results[0]
    label = ", ".join(p for p in (r.get("name"), r.get("country_code")) if p)
    return Location(label, float(r["latitude"]), float(r["longitude"]))


def parse_forecast(location: str, data: dict, now: datetime) -> Weather:
    current, daily = data["current"], data["daily"]
    rain = (daily.get("precipitation_probability_max") or [None])[0]
    return Weather(
        location=location,
        temperature=float(current["temperature_2m"]),
        code=int(current["weather_code"]),
        is_day=bool(current.get("is_day", 1)),
        high=float(daily["temperature_2m_max"][0]),
        low=float(daily["temperature_2m_min"][0]),
        rain_chance=None if rain is None else int(rain),
        fetched_at=now,
    )


def fetch(location: Location, get_json: Callable[[str, dict], dict] = _get_json) -> Weather:
    data = get_json(FORECAST_URL, {
        "latitude": location.latitude, "longitude": location.longitude,
        "current": "temperature_2m,weather_code,is_day",
        "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max",
        "timezone": "auto", "forecast_days": 1,
    })
    return parse_forecast(location.name, data, datetime.now())


class WeatherService:
    """Keeps `current` up to date for the configured location (None when no location is set)."""

    def __init__(self, location: Callable[[], Optional[Location]], on_change: Callable[[], None] = lambda: None,
                 fetcher: Callable[[Location], Weather] = fetch):
        self.location = location
        self.on_change = on_change
        self.fetcher = fetcher
        self.current: Optional[Weather] = None
        self.error: Optional[str] = None
        self._kick = threading.Event()
        self._stop = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, name="weather", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        self._kick.set()

    def refresh_soon(self) -> None:
        """Fetch now (e.g. after the location changes)."""
        self._kick.set()

    def refresh(self) -> bool:
        loc = self.location()
        if loc is None:
            changed = self.current is not None
            self.current, self.error = None, None
        else:
            if self.current is not None and self.current.location != loc.name:
                self.current = None  # don't show the old place's weather if this fetch fails
            try:
                weather = self.fetcher(loc)
            except Exception as e:
                log.warning("Weather update failed: %s", e)
                self.error = str(e)
                return False
            changed = weather != self.current
            self.current, self.error = weather, None
        if changed:
            self.on_change()
        return True

    def _run(self) -> None:
        while not self._stop.is_set():
            ok = self.refresh()
            self._kick.wait(REFRESH_SECONDS if ok else RETRY_SECONDS)
            self._kick.clear()
