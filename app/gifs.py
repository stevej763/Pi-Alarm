"""GIFs for the screen: search GIPHY, save chosen GIFs resized for the 240x240 display, pick one at random."""
from __future__ import annotations

import io
import json
import logging
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from PIL import Image, ImageSequence
from sqlmodel import select

from .db import Database
from .models import SavedGif

log = logging.getLogger(__name__)

API_URL = "https://api.giphy.com/v1/gifs"
SCREEN = 240
MAX_DOWNLOAD_BYTES = 10 * 1024 * 1024
MAX_FRAMES = 120  # longer GIFs keep every n-th frame (with longer delays) to bound memory on the Pi
MIN_FRAME_MS = 50  # browsers treat tiny delays as 100 ms; we cap at 20 fps, about what the SPI screen manages
MIN_SOURCE_SIDE = 200  # a rendition whose longer side is at least this needs at most a slight upscale
SEARCH_CACHE_SECONDS = 600

Frames = List[Tuple[Image.Image, int]]  # (240x240 RGB frame, duration in ms)


class GifError(Exception):
    pass


@dataclass(frozen=True)
class GifResult:
    id: str
    title: str
    preview_url: str


def _giphy_get(path: str, params: dict) -> dict:
    url = f"{API_URL}/{path}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": "radio-alarm"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.load(resp)


