"""播报策略纯函数与现有接收群路由的离线契约。"""

from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace

import pytest

from src.domain.monitoring.notification_policy import resolve_notification_policy
from src.shared.utils.notify_session import extract_group_session_id
from tests.unit.test_notification_routing import load_get_notify_sessions


def resolve(kind="start", *, gid="111", sid="42", config=None, overrides=None, **kwargs):
    return resolve_notification_policy(
        config, recipient_group_id=gid, kind=kind, sid=sid, overrides=overrides, **kwargs,
    )


@pytest.mark.parametrize("kind,key,default", [
    ("start", "enable_game_start_notify", True),
    ("end", "enable_game_end_notify", True),
    ("network", "enable_network_fluctuation_notify", True),
    ("online", "enable_user_online_notify", False),
    ("offline", "enable_user_offline_notify", False),
    ("owned", "enable_owned_games_notify", False),
    ("owned_batch", "enable_owned_games_notify", False),
])
def test_legacy_global_defaults_and_switches(kind, key, default):
    assert resolve(kind).allows() is default
    policy = resolve(kind, config={key: not default, "notify_quiet_hours": "invalid"})
    assert policy.allows() is not default
    assert policy.enabled_source == policy.quiet_source == "global"


@pytest.mark.parametrize("day,hour,minute,allowed", [
    (1, 22, 59, True), (1, 23, 0, False), (2, 0, 0, False),
    (2, 7, 59, False), (2, 8, 0, True),
])
def test_inherited_cross_midnight_boundaries(day, hour, minute, allowed):
    policy = resolve("online", config={"notify_quiet_hours": "23，8"}, overrides={
        "111": {"types": {"online": True}, "players": {"42": {"types": {"end": False}}}},
    })
    assert (policy.enabled_source, policy.quiet_source) == ("group", "global")
    assert policy.allows(datetime(2026, 1, day, hour, minute)) is allowed


def test_independent_fields_false_and_explicit_quiet_off():
    config = {"enable_game_start_notify": False, "notify_quiet_hours": "0,6"}
    overrides = {"111": {
        "notify_quiet_hours": "9,17",
        "types": {"start": True, "end": False},
        "players": {
            "42": {"types": {"start": False, "end": True}},
            "43": {"notify_quiet_hours": "8,8"},
        },
    }}
    original = deepcopy((config, overrides))
    args = dict(config=config, overrides=overrides, gid=111)
    start = resolve(sid=42, **args)
    assert not start.allows(datetime(2026, 1, 1, 18))
    assert (start.enabled_source, start.quiet_source) == ("player", "group")
    end = resolve("end", **args)
    assert end.enabled and end.quiet_hours == (9, 17)
    assert not end.allows(datetime(2026, 1, 1, 9))
    assert end.allows(datetime(2026, 1, 1, 17))
    other = resolve(sid=43, **args)
    assert other.quiet_hours is None and other.quiet_source == "player"
    assert other.allows(datetime(2026, 1, 1, 9))
    assert not resolve("end", sid=43, **args).enabled
    assert (config, overrides) == original


@pytest.mark.parametrize("invalid", [None, [], "off", {"types": "bad"}, {
    "types": {"start": "false"}, "notify_quiet_hours": "24,24",
}])
def test_invalid_player_fields_inherit_instead_of_unmuting(invalid):
    policy = resolve(overrides={"111": {
        "types": {"start": False}, "notify_quiet_hours": [22, 7], "players": {"42": invalid},
    }})
    assert not policy.enabled and policy.quiet_hours == (22, 7)
    assert policy.enabled_source == policy.quiet_source == "group"


def test_existing_route_uses_each_recipient_not_the_primary():
    route = load_get_notify_sessions()
    plugin = SimpleNamespace(
        notify_sessions={"111": "bot:GroupMessage:0_111", "222": "bot:GroupMessage:9_222",
                         "team_openid": "bot:GroupMessage:team_openid", "333": "bot:GroupMessage:0_333"},
        group_monitor_enabled={"333": False},
        group_steam_ids={"111": ["42"]},
        push_groups={"42": ["222", "team_openid", "333", "222"]},
    )
    config = {"notify_quiet_hours": "23,8"}
    overrides = {
        "111": {"types": {"start": False}},
        "222": {"players": {"42": {"notify_quiet_hours": "0,0"}}},
        "333": {"types": {"start": True}},
    }
    targets = [extract_group_session_id(s) for s in route(plugin, "111", "42")]
    assert targets == ["111", "222", "team_openid"]
    policies = [resolve(gid=gid, config=config, overrides=overrides) for gid in targets]
    assert [p.allows(datetime(2026, 1, 1, 1)) for p in policies] == [False, True, False]
    assert [p.allows(datetime(2026, 1, 1, 8)) for p in policies] == [False, True, True]


def test_legacy_achievement_switch_is_group_scoped_not_poll_control():
    args = dict(group_achievement_enabled={"111": False},
                config={"enable_achievement_poll": False},
                overrides={"111": {"players": {"42": {"types": {"achievement": True}}}}})
    assert resolve("achievement", **args).enabled_source == "player"
    assert resolve("achievement", **args).enabled
    assert not resolve("achievement", sid="43", **args).enabled
    assert resolve("achievement", gid="222", **args).enabled


def test_owned_styles_share_one_switch_and_rank_is_group_only():
    overrides = {"111": {"types": {"owned": True}, "notify_quiet_hours": "23,8",
                         "players": {"42": {"notify_quiet_hours": "0,0", "types": {"rank": False}}}}}
    assert resolve("owned", overrides=overrides) == resolve("owned_batch", overrides=overrides)
    assert resolve("owned_batch", overrides=overrides).enabled
    rank = resolve("rank", overrides=overrides)
    assert rank.enabled and rank.quiet_hours == (23, 8)
    assert not resolve("rank", overrides={"111": {"types": {"rank": False}}}).enabled


def test_unknown_type_is_not_implicitly_enabled():
    with pytest.raises(ValueError, match="未知播报类型"):
        resolve("unknown")
