"""通知投递契约：全程用本地模拟渲染及发送，不连接平台。"""

import asyncio
import base64
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from astrbot.api.message_components import Image, Plain

from src.application.services import notification_tracking as tracking
from src.application.services.notification_queue import enqueue_notifications, trim_notifications
from src.application.services.notification_tracking import NotificationTrackingMixin


class FakePlugin(NotificationTrackingMixin):
    def __init__(self):
        self._pending_end_notifications = {}
        self.notify_sessions = {"g1": "bot:GroupMessage:0_123"}
        self.push_groups = {}
        self.group_monitor_enabled = {}
        self.config = {
            "notify_send_text": True,
            "notify_send_image": False,
            "enable_user_online_notify": True,
            "enable_user_offline_notify": True,
        }
        self.context = SimpleNamespace(send_message=AsyncMock(return_value=None))
        self._render_notification_image = AsyncMock(return_value=b"mock-png")

    def enqueue(self, items, gid="g1"):
        enqueue_notifications(self, gid, items)

    async def flush(self):
        await self._flush_pending_end_notifications()

    @property
    def messages(self):
        return [call.args for call in self.context.send_message.await_args_list]

    @property
    def sent(self):
        """PR74 的直发夹具叫 sent；合并后的 main 夹具叫 messages，二者等价。"""
        return self.messages

    @property
    def pending(self):
        return [item for items in self._pending_end_notifications.values() for item in items]


def start(index, **kwargs):
    return dict(dict(type="start", name=f"p{index}", game="game", sid="sid", gameid="1", start_time=index), **kwargs)


def online(index, **kwargs):
    return dict(dict(type="online", name=f"p{index}", sid="sid", event_time=index), **kwargs)


def notifications(count):
    """PR74 直发用例使用的同 SID 连续开局通知。"""
    return [dict(type="start", name="player", game="game", sid="sid", gameid="1", start_time=i)
            for i in range(count)]


def plugin():
    """PR74 直发夹具：默认只绑定 "123" 群，保留 main 的真实 NotificationTrackingMixin。"""
    p = FakePlugin()
    p.notify_sessions = {"123": "test:GroupMessage:123"}
    return p


def clock_for(monkeypatch):
    now = [100]
    monkeypatch.setattr(tracking, "time", SimpleNamespace(time=lambda: now[0], monotonic=lambda: now[0]))
    # The queue stamps real entries; use the same virtual wall clock as the sender.
    monkeypatch.setattr("src.application.services.notification_queue.time", SimpleNamespace(time=lambda: now[0]))
    return now


def texts(plugin):
    return [[part.text for part in chain.chain if isinstance(part, Plain)] for _, chain in plugin.messages]


@pytest.mark.asyncio
@pytest.mark.parametrize("style", ["glass", "classic"])
@pytest.mark.parametrize("text", [False, True])
@pytest.mark.parametrize("image", [False, True])
@pytest.mark.parametrize("presence_image", [False, True])
async def test_presence_channel_matrix(style, text, image, presence_image):
    plugin = FakePlugin()
    plugin.config.update(image_render_style=style, notify_send_text=text, notify_send_image=image,
                         enable_presence_image=presence_image)
    plugin.enqueue([online(1)])
    await plugin.flush()
    wants_image = style == "glass" and image and presence_image
    assert plugin._render_notification_image.await_count == int(wants_image)
    assert len(plugin.messages) == int(text or wants_image)
    assert not plugin.pending
    if plugin.messages:
        _, chain = plugin.messages[0]
        assert [type(c) for c in chain.chain] == ([Plain] if text else []) + ([Image] if wants_image else [])
        if wants_image:
            assert chain.chain[-1].file == "base64://" + base64.b64encode(b"mock-png").decode()
            assert not chain.chain[-1].path


