"""只读健康检查的原始关系、晋升约束、按账号采集的群目录及管理 API。"""

import json
from copy import deepcopy
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from astrbot.api.web import PluginRequest, bind_request_context
from starlette.requests import Request

from src.application.services.monitor_admin import MonitorAdminService
from src.application.services.monitor_groups import MonitorGroups
from src.application.services.monitor_health import build_monitor_health
from src.domain.monitoring import MonitorStateStore
from src.presentation.web.admin_api import PLUGIN_NAME, WebAdminAPI
from src.presentation.web.group_names import promotion_membership


SID = "76561198000000001"
OTHER = "76561198000000002"
THIRD = "76561198000000003"


def monitor():
    state = MonitorStateStore(
        group_steam_ids={"111": [SID], "222": []},
        next_poll_time={"111": {SID: 123.0}},
    )
    return NS(
        monitor_state=state,
        group_steam_ids=state.group_steam_ids,
        push_groups={SID: ["222"]},
        notify_sessions={"111": "bot:GroupMessage:0_111", "222": "bot:GroupMessage:42_222"},
        group_monitor_enabled={},
        max_group_size=2,
    )


def plan(plugin, membership=None):
    # 指定接任群，取得具体拒绝原因；不调用删除、迁移或持久化入口。
    return MonitorAdminService(plugin).plan_successors(
        {SID: "222"}, {SID: {"111"}}, {}, plugin.notify_sessions, membership=membership,
    )


def test_member_index_hides_duplicates_but_preserves_raw_relationships():
    p = monitor()
    p.group_steam_ids["111"].append(SID)
    p.group_steam_ids["333"] = [SID]
    p.push_groups[SID].extend(["111", "222"])
    before = deepcopy(p)

    view = MonitorGroups(p)
    assert view.primary == {SID: "111"}
    assert view.steam_ids_for_group("111") == ([SID], [], [SID])
    assert view.steam_ids_for_group("222") == ([], [SID], [SID])
    assert view.steam_ids_for_group("333") == ([SID], [], [SID])
    result = build_monitor_health(p, {"bot": {"111", "222"}})
    assert result["group_count"] == 3
    assert result["player_count"] == 1
    assert result["issues"] == [
        {"code": "duplicate_primary", "group_id": "111", "steamid": SID},
        {"code": "multiple_primaries", "group_id": "111", "steamid": SID},
        {"code": "multiple_primaries", "group_id": "333", "steamid": SID},
        {"code": "duplicate_push", "group_id": "222", "steamid": SID},
        {"code": "primary_as_push", "group_id": "111", "steamid": SID},
        {"code": "capacity_full", "group_id": "111", "size": 2, "limit": 2},
        {"code": "invalid_session", "group_id": "333"},
    ]
    assert p == before


def test_orphan_is_a_visible_route_without_an_owner_not_an_empty_primary_group():
    p = monitor()
    p.push_groups[OTHER] = ["222"]
    before = deepcopy(p)

    view = MonitorGroups(p)
    assert view.steam_ids_for_group("222") == ([], [SID, OTHER], [SID, OTHER])
    assert view.primary == {SID: "111"}
    with pytest.raises(ValueError, match="没有主监控群"):
        MonitorAdminService(p).plan_successors(
            {OTHER: "222"}, {OTHER: {"222"}}, {}, p.notify_sessions,
        )
    assert build_monitor_health(p, {"bot": {"111", "222"}}) == {
        "group_count": 2, "player_count": 2,
        "issues": [{"code": "orphan_push", "group_id": "222", "steamid": OTHER}],
    }
    assert p == before


@pytest.mark.parametrize("session", [
    None, "", 222, " :GroupMessage:0_222", "bot:FriendMessage:222",
    "bot:GroupMessage:0_", "bot:GroupMessage:0_111",
])
def test_invalid_or_misdirected_session_is_not_repaired_by_planning(session):
    p = monitor()
    if session is None:
        del p.notify_sessions["222"]
    else:
        p.notify_sessions["222"] = session
    before = deepcopy(p)

    with pytest.raises(ValueError, match="有效推送会话"):
        plan(p, {"bot": {"222"}})
    assert build_monitor_health(p, {"bot": {"111"}})["issues"] == [
        {"code": "invalid_session", "group_id": "222"},
    ]
    assert p == before


def test_disabled_target_is_not_eligible_even_if_running_and_joined():
    p = monitor()
    p.running_groups = {"222"}
    p.group_monitor_enabled["222"] = False
    before = deepcopy(p)

    with pytest.raises(ValueError, match="关闭监控"):
        plan(p, {"bot": {"222"}})
    assert build_monitor_health(p, {"bot": {"111", "222"}})["issues"] == [
        {"code": "disabled", "group_id": "222"},
    ]
    assert p == before


