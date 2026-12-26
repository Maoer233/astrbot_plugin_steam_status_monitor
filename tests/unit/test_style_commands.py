"""管理员渲染主题切换指令（/steam style）与测试渲染指令单元测试。"""
import base64
from io import BytesIO
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from PIL import Image

from src.presentation.commands import ops


class _FakeEvent:
    def plain_result(self, text):
        return ("plain", text)

    def chain_result(self, chain):
        image, = chain
        prefix, encoded = image.file.split("://", 1)
        assert prefix == "base64"
        return ("image", base64.b64decode(encoded, validate=True))


class StyleAndTestCommandTests(unittest.IsolatedAsyncioTestCase):
    def _make_plugin(self, tmp_dir):
        return SimpleNamespace(
            data_dir=tmp_dir,
            config={"image_render_style": "glass", "enable_presence_image": True, "notify_send_image": True},
            API_KEY="K",
            SGDB_API_KEY="",
            SGDB_API_BASE="https://www.steamgriddb.com",
            STEAM_STORE_BASE="https://store.steampowered.com",
            STEAM_API_BASE="https://api.steampowered.com",
            proxy=None,
            _plugin_version="4.13.3",
            superpower=SimpleNamespace(get=lambda _sid: "隐身"),
            resolve_steam_input=AsyncMock(side_effect=lambda raw: raw),
            fetch_player_status=AsyncMock(return_value={"name": "浅仓透", "avatarfull": ""}),
            _resolve_bind_name=lambda _sid, fallback=None: fallback or _sid,
            get_game_names=AsyncMock(return_value=("反恐精英2", "Counter-Strike 2")),
            get_game_online_count=AsyncMock(return_value=12345),
        )

    async def test_style_command_inspects_and_switches_theme(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = self._make_plugin(tmp)
            event = _FakeEvent()

            status_out = [r async for r in ops.style(plugin, event, "")]
            self.assertIn("glass", status_out[0][1])

            switch_classic = [r async for r in ops.style(plugin, event, "经典")]
            self.assertEqual("classic", plugin.config["image_render_style"])
            self.assertIn("classic", switch_classic[0][1])

            switch_glass = [r async for r in ops.style(plugin, event, "glass")]
            self.assertEqual("glass", plugin.config["image_render_style"])
            self.assertIn("glass", switch_glass[0][1])

            bad_out = [r async for r in ops.style(plugin, event, "unknown")]
            self.assertIn("无效主题", bad_out[0][1])
            self.assertEqual("glass", plugin.config["image_render_style"])

    async def test_test_presence_render_outputs_512x192_png(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = self._make_plugin(tmp)
            event = _FakeEvent()
            results = [
                r async for r in ops.test_presence_render(plugin, event, "76561198000000001", "offline", 768)
            ]
            self.assertEqual(1, len(results))
            kind, png = results[0]
            self.assertEqual("image", kind)
            with Image.open(BytesIO(png)) as img:
                self.assertEqual((512, 192), img.size)

    async def test_test_game_start_render_skips_auto_crop_in_glass_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = self._make_plugin(tmp)
            event = _FakeEvent()
            with (
                patch("src.presentation.renderers.game_start.crop_image_auto") as mock_crop,
                patch("src.presentation.renderers.game_start.get_cover_path", new=AsyncMock(return_value=None)),
                patch("src.presentation.renderers.game_start.get_horizontal_cover_path", new=AsyncMock(return_value=None)),
                patch("src.presentation.renderers.game_start.get_playtime_hours", new=AsyncMock(return_value=12.5)),
                patch("src.presentation.renderers.game_start.get_avatar_frame_path", new=AsyncMock(return_value=None)),
                patch("src.presentation.renderers.game_start.get_avatar_frame_url", new=AsyncMock(return_value=None)),
            ):
                res_glass = [r async for r in ops.test_game_start_render(plugin, event, "76561198000000001", 730, "glass")]
                self.assertEqual("image", res_glass[0][0])
                mock_crop.assert_not_called()
                with Image.open(BytesIO(res_glass[0][1])) as img:
                    self.assertEqual((512, 192), img.size)


if __name__ == "__main__":
    unittest.main()
