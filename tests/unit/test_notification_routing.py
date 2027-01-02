import ast
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.application.services.notification_tracking import NotificationTrackingMixin
from src.shared.utils.notify_session import delivery_block_reason


PROJECT_ROOT = Path(__file__).resolve().parents[2]
IMPLEMENTATION_PATH = (
    PROJECT_ROOT / "src/application/services/notification_tracking.py"
)


def load_get_notify_sessions():
    """AST 抽取合并后的路由实现，供不导入 astrbot 的策略测试复用。"""
    tree = ast.parse(IMPLEMENTATION_PATH.read_text(encoding="utf-8"))
    plugin_class = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "NotificationTrackingMixin"
    )
    method = next(
        node
        for node in plugin_class.body
        if isinstance(node, ast.FunctionDef) and node.name == "_get_notify_sessions"
    )
    module = ast.Module(body=[method], type_ignores=[])
    namespace = {"delivery_block_reason": delivery_block_reason}
    exec(compile(ast.fix_missing_locations(module), str(IMPLEMENTATION_PATH), "exec"), namespace)
    return namespace["_get_notify_sessions"]


class NotificationRoutingTests(unittest.TestCase):
    get_notify_sessions = staticmethod(NotificationTrackingMixin._get_notify_sessions)

    def test_cross_linked_primary_groups_receive_notification_once_each(self):
        sid = "test-steam-id"
        plugin = type("Plugin", (), {})()
        plugin.notify_sessions = {
            "111": "3640631607:GroupMessage:1_111",
            "222": "3640631607:GroupMessage:1_222",
        }
        plugin.group_steam_ids = {"111": [sid], "222": [sid]}
        plugin.push_groups = {sid: ["111", "222"]}

        self.assertEqual(
            [
                "3640631607:GroupMessage:1_111",
                "3640631607:GroupMessage:1_222",
            ],
            self.get_notify_sessions(plugin, "111", sid),
        )
        self.assertEqual(
            [
                "3640631607:GroupMessage:1_222",
                "3640631607:GroupMessage:1_111",
            ],
            self.get_notify_sessions(plugin, "222", sid),
        )

    def test_linked_group_without_direct_monitoring_still_receives_notification(self):
        sid = "test-steam-id"
        plugin = type("Plugin", (), {})()
        plugin.notify_sessions = {
            "111": "3640631607:GroupMessage:1_111",
            "222": "3640631607:GroupMessage:1_222",
        }
        plugin.group_steam_ids = {"111": [sid], "222": []}
        plugin.push_groups = {sid: ["222"]}

        self.assertEqual(
            [
                "3640631607:GroupMessage:1_111",
                "3640631607:GroupMessage:1_222",
            ],
            self.get_notify_sessions(plugin, "111", sid),
        )

    def test_disabled_group_is_not_notified(self):
        sid = "test-steam-id"
        plugin = type("Plugin", (), {})()
        plugin.notify_sessions = {
            "111": "3640631607:GroupMessage:1_111",
            "222": "3640631607:GroupMessage:1_222",
        }
        plugin.group_steam_ids = {"111": [sid], "222": []}
        plugin.push_groups = {sid: ["222"]}
        plugin.group_monitor_enabled = {"111": False, "222": True}

        self.assertEqual(
            ["3640631607:GroupMessage:1_222"],
            self.get_notify_sessions(plugin, "111", sid),
        )

        plugin.group_monitor_enabled = {"111": False, "222": False}
        self.assertEqual([], self.get_notify_sessions(plugin, "111", sid))

    def test_empty_group_session_is_skipped(self):
        sid = "test-steam-id"
        plugin = type("Plugin", (), {})()
        plugin.notify_sessions = {"": "3640631607:GroupMessage:0_"}
        plugin.group_steam_ids = {"": [sid]}
        plugin.push_groups = {}

        self.assertEqual([], self.get_notify_sessions(plugin, "", sid))

    def test_qq_official_openid_session_is_kept(self):
        sid = "test-steam-id"
        plugin = type("Plugin", (), {})()
        plugin.notify_sessions = {
            "GROUP_OPENID_1": "4013550048:GroupMessage:GROUP_OPENID_1",
        }
        plugin.group_steam_ids = {"GROUP_OPENID_1": [sid]}
        plugin.push_groups = {}

        self.assertEqual(
            ["4013550048:GroupMessage:GROUP_OPENID_1"],
            self.get_notify_sessions(plugin, "GROUP_OPENID_1", sid),
        )

    def test_qq_official_push_group_receives_notification(self):
        sid = "test-steam-id"
        plugin = type("Plugin", (), {})()
        plugin.notify_sessions = {
            "GROUP_OPENID_1": "4013550048:GroupMessage:GROUP_OPENID_1",
            "GROUP_OPENID_2": "4013550048:GroupMessage:GROUP_OPENID_2",
        }
        plugin.group_steam_ids = {"GROUP_OPENID_1": [sid], "GROUP_OPENID_2": []}
        plugin.push_groups = {sid: ["GROUP_OPENID_2"]}

        self.assertEqual(
            [
                "4013550048:GroupMessage:GROUP_OPENID_1",
                "4013550048:GroupMessage:GROUP_OPENID_2",
            ],
            self.get_notify_sessions(plugin, "GROUP_OPENID_1", sid),
        )

    def test_push_group_without_notify_session_is_skipped(self):
        sid = "test-steam-id"
        plugin = type("Plugin", (), {})()
        plugin.notify_sessions = {
            "GROUP_OPENID_1": "4013550048:GroupMessage:GROUP_OPENID_1",
        }
        plugin.group_steam_ids = {"GROUP_OPENID_1": [sid]}
        plugin.push_groups = {sid: ["GROUP_OPENID_2"]}

        self.assertEqual(
            ["4013550048:GroupMessage:GROUP_OPENID_1"],
            self.get_notify_sessions(plugin, "GROUP_OPENID_1", sid),
        )


