"""Renders every screen; PNGs land in data/test-screens/ for a visual check."""
from datetime import datetime, time, timedelta
from pathlib import Path

from PIL import Image

from app.alarm_runner import State, Status
from app.display import DAY, NIGHT, WIND_DOWN, DisplayLoop, DisplayView, NightSettings, night_phase, render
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
