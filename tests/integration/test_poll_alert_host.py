"""用 AstrBot 的配置路由和主动消息实现验证轮询提醒，平台出口只记录，不联网。"""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.application.services import polling_tracking


TARGET = "fixture-b:FriendMessage:12345"


def platform(instance):
    return SimpleNamespace(
        meta=lambda: SimpleNamespace(id=instance, name="fixture"),
        send_by_session=AsyncMock(),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("scoped_admins,default_admins,expected", [
    (["12345"], [], True),
    ([12345], [], True),
    (["98765"], ["12345"], False),
], ids=["scoped-string", "scoped-integer", "default-admin-not-in-session"])
async def test_poll_alert_uses_host_session_and_exact_platform(
    monkeypatch, scoped_admins, default_admins, expected,
):
    pytest.importorskip("astrbot")
    from astrbot.api.event import MessageChain
    from astrbot.api.message_components import Plain
    from astrbot.api.star import Context
    from astrbot.core.astrbot_config_mgr import AstrBotConfigManager
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.umop_config_router import UmopConfigRouter

    # Deliberately disagree with the default profile. No disk-backed profiles or bot startup.
    default = {"admins_id": default_admins}

    class _EmptyPreferences:
        """AstrBot 4.30.5 的 get_conf 通过 sp 读取 UMO 绑定；这里没有按 UMO 的覆盖项。"""

        def get(self, key, default=None, **kwargs):
            return default

    router = UmopConfigRouter(sp=None)
    router.umop_to_conf_id[TARGET] = "scoped"
    configs = AstrBotConfigManager(default, router, sp=_EmptyPreferences())
    configs.abconf_data = {"scoped": {"name": "scoped", "path": "unused.json"}}
    configs.confs["scoped"] = {"admins_id": scoped_admins}
    other, recipient = platform("fixture-a"), platform("fixture-b")
    history = AsyncMock()
    context = Context(
        event_queue=None, config=default, db=None, provider_manager=None,
        platform_manager=SimpleNamespace(platform_insts=[other, recipient]),
        conversation_manager=None, message_history_manager=history, persona_manager=None,
        astrbot_config_mgr=configs, knowledge_base_manager=None, cron_manager=None,
    )
    assert context.get_config(TARGET)["admins_id"] == scoped_admins
    log = Mock()
    monkeypatch.setattr(polling_tracking, "logger", log)
    monitor = polling_tracking.PollingTrackingMixin()
    monitor.config = {"poll_alert_session": TARGET}
    monitor.context = context
    failure = {"outcome": "failed", "requested": 2, "received": 0, "reasons": ["all_cooling"]}
    for n in range(1, 5):
        await monitor._observe_poll_health(failure)
        assert recipient.send_by_session.await_count == int(expected and n >= 3)

    other.send_by_session.assert_not_awaited()
    history.insert_message_chain.assert_not_awaited()
    assert "发送异常" not in repr(log.mock_calls)
    if not expected:
        assert "未确认收件人" in repr(log.mock_calls)
        return

    session, chain = recipient.send_by_session.await_args.args
    assert str(session) == TARGET
    assert session.message_type == MessageType.FRIEND_MESSAGE
    assert isinstance(chain, MessageChain) and len(chain.chain) == 1
    assert isinstance(chain.chain[0], Plain)
    text = chain.chain[0].text
    assert "连续 3 轮" in text and "全部 Key 冷却中" in text
    assert "12345" not in text + repr(log.mock_calls)
