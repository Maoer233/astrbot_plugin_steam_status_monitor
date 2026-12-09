"""Synthetic R5 budget and lifecycle regressions. No network or sends."""
import asyncio
from io import BytesIO
from pathlib import Path
from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image, ImageChops, ImageDraw, ImageFont

from src.application.services.achievement_monitor import AchievementMonitor, _prepare_icon
from src.presentation.renderers import game_detail, game_end, game_start, presence, rank
from src.presentation.renderers.achievement_blacklist import _fit_text
from src.presentation.renderers.glass_theme import (
    MAX_LINE_CHARS,
    clamp_ratio,
    draw_glass_progress,
    draw_text_clipped,
    load_glass_font,
    truncate_line,
    wrap_lines,
)
from src.shared import fonts, render_images
from src.shared.render_worker import RenderBusyError, _RenderWorker


def _jpeg(path, size, color=(220, 18, 24)):
    with Image.new("RGB", size, color) as image:
        image.save(path, "JPEG")
    return path


@pytest.mark.parametrize("size", [(4096, 1), (1, 4096)])
@pytest.mark.parametrize("renderer", [game_start.render_game_start_image, game_end.render_game_end_image])
def test_classic_notifications_bound_both_extreme_aspects(renderer, tmp_path, monkeypatch, size):
    cover = _jpeg(tmp_path / "cover.jpg", size)
    overlay = _jpeg(tmp_path / "overlay.jpg", size[::-1])
    old_new, old_resize = Image.new, Image.Image.resize

    def guard(dimensions):
        width, height = dimensions
        assert 0 < width <= 1024 and 0 < height <= 192

    def checked_new(mode, dimensions, *args, **kwargs):
        guard(dimensions)
        return old_new(mode, dimensions, *args, **kwargs)

    def checked_resize(self, dimensions, *args, **kwargs):
        guard(dimensions)
        return old_resize(self, dimensions, *args, **kwargs)

    monkeypatch.setattr(Image, "new", checked_new)
    monkeypatch.setattr(Image.Image, "resize", checked_resize)
    args = ("Alice", None, "Steam Game", cover)
    if renderer is game_end.render_game_end_image:
        args += ("2026-12-09 15:30", "Good game", float("inf"))
    image = renderer(*args, horizontal_cover_path=overlay)
    assert image.size == (512, 192)
    red, _, _ = image.getpixel((20, 60))
    assert red > 180


def test_normal_classic_cover_geometry_and_bad_cover_uses_horizontal(tmp_path):
    normal = _jpeg(tmp_path / "cover.jpg", (600, 900))
    bad = tmp_path / "bad.jpg"
    bad.write_bytes(b"not a JPEG")
    horizontal = _jpeg(tmp_path / "header.jpg", (460, 215))
    for renderer, extra in (
        (game_start.render_game_start_image, ()),
        (game_end.render_game_end_image, ("2026-12-09 15:30", "Good game", 1.2)),
    ):
        original = renderer("Alice", None, "Game", normal, *extra)
        assert original.getpixel((127, 70))[0] > 180
        assert original.getpixel((128, 70))[0] < 140
        fallback = renderer("Alice", None, "Game", bad, *extra, horizontal_cover_path=horizontal)
        assert fallback.getpixel((40, 96))[0] > 180


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [(4096, 1), (1, 4096), (460, 215)])
async def test_detail_safe_cover_slot_and_worker(monkeypatch, size):
    cover = Image.new("RGB", size, "red")
    assert game_detail._classic_cover_height(cover, 454) == (212 if size == (460, 215) else 220)
    loop_thread = get_ident()
    original_save = Image.Image.save
    save_threads = []

    def save(image, *args, **kwargs):
        save_threads.append(get_ident())
        return original_save(image, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "save", save)
    monkeypatch.setattr(game_detail, "_download_image", AsyncMock(return_value=cover))
    data = await game_detail.render_game_detail_image({"name": "T" * 4096})
    assert save_threads and loop_thread not in save_threads
    with Image.open(BytesIO(data)) as image:
        assert image.width == 820
        assert image.height < 800


def test_decoder_rejects_invalid_sources_and_cache_replace_is_atomic(tmp_path, monkeypatch):
    dest = _jpeg(tmp_path / "cache.jpg", (16, 12))
    old = dest.read_bytes()
    gif = BytesIO()
    first, second = Image.new("RGB", (13, 17), "red"), Image.new("RGB", (13, 17), "green")
    first.save(gif, "GIF", save_all=True, append_images=[second])
    animated = gif.getvalue()
    assert render_images.cache_image(dest, b"unusable") is None
    assert dest.read_bytes() == old
    with monkeypatch.context() as m:
        def fail_replace(*args):
            raise PermissionError("synthetic replace failure")
        m.setattr(render_images.os, "replace", fail_replace)
        assert render_images.cache_image(dest, animated).size == (13, 17)
        assert dest.read_bytes() == old
        assert list(tmp_path.iterdir()) == [dest]
    detached = render_images.cache_image(dest, animated)
    dest.unlink()
    assert detached.getpixel((0, 0)) == (255, 0, 0, 255)
    assert render_images.decode_image(Image.new("RGBA", (0, 3))) is None
    closed = Image.new("RGB", (4, 4))
    closed.close()
    assert render_images.decode_image(closed) is None
    assert render_images.decode_image(Image.new("RGB", (render_images.MAX_SOURCE_EDGE + 1, 1))) is None
    assert render_images.decode_image(Image.new("1", (3000, 3000))) is None
    assert render_images.contain_size((8192, 1), (90, 100)) == (90, 1)
    with pytest.raises(ValueError):
        render_images.require_target_size((4000, 4000))


