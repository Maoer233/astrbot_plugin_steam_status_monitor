"""通过真实注册路由读取轮询诊断和触发手动刷新；时间、Steam 传输和通知出口均隔离。"""
import asyncio
import json
from contextlib import asynccontextmanager
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from src.application.services import polling_tracking
from src.application.services.notification_tracking import NotificationTrackingMixin
from src.application.services.session_service import SessionService
from src.domain.monitoring import MonitorStateStore
from src.presentation.web import admin_api
from tests.unit.test_monitor_backup_api import request_route
from tests.unit.test_poll_diagnostics import monitor as monitor
from tests.unit.test_status_keys import env as env, limited, ok, sent_keys


pytestmark = pytest.mark.asyncio
PATH = f"/{admin_api.PLUGIN_NAME}/poll/refresh"
DIAGNOSTICS = f"/{admin_api.PLUGIN_NAME}/poll/diagnostics"
SID = "private-sid"


@pytest.fixture
def poll_api(monitor, env, monkeypatch):
    monkeypatch.setattr(polling_tracking, "monotonic", lambda: env.now)
    monkeypatch.setattr(admin_api, "logger", env.log)
    monitor.monitor_state = MonitorStateStore()
    context = SimpleNamespace(register_web_api=Mock())
    admin_api.WebAdminAPI(monitor).register_routes(context)
    registered = [call.args for call in context.register_web_api.call_args_list
                  if call.args[0] in (PATH, DIAGNOSTICS)]
    assert sorted((path, methods) for path, _, methods, _ in registered) == [
        (DIAGNOSTICS, ["GET"]), (PATH, ["POST"]),
    ]
    routes = {path: (handler, methods[0]) for path, handler, methods, _ in registered}

    async def dispatch(path, body=b"{}", *, username="private-admin", expected=200):
        handler, method = routes[path]
        response = await request_route(handler, method, path, username=username, body=body)
        assert response.status_code == expected
        assert response.headers["cache-control"] == "no-store"
        data = json.loads(response.body)
        output = json.dumps(data) + repr(env.log.mock_calls)
        for value in ("private-", "first-secret", "second-secret", "example.invalid", "steamids="):
            assert value not in output
        return data

    return dispatch


@pytest.fixture
def refresh(poll_api):
    return partial(poll_api, PATH)


@pytest.fixture
def diagnostics(poll_api):
    return partial(poll_api, DIAGNOSTICS)


async def test_diagnostics_checks_login_before_snapshot_and_sanitizes_errors(monitor, env, diagnostics):
    monitor.poll_diagnostics = Mock(side_effect=RuntimeError("private-url?key=first-secret"))
    monitor.manual_poll_wait = Mock()
    for username in (None, " ", False):
        await diagnostics({"username": "admin"}, username=username, expected=401)
    monitor.poll_diagnostics.assert_not_called()
    await diagnostics(expected=500)
    monitor.poll_diagnostics.assert_called_once_with()
    monitor.manual_poll_wait.assert_not_called()
    env.get.assert_not_awaited()


async def test_diagnostics_read_only_even_with_forged_body(monitor, env, diagnostics):
    initial = {"last": None, "in_progress": False, "next_poll_at": 660, "wait_seconds": 0}
    assert await diagnostics({"refresh": True, "steamid": SID}) == initial
    assert await diagnostics() == initial
    monitor.running_groups.remove("main")
    assert await diagnostics() == dict(initial, next_poll_at=None)
    assert not monitor.next_poll_time
    env.get.assert_not_awaited()
    monitor.session_service.tick_due.assert_not_awaited()
    monitor._save_persistent_data.assert_not_called()


async def test_login_precedes_parsing_and_only_empty_object_is_accepted(monitor, env, refresh):
    for username in (None, " ", False):
        await refresh({"username": "admin"}, username=username, expected=401)
    for body in (b"invalid", b"[]", b"null", {"username": "admin"}, {"retry": 9}, {"steamid": SID}):
        await refresh(body, expected=400)
    assert monitor.manual_poll_wait() == 0
    assert monitor.poll_diagnostics()["last"] is None
    env.get.assert_not_awaited()
    monitor.session_service.tick_due.assert_not_awaited()


