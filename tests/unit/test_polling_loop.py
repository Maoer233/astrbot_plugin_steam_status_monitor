import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from src.application.services.polling_tracking import PollingTrackingMixin
from src.application.services.session_service import SessionService
from src.infrastructure.persistence.plugin_data import PersistenceMixin


class FakePollingPlugin(PollingTrackingMixin):
    def __init__(self):
        self.ticks = []
        self.flushes = 0

        class _Sessions:
            def __init__(self, outer):
                self._outer = outer

            async def tick_due(self, now):
                self._outer.ticks.append(now)

        self.session_service = _Sessions(self)

    async def fetch_player_statuses_batch(self, steam_ids):
        await asyncio.sleep(0.04)
        return {steam_ids[0]: {"gameid": "1"}}

    async def _flush_pending_end_notifications(self):
        self.flushes += 1


class PollingLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_fetch_keeps_ticking_while_steam_request_blocks(self):
        plugin = FakePollingPlugin()
        result = await plugin._fetch_statuses_while_ticking(["sid"], tick_interval=0.01)
        self.assertEqual(result, {"sid": {"gameid": "1"}})
        self.assertGreaterEqual(len(plugin.ticks), 1)
        self.assertGreaterEqual(plugin.flushes, 1)

    async def test_failed_tick_cancels_and_joins_steam_fetch(self):
        plugin = FakePollingPlugin()
        entered = asyncio.Event()
        released = asyncio.Event()

        async def fetch(_sids):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                released.set()

        plugin.fetch_player_statuses_batch = fetch
        plugin.session_service.tick_due = AsyncMock(side_effect=RuntimeError("tick failed"))
        with self.assertRaisesRegex(RuntimeError, "tick failed"):
            await plugin._fetch_statuses_while_ticking(["s1"], tick_interval=0.01)
        self.assertTrue(entered.is_set())
        self.assertTrue(released.is_set())

    async def test_normal_poll_waits_for_all_startup_group_observations(self):
        from tests.unit.test_presence_notify import PresencePollPlugin, _enable_presence

        plugin = _enable_presence(PresencePollPlugin())
        plugin.group_last_states["g1"]["s1"] = {"personastate": 0}
        plugin.fetch_player_statuses_batch = AsyncMock(return_value={"s1": {"personastate": 1}})
        plugin.session_service.tick_due = AsyncMock()
        entered, release, minute_sleep = asyncio.Event(), asyncio.Event(), asyncio.Event()
        actual_handle = plugin.session_service.handle

        async def hydrate(*args, **kwargs):
            entered.set()
            await release.wait()
            return await actual_handle(*args, **kwargs)

        async def sleep(seconds):
            if seconds != 10:
                minute_sleep.set()
                await asyncio.Future()

        plugin.session_service.handle = hydrate
        asyncio_module = SimpleNamespace(**{name: getattr(asyncio, name) for name in (
            "CancelledError", "gather", "shield",
        )}, sleep=sleep)
        with patch("src.application.services.polling_tracking.asyncio", asyncio_module), patch(
            "src.application.services.polling_tracking.time", SimpleNamespace(time=lambda: 1159),
        ):
            hydration = plugin._init_poll_task = asyncio.create_task(plugin.init_poll_time_once())
            normal = asyncio.create_task(plugin.global_poll_and_log_loop())
            try:
                await asyncio.wait_for(entered.wait(), timeout=1)
                self.assertFalse(normal.done())
                self.assertFalse(minute_sleep.is_set())
                plugin.session_service.tick_due.assert_not_awaited()
                plugin._flush_pending_end_notifications.assert_not_awaited()
                self.assertFalse(plugin._pending_end_notifications)
                release.set()
                await asyncio.wait_for(minute_sleep.wait(), timeout=1)
                self.assertTrue(hydration.done())
                self.assertEqual({"s1": True}, plugin._presence_known_online)
                self.assertFalse(plugin._pending_end_notifications)
            finally:
                normal.cancel()
                hydration.cancel()
                await asyncio.gather(normal, hydration, return_exceptions=True)

    async def test_minute_tick_discards_stale_pending_without_watchers_or_query(self):
        from tests.unit.test_presence_notify import PresencePollPlugin, _enable_presence

        plugin = _enable_presence(PresencePollPlugin())
        plugin.running_groups.clear()
        plugin._presence_pending_offline["s1"] = {"detected_at": 100, "deadline": 280, "last_seen_offline_at": 100}
        plugin._save_presence_state = Mock()
        plugin.fetch_player_statuses_batch = AsyncMock()

        async def sleep(seconds):
            if seconds == 40:
                raise asyncio.CancelledError

        asyncio_module = SimpleNamespace(CancelledError=asyncio.CancelledError, sleep=sleep)
        with patch("src.application.services.polling_tracking.asyncio", asyncio_module), patch(
            "src.application.services.polling_tracking.time", SimpleNamespace(time=lambda: 1080),
        ), self.assertRaises(asyncio.CancelledError):
            await plugin.global_poll_and_log_loop()
        self.assertFalse(plugin._presence_pending_offline)
        plugin._save_presence_state.assert_called_once()
        plugin.fetch_player_statuses_batch.assert_not_awaited()

    async def test_cancel_and_await_stops_background_loop(self):
        ran = {"n": 0}

        async def loop():
            try:
                while True:
                    ran["n"] += 1
                    await asyncio.sleep(0.01)
            except asyncio.CancelledError:
                raise

        task = asyncio.create_task(loop())
        await asyncio.sleep(0.03)
        pending = []
        if not task.done():
            task.cancel()
            pending.append(task)
        await asyncio.gather(*pending, return_exceptions=True)
        stopped = ran["n"]
        await asyncio.sleep(0.03)
        self.assertEqual(stopped, ran["n"])
        self.assertTrue(task.done())


