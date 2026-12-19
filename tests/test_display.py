"""Renders every screen; PNGs land in data/test-screens/ for a visual check."""
from datetime import datetime, time, timedelta
from pathlib import Path

from PIL import Image

from app.alarm_runner import State, Status
from app.display import CLOCK, WEATHER, DAY, NIGHT, WIND_DOWN, DisplayLoop, DisplayView, NightSettings, night_phase, render
from app.models import AlarmSpec
from app.spotify import Track

OUT = Path(__file__).resolve().parent.parent / "data" / "test-screens"
NOW = datetime(2026, 11, 9, 6, 58, 12)
SPEC = AlarmSpec(1, "Weekday wake-up", "spotify:playlist:abc")


def status(state, **kw):
    base = dict(state=state, alarm=SPEC if state != State.IDLE else None, snooze_until=None,
                error=None, fallback_active=False, volume=35, volume_changed_at=0.0)
    base.update(kw)
    return Status(**base)


def save(name, view):
    img = render(view)
    assert img.size == (240, 240)
    OUT.mkdir(parents=True, exist_ok=True)
    img.save(OUT / f"{name}.png")


def test_render_all_screens():
    art = Image.new("RGB", (300, 300), (200, 120, 60))
    save("idle", DisplayView(NOW, status(State.IDLE), next_alarm=(NOW + timedelta(minutes=2), "Wake")))
    save("idle_tomorrow", DisplayView(NOW, status(State.IDLE), next_alarm=(NOW + timedelta(days=1), "Wake")))
    save("idle_paused", DisplayView(NOW, status(State.IDLE), alarms_paused=True))
    save("idle_volume", DisplayView(NOW, status(State.IDLE), show_volume=True))
    save("ringing_track", DisplayView(NOW, status(State.RINGING), art=art,
                                      track=Track("Here Comes the Sun (Remastered 2009)", "The Beatles",
                                                  "Abbey Road", None, True)))
    save("ringing_loading", DisplayView(NOW, status(State.RINGING)))
    save("ringing_volume", DisplayView(NOW, status(State.RINGING), show_volume=True))
    save("ringing_fallback", DisplayView(NOW, status(State.RINGING, error="x", fallback_active=True)))
    save("snoozed", DisplayView(NOW, status(State.SNOOZED, snooze_until=NOW + timedelta(minutes=8, seconds=30))))


def test_night_phase_wraps_midnight():
    from datetime import time
    cfg = NightSettings(start=time(22, 0), end=time(6, 30), wind_down_minutes=60)
    assert night_phase(time(23, 0), cfg) == NIGHT
    assert night_phase(time(3, 0), cfg) == NIGHT
    assert night_phase(time(6, 30), cfg) == DAY
    assert night_phase(time(12, 0), cfg) == DAY
    assert night_phase(time(20, 59), cfg) == DAY
    assert night_phase(time(21, 0), cfg) == WIND_DOWN
    assert night_phase(time(21, 59), cfg) == WIND_DOWN
    assert cfg.wind_down_start() == time(21, 0)


def test_night_phase_wind_down_crosses_midnight():
    from datetime import time
    cfg = NightSettings(start=time(0, 30), end=time(7, 0), wind_down_minutes=60)
    assert cfg.wind_down_start() == time(23, 30)
    assert night_phase(time(23, 45), cfg) == WIND_DOWN
    assert night_phase(time(0, 15), cfg) == WIND_DOWN
    assert night_phase(time(1, 0), cfg) == NIGHT
    assert night_phase(time(23, 0), cfg) == DAY


def test_night_phase_off_cases():
    from datetime import time
    no_wind_down = NightSettings(start=time(22, 0), end=time(6, 0), wind_down_minutes=0)
    assert night_phase(time(21, 30), no_wind_down) == DAY
    assert night_phase(time(23, 0), no_wind_down) == NIGHT
    assert no_wind_down.wind_down_start() is None
    disabled = NightSettings(enabled=False)
    assert night_phase(time(23, 0), disabled) == DAY and disabled.wind_down_start() is None
    same = NightSettings(start=time(22, 0), end=time(22, 0))
    assert night_phase(time(22, 0), same) == DAY and same.wind_down_start() is None


def test_display_brightness_by_phase(tmp_path):
    from app.display import PreviewOutput
    cfg = NightSettings(start=time(22, 0), end=time(6, 30), wind_down_minutes=60, dim_brightness=8)
    out = PreviewOutput(tmp_path / "d.png")
    clock = [datetime(2026, 11, 9, 12, 0)]
    state = [State.IDLE]
    loop = DisplayLoop(out, lambda: DisplayView(clock[0], status(state[0])), lambda: cfg)

    def level_at(hour, minute=0):
        clock[0] = clock[0].replace(hour=hour, minute=minute)
        loop.tick()
        return out.brightness

    assert level_at(12) == 100
    assert level_at(21, 30) == 8
    assert level_at(23) == 0
    state[0] = State.RINGING
    assert level_at(23) == 100
    state[0] = State.IDLE
    assert level_at(23) == 0
    loop.wake()
    assert level_at(23) == 100  # a button press lights it briefly


