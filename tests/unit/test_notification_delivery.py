"""真实会话、路由、队列及去重，替换宿主发送端和本地时钟。"""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from src.application.services import notification_queue, notification_tracking, session_service
from src.application.services.notification_queue import enqueue_notifications
from src.application.services.notification_tracking import NotificationTrackingMixin
from src.shared.utils import quiet_hours
from tests.unit.test_session_service import FakePlugin


MAIN = "test:GroupMessage:0_111"
PUSH = "test:GroupMessage:7_222"
OTHER = "test:GroupMessage:team_openid"


class Monitor(FakePlugin, NotificationTrackingMixin):
    def __init__(self):
        super().__init__()
        self.config.update(notify_send_image=False, notify_send_text=True)
        self.group_steam_ids = {"111": ["42", "43"]}
        self.running_groups = {"111"}
        self.notify_sessions = {
            "111": MAIN, "222": PUSH, "team_openid": OTHER, "333": "test:GroupMessage:0_333",
        }
        self.push_groups = {"42": ["222", "222", "team_openid", "333"], "43": ["222"]}
        self.group_monitor_enabled = {"333": False}
        self.notification_overrides = {}
        self.context = SimpleNamespace(send_message=AsyncMock())

    def pending(self):
        # 合并后按实际来源/目标群分桶（111/222/team_openid…），不再是单群桶。
        return [
            (n.get("_target_session") or n.get("_target_key"), n["type"])
            for items in self._pending_end_notifications.values() for n in items
        ]

    def recipients(self):
        return [call.args[0] for call in self.context.send_message.await_args_list]


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        current = datetime(2026, 1, 1, 23, 30)

        @classmethod
        def now(cls):
            return cls.current

        @classmethod
        def fromtimestamp(cls, timestamp):
            return cls.current

    for module in (notification_queue, notification_tracking, quiet_hours, session_service):
        monkeypatch.setattr(module, "datetime", Clock)
    return Clock


def start(sid="42"):
    return dict(type="start", sid=sid, gameid="1", name=sid, game="A", start_time=1000)


async def finish_game(p):
    service = p.session_service
    await service.handle("111", "42", "1", 1000, player_name="P", current_game_name="A")
    await service.handle("111", "42", None, 1600, player_name="P")
    await service.tick_due(1780)
    await service.tick_due(1840)
    assert p.playtime == [("42", "1", "A", 10.0)]
    assert len(p.sessions) == 1 and p.sessions[0]["end_time"] == 1600
    assert service.get("111", "42") is None


@pytest.mark.asyncio
async def test_game_events_can_opt_in_per_target_when_global_off():
    p = Monitor()
    p.config.update(enable_game_start_notify=False, enable_game_end_notify=False)
    p.notification_overrides = {
        "222": {"types": {"start": True, "end": True}, "players": {"42": {"types": {"end": False}}}},
        "team_openid": {"players": {"42": {"types": {"end": True}}}},
        "333": {"types": {"start": True, "end": True}},
    }
    await finish_game(p)
    assert p.pending() == [(PUSH, "start"), (OTHER, "end")]
    await p._flush_pending_end_notifications()
    assert sorted(p.recipients()) == sorted([PUSH, OTHER])
    assert not p.pending()


@pytest.mark.asyncio
async def test_all_muted_still_settles_once(clock):
    p = Monitor()
    p.config["notify_quiet_hours"] = "23,8"
    p.notification_overrides = {"222": {"types": {"end": True}}}
    await finish_game(p)
    assert not p.pending()
    clock.current = datetime(2026, 1, 2, 8)
    await p._flush_pending_end_notifications()
    p.context.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_global_quiet_exemption_is_only_for_one_player_and_recipient(clock):
    p = Monitor()
    p.config["notify_quiet_hours"] = "23,8"
    p.notification_overrides = {"222": {"players": {"42": {"notify_quiet_hours": "0,0"}}}}
    enqueue_notifications(p, "111", [start(), start("43")])
    assert p.pending() == [(PUSH, "start")]
    await p._flush_pending_end_notifications()
    assert p.recipients() == [PUSH]
    assert {key[1] for key in p._sent_notification_events} == {"42"}
    clock.current = datetime(2026, 1, 2, 8)
    await p._flush_pending_end_notifications()
    assert p.recipients() == [PUSH]


