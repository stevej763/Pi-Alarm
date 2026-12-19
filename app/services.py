"""Builds and owns all long-lived components so the web app (and tests) can share them."""
from __future__ import annotations

import json
import logging
from datetime import datetime, time
from typing import Optional

from .alarm_runner import AlarmRunner, State
from .audio import FallbackPlayer, ensure_fallback_wav, ensure_jingle_wav, make_volume, play_once
from .config import Settings
from .db import (GIPHY_API_KEY, NIGHT_ENABLED, NIGHT_END, NIGHT_START, SPOTIFY_ENABLED, SPOTIFY_FIELDS, WAKE_UP_MINUTES,
                 WEATHER_LOCATION, WIND_DOWN_MINUTES,
                 Database)
from .display import DisplayLoop, DisplayView, NightSettings, PreviewOutput, ST7789Output
from .gifs import Giphy, GifLibrary
from .library import Library
from .now_playing import NowPlaying
from .playback import LocalPlayer, PlaybackRouter
from .scheduler import AlarmScheduler
from .spotify import SpotifyService
from .weather import Location, WeatherService, geocode

log = logging.getLogger(__name__)


class Services:
    def __init__(self, settings: Settings, spotify=None, volume=None, fallback=None, use_hardware: Optional[bool] = None,
                 local_player=None, weather_fetcher=None, geocoder=geocode, giphy=None):
        self.settings = settings
        self.db = Database(settings.db_path)
        self._env_spotify = {key: getattr(settings, key) for key in SPOTIFY_FIELDS}  # before UI overrides
        for key in SPOTIFY_FIELDS:  # values saved from the web UI override .env
            saved = self.db.get_setting(key)
            if saved:
                setattr(settings, key, saved)
        self.spotify = spotify or SpotifyService(settings)
        self.library = Library(self.db, settings.music_dir, settings.max_track_mb * 1024 * 1024)
        self.local_player = local_player or LocalPlayer(self.library, on_change=lambda: self.now_playing.poke())
        self.player = PlaybackRouter(self.local_player, self.spotify, lambda: self.spotify_enabled)
        self.volume = volume or make_volume(settings.audio_backend, settings.alsa_control, settings.alsa_card)
        self.fallback = fallback or FallbackPlayer(ensure_fallback_wav(settings.fallback_file))

        tz = None
        if settings.timezone:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo(settings.timezone)
        self.scheduler = AlarmScheduler(on_alarm=lambda spec: self.runner.ring(spec),
                                        is_paused=lambda: self.db.alarms_paused, timezone=tz)
        self.runner = AlarmRunner(self.player, self.volume, self.fallback, self.scheduler,
                                  snooze_minutes=settings.snooze_minutes, normal_volume=settings.normal_volume)

        self.now_playing = NowPlaying(
            self.player,
            should_poll=lambda: self.runner.state == State.RINGING and not self.runner.fallback_active,
            on_change=lambda: self.display.refresh(),
        )
        self.use_hardware = settings.use_pi_hardware if use_hardware is None else use_hardware
        output = self._make_output()
        # `giphy` (tests) replaces the GIPHY client factory, which takes the API key.
        make_giphy = giphy or (lambda key: Giphy(key))
        self.gifs = GifLibrary(self.db, settings.data_dir / "gifs", lambda: make_giphy(self.giphy_api_key))
        self.display = DisplayLoop(output, self.build_view, self.night_settings, self.gifs.random_frames)
        self.geocoder = geocoder
        self.weather = WeatherService(self.weather_location, on_change=self.display.refresh,
                                      **({"fetcher": weather_fetcher} if weather_fetcher else {}))
        self.runner.listeners += [self.display.refresh, self.now_playing.poke]
        self.buttons = None

    def _make_output(self):
        if self.use_hardware:
            try:
                return ST7789Output(self.settings.backlight_pin)
            except (Exception, SystemExit):  # gpiodevice raises SystemExit for pin errors
                log.exception("Display init failed; falling back to PNG preview")
        return PreviewOutput(self.settings.display_preview)

    def build_view(self) -> DisplayView:
        return DisplayView(
            now=datetime.now(),
            status=self.runner.status(),
            next_alarm=self.scheduler.next_alarm(),
            alarms_paused=self.db.alarms_paused,
            track=self.now_playing.track,
            art=self.now_playing.art,
            weather_location=loc.name if (loc := self.weather_location()) else None,
            weather=self.weather.current,
            gifs_available=self.gifs.count() > 0,
        )

    @property
    def giphy_api_key(self) -> str:
        return self.db.get_setting(GIPHY_API_KEY)

    def save_giphy_api_key(self, key: str) -> None:
        key = key.strip()
        if key:
            self.db.set_setting(GIPHY_API_KEY, key)
        else:
            self.db.delete_setting(GIPHY_API_KEY)

    @property
    def spotify_enabled(self) -> bool:
        default = "1" if self.spotify.configured else "0"
        return self.db.get_setting(SPOTIFY_ENABLED, default) == "1"

    def save_spotify_settings(self, enabled: bool, **values: str) -> None:
        """Store Spotify settings from the web UI and apply them without a restart."""
        self.db.set_setting(SPOTIFY_ENABLED, "1" if enabled else "0")
        old_client_id = self.settings.spotify_client_id
        for key in SPOTIFY_FIELDS:
            value = values.get(key, "").strip()
            if value:
                self.db.set_setting(key, value)
                setattr(self.settings, key, value)
            elif key != "spotify_client_secret":  # the secret isn't shown, so blank means "keep it"
                # The other fields show their current value, so blank means "clear it": fall back to .env.
                self.db.delete_setting(key)
                setattr(self.settings, key, self._env_spotify[key])
        self.spotify.reconfigure()
        if self.settings.spotify_client_id != old_client_id:
            self.spotify.disconnect()  # a login for the old app won't work with the new one

    def night_settings(self) -> NightSettings:
        """Night-time hours from the Settings page, falling back to .env."""
        get = self.db.get_setting
        s = self.settings
        return NightSettings(
            enabled=get(NIGHT_ENABLED, "1") == "1",
            start=_parse_time(get(NIGHT_START), s.night_start),
            end=_parse_time(get(NIGHT_END), s.night_end),
            wind_down_minutes=_parse_int(get(WIND_DOWN_MINUTES), s.wind_down_minutes),
            dim_brightness=s.night_brightness,
            wake_up_minutes=_parse_int(get(WAKE_UP_MINUTES), s.wake_up_minutes),
        )

    def save_night_settings(self, enabled: bool, start: str, end: str, wind_down_minutes: int,
                            wake_up_minutes: int = 30) -> None:
        current = self.night_settings()
        self.db.set_setting(NIGHT_ENABLED, "1" if enabled else "0")
        self.db.set_setting(NIGHT_START, _parse_time(start, current.start).strftime("%H:%M"))
        self.db.set_setting(NIGHT_END, _parse_time(end, current.end).strftime("%H:%M"))
        self.db.set_setting(WIND_DOWN_MINUTES, str(max(0, min(180, int(wind_down_minutes)))))
        self.db.set_setting(WAKE_UP_MINUTES, str(max(0, min(180, int(wake_up_minutes)))))
        self.resync()

    def _wind_down(self) -> None:
        """Start of the bedtime wind-down: the screen dims by itself; play the chime unless an alarm is going."""
        if self.runner.state != State.IDLE:
            log.info("Alarm active; skipping the wind-down chime")
        else:
            log.info("Wind-down: playing bedtime chime")
            play_once(ensure_jingle_wav(self.settings.jingle_file))
        self.display.refresh()

    def weather_location(self) -> Optional[Location]:
        raw = self.db.get_setting(WEATHER_LOCATION)
        if not raw:
            return None
        try:
            d = json.loads(raw)
            return Location(d["name"], float(d["latitude"]), float(d["longitude"]))
        except (ValueError, KeyError, TypeError):
            return None

    def save_weather_location(self, query: str) -> Optional[Location]:
        """Look up and store the place for the weather screen; blank removes it. Raises WeatherError."""
        query = query.strip()
        if not query:
            self.db.delete_setting(WEATHER_LOCATION)
            loc = None
        else:
            loc = self.geocoder(query)
            self.db.set_setting(WEATHER_LOCATION, json.dumps(
                {"name": loc.name, "latitude": loc.latitude, "longitude": loc.longitude}))
        self.weather.refresh_soon()
        self.display.refresh()
        return loc

    def toggle_alarms_paused(self) -> None:
        self.db.alarms_paused = not self.db.alarms_paused
        self.display.refresh()

    def resync(self) -> None:
        self.scheduler.sync_jobs(self.db.alarms())
        self.scheduler.sync_wind_down(self.night_settings().wind_down_start(), self._wind_down)
        self.display.refresh()

    def start(self) -> None:
        self.scheduler.start()
        self.resync()
        self.display.start()
        self.now_playing.start()
        self.weather.start()
        if self.use_hardware:
            try:
                from .buttons import Buttons
                self.buttons = Buttons(self.settings.button_pins, self.runner, self.display.wake, self.display.next_view,
                                       self.toggle_alarms_paused)
            except Exception:
                log.exception("Button init failed")

    def shutdown(self) -> None:
        self.runner.stop()
        self.now_playing.stop()
        self.weather.stop()
        self.display.stop()
        if self.buttons:
            self.buttons.close()
        self.scheduler.shutdown()


def _parse_time(value: str, default: time) -> time:
    try:
        hour, minute = (int(x) for x in value.split(":")[:2])
        return time(hour, minute)
    except (ValueError, TypeError):
        return default


def _parse_int(value: str, default: int) -> int:
    try:
        return int(value)
    except (ValueError, TypeError):
        return default
