"""自动榜单：模拟本地时钟、渲染和发送，捕获调度协程并在测试内直接等待。"""

import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest

from src.application.services import polling_tracking, rank_view
from src.application.services.ranking import RankingService
from src.presentation.commands.rank import rank_on
from src.shared.utils.notify_session import build_group_notify_session


class Monitor(polling_tracking.PollingTrackingMixin):
    def __init__(self):
        self.now = datetime(2026, 1, 2, 8, 30)
        self.config = {}
        self.notification_overrides = {}
        self.rank_push_groups = ["111", "222", "team_openid"]
        self.rank_push_all = False
        self.notify_sessions = {
            gid: build_group_notify_session("bot", gid)
            for gid in self.rank_push_groups + ["333"]
        }
        self._last_rank_push_date = None
        self.ranking_service = RankingService(now=lambda: self.now)
        self.rank_view = rank_view.RankViewService(self)
        self.rank_view.render_aggregated = AsyncMock(return_value="rank.png")
        self.rank_view.send_rank_image = AsyncMock()
        self.unlink = Mock()
        self.jobs = []

    async def drain(self):
        while self.jobs:
            await self.jobs.pop(0)

    async def tick(self, now):
        self.now = now
        self.rank_push_hour, self.rank_push_minute = now.hour, now.minute
        self._schedule_daily_rank(now)
        await self.drain()

    @property
    def renders(self):
        return [c.kwargs["group_id"] for c in self.rank_view.render_aggregated.await_args_list]

    @property
    def sends(self):
        return [c.args[0] for c in self.rank_view.send_rank_image.await_args_list]


@pytest.fixture
def p(monkeypatch):
    plugin = Monitor()
    clock = SimpleNamespace(now=lambda: plugin.now)
    monkeypatch.setattr(rank_view, "datetime", clock)
    monkeypatch.setattr(rank_view, "os", SimpleNamespace(unlink=plugin.unlink))
    monkeypatch.setattr(polling_tracking, "datetime", clock)
    monkeypatch.setattr(polling_tracking, "asyncio", SimpleNamespace(
        create_task=plugin.jobs.append, CancelledError=asyncio.CancelledError,
        sleep=AsyncMock(side_effect=[None, asyncio.CancelledError()]),
    ))
    return plugin


@pytest.mark.asyncio
@pytest.mark.parametrize("hour,minute,quiet", [
    (22, 59, False), (23, 0, True), (0, 0, True), (7, 59, True), (8, 0, False),
])
async def test_cross_midnight_group_exception_and_rank_switch(p, hour, minute, quiet):
    p.config["notify_quiet_hours"] = "23,8"
    p.notification_overrides = {
        "111": {"players": {"42": {"notify_quiet_hours": "0,0"}}},
        "222": {"notify_quiet_hours": "0,0", "types": {"rank": False}},
        "team_openid": {"notify_quiet_hours": "0,0",
                        "players": {"42": {"types": {"rank": False}}}},
    }
    await p.tick(datetime(2026, 1, 2, hour, minute))
    expected = ["team_openid"] if quiet else ["111", "team_openid"]
    assert p.renders == expected
    assert p.sends == [p.notify_sessions[gid] for gid in expected]


@pytest.mark.asyncio
async def test_real_loop_shared_render_subscribers_only_and_failure_isolated(p):
    p.rank_push_all = True
    p.rank_push_groups += [111, " 222 ", None]
    p.notification_overrides = {"222": {"types": {"rank": False}}}
    p.rank_view.send_rank_image.side_effect = [RuntimeError("first failed"), None]
    p._run_scheduled_poll = AsyncMock(return_value=None)
    with pytest.raises(asyncio.CancelledError):
        await p.global_poll_and_log_loop()
    await p.drain()
    await p.tick(p.now)
    p._run_scheduled_poll.assert_awaited_once()
    assert p.renders == [None]
    assert p.sends == [p.notify_sessions["111"], p.notify_sessions["team_openid"]]
    p.unlink.assert_called_once_with("rank.png")


@pytest.mark.asyncio
async def test_all_quiet_consumes_date_until_four_without_replay(p):
    p.config["notify_quiet_hours"] = "23,8"
    await p.tick(datetime(2026, 1, 1, 23, 0))
    assert p._last_rank_push_date == "2025-12-31"
    assert not p.renders and not p.sends
    p.config.clear()
    await p.tick(datetime(2026, 1, 2, 3, 59))
    assert not p.renders and not p.sends
    await p.tick(datetime(2026, 1, 2, 4, 0))
    assert p._last_rank_push_date == "2026-01-01"
    assert p.sends == [p.notify_sessions[gid] for gid in p.rank_push_groups]


@pytest.mark.asyncio
async def test_render_crosses_boundary_never_adds_new_targets(p):
    p.rank_push_all = True
    p.notification_overrides = {
        "111": {"notify_quiet_hours": "8,12"},
        "222": {"notify_quiet_hours": "23,8"},
    }

    async def render(**kwargs):
        p.now = p.now.replace(hour=8, minute=0)
        p.rank_push_groups.append("333")
        return "shared.png"

    p.rank_view.render_aggregated.side_effect = render
    await p.tick(datetime(2026, 1, 2, 7, 59))
    await p.tick(p.now)
    assert p.renders == [None]
    assert p.sends == [p.notify_sessions["team_openid"]]
    assert p.unlink.call_args_list == [call("shared.png")]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["off", "rebind", "unsubscribe", "mode"])
async def test_send_rechecks_scope_session_and_policy(p, change):
    p.rank_push_groups = ["111", "222"]

    async def render(**kwargs):
        if kwargs["group_id"] == "111":
            if change == "off":
                p.notification_overrides["111"] = {"types": {"rank": False}}
            elif change == "rebind":
                p.notify_sessions["111"] = build_group_notify_session("other", "111")
            elif change == "unsubscribe":
                p.rank_push_groups.remove("111")
            else:
                p.rank_push_all = True
        return "rank.png"

    p.rank_view.render_aggregated.side_effect = render
    await p.tick(p.now)
    assert p.sends == ([] if change == "mode" else [p.notify_sessions["222"]])


@pytest.mark.asyncio
async def test_invalid_sessions_or_no_subscriptions_do_not_broadcast(p):
    p.rank_push_all = True
    p.rank_push_groups = []
    await p.tick(p.now)
    assert p._last_rank_push_date is None
    p.rank_push_groups = ["111", "222", "444"]
    p.notify_sessions["111"] = p.notify_sessions["333"]
    p.notify_sessions["222"] = "bot:FriendMessage:222"
    await p.tick(p.now)
    assert not p.renders and not p.sends


@pytest.mark.asyncio
async def test_manual_command_ignores_quiet_and_type_without_claiming_date(p):
    p.config["notify_quiet_hours"] = "8,12"
    p.notification_overrides = {"222": {"types": {"rank": False}}}
    event = SimpleNamespace(get_group_id=lambda: "111", plain_result=str)
    replies = [reply async for reply in rank_on(p, event, "test")]
    assert len(replies) == 1 and p._last_rank_push_date is None
    assert p.renders == p.rank_push_groups
    assert p.sends == [p.notify_sessions[gid] for gid in p.rank_push_groups]
