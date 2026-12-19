"""240x240 screen for the Pirate Audio: renders with Pillow, outputs to the ST7789 or a PNG preview."""
from __future__ import annotations

import io
import logging
import math
import threading
import time as _time
from dataclasses import dataclass
from datetime import datetime, time
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFont

from .alarm_runner import State, Status
from .models import Track
from .weather import Weather

log = logging.getLogger(__name__)

SIZE = 240
BG = (14, 16, 22)
TEXT = (244, 239, 230)
DIM = (128, 134, 145)
ACCENT = (255, 179, 71)
ERROR = (255, 107, 107)
SKY = (120, 180, 255)

CLOCK, WEATHER, GIF = "clock", "weather", "gif"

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
    weather_location: Optional[str] = None  # set when a location is configured: adds the weather screen
    weather: Optional[Weather] = None
    gifs_available: bool = False  # adds a random-GIF turn to the rotation (daytime only)
    screen: str = CLOCK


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
    elif view.screen == WEATHER and not view.show_volume:
        _render_weather(img, draw, view)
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


def _render_weather(img: Image.Image, draw: ImageDraw.ImageDraw, view: DisplayView) -> None:
    w = view.weather
    _center(draw, 14, (w.location if w else view.weather_location) or "Weather", font(15), DIM)
    if w is None:
        _center(draw, 96, "Weather unavailable", font(18, bold=True), DIM)
        _center(draw, SIZE - 30, f"{view.now:%H:%M}", font(16, bold=True), DIM)
        return
    _draw_weather_icon(draw, w.icon, w.is_day, (22, 44, 112, 124))
    temp = f"{round(w.temperature)}°"
    tf = font(60, bold=True)
    tx = 120 + (110 - draw.textlength(temp, font=tf)) / 2
    draw.text((tx, 46), temp, font=tf, fill=TEXT)
    _center(draw, 136, w.description, font(19, bold=True), TEXT)
    _center(draw, 166, f"High {round(w.high)}°   Low {round(w.low)}°", font(16), DIM)
    if w.rain_chance is not None:
        _center(draw, 190, f"Chance of rain {w.rain_chance}%", font(15), SKY)
    age_min = (view.now - w.fetched_at).total_seconds() / 60
    footer = f"{view.now:%H:%M}" if age_min < 90 else f"{view.now:%H:%M} · updated {w.fetched_at:%H:%M}"
    _center(draw, SIZE - 24, footer, font(14, bold=True), DIM)


