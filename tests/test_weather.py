from datetime import datetime, timedelta

import pytest

from app.weather import Location, Weather, WeatherError, WeatherService, describe, geocode, parse_forecast

FORECAST = {
    "current": {"temperature_2m": 12.6, "weather_code": 61, "is_day": 1},
    "daily": {"temperature_2m_max": [14.2], "temperature_2m_min": [5.8], "precipitation_probability_max": [70]},
}


def test_parse_forecast():
    now = datetime(2026, 12, 19, 8, 0)
    w = parse_forecast("Leeds, GB", FORECAST, now)
    assert (w.temperature, w.high, w.low, w.rain_chance) == (12.6, 14.2, 5.8, 70)
    assert (w.description, w.icon) == ("Light rain", "rain")
    assert describe(999) == ("Unknown", "cloud")


def test_geocode_picks_country_and_reports_missing():
    calls = []

    def fake(url, params):
        calls.append(params)
        if params["name"] == "Nowhere":
            return {}
        return {"results": [
            {"name": "Newport", "country_code": "US", "country": "United States", "latitude": 41.5, "longitude": -71.3},
            {"name": "Newport", "country_code": "GB", "country": "United Kingdom", "latitude": 51.6, "longitude": -3.0},
        ]}

    assert geocode("Newport", fake).name == "Newport, US"
    loc = geocode("Newport, GB", fake)
    assert (loc.name, loc.latitude) == ("Newport, GB", 51.6)
    assert calls[0]["name"] == "Newport"
    with pytest.raises(WeatherError, match="find"):
        geocode("Nowhere", fake)


def test_service_refresh_handles_location_changes_and_errors():
    loc = [Location("Leeds, GB", 53.8, -1.5)]
    fail = [False]
    changes = []

    def fetcher(l):
        if fail[0]:
            raise OSError("offline")
        return parse_forecast(l.name, FORECAST, datetime(2026, 12, 19, 8, 0))

    svc = WeatherService(lambda: loc[0], on_change=lambda: changes.append(1), fetcher=fetcher)
    assert svc.refresh() and svc.current.location == "Leeds, GB" and changes == [1]
    fail[0] = True
    assert not svc.refresh() and svc.current is not None and svc.error  # keeps the last good reading
    loc[0] = Location("York, GB", 53.9, -1.1)
    assert not svc.refresh() and svc.current is None  # never shows Leeds weather labelled as York
    loc[0] = None
    fail[0] = False
    assert svc.refresh() and svc.current is None and svc.error is None
