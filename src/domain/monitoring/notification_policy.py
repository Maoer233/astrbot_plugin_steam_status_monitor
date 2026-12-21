"""实际接收群的单条播报策略。只解析投递偏好，不创建订阅或改变轮询。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from ...shared.utils.notify_session import is_valid_group_id
from ...shared.utils.quiet_hours import hour_in_window, parse_hour_pair, parse_quiet_hours


# 与现有事件名、全局开关及其缺省值一致。成就轮询和榜单订阅不属于播报开关。
_GLOBAL_SWITCHES = {
    "start": ("enable_game_start_notify", True),
    "end": ("enable_game_end_notify", True),
    "network": ("enable_network_fluctuation_notify", True),
    "online": ("enable_user_online_notify", False),
    "offline": ("enable_user_offline_notify", False),
    "owned": ("enable_owned_games_notify", False),
    "achievement": (None, True),
    "rank": (None, True),
}


@dataclass(frozen=True)
class NotificationPolicy:
    enabled: bool
    quiet_hours: tuple[int, int] | None
    enabled_source: str
    quiet_source: str

    def allows(self, now: datetime | None = None) -> bool:
        if not self.enabled or self.quiet_hours is None:
            return self.enabled
        return not hour_in_window(*self.quiet_hours, (now or datetime.now()).hour)


def _mapping(value):
    return value if isinstance(value, Mapping) else {}


def is_notification_group(gid):
    return (isinstance(gid, str) and gid.isascii() and len(gid) <= 128
            and gid == gid.strip() and is_valid_group_id(gid))


def normalize_notification_overrides(raw, *, strict=True) -> dict:
    """生成独立的稀疏表。写入严格校验；损坏文件只读加载时逐字段继承。"""
    def check(valid, message):
        if not valid and strict:
            raise ValueError(message)
        return valid

    def table(value):
        return value if check(isinstance(value, dict), "通知配置应为对象。") else {}

    def layer(value, *, player=False):
        value = table(value)
        allowed = {"notify_quiet_hours", "types"}
        if not player:
            allowed.add("players")
        check(value.keys() <= allowed, "通知配置包含未知字段。")
        result = {}
        if "notify_quiet_hours" in value:
            pair = parse_hour_pair(value["notify_quiet_hours"])
            if check(pair is not None, "静默时段应为两个 0–23 的整点。"):
                result["notify_quiet_hours"] = f"{pair[0]},{pair[1]}"
        switches = {}
        for kind, enabled in table(value.get("types", {})).items():
            if not check(kind in _GLOBAL_SWITCHES and not (player and kind == "rank"),
                         "播报类型无效或不适用于玩家。"):
                continue
            if check(isinstance(enabled, bool), "播报开关应为布尔值。"):
                switches[kind] = enabled
        if switches:
            result["types"] = switches
        return result

    groups = {}
    for gid, group in table(raw).items():
        if not check(is_notification_group(gid), "通知接收群标识无效。"):
            continue
        group = table(group)
        entry = layer(group)
        players = {}
        for sid, player in table(group.get("players", {})).items():
            if not check(isinstance(sid, str) and len(sid) == 17 and sid.isascii() and sid.isdigit(),
                         "通知玩家标识应为 17 位数字。"):
                continue
            settings = layer(player, player=True)
            if settings:
                players[sid] = settings
        if players:
            entry["players"] = players
        if entry:
            groups[gid] = entry
    return groups


def resolve_notification_policy(
    config, *, recipient_group_id, kind: str, sid=None, overrides=None,
    group_achievement_enabled=None,
) -> NotificationPolicy:
    """逐字段解析全局 → 接收群 → 该群玩家；覆盖表以字符串群号和玩家 ID 索引。"""
    if kind == "owned_batch":
        kind = "owned"
    if kind not in _GLOBAL_SWITCHES:
        raise ValueError("未知播报类型")

    config = config if hasattr(config, "get") else {}
    key, default = _GLOBAL_SWITCHES[kind]
    enabled = bool(config.get(key, default)) if key else default
    quiet = parse_quiet_hours(config.get("notify_quiet_hours"))
    enabled_source = quiet_source = "global"

    gid = str(recipient_group_id)
    group = _mapping(_mapping(overrides).get(gid))
    player = {}
    if kind != "rank" and sid is not None:
        player = _mapping(_mapping(group.get("players")).get(str(sid)))

    for source, layer in (("group", group), ("player", player)):
        switch = _mapping(layer.get("types")).get(kind)
        if source == "group" and kind == "achievement" and not isinstance(switch, bool):
            switch = _mapping(group_achievement_enabled).get(gid)
        if isinstance(switch, bool):
            enabled, enabled_source = switch, source

        pair = parse_hour_pair(layer.get("notify_quiet_hours"))
        if pair is not None:
            quiet = pair if pair[0] != pair[1] else None
            quiet_source = source

    return NotificationPolicy(enabled, quiet, enabled_source, quiet_source)


def notification_defaults(config, group_id, group_achievement_enabled=None):
    """编辑器的继承基线：只公开播报字段，沿用旧成就开关和全局静默解析。"""
    policies = {
        kind: resolve_notification_policy(
            config, recipient_group_id=group_id, kind=kind,
            group_achievement_enabled=group_achievement_enabled,
        )
        for kind in _GLOBAL_SWITCHES
    }
    pair = policies["start"].quiet_hours
    return {
        "notify_quiet_hours": f"{pair[0]},{pair[1]}" if pair else None,
        "types": {kind: policy.enabled for kind, policy in policies.items()},
    }
