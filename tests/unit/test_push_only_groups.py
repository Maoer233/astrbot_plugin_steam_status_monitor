"""A push route alone must make a group visible without creating a poll target."""

import json
from datetime import datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from src.application.services.player_status_view import PlayerStatusViewService
from src.application.services.ranking import RankingService
from src.domain.monitoring import MonitorStateStore
from src.presentation.commands import monitor
from src.presentation.web.admin_api import WebAdminAPI, json_response
from src.presentation.web.group_names import group_directory
from src.presentation.web.statistics import (
    build_dashboard_stats,
    build_groups,
    build_heatmap_data,
    build_player_search_index,
)


PRIMARY, TARGET = "123", "456"
SID, OTHER = "76561198000000001", "76561198000000002"
TODAY = "2026-01-15"


@pytest.fixture
def api():
    state = MonitorStateStore(
        group_steam_ids={PRIMARY: [SID, OTHER]},
        group_last_states={PRIMARY: {
            SID: {"name": "玩家", "gameid": "10", "gameextrainfo": "测试游戏", "personastate": 1},
            OTHER: {"personastate": 0},
        }},
    )
    platform = NS(
        meta=lambda: NS(id="bot"),
        get_group_list=AsyncMock(return_value=[
            {"group_id": PRIMARY, "group_name": "主群"},
            {"group_id": TARGET, "group_name": "分发群"},
        ]),
    )
    plugin = NS(
        monitor_state=state,
        group_steam_ids=state.group_steam_ids,
        group_last_states=state.group_last_states,
        running_groups={PRIMARY},
        notify_sessions={PRIMARY: "bot:GroupMessage:0_123"},
        push_groups={},
        _save_notify_session=Mock(return_value=True),
        _save_push_groups=Mock(return_value=True),
        context=NS(get_platform_inst={"bot": platform}.get,
                   platform_manager=NS(platform_insts=[platform])),
        play_records={TODAY: {
            SID: {"10": {"minutes": 15}},
            OTHER: {"20": {"minutes": 30}},
        }},
    )
    web = WebAdminAPI(plugin)
    yield web
    assert plugin.group_steam_ids == {PRIMARY: [SID, OTHER]}
    assert plugin.running_groups == {PRIMARY}


def add_route(api):
    result = api.admin.add_push_route(TARGET, SID, notify_session="bot:GroupMessage:0_456")
    assert result.changed and api.plugin.push_groups == {SID: [TARGET]}


