"""监控关系的只读预览、确认、恢复前备份和同步批次提交。"""

import hashlib
import json
import secrets
import time
from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass
from threading import Lock

from ...infrastructure.persistence.monitor_write import MonitorWriteError, monitor_batch
from .monitor_backup import MonitorBackupError, monitor_payload_state, payload_digest, project_monitor_payload
from .monitor_groups import MonitorGroups
from .monitor_health import build_monitor_health


def _check_scope(plugin, current, target, old, new):
    # 当前投影不含未监控账号。既要防止复用键，也要防止新纳入的玩家丢失原绑定。
    for account, record in plugin._bind_data.items():
        if account in current["bindings"]:
            continue
        wanted = target["bindings"].get(account)
        sid = record["sid"]
        if wanted is None and sid not in new.primary:
            continue
        if wanted != {"sid": sid, "nickname": record.get("nickname", "")}:
            raise MonitorBackupError("恢复与监控范围外的账号绑定或备注冲突，请先核对绑定。")

    for gid in new.members.keys() - old.members.keys():
        if gid in plugin.notify_sessions and (
            gid not in target["sessions"] or plugin.notify_sessions[gid] != target["sessions"][gid]
        ):
            raise MonitorBackupError("恢复与监控范围外的投递会话冲突，请先核对群和投递账号。")
        for kind, existing in (("monitor", plugin.group_monitor_enabled),
                               ("achievement", plugin.group_achievement_enabled)):
            if gid in existing and (type(existing[gid]) is not bool
                                    or existing[gid] is not target["switches"][kind].get(gid)):
                raise MonitorBackupError("恢复与监控范围外的群开关冲突，请先核对群设置。")


def _binding_changes(current, target):
    counts = defaultdict(lambda: {"added": 0, "removed": 0, "renamed": 0})
    before, after = current["bindings"], target["bindings"]
    for key in before.keys() | after.keys():
        left, right = before.get(key), after.get(key)
        if left == right:
            continue
        if left and right and left["sid"] == right["sid"]:
            counts[left["sid"]]["renamed"] += 1
        else:
            if left:
                counts[left["sid"]]["removed"] += 1
            if right:
                counts[right["sid"]]["added"] += 1
    return counts


def _replace_scope(records, before, after):
    # 保持外层容器引用。仅删除原投影中的键；不把预览中的可变列表交给轮询器。
    for key in before.keys() - after.keys():
        del records[key]
    for key, value in after.items():
        if records.get(key) != value:
            records[key] = deepcopy(value)


def _apply_relations(plugin, batch, current, target):
    state = getattr(plugin, "monitor_state", plugin)
    if state is plugin:
        # 旧宿主的主群表直接挂在插件上，不在 monitor_state 的自动快照中。
        batch.snapshot(plugin, ("group_steam_ids",))
    _replace_scope(state.group_steam_ids, current["groups"], target["groups"])
    _replace_scope(plugin.push_groups, current["routes"], target["routes"])
    _replace_scope(plugin.notify_sessions, current["sessions"], target["sessions"])
    for kind, settings in (("monitor", plugin.group_monitor_enabled),
                           ("achievement", plugin.group_achievement_enabled)):
        _replace_scope(settings, current["switches"][kind], target["switches"][kind])

    # 备份只拥有 sid 和 nickname。原绑定未换人时保留本地扩展字段，换人时不转移。
    bindings = plugin._bind_data
    for key in current["bindings"].keys() - target["bindings"].keys():
        del bindings[key]
    for key, record in target["bindings"].items():
        previous = bindings.get(key)
        if previous and previous["sid"] == record["sid"]:
            if previous.get("nickname", "") != record["nickname"]:
                bindings[key] = {**previous, **record}
        else:
            bindings[key] = record.copy()


def _runtime_plan(plugin, report):
    """只消费确认时重算的差异。分发、备注和排序变化不重启主群。"""
    transitions = {}
    groups = set()
    service = getattr(plugin, "_session_service", None)
    for row in report["players"]:
        sid = row["steamid"]
        old, new = row["before"]["primary"], row["after"]["primary"]
        if old == new:
            continue
        transitions[sid] = (old, new)
        for gid in (old, new):
            if gid is None:
                continue
            if service and service.is_busy(gid, sid):
                raise MonitorBackupError("玩家状态正在更新，请稍后重新预览。")
            groups.add(gid)
    for row in report["groups"]:
        before, after = row["before"] or {}, row["after"] or {}
        if row["session_changed"] or before.get("monitor") != after.get("monitor") or not after:
            groups.add(row["group_id"])
    return transitions, groups