class _CountMeasurements:
    def __init__(self, draw):
        self.draw = draw
        self.lengths = []

    def textbbox(self, xy, value, **kwargs):
        self.lengths.append(len(value))
        assert "\n" not in value and "\r" not in value
        return self.draw.textbbox(xy, value, **kwargs)


@pytest.mark.parametrize("fit", [truncate_line, rank._truncate_text, _fit_text])
def test_single_line_measures_at_most_twelve_bounded_prefixes(fit):
    draw = _CountMeasurements(ImageDraw.Draw(Image.new("RGB", (1, 1))))
    font = ImageFont.load_default()
    value = fit(draw, "Wide\r\n" * 682 + "XXXX", font, 90)
    assert value.endswith("…")
    assert len(draw.lengths) <= 12
    assert max(draw.lengths) <= MAX_LINE_CHARS + 1
    assert draw.draw.textbbox((0, 0), value, font=font)[2] <= 90


def test_multiline_limit_and_clipping():
    canvas = Image.new("RGB", (120, 70))
    draw = _CountMeasurements(ImageDraw.Draw(canvas))
    font = ImageFont.load_default()
    lines = wrap_lines(draw, "W" * 4096, font, 60, max_lines=3)
    assert len(lines) == 3 and lines[-1].endswith("…")
    assert len(draw.lengths) <= 32
    before = canvas.copy()
    draw_text_clipped(canvas, (10, 10, 50, 40), (8, 10), "W" * 25, font, fill="white", stroke_width=2)
    changed = ImageChops.difference(canvas, before).getbbox()
    assert changed and changed[0] >= 10 and changed[2] <= 50


def test_unknown_progress_keeps_empty_track_and_finite_ratios_clamp():
    empty = Image.new("RGBA", (110, 20))
    draw_glass_progress(empty, (4, 2, 104, 12), 0)
    for unknown in (None, float("nan"), float("inf"), "unknown"):
        canvas = Image.new("RGBA", empty.size)
        draw_glass_progress(canvas, (4, 2, 104, 12), unknown)
        assert canvas.tobytes() == empty.tobytes()
    assert clamp_ratio(1.2) == 1.0
    assert clamp_ratio(-1.2) == 0.0
    icon = Image.new("RGBA", (64, 64), (200, 150, 30, 0))
    icon.putpixel((32, 32), (100, 200, 30, 255))
    prepared = _prepare_icon(icon, 64)
    assert prepared.getpixel((10, 10))[3] == 0
    assert prepared.getpixel((32, 32))[3] == 255


def test_glass_font_reselects_same_size_after_install_and_clean(monkeypatch, tmp_path):
    bundled, data = tmp_path / "bundled", tmp_path / "data"
    (data / "fonts").mkdir(parents=True)
    system = tmp_path / "system.ttf"
    candidate = data / "fonts" / "MiSans-Regular.ttf"
    system.touch()
    monkeypatch.setattr(fonts, "_system_font_candidates", lambda *args: [str(system)])
    monkeypatch.setattr(fonts, "_load_font_file", lambda path, size, gen: object())
    old_bundled = fonts._bundled_dir
    old_data = fonts._data_fonts_dir
    try:
        fonts.configure_font_resolver(str(data), str(bundled))
        assert fonts.resolve_font_path(candidate.name) == str(system)
        initial = load_glass_font(17)
        assert load_glass_font(17) is initial
        seen = []
        monkeypatch.setattr(fonts, "_load_font_file", lambda path, size, gen: seen.append(path) or object())
        candidate.touch()
        fonts.invalidate()
        installed = load_glass_font(17)
        assert installed is not initial and seen == [str(candidate)]
        assert fonts.resolve_font_path(candidate.name) == str(candidate)
        candidate.unlink()
        fonts.invalidate()
        assert load_glass_font(17) is not installed and seen[-1] == str(system)
        assert fonts.resolve_font_path(candidate.name) == str(system)
    finally:
        fonts.configure_font_resolver(str(Path(old_data).parent) if old_data else "", old_bundled)