@pytest.mark.asyncio
async def test_second_batch_false_retries_only_failed_and_unsent(monkeypatch):
    now = clock_for(monkeypatch)
    plugin = FakePlugin()
    plugin.context.send_message.side_effect = [None, False, True, None]
    plugin.enqueue([start(i) for i in range(12)])
    await plugin.flush()
    assert len(plugin.messages) == 2
    assert [item["start_time"] for item in plugin.pending] == list(range(5, 12))
    assert {item["_enqueued_at"] for item in plugin.pending} == {100}
    assert not plugin._inflight_notification_events
    now[0] = 130
    await plugin.flush()
    assert [len(batch) for batch in texts(plugin)] == [5, 5, 5, 2]
    assert "【p5】" in texts(plugin)[2][0]
    assert not plugin.pending
    assert not plugin._notification_cooldowns


@pytest.mark.asyncio
async def test_first_five_render_failures_do_not_block_healthy_sixth(monkeypatch):
    now = clock_for(monkeypatch)
    plugin = FakePlugin()
    plugin.config.update(notify_send_image=True, notify_send_text=False)

    async def render(item, *, style):
        if now[0] < 130 and item["start_time"] < 5:
            return None
        return b"healthy"

    plugin._render_notification_image.side_effect = render
    plugin.enqueue([start(i) for i in range(6)])
    await plugin.flush()
    assert len(plugin.messages) == 1
    assert len(plugin.messages[0][1].chain) == 1
    assert [item["start_time"] for item in plugin.pending] == list(range(5))
    assert len(plugin._notification_image_cooldowns) == 5
    assert not plugin._notification_cooldowns
    now[0] = 129
    await plugin.flush()
    assert plugin._render_notification_image.await_count == 6
    now[0] = 130
    await plugin.flush()
    assert plugin._render_notification_image.await_count == 11
    assert not plugin.pending
    assert not plugin._notification_image_cooldowns


@pytest.mark.asyncio
async def test_render_failure_with_text_does_not_retry_the_image():
    plugin = FakePlugin()
    plugin.config["notify_send_image"] = True
    plugin._render_notification_image.return_value = None
    plugin.enqueue([start(1)])
    await plugin.flush()
    assert len(plugin.messages[0][1].chain) == 1
    assert isinstance(plugin.messages[0][1].chain[0], Plain)
    assert not plugin.pending
    assert not plugin._notification_image_cooldowns


@pytest.mark.asyncio
async def test_permanent_bad_render_input_is_observable_and_dropped():
    plugin = FakePlugin()
    plugin.config.update(notify_send_image=True, notify_send_text=False)
    plugin.enqueue([start(1, gameid=None), start(2)])
    with patch.object(tracking.logger, "warning") as warn:
        await plugin.flush()
    assert any("missing_appid" in call.args for call in warn.call_args_list)
    assert not plugin.pending
    assert len(plugin.messages) == 1
    assert plugin._render_notification_image.await_count == 1
    assert not plugin._notification_image_cooldowns


@pytest.mark.asyncio
async def test_transport_backoff_follows_target_across_umo_changes_and_not_owned(monkeypatch):
    now = clock_for(monkeypatch)
    plugin = FakePlugin()
    plugin.config["notify_send_image"] = True
    plugin.context.send_message.side_effect = [False, None, None]
    plugin.enqueue([start(1)])
    await plugin.flush()
    plugin.notify_sessions["g1"] = "bot:GroupMessage:867_123"
    plugin.enqueue([start(2)])
    now[0] = 129
    await plugin.flush()
    assert len(plugin.messages) == 1
    assert plugin._render_notification_image.await_count == 1
    owned = dict(type="owned", sid="sid", gameid="1", name="p", game="g", added_at=1, render=False)
    assert not await plugin._send_merged_notification("g1", [owned])
    assert plugin._notification_cooldowns[("bot", "123")] == (1, 130)
    now[0] = 130
    await plugin.flush()
    assert [session for session, _ in plugin.messages] == ["bot:GroupMessage:0_123", "bot:GroupMessage:867_123", "bot:GroupMessage:867_123"]
    assert not plugin.pending
    assert not plugin._notification_cooldowns


