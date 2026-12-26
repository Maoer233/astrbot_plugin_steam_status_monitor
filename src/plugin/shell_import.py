"""One-way import. The live monitor store remains authoritative after import."""
import json
import re
from pathlib import Path

from ..infrastructure.persistence.monitor_write import _atomic_write, decode_json, monitor_batch, save_monitor_json
from ..shared.logging import logger
from ..shared.utils.notify_session import (
    bound_group_platform, parse_group_target, is_valid_group_id,
)


def keys(raw):
    values = raw if isinstance(raw, list) else [raw]
    return list(dict.fromkeys(k.strip() for item in values if isinstance(item, str)
                              for k in item.replace("，", ",").split(",") if k.strip()))


def mapping(row, plugin=None):
    sid, _, target = str(row).partition("|")
    sid = sid.strip()
    gid, session = parse_group_target(plugin, target)
    if not re.fullmatch("[0-9]{17}", sid) or not is_valid_group_id(gid):
        raise ValueError("需要 SteamID64|群号 或 SteamID64|平台:GroupMessage:会话ID")
    return sid, gid, session


def read(path):
    if path.is_symlink():
        raise ValueError(path.name)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}
    value = decode_json(raw)
    if not isinstance(value, dict):
        raise ValueError(path.name)
    return value


def _sources(dest, configured, current, plugin=None):
    old = dest.parent / "steam_status_monitor"
    sessions = {} if (dest / ".shell_data_done").exists() else read(old / "notify_sessions.json")
    bindings = dict(current)
    blocked = set()

    def include(gid, session):
        pid = bound_group_platform(session, gid)
        if not pid or bound_group_platform(bindings.setdefault(gid, session), gid) != pid:
            blocked.add(gid)

    for gid, session in sessions.items():
        include(gid, session)
    for row in configured:
        try:
            _, gid, session = mapping(row, plugin)
        except ValueError:
            continue
        if session:
            include(gid, session)
    return sessions, blocked


def write(path, data):
    _atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))


def prepare(config, directory, plugin=None):
    """Run before runtime config and before loading group state."""
    from .runtime_config import save_config_patch, validated_patch
    dest = Path(directory)
    old = dest.parent / "steam_status_monitor"
    if old == dest or config is None:
        return []
    root = Path(config.config_path).parent if getattr(config, "config_path", None) else None
    rows = []
    sources = ("astrbot_plugin_steam_status_monitor_shell", "steam_status_monitor_shell")
    for name in sources:
        if root is None:
            break
        source = root / (name + "_config.json")
        flag = dest / (".imported_" + name)
        if flag.exists() or not source.is_file():
            continue
        cfg = read(source)
        if not cfg:
            continue
        updates = {}
        for key, default in (("fixed_poll_interval", 0), ("retry_times", 3),
                             ("detailed_poll_log", True), ("enable_failure_blacklist", True),
                             ("sgdb_api_key", "")):
            value = cfg.get(key, False if key == "enable_failure_blacklist" else default)
            if config.get(key, default) == default and type(value) is type(default):
                try:
                    updates.update(validated_patch({key: value}))
                except ValueError:
                    logger.warning("[Shell] 设置 %s 无效，保留当前值，原始配置未改动", key)
        pool = keys(cfg.get("steam_api_key") or cfg.get("steam_api_keys"))
        if pool and (not keys(config.get("steam_api_key")) or source == Path(config.config_path)):
            updates["steam_api_key"] = ",".join(pool)
        entries = cfg.get("steam_group_mapping") or []
        if isinstance(entries, list):
            updates["steam_group_mapping"] = list(dict.fromkeys(
                list(config.get("steam_group_mapping") or []) + [r for r in entries if isinstance(r, str)]
            ))
        save_config_patch(config, updates, require_save=True)
        flag.touch()
    if old.is_dir() and not (dest / ".shell_data_done").exists():
        groups = read(old / "steam_groups.json")
        sessions, blocked = _sources(dest, config.get("steam_group_mapping") or [],
                                     read(dest / "notify_sessions.json"), plugin)
        for gid, ids in groups.items():
            if not is_valid_group_id(gid) or not isinstance(ids, list):
                raise ValueError("Shell 监控群格式异常")
            rows.extend(f"{sid}|{gid}" for sid in ids)
        for file in old.glob("*.json"):
            target = dest / file.name
            if (target.exists() or file.is_symlink() or target.is_symlink()
                    or any(file.name.startswith(f"group_{gid}_") for gid in blocked)):
                continue
            if file.name in ("achievements_cache.json", "achievement_blacklist.json") or re.fullmatch(
                r"group_[a-zA-Z0-9_-]+_(states|start_play_times|last_quit_times|pending_logs|pending_quit|recent_games)[.]json",
                file.name,
            ):
                write(target, decode_json(file.read_bytes()))
    # Fresh installations should not truncate larger Shell groups to the default 20.
    if root and not (dest / "steam_groups.json").exists() and config.get("max_group_size", 20) == 20:
        counts = {}
        for row in [*rows, *(config.get("steam_group_mapping") or [])]:
            try:
                sid, gid, _ = mapping(row, plugin)
            except ValueError:
                continue
            counts.setdefault(gid, set()).add(sid)
        size = max(map(len, counts.values()), default=0)
        if size > 20 and (rows or any((dest / (".imported_" + name)).exists() for name in sources)):
            save_config_patch(config, {"max_group_size": size}, require_save=True)
    return rows


