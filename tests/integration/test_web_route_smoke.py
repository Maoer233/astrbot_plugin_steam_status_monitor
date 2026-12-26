"""Exercise the registered GET handlers with synthetic data and no live SDK I/O."""
import asyncio
import base64
import datetime
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from PIL import Image
import pytest

from src.domain.monitoring.state import MonitorStateStore
from src.infrastructure.clients import steam as steam_client
from src.presentation.renderers import game_start
from src.presentation.web import admin_api


SID = "90000000000000001"
GID = "90000001"
APPID = "730"  # The connectivity diagnostics use this AppID themselves.
GAME = "合成游戏"
PLAYER = "合成玩家"
AVATAR_URL = "https://avatars.invalid/player.png"


class RecordingContext:
    def __init__(self):
        self.routes = {}

    def register_web_api(self, path, handler, methods, description):
        for method in methods:
            key = (method, path)
            assert key not in self.routes, f"重复路由：{key}"
            self.routes[key] = handler


class FixedTime(datetime.datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 7, 12, tzinfo=tz)


def _make_plugin(tmp_path):
    covers = tmp_path / "covers"
    covers.mkdir()
    cover = covers / f"{APPID}.jpg"
    with Image.new("RGB", (120, 56), (68, 150, 117)) as image:
        image.save(cover)
    avatars = tmp_path / "avatars"
    avatars.mkdir()
    with Image.new("RGB", (48, 48), (118, 125, 208)) as image:
        image.save(avatars / f"{SID}.jpg")

    day = "2026-12-07"
    session_start = FixedTime(2026, 12, 7, 9, 10).timestamp()
    state = MonitorStateStore(
        group_steam_ids={GID: [SID]},
        group_last_states={GID: {SID: {
            "name": "Synthetic Steam Name", "personastate": 1, "gameid": APPID,
            "gameextrainfo": GAME, "avatarfull": AVATAR_URL,
        }}},
    )
    return SimpleNamespace(
        data_dir=str(tmp_path),
        config={},
        # PR74 新增路由（/groups/backups、/monitor/health、/poll/* 等）读取的插件属性。
        max_group_size=20,
        notification_overrides={},
        group_monitor_enabled={GID: True},
        group_achievement_enabled={GID: True},
        group_aliases={},
        playing_sessions={},
        running_groups={GID},
        next_poll_time={GID: {SID: 0}},
        _player_poll={},
        _storage_versions={},
        # 只读诊断入口：合成插件没有真实轮询循环，返回最小合法负载。
        poll_diagnostics=lambda: {},
        manual_poll_wait=lambda: 0,
        proxy=None,
        API_KEY="fixture-steam-key",
        SGDB_API_KEY="fixture-sgdb-key",
        STEAM_API_BASE="https://steam-api.invalid",
        STEAM_STORE_BASE="https://steam-store.invalid",
        SGDB_API_BASE="https://sgdb.invalid",
        monitor_state=state,
        group_steam_ids=state.group_steam_ids,
        group_last_states=state.group_last_states,
        push_groups={},
        _bind_data={"91000001": {"sid": SID, "nickname": PLAYER}},
        session_records={SID: [{
            "date": day, "start_time": session_start, "end_time": session_start + 35 * 60,
            "duration_min": 35, "gameid": APPID, "game_name": GAME,
        }]},
        play_records={day: {SID: {APPID: {"minutes": 35, "name": GAME}}}},
        notify_sessions={GID: f"fixture:GroupMessage:{GID}"},
        context=SimpleNamespace(get_platform_inst=lambda _: SimpleNamespace(
            get_group_info=AsyncMock(return_value={"group_name": "合成群"}),
        )),
        get_game_cover_url=AsyncMock(return_value=str(cover)),
    )


def _mock_http(monkeypatch):
    real_client = httpx.AsyncClient
    expected = {
        ("steam-api.invalid", "/ISteamUser/GetPlayerSummaries/v2/"),
        ("steam-store.invalid", "/api/appdetails"),
        ("sgdb.invalid", "/api/v2/games/steam/385800"),
    }
    seen = []

    def get(request):
        key = (request.url.host, request.url.path)
        seen.append(key)
        assert request.method == "GET" and key in expected, f"unexpected mock request: {key}"
        if request.url.path == "/ISteamUser/GetPlayerSummaries/v2/":
            # PR74 的 Key 探测通过 _status_response 解析，必须是合法的 playerstats 结构。
            return httpx.Response(200, json={"response": {"players": []}})
        return httpx.Response(200, json={})

    def offline_client(*_args, **_kwargs):
        return real_client(transport=httpx.MockTransport(get), trust_env=False)

    monkeypatch.setattr(httpx, "AsyncClient", offline_client)
    return expected, seen


def _assert_png(data_url):
    header, encoded = data_url.split(",", 1)
    assert header == "data:image/png;base64"
    with Image.open(io.BytesIO(base64.b64decode(encoded, validate=True))) as img:
        img.load()
        assert img.format == "PNG"
        assert img.width == 680 and img.height > 200