@pytest.mark.asyncio
async def test_owned_retry_json_roundtrip_and_old_raw_umo_are_compatible(monkeypatch):
    clock_for(monkeypatch)
    plugin = FakePlugin()
    owned = dict(type="owned", sid="sid", gameid="1", name="p", game="g", added_at=1, render=False)
    plugin.context.send_message.return_value = False
    legacy = dict(owned, _target_session="bot:GroupMessage:29_123", _enqueued_at=-9999)
    plugin.notify_sessions["g1"] = "bot:GroupMessage:999_123"
    failed = await plugin._send_merged_notification("g1", [legacy])
    assert len(failed) == 1
    assert failed[0]["_target_key"] == ("bot", "123")
    assert "_target_session" not in failed[0]
    assert not getattr(plugin, "_notification_cooldowns", {})
    plugin.notify_sessions["g1"] = "bot:GroupMessage:123"
    plugin.context.send_message.return_value = None
    assert not await plugin._send_merged_notification("g1", json.loads(json.dumps(failed)))
    assert [session for session, _ in plugin.messages] == ["bot:GroupMessage:999_123", "bot:GroupMessage:123"]


@pytest.mark.asyncio
async def test_timeout_does_not_block_other_target_and_retries_only_unknown(monkeypatch):
    now = clock_for(monkeypatch)
    monkeypatch.setattr(tracking, "SEND_TIMEOUT", 0.02)
    plugin = FakePlugin()
    plugin.notify_sessions["g2"] = "bot:GroupMessage:456"
    plugin.push_groups["sid"] = ["g2"]
    cancelled = asyncio.Event()

    async def send(session, chain):
        if session.endswith("123"):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

    plugin.context.send_message.side_effect = send
    plugin.enqueue([start(1)])
    await plugin.flush()
    assert cancelled.is_set()
    assert len(plugin.messages) == 2
    assert [item["_target_key"] for item in plugin.pending] == [("bot", "123")]
    assert not plugin._inflight_notification_events
    assert plugin._notification_cooldowns == {("bot", "123"): (1, 130)}
    now[0] = 130
    plugin.context.send_message.side_effect = None
    await plugin.flush()
    assert plugin.messages[-1][0].endswith("123")
    assert len(plugin.messages) == 3


@pytest.mark.asyncio
async def test_cancel_before_target_task_runs_does_not_claim_inflight(monkeypatch):
    plugin = FakePlugin()
    plugin.enqueue([start(1)])
    create_task = asyncio.create_task

    def cancel_immediately(coro):
        task = create_task(coro)
        task.cancel()
        return task

    with monkeypatch.context() as patcher:
        patcher.setattr(tracking.asyncio, "create_task", cancel_immediately)
        with pytest.raises(asyncio.CancelledError):
            await plugin.flush()
    assert not plugin.messages
    assert len(plugin.pending) == 1
    assert not getattr(plugin, "_inflight_notification_events", ())
    await plugin.flush()
    assert len(plugin.messages) == 1
    assert not plugin.pending


@pytest.mark.asyncio
async def test_cancel_after_partial_success_never_replays_confirmed_targets():
    plugin = FakePlugin()
    plugin.notify_sessions["g2"] = "bot:GroupMessage:456"
    plugin.push_groups["sid"] = ["g2"]
    first_done, entered = asyncio.Event(), asyncio.Event()

    async def send(session, chain):
        if session.endswith("123"):
            first_done.set()
        else:
            entered.set()
            await asyncio.Event().wait()

    plugin.context.send_message.side_effect = send
    plugin.enqueue([start(1)])
    task = asyncio.create_task(plugin.flush())
    await first_done.wait()
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [item["_target_key"] for item in plugin.pending] == [("bot", "456")]
    assert not plugin._inflight_notification_events
    plugin.context.send_message.side_effect = None
    await plugin.flush()
    assert sum(session.endswith("123") for session, _ in plugin.messages) == 1
    assert sum(session.endswith("456") for session, _ in plugin.messages) == 2