def _stage_progress(plugin, batch, checked, progress):
    # Runs after the relation savers, before the batch commits any files.
    def pending(name):
        return batch.files[name] if name in batch.files else read(Path(plugin.data_dir) / name)

    if checked:
        groups = pending("steam_groups.json")
        push = pending("push_groups.json")
        sessions = pending("notify_sessions.json")
        for sid, gid, session in checked:
            if sid not in groups.get(gid, []) and gid not in push.get(sid, []):
                return False
            if session and gid not in sessions:
                return False
    save_monitor_json(plugin, ".shell_mapping.json", progress)


def import_rows(plugin, legacy=(), *, startup=False):
    dest = Path(plugin.data_dir)
    if getattr(plugin, "_storage_errors", set()) & {
            "steam_groups.json", "notify_sessions.json", "push_groups.json", "bind_data.json", "group_switches.json"}:
        return False
    snapshot = read(dest / ".shell_mapping.json")
    if (snapshot.keys() - {"rows", "legacy_rows", "pending_sessions"}
            or any(not isinstance(rows, list) or not all(isinstance(row, str) for row in rows)
                   for rows in snapshot.values())):
        raise ValueError("Shell 迁移记录格式异常")
    previous = set(snapshot.get("rows", []))
    imported = set(snapshot.get("legacy_rows", []))
    hydrate = set(snapshot.get("pending_sessions", []))
    for row in hydrate:
        mapping(row, plugin)
    configured = plugin.config.get("steam_group_mapping") or []

    # Only configured rows can be reset by removing them from the settings.
    # A settings-only save must never forget a partially completed migration.
    done = previous.intersection(configured)
    legacy_done = imported | previous.intersection(legacy)
    legacy_rows = set(legacy)
    pending = dict.fromkeys(row for row in legacy if row not in legacy_done)
    pending.update(dict.fromkeys(row for row in configured if row not in done))
    sessions, blocked = _sources(dest, configured, plugin.notify_sessions, plugin)
    for gid in blocked:
        logger.warning("[Shell] 群 %s 平台绑定不一致，暂停该群导入，请核对来源和目标后重载", gid)
    progress = snapshot
    if sessions or pending or done != previous or legacy_done != imported:
        checked = {}
        with monitor_batch(plugin) as batch:
            for gid, session in sessions.items():
                if gid not in blocked and gid not in plugin.notify_sessions:
                    plugin.notify_sessions[gid] = session
                    batch.save(plugin._save_notify_session)
            options = {}
            if len(pending) > 1:
                from ..application.services.monitor_groups import MonitorGroups
                options["primary_index"] = MonitorGroups(plugin).primary
            for row in pending:
                try:
                    sid, gid, session = mapping(row, plugin)
                except ValueError as exc:
                    logger.warning(f"[Shell] 跳过无效映射：{exc}")
                    continue
                if gid in blocked:
                    continue
                result = plugin.monitor_admin.add_player(gid, sid, **options)
                if not result.changed and result.message not in ("already exists", "already push group"):
                    logger.warning(f"[Shell] 群 {gid} 导入失败: {result.message}，调整群容量后重载")
                    continue
                if session and gid not in plugin.notify_sessions:
                    plugin.notify_sessions[gid] = session
                    batch.save(plugin._save_notify_session)
                if startup and result.message == "added as primary monitor" and row in legacy_rows:
                    hydrate.add(f"{sid}|{gid}")
                checked[row] = sid, gid, session
            legacy_done.update(checked.keys() & legacy_rows)
            done.update(checked.keys() & set(configured))
            if done != previous or legacy_done != imported:
                progress = {"rows": sorted(done), "legacy_rows": sorted(legacy_done)}
                if hydrate:
                    progress["pending_sessions"] = sorted(hydrate)
                batch.save(_stage_progress, plugin=plugin, batch=batch, checked=checked.values(), progress=progress)

    legacy_complete = not blocked and legacy_done.issuperset(legacy)
    if (legacy or (sessions and not read(dest.parent / "steam_status_monitor" / "steam_groups.json"))) and legacy_complete:
        if startup:
            plugin._shell_finish = True
        elif not hydrate:
            (dest / ".shell_data_done").touch()
    if startup:
        plugin._shell_progress = progress
        plugin._shell_pending = {mapping(row, plugin)[:2] for row in hydrate}
    complete = legacy_complete and done.issuperset(configured)
    if startup:
        plugin._shell_legacy_incomplete = not legacy_complete
    plugin._shell_incomplete = not complete or getattr(plugin, "_shell_legacy_incomplete", False)
    return complete


def finish_startup(plugin):
    """The completion marker follows a durable session write, never just relation import."""
    if getattr(plugin, "_shell_pending", None):
        progress = dict(plugin._shell_progress)
        progress.pop("pending_sessions", None)
        save_monitor_json(plugin, ".shell_mapping.json", progress)
        plugin._shell_pending.clear()
    if getattr(plugin, "_shell_finish", False):
        (Path(plugin.data_dir) / ".shell_data_done").touch()