def test_screen_brightens_before_morning_alarm(tmp_path):
    from app.display import PreviewOutput, wake_up_level
    cfg = NightSettings(start=time(22, 0), end=time(7, 30), dim_brightness=8, wake_up_minutes=30)
    alarm = datetime(2026, 11, 10, 7, 0)
    assert wake_up_level(datetime(2026, 11, 10, 6, 29), alarm, cfg) is None
    assert wake_up_level(datetime(2026, 11, 10, 6, 30), alarm, cfg) == 8
    assert wake_up_level(datetime(2026, 11, 10, 6, 45), alarm, cfg) == 54
    assert wake_up_level(datetime(2026, 11, 10, 7, 0), alarm, cfg) == 100
    assert wake_up_level(datetime(2026, 11, 10, 6, 45), alarm, NightSettings(wake_up_minutes=0)) is None

    out = PreviewOutput(tmp_path / "d.png")
    clock = [datetime(2026, 11, 10, 6, 0)]
    paused = [False]
    loop = DisplayLoop(out, lambda: DisplayView(clock[0], status(State.IDLE), next_alarm=(alarm, "Wake"),
                                                alarms_paused=paused[0]), lambda: cfg)

    def level_at(minute):
        clock[0] = clock[0].replace(hour=6, minute=minute)
        loop.tick()
        return out.brightness

    assert level_at(0) == 0  # still night
    assert level_at(30) == 8
    assert level_at(45) == 54
    paused[0] = True
    assert level_at(45) == 0  # alarms paused: no wake-up


def _weather(**kw):
    from app.weather import Weather
    base = dict(location="Leeds, GB", temperature=12.6, code=61, is_day=True, high=14.2, low=5.8,
                rain_chance=70, fetched_at=NOW)
    base.update(kw)
    return Weather(**base)


def test_render_weather_screens():
    for name, w in [("weather_rain", _weather()), ("weather_sun", _weather(code=0, rain_chance=0)),
                    ("weather_partly_night", _weather(code=2, is_day=False)), ("weather_snow", _weather(code=73)),
                    ("weather_storm", _weather(code=95)), ("weather_fog", _weather(code=45)),
                    ("weather_stale", _weather(fetched_at=NOW - timedelta(hours=3)))]:
        save(name, DisplayView(NOW, status(State.IDLE), weather_location="Leeds, GB", weather=w, screen=WEATHER))
    save("weather_unavailable", DisplayView(NOW, status(State.IDLE), weather_location="Leeds, GB", screen=WEATHER))


def test_screens_rotate_and_button_a_skips(tmp_path, monkeypatch):
    import app.display as display
    from app.display import PreviewOutput
    clock = [1000.0]
    monkeypatch.setattr(display._time, "monotonic", lambda: clock[0])
    state = [State.IDLE]
    location = ["Leeds, GB"]
    loop = DisplayLoop(PreviewOutput(tmp_path / "d.png"),
                       lambda: DisplayView(NOW, status(state[0]), weather_location=location[0], weather=_weather()),
                       lambda: NightSettings(enabled=False))
    seen = []
    real_render = display.render
    monkeypatch.setattr(display, "render", lambda view: (seen.append(view.screen), real_render(view))[1])

    def screen_after(seconds):
        clock[0] += seconds
        loop.tick()
        return seen[-1]

    assert screen_after(0) == CLOCK
    assert screen_after(19) == CLOCK
    assert screen_after(1) == WEATHER
    assert screen_after(10) == CLOCK
    loop.next_view()  # button A
    assert screen_after(0) == WEATHER
    state[0] = State.RINGING
    assert screen_after(0) == CLOCK  # alarms take over (ringing screen), rotation resets
    state[0] = State.IDLE
    location[0] = None
    loop.next_view()
    assert screen_after(30) == CLOCK  # no location: clock only


def test_button_a_first_press_only_lights_a_dark_screen(tmp_path, monkeypatch):
    import app.display as display
    from app.display import PreviewOutput
    clock = [1000.0]
    monkeypatch.setattr(display._time, "monotonic", lambda: clock[0])
    out = PreviewOutput(tmp_path / "d.png")
    night = NightSettings(start=time(0, 0), end=time(23, 59), wind_down_minutes=0)
    loop = DisplayLoop(out, lambda: DisplayView(datetime(2026, 11, 9, 12, 0), status(State.IDLE),
                                                weather_location="Leeds, GB", weather=_weather()), lambda: night)
    loop.tick()
    assert out.brightness == 0
    loop.next_view()
    loop.tick()
    assert out.brightness == 100 and loop._screen == CLOCK  # lit, but still the clock
    loop.next_view()
    loop.tick()
    assert loop._screen == WEATHER
