from datetime import datetime, timedelta
import json
import math
import os
import tempfile
import time

from ...domain.monitoring.notification_policy import normalize_notification_overrides
from ...domain.monitoring.presence import PRESENCE_OFFLINE_DEBOUNCE_SECONDS, PRESENCE_PENDING_MAX_STALE_SECONDS
from ...shared.logging import logger
from .monitor_write import (
    NOTIFICATION_OVERRIDES_FILE, MonitorWriteError, decode_json, guarded_load, recover_monitor_files, save_monitor_json,
)
from ...shared.utils.notify_session import (
    bound_group_platform, build_group_notify_session, notification_adapter,
    is_sendable_group_session,
    is_valid_group_id,
)

_STALE_STATE_THRESHOLD = 3600
_PRESENCE_STATE_FILE = "presence_state.json"
_PRESENCE_SCHEMA_VERSION = 1


def _presence_number(value):
    """Accept finite, non-negative JSON numbers (not booleans or strings)."""
    if type(value) not in (float, int) or value < 0:
        return None
    try:
        return value if math.isfinite(value) else None
    except OverflowError:
        return None


def _presence_pending_item(item, now):
    if not isinstance(item, dict):
        return None
    detected = _presence_number(item.get("detected_at"))
    deadline = _presence_number(item.get("deadline"))
    raw_seen = item.get("last_seen_offline_at")
    last_seen = detected if raw_seen is None else _presence_number(raw_seen)
    if detected is None or deadline is None or last_seen is None:
        return None
    if not detected <= last_seen <= now or deadline < detected + PRESENCE_OFFLINE_DEBOUNCE_SECONDS:
        return None
    started = _presence_number(item.get("online_since"))
    if started is not None and started > detected:
        started = None
    return {
        "detected_at": detected,
        "deadline": deadline,
        "last_seen_offline_at": last_seen,
        "online_since": started,
        "online_minutes": _presence_number(item.get("online_minutes")),
        "name": item["name"] if isinstance(item.get("name"), str) else "",
        "avatar_url": item["avatar_url"] if isinstance(item.get("avatar_url"), str) else "",
    }


def _object(raw):
    result = decode_json(raw)
    if not isinstance(result, dict):
        raise ValueError
    return result


def _aliases(raw):
    data = _object(raw)
    if not all(is_valid_group_id(gid) and isinstance(name, str) and name.isprintable()
               and 0 < len(name) <= 48 for gid, name in data.items()):
        raise ValueError
    return data


def set_group_alias(plugin, gid, alias):
    if not is_valid_group_id(gid) or not isinstance(alias, str):
        raise ValueError
    alias = alias.strip()
    if len(alias) > 48 or not alias.isprintable():
        raise ValueError
    updated = dict(getattr(plugin, "group_aliases", {}))
    if alias:
        updated[gid] = alias
    else:
        updated.pop(gid, None)
    save_monitor_json(plugin, "group_aliases.json", updated)
    plugin.group_aliases = updated


def _groups(raw):
    data = _relations(raw)
    if not all(is_valid_group_id(gid) for gid in data):
        raise ValueError
    return data


def _relations(raw):
    data = _object(raw)
    if not all(isinstance(items, list) and all(isinstance(i, str) for i in items)
               for items in data.values()):
        raise ValueError
    return data


def _sessions(raw):
    data = _object(raw)
    if not all(bound_group_platform(session, gid) for gid, session in data.items()):
        raise ValueError
    return data


def _bindings(raw):
    bindings = _object(raw)
    for row in bindings.values():
        if (not isinstance(row, dict) or not isinstance(row.get("sid"), str)
                or not row["sid"].strip() or not isinstance(row.get("nickname", ""), str)):
            raise ValueError("绑定记录格式异常")
    return bindings


def _switches(raw):
    data = _object(raw)
    if (data.keys() - {"monitor", "achievement"} or
            not all(is_valid_group_id(g) and type(v) is bool for table in data.values() for g, v in table.items())):
        raise ValueError
    return data