async def test_rejected_refresh_never_spends_budget(monitor, env, refresh):
    monitor.running_groups.remove("main")
    await refresh(expected=409)
    monitor.running_groups.add("main")
    monitor.configure("")
    await refresh(expected=409)
    monitor.configure("first-secret")
    monitor.RETRY_TIMES = 0
    await refresh(expected=409)
    monitor.RETRY_TIMES = 3
    monitor._status_probe = monitor._status_keys[0]
    await refresh(expected=409)
    monitor._status_probe = None
    monitor._poll_stopping = True
    await refresh(expected=409)
    assert not monitor.manual_poll_wait()
    env.get.assert_not_awaited()
    monitor.session_service.tick_due.assert_not_awaited()


@asynccontextmanager
async def paused_fetch(env, operation):
    """在 HTTP 请求已发出、尚未收到快照的确定位置交错两次操作。"""
    entered, release = asyncio.Event(), asyncio.Event()

    async def receive(_url):
        entered.set()
        await release.wait()
        return ok(SID)

    env.get.side_effect = receive
    task = asyncio.create_task(operation())
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        yield task
    finally:
        release.set()
        env.get.side_effect = None
        await asyncio.gather(task, return_exceptions=True)


async def test_diagnostics_tracks_last_completed_round_and_live_wait(monitor, env, diagnostics, refresh):
    env.get.return_value = ok()
    await monitor._run_scheduled_poll()
    failed = {
        "source": "scheduled", "started_at": 600, "finished_at": 600,
        "requested": 1, "received": 0, "processed": 0, "processing_errors": 0,
        "outcome": "failed", "reasons": ["missing_players"],
    }
    assert await diagnostics() == {
        "last": failed, "in_progress": False, "next_poll_at": 660, "wait_seconds": 0,
    }
    async with paused_fetch(env, refresh) as task:
        assert await asyncio.wait_for(diagnostics(username="other"), timeout=1) == {
            "last": failed, "in_progress": True, "next_poll_at": 660, "wait_seconds": 60,
        }
    completed = await task
    assert completed["ok"] and completed["result"]["source"] == "manual"
    env.now += 59.5
    assert await diagnostics() == {
        "last": completed["result"], "in_progress": False, "next_poll_at": 720, "wait_seconds": 1,
    }
    env.now += 0.5
    assert (await diagnostics())["wait_seconds"] == 0
    assert env.get.await_count == monitor.session_service.tick_due.await_count == 2


@pytest.mark.parametrize("startup", [True, False])
async def test_refresh_does_not_queue_behind_poll(monitor, env, refresh, startup):
    if startup:
        monitor._init_poll_task = asyncio.get_running_loop().create_future()
        await refresh(expected=409)
        monitor._init_poll_task.set_result(None)
    operation = monitor.init_poll_time_once if startup else monitor._run_scheduled_poll
    async with paused_fetch(env, operation) as task:
        assert monitor.poll_diagnostics()["in_progress"]
        await asyncio.wait_for(refresh(expected=409), timeout=1)
        assert not monitor.manual_poll_wait()
    await task
    assert not monitor.poll_diagnostics()["in_progress"]
    assert monitor.session_service.handle.await_count == env.get.await_count == 1


async def test_manual_owns_round_and_cooldown_across_admins(monitor, env, refresh):
    monitor.next_poll_time = {"main": {SID: 900}}
    monitor.group_steam_ids["stopped"] = ["ignored"]
    async with paused_fetch(env, refresh) as task:
        await asyncio.wait_for(refresh(username="other", expected=409), timeout=1)
        assert await asyncio.wait_for(monitor._run_scheduled_poll(), timeout=1) is None
        monitor.session_service.tick_due.assert_awaited_once_with(600)
    data = await task
    assert data["ok"] and data["wait_seconds"] == 60
    assert data["result"] == monitor.poll_diagnostics()["last"]
    assert data["result"]["source"] == "manual" and data["result"]["requested"] == 1
    assert monitor.session_service.handle.await_count == env.get.await_count == 1
    env.now += 59
    await refresh(username="other", expected=429)
    assert monitor.manual_poll_wait() == 1 and env.get.await_count == 1
    env.now += 1
    env.get.return_value = ok(SID)
    assert (await refresh(username="other"))["ok"]
    assert env.get.await_count == 2