@pytest.mark.parametrize("direct", [[OTHER], [OTHER, THIRD]])
def test_only_primary_slots_count_towards_capacity(direct):
    p = monitor()
    p.group_steam_ids["222"] = direct
    before = deepcopy(p)

    # SID 已经分发至 222；可见人数达到上限不等于主群已满。
    assert len(MonitorGroups(p).members["222"]) == len(direct) + 1
    issues = build_monitor_health(p, {"bot": {"111", "222"}})["issues"]
    if len(direct) == 1:
        assert plan(p) == {SID: "222"}
        assert issues == []
    else:
        with pytest.raises(ValueError, match="超过监控上限"):
            plan(p)
        assert issues == [{"code": "capacity_full", "group_id": "222", "size": 2, "limit": 2}]
    assert p == before


@pytest.mark.asyncio
@pytest.mark.parametrize(("reply", "joined"), [
    ([], set()),
    ([{"group_id": "111"}], {"111"}),
    ({"retcode": 0, "data": [{"group_id": 222}]}, {"222"}),
    ({"status": "failed", "data": []}, None),
    ({"retcode": 1, "data": []}, None),
    ([{"group_id": "111"}, {"group_id": None}], None),
    (OSError("offline"), None),
], ids=["empty", "left", "joined", "failed", "error-code", "partial", "offline"])
async def test_only_complete_bound_directory_can_confirm_departure(reply, joined):
    p = monitor()
    before = deepcopy(p)
    lookup = AsyncMock(side_effect=[reply])
    other = AsyncMock(return_value=[{"group_id": "222"}])
    platforms = [
        NS(meta=lambda: NS(id="bot"), get_group_list=lookup),
        NS(meta=lambda: NS(id="other"), get_group_list=other),
    ]
    p.context = NS(platform_manager=NS(platform_insts=platforms))

    membership = await promotion_membership(p)
    assert membership == ({"other": {"222"}} if joined is None
                          else {"bot": joined, "other": {"222"}})
    if joined is not None and "222" not in joined:
        with pytest.raises(ValueError, match="已不在群"):
            plan(p, membership)
    else:
        assert plan(p, membership) == {SID: "222"}
    original = deepcopy(membership)
    report = build_monitor_health(p, membership)
    assert membership == original
    expected = [] if joined and "222" in joined else [
        "directory_unknown" if joined is None else "left_group"
    ]
    assert [i["code"] for i in report["issues"] if i["group_id"] == "222"] == expected
    lookup.assert_awaited_once_with()
    other.assert_awaited_once_with()
    assert vars(p) == {**vars(before), "context": p.context}


def test_over_capacity_and_disabled_are_reported_even_for_a_departed_group():
    p = monitor()
    p.group_steam_ids["111"].extend([OTHER, THIRD])
    p.group_monitor_enabled["111"] = False
    before = deepcopy(p)
    assert build_monitor_health(p, {"bot": {"222"}})["issues"] == [
        {"code": "disabled", "group_id": "111"},
        {"code": "capacity_exceeded", "group_id": "111", "size": 3, "limit": 2},
        {"code": "left_group", "group_id": "111"},
    ]
    assert p == before


def test_push_only_openid_and_repeated_checks_use_current_directory_and_switch():
    p = monitor()
    gid = "abc_def-GHI0123"
    p.push_groups[SID].append(gid)
    p.notify_sessions[gid] = f"official:GroupMessage:{gid}"
    p.group_monitor_enabled[gid] = False
    membership = {"bot": {"111", "222", gid}}
    assert build_monitor_health(p, membership)["issues"] == [
        {"code": "disabled", "group_id": gid},
        {"code": "directory_unknown", "group_id": gid},
    ]
    membership["official"] = {gid}
    p.group_monitor_enabled[gid] = True
    assert build_monitor_health(p, membership) == {
        "group_count": 3, "player_count": 1, "issues": [],
    }


@pytest.mark.asyncio
async def test_bad_session_does_not_hide_departure_of_other_group_on_same_account():
    p = monitor()
    p.notify_sessions["111"] = 111
    lookup = AsyncMock(return_value=[{"group_id": 111}])
    platform = NS(meta=lambda: NS(id="bot"), get_group_list=lookup)
    p.context = NS(platform_manager=NS(platform_insts=[platform]))
    membership = await promotion_membership(p)
    assert build_monitor_health(p, membership)["issues"] == [
        {"code": "invalid_session", "group_id": "111"},
        {"code": "left_group", "group_id": "222"},
    ]
    lookup.assert_awaited_once_with()