def _draw_weather_icon(draw: ImageDraw.ImageDraw, kind: str, is_day: bool, box: Tuple[int, int, int, int]) -> None:
    """Simple vector weather icons drawn into `box` (x0, y0, x1, y1)."""
    x0, y0, x1, y1 = box
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    sun, cloud, dark = ACCENT, (205, 210, 220), (130, 136, 150)

    def draw_sun(x, y, r):
        if is_day:
            for i in range(8):
                a = i * math.pi / 4
                draw.line((x + math.cos(a) * (r + 6), y + math.sin(a) * (r + 6),
                           x + math.cos(a) * (r + 14), y + math.sin(a) * (r + 14)), fill=sun, width=4)
            draw.ellipse((x - r, y - r, x + r, y + r), fill=sun)
        else:  # moon: a disc with a bite taken out
            draw.ellipse((x - r, y - r, x + r, y + r), fill=(230, 225, 200))
            draw.ellipse((x - r + 10, y - r - 6, x + r + 10, y + r - 6), fill=BG)

    def draw_cloud(x, y, colour):
        draw.ellipse((x - 38, y - 6, x - 6, y + 22), fill=colour)
        draw.ellipse((x - 20, y - 26, x + 18, y + 12), fill=colour)
        draw.ellipse((x + 4, y - 10, x + 36, y + 22), fill=colour)
        draw.rectangle((x - 22, y + 4, x + 20, y + 22), fill=colour)

    if kind == "sun":
        draw_sun(cx, cy, 22)
    elif kind == "partly":
        draw_sun(cx + 14, cy - 14, 16)
        draw_cloud(cx - 4, cy + 10, cloud)
    elif kind == "cloud":
        draw_cloud(cx, cy, cloud)
    elif kind == "fog":
        for i, dy in enumerate((-18, -4, 10, 24)):
            inset = 6 if i % 2 else 0
            draw.line((x0 + 8 + inset, cy + dy, x1 - 8 - inset, cy + dy), fill=cloud, width=6)
    else:  # rain, snow, storm: a darker cloud with something falling
        draw_cloud(cx, cy - 10, dark if kind != "snow" else cloud)
        if kind == "rain":
            for dx in (-18, 0, 18):
                draw.line((cx + dx, cy + 20, cx + dx - 6, cy + 36), fill=SKY, width=4)
        elif kind == "snow":
            for dx, dy in ((-18, 24), (0, 34), (18, 24)):
                draw.ellipse((cx + dx - 4, cy + dy - 4, cx + dx + 4, cy + dy + 4), fill=TEXT)
        else:
            draw.polygon([(cx + 4, cy + 12), (cx - 10, cy + 30), (cx, cy + 30), (cx - 6, cy + 44),
                          (cx + 12, cy + 24), (cx + 2, cy + 24)], fill=ACCENT)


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
        self._prepare_broken = False

    def show(self, img: Image.Image) -> None:
        self.disp.display(img)

    def prepare(self, img: Image.Image) -> Optional[bytes]:
        """Convert a frame to the panel's RGB565 bytes ahead of time (done once per GIF, off the display thread).

        Uses the st7789 library's own conversion, so the result matches what display() would send. Returns None
        (and show() is used instead) if this version of the library doesn't work that way.
        """
        if self._prepare_broken:
            return None
        try:
            rotation = getattr(self.disp, "_rotation")
            data = bytes(self.disp.image_to_data(img, rotation))  # 1.0.x returns bytes; older versions a list
            if len(data) != SIZE * SIZE * 2:
                raise ValueError(f"unexpected frame size {len(data)}")
            return data
        except Exception:
            log.warning("Can't pre-convert frames with this st7789 library; GIFs will be converted as they play",
                        exc_info=True)
            self._prepare_broken = True
            return None

    def show_prepared(self, data: bytes) -> None:
        # Same as st7789's display(), minus the per-frame conversion.
        self.disp.set_window()
        for i in range(0, len(data), 4096):
            self.disp.data(data[i:i + 4096])

    def set_brightness(self, pct: int) -> None:
        self.backlight.value = max(0.0, min(1.0, pct / 100))

    def close(self) -> None:
        self.backlight.value = 0
        self.backlight.close()