async def test_each_unique_batch_gets_one_attempt_and_no_fallback(monitor, env, refresh):
    ids = [str(i) for i in range(101)]
    monitor.group_steam_ids["main"] = ids + ids
    env.get.side_effect = [limited(120), ok("100")]
    data = await refresh()
    result = data["result"]
    assert not data["ok"] and result["outcome"] == "partial"
    assert (result["requested"], result["received"], result["reasons"]) == (101, 1, ["rate_limited"])
    batches = [parse_qs(urlsplit(call.args[0]).query)["steamids"][0].split(",")
               for call in env.get.await_args_list]
    assert batches == [ids[:100], ids[100:]]
    assert sent_keys(env) == ["first-secret", "second-secret"]
    env.sleep.assert_not_awaited()
    monitor.session_service.handle.assert_awaited_once()
    assert monitor.session_service.handle.await_args.args[:2] == ("main", "100")


async def test_pool_cooling_outlasts_manual_interval_then_recovers(monitor, env, refresh):
    monitor.configure("first-secret")
    env.get.side_effect = [limited(120), ok(SID)]
    result = (await refresh())["result"]
    assert result["outcome"] == "failed" and "all_cooling" in result["reasons"]
    env.now += 60
    await refresh(expected=429)
    assert not monitor.manual_poll_wait() and env.get.await_count == 1
    assert monitor.poll_diagnostics()["last"] == result
    env.now += 60
    assert (await refresh())["ok"]
    assert env.get.await_count == 2


@pytest.mark.parametrize("cancel", [False, True])
async def test_failure_releases_lock_but_keeps_budget(monitor, env, refresh, cancel):
    if cancel:
        async with paused_fetch(env, refresh) as task:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert monitor.poll_diagnostics()["last"]["reasons"] == ["cancelled"]
        assert not any(state.in_flight for state in monitor._status_keys)
    else:
        monitor.session_service.tick_due.side_effect = RuntimeError("private-url?key=first-secret")
        await refresh(expected=500)
        monitor.session_service.tick_due.side_effect = None
        assert monitor.poll_diagnostics()["last"]["reasons"] == ["settle"]
        env.get.assert_not_awaited()
    assert monitor._manual_poll_task is None and not monitor.poll_diagnostics()["in_progress"]
    await refresh(expected=429)
    env.now += 60
    env.get.return_value = ok(SID)
    assert (await refresh())["ok"]
    assert monitor.session_service.handle.await_count == 1


async def test_due_exit_booked_once_and_sent_once_per_recipient(monitor, env, refresh):
    # 使用真实会话状态机和通知队列，只替换记账与发送出口。
    p = monitor
    p.session_service = SessionService(p)
    p.group_recent_games = {}
    p.group_last_quit_times = {}
    p._pending_end_notifications = {}
    p._end_game_tip = Mock(return_value="")
    p.ranking_service = Mock()
    p._get_notify_sessions = lambda gid, sid: [gid, *p.push_groups[sid]]
    p._flush_pending_end_notifications = NotificationTrackingMixin._flush_pending_end_notifications.__get__(p)
    p._send_merged_notification = AsyncMock(return_value=[])
    await p.session_service.handle("main", SID, "730", 120, skip_push=True)
    session, _ = await p.session_service.handle("main", SID, None, 420)
    assert session.exit_deadline == env.now
    async with paused_fetch(env, refresh) as task:
        p._send_merged_notification.assert_awaited_once()
        assert await asyncio.wait_for(p._run_scheduled_poll(), timeout=1) is None
    assert (await task)["ok"]
    assert await p._run_scheduled_poll() is None
    env.now += 60
    env.get.return_value = ok(SID)
    assert (await refresh())["ok"]
    p.ranking_service.record_closed.assert_called_once()
    assert p.ranking_service.record_closed.call_args.args[3:5] == (120, 420)
    p._send_merged_notification.assert_awaited_once()
    group, items = p._send_merged_notification.await_args.args
    assert group == "main" and not p._pending_end_notifications
    assert sorted((n["type"], n["_target_session"]) for n in items) == [("end", "main"), ("end", "route")]
