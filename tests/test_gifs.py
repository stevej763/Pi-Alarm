import io
from datetime import datetime, time

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.config import Settings
from app.gifs import MAX_FRAMES, MIN_FRAME_MS, Giphy, GifError, fit_frames, load_frames
from app.main import create_app
from app.services import Services

from .fakes import FakeFallback, FakeSpotify, FakeVolume


def gif_bytes(size=(100, 50), colours=((255, 0, 0), (0, 255, 0), (0, 0, 255)), duration=80) -> bytes:
    frames = [Image.new("RGB", size, c) for c in colours]
    buf = io.BytesIO()
    frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:], duration=duration, loop=0)
    return buf.getvalue()


SEARCH = {"data": [
    {"id": "abc123", "title": "Sunrise", "images": {"fixed_width_small": {"url": "https://media.giphy.com/a/s.gif"}}},
    {"id": "nopreview", "title": "Broken", "images": {}},
]}


class FakeGiphyApi:
    def __init__(self):
        self.calls = []

    def get(self, path, params):
        self.calls.append((path, params))
        if path == "search":
            return SEARCH
        return {"data": {"id": path, "title": f"GIF {path}",
                         "images": {"downsized_medium": {"url": f"https://media.giphy.com/{path}.gif"}}}}

    def download(self, url):
        return gif_bytes()


def test_fit_frames_letterboxes_and_keeps_timing():
    frames = fit_frames(gif_bytes())
    assert len(frames) == 3
    img, duration = frames[0]
    assert img.size == (240, 240) and duration == 80
    assert img.getpixel((120, 120)) == (255, 0, 0)
    assert img.getpixel((120, 5)) == (0, 0, 0)  # black bar above a wide GIF


def test_fit_frames_caps_frame_count_and_speed():
    many = fit_frames(gif_bytes(colours=[(i, i, i) for i in range(0, 250, 1)], duration=20))
    assert len(many) <= MAX_FRAMES
    assert all(d >= MIN_FRAME_MS for _, d in many)
    with pytest.raises(GifError):
        fit_frames(b"not a gif")


def test_giphy_search_and_key_required():
    api = FakeGiphyApi()
    results = Giphy("key", api.get, api.download).search("sunrise")
    assert [r.id for r in results] == ["abc123"]
    assert "rating" not in api.calls[0][1] and api.calls[0][1]["api_key"] == "key"
    with pytest.raises(GifError, match="API key"):
        Giphy("", api.get, api.download).search("x")


def test_fetch_picks_smallest_rendition_that_fills_the_screen():
    from app.gifs import _pick_rendition

    def r(name, w, h, size):
        return {"url": f"https://media.giphy.com/{name}.gif", "width": str(w), "height": str(h), "size": str(size)}
    images = {"fixed_width": r("fw", 200, 112, 300_000), "fixed_height": r("fh", 356, 200, 500_000),
              "downsized_medium": r("dm", 480, 270, 4_000_000), "original": r("o", 480, 270, 6_000_000)}
    assert _pick_rendition(images).endswith("/fw.gif")
    images["fixed_width"] = r("fw", 100, 56, 50_000)  # too small to fill the screen
    assert _pick_rendition(images).endswith("/fh.gif")
    assert _pick_rendition({"original": {"url": "https://media.giphy.com/o.gif"}}).endswith("/o.gif")  # no sizes
    assert _pick_rendition({}) is None


def test_download_only_from_giphy():
    from app.gifs import _download
    with pytest.raises(GifError):
        _download("http://169.254.169.254/latest/meta-data")


@pytest.fixture
def client(tmp_path):
    api = FakeGiphyApi()
    svc = Services(Settings(data_dir=tmp_path), spotify=FakeSpotify(), volume=FakeVolume(), fallback=FakeFallback(),
                   use_hardware=False, giphy=lambda key: Giphy(key, api.get, api.download))
    with TestClient(create_app(svc)) as c:
        c.svc, c.api = svc, api
        yield c


def test_gifs_page_search_add_play_and_remove(client):
    api = client.api
    page = client.get("/gifs").text
    assert "developers.giphy.com" in page and "Search GIPHY" not in page  # no key yet

    client.post("/gifs/key", data={"api_key": "secret"})
    page = client.get("/gifs", params={"q": "sunrise"}).text
    assert "https://media.giphy.com/a/s.gif" in page and "Powered by GIPHY" in page

    r = client.post("/gifs/add", data={"giphy_id": "abc123", "q": "sunrise"}, follow_redirects=False)
    assert "Added" in r.headers["location"]
    client.post("/gifs/add", data={"giphy_id": "abc123"})  # adding twice keeps one copy
    [gif] = client.svc.gifs.all()
    assert client.get(f"/gifs/{gif.id}/image").status_code == 200
    assert "Added</button>" in client.get("/gifs", params={"q": "sunrise"}).text
    assert sum(path == "search" for path, _ in api.calls) == 1  # reloading after add reuses the search

    frames = client.svc.gifs.random_frames()
    assert len(frames) == 3 and frames[0][0].size == (240, 240)
    assert client.svc.build_view().gifs_available

    client.post(f"/gifs/{gif.id}/delete")
    assert client.svc.gifs.all() == [] and client.svc.gifs.random_frames() is None
    assert not client.svc.gifs.path(gif).exists()


