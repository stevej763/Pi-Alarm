"""240x240 screen for the Pirate Audio: renders with Pillow, outputs to the ST7789 or a PNG preview."""
from __future__ import annotations

import io
import logging
import threading
import time as _time
from dataclasses import dataclass
from datetime import datetime, time
from pathlib import Path
from typing import Callable, Optional, Tuple

from PIL import Image, ImageDraw, ImageFont

from .alarm_runner import State, Status
from .models import Track

log = logging.getLogger(__name__)

SIZE = 240
BG = (14, 16, 22)
TEXT = (244, 239, 230)
DIM = (128, 134, 145)
ACCENT = (255, 179, 71)
ERROR = (255, 107, 107)

FONT_CANDIDATES = {
    True: [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/Library/Fonts/Arial Bold.ttf",
    ],
    False: [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/Library/Fonts/Arial.ttf",
    ],
}
_font_cache: dict = {}


def font(size: int, bold: bool = False):
    key = (size, bold)
    if key not in _font_cache:
        for path in FONT_CANDIDATES[bold]:
            if Path(path).exists():
                _font_cache[key] = ImageFont.truetype(path, size)
                break
        else:
            _font_cache[key] = ImageFont.load_default(size=size)
    return _font_cache[key]


@dataclass
class DisplayView:
    now: datetime
    status: Status
    next_alarm: Optional[Tuple[datetime, str]] = None
    alarms_paused: bool = False
    track: Optional[Track] = None
    art: Optional[Image.Image] = None
    show_volume: bool = False


def _fit(draw: ImageDraw.ImageDraw, text: str, fnt, max_width: int) -> str:
    if draw.textlength(text, font=fnt) <= max_width:
        return text
    while text and draw.textlength(text + "…", font=fnt) > max_width:
        text = text[:-1]
    return text + "…"


def _center(draw: ImageDraw.ImageDraw, y: int, text: str, fnt, fill, max_width: int = SIZE - 16) -> None:
    text = _fit(draw, text, fnt, max_width)
    w = draw.textlength(text, font=fnt)
    draw.text(((SIZE - w) / 2, y), text, font=fnt, fill=fill)


def _center_shrink(draw: ImageDraw.ImageDraw, y: int, text: str, size: int, fill, bold: bool = True,
                   max_width: int = SIZE - 16) -> None:
    """Like _center, but shrinks the font until the text fits (for the clock, which must never be cut off)."""
    while size > 12 and draw.textlength(text, font=font(size, bold)) > max_width:
        size -= 2
    _center(draw, y, text, font(size, bold), fill, max_width)


def _corner_labels(draw: ImageDraw.ImageDraw, a: str, b: str, x: str, y: str) -> None:
    """Labels next to the physical buttons: A/B on the left edge, X/Y on the right."""
    f = font(13, bold=True)
    pad = 6
    bottom = SIZE - pad - 14
    draw.text((pad, pad), a, font=f, fill=ACCENT)
    draw.text((pad, bottom), b, font=f, fill=ACCENT)
    draw.text((SIZE - pad - draw.textlength(x, font=f), pad), x, font=f, fill=DIM)
    draw.text((SIZE - pad - draw.textlength(y, font=f), bottom), y, font=f, fill=DIM)


def _volume_bar(draw: ImageDraw.ImageDraw, volume: int) -> None:
    x0, x1, y0 = 40, SIZE - 40, SIZE - 32
    draw.rounded_rectangle((x0, y0, x1, y0 + 10), radius=5, fill=(40, 44, 54))
    filled = x0 + (x1 - x0) * volume / 100
    if filled > x0 + 4:
        draw.rounded_rectangle((x0, y0, filled, y0 + 10), radius=5, fill=ACCENT)
    _center(draw, y0 - 18, f"Volume {volume}%", font(13), DIM)


def _format_next(now: datetime, when: datetime) -> str:
    when = when.replace(tzinfo=None) if when.tzinfo else when
    if when.date() == now.date():
        day = "Today"
    elif (when.date() - now.date()).days == 1:
        day = "Tomorrow"
    else:
        day = when.strftime("%a")
    return f"{day} {when:%H:%M}"


def render(view: DisplayView) -> Image.Image:
    img = Image.new("RGB", (SIZE, SIZE), BG)
    draw = ImageDraw.Draw(img)
    st = view.status

    if st.state == State.RINGING:
        _render_ringing(img, draw, view)
    elif st.state == State.SNOOZED:
        _render_snoozed(draw, view)
    else:
        _render_idle(draw, view)

    if st.error and st.state != State.IDLE:
        msg = "Music unavailable - backup chime" if st.fallback_active else st.error
        _center(draw, SIZE - 52, msg, font(12), ERROR)
    return img


