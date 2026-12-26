"""监控关系只读诊断。仅输出问题代码、有效群/玩家标识和容量数字。"""

from collections import Counter, defaultdict

from ...shared.utils.notify_session import bound_group_platform, delivery_block_reason, is_valid_group_id


def _valid_player(sid):
    return len(sid) == 17 and sid.isascii() and sid.isdigit()


def build_monitor_health(plugin, membership):
    """消费 promotion_membership 的完整账号目录；不查网络、不修复或写回状态。

    不使用 MonitorGroups 的展示索引：它会合并重复边，并只保留首个主群。
    """
    issues = []
    sizes = {}
    owners = defaultdict(set)
    players = set()

    def report(code, **details):
        issues.append({"code": code, **details})

    if getattr(plugin, "_storage_errors", None):
        report("storage_readonly")

    def relations(mapping):
        if not isinstance(mapping, dict):
            report("invalid_relationships")
            return
        for key, values in mapping.items():
            if not isinstance(values, (list, tuple)):
                report("invalid_relationships")
                continue
            yield str(key), values

    state = getattr(plugin, "monitor_state", plugin)
    for gid, ids in relations(state.group_steam_ids):
        if not is_valid_group_id(gid):
            report("invalid_group")
            continue
        # 与 plan_successors 一致：原始主群列表占用槽位，分发不占用。
        sizes[gid] = len(ids)
        for sid, count in Counter(map(str, ids)).items():
            if not _valid_player(sid):
                report("invalid_player", group_id=gid)
                continue
            owners[sid].add(gid)
            players.add(sid)
            if count > 1:
                report("duplicate_primary", group_id=gid, steamid=sid)

    for sid, groups in owners.items():
        if len(groups) > 1:
            for gid in sorted(groups):
                report("multiple_primaries", group_id=gid, steamid=sid)

    for sid, targets in relations(getattr(plugin, "push_groups", {})):
        if not _valid_player(sid):
            report("invalid_player")
            continue
        for gid, count in Counter(map(str, targets)).items():
            if not is_valid_group_id(gid):
                report("invalid_group", steamid=sid)
                continue
            sizes.setdefault(gid, 0)
            players.add(sid)
            if count > 1:
                report("duplicate_push", group_id=gid, steamid=sid)
            if sid not in owners:
                report("orphan_push", group_id=gid, steamid=sid)
            elif gid in owners[sid]:
                report("primary_as_push", group_id=gid, steamid=sid)

    sessions = getattr(plugin, "notify_sessions", {}) or {}
    enabled = getattr(plugin, "group_monitor_enabled", {}) or {}
    limit = plugin.max_group_size
    if type(limit) is not int or limit < 1:
        report("invalid_capacity")
        limit = None

    for gid, size in sizes.items():
        if not enabled.get(gid, True):
            report("disabled", group_id=gid)
        if limit is not None and size >= limit:
            code = "capacity_full" if size == limit else "capacity_exceeded"
            report(code, group_id=gid, size=size, limit=limit)

        platform = bound_group_platform(sessions.get(gid), gid)
        reason = delivery_block_reason(plugin, sessions.get(gid), gid)
        if reason:
            report(reason, group_id=gid)
            continue
        joined = membership.get(platform)
        if joined is None:
            report("directory_unknown", group_id=gid)
        elif gid not in joined:
            report("left_group", group_id=gid)

    return {"group_count": len(sizes), "player_count": len(players), "issues": issues}


def repair_plan(plugin, directory):
    """Only unambiguous repairs. Never infer a primary or rebind another account."""
    groups, routes, sessions, lines = {}, {}, {}, []
    owners = set()
    known = set(plugin.group_steam_ids)
    for gid, ids in plugin.group_steam_ids.items():
        owners.update(ids)
        unique = list(dict.fromkeys(ids))
        if unique != ids:
            groups[gid] = unique
            lines.append(f"群 {gid} 去除 {len(ids)-len(unique)} 条重复主监控")
    for sid, targets in plugin.push_groups.items():
        cleaned = []
        for gid in dict.fromkeys(targets):
            if sid not in owners or sid in plugin.group_steam_ids.get(gid, ()):
                continue
            cleaned.append(gid)
            known.add(gid)
        if targets != cleaned:
            routes[sid] = cleaned
            lines.append(f"{sid} 分发：{', '.join(targets)} → {', '.join(cleaned) or '无'}")
    candidates = {}
    for group in directory["joined_groups"]:
        if not group["conflict"]:
            candidates.setdefault(group["id"], []).append(group["session"])
    if directory.get("complete_count", 0) == directory["platform_count"]:
        for gid in sorted(known):
            matches = candidates.get(gid, [])
            if not plugin.notify_sessions.get(gid) and len(matches) == 1 and bound_group_platform(matches[0], gid):
                sessions[gid] = matches[0]
                lines.append(f"群 {gid} 补齐唯一可用会话（平台 {matches[0].split(':')[0]}）")
    return {"groups": groups, "routes": routes, "sessions": sessions}, lines


def apply_repairs(plugin, plan):
    from ...infrastructure.persistence.monitor_write import monitor_batch

    with monitor_batch(plugin) as batch:
        if plan["groups"]:
            plugin.group_steam_ids.update(plan["groups"])
            batch.save(plugin._save_group_steam_ids)
        if plan["routes"]:
            for sid, targets in plan["routes"].items():
                if targets:
                    plugin.push_groups[sid] = targets
                else:
                    plugin.push_groups.pop(sid, None)
            batch.save(plugin._save_push_groups)
        if plan["sessions"]:
            plugin.notify_sessions.update(plan["sessions"])
            batch.save(plugin._save_notify_session)
            plugin.running_groups.update(plugin.monitor_admin.pollable_groups(plan["sessions"]))


def runtime_issues(plugin, members):
    """运行态诊断不参与快照校验；只返回有效标识，不输出配置、路径或平台会话。"""
    if getattr(plugin, "_invalid_runtime_settings", None):
        yield {"code": "invalid_settings"}
    if getattr(plugin, "_shell_incomplete", False):
        yield {"code": "migration_pending"}
    if getattr(plugin, "_backup_status", {}).get("state") in ("retry", "failed"):
        yield {"code": "backup_failed"}
    primary = plugin.group_steam_ids
    if not any(primary.values()) and getattr(plugin, "push_groups", {}):
        yield {"code": "missing_primary_graph"}
    sessions = getattr(plugin, "playing_sessions", {})
    for gid in getattr(plugin, "running_groups", ()):
        if is_valid_group_id(gid) and not primary.get(gid):
            yield {"code": "idle_running", "group_id": gid}
    for key in sessions:
        if isinstance(key, tuple) and len(key) == 2:
            gid, sid = key
            if (is_valid_group_id(gid) and _valid_player(sid)
                    and members.get(gid, {}).get(sid) is not False):
                yield {"code": "orphan_session", "group_id": gid, "steamid": sid}
    for key in getattr(plugin, "achievement_poll_tasks", {}):
        if isinstance(key, tuple) and len(key) == 3:
            gid, sid, game = key
            session = sessions.get((gid, sid))
            if (is_valid_group_id(gid) and _valid_player(sid)
                    and (members.get(gid, {}).get(sid) is not False
                         or getattr(session, "gameid", None) != game)):
                yield {"code": "stale_achievement", "group_id": gid, "steamid": sid}
    for gid, prefs in getattr(plugin, "notification_overrides", {}).items():
        for sid in prefs.get("players", {}):
            if is_valid_group_id(gid) and _valid_player(sid) and sid not in members.get(gid, {}):
                yield {"code": "stale_preference", "group_id": gid, "steamid": sid}