@pytest.mark.asyncio
async def test_cancelled_job_does_not_return_physical_slot():
    worker = _RenderWorker(1, 1)
    running, release = Event(), Event()
    waiting_ran = False

    def block():
        running.set()
        assert release.wait(timeout=5)

    def waiting_work():
        nonlocal waiting_ran
        waiting_ran = True

    first = asyncio.create_task(worker.run(block))
    try:
        assert await asyncio.to_thread(running.wait, 5)
        waiting = asyncio.create_task(worker.run(waiting_work))
        await asyncio.sleep(0)
        first.cancel()
        waiting.cancel()
        for task in (first, waiting):
            with pytest.raises(asyncio.CancelledError):
                await task
        with pytest.raises(RenderBusyError):
            await worker.run(lambda: None)
        release.set()
        await asyncio.to_thread(worker._executor.shutdown)
        assert not waiting_ran
    finally:
        release.set()
        worker._executor.shutdown()


@pytest.mark.asyncio
async def test_achievement_unknown_rates_and_bounded_worker(monkeypatch, tmp_path):
    monitor = AchievementMonitor(str(tmp_path))
    icons = AsyncMock(return_value={})
    monkeypatch.setattr(monitor, "_prefetch_achievement_icons", icons)
    original = ImageDraw.ImageDraw.text
    seen = []
    loop_thread = get_ident()

    def text(draw, xy, value, **kwargs):
        seen.append((get_ident(), value))
        return original(draw, xy, value, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", text)
    details = {"A": {"name": "A" * 4096, "percent": float("nan")}, "B": {"name": "Short", "percent": 125}}
    for theme in ("classic", "glass"):
        png = await monitor.render_achievement_image(details, set(details), style=theme)
        with Image.open(BytesIO(png)) as image:
            assert image.width in (420, 468) and image.height < 600
    assert icons.await_count == 2
    assert {thread for thread, _ in seen} and loop_thread not in {thread for thread, _ in seen}
    values = {value for _, value in seen}
    assert "未知" in values and "100.0%" in values
    assert {"全成就进度 未知", "进度未知"} <= values


@pytest.mark.asyncio
async def test_rank_cover_falls_through_bad_payload_and_reuses_valid_cache(tmp_path, monkeypatch):
    from src.infrastructure.clients import steam

    client = steam.SteamClientMixin()
    client.data_dir = str(tmp_path)
    client.STEAM_STORE_BASE = "https://synthetic.invalid"
    client.proxy = None
    cover_dir = tmp_path / "covers"
    cover_dir.mkdir()
    cover = cover_dir / "100.jpg"
    cover.write_bytes(b"initial broken cache")
    valid = _jpeg(tmp_path / "synthetic.jpg", (18, 7)).read_bytes()
    responses = iter((b"also invalid", valid))
    urls = []

    class MockClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url):
            urls.append(url)
            if "appdetails" in url:
                return SimpleNamespace(status_code=200, json=lambda: {
                    "100": {"data": {"header_image": "https://synthetic.invalid/image_header.jpg"}}
                })
            assert cover.read_bytes() == b"initial broken cache"
            return SimpleNamespace(status_code=200, content=next(responses))

    monkeypatch.setattr(steam.httpx, "AsyncClient", MockClient)
    assert await client.get_game_cover_url("100") == str(cover)
    assert cover.read_bytes() == valid
    assert len(urls) == 4
    assert await client.get_game_cover_url("100") == str(cover)
    assert len(urls) == 4


def test_missing_common_emoji_replaced_by_visible_text():
    font = ImageFont.load_default()
    draw = ImageDraw.Draw(Image.new("RGB", (70, 20)))
    fitted = truncate_line(draw, "A🫠B", font, 70)
    assert fitted == "A?B"
    assert font.getmask("?").getbbox()


@pytest.mark.asyncio
async def test_high_load_rank_allows_loop_heartbeat_while_render_is_running(monkeypatch):
    loop = asyncio.get_running_loop()
    loop_thread = get_ident()
    draw_started = asyncio.Event()
    release_draw = Event()
    original = rank.render_aurora_canvas

    def gated_draw(*args, **kwargs):
        assert get_ident() != loop_thread
        loop.call_soon_threadsafe(draw_started.set)
        assert release_draw.wait(5), "event loop heartbeat could not release the worker"
        return original(*args, **kwargs)

    monkeypatch.setattr(rank, "render_aurora_canvas", gated_draw)
    games = [{"name": f"Game {index}", "minutes": 60} for index in range(30)]
    players = [{"sid": f"synthetic-{i}", "name": f"Player {i}", "total_minutes": 1800, "games": games}
               for i in range(25)]
    task = asyncio.create_task(rank.render_rank_image("", players, "Synthetic", style="glass"))
    try:
        await asyncio.wait_for(draw_started.wait(), 5)
        beat = loop.create_future()
        loop.call_soon(beat.set_result, True)
        assert await beat and not task.done()
    finally:
        release_draw.set()
        results = await asyncio.gather(task, return_exceptions=True)
    assert isinstance(results[0], bytes), results[0]
    with Image.open(BytesIO(results[0])) as image:
        assert image.size == (680, 11166)
        assert image.width * image.height <= render_images.MAX_TARGET_PIXELS