@pytest.mark.asyncio
async def test_cancel_after_first_batch_preserves_remaining_target_order():
    plugin = FakePlugin()
    entered = asyncio.Event()

    async def send(session, chain):
        if len(plugin.messages) == 2:
            entered.set()
            await asyncio.Event().wait()

    plugin.context.send_message.side_effect = send
    plugin.enqueue([start(i) for i in range(12)])
    task = asyncio.create_task(plugin.flush())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [item["start_time"] for item in plugin.pending] == list(range(5, 12))
    assert not plugin._inflight_notification_events


@pytest.mark.asyncio
async def test_policy_consumes_events_even_while_transport_is_in_backoff(monkeypatch):
    clock_for(monkeypatch)
    plugin = FakePlugin()
    plugin._notification_cooldowns = {("bot", "123"): (1, 130)}
    plugin.enqueue([online(1), start(2)])
    plugin.config["enable_user_online_notify"] = False
    with patch.object(tracking, "in_quiet_hours", return_value=True):
        await plugin.flush()
    assert not plugin.pending
    assert not plugin.messages
    assert plugin._notification_cooldowns == {("bot", "123"): (1, 130)}


@pytest.mark.asyncio
async def test_ttl_includes_requeued_events_and_trim_keeps_newest(monkeypatch):
    now = clock_for(monkeypatch)
    plugin = FakePlugin()
    plugin.context.send_message.return_value = False
    plugin.enqueue([start(i) for i in range(120)])
    assert [item["start_time"] for item in plugin.pending] == list(range(20, 120))
    await plugin.flush()
    assert {item["_enqueued_at"] for item in plugin.pending} == {100}
    now[0] = 1899
    assert trim_notifications(plugin) == 0
    now[0] = 1900
    assert trim_notifications(plugin) == 100
    assert not plugin.pending


def test_capacity_counts_active_and_limits_global_backlog(monkeypatch):
    clock_for(monkeypatch)
    plugin = FakePlugin()
    for i in range(11):
        gid = f"g{i}"
        plugin.notify_sessions[gid] = f"bot:GroupMessage:{1000 + i}"
        plugin.enqueue([start(index) for index in range(100)], gid)
    assert len(plugin.pending) == 1000
    plugin._active_notification_flush = {
        plugin._notification_event_key(item, item["_target_key"]): (gid, item)
        for gid, items in plugin._pending_end_notifications.items() for item in items
    }
    plugin._pending_end_notifications = {}
    plugin.enqueue([start(999)])
    assert not plugin.pending


@pytest.mark.asyncio
async def test_targets_share_running_render_task_but_not_delivery_state():
    plugin = FakePlugin()
    plugin.config.update(notify_send_image=True, notify_send_text=False)
    plugin.notify_sessions["g2"] = "bot:GroupMessage:456"
    plugin.push_groups["sid"] = ["g2"]
    entered, release = asyncio.Event(), asyncio.Event()

    async def render(item, *, style):
        entered.set()
        await release.wait()
        return b"image"

    async def send(session, chain):
        return not session.endswith("456")

    plugin._render_notification_image.side_effect = render
    plugin.context.send_message.side_effect = send
    plugin.enqueue([start(1, _event_id="start-1")])
    plugin.enqueue([start(999, _event_id="start-1", name="p1")], "g2")
    task = asyncio.create_task(plugin.flush())
    await entered.wait()
    release.set()
    await task
    assert plugin._render_notification_image.await_count == 1
    assert len(plugin.messages) == 2
    assert [item["_target_key"] for item in plugin.pending] == [("bot", "456")]


