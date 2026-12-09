import io
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from PIL import Image

from src.application.services.steam_list import (
    list_parent,
    render_user_list_image,
    resolve_list_parent,
)
from src.presentation.renderers.superpower import SuperpowerPicker


class SuperpowerPickerTests(unittest.TestCase):
    def test_same_steamid_and_day_is_stable(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "abilities.txt"
            path.write_text("飞行\n隐身\n读心\n", encoding="utf-8")
            picker = SuperpowerPicker(path)
            first = picker.get("sid-1", today="2026-09-12")
            second = picker.get("sid-1", today="2026-09-12")
            self.assertEqual(first, second)
            self.assertIn(first, {"飞行", "隐身", "读心"})

    def test_clear_drops_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "abilities.txt"
            path.write_text("飞行\n", encoding="utf-8")
            picker = SuperpowerPicker(path)
            picker.get("sid-1", today="2026-09-12")
            picker.clear()
            self.assertEqual(picker.cache, {})


class ListParentTests(unittest.TestCase):
    def test_missing_sender_returns_none(self):
        class Event:
            def get_sender_id(self):
                raise RuntimeError("no sender")

        self.assertEqual(list_parent(Event()), (None, None))

    def test_sender_builds_qq_avatar_url(self):
        class Event:
            def get_sender_id(self):
                return "10001"

            def get_sender_name(self):
                return "Alice"

        self.assertEqual(
            list_parent(Event()),
            ("Alice", "https://q1.qlogo.cn/g?b=qq&nk=10001&s=640"),
        )


class ResolveListParentAndCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_resolve_list_parent_prefers_bound_steam_avatar_and_falls_back_to_qq(self):
        class _Event:
            def __init__(self, uid, name):
                self._uid = uid
                self._name = name

            def get_sender_id(self):
                return self._uid

            def get_sender_name(self):
                return self._name

        user_list = [
            {
                "sid": "76561198000000001",
                "name": "SteamA",
                "status": "online",
                "avatar_url": "https://avatars.steamstatic.com/hash_user_a_full.jpg",
            }
        ]
        plugin = SimpleNamespace(
            data_dir="",
            _bind_data={
                "10001": {"sid": "76561198000000001", "nickname": "九璃"},
                "10003": {"sid": "76561198000000003", "nickname": "卡潘"},
            },
            group_last_states={},
            fetch_player_status=AsyncMock(
                return_value={"avatarfull": "https://avatars.steamstatic.com/hash_user_c_full.jpg"}
            ),
        )

        # 1. 已绑定且在当前列表中：直接命中列表里的 Steam 头像，不额外请求 API
        name1, url1, sid1, fb1 = await resolve_list_parent(plugin, _Event("10001", "九璃Frim"), user_list)
        self.assertEqual("九璃Frim", name1)
        self.assertEqual("https://avatars.steamstatic.com/hash_user_a_full.jpg", url1)
        self.assertEqual("76561198000000001", sid1)
        self.assertEqual("https://q1.qlogo.cn/g?b=qq&nk=10001&s=640", fb1)
        plugin.fetch_player_status.assert_not_awaited()

        # 2. 未绑定 Steam：回退到发起者自身 QQ 头像
        name2, url2, sid2, _ = await resolve_list_parent(plugin, _Event("10002", "恐怖照射人"), user_list)
        self.assertEqual("恐怖照射人", name2)
        self.assertEqual("https://q1.qlogo.cn/g?b=qq&nk=10002&s=640", url2)
        self.assertIsNone(sid2)

        # 3. 已绑定但不在本群列表：自动通过 fetch_player_status 拉取其绑定的 Steam 头像
        name3, url3, sid3, _ = await resolve_list_parent(plugin, _Event("10003", "卡潘Kaplan"), user_list)
        self.assertEqual("卡潘Kaplan", name3)
        self.assertEqual("https://avatars.steamstatic.com/hash_user_c_full.jpg", url3)
        self.assertEqual("76561198000000003", sid3)
        plugin.fetch_player_status.assert_awaited_once_with("76561198000000003")

    async def test_three_different_senders_do_not_reuse_first_sender_parent_avatar(self):
        def _jpeg_bytes(rgb):
            buf = io.BytesIO()
            Image.new("RGB", (96, 96), rgb).save(buf, format="JPEG", quality=98)
            return buf.getvalue()

        url_to_payload = {
            "https://avatars.steamstatic.com/steam_red.jpg": _jpeg_bytes((235, 30, 30)),
            "https://q1.qlogo.cn/g?b=qq&nk=20002&s=640": _jpeg_bytes((30, 225, 45)),
            "https://avatars.steamstatic.com/steam_blue.jpg": _jpeg_bytes((35, 80, 240)),
        }

        class _FakeResp:
            def __init__(self, url):
                self.content = url_to_payload.get(url, b"")
                self.status_code = 200 if self.content else 404

        class _FakeAsyncClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, *args, **kwargs):
                return _FakeResp(url)

        class _Event:
            def __init__(self, uid, name):
                self._uid = uid
                self._name = name

            def get_sender_id(self):
                return self._uid

            def get_sender_name(self):
                return self._name

        with tempfile.TemporaryDirectory() as tmp:
            # 预先放置历史遗留脏文件 avatars/parent.jpg（纯黄色），验证新逻辑绝不会误读它
            av_dir = os.path.join(tmp, "avatars")
            os.makedirs(av_dir, exist_ok=True)
            with open(os.path.join(av_dir, "parent.jpg"), "wb") as f:
                f.write(_jpeg_bytes((250, 240, 20)))

            user_list = [
                {
                    "sid": "76561198000000011",
                    "name": "RedPlayer",
                    "status": "online",
                    "game": "",
                    "play_str": "",
                    "avatar_url": "https://avatars.steamstatic.com/steam_red.jpg",
                },
                {
                    "sid": "76561198000000033",
                    "name": "BluePlayer",
                    "status": "online",
                    "game": "",
                    "play_str": "",
                    "avatar_url": "https://avatars.steamstatic.com/steam_blue.jpg",
                },
            ]
            plugin = SimpleNamespace(
                data_dir=tmp,
                proxy=None,
                config={"image_render_style": "glass"},
                _plugin_version="4.13.3",
                _bind_data={
                    "10001": {"sid": "76561198000000011", "nickname": "九璃"},
                    "30003": {"sid": "76561198000000033", "nickname": "卡潘"},
                },
                group_last_states={},
            )

            with patch("src.presentation.renderers.steam_list.httpx.AsyncClient", _FakeAsyncClient), patch(
                "src.application.services.steam_list.collect_list_assets",
                new=AsyncMock(return_value=({}, {}, False)),
            ):
                p1 = await render_user_list_image(plugin, _Event("10001", "九璃Frim"), user_list)
                p2 = await render_user_list_image(plugin, _Event("20002", "恐怖照射人"), user_list)
                p3 = await render_user_list_image(plugin, _Event("30003", "卡潘Kaplan"), user_list)

            try:
                # 毛玻璃顶栏头像圆心坐标：(pad_x + 16 + 28, pad_top + (88 - 56)//2 + 28) = (62, 62)
                with Image.open(p1) as img1, Image.open(p2) as img2, Image.open(p3) as img3:
                    px1 = img1.convert("RGB").getpixel((62, 62))
                    px2 = img2.convert("RGB").getpixel((62, 62))
                    px3 = img3.convert("RGB").getpixel((62, 62))

                # 第 1 人（已绑 RedPlayer）-> 顶栏为红色 Steam 头像
                self.assertGreater(px1[0], 180)
                self.assertLess(px1[1], 80)
                # 第 2 人（未绑定 Steam）-> 顶栏更新为绿色 QQ 头像（不沿用第 1 人）
                self.assertGreater(px2[1], 170)
                self.assertLess(px2[0], 80)
                # 第 3 人（已绑 BluePlayer）-> 顶栏更新为蓝色 Steam 头像
                self.assertGreater(px3[2], 180)
                self.assertLess(px3[0], 80)
            finally:
                for p in (p1, p2, p3):
                    if p and os.path.exists(p):
                        os.remove(p)


if __name__ == "__main__":
    unittest.main()
