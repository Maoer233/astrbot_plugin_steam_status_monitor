"""冒烟测试：Pillow 13 严格 API 下的字体异常防护。

覆盖 issue #71 的真实触发路径：
  字体回退到点阵 ImageFont → .size 缺失或非整数
  → 渲染坐标变 float → alpha_composite / resize 抛 TypeError

修复点：
  - src/shared/fonts.py  load_default(size) 强制返回 FreeTypeFont
  - src/shared/fonts.py  font_px() 统一把字体尺寸收口为 int
"""

import os
import sys
import unittest
from unittest.mock import patch

PLUGIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(PLUGIN))
sys.path.insert(0, PLUGIN)

import PIL
from PIL import ImageFont

from src.shared.fonts import font_px, load_truetype


class _NoSizeFont:
    """模拟点阵 ImageFont：没有 size 属性，但能真正绘制字形。"""

    def __init__(self):
        from PIL import ImageFont as _IF

        self._real = _IF.load_default(16)

    def getbbox(self, text, *args, **kwargs):
        return self._real.getbbox(text, *args, **kwargs)

    def getmask(self, *args, **kwargs):
        return self._real.getmask(*args, **kwargs)

    def getmask2(self, *args, **kwargs):
        return self._real.getmask2(*args, **kwargs)

    def getlength(self, text, *args, **kwargs):
        return float(self._real.getlength(text, *args, **kwargs))

    def __getattr__(self, name):
        if name == "size":
            raise AttributeError(name)
        return getattr(self._real, name)


class _FloatSizeFont:
    """模拟 size 为 float 的字体包装器（其余行为正常）。"""

    def __init__(self):
        from PIL import ImageFont as _IF

        self._real = _IF.load_default(16)
        self.size = 16.5

    def getbbox(self, text, *args, **kwargs):
        return self._real.getbbox(text, *args, **kwargs)

    def getmask(self, *args, **kwargs):
        return self._real.getmask(*args, **kwargs)

    def getmask2(self, *args, **kwargs):
        return self._real.getmask2(*args, **kwargs)

    def getlength(self, text, *args, **kwargs):
        return self._real.getlength(text, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._real, name)


class _StrSizeFont:
    """模拟 size 为字符串的异常对象。"""

    def __init__(self):
        from PIL import ImageFont as _IF

        self._real = _IF.load_default(20)
        self.size = "20"

    def getbbox(self, text, *args, **kwargs):
        return self._real.getbbox(text, *args, **kwargs)

    def getmask(self, *args, **kwargs):
        return self._real.getmask(*args, **kwargs)

    def getmask2(self, *args, **kwargs):
        return self._real.getmask2(*args, **kwargs)

    def getlength(self, text, *args, **kwargs):
        return self._real.getlength(text, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._real, name)


class FontPxTests(unittest.TestCase):
    """font_px 的语义契约。"""

    def test_real_font_returns_int(self):
        font = load_truetype("NotoSansHans-Regular.otf", 20)
        self.assertIsInstance(font_px(font, 16), int)
        self.assertEqual(font_px(font, 16), 20)

    def test_missing_size_falls_back(self):
        self.assertEqual(font_px(_NoSizeFont(), 16), 16)

    def test_float_size_is_truncated_to_int(self):
        result = font_px(_FloatSizeFont(), 16)
        self.assertIsInstance(result, int)
        self.assertEqual(result, 16)

    def test_string_size_is_coerced(self):
        self.assertEqual(font_px(_StrSizeFont(), 16), 20)

    def test_none_font_falls_back(self):
        self.assertEqual(font_px(None, 22), 22)

    def test_zero_and_negative_are_preserved(self):
        class Zero:
            size = 0

        self.assertEqual(font_px(Zero(), 16), 0)