def _player_changes(current, target, old, new):
    bindings = _binding_changes(current, target)
    rows = []
    for sid in sorted(old.primary.keys() | new.primary.keys()):
        before, after = old.primary.get(sid), new.primary.get(sid)
        left, right = current["routes"].get(sid), target["routes"].get(sid)
        if before == after and left == right and sid not in bindings:
            continue
        previous, following = set(left or ()), set(right or ())
        rows.append({
            "steamid": sid,
            "before": {"primary": before, "routes": left},
            "after": {"primary": after, "routes": right},
            "added": [gid for gid in right or () if gid not in previous],
            "removed": [gid for gid in left or () if gid not in following],
            "bindings": bindings[sid],
        })
    return rows


def _group_view(payload, index, gid):
    direct, pushed, _ = index.steam_ids_for_group(gid)
    return {
        "registered": gid in payload["groups"], "primary": direct, "push": sorted(pushed),
        "session": gid in payload["sessions"],
        "monitor": payload["switches"]["monitor"].get(gid),
        "achievement": payload["switches"]["achievement"].get(gid),
    }


def _group_changes(current, target, old, new):
    rows = []
    verify = set()
    for gid in sorted(old.members.keys() | new.members.keys()):
        before = _group_view(current, old, gid) if gid in old.members else None
        after = _group_view(target, new, gid) if gid in new.members else None
        changed = current["sessions"].get(gid) != target["sessions"].get(gid)
        if after and after["session"]:
            # 既有账号也可能收到新增玩家，或在恢复默认开关后重新开始投递。
            if (changed or before is None
                    or new.members[gid].items() - old.members[gid].items()
                    or any(before[k] is False and after[k] is not False for k in ("monitor", "achievement"))):
                verify.add(gid)
        if before != after or changed:
            rows.append({"group_id": gid, "before": before, "after": after, "session_changed": changed})
    # 主群重新启用后，共享这次轮询的原分发群也可能重新收到消息。
    for sid, gid in new.primary.items():
        prior = old.primary.get(sid)
        if (current["switches"]["monitor"].get(prior) is False
                and target["switches"]["monitor"].get(gid, True)):
            verify.update(target["routes"].get(sid, ()))
    return rows, verify


def preview_restore(plugin, store, backup_id, *, membership):
    """同步比较已加载状态与重新校验的备份；仅返回可展示字段，非提交凭据。"""
    _, _, report = _review_restore(plugin, store, backup_id, membership)
    return report


def _review_restore(plugin, store, backup_id, membership):
    # 基线、备份摘要与展示差异必须来自同一次读取。
    current = project_monitor_payload(plugin)
    limit = plugin.max_group_size
    backup = store.load(backup_id, max_group_size=limit)
    target = backup["payload"]
    old = MonitorGroups(monitor_payload_state(current, limit))
    state = monitor_payload_state(target, limit)
    new = MonitorGroups(state)
    _check_scope(plugin, current, target, old, new)
    groups, verify = _group_changes(current, target, old, new)

    # 仅接受 promotion_membership 返回的完整账号目录。字符串包含关系不是群归属证据。
    if not isinstance(membership, dict) or any(
        not isinstance(ids, (set, frozenset)) or not all(isinstance(gid, str) for gid in ids)
        for ids in membership.values()
    ):
        raise MonitorBackupError("群目录数据无效，请刷新后重新预览。")
    issues = build_monitor_health(state, membership)["issues"]
    for issue in issues:
        if issue["group_id"] not in verify:
            continue
        if issue["code"] == "directory_unknown":
            raise MonitorBackupError("新增或变更的投递账号目录未知，请刷新群目录后重新预览。")
        if issue["code"] == "left_group":
            raise MonitorBackupError("新增或变更的投递账号已不在目标群，请先核对群归属。")

    players = _player_changes(current, target, old, new)
    primary_changes = [row for row in players if row["before"]["primary"] != row["after"]["primary"]]
    report = {
        "changed": bool(players or groups),
        "players": players, "groups": groups, "issues": issues,
        "high_impact": {
            "removed_groups": sum(row["after"] is None for row in groups),
            "stopped": sum(row["after"]["primary"] is None for row in players),
            "switched": sum(row["before"]["primary"] is not None and row["after"]["primary"] is not None
                            for row in primary_changes),
            "removed_routes": sum(len(row["removed"]) for row in players),
            "removed_bindings": sum(row["bindings"]["removed"] for row in players),
            "changed_sessions": sum(row["session_changed"] for row in groups),
        },
    }
    return current, backup, report