@pytest.mark.asyncio
async def test_same_event_with_different_actual_avatar_is_not_shared():
    plugin = FakePlugin()
    plugin.config["notify_send_image"] = True
    plugin.config["enable_presence_image"] = True
    plugin.config["image_render_style"] = "glass"  # 上下线图片只在 glass 主题下渲染
    plugin.notify_sessions["g2"] = "bot:GroupMessage:456"
    plugin.enqueue([online(1, _event_id="online-1", avatar_url="mock-A")])
    plugin.enqueue([online(1, _event_id="online-1", avatar_url="mock-B")], "g2")
    await plugin.flush()
    assert plugin._render_notification_image.await_count == 2


@pytest.mark.asyncio
async def test_style_changes_during_render_and_latest_umo_is_used():
    plugin = FakePlugin()
    plugin.config.update(notify_send_image=True, notify_send_text=False, image_render_style="glass")
    entered, release = asyncio.Event(), asyncio.Event()

    async def render(item, *, style):
        if style == "glass":
            entered.set()
            await release.wait()
        return style.encode()

    plugin._render_notification_image.side_effect = render
    plugin.enqueue([start(1)])
    task = asyncio.create_task(plugin.flush())
    await entered.wait()
    plugin.config["image_render_style"] = "classic"
    plugin.notify_sessions["g1"] = "bot:GroupMessage:9_123"
    release.set()
    await task
    assert [call.kwargs["style"] for call in plugin._render_notification_image.await_args_list] == ["glass", "classic"]
    [(target, chain)] = plugin.messages
    assert target == "bot:GroupMessage:9_123"
    assert chain.chain[0].file == "base64://" + base64.b64encode(b"classic").decode()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["direction", "quiet", "channel", "theme"])
async def test_rendered_presence_is_rechecked_before_transport(change):
    plugin = FakePlugin()
    plugin.config.update(notify_send_image=True, notify_send_text=False,
                         enable_presence_image=True, image_render_style="glass")
    entered, release = asyncio.Event(), asyncio.Event()

    async def render(item, *, style):
        entered.set()
        await release.wait()
        return b"obsolete"

    plugin._render_notification_image.side_effect = render
    plugin.enqueue([online(1)])
    with patch.object(tracking, "in_quiet_hours", side_effect=lambda cfg: cfg.get("synthetic_quiet", False)):
        task = asyncio.create_task(plugin.flush())
        await entered.wait()
        key, value = {
            "direction": ("enable_user_online_notify", "off"), "quiet": ("synthetic_quiet", True),
            "channel": ("notify_send_image", "false"), "theme": ("image_render_style", "classic"),
        }[change]
        plugin.config[key] = value
        release.set()
        await task
    assert not plugin.messages
    assert not plugin.pending
    assert not plugin._notification_cooldowns
    assert not plugin._notification_image_cooldowns


