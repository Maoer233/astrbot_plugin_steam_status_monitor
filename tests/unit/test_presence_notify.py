"""Presence transitions, SID-level polling, and notifications with a mocked transport."""

import base64
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from astrbot.api.message_components import Image

from src.application.services.notification_tracking import NotificationTrackingMixin
from src.application.services.polling_tracking import PollingTrackingMixin
from src.domain.monitoring.presence import is_online, presence_transition
from tests.unit.test_status_change_quit import FakePlugin


class PresencePollPlugin(FakePlugin, PollingTrackingMixin):
    def __init__(self):
        super().__init__(None)
        self._last_round_logs = []
        self._flush_pending_end_notifications = AsyncMock()

    async def observe(self, status, at, *, request_started_at=None, skip_push=False):
        status_map = {} if status is None else {"s1": status}
        watchers = self._poll_watchers(self.group_steam_ids if skip_push else self.running_groups)
        if skip_push:
            self._apply_presence_observations(status_map, watchers, observed_at=at, skip_push=True)
            group_sids = self._polled_groups(watchers, watchers)
            return await self._apply_group_observations(group_sids, status_map, at, skip_push=True)
        started = at if request_started_at is None else request_started_at
        self._fetch_status_batch = AsyncMock(return_value=(status_map, started, at))
        return await self._poll_steam_batch(watchers)


def _enable_presence(plugin):
    plugin.config["enable_user_online_notify"] = True
    plugin.config["enable_user_offline_notify"] = True
    return plugin


def _build_send_plugin():
    plugin = NotificationTrackingMixin()
    plugin._plugin_version = "4.13.3"
    plugin.proxy = None
    plugin.config = {
        "notify_send_text": True, "notify_send_image": False,
        "enable_user_online_notify": True, "enable_user_offline_notify": True,
    }
    plugin.notify_sessions = {"g1": "test:GroupMessage:123"}
    plugin.push_groups = {}
    plugin.group_monitor_enabled = {}
    plugin._pending_end_notifications = {}
    plugin.sent = []

    async def send_message(session, chain):
        plugin.sent.append((session, chain))

    plugin.context = SimpleNamespace(send_message=send_message)
    return plugin


class PresenceTransitionTests(unittest.TestCase):
    def test_first_observation_returns_none(self):
        self.assertIsNone(presence_transition(None, {"personastate": 1}))

    def test_offline_to_online(self):
        self.assertEqual("online", presence_transition({"personastate": 0}, {"personastate": 1}).kind)

    def test_online_to_offline(self):
        self.assertEqual("offline", presence_transition({"personastate": 1}, {"personastate": 0}).kind)

    def test_every_valid_positive_state_is_online(self):
        for state in range(1, 7):
            self.assertTrue(is_online({"personastate": state}))
            self.assertIsNone(presence_transition({"personastate": 1}, {"personastate": state}))

    def test_game_overrides_persona(self):
        for state in (0, None, "bad"):
            self.assertTrue(is_online({"personastate": state, "gameid": "730"}))
            self.assertIsNone(presence_transition({"personastate": 1}, {"personastate": state, "gameid": "730"}))
        self.assertTrue(is_online({"gameid": "730"}))

    def test_missing_persona_is_unknown_in_both_directions(self):
        for unknown in (None, {}, {"gameid": None, "name": "P"}):
            self.assertIsNone(is_online(unknown))
            self.assertIsNone(presence_transition(unknown, {"personastate": 1}))
            self.assertIsNone(presence_transition({"personastate": 1}, unknown))

    def test_zero_gameid_does_not_override_persona(self):
        for gameid in (0, "0", None, ""):
            self.assertIs(is_online({"personastate": 0, "gameid": gameid}), False)
            self.assertTrue(is_online({"personastate": 1, "gameid": gameid}))

    def test_malformed_persona_is_unknown_not_offline(self):
        for value in (None, "bad", "0", False, -1, 7, 0.0, float("inf"), {}):
            with self.subTest(value=value):
                self.assertIsNone(is_online({"personastate": value}))
                self.assertIsNone(presence_transition({"personastate": 1}, {"personastate": value}))

    def test_invisible_gaming_then_online_is_no_change(self):
        self.assertIsNone(presence_transition({"personastate": 0, "gameid": "730"}, {"personastate": 1}))

    def test_zero_gameid_transition_counts_as_offline(self):
        self.assertEqual(
            "offline",
            presence_transition(
                {"personastate": 1, "gameid": 0}, {"personastate": 0, "gameid": 0}
            ).kind,
        )
        self.assertIsNone(
            presence_transition(
                {"personastate": 1, "gameid": 0}, {"personastate": 1, "gameid": 0}
            )
        )


