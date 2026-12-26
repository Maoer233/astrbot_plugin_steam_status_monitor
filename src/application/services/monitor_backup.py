"""监控关系备份 v1：仅生成和校验数据，不读写文件，不查询群目录。"""

import hashlib
import json
import re
from datetime import datetime
from types import SimpleNamespace

from ...domain.monitoring.state import StateBackedMonitorMixin
from .monitor_health import build_monitor_health


MAX_BACKUP_BYTES = 8 * 1024 * 1024
_FORMAT = "steam-monitor-relations"
_VERSION = 1
_FIELDS = {"groups", "routes", "sessions", "switches", "bindings"}
_INVALID = "监控备份数据无效，请检查格式和字段。"
_TOO_LARGE = "监控备份超过 8 MiB 限制。"


class MonitorBackupError(ValueError):
    """仅包含固定的错误提示，不回显原始数据。"""


def _require(condition, message=_INVALID):
    if not condition:
        raise MonitorBackupError(message)


def _mapping(value):
    _require(isinstance(value, dict) and all(isinstance(k, str) for k in value))
    return value


def _scope(groups, routes):
    # 健康检查允许兼容旧值的字符串转换；备份必须先验证原始类型。
    players = set()
    targets = set(_mapping(groups))
    for ids in groups.values():
        _require(isinstance(ids, list) and all(isinstance(s, str) for s in ids))
        players.update(ids)
    for sid, gids in _mapping(routes).items():
        _require(sid in players and isinstance(gids, list) and all(isinstance(g, str) for g in gids))
        targets.update(gids)
    _require(all(g.isascii() and g == g.strip() and len(g) <= 128 for g in targets))
    return players, targets


def monitor_payload_state(payload, max_group_size):
    """只读适配已校验的快照，供关系索引和健康检查共用。"""
    return SimpleNamespace(
        group_steam_ids=payload["groups"], push_groups=payload["routes"],
        notify_sessions=payload["sessions"], group_monitor_enabled=payload["switches"]["monitor"],
        max_group_size=max_group_size,
    )


def _validate(payload, max_group_size):
    _require(_mapping(payload).keys() == _FIELDS)
    groups, routes = payload["groups"], payload["routes"]
    players, targets = _scope(groups, routes)
    switches = _mapping(payload["switches"])
    _require(switches.keys() == {"monitor", "achievement"})
    for settings in switches.values():
        _require(_mapping(settings).keys() <= targets)
        _require(all(type(value) is bool for value in settings.values()))

    sessions = _mapping(payload["sessions"])
    _require(sessions.keys() <= targets)
    for session in sessions.values():
        _require(isinstance(session, str) and session.isprintable() and session == session.strip())
        platform, _, destination = session.partition(":GroupMessage:")
        _require(platform == platform.strip() and not any(c.isspace() for c in destination))

    for account, binding in _mapping(payload["bindings"]).items():
        _require(account and account == account.strip() and account.isprintable())
        _require(_mapping(binding).keys() == {"sid", "nickname"})
        sid = binding["sid"]
        _require(isinstance(sid, str) and sid in players and isinstance(binding["nickname"], str))
        if account.startswith("__remark:"):
            _require(account == "__remark:" + sid)

    # 直接诊断原始边，避免展示索引吞掉重复关系。目录归属留到恢复预览时核实。
    state = monitor_payload_state(payload, max_group_size)
    for issue in build_monitor_health(state, membership={})["issues"]:
        if issue["code"] in {"capacity_full", "disabled", "directory_unknown"}:
            continue
        if issue["code"] == "invalid_session" and issue["group_id"] not in sessions:
            continue  # 缺失可提示；已提供但无效或指错群则拒绝。
        raise MonitorBackupError("监控关系、投递会话或群容量无效，请先检查监控数据。")