@pytest.mark.asyncio
async def test_muted_target_consumed_before_failure_retry_and_cooldown(clock):
    p = Monitor()
    p.notification_overrides = {"111": {"notify_quiet_hours": "23,8"}}
    failures = [PUSH]

    async def send(session, chain):
        if session in failures:
            failures.remove(session)
            raise RuntimeError("offline")

    p.context.send_message.side_effect = send
    enqueue_notifications(p, "111", [start()])
    await p._flush_pending_end_notifications()
    assert sorted(p.recipients()) == sorted([PUSH, OTHER])
    assert p.pending() == [(PUSH, "start")]
    assert set(p._notification_cooldowns) == {("test", "222")}
    assert not p._inflight_notification_events
    await p._flush_pending_end_notifications()
    assert len(p.recipients()) == 2
    clock.current = datetime(2026, 1, 2, 8)
    p._notification_cooldowns[("test", "222")] = (1, 0)
    await p._flush_pending_end_notifications()
    assert p.recipients().count(PUSH) == 2 and p.recipients().count(OTHER) == 1
    assert MAIN not in p.recipients() and not p.pending()
    assert not p._notification_cooldowns


@pytest.mark.asyncio
async def test_retry_rechecks_changed_policy_before_render_or_send():
    p = Monitor()
    p._notification_cooldowns = {("test", "222"): (1, float("inf"))}
    enqueue_notifications(p, "111", [start()])
    await p._flush_pending_end_notifications()
    assert p.pending() == [(PUSH, "start")]
    p.notification_overrides = {"222": {"types": {"start": False}}}
    p._notification_cooldowns.clear()
    p.config["notify_send_image"] = True
    p._render_notification_image = AsyncMock()
    await p._flush_pending_end_notifications()
    p._render_notification_image.assert_not_awaited()
    assert not p.pending() and PUSH not in p.recipients()


async def observe(p, now, state):
    with patch("src.application.services.status_change_tracking.time.time", return_value=now):
        await p.check_status_change("111", single_sid="42", status_override={"personastate": state, "name": "P"})


@pytest.mark.asyncio
async def test_presence_opt_in_uses_one_shared_debounce_and_duration():
    p = Monitor()
    p.config.update(enable_user_online_notify=False, enable_user_offline_notify=False)
    p.group_last_states = {"111": {"42": {"personastate": 0}}}
    p.notification_overrides = {
        "222": {"types": {"online": True}},
        "team_openid": {"players": {"42": {"types": {"offline": True}}}},
    }
    await observe(p, 1000, 1)
    assert p.pending() == [(PUSH, "online")]
    with patch("time.time", return_value=1000):
        await p._flush_pending_end_notifications()
    await observe(p, 2200, 0)
    assert list(p._presence_pending_offline) == ["42"]
    assert p._presence_pending_offline["42"]["online_minutes"] == 20
    await observe(p, 2320, 0)
    p._settle_pending_offline_presence(2380)
    p._settle_pending_offline_presence(2440)
    assert p.pending() == [(OTHER, "offline")]
    assert not p._presence_pending_offline
    await p._flush_pending_end_notifications()
    assert p.recipients() == [PUSH, OTHER]


@pytest.mark.asyncio
async def test_last_offline_opt_in_removed_during_debounce():
    p = Monitor()
    p.group_last_states = {"111": {"42": {"personastate": 1}}}
    p.notification_overrides = {"222": {"types": {"offline": True}}}
    await observe(p, 1000, 0)
    assert "42" in p._presence_pending_offline
    p.notification_overrides["222"]["types"]["offline"] = False
    p._settle_pending_offline_presence(1180)
    assert not p._presence_pending_offline and not p.pending()


