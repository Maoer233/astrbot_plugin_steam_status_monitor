import asyncio
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from astrbot.api.message_components import Image, Plain

from src.application.services import achievement_tracking
from src.application.services.achievement_tracking import AchievementTrackingMixin
from src.application.services.notification_tracking import NotificationTrackingMixin


class _Stub(NotificationTrackingMixin, AchievementTrackingMixin):
    """main 的通知用例与 PR74 的多目标/重试用例共用的真实 mixin 夹具。"""

    def __init__(self):
        self.config = {"notify_send_text": True, "notify_send_image": False}
        self.group_achievement_enabled = {"1001": True}
        self.max_achievement_notifications = 5
        self.achievement_monitor = MagicMock()
        self.achievement_monitor.details_cache = {}
        self.achievement_monitor.get_achievement_details = AsyncMock(return_value={})
        self.achievement_monitor.get_player_achievements = AsyncMock(return_value={"FORGE20_SAW"})
        self.achievement_monitor.render_achievement_image = AsyncMock(return_value=b"fake-png")
        self.achievement_monitor.is_blacklisted.return_value = False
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


class AchievementDeliveryTests(unittest.IsolatedAsyncioTestCase):
    key = ("1001", "42", "1")
    main = "aiocqhttp:GroupMessage:0_1001"
    push = "test:GroupMessage:7_2002"
    other = "test:GroupMessage:team_openid"

    def setUp(self):
        p = self.plugin = _Stub()
        p.notify_sessions.update({"2002": self.push, "team_openid": self.other,
                                  "3003": "test:GroupMessage:0_3003", "4004": "bad"})
        p.group_monitor_enabled = {"3003": False}
        p.group_steam_ids = {"1001": ["42", "43"]}
        p.push_groups = {"42": ["2002", "team_openid", "2002", "3003", "4004"], "43": ["2002"]}
        p.notification_overrides = {}
        p.achievement_snapshots = {self.key: ["base"]}
        p.achievement_poll_tasks = {}
        p.achievement_monitor.is_blacklisted.return_value = False
        p.achievement_monitor.get_player_achievements = AsyncMock(return_value=["base", "first"])
        p.achievement_monitor.get_achievement_details.return_value = {}
        clock_patch = patch.object(achievement_tracking, "datetime")
        self.clock = clock_patch.start()
        self.addCleanup(clock_patch.stop)
        self.clock.now.return_value = datetime(2026, 1, 1, 23, 30)

    def messages(self):
        return {call.args[0]: call.args[1].chain[0].text
                for call in self.plugin.context.send_message.await_args_list}

    async def poll_once(self):
        p = self.plugin
        before = p.achievement_monitor.get_player_achievements.await_count
        with patch.object(achievement_tracking.asyncio, "sleep", side_effect=[None, asyncio.CancelledError()]):
            await p.achievement_periodic_check(*self.key, "P", "Game")
        self.assertEqual(p.achievement_monitor.get_player_achievements.await_count, before + 1)

    async def test_legacy_switches_are_per_recipient_and_deduplicate(self):
        p = self.plugin
        p.group_achievement_enabled = {"1001": False, "team_openid": False}
        await self.poll_once()
        self.assertEqual(list(self.messages()), [self.push])
        p.context.send_message.assert_awaited_once()
        self.assertEqual(p.achievement_snapshots[self.key], ["base", "first"])

    async def test_player_override_is_scoped_to_recipient_not_collection(self):
        p = self.plugin
        p.config.update(enable_achievement_poll=False, notify_quiet_hours="23,8")
        p.group_achievement_enabled["2002"] = False
        p.notification_overrides = {
            "2002": {"players": {"42": {"types": {"achievement": True}, "notify_quiet_hours": "0,0"}}},
            "team_openid": {"notify_quiet_hours": "0,0", "types": {"achievement": False}},
        }
        with patch.object(achievement_tracking, "in_quiet_hours", return_value=True):
            for sid in ("42", "43"):
                self.assertTrue(await p.notify_new_achievements("1001", sid, "P", "1", "Game", ["first"]))
        p.context.send_message.assert_awaited_once()
        self.assertEqual(list(self.messages()), [self.push])
        p.achievement_monitor.get_player_achievements.assert_not_awaited()

    async def test_all_quiet_advances_without_detail_render_or_morning_replay(self):
        p = self.plugin
        p.config["notify_send_image"] = True
        p.notification_overrides = {gid: {"notify_quiet_hours": "23,8"} for gid in p.notify_sessions}
        await self.poll_once()
        self.assertEqual(p.achievement_snapshots[self.key], ["base", "first"])
        self.clock.now.return_value = datetime(2026, 1, 2, 8)
        await self.poll_once()
        p.achievement_monitor.get_achievement_details.assert_not_awaited()
        p.achievement_monitor.render_achievement_image.assert_not_called()
        p.context.send_message.assert_not_awaited()

    async def test_partial_failure_retries_only_failed_items_and_sessions(self):
        p = self.plugin
        p.notification_overrides = {"team_openid": {"notify_quiet_hours": "23,8"}}

        async def send(session, chain):
            if session == self.push:
                raise RuntimeError("offline")

        p.context.send_message.side_effect = send
        await self.poll_once()
        self.assertEqual(set(self.messages()), {self.main, self.push})
        self.assertEqual(p.achievement_snapshots[self.key], ["base"])
        p.context.send_message.reset_mock(side_effect=True)
        self.clock.now.return_value = datetime(2026, 1, 2, 8)
        unlocked = ["base", "first", "second"]
        p.achievement_monitor.get_player_achievements.return_value = unlocked
        await self.poll_once()
        messages = self.messages()
        self.assertEqual(p.context.send_message.await_count, 3)
        self.assertIn("first", messages[self.push])
        self.assertNotIn("first", messages[self.main])
        self.assertNotIn("first", messages[self.other])
        self.assertTrue(all("second" in text for text in messages.values()))
        self.assertEqual(p.achievement_snapshots[self.key], unlocked)
        self.assertEqual(p.achievement_monitor.get_achievement_details.await_count, 2)
        await self.poll_once()
        self.assertEqual(p.context.send_message.await_count, 3)

    async def test_failed_recipient_muted_before_retry_is_consumed(self):
        p = self.plugin
        p.context.send_message.return_value = False
        await self.poll_once()
        self.assertEqual(p.achievement_snapshots[self.key], ["base"])
        p.group_achievement_enabled = {gid: False for gid in p.notify_sessions}
        p.context.send_message.reset_mock()
        await self.poll_once()
        self.assertEqual(p.achievement_snapshots[self.key], ["base", "first"])
        p.context.send_message.assert_not_awaited()

    async def test_recheck_after_detail_lookup_respects_removed_route_and_switch(self):
        p = self.plugin

        async def details(*args, **kwargs):
            p.push_groups["42"] = ["2002"]
            p.group_achievement_enabled["1001"] = False
            return {}

        p.achievement_monitor.get_achievement_details.side_effect = details
        await self.poll_once()
        self.assertEqual(list(self.messages()), [self.push])
        self.assertEqual(p.achievement_snapshots[self.key], ["base", "first"])

    async def test_final_check_uses_captured_failed_targets_not_reopened_game(self):
        p = self.plugin
        p.context.send_message.side_effect = [True, False, True]
        await self.poll_once()
        captured = p.achievement_snapshots.pop(self.key)
        fresh = p.achievement_snapshots[self.key] = ["fresh"]
        p.achievement_poll_tasks[self.key] = object()
        p.context.send_message.reset_mock(side_effect=True)
        with patch.object(achievement_tracking.asyncio, "sleep", return_value=None):
            await p.achievement_delayed_final_check(*self.key, "P", "Game", achievements_a=captured)
        self.assertEqual(list(self.messages()), [self.push])
        self.assertIs(p.achievement_snapshots[self.key], fresh)
        p.achievement_monitor.clear_game_achievements.assert_not_called()

    async def test_no_valid_session_keeps_snapshot(self):
        p = self.plugin
        p.notify_sessions.clear()
        await self.poll_once()
        self.assertEqual(p.achievement_snapshots[self.key], ["base"])
        p.context.send_message.assert_not_awaited()
        p.achievement_monitor.get_achievement_details.assert_not_awaited()

    async def test_image_batches_share_one_lookup_and_one_render_per_identical_payload(self):
        p = self.plugin
        p.config["notify_send_image"] = True
        p.achievement_monitor.get_achievement_details.return_value = {"first": {"name": "First"}}
        p.achievement_monitor.render_achievement_image = AsyncMock(return_value=b"fixture")
        # 合并后成就图走 Image.fromBytes(bytes)，不再写临时文件或走 fromFileSystem。
        with patch.object(achievement_tracking, "resolve_font_path", return_value="fixture"):
            self.assertTrue(await p.notify_new_achievements("1001", "42", "P", "1", "Game", ["first"]))
        self.assertEqual(p.context.send_message.await_count, 3)
        p.achievement_monitor.get_achievement_details.assert_awaited_once()
        p.achievement_monitor.get_player_achievements.assert_awaited_once()
        p.achievement_monitor.render_achievement_image.assert_awaited_once()