class PresenceNotifyTests(unittest.IsolatedAsyncioTestCase):
    def new_plugin(self):
        return _enable_presence(PresencePollPlugin())

    async def _check(self, status, baseline, *, config=None, skip_push=False):
        plugin = self.new_plugin()
        plugin.config.update(config or {})
        if baseline is not None:
            await plugin.observe(baseline, 1500, skip_push=True)
        await plugin.observe(status, 1700, skip_push=skip_push)
        return plugin

    async def test_online_transition_enqueues_notification(self):
        plugin = await self._check({"personastate": 1, "name": "P"}, {"personastate": 0})
        online, = plugin._pending_end_notifications["g1"]
        self.assertEqual(("online", "s1", "P", 1700), tuple(online[key] for key in ("type", "sid", "name", "event_time")))
        self.assertTrue(online["_round_id"])
        self.assertTrue(online["_event_id"])

    async def test_offline_transition_waits_for_post_deadline_snapshot(self):
        plugin = self.new_plugin()
        await plugin.observe({"personastate": 1}, 1000, skip_push=True)
        await plugin.observe({"personastate": 0}, 2200)
        self.assertFalse(plugin._pending_end_notifications)
        pending = plugin._presence_pending_offline["s1"]
        self.assertEqual(2200, pending["detected_at"])
        self.assertEqual(2380, pending["deadline"])
        self.assertEqual(20.0, pending["online_minutes"])
        self.assertNotIn("s1", plugin._presence_online_since)

        await plugin.observe({"personastate": 0}, 2381, request_started_at=2370)
        self.assertFalse(plugin._pending_end_notifications, "pre-deadline request crossed deadline")
        await plugin.observe(None, 2440)
        await plugin.observe({"personastate": "bad"}, 2500)
        self.assertEqual(2381, pending["last_seen_offline_at"])
        self.assertFalse(plugin._pending_end_notifications)
        await plugin.observe({"personastate": 0}, 2560)
        offline, = plugin._pending_end_notifications["g1"]
        self.assertEqual("offline", offline["type"])
        self.assertEqual(2200, offline["event_time"])
        self.assertEqual(20.0, offline["online_minutes"])
        self.assertFalse(plugin._presence_pending_offline)
        self.assertFalse(plugin._presence_online_since)

    async def test_pending_sid_joins_whole_minute_poll_without_ordinary_polls(self):
        plugin = self.new_plugin()
        await plugin.observe({"personastate": 1}, 1000, skip_push=True)
        await plugin.observe({"personastate": 0}, 1201)
        plugin.next_poll_time["g1"]["s1"] = 3000
        watchers = plugin._poll_watchers(plugin.running_groups)
        self.assertEqual({"s1": ["g1"]}, plugin._select_polling_sids(1260, watchers))
        await plugin.observe({"personastate": 0}, 1380)
        self.assertFalse(plugin._pending_end_notifications)
        self.assertEqual({"s1": ["g1"]}, plugin._select_polling_sids(1440, watchers))
        await plugin.observe({"personastate": 0}, 1440)
        self.assertEqual(["offline"], [item["type"] for item in plugin._pending_end_notifications["g1"]])

    async def test_window_return_is_order_independent_with_divergent_group_snapshots(self):
        for ordered in (("g1", "g2"), ("g2", "g1")):
            with self.subTest(order=ordered):
                plugin = self.new_plugin()
                plugin.group_steam_ids = {gid: ["s1", "s1"] for gid in ordered}
                plugin.running_groups = ordered
                await plugin.observe({"personastate": 1}, 900, skip_push=True)
                # Only g1 consumed the offline snapshot; g2's group baseline still shows online.
                plugin._fetch_status_batch = AsyncMock(return_value=({"s1": {"personastate": 0}}, 1000, 1000))
                await plugin._poll_steam_batch({"s1": ["g1"]})
                self.assertEqual(1, plugin.group_last_states["g2"]["s1"]["personastate"])
                plugin._save_presence_state = Mock()
                await plugin.observe({"personastate": 1}, 1100)
                plugin._save_presence_state.assert_called_once()
                self.assertEqual({"s1": 900}, plugin._presence_online_since)
                self.assertFalse(plugin._presence_pending_offline)
                self.assertFalse(plugin._pending_end_notifications)

    async def test_multi_group_candidates_share_one_identity_but_keep_separate_targets(self):
        plugin = self.new_plugin()
        plugin.group_steam_ids = {"g1": ["s1"], "g2": ["s1"]}
        plugin.running_groups = ["g2", "g1"]
        await plugin.observe({"personastate": 0}, 1000, skip_push=True)
        await plugin.observe({"personastate": 1}, 1100)
        first, second = [plugin._pending_end_notifications[gid][0] for gid in ("g1", "g2")]
        self.assertEqual(first["_event_id"], second["_event_id"])
        self.assertEqual(first["_round_id"], second["_round_id"])
        self.assertNotEqual(first["_target_key"], second["_target_key"])
        plugin._pending_end_notifications.clear()
        await plugin.observe({"personastate": 0}, 1200)
        await plugin.observe({"personastate": 0}, 1380)
        first, second = [plugin._pending_end_notifications[gid][0] for gid in ("g1", "g2")]
        self.assertEqual(first["_event_id"], second["_event_id"])
        self.assertEqual(first["_round_id"], second["_round_id"])
        self.assertEqual("offline", first["type"])

    async def test_disabled_and_stopped_groups_are_not_offline_targets(self):
        plugin = self.new_plugin()
        plugin.group_steam_ids = {"g1": ["s1"], "g2": ["s1"], "g3": ["s1"]}
        plugin.notify_sessions["g3"] = "test:GroupMessage:103"
        plugin.running_groups = {"g1", "g2", "g3"}
        await plugin.observe({"personastate": 1}, 1600, skip_push=True)
        await plugin.observe({"personastate": 0}, 1700)
        plugin.group_monitor_enabled = {"g2": False}
        plugin.running_groups.remove("g3")
        await plugin.observe({"personastate": 0}, 1880)
        self.assertEqual({"g1"}, set(plugin._pending_end_notifications))

    async def test_offline_switch_disables_an_existing_pending(self):
        plugin = await self._check({"personastate": 0}, {"personastate": 1})
        self.assertIn("s1", plugin._presence_pending_offline)
        plugin.config["enable_user_offline_notify"] = False
        await plugin.observe({"personastate": 0}, 1880)
        self.assertFalse(plugin._pending_end_notifications)
        self.assertFalse(plugin._presence_pending_offline)

    async def test_same_online_state_preserves_online_since(self):
        plugin = await self._check({"personastate": 1}, {"personastate": 3})
        self.assertEqual(1500, plugin._presence_online_since["s1"])
        self.assertFalse(plugin._pending_end_notifications)

    async def test_first_observation_ignores_stale_group_snapshot(self):
        plugin = self.new_plugin()
        plugin.group_last_states["g1"]["s1"] = {"personastate": 0, "name": "Old"}
        await plugin.observe(None, 1600)
        await plugin.observe({"name": "P"}, 1650)
        self.assertEqual(0, plugin.group_last_states["g1"]["s1"]["personastate"])
        self.assertFalse(plugin._presence_known_online)
        await plugin.observe({"personastate": 1, "name": "P"}, 1700)
        self.assertFalse(plugin._pending_end_notifications)
        self.assertEqual(1, plugin.group_last_states["g1"]["s1"]["personastate"])

    async def test_skip_push_updates_baseline_and_online_start_only(self):
        plugin = await self._check({"personastate": 1}, {"personastate": 0}, skip_push=True)
        self.assertFalse(plugin._pending_end_notifications)
        self.assertEqual(1700, plugin._presence_online_since["s1"])
        self.assertEqual(1, plugin.group_last_states["g1"]["s1"]["personastate"])
        await plugin.observe({"personastate": 0}, 1800, skip_push=True)
        self.assertFalse(plugin._pending_end_notifications)
        self.assertFalse(plugin._presence_pending_offline)
        self.assertFalse(plugin._presence_online_since)

    async def test_start_and_online_enqueue_as_separate_same_round_candidates(self):
        status = {"gameid": "730", "personastate": 1, "name": "P", "gameextrainfo": "CS2"}
        plugin = await self._check(status, {"personastate": 0})
        events = {n["type"]: n for n in plugin._pending_end_notifications["g1"]}
        self.assertEqual({"start", "online"}, set(events))
        self.assertTrue(events["start"]["_round_id"])
        self.assertEqual(events["online"]["_round_id"], events["start"]["_round_id"])
        self.assertNotEqual(events["online"]["_event_id"], events["start"]["_event_id"])

    async def test_duration_clocks_are_kept_even_with_default_opt_out(self):
        plugin = PresencePollPlugin()
        await plugin.observe({"personastate": 0}, 1600, skip_push=True)
        await plugin.observe({"personastate": 1}, 1700)
        self.assertEqual(1700, plugin._presence_online_since["s1"])
        await plugin.observe({"personastate": 0}, 1900)
        self.assertFalse(plugin._presence_pending_offline)
        self.assertFalse(plugin._pending_end_notifications)
        self.assertFalse(plugin._presence_online_since)

    async def test_image_only_glass_candidate_includes_avatar_url(self):
        plugin = await self._check(
            {"personastate": 1, "avatarfull": "https://cdn.example.invalid/a.jpg"}, {"personastate": 0},
            config={"notify_send_text": False, "notify_send_image": True, "image_render_style": "glass"},
        )
        online, = plugin._pending_end_notifications["g1"]
        self.assertEqual("https://cdn.example.invalid/a.jpg", online["avatar_url"])

    async def test_no_channel_or_classic_pre_filter_at_enqueue(self):
        plugin = await self._check(
            {"personastate": 1}, {"personastate": 0},
            config={"notify_send_text": False, "notify_send_image": True, "image_render_style": "classic"},
        )
        self.assertEqual(["online"], [item["type"] for item in plugin._pending_end_notifications["g1"]])

    async def test_failed_state_commit_does_not_enqueue_uncommitted_notification(self):
        plugin = self.new_plugin()
        await plugin.observe({"personastate": 0}, 1000)
        plugin._save_presence_state = Mock(return_value=False)
        await plugin.observe({"personastate": 1}, 1200)
        plugin._save_presence_state.assert_called_once()
        self.assertFalse(plugin._pending_end_notifications)

    async def test_direct_recheck_within_window_keeps_pending_and_clamps_poll(self):
        # 兼容直调路径（check_status_change 不带 observed_at）仍做 60 秒复查钳制。
        plugin = self.new_plugin()
        plugin.group_last_states["g1"]["s1"] = {"personastate": 1}
        clock = "src.application.services.status_change_tracking.time.time"
        with patch(clock, return_value=1000):
            await plugin.check_status_change(
                "g1", single_sid="s1", status_override={"personastate": 0, "name": "P"}
            )
        with patch(clock, return_value=1100):
            await plugin.check_status_change(
                "g1", single_sid="s1", status_override={"personastate": 0, "name": "P"}
            )
        self.assertIn("s1", plugin._presence_pending_offline)
        self.assertLessEqual(plugin.next_poll_time["g1"]["s1"], 1100 + 60)
        self.assertNotIn("g1", plugin._pending_end_notifications)

    async def test_settle_before_deadline_does_not_push(self):
        plugin = await self._check({"personastate": 0, "name": "P"}, {"personastate": 1})
        plugin._settle_pending_offline_presence(1700 + 179)
        self.assertNotIn("g1", plugin._pending_end_notifications)
        self.assertIn("s1", plugin._presence_pending_offline)

    async def test_settle_defers_stale_observation(self):
        plugin = await self._check({"personastate": 0, "name": "P"}, {"personastate": 1})
        plugin._settle_pending_offline_presence(1700 + 180)
        # 最后一次离线观测已过期（>75s）：保留待定，等待下一轮新鲜快照。
        self.assertIn("s1", plugin._presence_pending_offline)
        self.assertNotIn("g1", plugin._pending_end_notifications)

    async def test_settle_enqueues_for_every_monitoring_group(self):
        plugin = self.new_plugin()
        plugin.group_steam_ids = {"g1": ["s1"], "g2": ["s1"]}
        plugin.running_groups = {"g1", "g2"}
        await plugin.observe({"personastate": 1}, 1500, skip_push=True)
        await plugin.observe({"personastate": 0}, 1700)
        await plugin.observe({"personastate": 0}, 1820)
        plugin.group_monitor_enabled = {"g1": True, "g2": False}
        plugin._settle_pending_offline_presence(1880)
        self.assertEqual(["offline"], [n["type"] for n in plugin._pending_end_notifications["g1"]])
        self.assertNotIn("g2", plugin._pending_end_notifications)

    async def test_multi_group_offline_merge_preserves_earliest_window(self):
        plugin = self.new_plugin()
        plugin.group_steam_ids = {"g1": ["s1"], "g2": ["s1"]}
        plugin.running_groups = {"g1", "g2"}
        await plugin.observe({"personastate": 1}, 900, skip_push=True)
        await plugin.observe({"personastate": 0, "name": "P"}, 1000)
        await plugin.observe({"personastate": 0, "name": "P"}, 1060)
        pending = plugin._presence_pending_offline["s1"]
        self.assertEqual(1000, pending["detected_at"])
        self.assertEqual(1180, pending["deadline"])
        self.assertAlmostEqual(1.67, pending["online_minutes"], places=2)
        self.assertEqual(1060, pending["last_seen_offline_at"])

    async def test_skip_push_offline_keeps_pending_after_restart(self):
        plugin = self.new_plugin()
        plugin.group_steam_ids = {"g1": ["s1"], "g2": ["s1"]}
        plugin.running_groups = {"g1", "g2"}
        plugin.group_last_states = {
            "g1": {"s1": {"personastate": 0}},
            "g2": {"s1": {"personastate": 1}},
        }
        plugin._presence_pending_offline["s1"] = {
            "detected_at": 900,
            "deadline": 1080,
            "last_seen_offline_at": 900,
            "online_since": 800,
            "online_minutes": 1.67,
            "name": "P",
        }
        await plugin.observe({"personastate": 0, "name": "P"}, 1000, skip_push=True)
        pending = plugin._presence_pending_offline["s1"]
        self.assertEqual(1080, pending["deadline"])
        self.assertAlmostEqual(1.67, pending["online_minutes"], places=2)
        self.assertEqual(1000, pending["last_seen_offline_at"])
        self.assertNotIn("g2", plugin._pending_end_notifications)


class PresenceSendTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.plugin = _build_send_plugin()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.plugin.data_dir = temp.name

    async def test_presence_lines_sent_as_merged_text(self):
        failed = await self.plugin._send_merged_notification(
            "g1", [
                {"type": "online", "sid": "s1", "name": "小明", "event_time": 1000, "online_minutes": None},
                {"type": "offline", "sid": "s2", "name": "小红", "event_time": 1000, "online_minutes": 133.0},
            ],
        )
        self.assertEqual([], failed)
        self.assertEqual(1, len(self.plugin.sent))
        _, chain = self.plugin.sent[0]
        texts = [component.text for component in chain.chain]
        self.assertTrue(any("【小明】已上线" in text for text in texts))
        self.assertTrue(any("【小红】已离线" in text and "本次在线 2.2小时" in text for text in texts))

    async def test_offline_without_duration_has_no_suffix(self):
        item = {"type": "offline", "sid": "s3", "name": "小刚", "event_time": 1000, "online_minutes": None}
        self.assertEqual([], await self.plugin._send_merged_notification("g1", [item]))
        self.assertTrue(self.plugin.sent[0][1].chain[0].text.endswith("【小刚】已离线\n"))

    async def test_presence_event_key_distinguishes_transitions(self):
        first = self.plugin._notification_event_key({"type": "offline", "sid": "s1", "event_time": 1000}, "sess")
        second = self.plugin._notification_event_key({"type": "offline", "sid": "s1", "event_time": 2000}, "sess")
        self.assertNotEqual(first, second)

    async def test_text_disabled_drops_presence_without_retry_in_classic_mode(self):
        self.plugin.config.update({"notify_send_text": False, "notify_send_image": True, "image_render_style": "classic"})
        failed = await self.plugin._send_merged_notification("g1", [{"type": "online", "sid": "s1", "name": "小明"}])
        self.assertEqual([], failed)
        self.assertEqual([], self.plugin.sent)

    async def test_text_disabled_sends_presence_bytes_in_glass_mode(self):
        self.plugin.config.update({
            "notify_send_text": False, "notify_send_image": True,
            "image_render_style": "glass", "enable_presence_image": True,
        })
        png = b"\x89PNG\r\n\x1a\nfixture"
        with patch("src.application.services.notification_tracking.render_presence", new=AsyncMock(return_value=png)):
            failed = await self.plugin._send_merged_notification("g1", [{"type": "offline", "sid": "s1", "name": "小明"}])
        self.assertEqual([], failed)
        _, chain = self.plugin.sent[0]
        component, = chain.chain
        self.assertIsInstance(component, Image)
        self.assertTrue(component.file.startswith("base64://"))
        self.assertEqual(png, base64.b64decode(component.file.removeprefix("base64://")))

    async def test_presence_render_failure_retries_when_image_only_glass(self):
        self.plugin.config.update({
            "notify_send_text": False, "notify_send_image": True,
            "image_render_style": "glass", "enable_presence_image": True,
        })
        self.plugin._render_notification_image = AsyncMock(return_value=None)
        failed = await self.plugin._send_merged_notification("g1", [{"type": "online", "sid": "s1", "name": "小明"}])
        self.assertEqual(1, len(failed))
        self.assertEqual([], self.plugin.sent)

    async def test_render_notification_image_respects_style_and_switch(self):
        png = b"\x89PNG\r\n\x1a\nfixture"
        with patch("src.application.services.notification_tracking.render_presence", new=AsyncMock(return_value=png)) as render:
            self.plugin.config.update({"notify_send_image": True, "image_render_style": "classic"})
            self.assertIsNone(await self.plugin._render_notification_image({"type": "online", "sid": "s1"}))
            self.assertIsNone(await self.plugin._render_notification_image({"type": "offline", "sid": "s1"}))
            self.plugin.config.update({"image_render_style": "glass", "enable_presence_image": False})
            self.assertIsNone(await self.plugin._render_notification_image({"type": "online", "sid": "s1"}))
            render.assert_not_awaited()
            self.plugin.config["enable_presence_image"] = True
            self.assertEqual(png, await self.plugin._render_notification_image({"type": "online", "sid": "s1"}))

    async def test_r2_r3_pairing_uses_shared_round_without_swallowing_filtered_start(self):
        plugin = _enable_presence(PresencePollPlugin())
        await plugin.observe({"personastate": 0}, 1000, skip_push=True)
        await plugin.observe({"gameid": "730", "personastate": 1, "gameextrainfo": "CS2", "name": "小明"}, 1100)
        candidates = plugin._pending_end_notifications["g1"]
        self.assertEqual({"online", "start"}, {item["type"] for item in candidates})
        # The enqueue snapshot had start enabled. Turn it off before actual assembly.
        self.plugin.config["enable_game_start_notify"] = False
        self.plugin.notify_sessions = plugin.notify_sessions
        await self.plugin._send_merged_notification("g1", candidates)
        self.assertIn("已上线", self.plugin.sent[0][1].chain[0].text)


if __name__ == "__main__":
    unittest.main()