def _rank(raw):
    data = decode_json(raw)
    if isinstance(data, list):
        data = {"groups": data}
    groups = data["groups"] if isinstance(data, dict) and "groups" in data else None
    if (not isinstance(groups, list) or type(data.get("all", False)) is not bool
            or not all(is_valid_group_id(g) for g in groups)
            or data.keys() - {"groups", "all", "last_date"}
            or not isinstance(data.get("last_date"), (str, type(None)))):
        raise ValueError
    return list(dict.fromkeys(str(g).strip() for g in groups)), data.get("all", False), data.get("last_date")


class PersistenceMixin:
    def _get_group_data_path(self, group_id, key):
        """获取分群数据文件路径"""
        return os.path.join(self.data_dir, f"group_{group_id}_{key}.json")

    def _is_group_state_stale(self, group_id, threshold=_STALE_STATE_THRESHOLD):
        """判断该群状态缓存是否为插件停止期间遗留的旧数据。"""
        try:
            path = self._get_group_data_path(group_id, "states")
            if not os.path.exists(path):
                return False
            mtime = os.path.getmtime(path)
            return mtime < self._startup_time and (time.time() - mtime) > threshold
        except Exception as e:
            logger.warning(f"[陈旧状态] 判断 states 新鲜度失败: {e} (group_id={group_id})")
            return False

    def _load_persistent_data(self):
        # 分群加载各群的状态数据
        legacy_start_play_times = {}
        legacy_pending_quit = {}
        name = "playing_sessions.json"
        sessions = self._load_plain_json(name, default=None)
        pending_pairs = getattr(self, "_shell_pending", set())
        retry = {}
        for sid, gid in pending_pairs:
            if sid in self.group_steam_ids.get(gid, ()):
                retry.setdefault(gid, set()).add(sid)
        legacy_ok = True
        for gid in self.group_steam_ids:
            for key, table, kind in (
                ("states", self.group_last_states, dict),
                ("last_quit_times", self.group_last_quit_times, dict),
                ("pending_logs", self.group_pending_logs, dict),
                ("recent_games", self.group_recent_games, list),
            ):
                value = self._load_plain_json(f"group_{gid}_{key}.json", kind=kind, default=table.get(gid))
                if value is not None:
                    table[gid] = value
            if sessions is not None and gid not in retry:
                continue
            if f"group_{gid}_states.json" in self._storage_errors:
                legacy_ok = False
            for key, table in (("start_play_times", legacy_start_play_times), ("pending_quit", legacy_pending_quit)):
                try:
                    with open(self._get_group_data_path(gid, key), "rb") as stream:
                        values = _object(stream.read())
                        allowed = retry[gid] if sessions is not None else set(self.group_steam_ids[gid])
                        table[gid] = {sid: v for sid, v in values.items() if sid in allowed}
                except FileNotFoundError:
                    continue
                except (ValueError, OSError, RecursionError):
                    legacy_ok = False
                    logger.warning("旧会话文件加载失败，请检查后重载：%s", key)
        # Existing sessions win. Only freshly imported primary pairs may hydrate on later boots.
        if name not in self._storage_errors:
            try:
                if sessions is not None:
                    self.session_service.load(sessions)
                if sessions is None or retry:
                    if not legacy_ok or "steam_groups.json" in self._storage_errors:
                        raise ValueError
                    before = self.session_service.dump()
                    try:
                        self.session_service.hydrate_from_legacy(
                            pending_all=legacy_pending_quit, start_all=legacy_start_play_times,
                            last_all=self.group_last_states)
                        # Apply exactly the same validation as the next boot before publishing.
                        converted = self.session_service.dump()
                        self.session_service.load(converted)
                        save_monitor_json(self, name, converted)
                    except Exception:
                        self.session_service.load(before)
                        raise
            except (TypeError, ValueError, AttributeError, KeyError, OverflowError, OSError):
                self._storage_errors.add(name)
                logger.warning("会话恢复未完成，已保护原文件，请检查会话、旧时间数据及目录权限后重载。")
        self._load_presence_state()

    def _load_legacy_presence_file(self, filename):
        try:
            with open(os.path.join(self.data_dir, filename), "r", encoding="utf-8") as stream:
                payload = json.load(stream)
            if not isinstance(payload, dict):
                raise ValueError("invalid document shape")
            return payload
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, RecursionError) as exc:
            # PR74 的保护约定：损坏的旧文件不回写，但要登记到 _storage_errors，
            # 让启动/健康检查知道有文件未成功读取（迁移仍从安全空基线继续）。
            vars(self).setdefault("_storage_errors", set()).add(filename)
            logger.warning("[Presence] 加载旧文件 %s 失败 (%s)", filename, type(exc).__name__)
            return {}

    def _load_presence_state(self):
        path = os.path.join(self.data_dir, _PRESENCE_STATE_FILE)
        rewrite = False
        try:
            with open(path, "r", encoding="utf-8") as stream:
                payload = json.load(stream)
            if (
                not isinstance(payload, dict)
                or type(payload.get("schema_version")) is not int
                or payload["schema_version"] != _PRESENCE_SCHEMA_VERSION
                or not isinstance(payload.get("online_since"), dict)
                or not isinstance(payload.get("pending_offline"), dict)
            ):
                raise ValueError("invalid Presence schema")
            online_since, pending = payload["online_since"], payload["pending_offline"]
        except FileNotFoundError:
            # The new file is the migration marker; leave both legacy files untouched.
            online_since = self._load_legacy_presence_file("presence_online_since.json")
            pending = self._load_legacy_presence_file("presence_pending_offline.json")
            rewrite = True
        except (OSError, ValueError, RecursionError) as exc:
            logger.warning("[Presence] %s 无法读取 (%s)，从安全基线恢复，不回读旧文件", _PRESENCE_STATE_FILE, type(exc).__name__)
            online_since, pending = {}, {}
            rewrite = True

        now = time.time()
        self._presence_known_online = {}
        self._presence_online_since = {
            sid: parsed for sid, value in online_since.items()
            if (parsed := _presence_number(value)) is not None and parsed <= now
        }
        self._presence_pending_offline = {
            sid: parsed for sid, value in pending.items()
            if (parsed := _presence_pending_item(value, now)) is not None
        }
        if len(online_since) != len(self._presence_online_since) or len(pending) != len(self._presence_pending_offline):
            logger.warning("[Presence] 已忽略无效的持久化条目")
            rewrite = True
        # A SID cannot have both a running online clock and a pending-offline clock.
        # Upgrade interrupted writes may contain both; prefer the self-contained pending.
        for sid in self._presence_pending_offline.keys() & self._presence_online_since.keys():
            self._presence_online_since.pop(sid)
            rewrite = True
        for sid, item in list(self._presence_pending_offline.items()):
            if now - item["last_seen_offline_at"] > PRESENCE_PENDING_MAX_STALE_SECONDS:
                self._presence_pending_offline.pop(sid)
                logger.info("[Presence] 启动时放弃超龄待定 (sid=%s)", sid)
                rewrite = True
        if rewrite:
            self._save_presence_state()

    def _load_plain_json(self, filename, default=None, *, kind=dict):
        def decode(raw):
            data = decode_json(raw)
            if not isinstance(data, kind):
                raise ValueError
            if filename.endswith("_states.json"):
                for row in data.values():
                    if not isinstance(row, dict) or any(
                        row.get(k) is not None and not isinstance(row[k], str)
                        for k in ("name", "personaname", "gameextrainfo", "avatar", "avatarfull")
                    ) or type(row.get("gameid")) not in (str, int, type(None)):
                        raise ValueError("玩家状态格式异常")
            return data

        # Keep a baseline for writes (including shutdown); no polling-time scan.
        return guarded_load(self, filename, default, decode, default)

    def _save_plain_json(self, filename, data):
        """保存 data 目录下的全局 JSON 文件。"""
        try:
            save_monitor_json(self, filename, data)
        except MonitorWriteError as exc:
            if getattr(self, "_monitor_batch", None) is not None:
                raise
            # Periodic saves remain best-effort and retry on the next flush.
            self._data_dirty = True
            logger.warning(f"保存 {filename} 失败: {exc}")

    def _save_presence_state(self):
        """Synchronously commit only Presence, never the in-memory notification queue.

        Inside a ``monitor_batch`` the write is deferred to ``after_commit``:
        monitor_write only journals its own files, so writing early could leave
        presence_state.json ahead of a batch that later rolls back.  Outside a
        batch (polling / status-change paths) this writes immediately as before.
        """
        batch = getattr(self, "_monitor_batch", None)
        if batch is not None:
            if self._save_presence_state not in batch.after_commit:
                batch.after_commit.append(self._save_presence_state)
            return True
        directory = self.data_dir
        path = os.path.join(directory, _PRESENCE_STATE_FILE)
        temporary = None
        try:
            # No await between snapshot construction and replace: event-loop writes
            # cannot interleave or land out of order. Same-directory rename is atomic.
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=directory,
                prefix=".presence_state.", suffix=".tmp", delete=False,
            ) as stream:
                temporary = stream.name
                json.dump({
                    "schema_version": _PRESENCE_SCHEMA_VERSION,
                    "online_since": getattr(self, "_presence_online_since", {}),
                    "pending_offline": getattr(self, "_presence_pending_offline", {}),
                }, stream, ensure_ascii=False, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            temporary = None
            return True
        except (OSError, TypeError, ValueError) as exc:
            self._data_dirty = True
            logger.warning("[Presence] 保存 %s 失败 (%s)", _PRESENCE_STATE_FILE, type(exc).__name__)
            return False
        finally:
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass

    def _save_persistent_data(self, force=False):
        '''分群保存各群的状态数据。
        - force=True 或距上次保存超过 _save_interval 才真正落盘
        - 否则只标记脏位，由主循环周期性 flush
        '''
        if not force and (time.time() - self._last_save_time) < getattr(self, '_save_interval', 300):
            self._data_dirty = True
            return
        batch = getattr(self, "_monitor_batch", None)
        if batch is None:
            self._data_dirty = False
            self._last_save_time = time.time()
        # A deleted group can be added back later. Clear its previous state
        # in the same commit so it cannot revive an already migrated session.
        retired = batch.initial_groups - self.group_steam_ids.keys() if batch else set()
        for gid in (*self.group_steam_ids, *sorted(retired)):
            for key, values, default in (
                ("states", self.group_last_states, {}),
                ("last_quit_times", self.group_last_quit_times, {}),
                ("pending_logs", self.group_pending_logs, {}),
                ("recent_games", self.group_recent_games, []),
            ):
                if gid in retired and not os.path.exists(self._get_group_data_path(gid, key)):
                    continue
                self._save_plain_json(f"group_{gid}_{key}.json", default if gid in retired else values.get(gid, default))
        try:
            self._save_plain_json("playing_sessions.json", self.session_service.dump())
        except Exception as exc:
            if batch is not None:
                raise
            self._data_dirty = True
            logger.warning(f"保存 playing_sessions 失败: {type(exc).__name__}")
        self._save_presence_state()
        if batch is not None:
            # History is unrelated to monitor edits; leave its periodic flush scheduled.
            return
        # 保存游玩时长记录（全局，不分群）
        try:
            self._save_play_records()
        except Exception as e:
            logger.warning(f"保存 play_records 失败: {e}")
        # 保存 session 记录（甘特图/热力图数据源）
        try:
            self._save_session_records()
        except Exception as e:
            logger.warning(f"保存 session_records 失败: {e}")

    def _load_notify_session(self):
        self.notify_sessions = guarded_load(self, "notify_sessions.json", {}, _sessions,
                                            getattr(self, "notify_sessions", {}))

    def _save_notify_session(self):
        if hasattr(self, "notify_sessions"):
            save_monitor_json(self, "notify_sessions.json", self.notify_sessions)

    def _record_platform_id(self, event):
        """从消息事件中提取并缓存平台ID，用于WebUI自动构造通知目标"""
        if self._platform_id:
            return
        self._platform_id = event.unified_msg_origin.split(":")[0]
        self._auto_fill_notify_sessions()

    def _auto_fill_notify_sessions(self):
        """为WebUI添加的群（有群有ID但无notify_sessions）自动构造通知目标"""
        manager = getattr(getattr(self, "context", None), "platform_manager", None)
        if not self._platform_id or len(getattr(manager, "platform_insts", ()) or ()) > 1 or getattr(self, "_storage_errors", None):
            return
        if not hasattr(self, 'notify_sessions'):
            self.notify_sessions = {}
        additions = {}
        group_ids = set(getattr(self, 'group_steam_ids', {}) or {})
        for targets in (getattr(self, 'push_groups', {}) or {}).values():
            group_ids.update(str(gid) for gid in (targets or []))
        for gid in group_ids:
            if not is_valid_group_id(gid):
                continue
            current = self.notify_sessions.get(gid)
            if is_sendable_group_session(current):
                continue
            adapter = notification_adapter(getattr(self, "context", None), self._platform_id)
            additions[gid] = build_group_notify_session(self._platform_id, gid, adapter=adapter)
        if additions:
            try:
                save_monitor_json(self, "notify_sessions.json", {**self.notify_sessions, **additions})
            except MonitorWriteError as exc:
                if getattr(self, "_monitor_batch", None) is not None:
                    raise
                logger.warning("通知目标未补齐：%s", exc)
                return
            self.notify_sessions.update(additions)
            logger.info("[WebUI自动投递] 已为 %s 个群补全通知目标", len(additions))

    def _load_group_steam_ids(self):
        recover_monitor_files(self.data_dir)
        self.monitor_state.group_steam_ids = guarded_load(
            self, "steam_groups.json", {}, _groups, self.monitor_state.group_steam_ids)

    def _save_group_steam_ids(self):
        save_monitor_json(self, "steam_groups.json", self.monitor_state.group_steam_ids)

    def _get_push_groups_path(self):
        """获取 push_groups.json 文件路径"""
        return os.path.join(self.data_dir, "push_groups.json")

    def _load_push_groups(self):
        self.push_groups = guarded_load(self, "push_groups.json", {}, _relations, getattr(self, "push_groups", {}))
        if self.push_groups and self._storage_versions.get("steam_groups.json") is None:
            self._storage_errors.add("steam_groups.json")

    def _save_push_groups(self):
        save_monitor_json(self, "push_groups.json", self.push_groups)

    def _get_group_switches_path(self):
        return os.path.join(self.data_dir, "group_switches.json")

    def _load_group_switches(self):
        # Local labels, independent of routing and portable monitor backups.
        self.group_aliases = guarded_load(self, "group_aliases.json", {}, _aliases,
                                          getattr(self, "group_aliases", {}))
        payload = guarded_load(self, "group_switches.json", {}, _switches, {
            "monitor": getattr(self, "group_monitor_enabled", {}),
            "achievement": getattr(self, "group_achievement_enabled", {})})
        self.group_monitor_enabled = payload.get("monitor", {})
        self.group_achievement_enabled = payload.get("achievement", {})

    def _save_group_switches(self):
        payload = {
            "monitor": {
                str(gid): bool(enabled)
                for gid, enabled in (getattr(self, "group_monitor_enabled", {}) or {}).items()
                if is_valid_group_id(gid)
            },
            "achievement": {
                str(gid): bool(enabled)
                for gid, enabled in (getattr(self, "group_achievement_enabled", {}) or {}).items()
                if is_valid_group_id(gid)
            },
        }
        save_monitor_json(self, "group_switches.json", payload)

    def _load_notification_overrides(self):
        """不回写旧数据；损坏或读取失败时禁止后续整表覆盖原文件。"""
        name = NOTIFICATION_OVERRIDES_FILE
        raw = guarded_load(self, name, {}, _object, getattr(self, "notification_overrides", {}))
        try:
            self.notification_overrides = normalize_notification_overrides(raw)
        except ValueError:
            self.notification_overrides = normalize_notification_overrides(raw, strict=False)
            self._storage_errors.add(name)
            logger.warning("通知配置存在无效字段，已按上层偏好继承。请修复文件后重载。")
        self._notification_overrides_readonly = name in self._storage_errors

    def _save_notification_overrides(self):
        if getattr(self, "_notification_overrides_readonly", True):
            raise MonitorWriteError("通知配置未完整加载，请检查文件格式及权限后重载。")
        payload = normalize_notification_overrides(self.notification_overrides)
        save_monitor_json(self, NOTIFICATION_OVERRIDES_FILE, payload)

    # ========== 排行榜功能：游玩时长记录持久化 ==========

    def _load_play_records(self):
        self.play_records = self._load_plain_json("play_records.json", getattr(self, "play_records", {}))

    def _save_play_records(self):
        """保存游玩时长记录，并自动清理超过30天的旧记录"""
        if not hasattr(self, 'play_records'):
            return
        cutoff_date = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d")
        cleaned = {}
        for date_str, data in self.play_records.items():
            if date_str >= cutoff_date:
                cleaned[date_str] = data
        self.play_records = cleaned
        self._save_plain_json("play_records.json", self.play_records)

    # ========== Session 游玩记录（甘特图/热力图数据源）==========

    def _load_session_records(self):
        self.session_records = self._load_plain_json("session_records.json", getattr(self, "session_records", {}))

    def _save_session_records(self):
        """保存 session 记录，自动清理超过90天的旧数据"""
        if not hasattr(self, "session_records"):
            return
        cutoff_date = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")
        cleaned = {}
        for sid, sessions in self.session_records.items():
            cleaned[sid] = [s for s in sessions if s.get("date", "") >= cutoff_date]
        self.session_records = cleaned
        self._save_plain_json("session_records.json", self.session_records)

    def _record_session(self, sid, gameid, game_name, start_time, end_time, duration_min, group_id):
        """记录单次游玩 session（在游戏退出确认后调用）。"""
        ranking = getattr(self, "ranking_service", None)
        if ranking is not None:
            ranking.record_session(sid, gameid, game_name, start_time, end_time, duration_min, group_id)
            return
        if duration_min <= 0 or not gameid:
            return
        date_str = self._get_day_key(0)
        start_timestamp = int(start_time) if start_time else 0
        end_timestamp = int(end_time) if end_time else 0
        session_id = f"{date_str}_{start_timestamp}_{gameid}"
        sessions = self.session_records.setdefault(str(sid), [])
        if any(item.get("session_id") == session_id for item in sessions):
            return
        sessions.append({
            "session_id": session_id,
            "gameid": str(gameid),
            "game_name": str(game_name),
            "start_time": start_timestamp,
            "end_time": end_timestamp,
            "duration_min": round(float(duration_min), 2),
            "date": date_str,
            "group_id": str(group_id),
        })
        self._session_dirty = True

    def _get_day_key(self, offset_days=0):
        ranking = getattr(self, "ranking_service", None)
        if ranking is not None:
            return ranking.day_key(offset_days)
        current = datetime.now()
        if current.hour < 4:
            current = current - timedelta(days=1)
        current = current + timedelta(days=offset_days)
        return current.strftime("%Y-%m-%d")

    # ========== QQ-SteamID 绑定系统 ==========

    def _load_bind_data(self):
        self._bind_data = guarded_load(self, "bind_data.json", {}, _bindings, getattr(self, "_bind_data", {}))

    def _save_bind_data(self):
        save_monitor_json(self, "bind_data.json", self._bind_data)

    def _resolve_bind_name(self, sid, steam_name=None):
        """根据绑定表返回显示名：自定义备注 > QQ昵称 > Steam原始名"""
        bind_data = getattr(self, '_bind_data', {})
        for qq, info in bind_data.items():
            if info.get("sid") == str(sid):
                nick = info.get("nickname", "")
                if nick and nick != "*":
                    return nick
                break
        return steam_name or str(sid)

    def _load_rank_push_groups(self):
        previous = (getattr(self, "rank_push_groups", []), getattr(self, "rank_push_all", False),
                    getattr(self, "_last_rank_push_date", None))
        self.rank_push_groups, self.rank_push_all, self._last_rank_push_date = guarded_load(
            self, "rank_push_groups.json", ([], False, None), _rank, previous)

    def _save_rank_push_groups(self):
        """保存开启了每日排行榜推送的群列表及 rank_push_all 标志"""
        save_monitor_json(self, "rank_push_groups.json", {
            "groups": self.rank_push_groups, "all": getattr(self, "rank_push_all", False),
            "last_date": getattr(self, "_last_rank_push_date", None),
        })