@pytest.mark.asyncio
async def test_all_get_routes_are_reachable(tmp_path, monkeypatch, steam_render_font):
    monkeypatch.setattr(datetime, "datetime", FixedTime)
    monkeypatch.setattr(admin_api, "datetime", FixedTime)
    monkeypatch.setattr(admin_api, "list_commands", AsyncMock(return_value=[]))
    monkeypatch.setattr(game_start, "get_sgdb_vertical_cover", AsyncMock(
        return_value="https://sgdb.invalid/fixture-cover.jpg",
    ))
    expected_http, seen_http = _mock_http(monkeypatch)
    plugin = _make_plugin(tmp_path)
    # PR74 的 /test/steam 走多 Key 探测（probe_status_key → _fetch_status_players）。
    plugin._fetch_status_players = steam_client.SteamClientMixin._fetch_status_players.__get__(
        plugin, type(plugin),
    )
    context = RecordingContext()
    admin_api.WebAdminAPI(plugin).register_routes(context)
    prefix = f"/{admin_api.PLUGIN_NAME}"
    queries = {
        "/dashboard/rank-image": {"days": "30"},
        "/gantt/data": {"days": "30"},
        "/heatmap/data": {"period": "30", "group_id": GID},
        "/heatmap/player/<steamid>": {"period": "90"},
        "/players/search": {"q": PLAYER},
        # PR74 新增的按群/按玩家只读诊断路由需要显式目标。
        "/groups/notifications": {"group_id": GID},
        "/poll/player": {"steamid": SID},
    }
    match_info = {"steamid": SID, "group_id": GID, "gameid": APPID}
    results = {}
    for (method, route), handler in sorted(context.routes.items()):
        if method != "GET":
            continue
        path = route.removeprefix(prefix)
        # Call the registered safe_api wrapper too; only its SDK request context
        # is stubbed. No dashboard server, bot config or production data is used.
        # PR74 的敏感 GET 路由（如 /groups/backups）要求 Dashboard 已登录身份：
        # _PluginPageRequest 读取 request.username 判定 _logged_in。
        request = SimpleNamespace(
            query=queries.get(path, {}), path_params=match_info, username="smoke-admin",
        )
        with monkeypatch.context() as request_context:
            request_context.setattr(admin_api, "request", request)
            response = await asyncio.wait_for(handler(), timeout=30)
        assert response.status_code == 200, (route, response.status_code, response.body)
        payload = json.loads(response.body)
        assert isinstance(payload, dict), route
        results[path] = payload

    # A successful HTTP status cannot hide an empty/error payload on key paths.
    stats = results["/dashboard/stats"]
    assert stats["total_groups"] == stats["today_active_players"] == stats["online_players"] == 1
    assert stats["top_players_today"] == [{"sid": SID, "name": PLAYER, "minutes": 35}]
    _assert_png(results["/dashboard/rank-image"]["data_url"])
    assert results["/gantt/data"]["players"][0]["sessions"][0]["duration_min"] == 35
    assert results["/heatmap/data"]["heatmap_data"]["2026-12-07"] == 35
    assert results["/heatmap/player/<steamid>"]["name"] == PLAYER
    activity = results["/heatmap/activity"]
    assert len(activity["buckets"]) == 144 and activity["bucket_minutes"] == 10
    assert results["/groups"]["groups"][GID][0]["sid"] == SID
    # PR74 的 /groups/names 在 group_names 之外还返回别名/启停/成员发现统计。
    names = results["/groups/names"]
    assert names["group_names"] == {GID: "合成群"}
    assert names["group_aliases"] == {}
    assert names["group_enabled"] == {GID: True}
    assert results["/groups/<group_id>/players"]["players"][0]["sid"] == SID
    assert results["/bindings"]["bindings"][0]["steamid"] == SID
    assert results["/push/settings"]["all_groups"] == [GID]
    assert results["/settings"]["image_render_style"] == "classic"
    assert "qq_official_secret" in results["/qq-official/settings"]
    assert results["/permissions"] == {"commands": []}
    assert results["/players/search"]["results"][0]["sid"] == SID
    assert results["/players/avatar/<steamid>"] == {"steamid": SID, "avatar_url": AVATAR_URL}
    assert results["/players/info/<steamid>"]["total_minutes"] == 35
    assert results["/games/cover/<gameid>"]["data_url"].startswith("data:image/jpeg;base64,")
    assert results["/test/cover"]["cover"] == "ok"
    assert results["/test/steamid/<steamid>"]["from_cache"] is True
    assert results["/test/steam"] == dict.fromkeys(
        ("steam_api", "steam_store", "cover_horizontal", "sgdb", "sgdb_cover"), "ok",
    )
    assert set(seen_http) == expected_http and len(seen_http) == len(expected_http)
