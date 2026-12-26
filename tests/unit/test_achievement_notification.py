import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from astrbot.api.message_components import Image, Plain

from src.application.services.achievement_tracking import AchievementTrackingMixin


class _Stub(AchievementTrackingMixin):
    def __init__(self):
        self.config = {"notify_send_text": True, "notify_send_image": False}
        self.group_achievement_enabled = {"1001": True}
        self.max_achievement_notifications = 5
        self.achievement_monitor = SimpleNamespace(
            details_cache={},
            get_achievement_details=AsyncMock(return_value={}),
            get_player_achievements=AsyncMock(return_value={"FORGE20_SAW"}),
            render_achievement_image=AsyncMock(return_value=b"fake-png"),
        )
        self.API_KEY = "test_key"
        self.notify_sessions = {"1001": "aiocqhttp:GroupMessage:0_1001"}
        self.push_groups = {}
        self.context = SimpleNamespace(send_message=AsyncMock(return_value=True))


class AchievementNotificationTest(unittest.IsolatedAsyncioTestCase):
    async def _send(self, plugin, achievements):
        result = await plugin.notify_new_achievements(
            group_id="1001",
            steamid="76561198000000001",
            player_name="鸡",
            gameid="12345",
            game_name="ForgeTax",
            new_achievements=achievements,
        )

        self.assertTrue(result)
        plugin.context.send_message.assert_awaited_once()
        _, chain = plugin.context.send_message.await_args.args
        return chain.chain

    async def _send_and_read_text(self, plugin, achievements):
        parts = await self._send(plugin, achievements)
        self.assertEqual(len(parts), 1)
        self.assertIsInstance(parts[0], Plain)
        return parts[0].text

    async def test_text_only_uses_display_names_and_respects_limit(self):
        plugin = _Stub()
        plugin.max_achievement_notifications = 2
        plugin.achievement_monitor.details_cache[("1001", "12345")] = {
            "FORGE20_SAW": {"name": "初试锋芒"},
            "FORGE_FIRSTDEATH": {"name": ""},
            "FORGE_LAST": {"name": "最后一关"},
        }

        text = await self._send_and_read_text(
            plugin, ["FORGE20_SAW", "FORGE_FIRSTDEATH", "FORGE_LAST"]
        )

        self.assertEqual(text.splitlines(), [
            "🏆【鸡】在 ForgeTax 解锁成就：",
            "• 初试锋芒",
            "• FORGE_FIRSTDEATH",
        ])
        plugin.achievement_monitor.get_achievement_details.assert_not_awaited()
        plugin.achievement_monitor.render_achievement_image.assert_not_awaited()

    async def test_text_only_uses_achievement_id_when_details_fail(self):
        plugin = _Stub()
        plugin.achievement_monitor.get_achievement_details.side_effect = RuntimeError("Steam unavailable")

        text = await self._send_and_read_text(plugin, {"FORGE20_SAW"})

        self.assertEqual(text, "🏆【鸡】在 ForgeTax 解锁成就：\n• FORGE20_SAW")
        plugin.achievement_monitor.get_achievement_details.assert_awaited_once()

    async def test_image_mode_keeps_the_short_caption(self):
        for style in ("classic", "glass"):
            with self.subTest(style=style):
                plugin = _Stub()
                plugin.config.update(notify_send_image=True, image_render_style=style)
                plugin.achievement_monitor.details_cache[("1001", "12345")] = {
                    "FORGE20_SAW": {"name": "初试锋芒"},
                }

                plain, image = await self._send(plugin, {"FORGE20_SAW"})

                self.assertIsInstance(plain, Plain)
                self.assertEqual(plain.text, "🏆【鸡】在 ForgeTax 解锁成就：")
                self.assertIsInstance(image, Image)
                render = plugin.achievement_monitor.render_achievement_image
                render.assert_awaited_once()
                self.assertEqual(render.await_args.kwargs["style"], style)
