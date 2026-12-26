import asyncio
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any, Dict, List, Optional

from ...domain.monitoring import MonitorStateStore
from ...domain.monitoring.notification_policy import normalize_notification_overrides
from ...domain.ranking.push_scopes import build_rank_push_scopes
from ...infrastructure.persistence.monitor_write import monitor_mutation
from ...shared.logging import logger
from ...shared.utils.notify_session import (
    BINDING_CONFLICT, accepts_binding, bound_group_platform, is_sendable_group_session, is_valid_group_id,
)
from .monitor_groups import MonitorGroups


@dataclass(frozen=True)
class GroupMutationResult:
    changed: bool
    message: str = ""


@dataclass(frozen=True)
class GroupRemovalResult(GroupMutationResult):
    promoted: Dict[str, str] = field(default_factory=dict)
    blocked: bool = False


@dataclass(frozen=True)
class AddPlayersResult:
    added: List[str] = field(default_factory=list)
    started: bool = False
    message: str = ""


class MonitorAdminService:
    """管理后台使用的状态查询与修改边界。"""

    def __init__(self, plugin):
        self._plugin = plugin
        self._state: MonitorStateStore = plugin.monitor_state

    @property
    def _batch(self):
        return self._plugin._monitor_batch

    @property
    def groups(self) -> Dict[str, List[str]]:
        return self._state.group_steam_ids

    @property
    def bindings(self) -> Dict[str, Dict[str, str]]:
        return self._plugin._bind_data

    @property
    def max_group_size(self) -> int:
        return self._plugin.max_group_size

    @monitor_mutation
    def set_notification_overrides(self, group_id: str, settings: dict) -> GroupMutationResult:
        """替换单个实际接收群的完整偏好；空对象恢复继承，不创建监控关系。"""
        if not isinstance(group_id, str):
            raise ValueError("通知接收群标识无效。")
        entry = normalize_notification_overrides({group_id: settings}).get(group_id, {})
        plugin = self._plugin
        current = plugin.notification_overrides
        previous = current.get(group_id, {})
        if entry == previous:
            return GroupMutationResult(False)
        if entry:
            self.validate_preferences(group_id, entry, previous)
            current[group_id] = entry
        else:
            current.pop(group_id, None)
        self._batch.save(plugin._save_notification_overrides)
        return GroupMutationResult(True)

    def validate_preferences(self, group_id, entry, previous, *, members=None, subscriptions=None):
        plugin = self._plugin
        if members is None:
            members = MonitorGroups(plugin).members
        if subscriptions is None:
            subscriptions = getattr(plugin, "rank_push_groups", [])
        if group_id not in members and not any(gid == group_id for gid, _ in build_rank_push_scopes(subscriptions)):
            raise ValueError("接收群已不存在，请刷新后重试。")
        for sid, prefs in entry.get("players", {}).items():
            if sid not in members.get(group_id, {}) and prefs != previous.get("players", {}).get(sid):
                raise ValueError("玩家不在该群的接收范围内，请刷新后重试。")

    def _remember_notify_session(self, group_id: str, notify_session: Optional[str] = None) -> None:
        if not notify_session or not is_sendable_group_session(notify_session):
            return
        plugin = self._plugin
        if not hasattr(plugin, "notify_sessions") or plugin.notify_sessions is None:
            plugin.notify_sessions = {}
        if not accepts_binding(plugin, group_id, notify_session):
            raise ValueError(BINDING_CONFLICT)
        if plugin.notify_sessions.get(group_id):
            return
        plugin.notify_sessions[group_id] = notify_session
        self._batch.save(plugin._save_notify_session)

    @monitor_mutation
    def add_player(
        self,
        group_id: str,
        steam_id: str,
        *,
        notify_session: Optional[str] = None,
        primary_index=None,
    ) -> GroupMutationResult:
        if not is_valid_group_id(group_id):
            return GroupMutationResult(False, "invalid group_id")
        if not accepts_binding(self._plugin, group_id, notify_session):
            return GroupMutationResult(False, BINDING_CONFLICT)
        new_group = group_id not in self.groups
        steam_ids = self.groups.setdefault(group_id, [])
        if steam_id in steam_ids:
            return GroupMutationResult(False, "already exists")

        owner = self.primary_group_of(steam_id) if primary_index is None else primary_index.get(steam_id)
        if owner is not None:
            if new_group:
                # Persist empty push-only rows for the same baseline before and after reload.
                self._batch.save(self._plugin._save_group_steam_ids)
            if self._link_route(group_id, steam_id, notify_session):
                return GroupMutationResult(True, "added as push group")
            return GroupMutationResult(False, "already push group")

        if len(steam_ids) >= self.max_group_size:
            return GroupMutationResult(
                False,
                f"group limit reached ({self.max_group_size})",
            )
        steam_ids.append(steam_id)
        if primary_index is not None:
            primary_index[steam_id] = group_id
        self._batch.save(self._plugin._save_group_steam_ids)
        return GroupMutationResult(True, "added as primary monitor")

    @monitor_mutation
    def add_players(
        self,
        group_id: str,
        steam_ids: List[str],
        *,
        bind_qq: Optional[str] = None,
        bind_nickname: Optional[str] = None,
        notify_session: Optional[str] = None,
    ) -> AddPlayersResult:
        if not accepts_binding(self._plugin, group_id, notify_session):
            return AddPlayersResult(message=BINDING_CONFLICT)
        accepted = []
        added = []
        pushed = []
        already = []
        already_pushed = []
        binding_updated = []
        pushed_primary_groups = {}
        limit = self.max_group_size
        owners = MonitorGroups(self._plugin).primary
        for sid in steam_ids:
            result = self.add_player(group_id, sid, notify_session=notify_session, primary_index=owners)
            if result.changed or result.message in ("already exists", "already push group"):
                accepted.append(sid)
            if result.message == "already exists":
                already.append(sid)
                if bind_qq or bind_nickname:
                    binding_updated.append(sid)
                continue
            if result.message == "already push group":
                already_pushed.append(sid)
                pushed_primary_groups[sid] = owners[sid]
                continue
            if result.message == "added as push group":
                pushed.append(sid)
                pushed_primary_groups[sid] = owners[sid]
                continue
            if result.message == "added as primary monitor":
                added.append(sid)
                continue
        # A full group can still accept routes for existing owners later in this batch.
        if accepted and (bind_qq or bind_nickname):
            for sid in accepted:
                self.bind_player(sid, qq=bind_qq, nickname=bind_nickname)
        msg = ""
        if added:
            msg += f"已为本群添加SteamID: {', '.join(added)}\n"
        if pushed:
            push_details = []
            for sid in pushed:
                primary_group = pushed_primary_groups.get(sid)
                suffix = f"（主监控群：{primary_group}）" if primary_group else ""
                push_details.append(f"{sid}{suffix}")
            msg += (
                "以下SteamID已被其他群监控，当前群不会重复监控，已自动设置为分发路由（push_group）："
                f"{', '.join(push_details)}\n"
            )
        if binding_updated:
            msg += f"以下SteamID已在本群监控，备注/绑定已更新：{', '.join(binding_updated)}\n"
        already_plain = [sid for sid in already if sid not in binding_updated]
        if already_plain:
            msg += f"以下SteamID已经在本群监控，无需重复添加：{', '.join(already_plain)}\n"
        if already_pushed:
            push_details = []
            for sid in already_pushed:
                primary_group = pushed_primary_groups.get(sid)
                suffix = f"（主监控群：{primary_group}）" if primary_group else ""
                push_details.append(f"{sid}{suffix}")
            msg += f"以下SteamID已经是本群的分发路由（push_group），无需重复添加：{', '.join(push_details)}\n"
        unhandled = len(steam_ids) - len(added) - len(pushed) - len(already) - len(already_pushed)
        if unhandled:
            msg += f"本群监控组人数已达上限（{limit}人），部分ID未添加。\n"
        started = False
        if added and self._plugin.monitor_control.ensure_running(group_id, notify_session=notify_session):
            started = True
            msg += "监控已自动启动。\n"
        return AddPlayersResult(
            added=added,
            started=started,
            message=msg.strip() if msg else "未添加任何SteamID。",
        )

    def primary_group_of(self, steam_id: str) -> Optional[str]:
        return next(
            (group_id for group_id, steam_ids in self.groups.items() if steam_id in steam_ids),
            None,
        )

    @monitor_mutation
    def bind_player(self, steam_id: str, qq: Optional[str] = None, nickname: Optional[str] = None) -> bool:
        if not qq and not nickname:
            return False
        bindings = self.bindings
        if qq:
            self.set_binding(qq, str(steam_id), nickname or "*")
            return True
        else:
            matched = False
            for key, info in list(bindings.items()):
                if str(info.get("sid")) == str(steam_id):
                    bindings[key]["nickname"] = nickname
                    matched = True
            if not matched:
                bindings[f"__remark:{steam_id}"] = {"sid": str(steam_id), "nickname": nickname}
        self._batch.save(self._plugin._save_bind_data)
        return True

    def _promotion_error(self, gid, session, final_size, membership):
        """Only a successful directory read for the bound account proves absence."""
        if not getattr(self._plugin, "group_monitor_enabled", {}).get(gid, True):
            return f"群 {gid} 已关闭监控"
        if final_size > self.max_group_size:
            return f"群 {gid} 将超过监控上限 {self.max_group_size}"
        platform = bound_group_platform(session, gid)
        if not platform:
            return f"群 {gid} 缺少有效推送会话，请先在该群执行 /steam on"
        joined = (membership or {}).get(platform)
        if joined is not None and gid not in joined:
            return f"机器人已不在群 {gid}，请刷新群列表"
        return None

    def plan_successors(self, preferred, removals, additions, sessions, *, role="all", membership=None):
        """Plan the final graph before even the first route is changed."""
        plugin = self._plugin
        plan = {}
        sizes = {gid: len(ids) for gid, ids in self.groups.items()}
        candidates = {}
        owners = MonitorGroups(plugin).primary if len(removals) > 1 else None
        for sid, removed in removals.items():
            old = owners.get(sid) if owners is not None else self.primary_group_of(sid)
            if sid not in preferred and (role == "push" or old not in removed):
                continue
            if not old:
                raise ValueError(f"{sid} 没有主监控群，请刷新")
            service = getattr(plugin, "_session_service", None)
            if service and service.is_busy(old, sid):
                raise ValueError(f"{sid} 正在更新状态，请稍后重试")
            remaining = [g for g in plugin.push_groups.get(sid, ())
                         if g != old and (role == "primary" or g not in removed)]
            remaining.extend(g for g, edit in additions.items() if sid in edit["add_only"])
            if sid in preferred and preferred[sid] not in remaining:
                raise ValueError(f"{sid} 的指定主群不在剩余分发群或新增群中")
            sizes[old] -= 1
            if remaining:
                candidates[sid] = remaining

        # Release outgoing slots before reserving explicit choices (including swaps).
        for sid, target in preferred.items():
            sizes[target] = sizes.get(target, 0) + 1
            error = self._promotion_error(target, sessions.get(target), sizes[target], membership)
            if error:
                raise ValueError(error)
            plan[sid] = target

        running = getattr(plugin, "running_groups", set())
        eligible = {}
        for sid, targets in candidates.items():
            if sid in plan:
                continue
            choices = [gid for gid in targets if not self._promotion_error(
                gid, sessions.get(gid), sizes.get(gid, 0) + 1, membership
            )]
            eligible[sid] = sorted(choices, key=lambda gid: gid not in running)
        # Reserve explicit choices. Find shortest augmenting paths through
        # automatic assignments only, preserving running/route order on ties.
        assigned = {}
        for sid in sorted(eligible, key=lambda key: len(eligible[key])):
            queue = [sid]
            parents = {}
            for player in queue:
                for gid in eligible[player]:
                    if gid in parents:
                        continue
                    parents[gid] = player
                    occupants = assigned.setdefault(gid, [])
                    if sizes.get(gid, 0) + len(occupants) < self.max_group_size:
                        break
                    queue.extend(occupants)
                else:
                    continue
                while True:
                    player = parents[gid]
                    assigned[gid].append(player)
                    previous = plan.get(player)
                    plan[player] = gid
                    if previous is None:
                        break
                    assigned[previous].remove(player)
                    gid = previous
                break
            else:
                raise ValueError(f"{sid} 没有可晋升的主监控群，请检查监控开关、群容量、会话及入群状态")
        return plan

    @monitor_mutation
    def remove_players_from_groups(
        self, group_ids, steam_ids, *, role="all", per_player=None, successors=None,
        keep_old_by_player=None, membership=None,
    ):
        """Remove selected routes first, so only surviving groups can be promoted."""
        counts = {gid: {"removed": 0, "skipped": 0} for gid in group_ids}
        steam_ids = list(dict.fromkeys(steam_ids))
        if successors is None:
            removals = per_player if per_player is not None else {sid: counts for sid in steam_ids}
            successors = self.plan_successors(
                {}, removals, {}, self._plugin.notify_sessions, role=role, membership=membership
            )
        promoted = {}
        primaries = {}
        # A group may own one player and relay another. Remove all selected
        # routes before evaluating whether an emptied owner still needs its session.
        for sid in steam_ids:
            primary = self.primary_group_of(sid)
            for gid in (per_player[sid] if per_player is not None else counts):
                if (role == "primary" and gid != primary) or (role == "push" and gid == primary):
                    counts[gid]["skipped"] += 1
                    continue
                if gid == primary:
                    primaries[sid] = gid
                    continue
                result = self._remove_player(gid, sid, None)
                counts[gid]["removed" if result.changed else "skipped"] += 1
        # An explicit removal wins by default for older clients. The per-player
        # switch can also retain an old group after automatic promotion.
        policies = keep_old_by_player or {}
        for sid, new in successors.items():
            keep = policies.get(sid, sid not in primaries)
            if sid not in primaries or keep:
                primaries.pop(sid, None)
                old = self.primary_group_of(sid)
                self._transfer_primary(old, new, sid, keep_old=keep)
                if not keep:
                    counts.setdefault(old, {"removed": 0, "skipped": 0})["removed"] += 1
                self._retire_empty(old, retain_record=True)
                promoted[sid] = new
        if promoted:
            self._batch.save(self._plugin._save_group_steam_ids)
            self._batch.save(self._plugin._save_push_groups)
            self._batch.save(self._plugin._save_persistent_data, force=True)
        for sid, gid in primaries.items():
            result = self._remove_player(gid, sid, successors.get(sid))
            counts[gid]["removed" if result.changed else "skipped"] += 1
            successor = self.primary_group_of(sid)
            if result.changed and successor:
                promoted[sid] = successor
        return counts, promoted

    @monitor_mutation
    def remove_player(self, group_id: str, steam_id: str, *, successor=None, membership=None) -> GroupMutationResult:
        if self.primary_group_of(steam_id) == group_id and self._plugin.push_groups.get(steam_id):
            try:
                plan = self.plan_successors(
                    {steam_id: successor} if successor else {}, {steam_id: [group_id]}, {},
                    self._plugin.notify_sessions, membership=membership,
                )
            except ValueError as exc:
                return GroupMutationResult(False, f"{exc}。未删除原监控。")
            successor = plan.get(steam_id)
        return self._remove_player(group_id, steam_id, successor)

    def _remove_player(self, group_id, steam_id, successor):
        """删除当前群关系：分发群只移除自身路由，主群删除时若有分发路由则晋升其一为新主群。"""
        push_groups = getattr(self._plugin, "push_groups", {}) or {}
        direct_owner = self.primary_group_of(steam_id)

        # 场景1: 删除分发路由群 - 仅移除自身路由，保留主群监控
        targets = push_groups.get(steam_id, [])
        if str(group_id) != str(direct_owner):
            if str(group_id) not in {str(target) for target in targets}:
                return GroupMutationResult(False, "player not found")
            targets[:] = [target for target in targets if str(target) != str(group_id)]
            if not targets:
                push_groups.pop(steam_id, None)
            self._batch.save(self._plugin._save_push_groups)
            return GroupMutationResult(True, "removed push route")

        # 场景2: 删除主群监控 - 检查是否需要状态晋升
        if targets:
            # 存在分发路由群，执行状态晋升
            if successor not in targets:
                raise ValueError("主监控群变更计划已失效")
            new_primary = successor
            logger.info(f"[状态晋升] SteamID {steam_id} 主群 {group_id} 删除，晋升 {new_primary} 为新主群")
            
            self._transfer_primary(group_id, new_primary, steam_id, keep_old=False)
            self._retire_empty(group_id)
            # 持久化（状态迁移与清理已发生，强制落盘避免异常退出前丢失）
            self._batch.save(self._plugin._save_group_steam_ids)
            self._batch.save(self._plugin._save_push_groups)
            self._batch.save(self._plugin._save_persistent_data, force=True)
            
            return GroupMutationResult(
                True,
                f"removed primary monitor, promoted {new_primary} as new primary"
            )
        
        # 场景3: 无分发路由群 - 完全删除
        for owner, owner_ids in list(self.groups.items()):
            if steam_id not in owner_ids:
                continue
            self.groups[owner] = [sid for sid in owner_ids if sid != steam_id]
            self._retire_empty(owner)
        push_groups.pop(steam_id, None)
        self._batch.save(self._plugin._save_group_steam_ids)
        self._batch.save(self._plugin._save_push_groups)
        self._discard_player_runtime(steam_id)
        self._remove_bindings(steam_id)
        return GroupMutationResult(True, "removed primary monitor and all push routes")
    
    @monitor_mutation
    def promote_players(self, target, expected, *, target_session=None, keep_old=True, membership=None):
        """Validate the whole selection before changing any ownership."""
        plugin = self._plugin
        changes = {}
        routes = getattr(plugin, "push_groups", {})
        for sid, old in expected.items():
            if self.primary_group_of(sid) != old:
                raise ValueError(f"{sid} 的主监控群已变化，请刷新后重选")
            if old == target:
                continue
            if not target_session and target not in routes.get(sid, ()):
                raise ValueError("请从机器人已加入的群列表选择目标群")
            changes[sid] = old
        if not changes:
            return changes
        sessions = getattr(plugin, "notify_sessions", {})
        if not accepts_binding(plugin, target, target_session):
            raise ValueError("目标群已绑定其他会话")
        self.plan_successors(
            dict.fromkeys(changes, target), {sid: [] for sid in changes},
            {target: {"add_only": set(changes)}} if target_session else {},
            {**sessions, target: target_session or sessions.get(target)}, membership=membership,
        )
        if keep_old:
            for gid in set(changes.values()):
                session = sessions.get(gid)
                if not bound_group_platform(session, gid):
                    raise ValueError(f"群 {gid} 缺少有效推送会话，请先在群内执行 /steam on")
        if target_session and not sessions.get(target):
            self._remember_notify_session(target, target_session)
        for sid, old in changes.items():
            self._transfer_primary(old, target, sid, keep_old=keep_old)
            self._retire_empty(old, retain_record=True)
        self._batch.save(plugin._save_group_steam_ids)
        self._batch.save(plugin._save_push_groups)
        self._batch.save(plugin._save_persistent_data, force=True)
        return changes

    def _transfer_primary(self, old, new, sid, *, keep_old):
        """Shared ownership change for automatic promotion and explicit swaps."""
        plugin = self._plugin
        # A verified joined group can become primary directly. Do not persist
        # a temporary push route or start a second poll for the same player.
        routes = plugin.push_groups.setdefault(sid, [])
        self.groups.setdefault(new, []).append(sid)
        self.groups[old] = [player for player in self.groups[old] if player != sid]
        routes[:] = list(dict.fromkeys(g for g in routes if g != new and (keep_old or g != old)))
        if keep_old and old not in routes:
            routes.append(old)
        if not routes:
            plugin.push_groups.pop(sid, None)
        self._migrate_state_data(old, new, sid)
        if getattr(plugin, "API_KEY", None):
            plugin.running_groups.add(new)

    def _retire_empty(self, gid, *, retain_record=False):
        if self.groups[gid]:
            return
        plugin = self._plugin
        getattr(plugin, "running_groups", set()).discard(gid)
        if retain_record or self._has_push_target(gid):
            return
        del self.groups[gid]
        getattr(plugin, "group_monitor_enabled", {}).pop(gid, None)
        getattr(plugin, "notify_sessions", {}).pop(gid, None)
        self._batch.save(plugin._save_notify_session)
        self._batch.save(plugin._save_group_switches)

    def _has_push_target(self, group_id):
        return any(str(target) == str(group_id)
                   for targets in (getattr(self._plugin, "push_groups", {}) or {}).values()
                   for target in targets)

    def pollable_groups(self, candidates):
        """重载与恢复使用同一规则：空群及纯分发群不独立轮询。"""
        plugin = self._plugin
        if not getattr(plugin, "API_KEY", None):
            return set()
        return {
            gid for gid in candidates
            if self.groups.get(gid) and plugin.group_monitor_enabled.get(gid, True)
            and plugin.notify_sessions.get(gid)
        }

    def restore_runtime(self, transitions, affected_groups):
        """关系已替换，按最终主群迁移现有状态；不重放增删或创建新游戏会话。"""
        plugin = self._plugin
        batch = self._batch
        active = self.pollable_groups(affected_groups)
        for sid, (old, new) in transitions.items():
            if old is None:
                continue
            if new is None:
                self._discard_player_runtime(sid)
            else:
                self._migrate_state_data(old, new, sid, restart_achievement=new in active)
                batch.save(plugin._save_persistent_data, force=True)

        # 先迁走玩家及其待发消息，再停旧群；纯分发群不产生轮询。
        for gid in affected_groups - active:
            plugin.monitor_control.stop_runtime(gid)
        plugin.running_groups.update(active)

    def _discard_player_runtime(self, steam_id):
        self._batch.after_commit.append(partial(getattr(self._plugin, "_player_poll", {}).pop, steam_id, None))
        self._plugin.session_service.discard_player(steam_id)
        self._clear_runtime_state(steam_id)
        self._batch.after_commit.append(partial(self._forget_owned_games, steam_id))

    def _migrate_state_data(self, old_group: str, new_group: str, steam_id: str, *,
                            restart_achievement=True) -> None:
        """迁移状态数据从原主群到新主群。"""
        state = self._state
        
        # 迁移玩家状态（迁移后删除原主群残留，避免幽灵状态被持续写盘）
        if old_group in state.group_last_states and steam_id in state.group_last_states[old_group]:
            old_state = state.group_last_states[old_group].pop(steam_id)
            if not state.group_last_states[old_group]:
                state.group_last_states.pop(old_group, None)
            state.group_last_states.setdefault(new_group, {})[steam_id] = old_state
            logger.info(f"[状态晋升] 迁移 group_last_states: {old_group}[{steam_id}] -> {new_group}[{steam_id}]")
        
        # 迁移退出时间（迁移后删除原主群残留）
        if old_group in state.group_last_quit_times and steam_id in state.group_last_quit_times[old_group]:
            quit_times = state.group_last_quit_times[old_group].pop(steam_id)
            if not state.group_last_quit_times[old_group]:
                state.group_last_quit_times.pop(old_group, None)
            state.group_last_quit_times.setdefault(new_group, {})[steam_id] = quit_times
            logger.info(f"[状态晋升] 迁移 group_last_quit_times: {old_group}[{steam_id}] -> {new_group}[{steam_id}]")
        
        # 迁移轮询时间（迁移后删除原主群残留）
        if old_group in state.next_poll_time and steam_id in state.next_poll_time[old_group]:
            poll_time = state.next_poll_time[old_group].pop(steam_id)
            if not state.next_poll_time[old_group]:
                state.next_poll_time.pop(old_group, None)
            state.next_poll_time.setdefault(new_group, {})[steam_id] = poll_time
            logger.info(f"[状态晋升] 迁移 next_poll_time: {old_group}[{steam_id}] -> {new_group}[{steam_id}]")

        plugin = self._plugin
        old_key, new_key = (old_group, steam_id), (new_group, steam_id)
        session = state.playing_sessions.pop(old_key, None)
        if session is not None:
            state.playing_sessions[new_key] = replace(session, group_id=new_group)
        meta = getattr(plugin, "_session_meta", {})
        if old_key in meta:
            meta[new_key] = meta.pop(old_key)
        pending = state.group_pending_logs.get(old_group, {})
        if steam_id in pending:
            state.group_pending_logs.setdefault(new_group, {})[steam_id] = pending.pop(steam_id)
        queue = state.pending_end_notifications
        for item in list(queue.get(old_group, [])):
            if str(item.get("sid")) == steam_id:
                queue[old_group].remove(item)
                queue.setdefault(new_group, []).append(item)
        # A running coroutine captures its original group. Re-keying it alone
        # would keep comparing achievements against the wrong snapshot.
        snapshots = getattr(plugin, "achievement_snapshots", {})
        tasks = getattr(plugin, "achievement_poll_tasks", {})
        for key in set(snapshots) | set(tasks):
            if key[:2] != old_key:
                continue
            new_task_key = (*new_key, key[2])
            if key in snapshots:
                snapshots[new_task_key] = snapshots.pop(key)
            task = tasks.pop(key, None)
            if task and not task.done():
                callback = partial(self._restart_achievement, task, new_task_key) if restart_achievement else task.cancel
                self._batch.after_commit.append(callback)

    def _restart_achievement(self, task, key):
        plugin = self._plugin
        task.cancel()
        info = getattr(plugin, "_session_meta", {}).get(key[:2], {})
        plugin.achievement_poll_tasks[key] = asyncio.create_task(plugin.achievement_periodic_check(
            *key, info.get("player_name") or key[1], info.get("game_name") or "未知游戏"
        ))

    def _clear_runtime_state(self, steam_id: str) -> None:
        state = self._state
        for mapping_name in (
            "group_last_states",
            "group_last_quit_times",
            "next_poll_time",
        ):
            mapping = getattr(state, mapping_name, {})
            for group_id in list(mapping):
                mapping[group_id].pop(steam_id, None)
                if not mapping[group_id]:
                    mapping.pop(group_id, None)
        mapping = getattr(state, "group_pending_logs", {})
        for group_id in list(mapping):
            mapping[group_id].pop(steam_id, None)
            if not mapping[group_id]:
                mapping.pop(group_id, None)
        pending = getattr(state, "pending_end_notifications", {})
        for group_id in list(pending):
            pending[group_id] = [item for item in pending[group_id] if str(item.get("sid", item.get("steamid", ""))) != steam_id]
            if not pending[group_id]:
                pending.pop(group_id, None)
        self._forget_presence(steam_id)
        for attr in ("achievement_poll_tasks", "achievement_snapshots", "achievement_fail_count"):
            cache = getattr(self._plugin, attr, {})
            for key in list(cache):
                if len(key) >= 2 and str(key[1]) == steam_id:
                    value = cache.pop(key, None)
                    if attr == "achievement_poll_tasks" and value:
                        self._batch.after_commit.append(value.cancel)
        self._batch.save(self._plugin._save_persistent_data, force=True)

    def _forget_presence(self, steam_id=None):
        """清理共享 Presence；运行时可能只提供 PR74 的独立字典而无 tracker mixin。"""
        plugin = self._plugin
        clear_presence = getattr(plugin, "_clear_presence_tracking", None)
        if clear_presence is not None:
            if steam_id is None:
                clear_presence()
            else:
                clear_presence(steam_id)
            return
        for name in ("_presence_online_since", "_presence_pending_offline", "_presence_settled_offline_at"):
            mapping = getattr(plugin, name, None)
            if mapping is None:
                continue
            if steam_id is None:
                mapping.clear()
            else:
                mapping.pop(str(steam_id), None)

    def _remove_bindings(self, steam_id: str) -> None:
        bindings = getattr(self._plugin, "_bind_data", {})
        removed = [qq for qq, info in bindings.items() if str(info.get("sid")) == steam_id]
        for qq in removed:
            del bindings[qq]
        if removed:
            self._batch.save(self._plugin._save_bind_data)

    # ========== 游戏库快照联动清理（新入库播报） ==========

    def _forget_owned_games(self, steam_id: str) -> None:
        service = getattr(self._plugin, "owned_games", None)
        if service is not None:
            service.forget_and_flush(steam_id)

    def _prune_owned_games(self) -> None:
        service = getattr(self._plugin, "owned_games", None)
        if service is not None:
            service.prune_orphans()

    def _clear_owned_games(self) -> None:
        service = getattr(self._plugin, "owned_games", None)
        if service is not None:
            service.clear_and_flush()

    @monitor_mutation
    def add_group(self, group_id: str) -> GroupMutationResult:
        if not is_valid_group_id(group_id):
            return GroupMutationResult(False, "invalid group_id")
        if group_id in self.groups:
            return GroupMutationResult(False, "already exists")
        self.groups[group_id] = []
        self._batch.save(self._plugin._save_group_steam_ids)
        return GroupMutationResult(True)

    @monitor_mutation
    def edit_push_routes(self, owners, edits, sessions):
        """Validate a snapshot, then update only explicitly edited distribution edges."""
        plugin = self._plugin
        routes = plugin.push_groups
        current_owners = MonitorGroups(plugin).primary
        for sid, owner in owners.items():
            if current_owners.get(sid) != owner:
                raise ValueError(f"{sid} 主监控群已变化，请刷新后重选")
        additions, removals = [], []
        for gid, edit in edits.items():
            # Sparse fill: never expand the selected pairs to all players × all groups.
            candidates = edit.get("add_only", owners)
            eligible = {sid for sid in candidates if owners[sid] != gid}
            current = {sid for sid in eligible if gid in routes.get(sid, ())}
            if "add_only" not in edit and current != set(edit["previous"]):
                raise ValueError(f"群 {gid} 分发关系已变化，请刷新后重选")
            if edit["enabled"]:
                if not eligible - current:
                    continue
                session = sessions.get(gid)
                if (not bound_group_platform(session, gid)
                        or not accepts_binding(plugin, gid, session)):
                    raise ValueError(f"群 {gid} 未加入或会话冲突，请刷新群列表")
                additions.extend((gid, sid) for sid in eligible - current)
            else:
                removals.extend((gid, sid) for sid in current)

        # No await between validation and mutation. Reuse the single-route
        # operations without writing the whole routing table for every player.
        for gid, sid in additions:
            self._link_route(gid, sid, None, persist=False)
        for gid, sid in removals:
            self.remove_push_route(gid, sid, persist=False)
        bindings = {gid: sessions[gid] for gid, _ in additions if not plugin.notify_sessions.get(gid)}
        if bindings:
            plugin.notify_sessions.update(bindings)
            self._batch.save(plugin._save_notify_session)
        if additions or removals:
            self._batch.save(plugin._save_push_groups)
        return len(additions), len(removals)

    def _link_route(self, group_id, steam_id, notify_session, *, persist=True):
        """Shared by automatic cross-group routing and explicit push_group."""
        push_groups = getattr(self._plugin, "push_groups", None)
        if push_groups is None:
            push_groups = self._plugin.push_groups = {}
        targets = push_groups.setdefault(steam_id, [])
        already = group_id in targets
        if not already:
            targets.append(group_id)
            if persist:
                self._batch.save(self._plugin._save_push_groups)
        self._remember_notify_session(group_id, notify_session)
        return not already

    @monitor_mutation
    def add_push_route(
        self,
        group_id: str,
        steam_id: str,
        *,
        notify_session: Optional[str] = None,
        persist: bool = True,
    ) -> GroupMutationResult:
        if not is_valid_group_id(group_id):
            return GroupMutationResult(False, "请在群聊中使用该命令，私聊无法设置联动推送。")
        if not str(steam_id).isdigit() or len(str(steam_id)) != 17:
            return GroupMutationResult(False, "SteamID无效（需为64位数字串，17位）")
        if not accepts_binding(self._plugin, group_id, notify_session):
            return GroupMutationResult(False, BINDING_CONFLICT)
        owner = self.primary_group_of(steam_id)
        if owner == group_id:
            return GroupMutationResult(False, "本群已是主监控群，无需重复分发。")
        if owner is None:
            return GroupMutationResult(False, "未找到已轮询该SteamID的主群，请先在任一群添加并开启监控。")
        if not self._link_route(group_id, steam_id, notify_session, persist=persist):
            return GroupMutationResult(False, "本群已在该SteamID的推送组中。")
        return GroupMutationResult(True, f"本群已加入SteamID {steam_id} 的联动推送组。")

    @monitor_mutation
    def remove_push_route(
        self,
        group_id: str,
        steam_id: str,
        *,
        explicit_target: bool = False,
        persist: bool = True,
    ) -> GroupMutationResult:
        if not str(steam_id).isdigit() or len(str(steam_id)) != 17:
            return GroupMutationResult(False, "SteamID无效（需为64位数字串，17位）")
        push_groups = getattr(self._plugin, "push_groups", {}) or {}
        targets = push_groups.get(steam_id, [])
        if group_id not in targets:
            return GroupMutationResult(False, f"群 {group_id} 未在 SteamID {steam_id} 的推送组中。")
        targets.remove(group_id)
        if not targets:
            push_groups.pop(steam_id, None)
        if persist:
            self._batch.save(self._plugin._save_push_groups)
        if explicit_target:
            return GroupMutationResult(True, f"已从 SteamID {steam_id} 的联动推送组中移除群 {group_id}。")
        return GroupMutationResult(True, f"本群已从 SteamID {steam_id} 的联动推送组移除。")

    @monitor_mutation
    def remove_group(self, group_id: str, *, membership=None) -> GroupRemovalResult:
        """Validate the whole group, transfer surviving subscriptions, then clean up once."""
        plugin = self._plugin
        push_groups = getattr(plugin, "push_groups", {}) or {}
        routed_sids = [
            sid for sid, targets in push_groups.items()
            if any(str(target) == group_id for target in targets)
        ]
        if group_id not in self.groups and not routed_sids:
            return GroupRemovalResult(False, f"群聊 {group_id} 未绑定任何SteamID，无需清理。")

        removals = {sid: [group_id] for sid in self.groups.get(group_id, [])}
        removed_sids = {str(sid) for sid in removals} | {str(sid) for sid in routed_sids}
        try:
            promoted = self.plan_successors(
                {}, removals, {}, getattr(plugin, "notify_sessions", {}), membership=membership
            )
        except ValueError as exc:
            return GroupRemovalResult(False, f"{exc}。未删除群聊 {group_id}。", blocked=True)

        for sid, target in promoted.items():
            self._transfer_primary(group_id, target, sid, keep_old=False)
        # The group may also receive notifications from unrelated owners.
        for sid in routed_sids:
            targets = [target for target in push_groups.get(sid, []) if str(target) != str(group_id)]
            if targets:
                push_groups[sid] = targets
            else:
                push_groups.pop(sid, None)

        self.groups.pop(group_id, None)
        self._state.group_last_states.pop(group_id, None)
        self._state.group_last_quit_times.pop(group_id, None)
        self._state.group_pending_logs.pop(group_id, None)
        self._state.pending_end_notifications.pop(group_id, None)
        plugin.session_service.discard_group(group_id)
        self._state.group_recent_games.pop(group_id, None)
        self._state.next_poll_time.pop(group_id, None)
        getattr(plugin, "running_groups", set()).discard(group_id)
        getattr(plugin, "group_monitor_enabled", {}).pop(group_id, None)
        getattr(plugin, "group_achievement_enabled", {}).pop(group_id, None)
        getattr(plugin, "notify_sessions", {}).pop(group_id, None)
        tasks = getattr(plugin, "achievement_poll_tasks", {})
        for key in [item for item in list(tasks.keys()) if item[0] == group_id]:
            task = tasks.pop(key, None)
            if task:
                self._batch.after_commit.append(task.cancel)
        snapshots = getattr(plugin, "achievement_snapshots", {})
        for key in [item for item in list(snapshots.keys()) if item[0] == group_id]:
            snapshots.pop(key, None)
        remaining_sids = {
            str(sid) for ids in self.groups.values() for sid in ids
        }
        for sid in removed_sids - remaining_sids:
            self._batch.after_commit.append(partial(getattr(plugin, "_player_poll", {}).pop, sid, None))
            # 提交成功后再清理跨群共享的 Presence，回滚时保持原状态。
            self._batch.after_commit.append(partial(self._forget_presence, sid))
        self._batch.save(plugin._save_group_steam_ids)
        self._batch.save(plugin._save_push_groups)
        self._batch.save(plugin._save_notify_session)
        self._batch.save(plugin._save_group_switches)
        self._batch.save(plugin._save_persistent_data, force=True)
        self._batch.after_commit.append(self._prune_owned_games)
        message = f"已清理群聊 {group_id} 的监控和分发关系。"
        if promoted:
            message += f"已转移 {len(promoted)} 名玩家的主监控，保留其他群的订阅和游戏状态。"
        return GroupRemovalResult(True, message, promoted=promoted)

    @monitor_mutation
    def clear_all_ids(self) -> GroupMutationResult:
        plugin = self._plugin
        for task in list(getattr(plugin, "achievement_poll_tasks", {}).values()):
            if task:
                self._batch.after_commit.append(task.cancel)
        getattr(plugin, "achievement_poll_tasks", {}).clear()
        getattr(plugin, "achievement_snapshots", {}).clear()
        getattr(plugin, "achievement_fail_count", {}).clear()
        plugin.group_steam_ids.clear()
        getattr(plugin, "push_groups", {}).clear()
        getattr(plugin, "running_groups", set()).clear()
        getattr(plugin, "group_monitor_enabled", {}).clear()
        getattr(plugin, "group_achievement_enabled", {}).clear()
        self._batch.save(plugin._save_group_switches)
        self._batch.after_commit.append(getattr(plugin, "_player_poll", {}).clear)
        plugin.next_poll_time.clear()
        plugin.group_last_states.clear()
        plugin.group_last_quit_times.clear()
        plugin.group_pending_logs.clear()
        plugin.playing_sessions.clear()
        getattr(plugin, "_session_meta", {}).clear()
        plugin.group_recent_games.clear()
        plugin._pending_end_notifications.clear()
        self._forget_presence()
        getattr(plugin, "notify_sessions", {}).clear()
        self._batch.save(plugin._save_group_steam_ids)
        self._batch.save(plugin._save_push_groups)
        self._batch.save(plugin._save_notify_session)
        self._batch.save(plugin._save_persistent_data, force=True)
        self._batch.after_commit.append(self._clear_legacy_groups)
        self._batch.after_commit.append(self._clear_owned_games)
        return GroupMutationResult(True, "已删除所有群聊的所有SteamID，相关状态数据已清空。")

    def _clear_legacy_groups(self):
        config = getattr(self._plugin, "config", None)
        if hasattr(config, "__setitem__"):
            config["group_steam_ids"] = {}
        if hasattr(config, "save_config"):
            config.save_config()

    def list_group_players(self, group_id: str) -> List[Dict[str, Any]]:
        view = MonitorGroups(self._plugin)
        return [
            {"sid": sid, "state": view.states.get(sid, {})}
            for sid in view.members.get(str(group_id), ())
        ]

    @monitor_mutation
    def set_binding(self, qq: str, steam_id: str, nickname: str = "") -> None:
        self.bindings[qq] = {"sid": steam_id, "nickname": nickname}
        self._batch.save(self._plugin._save_bind_data)

    @monitor_mutation
    def remove_binding(self, qq: str) -> bool:
        if qq not in self.bindings:
            return False
        del self.bindings[qq]
        self._batch.save(self._plugin._save_bind_data)
        return True

    @monitor_mutation
    def update_binding_nickname(self, qq: str, nickname: str) -> bool:
        if qq not in self.bindings:
            return False
        self.bindings[qq]["nickname"] = nickname
        self._batch.save(self._plugin._save_bind_data)
        return True