def _download(url: str) -> bytes:
    host = urllib.parse.urlparse(url).hostname or ""
    if not (host == "giphy.com" or host.endswith(".giphy.com")):  # only fetch GIPHY's own media
        raise GifError("Unexpected GIF address")
    req = urllib.request.Request(url, headers={"User-Agent": "radio-alarm"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = resp.read(MAX_DOWNLOAD_BYTES + 1)
    if len(data) > MAX_DOWNLOAD_BYTES:
        raise GifError("GIF is too large")
    return data


class Giphy:
    def __init__(self, api_key: str, get: Callable[[str, dict], dict] = _giphy_get,
                 download: Callable[[str], bytes] = _download):
        self.api_key = api_key
        self._get = get
        self._download = download

    def _call(self, path: str, params: dict) -> dict:
        if not self.api_key:
            raise GifError("Add a GIPHY API key first")
        try:
            return self._get(path, {"api_key": self.api_key, **params})
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise GifError("GIPHY rejected the API key") from e
            if e.code == 429:
                raise GifError("GIPHY's hourly search limit was reached; try again later") from e
            raise GifError(f"GIPHY error {e.code}") from e
        except Exception as e:
            raise GifError(f"Couldn't reach GIPHY: {e}") from e

    def search(self, query: str, limit: int = 24) -> List[GifResult]:
        data = self._call("search", {"q": query, "limit": limit, "lang": "en"})
        results = []
        for item in data.get("data", []):
            images = item.get("images", {})
            preview = (images.get("fixed_width_small") or images.get("fixed_width") or {}).get("url")
            if item.get("id") and preview:
                results.append(GifResult(item["id"], item.get("title") or "GIF", preview))
        return results

    def fetch(self, gif_id: str) -> Tuple[str, bytes]:
        """(title, GIF bytes) for a GIPHY id, at a size close to the screen's."""
        item = self._call(urllib.parse.quote(gif_id, safe=""), {}).get("data") or {}
        url = _pick_rendition(item.get("images", {}))
        if not url:
            raise GifError("GIPHY returned no image for that GIF")
        return item.get("title") or "GIF", self._download(url)


def _pick_rendition(images: dict) -> Optional[str]:
    """URL of the smallest file that still fills the screen: GIPHY's larger renditions run to several MB,
    which are slow to download and decode on a Pi only to be shrunk to 240x240."""
    keys = ("fixed_width", "fixed_height", "downsized", "downsized_medium", "original")
    sized = []
    for key in keys:
        img = images.get(key) or {}
        try:
            w, h, size = int(img["width"]), int(img["height"]), int(img["size"])
        except (KeyError, TypeError, ValueError):
            continue
        if img.get("url") and max(w, h) >= MIN_SOURCE_SIDE:
            sized.append((size, img["url"]))
    if sized:
        return min(sized)[1]
    for key in ("downsized", "downsized_medium", "fixed_width", "original"):  # no sizes given: guess
        url = (images.get(key) or {}).get("url")
        if url:
            return url
    return None


def fit_frames(data: bytes) -> Frames:
    """Decode a GIF and fit every frame inside the square screen with black bars."""
    try:
        src = Image.open(io.BytesIO(data))
        frames: Frames = []
        for frame in ImageSequence.Iterator(src):
            rgba = frame.convert("RGBA")  # Pillow composites each frame, so this is the full picture
            scale = min(SCREEN / rgba.width, SCREEN / rgba.height)
            size = (max(1, round(rgba.width * scale)), max(1, round(rgba.height * scale)))
            canvas = Image.new("RGB", (SCREEN, SCREEN), (0, 0, 0))
            fitted = rgba.resize(size, Image.BILINEAR)  # GIFs are low-res; cheap is fine
            canvas.paste(fitted, ((SCREEN - size[0]) // 2, (SCREEN - size[1]) // 2), fitted)  # alpha as mask
            duration = int(frame.info.get("duration") or 100)
            frames.append((canvas, duration if duration >= 20 else 100))
    except Exception as e:
        raise GifError("That file isn't a GIF Pillow can read") from e
    if not frames:
        raise GifError("GIF has no frames")
    if len(frames) > MAX_FRAMES:
        step = -(-len(frames) // MAX_FRAMES)  # ceil
        frames = [(frames[i][0], sum(d for _, d in frames[i:i + step])) for i in range(0, len(frames), step)]
    return [(img, max(MIN_FRAME_MS, d)) for img, d in frames]


def save_frames(frames: Frames, path: Path) -> None:
    # Pillow's default palette reduction (median cut) is ~10x slower and was most of the time it took to add a GIF
    first, *rest = [img.quantize(method=Image.Quantize.FASTOCTREE) for img, _ in frames]
    first.save(path, save_all=True, append_images=rest, duration=[d for _, d in frames], loop=0, disposal=1)


def load_frames(path: Path) -> Frames:
    src = Image.open(path)
    return [(frame.convert("RGB"), int(frame.info.get("duration") or 100)) for frame in ImageSequence.Iterator(src)]


class GifLibrary:
    def __init__(self, db: Database, directory: Path, giphy: Callable[[], Giphy]):
        self.db = db
        self.dir = directory.resolve()
        self.dir.mkdir(parents=True, exist_ok=True)
        self.giphy = giphy  # built on demand so a changed API key applies straight away
        self._last_played: Optional[int] = None
        self._searches: dict = {}  # query -> (time, results); adding a GIF reloads the page and repeats the search

    def all(self) -> List[SavedGif]:
        with self.db.session() as s:
            return list(s.exec(select(SavedGif).order_by(SavedGif.id.desc())))

    def count(self) -> int:
        with self.db.session() as s:
            return len(list(s.exec(select(SavedGif.id))))

    def get(self, gif_id: int) -> Optional[SavedGif]:
        with self.db.session() as s:
            return s.get(SavedGif, gif_id)

    def path(self, gif: SavedGif) -> Path:
        return self.dir / gif.filename

    def search(self, query: str) -> List[GifResult]:
        now = time.monotonic()
        self._searches = {q: v for q, v in self._searches.items() if now - v[0] < SEARCH_CACHE_SECONDS}
        if query not in self._searches:
            self._searches[query] = (now, self.giphy().search(query))
        return self._searches[query][1]

    def add(self, giphy_id: str) -> SavedGif:
        with self.db.session() as s:
            existing = s.exec(select(SavedGif).where(SavedGif.giphy_id == giphy_id)).first()
        if existing:
            return existing
        title, data = self.giphy().fetch(giphy_id)
        frames = fit_frames(data)
        filename = "".join(c for c in giphy_id if c.isalnum())[:40] + ".gif"
        save_frames(frames, self.dir / filename)
        gif = SavedGif(giphy_id=giphy_id, title=title[:120], filename=filename, frames=len(frames))
        with self.db.session() as s:
            s.add(gif)
            s.commit()
            s.refresh(gif)
        return gif

    def remove(self, gif_id: int) -> None:
        with self.db.session() as s:
            gif = s.get(SavedGif, gif_id)
            if not gif:
                return
            s.delete(gif)
            s.commit()
        self.path(gif).unlink(missing_ok=True)

    def random_frames(self) -> Optional[Frames]:
        """Frames of a random saved GIF (not the one played last time, when there's a choice)."""
        gifs = [g for g in self.all() if self.path(g).exists()]
        if len(gifs) > 1:
            gifs = [g for g in gifs if g.id != self._last_played]
        if not gifs:
            return None
        gif = random.choice(gifs)
        self._last_played = gif.id
        try:
            return load_frames(self.path(gif))
        except Exception:
            log.exception("Could not load GIF %s", gif.filename)
            return None
