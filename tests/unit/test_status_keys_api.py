"""通过 Plugin Pages 注册的处理器验证 Key 管理接口，不连接外部服务。"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from src.domain.monitoring import MonitorStateStore
from src.presentation.web import admin_api
from tests.unit.test_monitor_backup_api import request_route
from tests.unit.test_status_keys import env as env, limited, ok, sent_keys


BASE = f"/{admin_api.PLUGIN_NAME}/test/steam"
PATH = BASE + "/keys"
pytestmark = pytest.mark.asyncio


@pytest.fixture
def api(env, monkeypatch):
    context = SimpleNamespace(register_web_api=Mock())
    env.client.monitor_state = MonitorStateStore()
    admin_api.WebAdminAPI(env.client).register_routes(context)
    registered = [call.args for call in context.register_web_api.call_args_list
                  if call.args[0] in (PATH, BASE)]
    assert sorted((path, methods) for path, _, methods, _ in registered) == [
        (BASE, ["GET"]), (PATH, ["GET"]), (PATH, ["POST"]),
    ]
    routes = {(path, methods[0]): handler for path, handler, methods, _ in registered}
    monkeypatch.setattr(admin_api, "logger", env.log)

    async def dispatch(method="GET", body=b"{}", *, expected=200, path=PATH, username="private-admin"):
        response = await request_route(routes[path, method], method, path, username=username, body=body)
        assert response.status_code == expected
        assert response.headers["cache-control"] == "no-store"
        data = json.loads(response.body)
        output = json.dumps(data) + repr(env.log.mock_calls)
        for secret in ("first-secret", "second-secret", "private-", "example.invalid", "steamids="):
            assert secret not in output
        return data

    return dispatch


@pytest.mark.parametrize("method,path", [("GET", PATH), ("POST", PATH), ("GET", BASE)])
async def test_identity_required_before_body_or_access(env, api, method, path):
    for username in (None, " ", False):
        await api(method, {"username": "admin"}, expected=401, path=path, username=username)
    assert env.get.await_count == 0


async def test_read_only_and_strict_probe_fields(env, api):
    report = await api()
    assert [row["number"] for row in report["keys"]] == [1, 2]
    assert not report["probe_busy"] and report["probe_enabled"]
    assert await api() == report
    body = {"number": 1, "revision": report["revision"]}
    for invalid in (b"invalid", b"[]", {}, {"number": 1}, dict(body, key="private-key"),
                    dict(body, username="admin"), dict(body, attempts=9), dict(body, steamid="123"),
                    *(dict(body, number=i) for i in (True, "1", 1.0, -1, 0, 3))):
        await api("POST", invalid, expected=400)
    env.client.RETRY_TIMES = 0
    await api("POST", body, expected=409)
    assert not (await api())["probe_enabled"]
    env.client.configure("")
    assert (await api())["keys"] == []
    await api("POST", body, expected=409)
    assert env.get.await_count == 0


async def test_target_only_and_budget_across_users_and_reload(env, api):
    revision = (await api())["revision"]
    body = {"number": 2, "revision": revision}
    env.get.side_effect = [limited(90), ok(), ok()]
    result = await api("POST", body)
    assert not result["ok"] and result["result"] == "rate_limited"
    assert result["keys"][1]["probe_wait_seconds"] == 90
    assert result["keys"][0]["probe_wait_seconds"] == 5
    assert env.client.steam_key_cursor == 0
    assert sent_keys(env) == ["second-secret"]
    assert not env.sleep.await_count
    await api("POST", dict(body, number=1), expected=429, username="other")
    env.now += 5
    assert (await api("POST", dict(body, number=1)))["ok"]
    env.client.configure("second-secret,first-secret")
    updated = (await api())["revision"]
    assert updated != revision
    await api("POST", body, expected=409)
    env.now += 59
    await api("POST", dict(body, revision=updated), expected=429)
    selected = {"number": 1, "revision": updated}
    await api("POST", selected, expected=429)
    env.now += 26
    assert (await api("POST", selected))["ok"]
    assert sent_keys(env) == ["second-secret", "first-secret", "second-secret"]
    first, second = (await api())["keys"]
    assert first["requests"] == 2 and first["rate_limits"] == 1 and first["health"] == "healthy"
    assert second["requests"] == 1


async def test_poll_cooldown_not_bypassed_and_failure_is_redacted(env, api):
    body = {"number": 1, "revision": (await api())["revision"]}
    env.get.side_effect = [limited(10), httpx.ConnectError("private-url?key=first-secret")]
    await env.client.fetch_player_status("123", retry=1)
    await api("POST", body, expected=429)
    env.now += 10
    result = await api("POST", body)
    assert result["result"] == "network" and not result["ok"]
    assert result["keys"][0]["requests"] == 2
    assert sent_keys(env) == ["first-secret", "first-secret"]
    assert env.client.steam_key_cursor == 1


async def test_probes_exclude_each_other_and_release_on_cancellation(env, api):
    body = {"number": 1, "revision": (await api())["revision"]}
    seen = []

    async def interrupted(_url):
        env.now += 65
        seen.append(await api())
        await api("POST", dict(body, number=2), expected=409)
        raise asyncio.CancelledError

    env.get.side_effect = interrupted
    with pytest.raises(asyncio.CancelledError):
        await api("POST", body)
    assert seen[0]["probe_busy"] and seen[0]["keys"][0]["in_flight"] == 1
    after = await api()
    assert not after["probe_busy"] and after["keys"][0]["cancelled"] == 1
    env.get.side_effect = None
    env.get.return_value = ok()
    assert (await api("POST", body))["ok"]
    assert env.get.await_count == 2


async def test_poll_in_flight_and_configuration_change_before_send(env, api):
    body = {"number": 1, "revision": (await api())["revision"]}

    async def during_poll(_url):
        await api("POST", body, expected=409)
        return ok("123")

    env.get.side_effect = during_poll
    assert await env.client.fetch_player_status("123", retry=1)

    async def reload_on_enter():
        env.client.configure("second-secret,first-secret")
        return SimpleNamespace(get=env.get)

    httpx.AsyncClient.return_value.__aenter__.side_effect = reload_on_enter
    await api("POST", body, expected=409)
    assert env.get.await_count == 1
    report = await api()
    assert not report["probe_busy"] and [r["requests"] for r in report["keys"]] == [0, 1]


async def test_legacy_connectivity_uses_same_guard_and_hides_errors(env, api, capsys):
    env.client.STEAM_STORE_BASE = "https://example.invalid"
    env.get.side_effect = [ok(), httpx.ConnectError("private-url?key=first-secret")]
    results = await api(path=BASE)
    assert results["steam_api"] == "ok" and results["steam_store"] == "error"
    assert "private-" not in capsys.readouterr().out
    report = await api()
    assert report["keys"][0]["requests"] == 1 and report["keys"][1]["requests"] == 0
    await api("POST", {"number": 1, "revision": report["revision"]}, expected=429)
    assert env.get.await_count == 2


async def test_unexpected_failure_never_echoes_exception_or_retries(env, api, monkeypatch):
    body = {"number": 2, "revision": (await api())["revision"]}
    fetch = Mock(side_effect=RuntimeError("private-url?key=second-secret"))
    monkeypatch.setattr(env.client, "_fetch_status_players", fetch)
    await api("POST", body, expected=500)
    fetch.assert_called_once()
    assert not (await api())["probe_busy"]
    await api("POST", body, expected=429)
    assert not env.get.await_count