async def resume_game(p, sid="42", *, skip_push=False):
    """拦截原有直发调度，逐一等待协程结束，不留后台任务。"""
    service = p.session_service
    previous = (list(p.sessions), list(p.playtime))
    p.config.update(enable_game_start_notify=False, enable_game_end_notify=False)
    await service.handle("111", sid, "1", 1000, player_name="P", current_game_name="A")
    await service.handle("111", sid, None, 1100, player_name="P")
    sends = []
    with patch.object(session_service.asyncio, "create_task", side_effect=sends.append):
        resumed, events = await service.handle(
            "111", sid, "1", 1200, player_name="P", current_game_name="A", skip_push=skip_push,
        )
    for send in sends:
        await send
    assert [event.kind for event in events] == ["fluctuation"]
    assert resumed.state == "playing" and resumed.started_at == 1000
    assert (p.sessions, p.playtime) == previous and not p.pending()
    return len(sends)


@pytest.mark.asyncio
async def test_network_group_opt_in_and_player_exceptions_preserve_one_session():
    p = Monitor()
    p.config["enable_network_fluctuation_notify"] = False
    p.notification_overrides = {
        "222": {"types": {"network": True}, "players": {"43": {"types": {"network": False}}}},
        "team_openid": {"types": {"network": False}, "players": {"42": {"types": {"network": True}}}},
        "333": {"types": {"network": True}},
    }
    assert await resume_game(p) == 1
    assert p.recipients() == [PUSH, OTHER]
    assert "网络波动" in p.context.send_message.await_args.args[1].chain[0].text
    await p.session_service.handle("111", "42", None, 1600, player_name="P")
    await p.session_service.tick_due(1780)
    await p.session_service.tick_due(1840)
    assert p.playtime == [("42", "1", "A", 10.0)]
    assert len(p.sessions) == 1 and p.sessions[0]["end_time"] == 1600
    assert await resume_game(p, "43") == 0
    assert p.recipients() == [PUSH, OTHER]


@pytest.mark.asyncio
@pytest.mark.parametrize("hour,minute,expected", [
    (22, 59, [MAIN, PUSH, OTHER]), (23, 0, [PUSH, OTHER]),
    (0, 0, [PUSH]), (7, 59, [PUSH]), (8, 0, [MAIN, PUSH, OTHER]),
])
async def test_network_quiet_windows_per_actual_session(clock, hour, minute, expected):
    clock.current = datetime(2026, 1, 1 if hour >= 22 else 2, hour, minute)
    p = Monitor()
    p.config.update(enable_network_fluctuation_notify=True, notify_quiet_hours="23,8")
    p.notification_overrides = {
        "222": {"players": {"42": {"notify_quiet_hours": "0,0"}}},
        "team_openid": {"notify_quiet_hours": "0,8"},
    }
    await resume_game(p)
    assert p.recipients() == expected
    clock.current = datetime(2026, 1, 2, 9)
    await p._flush_pending_end_notifications()
    assert p.recipients() == expected


@pytest.mark.asyncio
async def test_network_failure_does_not_block_next_target_or_retry(clock):
    p = Monitor()
    p.config["enable_network_fluctuation_notify"] = True
    p.notification_overrides = {"222": {"notify_quiet_hours": "0,8"}}

    async def send(session, chain):
        if session == MAIN:
            clock.current = datetime(2026, 1, 2, 0)
            raise RuntimeError("offline")

    p.context.send_message.side_effect = send
    await resume_game(p)
    assert p.recipients() == [MAIN, OTHER]
    assert not p.pending()


@pytest.mark.asyncio
@pytest.mark.parametrize("skip_push,blacklisted", [(True, False), (False, True)])
async def test_network_override_cannot_bypass_baseline_or_game_filter(skip_push, blacklisted):
    p = Monitor()
    p.notification_overrides = {"222": {"types": {"network": True}}}
    if blacklisted:
        p.config.update(game_filter_mode="黑名单", game_filter_ids="1")
    assert await resume_game(p, skip_push=skip_push) == 0
    p.context.send_message.assert_not_awaited()
