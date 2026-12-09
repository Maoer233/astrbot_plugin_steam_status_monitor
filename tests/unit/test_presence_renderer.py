"""用户上线/下线（Presence）毛玻璃卡片渲染器单元测试。"""
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from PIL import Image, ImageChops

from src.presentation.renderers.presence import (
    IMG_H,
    IMG_W,
    MAX_IMG_W,
    render_presence,
    render_presence_image,
)


class PresenceRendererTests(unittest.TestCase):
    def test_online_and_offline_match_reference_dimensions(self):
        online = render_presence_image("浅仓透", "online", event_time=1760004060, version="4.13.3")
        offline = render_presence_image(
            "月島 沙織",
            "offline",
            online_minutes=768.0,
            event_time=1760039999,
            version="4.13.3",
        )
        self.assertEqual((IMG_W, IMG_H), online.size)
        self.assertEqual("RGB", online.mode)
        self.assertEqual((IMG_W, IMG_H), offline.size)
        self.assertNotEqual(online.tobytes(), offline.tobytes())

    def test_offline_degrades_cleanly_without_duration(self):
        without_dur = render_presence_image("小刚", "offline", online_minutes=None, event_time=1760000000)
        with_dur = render_presence_image("小刚", "offline", online_minutes=45.0, event_time=1760000000)
        self.assertEqual((IMG_W, IMG_H), without_dur.size)
        self.assertIsNotNone(ImageChops.difference(without_dur, with_dur).getbbox())

    def test_long_nickname_stays_bounded_and_single_height(self):
        long_name = "迦勒底冠位指定超级无敌超长备注名称测试玩家ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        img = render_presence_image(long_name, "offline", online_minutes=120.0, version="4.13.3")
        self.assertEqual(IMG_H, img.size[1])
        self.assertGreaterEqual(img.size[0], IMG_W)
        self.assertLessEqual(img.size[0], MAX_IMG_W)

    def test_watermark_drawn_outside_bottom_right_panel(self):
        plain = render_presence_image("Alice", "online", event_time=1760000000, version=None)
        marked = render_presence_image("Alice", "online", event_time=1760000000, version="4.13.3")
        bbox = ImageChops.difference(plain, marked).getbbox()
        self.assertIsNotNone(bbox)
        self.assertGreaterEqual(bbox[0], IMG_W - 70)
        self.assertGreaterEqual(bbox[1], 172)


class PresenceAsyncWrapperTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_avatar_url_uses_valid_local_avatar_then_placeholder(self):
        with tempfile.TemporaryDirectory() as tmp:
            sid = "76561198000000001"
            directory = Path(tmp, "avatars")
            directory.mkdir()
            cached = directory / f"{sid}.jpg"
            Image.new("RGB", (64, 64), (230, 40, 80)).save(cached)
            # No URL: neither the cached case nor the placeholder may touch the network.
            with patch("src.presentation.renderers.game_start.httpx.AsyncClient", side_effect=AssertionError("unexpected HTTP")) as http:
                with_avatar = await render_presence(tmp, sid, "Player", None, "offline", event_time=1760000000)
                cached.unlink()
                without_avatar = await render_presence(tmp, sid, "Player", None, "offline", event_time=1760000000)
                http.assert_not_called()
            with Image.open(io.BytesIO(with_avatar)) as rendered, Image.open(io.BytesIO(without_avatar)) as placeholder:
                self.assertEqual((IMG_W, IMG_H), rendered.size)
                self.assertEqual((IMG_W, IMG_H), placeholder.size)
                r, g, b = rendered.getpixel((75, 95))
                self.assertGreater(r, max(g, b))
                self.assertNotEqual((r, g, b), placeholder.getpixel((75, 95)))

    async def test_render_presence_returns_valid_png_when_avatar_missing(self):
        with patch(
            "src.presentation.renderers.presence.get_avatar_path",
            new=AsyncMock(return_value=None),
        ):
            payload = await render_presence(
                ".",
                "76561198000000001",
                "浅仓透",
                None,
                "online",
                event_time=1760000000,
                version="4.13.3",
            )
        self.assertTrue(payload.startswith(b"\x89PNG"))
        with Image.open(io.BytesIO(payload)) as img:
            self.assertEqual((IMG_W, IMG_H), img.size)


if __name__ == "__main__":
    unittest.main()
