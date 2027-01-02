"""Dashboard-only maintenance batches. No file paths or arbitrary config patches."""
import hashlib
import json

from ...application.services.monitor_backup import decode_backup, decode_monitor_object
from ...application.services.monitor_groups import MonitorGroups
from ...application.services.monitor_health import apply_repairs, repair_plan
from ...domain.monitoring.notification_policy import normalize_notification_overrides
from ...infrastructure.persistence.monitor_backup_store import MonitorBackupStore
from ...infrastructure.persistence.monitor_write import check_storage, monitor_batch
from ...plugin.runtime_config import SETTINGS_SCHEMA, check_capacity, publish_patch, validated_patch
from ...shared.utils.notify_session import bound_group_platform, is_valid_group_id
from .group_names import group_directory, promotion_membership


# Explicit allow-list: no credentials, URLs, file names, user mappings or access controls.
PORTABLE = frozenset("""
    retry_times max_group_size fixed_poll_interval detailed_poll_log smart_poll_intervals
    rank_push_enabled rank_push_hour rank_push_minute enable_failure_blacklist notify_quiet_hours
    enable_game_start_notify enable_game_end_notify enable_owned_games_notify
    owned_games_poll_interval owned_games_notify_style daily_monitor_backups
""".split()) & SETTINGS_SCHEMA.keys()