def test_push_only_membership_preserves_primary_and_excludes_unshared_player(api):
    add_route(api)
    view = PlayerStatusViewService(api.plugin)
    assert view.steam_ids_for_group(TARGET) == ([], [SID], [SID])
    assert api.admin.primary_group_of(SID) == view.primary_group_of(SID, TARGET) == PRIMARY
    assert api.admin.list_group_players(TARGET) == [
        {"sid": SID, "state": api.plugin.group_last_states[PRIMARY][SID]}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("directory", [True, False], ids=["directory", "lookup"])
async def test_push_only_name_from_bound_platform(api, directory):
    add_route(api)
    if not directory:
        platform = api.plugin.context.get_platform_inst("bot")
        platform.get_group_list = None
        names = {PRIMARY: "主群", TARGET: "分发群"}
        platform.get_group_info = lambda gid: {"group_name": names[gid]}
    result = await group_directory(api.plugin)
    assert result["group_names"] == {PRIMARY: "主群", TARGET: "分发群"}


@pytest.mark.asyncio
async def test_push_only_name_after_warming_directory_cache(api):
    # Exercise the real cache key, but run the factory inline without background callbacks.
    cache = {}

    async def get_or_create(key, ttl, factory):
        if key not in cache:
            cache[key] = await factory()
        return cache[key]

    api._response_cache.get_or_create = get_or_create
    request = NS(query={})
    before = await api._api_groups_names(request)
    assert json.loads(before.body)["group_names"] == {PRIMARY: "主群"}
    add_route(api)
    after = await api._api_groups_names(request)
    assert json.loads(after.body)["group_names"] == {PRIMARY: "主群", TARGET: "分发群"}


@pytest.mark.parametrize("playing", [True, False], ids=["in_game", "online"])
def test_push_only_group_list_uses_live_primary_state(api, playing):
    add_route(api)
    if not playing:
        api.plugin.group_last_states[PRIMARY][SID] = {"personastate": 1}
    groups = build_groups(api.plugin)
    (player,) = groups[TARGET]
    assert player["sid"] == SID and player["is_push_group"]
    assert (player["gameid"], player["game"], player["personastate"]) == (
        ("10", "测试游戏", 1) if playing else ("", "", 1)
    )


@pytest.mark.asyncio
async def test_push_only_rank_candidate_does_not_auto_subscribe(api):
    add_route(api)
    settings = json.loads((await api._api_push_settings(NS())).body)
    assert settings["rank_push_groups"] == []
    assert sorted(settings["all_groups"]) == [PRIMARY, TARGET]


def test_push_only_dashboard_counts_groups_but_not_players_twice(api):
    add_route(api)
    stats = build_dashboard_stats(api.plugin, TODAY, None)
    assert (stats["total_players"], stats["online_players"]) == (2, 1)
    assert stats["total_groups"] == 2


def test_push_only_heatmap_options_match_filtered_members(api):
    add_route(api)
    data = build_heatmap_data(api.plugin, 7, datetime(2026, 1, 15, 12), TARGET)
    assert [(p["sid"], p["total_minutes"]) for p in data["players"]] == [(SID, 15)]
    assert {g["id"]: g["player_count"] for g in data["groups"]} == {PRIMARY: 2, TARGET: 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["_api_heatmap_data", "_api_heatmap_activity"])
async def test_heatmap_accepts_push_only_but_rejects_unknown_group(api, endpoint):
    add_route(api)

    async def inline_response(key, ttl, builder):
        return json_response(builder())

    api._cached_response = inline_response
    handler = getattr(api, endpoint)
    unknown = await handler(NS(query={"group_id": "999"}))
    assert unknown.status_code == 404
    response = await handler(NS(query={"group_id": TARGET}))
    assert response.status_code == 200
    assert json.loads(response.body)["selected_group"] == TARGET


@pytest.mark.asyncio
async def test_push_only_list_reuses_primary_sample_and_session(api):
    add_route(api)
    plugin = api.plugin
    plugin.fetch_player_statuses_batch = AsyncMock(side_effect=AssertionError("duplicate query"))
    plugin.get_chinese_game_name = AsyncMock(return_value="测试游戏")
    plugin.session_service = NS(started_at=Mock(return_value=100))
    plugin._resolve_bind_name = lambda sid, name: name
    view = PlayerStatusViewService(plugin)
    (row,) = await view.build_group_rows(TARGET, now=160)
    assert (row["status"], row["play_str"]) == ("playing", "1.0分钟")
    plugin.session_service.started_at.assert_called_once_with(PRIMARY, SID, "10")
    plugin.fetch_player_statuses_batch.assert_not_awaited()
    assert TARGET not in plugin.group_last_states
    assert not plugin.monitor_state.next_poll_time


@pytest.mark.asyncio
async def test_stale_target_state_never_overrides_primary(api):
    add_route(api)
    states = api.plugin.group_last_states
    # Simulate an old snapshot left behind when the primary changed.
    primary = states.pop(PRIMARY)
    states[TARGET] = {SID: {"name": "旧名字", "personastate": 0}}
    states[PRIMARY] = primary
    detail = await api._api_group_players(NS(match_info={"group_id": TARGET}))
    (player,) = json.loads(detail.body)["players"]
    assert (player["name"], player["game"], player["personastate"]) == ("玩家", "测试游戏", 1)
    info = await api._api_player_info(NS(match_info={"steamid": SID}))
    assert json.loads(info.body)["current_game"] == "测试游戏"
    assert build_dashboard_stats(api.plugin, TODAY, None)["online_players"] == 1
    assert build_groups(api.plugin)[TARGET][0]["name"] == "玩家"


def test_mixed_and_duplicate_routes_count_each_member_once(api):
    add_route(api)
    plugin = api.plugin
    plugin.push_groups[SID].extend([PRIMARY, TARGET])
    plugin.push_groups[OTHER] = [TARGET]
    assert RankingService(plugin).target_sids(TARGET) == {SID, OTHER}
    rows = build_player_search_index(plugin)
    assert len(rows) == 4
    assert all(row["is_push_group"] == (row["group_id"] == TARGET) for row in rows)
    data = build_heatmap_data(plugin, 7, datetime(2026, 1, 15, 12), TARGET)
    assert data["heatmap_data"][TODAY] == 45
    assert data["groups"] == [{"id": PRIMARY, "player_count": 2}, {"id": TARGET, "player_count": 2}]


@pytest.mark.asyncio
async def test_command_route_changes_invalidate_web_views_after_save(api):
    plugin = api.plugin
    plugin.monitor_admin = api.admin
    plugin.web_api = api
    plugin.resolve_steam_input = AsyncMock(return_value=SID)
    plugin._record_platform_id = Mock()
    event = NS(get_group_id=lambda: TARGET, unified_msg_origin="bot:GroupMessage:0_456",
               plain_result=lambda message: message)
    api._response_cache.invalidate = Mock()
    for command, visible in [(monitor.push_group, True), (monitor.delpush_group, False)]:
        assert [msg async for msg in command(plugin, event, SID)]
        assert (TARGET in build_groups(plugin)) is visible
        api._response_cache.invalidate.assert_called_once()
        assert {"groups", "group_names", "dashboard", "heatmap"} <= set(
            api._response_cache.invalidate.call_args.args
        )
        api._response_cache.invalidate.reset_mock()
