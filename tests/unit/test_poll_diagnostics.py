"""用隔离时钟和模拟传输验证真实批查、状态消费及整分钟调度。"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from src.application.services import polling_tracking, status_change_tracking
from tests.unit.test_status_keys import Client, env as env, limited, ok, sent_keys


class Monitor(polling_tracking.PollingTrackingMixin, status_change_tracking.StatusChangeTrackingMixin, Client):
    def __init__(self):
        self.configure("first-secret,second-secret")
        self.running_groups = {"main", "off", "route"}
        self.group_monitor_enabled = {"off": False}
        self.group_steam_ids = {"main": ["private-sid"], "off": ["disabled"], "route": []}
        self.push_groups = {"private-sid": ["route"]}
        self.group_last_states = {}
        self.next_poll_time = {}
        self.fixed_poll_interval = 120
        self.smart_poll_intervals = [1, 3, 5, 10, 20, 30]
        self._last_round_logs = []
        self._startup_stale_groups = {}
        self._is_group_state_stale = Mock(return_value=False)
        self._save_persistent_data = Mock()
        self._resolve_bind_name = Mock(return_value="private-player")
        self._track_presence = Mock()
        self._settle_pending_offline_presence = Mock()
        self._flush_pending_end_notifications = AsyncMock()
        self.session_service = SimpleNamespace(tick_due=AsyncMock(), handle=AsyncMock(return_value=(None, [])))


@pytest.fixture
def monitor(env, monkeypatch):
    env.now = 600
    clock = SimpleNamespace(time=lambda: env.now)
    monkeypatch.setattr(polling_tracking, "time", clock)
    monkeypatch.setattr(status_change_tracking, "time", clock)
    monkeypatch.setattr(polling_tracking, "logger", env.log)
    return Monitor()


@pytest.mark.asyncio
async def test_shared_query_dedup_real_schedule_and_idle_snapshot(monitor, env):
    p = monitor
    p.group_steam_ids["main"] *= 2
    p.group_steam_ids["stopped"] = ["ignored"]
    assert p.poll_diagnostics() == {"last": None, "next_poll_at": 660, "in_progress": False}
    assert not p.next_poll_time
    due = p._due_players(env.now)
    assert due == {"main": ["private-sid"]}
    env.get.return_value = ok("private-sid")
    result = await p._run_scheduled_poll(due)
    assert result == {
        "source": "scheduled", "started_at": 600, "finished_at": 600, "requested": 1,
        "received": 1, "processed": 1, "processing_errors": 0, "outcome": "success", "reasons": [],
    }
    assert p.next_poll_time == {"main": {"private-sid": 720}}
    assert p.poll_diagnostics()["next_poll_at"] == 720
    env.now = 660
    assert await p._run_scheduled_poll(p._due_players(env.now)) is None
    assert p.poll_diagnostics()["last"] == result
    assert p.session_service.handle.await_count == env.get.await_count == 1
    p.next_poll_time["main"]["private-sid"] = 721
    assert p.poll_diagnostics()["next_poll_at"] == 780
    p.running_groups.remove("main")
    assert p.poll_diagnostics()["next_poll_at"] is None
    assert "private" not in json.dumps(p.poll_diagnostics())


@pytest.mark.asyncio
async def test_partial_response_keeps_missing_due_without_single_retry(monitor, env):
    p = monitor
    p.group_steam_ids["main"].append("missing")
    env.get.return_value = ok("private-sid")
    result = await p._run_scheduled_poll(p._due_players(env.now))
    assert (result["outcome"], result["requested"], result["received"]) == ("partial", 2, 1)
    assert result["reasons"] == ["missing_players"]
    assert p.poll_diagnostics()["next_poll_at"] == 660
    assert p._due_players(660) == {"main": ["missing"]}
    assert p.session_service.handle.await_count == env.get.await_count == 1
    result["reasons"].append("private")
    assert p.poll_diagnostics()["last"]["reasons"] == ["missing_players"]


@pytest.mark.asyncio
async def test_all_cooling_no_new_request_then_recovery(monitor, env):
    p = monitor
    env.get.side_effect = [limited(120), limited(180), ok("private-sid")]
    first = await p._run_scheduled_poll(p._due_players(env.now))
    assert first["outcome"] == "failed" and first["reasons"] == ["all_cooling", "rate_limited"]
    # 共享轮询在请求前清空到期结束卡，处理后再清空新增通知。检查队列不等于发送。
    assert p._flush_pending_end_notifications.await_count == 2
    env.now = 660
    second = await p._run_scheduled_poll(p._due_players(env.now))
    assert second["reasons"] == ["all_cooling"] and second["received"] == 0
    assert p._flush_pending_end_notifications.await_count == 4
    assert p.poll_diagnostics()["next_poll_at"] == 720
    assert env.get.await_count == 2 and not p.session_service.handle.await_count
    env.now = 720
    last = await p._run_scheduled_poll(p._due_players(env.now))
    assert last["outcome"] == "success" and not last["reasons"]
    assert p.poll_diagnostics()["next_poll_at"] == 840
    assert sent_keys(env) == ["first-secret", "second-secret", "first-secret"]
    assert p._settle_pending_offline_presence.call_count == 3
    assert [c.args for c in p.session_service.tick_due.await_args_list] == [(600,), (660,), (720,)]
    assert p._flush_pending_end_notifications.await_count == 6


@pytest.mark.asyncio
async def test_chunk_failure_and_recovered_retry_are_local_to_each_poll(monitor, env):
    p = monitor
    ids = [str(i) for i in range(101)]
    p.group_steam_ids["main"] = ids
    p.RETRY_TIMES = 1
    env.get.side_effect = [ok(*ids[:100]), httpx.ConnectError("private-url?key=second-secret")]
    result = await p._run_scheduled_poll({"main": ids})
    assert result["received"] == 100 and result["requested"] == 101
    assert result["outcome"] == "partial" and result["reasons"] == ["network"]
    p.RETRY_TIMES = 2
    env.get.side_effect = [httpx.Response(503), ok("100")]
    result = await p._run_scheduled_poll({"main": ["100"]})
    assert result["outcome"] == "success" and not result["reasons"]
    assert env.get.await_count == 4 and env.sleep.await_count == 1


@pytest.mark.asyncio
async def test_no_key_disabled_and_busy_are_distinct_from_missing_players(monitor, env):
    p = monitor
    due = p._due_players(env.now)
    p.configure("")
    assert (await p._run_scheduled_poll(due))["reasons"] == ["no_key"]
    p.configure("first-secret")
    p.RETRY_TIMES = 0
    assert (await p._run_scheduled_poll(due))["reasons"] == ["disabled"]
    p.RETRY_TIMES = 1
    p._status_probe = p._status_keys[0]
    assert (await p._run_scheduled_poll(due))["reasons"] == ["key_busy"]
    assert not env.get.await_count


@pytest.mark.asyncio
async def test_startup_baseline_and_late_completion_do_not_replace_newer_round(monitor, env):
    p = monitor
    env.get.return_value = ok("private-sid")
    await p.init_poll_time_once()
    assert p.poll_diagnostics()["last"]["source"] == "startup"
    assert p.session_service.handle.await_args.kwargs["skip_push"] is True
    assert not p._startup_stale_groups
    async with p._poll_round("startup", ["private-sid"]):
        assert p.poll_diagnostics()["in_progress"]
        env.now = 720
        scheduled = await p._run_scheduled_poll(p._due_players(env.now))
        env.now += 10
    assert scheduled["source"] == "scheduled"
    assert p.poll_diagnostics()["last"] == scheduled
    assert not p.poll_diagnostics()["in_progress"]


@pytest.mark.asyncio
async def test_processing_failure_exception_and_cancellation_are_sanitized(monitor, env):
    p = monitor
    p.group_steam_ids["main"].append("second")
    env.get.return_value = ok("private-sid", "second")
    p.check_status_change = AsyncMock(side_effect=[RuntimeError("private-key"), "ok"])
    result = await p._run_scheduled_poll({"main": ["private-sid", "second"]})
    assert result["outcome"] == "partial" and result["processing_errors"] == 1
    assert result["reasons"] == ["process"]
    for error, outcome, reason in [(RuntimeError("private-url"), "failed", "fetch"),
                                   (asyncio.CancelledError(), "cancelled", "cancelled")]:
        p._fetch_statuses_while_ticking = AsyncMock(side_effect=error)
        with pytest.raises(type(error)):
            await p._run_scheduled_poll(p._due_players(env.now))
        snapshot = p.poll_diagnostics()
        assert not snapshot["in_progress"] and snapshot["last"]["outcome"] == outcome
        assert snapshot["last"]["reasons"] == [reason]
        assert "private" not in json.dumps(snapshot) + repr(env.log.mock_calls)


@pytest.mark.asyncio
async def test_real_loop_accounts_for_slow_fetch_and_post_poll_wait(monitor, env):
    p = monitor
    env.now = 595
    delays = []

    async def advance(delay):
        delays.append(delay)
        if len(delays) > 1:
            raise asyncio.CancelledError
        env.now += delay

    async def slow(_url):
        env.now += 25
        return ok()

    env.sleep.side_effect = advance
    env.get.side_effect = slow
    with pytest.raises(asyncio.CancelledError):
        await p.global_poll_and_log_loop()
    assert delays == [5, 40]
    snapshot = p.poll_diagnostics()
    assert snapshot["last"]["started_at"] == 600 and snapshot["last"]["finished_at"] == 625
    assert snapshot["next_poll_at"] == 720
    p.session_service.tick_due.assert_awaited_once_with(600)
    assert p._flush_pending_end_notifications.await_count == 2


@pytest.mark.asyncio
async def test_single_manual_uses_global_gate_and_live_stats(monitor, env):
    monitor.group_steam_ids["main"].append("other")
    env.get.return_value = ok("private-sid")
    reason, _ = await monitor.manual_poll(steam_id="missing")
    assert reason == "empty" and monitor.manual_poll_wait() == 0
    reason, report = await monitor.manual_poll(steam_id="private-sid")
    assert reason == "accepted" and report["requested"] == 1
    assert "other" not in monitor._player_poll
    stat = monitor._player_poll["private-sid"]
    assert stat["success"] == env.now and stat["interval"] == 120 and not stat["failures"]
    assert (await monitor.manual_poll())[0] == "waiting"
    key = monitor.stats()[0]
    assert key["success_percent"] == 100 and key["average_ms"] >= 0 and key["last_success_at"]