def _digest(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def graph_revision(p):
    """Exclude live presence/timers. Route order matters for automatic succession."""
    return _digest([getattr(p, key, {}) for key in (
        "group_steam_ids", "push_groups", "notify_sessions", "group_monitor_enabled",
        "group_achievement_enabled", "_bind_data", "max_group_size",
    )])


def preferences(p):
    if getattr(p, "_notification_overrides_readonly", True):
        raise ValueError
    check_storage(p, {"rank_push_groups.json", "notification_overrides.json", "notify_sessions.json"})
    return {"notifications": normalize_notification_overrides(p.notification_overrides),
            "groups": list(p.rank_push_groups), "global": p.rank_push_all}


def settings(p, *, preview=False):
    result = {}
    for key in sorted(PORTABLE):
        value = p.config.get(key, SETTINGS_SCHEMA[key]["default"])
        try:
            result.update(validated_patch({key: value}))
        except (TypeError, ValueError, OverflowError):
            if not preview:
                raise
            # Invalid current data must not block repair or be echoed in a preview.
            result[key] = "当前值无效"
    return result


def export_settings(p):
    body = {"format": "steam-settings-v1", "settings": settings(p), "delivery": preferences(p)}
    body["delivery"]["accounts"] = {
        gid: bound_group_platform(p.notify_sessions.get(gid), gid)
        for gid in set(p.rank_push_groups) | p.notification_overrides.keys()
    }
    return {**body, "sha256": _digest(body)}


def configuration_plan(p, kind, raw, membership=None):
    data = decode_monitor_object(raw.encode())
    if (data.pop("sha256", "") != _digest(data) or data.get("format") != "steam-settings-v1"
            or data.keys() != {"format", "settings", "delivery"}):
        raise ValueError
    target = data[kind]
    if not isinstance(target, dict):
        raise ValueError
    if kind == "settings":
        if not target.keys() <= PORTABLE:
            raise ValueError
        before = settings(p, preview=True)
        target = validated_patch(target)
        check_capacity(p, target)
        lines = [f"{k}：{before[k]} → {v}" for k, v in target.items() if before[k] != v]
    else:
        before = preferences(p)
        accounts = target.pop("accounts", None)
        if accounts is not None and not isinstance(accounts, dict):
            raise ValueError
        if (target.keys() != before.keys() or type(target["global"]) is not bool
                or not isinstance(target["groups"], list)
                or not all(isinstance(g, str) and is_valid_group_id(g) for g in target["groups"])
                or len(set(target["groups"])) != len(target["groups"])):
            raise ValueError
        target["notifications"] = normalize_notification_overrides(target["notifications"])
        lines = []
        if before["groups"] != target["groups"]:
            lines.append(f"订阅群：{before['groups']} → {target['groups']}")
        if before["global"] != target["global"]:
            lines.append("榜单范围 → " + ("全局" if target["global"] else "分群"))
        old, new = before["notifications"], target["notifications"]
        for gid in sorted(old.keys() | new.keys()):
            if old.get(gid) != new.get(gid):
                lines.append(f"群 {gid} 偏好：{old.get(gid, {})} → {new.get(gid, {})}")
        routes = {}
        subscriptions = set(target["groups"])
        changed = subscriptions - set(before["groups"]) if before["global"] == target["global"] else subscriptions
        changed.update(gid for gid in old.keys() | new.keys() if old.get(gid) != new.get(gid))
        members = MonitorGroups(p).members
        for gid in sorted(changed):
            if gid in new and new[gid] != old.get(gid):
                p.monitor_admin.validate_preferences(gid, new[gid], old.get(gid, {}),
                                                     members=members, subscriptions=subscriptions)
            session = p.notify_sessions.get(gid)
            pid = bound_group_platform(session, gid)
            if (not pid or gid not in (membership or {}).get(pid, ())
                    or (accounts is not None and (gid in subscriptions or gid in new)
                        and accounts.get(gid) != pid)):
                raise ValueError("请核对备份账号、群绑定及机器人入群状态")
            routes[gid] = session
            lines.append(f"群 {gid} 投递账号：{pid}" + ("（旧备份未记录来源）" if accounts is None else ""))
        before = [before, routes, accounts, p.group_steam_ids, p.push_groups]
    return before, target, lines


def restore_delivery(p, target):
    with monitor_batch(p) as batch:
        p.rank_push_groups = target["groups"]
        p.rank_push_all = target["global"]
        p.notification_overrides = target["notifications"]
        batch.save(p._save_rank_push_groups)
        batch.save(p._save_notification_overrides)


def _repair_digest(plugin, delta):
    routes = {**plugin.push_groups, **delta["routes"]}
    for sid, targets in delta["routes"].items():
        if not targets:
            routes.pop(sid)
    return _digest([{**plugin.group_steam_ids, **delta["groups"]}, routes,
                    {**plugin.notify_sessions, **delta["sessions"]}])


async def backup_status(p):
    import asyncio

    status = dict(getattr(p, "_backup_status", {}))
    if not status:
        return {"state": "waiting" if p.config.get("daily_monitor_backups") else "disabled"}
    if status.get("state") == "ok" and status.get("day"):
        try:
            store = MonitorBackupStore(p.data_dir)
            stamp = await asyncio.to_thread(store.verify_latest, status["day"], p.max_group_size)
            if stamp != status.get("latest"):
                raise ValueError
        except (OSError, ValueError):
            status.update(state="damaged", reason="最近自动快照与成功记录不符，请检查文件并新建快照")
    return status


async def maintenance(api, username, data):
    p = api.plugin
    kind = data.get("kind")
    if data.get("verify_only") is True and (
            kind not in ("repair", "settings", "delivery") or "token" in data or "confirmed" in data):
        raise ValueError
    if kind == "history":
        return {"history": getattr(p, "_monitor_history", []), "backup": await backup_status(p)}
    if kind == "export":
        return {"file": export_settings(p)}
    if kind in ("download", "upload"):
        store = MonitorBackupStore(p.data_dir)
        if kind == "download":
            return {"file": store.load(data["id"], max_group_size=p.max_group_size)}
        body = decode_backup(data["raw"].encode(), max_group_size=p.max_group_size)
        return {"backup": store.create(body["payload"], max_group_size=p.max_group_size, source="imported")}
    result = {}
    # Consume before awaiting fresh membership: even a failed recheck invalidates this preview.
    ticket = api._maintenance_tickets.take(username, kind, data["token"]) if "token" in data else None
    if kind == "repair":
        directory = await group_directory(p, refresh=True, include_names=False)
        if getattr(p, "_storage_errors", None):
            raise ValueError
        check_storage(p, {"steam_groups.json"})
        store = MonitorBackupStore(p.data_dir)
        current = {"groups": p.group_steam_ids, "routes": p.push_groups}
        store.verify_baseline(p, current)
        if p.push_groups and not any(p.group_steam_ids.values()):
            # A syntactically valid empty primary file may still represent wholesale loss.
            raise ValueError("主群表为空，请先核对原始数据")
        before = [p.group_steam_ids, p.push_groups, p.notify_sessions]
        if data.get("verify_only") is True:
            return {"matches": data.get("target_digest") == _digest(before)}
        target, lines = repair_plan(p, directory)
        if lines:
            result["expected"] = _repair_digest(p, target)
    elif kind in ("settings", "delivery"):
        membership = await promotion_membership(p) if kind == "delivery" else None
        before, target, lines = configuration_plan(p, kind, data["raw"], membership)
        if kind == "delivery":
            affected = sorted(set(target["groups"]) | target["notifications"].keys())
            result["expected"] = _digest([target, [p.notify_sessions.get(g) for g in affected]])
    else:
        raise ValueError
    if data.get("verify_only") is True:
        return {"matches": not lines and (kind == "settings" or data.get("target_digest") == result["expected"])}
    revision = _digest([kind, before, target])
    if ticket is None:
        ticket = api._maintenance_tickets.issue(username, kind, revision, {"changed": bool(lines)})
        return {"token": ticket["token"], "lines": lines, **result}
    if revision != ticket.revision or not lines or data.get("confirmed") is not True:
        raise ValueError
    if kind == "repair":
        result["protection"] = store.protect_repair(p, current)
        apply_repairs(p, target)
    elif kind == "delivery":
        restore_delivery(p, target)
    else:
        publish_patch(p, target)
    api._invalidate_statistics_cache()
    return {"ok": True, "count": len(lines), **result}