@pytest.mark.asyncio
async def test_only_target_with_sendable_same_round_start_suppresses_online():
    plugin = FakePlugin()
    plugin.notify_sessions["g2"] = "bot:GroupMessage:456"
    plugin.enqueue([online(1, _round_id="r")], "g1")
    plugin.enqueue([online(1, _round_id="r")], "g2")
    plugin.enqueue([start(1, _round_id="r")], "g1")
    await plugin.flush()
    result = {target: [c.text for c in chain.chain] for target, chain in plugin.messages}
    assert "开始游玩" in result["bot:GroupMessage:0_123"][0]
    assert "已上线" in result["bot:GroupMessage:456"][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("unavailable", ["disabled", "filtered", "render_failed", "different_round"])
async def test_unavailable_start_does_not_suppress_presence(unavailable):
    plugin = FakePlugin()
    round_id = "r"
    if unavailable == "disabled":
        plugin.config["enable_game_start_notify"] = False
    elif unavailable == "filtered":
        plugin.config.update(game_filter_mode="黑名单", game_filter_ids="1")
    elif unavailable == "different_round":
        round_id = "other"
    else:
        plugin.config.update(notify_send_image=True, notify_send_text=False,
                             enable_presence_image=True, image_render_style="glass")

        async def render(item, *, style):
            return b"online" if item["type"] == "online" else None

        plugin._render_notification_image.side_effect = render
    plugin.enqueue([online(1, _round_id="r"), start(1, _round_id=round_id)])
    await plugin.flush()
    if unavailable == "render_failed":
        assert plugin.messages[0][1].chain[0].file == "base64://b25saW5l"
        assert [item["type"] for item in plugin.pending] == ["start"]
    else:
        assert any("已上线" in line for batch in texts(plugin) for line in batch)
        assert not plugin.pending


@pytest.mark.asyncio
async def test_pair_across_batches_rechecks_policy_and_keeps_transport_order():
    plugin = FakePlugin()
    plugin.enqueue([online(99, _round_id="r"), *(start(i) for i in range(6)), start(99, _round_id="r")])
    await plugin.flush()
    assert [len(batch) for batch in texts(plugin)] == [5, 2]
    assert [f"【p{i}】" for i in (*range(6), 99)] == [
        line[line.index("【"):line.index("】") + 1] for batch in texts(plugin) for line in batch
    ]
    assert not plugin.pending


class DirectDeliveryRecoveryTests(unittest.IsolatedAsyncioTestCase):
    """PR74 直发（managed=False）恢复用例，适配 main 的稳定目标键与批量投递。"""

    async def test_large_direct_backlog_is_batched(self):
        p = plugin()
        self.assertEqual([], await p._send_merged_notification("123", notifications(243)))
        self.assertEqual(49, len(p.sent))
        self.assertTrue(all(len(chain.chain) <= 5 for _, chain in p.sent))

    async def test_direct_only_failed_and_unsent_batches_retry(self):
        p = plugin()
        calls = []

        async def send(session, chain):
            calls.append(chain)
            if len(calls) == 2:
                raise RuntimeError("offline")

        p.context.send_message.side_effect = send
        failed = await p._send_merged_notification("123", notifications(12))
        self.assertEqual(2, len(calls))
        self.assertEqual(list(range(5, 12)), [n["start_time"] for n in failed])
        self.assertFalse(p._inflight_notification_events)

    async def test_direct_partial_render_failure_is_not_acknowledged(self):
        p = plugin()
        p.config = {"notify_send_image": True, "notify_send_text": False}
        rendered = []

        async def render(item, *, style=None):
            rendered.append(item["start_time"])
            return None if item["start_time"] == 1 else b"image"

        p._render_notification_image = render
        failed = await p._send_merged_notification("123", notifications(12))
        self.assertEqual([1], [n["start_time"] for n in failed])
        self.assertEqual(set(range(12)), set(rendered))
        # 同批其余图片照常交付，失败项不被确认，下一批也不被它阻塞。
        self.assertEqual(4, len(p.sent[0][1].chain))
        self.assertEqual(3, len(p.sent))
        self.assertFalse(p._inflight_notification_events)

    async def test_direct_target_results_are_independent(self):
        p = plugin()
        p.push_groups = {"sid": ["456"]}
        p.notify_sessions["456"] = "test:GroupMessage:456"

        async def send(session, chain):
            if session.endswith("456"):
                raise RuntimeError("offline")

        p.context.send_message.side_effect = send
        failed = await p._send_merged_notification("123", notifications(7))
        self.assertEqual(7, len(failed))
        self.assertTrue(all(n["_target_session"].endswith("456") for n in failed))

    async def test_cancel_restores_all_raw_pending_groups_and_releases_inflight(self):
        p = plugin()
        p.notify_sessions["456"] = "test:GroupMessage:456"
        entered = asyncio.Event()

        async def send(session, chain):
            entered.set()
            await asyncio.Event().wait()

        p.context.send_message.side_effect = send
        p._pending_end_notifications = {"123": notifications(7), "456": notifications(2)}
        task = asyncio.create_task(p._flush_pending_end_notifications())
        await asyncio.wait_for(entered.wait(), 3)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(7, len(p._pending_end_notifications["123"]))
        self.assertEqual(2, len(p._pending_end_notifications["456"]))
        self.assertFalse(p._inflight_notification_events)