def _render_idle(draw: ImageDraw.ImageDraw, view: DisplayView) -> None:
    _center_shrink(draw, 48, f"{view.now:%H:%M}", 72, TEXT)
    _center(draw, 132, f"{view.now:%A %-d %B}", font(17), DIM)
    if view.show_volume:
        _volume_bar(draw, view.status.volume)
    elif view.alarms_paused:
        _center(draw, 178, "Alarms paused", font(18, bold=True), ERROR)
    elif view.next_alarm:
        when, label = view.next_alarm
        _center(draw, 170, "Next alarm", font(13), DIM)
        _center(draw, 188, _format_next(view.now, when), font(20, bold=True), ACCENT)
    else:
        _center(draw, 178, "No alarms set", font(16), DIM)


def _render_ringing(img: Image.Image, draw: ImageDraw.ImageDraw, view: DisplayView) -> None:
    _corner_labels(draw, "SNOOZE", "STOP", "VOL+", "VOL-")
    art_size = 112
    if view.art is not None:
        art = view.art.convert("RGB").resize((art_size, art_size))
        img.paste(art, ((SIZE - art_size) // 2, 26))
    else:
        x0 = (SIZE - art_size) // 2
        draw.rounded_rectangle((x0, 26, x0 + art_size, 26 + art_size), radius=10, fill=(32, 36, 46))
        _center(draw, 26 + art_size // 2 - 22, f"{view.now:%H:%M}", font(34, bold=True), ACCENT)
    if view.track:
        _center(draw, 148, view.track.title, font(17, bold=True), TEXT, SIZE - 24)
        _center(draw, 170, view.track.artist, font(14), DIM, SIZE - 24)
    else:
        label = view.status.alarm.label if view.status.alarm else "Alarm"
        _center(draw, 152, label, font(18, bold=True), TEXT)
    if view.show_volume:
        _volume_bar(draw, view.status.volume)
    else:
        _center(draw, SIZE - 22, f"{view.now:%H:%M}", font(14, bold=True), DIM, 120)


def _render_snoozed(draw: ImageDraw.ImageDraw, view: DisplayView) -> None:
    _corner_labels(draw, "", "STOP", "", "")
    until = view.status.snooze_until
    _center(draw, 30, f"{view.now:%H:%M}", font(22, bold=True), DIM)
    _center(draw, 70, "Snoozing", font(26, bold=True), TEXT)
    if until:
        remaining = max(0, int((until - view.now).total_seconds()))
        _center_shrink(draw, 108, f"{remaining // 60}:{remaining % 60:02d}", 52, ACCENT)
        _center(draw, 176, f"rings again at {until:%H:%M}", font(15), DIM)


@dataclass(frozen=True)
class NightSettings:
    """Night-time hours: the screen dims for `wind_down_minutes` before `start`, then is off until `end`."""

    enabled: bool = True
    start: time = time(22, 0)
    end: time = time(6, 30)
    wind_down_minutes: int = 60
    dim_brightness: int = 8
    wake_up_minutes: int = 30  # the screen brightens over this long before the next alarm

    def wind_down_start(self) -> Optional[time]:
        """When the wind-down (and its chime) begins, or None if there isn't one."""
        if not self.enabled or self.start == self.end or self.wind_down_minutes <= 0:
            return None
        minutes = (_minutes(self.start) - self.wind_down_minutes) % 1440
        return time(minutes // 60, minutes % 60)


DAY, WIND_DOWN, NIGHT = "day", "wind_down", "night"


def _minutes(t: time) -> int:
    return t.hour * 60 + t.minute


def _within(now: int, start: int, end: int) -> bool:
    """now in [start, end) on a 24-hour clock that may wrap past midnight."""
    return (now - start) % 1440 < (end - start) % 1440


def wake_up_level(now: datetime, next_alarm: Optional[datetime], cfg: NightSettings) -> Optional[int]:
    """Screen level while brightening up to the next alarm (dim -> 100%), or None outside that window."""
    if next_alarm is None or cfg.wake_up_minutes <= 0:
        return None
    if next_alarm.tzinfo is not None:  # scheduler times are tz-aware; `now` is naive local time
        next_alarm = next_alarm.astimezone().replace(tzinfo=None)
    lead = cfg.wake_up_minutes * 60
    remaining = (next_alarm - now).total_seconds()
    if not 0 <= remaining <= lead:
        return None
    progress = 1 - remaining / lead
    return round(cfg.dim_brightness + (100 - cfg.dim_brightness) * progress)


def night_phase(now: time, cfg: NightSettings) -> str:
    if not cfg.enabled or cfg.start == cfg.end:
        return DAY
    m, start, end = _minutes(now), _minutes(cfg.start), _minutes(cfg.end)
    if _within(m, start, end):
        return NIGHT
    wind_down = min(max(cfg.wind_down_minutes, 0), (start - end) % 1440)  # never overlaps the night
    if wind_down and _within(m, start - wind_down, start):
        return WIND_DOWN
    return DAY


# --- outputs -----------------------------------------------------------------

class PreviewOutput:
    """Writes frames to a PNG (development / no hardware)."""

    def __init__(self, path: Path):
        self.path = path
        self.brightness = 100

    def show(self, img: Image.Image) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp.png")
        img.save(tmp)
        tmp.replace(self.path)

    def set_brightness(self, pct: int) -> None:
        self.brightness = pct

    def close(self) -> None:
        pass


class ST7789Output:
    """Pirate Audio LCD: ST7789 on SPI0 CE1, DC on GPIO9, PWM backlight on GPIO13."""

    def __init__(self, backlight_pin: int = 13):
        import st7789  # type: ignore
        from gpiozero import PWMLED  # type: ignore

        # Pin by name: an int makes gpiodevice guess the gpiochip, which can pick the wrong one (EINVAL).
        self.disp = st7789.ST7789(port=0, cs=1, dc="GPIO9", backlight=None, rotation=90,
                                  width=SIZE, height=SIZE, spi_speed_hz=80_000_000)
        if hasattr(self.disp, "begin"):
            self.disp.begin()
        self.backlight = PWMLED(backlight_pin)
        self.backlight.value = 1.0

    def show(self, img: Image.Image) -> None:
        self.disp.display(img)

    def set_brightness(self, pct: int) -> None:
        self.backlight.value = max(0.0, min(1.0, pct / 100))

    def close(self) -> None:
        self.backlight.value = 0
        self.backlight.close()


class DisplayLoop:
    """Redraws the screen about once a second (faster right after a volume change)."""

    WAKE_SECONDS = 10
    VOLUME_OVERLAY_SECONDS = 2.5

    def __init__(self, output, build_view: Callable[[], DisplayView], night: Callable[[], NightSettings]):
        self.output = output
        self.build_view = build_view
        self.night = night  # read every tick, so Settings changes apply straight away
        self._wake_until = 0.0
        self._kick = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_png: bytes = b""
        self._last_brightness: Optional[int] = None
        self._last_reason: Optional[str] = None
        self._tick_lock = threading.Lock()

    @property
    def last_frame_png(self) -> bytes:
        return self._last_png

    def wake(self) -> None:
        self._wake_until = _time.monotonic() + self.WAKE_SECONDS
        self.refresh()

    def refresh(self) -> None:
        self._kick.set()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="display", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._kick.set()
        if self._thread:
            self._thread.join(timeout=2)
        self.output.close()

    def tick(self) -> None:
        with self._tick_lock:
            self._tick()

    def _tick(self) -> None:
        view = self.build_view()
        view.show_volume = _time.monotonic() - view.status.volume_changed_at < self.VOLUME_OVERLAY_SECONDS
        img = render(view)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        png = buf.getvalue()
        if png != self._last_png:
            self.output.show(img)
            self._last_png = png
        self._apply_brightness(view)

    def _apply_brightness(self, view: DisplayView) -> None:
        awake = view.status.state != State.IDLE or _time.monotonic() < self._wake_until
        cfg = self.night()
        reason = "awake" if awake else night_phase(view.now.time(), cfg)
        level = {NIGHT: 0, WIND_DOWN: cfg.dim_brightness}.get(reason, 100)
        if level < 100 and not view.alarms_paused and view.next_alarm:
            ramp = wake_up_level(view.now, view.next_alarm[0], cfg)
            if ramp is not None and ramp > level:
                level, reason = ramp, "wake-up"
        if reason != self._last_reason:  # log phase changes, not every step of the wake-up ramp
            log.info("Screen brightness %d%% (%s)", level, reason)
            self._last_reason = reason
        if level != self._last_brightness:
            self.output.set_brightness(level)
            self._last_brightness = level

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:
                log.exception("Display update failed")
            self._kick.wait(timeout=1.0 - (_time.time() % 1.0) + 0.02)  # tick on the second
            self._kick.clear()