class LoadDefaultSizeTests(unittest.TestCase):
    """load_default(size) 必须返回带整数 size 的 FreeTypeFont。"""

    def test_load_default_with_size_is_freetype(self):
        font = ImageFont.load_default(20)
        self.assertIsInstance(font, ImageFont.FreeTypeFont)
        self.assertIsInstance(font.size, int)
        self.assertEqual(font.size, 20)

    def test_load_truetype_fallback_passes_size(self):
        """字体全部缺失时，回退字体必须带正确 size。"""
        with patch("src.shared.fonts.resolve_font_path", return_value=None), \
             patch("src.shared.fonts._system_font_candidates", return_value=[]):
            font = load_truetype("NotoSansHans-Regular.otf", 24)
        self.assertIsInstance(font.size, int)
        self.assertEqual(font.size, 24)


class RenderWithBrokenFontTests(unittest.TestCase):
    """字体异常时，各渲染器不得抛 float 错误。"""

    def _broken(self):
        return _NoSizeFont()

    def test_game_start_survives_missing_font_size(self):
        """issue #71 的直接复现路径：font_small 无 size。"""
        from src.presentation.renderers.game_start import render_game_start_image

        real = load_truetype("NotoSansHans-Regular.otf", 16)

        def fake_load(name, size, fallbacks=()):
            if size == 16:
                return self._broken()
            return real

        with patch("src.presentation.renderers.game_start.load_truetype", side_effect=fake_load):
            img = render_game_start_image(
                "测试玩家", None, "测试游戏", None,
                playtime_hours=10.5, online_count=12345,
                version="4.14.0", game_id="730",
            )
        self.assertEqual(img.mode, "RGB")
        self.assertGreater(img.height, 0)

    def test_game_start_survives_float_font_size(self):
        from src.presentation.renderers.game_start import render_game_start_image

        real = load_truetype("NotoSansHans-Regular.otf", 16)

        def fake_load(name, size, fallbacks=()):
            if size == 16:
                return _FloatSizeFont()
            return real

        with patch("src.presentation.renderers.game_start.load_truetype", side_effect=fake_load):
            img = render_game_start_image(
                "测试玩家", None, "测试游戏", None,
                playtime_hours=1.5, online_count=88,
                version="4.14.0", game_id="730",
            )
        self.assertEqual(img.mode, "RGB")

    def test_game_end_survives_float_font_size(self):
        from src.presentation.renderers.game_end import render_game_end_image

        real = load_truetype("NotoSansHans-Regular.otf", 22)

        def fake_load(name, size, fallbacks=()):
            if size in (22, 16):
                return _FloatSizeFont()
            return real

        with patch("src.presentation.renderers.game_end.load_truetype", side_effect=fake_load):
            img = render_game_end_image(
                "测试玩家", None, "测试游戏", None,
                "2026-12-07 12:00", "提示文本", 2.5,
            )
        self.assertEqual(img.mode, "RGB")

    def test_owned_game_survives_missing_title_size(self):
        from src.presentation.renderers.owned_game import render_owned_game_image

        real = load_truetype("NotoSansHans-Medium.otf", 26)

        def fake_load(name, size, fallbacks=()):
            if size in (26, 22, 18) and "Medium" in name:
                return _NoSizeFont()
            return real

        with patch("src.presentation.renderers.owned_game.load_truetype", side_effect=fake_load):
            img = render_owned_game_image(
                "测试玩家", "测试游戏", owned_count=100,
                added_at=1760000000, version="4.14.0",
            )
        self.assertEqual(img.mode, "RGB")


class PillowVersionGuardTests(unittest.TestCase):
    """记录当前 Pillow 版本，便于排查环境差异。"""

    def test_pillow_major_version_documented(self):
        major = int(PIL.__version__.split(".")[0])
        self.assertGreaterEqual(major, 9)
        # Pillow 13 起严格校验 int，本次修复针对该行为
        if major >= 13:
            with self.assertRaises(TypeError):
                from PIL import Image

                Image.new("RGB", (100.0, 100))


if __name__ == "__main__":
    unittest.main()