def test_display_plays_gif_turn_in_daytime_only(tmp_path, monkeypatch):
    import app.display as display
    from app.alarm_runner import State, Status
    from app.display import CLOCK, GIF, DisplayLoop, DisplayView, NightSettings, PreviewOutput

    clock = [1000.0]
    monkeypatch.setattr(display._time, "monotonic", lambda: clock[0])
    frames = fit_frames(gif_bytes())
    now = [datetime(2026, 11, 9, 12, 0)]
    st = Status(State.IDLE, None, None, None, False, 50, 0.0)
    out = PreviewOutput(tmp_path / "d.png")
    shown = []
    out.show = lambda img: shown.append(img.getpixel((120, 120)))
    loop = DisplayLoop(out, lambda: DisplayView(now[0], st, gifs_available=True),
                       lambda: NightSettings(start=time(22, 0), end=time(6, 0)), lambda: frames,
                       background_loading=False)

    def after(seconds):
        clock[0] += seconds
        loop.tick()
        return loop._screen

    assert after(0) == CLOCK
    assert after(20) == GIF and shown[-1] == (255, 0, 0)
    assert after(0.09) == GIF and shown[-1] == (0, 255, 0)  # next frame after its 80 ms
    assert 0 < loop._next_wait <= 0.08
    assert after(10) == CLOCK
    now[0] = datetime(2026, 11, 9, 23, 0)  # night: no GIF turn
    assert after(20) == CLOCK


def test_gif_playback_rebuilds_view_about_once_a_second_and_uses_prepared_frames(tmp_path, monkeypatch):
    import app.display as display
    from app.alarm_runner import State, Status
    from app.display import GIF, DisplayLoop, DisplayView, NightSettings

    clock = [1000.0]
    monkeypatch.setattr(display._time, "monotonic", lambda: clock[0])
    frames = fit_frames(gif_bytes())
    builds = []

    def build_view():
        builds.append(clock[0])
        return DisplayView(datetime(2026, 11, 9, 12, 0), Status(State.IDLE, None, None, None, False, 50, 0.0),
                           gifs_available=True)

    class Output:
        def __init__(self):
            self.prepared_shown, self.plain_shown, self.brightness = [], [], None

        def prepare(self, img):
            return bytes(img.getpixel((120, 120)))

        def show_prepared(self, data):
            self.prepared_shown.append(data)

        def show(self, img):
            self.plain_shown.append(img)

        def set_brightness(self, pct):
            self.brightness = pct

    out = Output()
    loop = DisplayLoop(out, build_view, lambda: NightSettings(enabled=False), lambda: frames,
                       background_loading=False)
    loop.tick()
    clock[0] += 20
    loop.tick()
    assert loop._screen == GIF
    builds.clear()
    for _ in range(50):  # 50 frames over 2 seconds
        clock[0] += 0.04
        loop.tick()
    assert len(builds) <= 3
    assert out.prepared_shown[-1] in {bytes(c) for c in ((255, 0, 0), (0, 255, 0), (0, 0, 255))}
    assert len(out.plain_shown) == 1  # only the clock, before the GIF
    assert loop.last_frame_png.startswith(b"\x89PNG")  # web preview still works
    loop.refresh()  # e.g. alarm rang: the view is rebuilt straight away
    clock[0] += 0.01
    loop.tick()
    assert len(builds) <= 4 and builds[-1] == clock[0]


def test_st7789_prepare_matches_library_and_falls_back():
    from app.display import ST7789Output

    class FakeDisp:  # the parts of st7789 1.0.1 we rely on
        _rotation = 90

        def __init__(self, as_list=False):
            self.sent, self.as_list = [], as_list

        def image_to_data(self, image, rotation):  # 1.0.1 returns bytes; older versions a list
            assert rotation == 90
            return [1, 2] * (240 * 240) if self.as_list else bytes([1, 2]) * (240 * 240)

        def set_window(self):
            self.sent.append("window")

        def data(self, chunk):
            assert isinstance(chunk, bytes)
            self.sent.append(len(chunk))

    out = ST7789Output.__new__(ST7789Output)  # skip the hardware set-up
    for as_list in (False, True):
        out.disp, out._prepare_broken = FakeDisp(as_list), False
        data = out.prepare(Image.new("RGB", (240, 240)))
        assert data == bytes([1, 2]) * (240 * 240)
        out.show_prepared(data)
        assert out.disp.sent[0] == "window" and sum(out.disp.sent[1:]) == len(data)

    class OldDisp:
        pass
    out.disp, out._prepare_broken = OldDisp(), False  # a library without these internals
    assert out.prepare(Image.new("RGB", (240, 240))) is None and out._prepare_broken
