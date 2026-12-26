"""presence 运行时状态清理：删除玩家 / 删除群 / 清空全部 ID。"""
import unittest

from unittest.mock import Mock

from src.application.services.monitor_admin import MonitorAdminService
from src.application.services.monitor_control import MonitorControlService
from src.application.services.status_change_tracking import StatusChangeTrackingMixin

from .test_monitor_admin import PluginStub


class PresencePlugin(PluginStub, StatusChangeTrackingMixin):
    pass


class PresenceCleanupTests(unittest.TestCase):
    def _plugin(self):
        plugin = PresencePlugin({"g1": ["s1", "s2"], "g2": ["s1"]})
        plugin._presence_online_since = {"s1": 1000, "s2": 900}
        plugin._presence_pending_offline = {
            "s1": {"detected_at": 1000},
            "s2": {"detected_at": 900},
        }
        plugin._presence_known_online = {"s1": True, "s2": False}
        return plugin

    def test_remove_player_clears_presence_state(self):
        plugin = self._plugin()
        admin = MonitorAdminService(plugin)

        admin.remove_player("g1", "s1")

        self.assertNotIn("s1", plugin._presence_online_since)
        self.assertNotIn("s1", plugin._presence_pending_offline)
        self.assertNotIn("s1", plugin._presence_known_online)
        # 其他玩家不受影响
        self.assertIn("s2", plugin._presence_online_since)
        self.assertIn("s2", plugin._presence_known_online)

    def test_remove_group_keeps_presence_for_shared_sid(self):
        plugin = self._plugin()
        admin = MonitorAdminService(plugin)

        admin.remove_group("g1")

        # s1 仍被 g2 监控，presence 必须保留
        self.assertIn("s1", plugin._presence_online_since)
        self.assertIn("s1", plugin._presence_pending_offline)
        # s2 只在 g1，删除后清理
        self.assertNotIn("s2", plugin._presence_online_since)
        self.assertNotIn("s2", plugin._presence_pending_offline)
        self.assertNotIn("s2", plugin._presence_known_online)

    def test_stop_clears_presence_only_for_sids_without_running_watchers(self):
        plugin = self._plugin()
        plugin.running_groups.update({"g1", "g2"})
        plugin._save_presence_state = Mock()
        control = MonitorControlService(plugin)

        control.stop("g1")
        self.assertEqual({"s1": True}, plugin._presence_known_online)
        self.assertIn("s1", plugin._presence_pending_offline)
        self.assertNotIn("s2", plugin._presence_pending_offline)
        plugin._save_presence_state.assert_called_once()

        control.stop("g2")
        self.assertFalse(plugin._presence_known_online)
        self.assertFalse(plugin._presence_pending_offline)
        self.assertFalse(plugin._presence_online_since)

    def test_clear_all_ids_clears_presence_state(self):
        plugin = self._plugin()
        admin = MonitorAdminService(plugin)

        admin.clear_all_ids()

        self.assertEqual({}, plugin._presence_online_since)
        self.assertEqual({}, plugin._presence_pending_offline)
        self.assertEqual({}, plugin._presence_known_online)


if __name__ == "__main__":
    unittest.main()
