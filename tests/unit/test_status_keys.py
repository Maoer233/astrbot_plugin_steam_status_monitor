"""状态客户端离线测试：只推进模拟时钟，不发送真实请求。"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from src.infrastructure.clients import status_keys, steam
from src.plugin.runtime_config import sync_keys


class Client(steam.SteamClientMixin):
    STEAM_API_BASE = "https://example.invalid"
    RETRY_TIMES = 3
    proxy = None

    def configure(self, keys):
        self.config = {"steam_api_key": keys}
        sync_keys(self)

    def stats(self):
        return status_keys.status_key_stats(self)


def ok(*ids):
    return httpx.Response(200, json={"response": {"players": [
        {"steamid": sid, "personaname": "Player"} for sid in ids
    ]}})


def limited(seconds):
    return httpx.Response(429, headers={"Retry-After": str(seconds)})


@pytest.fixture
def env(monkeypatch):
    client = Client()
    client.configure("first-secret,second-secret")
    ctx = SimpleNamespace(client=client, now=100, get=AsyncMock(), sleep=AsyncMock(), log=Mock())
    transport = Mock()
    transport.return_value = AsyncMock()
    transport.return_value.__aenter__.return_value.get = ctx.get
    monkeypatch.setattr(steam.httpx, "AsyncClient", transport)
    monkeypatch.setattr(steam.asyncio, "sleep", ctx.sleep)
    monkeypatch.setattr(steam, "logger", ctx.log)
    monkeypatch.setattr(status_keys, "monotonic", lambda: ctx.now)
    return ctx


def sent_keys(env):
    return [parse_qs(urlsplit(call.args[0]).query)["key"][0] for call in env.get.await_args_list]


@pytest.mark.asyncio
async def test_rate_limit_skipped_across_single_and_batch_then_recovers(env):
    client = env.client
    env.get.side_effect = [limited(600), ok("1"), ok("2"), ok("3")]
    assert (await client.fetch_player_status("1"))["name"] == "Player"
    batch_player = (await client.fetch_player_statuses_batch(["2"]))["2"]
    assert batch_player["name"] == "Player"
    # 缺 personastate 是「未知」，不写默认 0（离线）；见 main 的 normalize_personastate 语义。
    assert "personastate" not in batch_player
    first, second = client.stats()
    assert first["health"] == "cooling" and first["cooldown_seconds"] == 600
    assert first["rate_limits"] == first["failures"] == first["requests"] == 1
    assert second["successes"] == second["requests"] == 2
    assert second["health"] == "healthy"
    assert env.sleep.await_count == 1 and 0 < env.sleep.await_args.args[0] < 2
    env.now += 600
    assert (await client.fetch_player_status("3"))["name"] == "Player"
    assert sent_keys(env) == ["first-secret", "second-secret", "second-secret", "first-secret"]
    recovered = client.stats()[0]
    assert recovered["health"] == "healthy" and not recovered["last_error"]
    assert recovered["consecutive_failures"] == recovered["cooldown_seconds"] == 0
    assert recovered["requests"] == 2 and recovered["rate_limits"] == 1


@pytest.mark.asyncio
async def test_all_cooling_no_spin_no_fallback_and_no_early_probe(env):
    client = env.client
    env.get.side_effect = [limited(8), httpx.Response(403), ok("1")]
    assert await client.fetch_player_statuses_batch([str(i) for i in range(301)], retry=8) == {}
    env.now += 7
    assert await client.fetch_player_status("1") is None
    assert await client.fetch_player_statuses_batch(["2"]) == {}
    assert env.get.await_count == 2 and env.sleep.await_count == 1
    assert [s["last_error"] for s in client.stats()] == ["rate_limited", "auth"]
    env.now += 1
    assert "1" in await client.fetch_player_statuses_batch(["1"])
    assert env.get.await_count == 3
    assert [s["health"] for s in client.stats()] == ["healthy", "cooling"]


@pytest.mark.asyncio
async def test_hot_reload_preserves_by_value_and_removes_retired_keys(env):
    client = env.client
    env.get.side_effect = [limited(30), ok("2"), ok("3")]
    assert await client.fetch_player_status("1", retry=1) is None
    client.configure("first-secret,second-secret")
    assert client.steam_key_cursor == 1
    client.configure(" second-secret，first-secret,second-secret,third-secret")
    assert [s["requests"] for s in client.stats()] == [0, 1, 0]
    assert client.stats()[1]["cooldown_seconds"] == 30
    await client.fetch_player_status("2")
    await client.fetch_player_status("3")
    assert sent_keys(env) == ["first-secret", "second-secret", "third-secret"]
    client.configure("")
    assert not client.stats() and await client.fetch_player_status("4") is None
    client.configure("first-secret")
    assert client.stats()[0]["health"] == "cooling"
    assert env.get.await_count == 3


@pytest.mark.asyncio
async def test_attempt_budget_per_chunk_and_partial_results(env):
    client = env.client
    client.configure("first-secret,second-secret,third-secret,fourth-secret")
    env.get.side_effect = [limited(20), limited(20), ok("100"), ok("200")]
    ids = [str(i) for i in range(201)]
    assert await client.fetch_player_statuses_batch(ids, retry=0) == {}
    assert not env.get.await_count
    result = await client.fetch_player_statuses_batch(ids, retry=2)
    assert set(result) == {"100", "200"}
    assert [len(call.args[0].split("steamids=")[1].split(",")) for call in env.get.await_args_list] == [
        100, 100, 100, 1
    ]
    assert [s["requests"] for s in client.stats()] == [1, 1, 1, 1]
    assert env.sleep.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [
    httpx.Response(420), httpx.Response(200, headers={"X-EResult": "84"}),
    httpx.Response(429, headers={"Retry-After": "NaN"}),
])
async def test_other_rate_limit_signals_use_finite_backoff(env, response):
    env.client.configure("first-secret")
    env.get.return_value = response
    assert await env.client.fetch_player_status("1") is None
    stat, = env.client.stats()
    assert stat["last_error"] == "rate_limited" and 1 <= stat["cooldown_seconds"] <= 3
    assert env.get.await_count == 1 and not env.sleep.await_count


@pytest.mark.asyncio
async def test_transient_errors_redaction_and_streak_cooldown(env):
    client = env.client
    client.configure("first-secret")
    env.get.side_effect = [
        httpx.ConnectError("private-url?key=first-secret"),
        httpx.Response(200, json={"response": "private-body first-secret"}),
        httpx.Response(500),
    ]
    assert await client.fetch_player_status("1", retry=10) is None
    stat, = client.stats()
    assert stat["requests"] == stat["failures"] == stat["consecutive_failures"] == 3
    assert stat["health"] == "cooling" and stat["last_error"] == "http"
    assert env.get.await_count == 3 and env.sleep.await_count == 2
    output = json.dumps(client.stats()) + repr(env.log.mock_calls)
    for raw in ("first-secret", "private-body", "private-url", "example.invalid"):
        assert raw not in output
    stat["requests"] = 0
    assert client.stats()[0]["requests"] == 3


@pytest.mark.asyncio
async def test_valid_empty_list_does_not_mark_key_failed(env):
    env.get.return_value = ok()
    assert await env.client.fetch_player_status("1") is None
    assert await env.client.fetch_player_statuses_batch(["2"]) == {}
    assert [s["successes"] for s in env.client.stats()] == [1, 1]
    assert not env.sleep.await_count


@pytest.mark.asyncio
async def test_late_success_does_not_release_cooldown_and_probe_is_exclusive(env):
    client = env.client
    client.configure("first-secret")

    async def overlapping(_url):
        env.get.return_value = limited(5)
        env.get.side_effect = None
        assert await client.fetch_player_status("2", retry=1) is None
        return ok("1")

    env.get.side_effect = overlapping
    assert await client.fetch_player_status("1")
    assert client.stats()[0]["cooldown_seconds"] == 5
    env.now += 5

    async def probe(_url):
        assert client.stats()[0]["in_flight"] == 1
        assert await client.fetch_player_status("4") is None
        raise asyncio.CancelledError()

    env.get.side_effect = probe
    with pytest.raises(asyncio.CancelledError):
        await client.fetch_player_status("3")
    stat, = client.stats()
    assert stat["cancelled"] == 1 and stat["in_flight"] == 0
    env.get.side_effect = None
    env.get.return_value = ok("5")
    assert await client.fetch_player_status("5")
    assert client.stats()[0]["health"] == "healthy"
    assert env.get.await_count == 4


@pytest.mark.asyncio
async def test_summary_and_owned_games_follow_shared_rotation_and_cooldown(env):
    env.get.side_effect = [ok("1"), limited(60), ok("2")]
    assert (await env.client.fetch_player_summary("1"))["steamid"] == "1"
    with pytest.raises(steam.OwnedGamesRateLimited):
        await env.client.fetch_owned_games("1")
    assert env.get.await_args.kwargs["params"]["key"] == "second-secret"
    assert env.client.stats()[1]["health"] == "cooling"
    assert (await env.client.fetch_player_summary("2"))["steamid"] == "2"
    assert env.client.stats()[0]["successes"] == 2