def test_health_report_excludes_credentials_sessions_state_and_malformed_values():
    p = monitor()
    p.config = {"steam_api_key": "private-key"}
    p._bind_data = {SID: {"nickname": "private-binding"}}
    p.monitor_state.group_last_states["111"] = {SID: {"name": "private-player"}}
    p.notify_sessions = {"111": "private-platform:GroupMessage:42_111", "222": "private-session"}
    p.push_groups[SID].append("bad:private-group")
    p.group_steam_ids["111"].append("private-id")
    p.group_steam_ids["333"] = "private-list"
    p.max_group_size = "private-limit"
    before = deepcopy(p)
    report = build_monitor_health(p, {"private-platform": {"444"}})
    assert {item["code"] for item in report["issues"]} == {
        "invalid_player", "invalid_group", "invalid_relationships", "invalid_capacity",
        "left_group", "invalid_session",
    }
    encoded = json.dumps(report)
    assert all(value not in encoded for value in ("private", "GroupMessage", "42_111", "444"))
    assert p == before


@pytest.fixture
def health_api():
    p = monitor()
    lookup = AsyncMock()
    platform = NS(meta=lambda: NS(id="bot"), get_group_list=lookup)
    p.context = NS(platform_manager=NS(platform_insts=[platform]), register_web_api=Mock())
    WebAdminAPI(p).register_routes(p.context)
    path = f"/{PLUGIN_NAME}/groups/health"
    route, = [call.args for call in p.context.register_web_api.call_args_list if call.args[0] == path]
    assert route[2] == ["GET"]
    return p, lookup, route[1]


async def read_health(handler, username):
    # Simulate Dashboard dispatch through the registered wrapper, not __wrapped__.
    req = Request({
        "type": "http", "method": "GET", "path": f"/{PLUGIN_NAME}/groups/health",
        "query_string": b"username=admin&refresh=1", "headers": [(b"x-user", b"admin")],
    })
    with bind_request_context(PluginRequest(req, plugin_name=PLUGIN_NAME, username=username)):
        response = await handler()
    assert response.headers["cache-control"] == "no-store"
    return response


@pytest.mark.asyncio
@pytest.mark.parametrize("username", [None, "", "   "])
async def test_health_requires_dashboard_identity_before_directory_lookup(health_api, username):
    _, lookup, handler = health_api
    response = await read_health(handler, username)
    assert response.status_code == 401
    assert b"issues" not in response.body
    lookup.assert_not_called()


@pytest.mark.asyncio
async def test_health_without_request_context_fails_closed(health_api):
    _, lookup, handler = health_api
    assert (await handler()).status_code == 401
    lookup.assert_not_called()


@pytest.mark.asyncio
async def test_health_api_refreshes_after_directory_failure_and_rereads_local_state(health_api):
    p, lookup, handler = health_api
    p.config = {"steam_api_key": "private-api-key"}
    p._bind_data = {SID: {"nickname": "private-binding"}}
    p.monitor_state.group_last_states["111"] = {SID: {"name": "private-player"}}
    primary = {"group_id": "111", "group_name": "private-group"}
    lookup.side_effect = [
        OSError("private-directory-error"),
        [primary, {"group_id": "999"}],
        [primary, {"group_id": "222"}],
    ]
    expected = [
        [{"code": "directory_unknown", "group_id": gid} for gid in ("111", "222")],
        [{"code": "left_group", "group_id": "222"}],
        [{"code": "disabled", "group_id": "111"}],
    ]
    for number, issues in enumerate(expected, start=1):
        if number == 3:
            p.group_monitor_enabled["111"] = False
        before = deepcopy({key: value for key, value in vars(p).items() if key != "context"})
        response = await read_health(handler, "private-user")
        assert response.status_code == 200
        assert json.loads(response.body) == {"group_count": 2, "player_count": 1, "issues": issues}
        assert b"private" not in response.body and b"GroupMessage" not in response.body
        assert lookup.await_count == number
        assert vars(p) == {**before, "context": p.context}


@pytest.mark.asyncio
async def test_health_api_does_not_echo_unexpected_errors(health_api, monkeypatch, caplog):
    _, lookup, handler = health_api
    lookup.return_value = []
    failure = Mock(side_effect=ValueError("private-diagnostic-error"))
    monkeypatch.setattr("src.presentation.web.admin_api.build_monitor_health", failure)
    response = await read_health(handler, "private-user")
    assert response.status_code == 500
    assert b"private" not in response.body
    assert "private-diagnostic-error" not in caplog.text
    failure.assert_called_once()
    lookup.assert_awaited_once_with()