class DisplayLoop:
    """Redraws the screen about once a second, or at the GIF's frame rate while a GIF is playing.

    The view (alarm state, settings, weather...) is rebuilt at most once a second, or straight away after
    refresh(). Between those, GIF frames are just sent to the screen, already converted by a background thread.
    """

    WAKE_SECONDS = 10
    VOLUME_OVERLAY_SECONDS = 2.5
    VIEW_SECONDS = 1.0  # how often the view is rebuilt while a GIF plays
    SCREEN_SECONDS = {CLOCK: 20, WEATHER: 10, GIF: 10}  # how long each idle screen shows before rotating

    def __init__(self, output, build_view: Callable[[], DisplayView], night: Callable[[], NightSettings],
                 gif_frames: Callable[[], Optional[List[Tuple[Image.Image, int]]]] = lambda: None,
                 background_loading: bool = True):
        self.output = output
        self.build_view = build_view
        self.night = night  # read every view rebuild, so Settings changes apply straight away
        self.gif_frames = gif_frames
        self.background_loading = background_loading
        self._wake_until = 0.0
        self._kick = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._tick_lock = threading.Lock()
        self._last_brightness: Optional[int] = None
        self._last_reason: Optional[str] = None
        # What's on screen: the image (for the web preview) and its raw pixels (to skip unchanged frames).
        self._last_img: Optional[Image.Image] = None
        self._last_raw: bytes = b""
        self._png_cache: Tuple[Optional[Image.Image], bytes] = (None, b"")
        # Screen rotation
        self._screen = CLOCK
        self._screen_since = _time.monotonic()
        self._skip = False
        self._dirty = True  # rebuild the view on the next tick
        self._view: Optional[DisplayView] = None
        self._view_at = 0.0
        self._next_wait: Optional[float] = None  # seconds until the next GIF frame
        # GIFs: the one playing, and the next one, loaded and converted in the background.
        self._gif: Optional[list] = None  # [(image, prepared bytes or None, duration ms)]
        self._gif_total = 0
        self._ready_gif: Optional[list] = None
        self._loading = False
        self._gif_lock = threading.Lock()

    @property
    def last_frame_png(self) -> bytes:
        """PNG of what's on screen, for the web preview (encoded only when asked for)."""
        img = self._last_img
        if img is None:
            return b""
        cached_img, png = self._png_cache
        if cached_img is not img:
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            png = buf.getvalue()
            self._png_cache = (img, png)
        return png

    def wake(self) -> None:
        self._wake_until = _time.monotonic() + self.WAKE_SECONDS
        self.refresh()

    def refresh(self) -> None:
        self._dirty = True
        self._kick.set()

    def next_view(self) -> None:
        """Button A while idle: show the next screen. If the screen was dark, the first press only lights it."""
        was_dark = self._last_brightness == 0 and _time.monotonic() >= self._wake_until
        if not was_dark:
            self._skip = True
        self.wake()

    # --- screen rotation ------------------------------------------------------------
    def _screens(self, view: DisplayView) -> list:
        screens = [CLOCK] + ([WEATHER] if view.weather_location else [])
        if view.gifs_available and night_phase(view.now.time(), self.night()) == DAY:
            screens.append(GIF)
        return screens

    def _choose_screen(self, view: DisplayView) -> str:
        now = _time.monotonic()
        screens = self._screens(view)
        if GIF in screens:
            self._preload_gif()
        else:
            self._ready_gif = None  # GIFs removed, or it's night: don't hold one in memory
        if view.status.state != State.IDLE or self._screen not in screens:
            self._screen, self._screen_since, self._skip = CLOCK, now, False
        elif self._skip or now - self._screen_since >= self.SCREEN_SECONDS.get(self._screen, 20):
            self._screen = screens[(screens.index(self._screen) + 1) % len(screens)]
            self._screen_since, self._skip = now, False
            if self._screen == GIF:
                with self._gif_lock:
                    self._gif, self._ready_gif = self._ready_gif, None
                if self._gif:
                    self._gif_total = sum(d for _, _, d in self._gif)
                    self._preload_gif()  # get the next one ready
                else:  # still loading (or failed): skip the GIF turn this time
                    self._screen = screens[(screens.index(GIF) + 1) % len(screens)]
        if self._screen != GIF:
            self._gif = None
        return self._screen

    # --- GIF loading ----------------------------------------------------------------
    def _preload_gif(self) -> None:
        with self._gif_lock:
            if self._ready_gif is not None or self._loading:
                return
            self._loading = True
        if self.background_loading:
            threading.Thread(target=self._load_gif, name="gif-loader", daemon=True).start()
        else:
            self._load_gif()

    def _load_gif(self) -> None:
        try:
            frames = self.gif_frames()
            prepare = getattr(self.output, "prepare", None)
            gif = [(img, prepare(img) if prepare else None, d) for img, d in frames] if frames else None
            with self._gif_lock:
                self._ready_gif = gif
        except Exception:
            log.exception("Could not prepare GIF")
        finally:
            self._loading = False

    def _gif_frame(self) -> Tuple[Image.Image, Optional[bytes], float]:
        """The frame due now (image, prepared bytes) and seconds until the next one."""
        t = ((_time.monotonic() - self._screen_since) * 1000) % self._gif_total
        for img, prepared, duration in self._gif:
            if t < duration:
                return img, prepared, (duration - t) / 1000
            t -= duration
        img, prepared, _ = self._gif[-1]
        return img, prepared, 0.05

    # --- drawing --------------------------------------------------------------------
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
        now = _time.monotonic()
        playing_gif = self._screen == GIF and self._gif
        if self._dirty or self._view is None or not playing_gif or now - self._view_at >= self.VIEW_SECONDS:
            self._dirty = False
            view = self.build_view()
            view.screen = self._choose_screen(view)
            view.show_volume = now - view.status.volume_changed_at < self.VOLUME_OVERLAY_SECONDS
            self._view, self._view_at = view, now
            self._apply_brightness(view)
        view = self._view

        if view.screen == GIF and self._gif and not view.show_volume:
            img, prepared, self._next_wait = self._gif_frame()
            if img is not self._last_img:
                self._show(img, prepared)
            return
        self._next_wait = None
        img = render(view)
        raw = img.tobytes()
        if raw != self._last_raw:  # cheap: compare pixels rather than re-encoding a PNG every second
            self._show(img, None)
            self._last_raw = raw

    def _show(self, img: Image.Image, prepared: Optional[bytes]) -> None:
        if prepared is not None:
            self.output.show_prepared(prepared)
        else:
            self.output.show(img)
        self._last_img = img
        self._last_raw = b""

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
            wait = self._next_wait  # next GIF frame, or else tick on the second
            self._kick.wait(timeout=max(0.005, wait) if wait is not None else 1.0 - (_time.time() % 1.0) + 0.02)
            self._kick.clear()