class GroupSwitchPersistenceTests(unittest.TestCase):
    @staticmethod
    def _persistence_plugin(tmp):
        plugin = PersistenceMixin()
        plugin.data_dir = tmp
        plugin.group_steam_ids = {"g1": ["s1"]}
        plugin.group_last_states = {}
        plugin.group_last_quit_times = {}
        plugin.group_pending_logs = {}
        plugin.group_recent_games = {}
        plugin.playing_sessions = {}
        plugin._session_meta = {}
        plugin.session_service = SessionService(plugin)
        return plugin

    def test_existing_session_store_prevents_reimporting_legacy_pending_quit(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "playing_sessions.json").write_text("{}", encoding="utf-8")
            Path(tmp, "group_g1_pending_quit.json").write_text(json.dumps({
                "s1": {
                    "A": {
                        "quit_time": 1100,
                        "start_time": 1000,
                        "name": "P",
                        "game_name": "GameA",
                        "notified": False,
                    }
                }
            }), encoding="utf-8")
            plugin = self._persistence_plugin(tmp)

            plugin._load_persistent_data()

            self.assertIsNone(plugin.session_service.get("g1", "s1"))

    def test_first_upgrade_migrates_legacy_sessions_and_creates_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "group_g1_pending_quit.json").write_text(json.dumps({
                "s1": {
                    "A": {
                        "quit_time": 1100,
                        "start_time": 1000,
                        "name": "P",
                        "game_name": "GameA",
                        "notified": False,
                    }
                }
            }), encoding="utf-8")
            plugin = self._persistence_plugin(tmp)

            plugin._load_persistent_data()

            self.assertEqual("confirming_exit", plugin.session_service.get("g1", "s1").state)
            self.assertTrue(Path(tmp, "playing_sessions.json").exists())

    def test_monitor_switch_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = PersistenceMixin()
            plugin.data_dir = tmp
            plugin.group_monitor_enabled = {"415912885": False}
            plugin.group_achievement_enabled = {"415912885": True}
            plugin._save_group_switches()

            payload = json.loads(Path(tmp, "group_switches.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["monitor"]["415912885"], False)

            restored = PersistenceMixin()
            restored.data_dir = tmp
            restored._load_group_switches()
            self.assertFalse(restored.group_monitor_enabled["415912885"])
            self.assertTrue(restored.group_achievement_enabled["415912885"])


class PresenceRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def _new_plugin(self, data_dir, now):
        from tests.unit.test_presence_notify import PresencePollPlugin, _enable_presence

        class PersistentPollPlugin(PersistenceMixin, PresencePollPlugin):
            # The tests only persist Presence state. Do not write unrelated group files.
            def _save_persistent_data(self, force=False):
                pass

        plugin = _enable_presence(PersistentPollPlugin())
        plugin.data_dir = data_dir
        with patch("src.infrastructure.persistence.plugin_data.time", SimpleNamespace(time=lambda: now)):
            plugin._load_presence_state()
        return plugin

    async def test_real_file_rapid_restart_requires_fresh_post_deadline_proof(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = self._new_plugin(tmp, 1000)
            await first.observe({"personastate": 1}, 1000, skip_push=True)
            await first.observe({"personastate": 0}, 1201)
            await first.observe({"personastate": 0}, 1380)
            self.assertFalse(first._pending_end_notifications)
            self.assertEqual(1380, first._presence_pending_offline["s1"]["last_seen_offline_at"])

            second = self._new_plugin(tmp, 1385)
            self.assertFalse(second._presence_known_online)
            self.assertFalse(second._pending_end_notifications)
            await second.observe({"personastate": 0}, 1390, skip_push=True)
            await second.observe(None, 1440)
            self.assertEqual(1390, second._presence_pending_offline["s1"]["last_seen_offline_at"])
            self.assertFalse(second._pending_end_notifications)
            await second.observe({"personastate": 0}, 1500)
            offline, = second._pending_end_notifications["g1"]
            self.assertEqual("offline", offline["type"])
            self.assertEqual(1201, offline["event_time"])
            self.assertAlmostEqual(201 / 60, offline["online_minutes"])

            # A crash here can lose queued delivery; it must not revive the pending.
            third = self._new_plugin(tmp, 1502)
            self.assertFalse(third._pending_end_notifications)
            self.assertFalse(third._presence_pending_offline)
            await third.observe({"personastate": 0}, 1560)
            self.assertFalse(third._pending_end_notifications)

    async def test_quick_restart_return_in_window_persists_original_online_clock(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = self._new_plugin(tmp, 1000)
            await first.observe({"personastate": 1}, 1000)
            await first.observe({"personastate": 0}, 1100)
            second = self._new_plugin(tmp, 1140)
            await second.observe({"personastate": 1}, 1160, skip_push=True)
            third = self._new_plugin(tmp, 1170)
            self.assertEqual({"s1": 1000}, third._presence_online_since)
            self.assertFalse(third._presence_pending_offline)
            self.assertFalse(second._pending_end_notifications)

    async def test_overage_restart_does_not_refresh_pending_and_clears_stale_online_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = self._new_plugin(tmp, 1000)
            await first.observe({"personastate": 1}, 1000)
            await first.observe({"personastate": 0}, 1100)
            second = self._new_plugin(tmp, 2001)
            self.assertFalse(second._presence_pending_offline)
            await second.observe({"personastate": 0}, 2010, skip_push=True)
            await second.observe({"personastate": 0}, 2040)
            self.assertFalse(second._pending_end_notifications)
            self.assertFalse(second._presence_pending_offline)

            await second.observe({"personastate": 1}, 2100)
            third = self._new_plugin(tmp, 3000)
            self.assertEqual({"s1": 2100}, third._presence_online_since)
            await third.observe({"personastate": 0}, 3005, skip_push=True)
            self.assertFalse(third._presence_online_since)
            self.assertFalse(third._presence_pending_offline)
            self.assertFalse(third._pending_end_notifications)
            fourth = self._new_plugin(tmp, 3010)
            self.assertFalse(fourth._presence_online_since)

    async def test_legacy_avatar_falls_back_to_existing_group_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            legacy = {"s1": {
                "detected_at": 900, "deadline": 1080, "online_since": 800,
                "online_minutes": 100 / 60, "name": "Player",
            }}
            (directory / "presence_pending_offline.json").write_text(json.dumps(legacy), encoding="utf-8")
            plugin = self._new_plugin(tmp, 950)
            self.assertEqual(900, plugin._presence_pending_offline["s1"]["last_seen_offline_at"])
            self.assertFalse(plugin._presence_pending_offline["s1"]["avatar_url"])
            avatar_url = "https://avatar.example.invalid/a.jpg"
            plugin.group_last_states["g1"]["s1"] = {"personastate": 0, "avatarfull": avatar_url}
            await plugin.observe({"personastate": 0}, 1080)
            offline, = plugin._pending_end_notifications["g1"]
            self.assertEqual(avatar_url, offline["avatar_url"])
            self.assertEqual(legacy, json.loads((directory / "presence_pending_offline.json").read_text(encoding="utf-8")))

    async def test_atomic_replace_interruption_preserves_complete_old_then_new_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            plugin = self._new_plugin(tmp, 1000)
            await plugin.observe({"personastate": 1}, 1000)
            path = directory / "presence_state.json"
            committed = path.read_bytes()
            staged = []

            def interrupt(src, dst):
                self.assertEqual(path.resolve().parent, Path(src).resolve().parent)
                self.assertEqual(path.resolve(), Path(dst).resolve())
                self.assertEqual(committed, path.read_bytes())
                staged.append(json.loads(Path(src).read_text(encoding="utf-8")))
                raise OSError("simulated interruption before replace")

            with patch("src.infrastructure.persistence.plugin_data.os.replace", side_effect=interrupt):
                await plugin.observe({"personastate": 0}, 1100)
            self.assertEqual({"s1": 1000}, json.loads(committed)["online_since"])
            self.assertFalse(json.loads(committed)["pending_offline"])
            self.assertEqual(committed, path.read_bytes())
            self.assertFalse(staged[0]["online_since"])
            self.assertEqual(1100, staged[0]["pending_offline"]["s1"]["detected_at"])
            self.assertEqual(["presence_state.json"], [member.name for member in directory.iterdir()])
            self.assertTrue(plugin._save_presence_state())
            self.assertEqual(staged[0], json.loads(path.read_text(encoding="utf-8")))

    def test_legacy_migration_is_one_time_validated_and_never_replayed_on_corrupt_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            online_legacy = directory / "presence_online_since.json"
            pending_legacy = directory / "presence_pending_offline.json"
            online_text = json.dumps({"retained": 800, "nan": float("nan"), "flag": True, "future": 3000})
            pending_text = json.dumps({
                "valid": {"detected_at": 900, "deadline": 1080},
                "malformed": {"detected_at": 900, "deadline": float("inf")},
                "extreme": {"detected_at": 10**700, "deadline": 1080},
                "nonfinite_seen": {"detected_at": 900, "deadline": 1080, "last_seen_offline_at": float("nan")},
                "stale": {"detected_at": 10, "deadline": 190},
            })
            online_legacy.write_text(online_text, encoding="utf-8")
            pending_legacy.write_text(pending_text, encoding="utf-8")
            first = self._new_plugin(tmp, 1000)
            self.assertEqual({"retained": 800}, first._presence_online_since)
            self.assertEqual({"valid"}, set(first._presence_pending_offline))
            updated = json.loads((directory / "presence_state.json").read_text(encoding="utf-8"))
            self.assertEqual(1, updated["schema_version"])
            self.assertEqual(online_text, online_legacy.read_text(encoding="utf-8"))
            self.assertEqual(pending_text, pending_legacy.read_text(encoding="utf-8"))

            first._clear_presence_tracking()
            self.assertTrue(first._save_presence_state())
            with patch.object(PersistenceMixin, "_load_legacy_presence_file", side_effect=AssertionError("must not reimport backup")):
                second = self._new_plugin(tmp, 1000)
                self.assertFalse(second._presence_online_since)
                self.assertFalse(second._presence_pending_offline)
                (directory / "presence_state.json").write_text("{interrupted", encoding="utf-8")
                with patch("src.infrastructure.persistence.plugin_data.logger.warning") as warning:
                    third = self._new_plugin(tmp, 1000)
                warning.assert_called_once()
                self.assertFalse(third._presence_online_since)
                self.assertFalse(third._presence_pending_offline)
                self.assertEqual({"schema_version": 1, "online_since": {}, "pending_offline": {}}, json.loads(
                    (directory / "presence_state.json").read_text(encoding="utf-8"),
                ))


if __name__ == "__main__":
    unittest.main()
