"""owned 通知接入：去重键、文本行、图片渲染分支。"""
import unittest
from unittest.mock import AsyncMock, patch

from src.application.services.notification_tracking import NotificationTrackingMixin


class _FakeContext:
    def __init__(self):
        self.messages = []

    async def send_message(self, session, chain):
        self.messages.append((session, chain))


class _Stub(NotificationTrackingMixin):
    def __init__(self):
        self.config = {"notify_send_text": True, "notify_send_image": False}
        self.data_dir = "."
        self.API_KEY = "k"
        self.SGDB_API_KEY = ""
        self.SGDB_API_BASE = ""
        self.STEAM_STORE_BASE = ""
        self.STEAM_API_BASE = ""
        self.proxy = None
        self._plugin_version = "4.10.0"
        self.context = _FakeContext()
        self.notify_sessions = {"111": "test:GroupMessage:111"}


def _chain_text(chain):
    parts = []
    for segment in getattr(chain, "chain", []):
        text = getattr(segment, "text", None)
        if text:
            parts.append(text)
    return "".join(parts)


class OwnedNotificationTests(unittest.IsolatedAsyncioTestCase):
    def test_event_key_uses_added_at(self):
        stub = _Stub()
        key = stub._notification_event_key(
            {"type": "owned", "sid": "s1", "gameid": "570", "added_at": 123}, "session:111"
        )
        self.assertEqual(key, ("session:111", "s1", "570", "owned", 123))

    def test_dedup_window(self):
        stub = _Stub()
        noti = {"type": "owned", "sid": "s1", "gameid": "570", "added_at": 123}
        self.assertTrue(stub._should_send_notification(noti, "session:111"))
        self.assertFalse(stub._should_send_notification(noti, "session:111"))

    async def test_text_line_for_owned(self):
        stub = _Stub()
        noti = {
            "type": "owned", "sid": "s1", "gameid": "570", "added_at": 1,
            "name": "阿猫", "game": "Dota 2", "owned_count": 268, "render": False,
        }

        failed = await stub._send_merged_notification("111", [noti])

        self.assertEqual(failed, [])
        self.assertEqual(len(stub.context.messages), 1)
        session, chain = stub.context.messages[0]
        self.assertEqual(session, "test:GroupMessage:111")
        text = _chain_text(chain)
        self.assertIn("新入库", text)
        self.assertIn("Dota 2", text)
        self.assertIn("当前共 268 款", text)

    async def test_text_only_owned_batch_lists_all_names_on_single_page(self):
        stub = _Stub()
        noti = {
            "type": "owned_batch", "sid": "s1", "name": "阿猫", "added_at": 1,
            "owned_count": 268, "added_count": 2, "shown_count": 2,
            "page": 1, "pages": 1,
            "items": [{"appid": "570", "name": "Dota 2"}, {"appid": "730", "name": ""}],
        }

        with patch.object(stub, "_render_notification_image", new_callable=AsyncMock) as render:
            failed = await stub._send_merged_notification("111", [noti])

        render.assert_not_awaited()
        self.assertEqual(failed, [])
        self.assertEqual(len(stub.context.messages), 1)
        self.assertEqual(_chain_text(stub.context.messages[0][1]).splitlines(), [
            "📚【阿猫】新入库 2 款（当前共 268 款）",
            "第 1/1 页",
            "• Dota 2",
            "• AppID 730",
        ])

    async def test_text_only_owned_batch_lists_each_page_and_indicates_omissions(self):
        stub = _Stub()
        first = {
            "type": "owned_batch", "sid": "s1", "name": "阿猫", "added_at": 1,
            "owned_count": 268, "added_count": 3, "shown_count": 2,
            "page": 1, "pages": 3, "items": [{"appid": "570", "name": "Dota 2"}],
        }
        second = dict(first, page=2, items=[{"appid": "730", "name": "Counter-Strike 2"}])

        for noti in (first, second):
            self.assertEqual(await stub._send_merged_notification("111", [noti]), [])

        self.assertEqual(len(stub.context.messages), 2)
        first_text, second_text = [_chain_text(chain) for _, chain in stub.context.messages]
        self.assertEqual(first_text.splitlines(), [
            "📚【阿猫】新入库 3 款（当前共 268 款）",
            "第 1/3 页",
            "• Dota 2",
            "另有 1 款未列出（达到播报页数上限）",
        ])
        self.assertEqual(second_text.splitlines(), [
            "📚【阿猫】新入库 3 款（当前共 268 款）",
            "第 2/3 页",
            "• Counter-Strike 2",
        ])

    async def test_owned_batch_keeps_short_text_when_images_are_enabled(self):
        stub = _Stub()
        stub.config["notify_send_image"] = True
        first = {
            "type": "owned_batch", "sid": "s1", "name": "阿猫", "added_at": 1,
            "owned_count": 268, "added_count": 3, "shown_count": 2,
            "page": 1, "pages": 3, "items": [{"appid": "570", "name": "Dota 2"}],
        }
        # A page that intentionally skips rendering must not be treated as if
        # the global image switch were off (likewise for a render failure).
        second = dict(first, page=2, render=False)

        with patch.object(stub, "_render_notification_image", new=AsyncMock(return_value=None)) as render:
            for noti in (first, second):
                self.assertEqual(await stub._send_merged_notification("111", [noti]), [])

        render.assert_awaited_once()
        self.assertEqual(len(stub.context.messages), 2)
        first_text, second_text = [_chain_text(chain) for _, chain in stub.context.messages]
        summary = "📚【阿猫】新入库 3 款（当前共 268 款）"
        self.assertEqual(first_text.splitlines(), [summary, "第 1/3 页"])
        self.assertEqual(second_text.splitlines(), [summary])

    async def test_render_flag_false_skips_image(self):
        stub = _Stub()
        path = await stub._render_notification_image({"type": "owned", "render": False})
        self.assertIsNone(path)

    async def test_render_owned_calls_renderer(self):
        stub = _Stub()
        with patch(
            "src.application.services.notification_tracking.render_owned_game",
            new=AsyncMock(return_value=b"fake-png"),
        ) as mocked:
            data = await stub._render_notification_image({
                "type": "owned", "render": True, "sid": "s1", "name": "阿猫",
                "avatar_url": None, "gameid": "570", "game": "Dota 2",
                "owned_count": 3, "card_data": None, "added_at": 1,
            })

        self.assertEqual(mocked.await_count, 1)
        self.assertEqual(data, b"fake-png")


if __name__ == "__main__":
    unittest.main()