def project_monitor_payload(plugin) -> dict:
    """从已加载的监控状态提取独立快照。未初始化或批次中的状态不得视为空。"""
    _require(getattr(plugin, "_monitor_batch", None) is None, "监控变更尚未提交，请稍后再备份。")
    # 未初始化的旧字段代理在读取时会创建空状态，不得把它作为当前基线。
    state = getattr(plugin, "monitor_state", None if isinstance(plugin, StateBackedMonitorMixin) else plugin)
    groups = getattr(state, "group_steam_ids", None)
    routes = getattr(plugin, "push_groups", None)
    players, targets = _scope(groups, routes)

    def scoped(name):
        values = _mapping(getattr(plugin, name, None))
        return {gid: value for gid, value in values.items() if gid in targets}

    bindings = {}
    for account, record in _mapping(getattr(plugin, "_bind_data", None)).items():
        sid = _mapping(record).get("sid")
        _require(isinstance(sid, str))
        if sid in players:
            bindings[account] = {"sid": sid, "nickname": record.get("nickname", "")}

    payload = {
        "groups": {gid: ids.copy() for gid, ids in groups.items()},
        "routes": {sid: gids.copy() for sid, gids in routes.items()},
        "sessions": scoped("notify_sessions"),
        "switches": {
            "monitor": scoped("group_monitor_enabled"),
            "achievement": scoped("group_achievement_enabled"),
        },
        "bindings": bindings,
    }
    _validate(payload, getattr(plugin, "max_group_size", None))
    return payload


def _canonical(value):
    try:
        raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                         allow_nan=False).encode("utf-8")
    except (ValueError, TypeError, RecursionError):
        raise MonitorBackupError(_INVALID) from None
    _require(len(raw) <= MAX_BACKUP_BYTES, _TOO_LARGE)
    return raw


def payload_digest(payload, *, max_group_size: int) -> str:
    """基线只绑定关系内容，不随备份时间变化。"""
    _validate(payload, max_group_size)
    return hashlib.sha256(_canonical(payload)).hexdigest()


def same_monitor_data(left, right) -> bool:
    """忽略对象字段顺序，保留数组顺序及 JSON 类型区别（例如 false 与 0）。"""
    return _canonical(left) == _canonical(right)


def _check_timestamp(value):
    _require(isinstance(value, str) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", value, re.ASCII))
    try:
        datetime.fromisoformat(value[:-1])
    except ValueError:
        raise MonitorBackupError(_INVALID) from None


def encode_backup(payload, *, created_at: str, max_group_size: int) -> bytes:
    """由调用方提供 UTC 时间，便于离线复验同一份备份。"""
    _check_timestamp(created_at)
    _validate(payload, max_group_size)
    body = {"format": _FORMAT, "version": _VERSION, "created_at": created_at, "payload": payload}
    body["sha256"] = hashlib.sha256(_canonical(body)).hexdigest()
    return _canonical(body)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, "监控备份存在重复字段。")
        result[key] = value
    return result


def _reject_number(_):
    # v1 唯一数值是整数版本号，浮点数及非有限数均不合法。
    raise MonitorBackupError(_INVALID)


def decode_monitor_object(raw: bytes) -> dict:
    """备份及持久化基线共用的严格对象解析，不以空字典代替读取错误。"""
    _require(isinstance(raw, bytes))
    _require(len(raw) <= MAX_BACKUP_BYTES, _TOO_LARGE)
    try:
        body = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                          parse_float=_reject_number, parse_constant=_reject_number)
    except MonitorBackupError:
        raise
    except (ValueError, RecursionError):
        raise MonitorBackupError(_INVALID) from None
    return _mapping(body)


def decode_backup(raw: bytes, *, max_group_size: int) -> dict:
    """完整验证后才返回含元数据的对象；摘要仅用于检错，不证明来源。"""
    body = decode_monitor_object(raw)
    _require(body.keys() == {"format", "version", "created_at", "payload", "sha256"})
    _require(body["format"] == _FORMAT)
    _require(type(body["version"]) is int and body["version"] == _VERSION, "不支持此监控备份版本。")
    _check_timestamp(body["created_at"])
    _validate(body["payload"], max_group_size)
    digest = body.pop("sha256")
    _require(isinstance(digest, str) and digest == hashlib.sha256(_canonical(body)).hexdigest(),
             "监控备份完整性校验失败，请重新选择备份。")
    body["sha256"] = digest
    return body
