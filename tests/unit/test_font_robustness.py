"""Regression coverage for missing/non-integer font sizes (upstream Issue #71)."""
from inspect import signature
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from PIL import Image, ImageDraw, ImageFont

from src.presentation.renderers import game_end, game_start, glass_theme, owned_game, presence
from src.shared import fonts


class _NoSizeFont:
    """Delegate real glyph operations without exposing a .size attribute."""

    def __init__(self, font):
        self._real = font

    def __getattr__(self, name):
        if name == "size":
            raise AttributeError(name)
        return getattr(self._real, name)


class _FloatSizeFont(_NoSizeFont):
    def __init__(self, font):
        super().__init__(font)
        self.size = font.size + 0.5


def test_font_px_handles_real_and_wrapped_fonts(steam_render_font):
    font = fonts.load_truetype("NotoSansHans-Regular.otf", 20)
    assert type(fonts.font_px(font, 16)) is int
    assert fonts.font_px(font, 16) == 20
    assert fonts.font_px(_NoSizeFont(font), 16) == 16
    converted = fonts.font_px(_FloatSizeFont(font), 16)
    assert type(converted) is int and converted == 20
    assert fonts.font_px(None, 22) == 22


@pytest.mark.parametrize(("size", "expected"), [
    ("20", 20), (0, 0), (-1, -1), (None, 16), ("bad", 16), (float("inf"), 16),
])
def test_font_px_coerces_size_or_uses_the_default(size, expected):
    result = fonts.font_px(SimpleNamespace(size=size), 16)
    assert type(result) is int and result == expected


@pytest.fixture
def no_available_fonts(monkeypatch):
    monkeypatch.setattr(fonts, "_installed_candidates", lambda *_args: ())
    monkeypatch.setattr(fonts, "_system_font_candidates", lambda *_args: [])
    fonts.invalidate()
    try:
        yield
    finally:
        fonts.invalidate()


def test_load_truetype_fallback_passes_size(no_available_fonts, monkeypatch):
    real_default = ImageFont.load_default
    supports_size = "size" in signature(real_default).parameters
    load = Mock(wraps=real_default)
    monkeypatch.setattr(ImageFont, "load_default", load)

    font = fonts.load_truetype("NotoSansHans-Regular.otf", 24)

    assert fonts.load_truetype("NotoSansHans-Regular.otf", 24) is font
    if supports_size:
        assert isinstance(font, ImageFont.FreeTypeFont)
        assert type(font.size) is int and font.size == 24
        load.assert_called_once_with(24)
    else:
        assert load.call_args_list == [call(24), call()]
        assert fonts.font_px(font, 24) == 24


def test_legacy_default_font_without_size_is_still_supported(no_available_fonts, monkeypatch):
    fallback = _NoSizeFont(ImageFont.load_default())

    def legacy_default():
        return fallback

    load = Mock(side_effect=legacy_default)
    monkeypatch.setattr(ImageFont, "load_default", load)

    font = fonts.load_truetype("NotoSansHans-Regular.otf", 24)

    assert font is fallback
    assert load.call_args_list == [call(24), call()]
    assert fonts.font_px(font, 24) == 24


@pytest.fixture(params=[_NoSizeFont, _FloatSizeFont], ids=["no-size", "float-size"])
def abnormal_font(request, steam_render_font, monkeypatch):
    def load(*args, **kwargs):
        return request.param(fonts.load_truetype(*args, **kwargs))

    for module in (game_start, game_end, owned_game, glass_theme):
        monkeypatch.setattr(module, "load_truetype", load)

    draw_text = ImageDraw.ImageDraw.text
    positions = {}

    def capture_xy(draw, xy, text, *args, **kwargs):
        positions.setdefault(text, []).append(xy)
        return draw_text(draw, xy, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", capture_xy)
    return positions


def _assert_integer_text_positions(positions, *labels):
    # Check positions derived from font size, not intentional half-pixel
    # centering elsewhere in the card, which ImageDraw.text supports.
    for label in labels:
        assert label in positions
        assert all(isinstance(axis, int) for xy in positions[label] for axis in xy), (label, positions[label])


@pytest.mark.parametrize("style", ["classic", "glass"])
def test_game_start_survives_unusable_font_size(abnormal_font, tmp_path, style):
    avatar = tmp_path / "avatar.png"
    color = (255, 0, 255)
    with Image.new("RGB", (80, 80), color) as source:
        source.save(avatar)

    with game_start.render_game_start_image(
        "测试玩家", str(avatar), "测试游戏", None, playtime_hours=10.5, style=style,
    ) as image:
        assert image.mode == "RGB" and image.height > 0
        # Classic catches composition errors; verify the avatar wasn't dropped.
        if style == "classic":
            assert any(pixel == color for _, pixel in image.getcolors(image.width * image.height))
    _assert_integer_text_positions(abnormal_font, "正在玩" if style == "classic" else "正在游玩")


@pytest.mark.parametrize("style", ["classic", "glass"])
def test_game_end_survives_unusable_font_size(abnormal_font, style):
    with game_end.render_game_end_image(
        "测试玩家", None, "测试游戏\n第二行游戏", None, "2026-12-07 12:00", "提示文本", 2.5,
        style=style,
    ) as image:
        assert image.mode == "RGB" and image.height > 0
    if style == "classic":
        _assert_integer_text_positions(abnormal_font, "测试游戏", "第二行游戏", "提示文本")
    else:
        _assert_integer_text_positions(abnormal_font, "结束游戏")


@pytest.mark.parametrize("style", ["classic", "glass"])
def test_owned_game_survives_unusable_title_font_size(abnormal_font, style):
    with owned_game.render_owned_game_image(
        "测试玩家", "测试游戏", owned_count=100, added_at=1760000000,
        card_data={"english_name": "Test Game"}, style=style,
    ) as image:
        assert image.mode == "RGB" and image.height > 0
    _assert_integer_text_positions(abnormal_font, "Test Game")


def test_presence_survives_unusable_font_size(abnormal_font):
    with presence.render_presence_image(
        "测试玩家", "offline", online_minutes=45, event_time="12:05",
    ) as image:
        assert image.mode == "RGB" and image.size == (512, 192)
    # 状态文案是独立绘制的一段；时长在胶囊内居中，不依赖字号推导坐标
    _assert_integer_text_positions(abnormal_font, "测试玩家", "已离线")