@dataclass(frozen=True, repr=False)
class _Revision:
    backup_digest: str
    baseline: str
    report_digest: bytes
    limit: int


@dataclass(frozen=True, repr=False)
class _Review:
    """仅供本次同步操作使用。凭据和响应中不保留原始关系。"""
    revision: _Revision
    current: dict
    target: dict
    report: dict


@dataclass(frozen=True, repr=False)
class _Ticket:
    backup_id: str
    token_digest: bytes
    expires_at: float
    revision: object


_INVALID_TICKET = "恢复预览无效或已过期，请重新预览。"


def _require_identity(username):
    if not isinstance(username, str) or not username.strip():
        raise MonitorBackupError("请先登录 AstrBot 管理后台。")


class ConfirmationTickets:
    """每个插件实例独立持有。username 只取 Dashboard 身份，membership 每次由调用方刷新。"""

    TTL_SECONDS = 180
    MAX_PENDING = 64

    def __init__(self, *, clock=time.monotonic):
        self._clock = clock
        self._pending = {}
        self._lock = Lock()

    def issue(self, username, backup_id, revision, report):
        _require_identity(username)
        with self._lock:
            now = self._clock()
            self._pending = {key: item for key, item in self._pending.items()
                             if item.expires_at > now and key != username}
            if not report["changed"]:
                return {"preview": report, "token": None, "expires_in": 0}
            if len(self._pending) >= self.MAX_PENDING:
                raise MonitorBackupError("待确认的恢复预览过多，请稍后重新预览。")
            token = secrets.token_hex(32)
            self._pending[username] = _Ticket(
                backup_id, hashlib.sha256(token.encode("ascii")).digest(), now + self.TTL_SECONDS, revision,
            )
        return {"preview": report, "token": token, "expires_in": self.TTL_SECONDS}

    def take(self, username, backup_id, token):
        _require_identity(username)
        if not isinstance(backup_id, str) or not isinstance(token, str) or len(token) != 64 or not token.isascii():
            raise MonitorBackupError(_INVALID_TICKET)
        digest = hashlib.sha256(token.encode("ascii")).digest()
        with self._lock:
            ticket = self._pending.get(username)
            if (ticket is None or ticket.backup_id != backup_id
                    or not secrets.compare_digest(ticket.token_digest, digest)):
                raise MonitorBackupError(_INVALID_TICKET)
            del self._pending[username]
            if self._clock() >= ticket.expires_at:
                raise MonitorBackupError(_INVALID_TICKET)
            return ticket

