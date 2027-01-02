"""轮询提醒只使用模拟宿主和隔离时钟，不发送真实消息。"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.application.services import polling_tracking
from src.domain.monitoring import MonitorStateStore
from src.presentation.commands import ops
from src.presentation.web.admin_api import SETTINGS_SCHEMA, WebAdminAPI
from tests.unit.test_poll_diagnostics import monitor as monitor
from tests.unit.test_status_keys import env as env, limited, ok


pytestmark = pytest.mark.asyncio
SID = "private-sid"
TARGET = "private-platform:FriendMessage:12345"
FIELD = "poll_alert_session"


@pytest.fixture
def plugin(monitor, env, monkeypatch):
    monkeypatch.setattr(polling_tracking, "monotonic", lambda: env.now)
    monitor.config[FIELD] = TARGET
    monitor.context = SimpleNamespace(
        get_config=Mock(return_value={"admins_id": [12345]}),
        send_message=AsyncMock(return_value=True),
    )
    monitor.notify_sessions = {"main": "bot:GroupMessage:0_111", "route": "bot:GroupMessage:0_222"}
    return monitor


def alert_text(plugin, env):
    target, chain = plugin.context.send_message.await_args.args
    assert target == TARGET and len(chain.chain) == 1
    text = chain.chain[0].text
    for value in ("private-", "12345", "first-secret", "second-secret", "steamids=", "GroupMessage"):
        assert value not in text + repr(env.log.mock_calls)
    return text


async def test_pool_outage_alerts_once_without_extra_requests_then_rearms(plugin, env):
    p = plugin
    env.get.side_effect = [limited(300), limited(300), ok(SID), ok(), ok(), ok()]
    for i in range(5):
        result = await p._run_scheduled_poll()
        assert result["outcome"] == "failed" and "all_cooling" in result["reasons"]
        assert p.context.send_message.await_count == int(i >= 2)
        assert env.get.await_count == 2
        env.now += 60
    p.context.get_config.assert_called_once_with(TARGET)
    assert "全部 Key 冷却中" in alert_text(p, env)
    assert (await p._run_scheduled_poll())["outcome"] == "success"
    assert p.context.send_message.await_count == 1
    env.now += 120
    for i in range(3):
        assert (await p._run_scheduled_poll())["reasons"] == ["missing_players"]
        assert p.context.send_message.await_count == 1 + int(i == 2)
        env.now += 60
    assert "未返回" in alert_text(p, env)
    assert env.get.await_count == 6


async def test_partial_counts_per_round_and_manual_success_resets(plugin, env):
    p = plugin
    p.group_steam_ids["main"].append("private-second")
    env.get.return_value = ok(SID)
    for i in range(4):
        result = await p._run_scheduled_poll()
        assert result["outcome"] == "partial" and result["received"] == 1
        assert p.context.send_message.await_count == int(i >= 2)
        env.now += 120
    assert "1/2 人" in alert_text(p, env)
    env.get.return_value = ok(SID, "private-second")
    reason, result = await p.manual_poll()
    assert reason == "accepted" and result["outcome"] == "success"
    env.get.return_value = ok()
    for _ in range(2):
        env.now += 120
        await p._run_scheduled_poll()
    p.context.send_message.assert_awaited_once()
    _, result = await p.manual_poll()
    assert result["outcome"] == "failed"
    assert p.context.send_message.await_count == 2
    assert (await p.manual_poll()) == ("waiting", None)
    assert env.get.await_count == 8


async def test_startup_idle_and_cancellation_neither_increment_nor_clear_incident(plugin, env):
    p = plugin
    env.get.return_value = ok()
    await p.init_poll_time_once()
    await p._run_scheduled_poll()
    assert await p._run_scheduled_poll({}) is None
    p._fetch_statuses_while_ticking = AsyncMock(side_effect=[
        asyncio.CancelledError(), RuntimeError("private-url"), RuntimeError("private-url"),
    ])
    with pytest.raises(asyncio.CancelledError):
        await p._run_scheduled_poll()
    for count in (0, 1):
        with pytest.raises(RuntimeError, match="private-url"):
            await p._run_scheduled_poll()
        assert p.context.send_message.await_count == count
        assert p.poll_diagnostics()["last"]["reasons"] == ["fetch"]
        assert not p.poll_diagnostics()["in_progress"]
    assert "连续 3 轮" in alert_text(p, env)


@pytest.mark.parametrize("target,admins", [
    (None, ["12345"]), ("", ["12345"]), ("bot:GroupMessage:12345", ["12345"]),
    ("bot:FriendMessage:12345:extra", ["12345"]), (":FriendMessage:12345", ["12345"]),
    ("bot:FriendMessage:12345\n", ["12345"]), (TARGET, ["123456"]), (TARGET, "12345"),
    (TARGET, None), (TARGET, ["other"]),
])
async def test_unconfigured_or_unverified_targets_never_fall_back_to_groups(plugin, env, target, admins):
    if target is None:
        plugin.config.pop(FIELD)
    else:
        plugin.config[FIELD] = target
    plugin.context.get_config.return_value = {"admins_id": admins}
    env.get.return_value = ok()
    for _ in range(4):
        await plugin._run_scheduled_poll()
    plugin.context.send_message.assert_not_awaited()
    assert repr(env.log.mock_calls).count("连续 3 轮") == 1
    assert "private-" not in repr(env.log.mock_calls)


@pytest.mark.parametrize("failure", ["lookup", "send", "rejected", "timeout"])
async def test_alert_errors_do_not_retry_or_change_poll_outcome(plugin, env, monkeypatch, failure):
    p = plugin
    env.get.return_value = ok()
    if failure == "lookup":
        p.context.get_config.side_effect = RuntimeError("private-config")
    elif failure == "send":
        p.context.send_message.side_effect = RuntimeError("private-url")
    elif failure == "rejected":
        p.context.send_message.return_value = False
    else:
        monkeypatch.setattr(polling_tracking, "POLL_ALERT_TIMEOUT", 0.05)

        async def stalled(*args):
            await asyncio.Event().wait()

        p.context.send_message.side_effect = stalled
    for _ in range(4):
        result = await p._run_scheduled_poll()
        assert result["reasons"] == ["missing_players"] and result["outcome"] == "failed"
    assert p.context.send_message.await_count == (0 if failure == "lookup" else 1)
    assert "private-" not in repr(env.log.mock_calls)
    assert "不再补发" in repr(env.log.mock_calls)
    env.get.return_value = ok(SID)
    assert (await p._run_scheduled_poll())["outcome"] == "success"


async def test_chat_and_unauthenticated_updates_cannot_select_recipient(plugin):
    assert SETTINGS_SCHEMA[FIELD]["default"] == ""
    plugin.monitor_state = MonitorStateStore()
    api = WebAdminAPI(plugin)
    data = json.loads((await api._api_settings_get(None)).body)
    assert FIELD not in data and TARGET not in str(data)
    fake = "bot:FriendMessage:999"
    request = SimpleNamespace(json=AsyncMock(return_value={FIELD: fake, "retry_times": 5}))
    before = dict(plugin.config)
    assert (await api._api_settings_update(request)).status_code == 400
    event = SimpleNamespace(plain_result=str)
    output = [item async for item in ops.config(plugin, event)]
    output += [item async for item in ops.set_config(plugin, event, FIELD, fake)]
    assert TARGET not in str(output) and fake not in str(output)
    assert plugin.config == before