class StableRetryRoutingTests(unittest.IsolatedAsyncioTestCase):
    def build(self):
        from tests.unit.test_notification_recovery import FakePlugin

        plugin = FakePlugin()
        plugin.group_steam_ids = {"g1": ["sid"], "g2": ["sid"]}
        return plugin

    async def test_one_target_batches_all_sources_and_uses_latest_umo(self):
        from tests.unit.test_notification_recovery import start

        plugin = self.build()
        plugin.notify_sessions["g2"] = "bot:GroupMessage:91_123"
        plugin.push_groups["sid"] = ["g2"]
        item = start(1, _event_id="same")
        plugin.enqueue([item, start(2)], "g1")
        plugin.enqueue([dict(item), start(3)], "g2")
        self.assertEqual(3, len(plugin.pending))
        first = plugin.pending[0]
        self.assertEqual({("direct", "g1"), ("direct", "g2"), ("linked", "g2")}, set(first["_sources"]))
        plugin.context.send_message.return_value = False
        await plugin.flush()
        self.assertEqual(1, len(plugin.messages))
        self.assertEqual(3, len(plugin.messages[0][1].chain))
        # Remove linked subscription and one alias; the direct g2 source survives.
        plugin.push_groups.clear()
        plugin.group_steam_ids["g1"].clear()
        plugin.notify_sessions["g2"] = "bot:GroupMessage:99_123"
        plugin._notification_cooldowns.clear()
        plugin.context.send_message.return_value = True
        await plugin.flush()
        self.assertEqual(2, len(plugin.messages))
        self.assertEqual("bot:GroupMessage:99_123", plugin.messages[-1][0])
        self.assertEqual(2, len(plugin.messages[-1][1].chain))
        self.assertFalse(plugin.pending)

    async def test_departed_link_is_not_redirected_to_another_group(self):
        from tests.unit.test_notification_recovery import start

        plugin = self.build()
        plugin.notify_sessions["g2"] = "bot:GroupMessage:456"
        plugin.push_groups["sid"] = ["g2"]
        plugin.enqueue([start(1)], "g1")
        plugin.push_groups.clear()
        await plugin.flush()
        self.assertEqual(["bot:GroupMessage:0_123"], [session for session, _ in plugin.messages])
        self.assertFalse(plugin.pending)

    async def test_same_group_number_on_different_instances_does_not_dedup(self):
        from tests.unit.test_notification_recovery import start

        plugin = self.build()
        plugin.notify_sessions["g2"] = "bot2:GroupMessage:99_123"
        plugin.enqueue([start(1, _event_id="same")], "g1")
        plugin.enqueue([start(1, _event_id="same")], "g2")
        await plugin.flush()
        self.assertEqual({"bot:GroupMessage:0_123", "bot2:GroupMessage:99_123"}, {session for session, _ in plugin.messages})

    @patch.dict("sys.modules", {"astrbot.core.config.default": SimpleNamespace(VERSION="4.30.5")})
    async def test_official_underscore_group_is_not_sent_to_truncated_id(self):
        from tests.unit.test_notification_recovery import start

        plugin = self.build()
        plugin.context.get_platform_inst = lambda pid: SimpleNamespace(meta=lambda: SimpleNamespace(name="qq_official"))
        plugin.notify_sessions["g1"] = "bot:GroupMessage:1234_5678"
        plugin.enqueue([start(1)], "g1")
        self.assertEqual(("bot", "1234_5678"), plugin.pending[0]["_target_key"])
        await plugin.flush()
        self.assertFalse(plugin.messages)
        self.assertFalse(plugin.pending)
        self.assertFalse(plugin._notification_cooldowns)
        self.assertEqual([], plugin._get_notify_sessions("g1", "sid"))


if __name__ == "__main__":
    unittest.main()