class RestoreConfirmations(ConfirmationTickets):
    def __init__(self, plugin, store, *, clock=time.monotonic):
        super().__init__(clock=clock)
        self._plugin = plugin
        self._store = store

    def _inspect(self, backup_id, membership):
        current, backup, report = _review_restore(self._plugin, self._store, backup_id, membership)
        limit = self._plugin.max_group_size
        # 目录变化可能只改变健康提示；反之，备注变化可能不改变脱敏后的计数。
        shown = json.dumps(report, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        revision = _Revision(backup["sha256"], payload_digest(current, max_group_size=limit),
                             hashlib.sha256(shown).digest(), limit)
        return _Review(revision, current, backup["payload"], report)

    def preview(self, backup_id, *, username, membership):
        """只保留每个管理身份最新一份有效预览；无净变化时撤销旧凭据且不签发。"""
        _require_identity(username)
        review = self._inspect(backup_id, membership)
        return self.issue(username, backup_id, review.revision, review.report)

    def cancel(self, backup_id, *, username, token):
        """取消仅作废当前凭据，不读备份或目录。"""
        self.take(username, backup_id, token)

    def consume(self, backup_id, *, username, token, confirmed, membership):
        """同步核销并重新验证；只返回复核后的展示差异，不执行写入。"""
        review, _ = self._consume_verified(backup_id, username, token, confirmed, membership)
        return review.report

    def _consume_verified(self, backup_id, username, token, confirmed, membership):
        if confirmed is not True:
            raise MonitorBackupError("请明确确认恢复操作。")
        # 先核销再读取：并发重复确认、读取失败或冲突后均须重新预览。
        ticket = self.take(username, backup_id, token)
        review = self._inspect(backup_id, membership)
        if self._clock() >= ticket.expires_at:
            raise MonitorBackupError(_INVALID_TICKET)
        if review.revision != ticket.revision:
            raise MonitorBackupError("备份、监控关系或预览结果已变化，请重新预览。")
        return review, ticket.expires_at

    def prepare(self, backup_id, *, username, token, confirmed, membership):
        """从一次明确确认直接进入保护步骤，不接受客户端传入的快照或已核销凭据。"""
        review, saved, _ = self._prepare_verified(backup_id, username, token, confirmed, membership)
        return {"preview": review.report, "before_backup": saved}

    def _prepare_verified(self, backup_id, username, token, confirmed, membership):
        review, expires_at = self._consume_verified(backup_id, username, token, confirmed, membership)
        if not review.report["changed"] or review.current == review.target:
            raise MonitorBackupError("监控关系没有变化，无需恢复。")
        limit = review.revision.limit
        self._store.verify_baseline(self._plugin, review.current)
        saved = self._store.create(review.current, max_group_size=limit, source="protection")
        # create 已在临时位置逐字节回读；这里再从正式标识加载，确认后续仍可独立使用。
        restored = self._store.load(saved["id"], max_group_size=limit)
        if saved["id"] == backup_id or restored["payload"] != review.current:
            raise MonitorBackupError("恢复前备份回读不一致，已中止恢复，请检查备份。")

        # 存储期间发生漂移时保留已发布的保护副本，不自动重试或回写监控数据。
        if self._plugin.max_group_size != limit or project_monitor_payload(self._plugin) != review.current:
            raise MonitorBackupError("保存恢复前备份期间监控状态已变化，请重新预览。")
        self._store.verify_baseline(self._plugin, review.current)
        # 新纳入范围的账号或投递记录可能同时在内存和磁盘变更，不在旧快照投影中。
        _check_scope(self._plugin, review.current, review.target,
                     MonitorGroups(monitor_payload_state(review.current, limit)),
                     MonitorGroups(monitor_payload_state(review.target, limit)))
        return review, saved, expires_at

    def commit(self, backup_id, *, username, token, confirmed, membership):
        """单次确认直接执行保护和关系提交，不接受页面回传的差异或目标。"""
        review, saved, expires_at = self._prepare_verified(backup_id, username, token, confirmed, membership)
        plugin = self._plugin
        # 保护副本落盘期间原备份可能被替换。复核后至批次提交全程同步。
        latest = self._store.load(backup_id, max_group_size=review.revision.limit)
        if latest["sha256"] != review.revision.backup_digest:
            raise MonitorBackupError("恢复目标已变化，请重新预览。")
        if self._clock() >= expires_at:
            raise MonitorBackupError(_INVALID_TICKET)
        transitions, groups = _runtime_plan(plugin, review.report)
        admin = getattr(plugin, "monitor_admin", None)
        if admin is None and (hasattr(plugin, "running_groups") or hasattr(plugin, "_session_service")):
            raise MonitorBackupError("监控运行服务尚未就绪，请重载后重新预览。")
        with monitor_batch(plugin) as batch:
            _apply_relations(plugin, batch, review.current, review.target)
            self._store.stage_relations(plugin, review.current, review.target)
            if admin is not None and groups:
                admin.restore_runtime(transitions, groups)

        # 回滚日志已提交。此时读取失败不能报告成已回滚，也不能自动再次应用。
        try:
            actual = project_monitor_payload(plugin)
            if actual != review.target:
                raise MonitorBackupError("监控关系与目标不一致。")
            self._store.verify_baseline(plugin, actual)
        except MonitorBackupError:
            raise MonitorWriteError("恢复批次已提交，但回读核对失败。请刷新检查，勿重复提交。") from None
        return {"preview": review.report, "before_backup": saved}
