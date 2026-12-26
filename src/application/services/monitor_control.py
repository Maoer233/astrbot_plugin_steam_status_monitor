from dataclasses import dataclass
from typing import Optional
import asyncio
import time

from ...domain.monitoring.presence import is_online
from ...infrastructure.persistence.monitor_write import monitor_batch, monitor_mutation
from ...shared.utils.notify_session import BINDING_CONFLICT, accepts_binding, is_valid_group_id


@dataclass(frozen=True)
class MonitorControlResult:
    ok: bool
    code: str
    message: str = ""


class MonitorControlService:
    """群监控启停、水合 skip_push、成就开关。不负责名单增删。"""

    def __init__(self, plugin):
        self._plugin = plugin

    @monitor_mutation
    def set_achievement(self, group_id: str, enabled: bool) -> MonitorControlResult:
        plugin = self._plugin
        plugin.group_achievement_enabled[group_id] = enabled
        plugin._save_group_switches()
        if enabled:
            return MonitorControlResult(True, "achievement_on", "已为本群开启Steam成就推送。")
        return MonitorControlResult(True, "achievement_off", "已为本群关闭Steam成就推送。")

    @monitor_mutation
    def stop(self, group_id: str) -> MonitorControlResult:
        plugin = self._plugin
        plugin.group_monitor_enabled[group_id] = False
        plugin._save_group_switches()
        self.stop_runtime(group_id)
        # Presence 是跨群共享的 SID 状态：只清理不再被任何运行中监控群观察的玩家。
        clear_presence = getattr(plugin, "_clear_presence_tracking", None)
        if clear_presence is not None:
            shared_sids = {
                str(sid)
                for gid in plugin.running_groups
                if plugin.group_monitor_enabled.get(gid, True)
                for sid in plugin.group_steam_ids.get(gid, [])
            }
            changed = False
            for sid in set(map(str, plugin.group_steam_ids.get(group_id, []))) - shared_sids:
                changed |= clear_presence(sid)
            if changed:
                plugin._save_presence_state()
        return MonitorControlResult(
            True,
            "stopped",
            "已为本群彻底关闭Steam监控，轮询已停止。使用 /steam on 可重新启动。",
        )

    def stop_runtime(self, group_id: str) -> None:
        """在当前批次停轮询，保留游戏会话，不改恢复目标中的开关。"""
        plugin = self._plugin
        plugin.running_groups.discard(group_id)
        plugin.next_poll_time.pop(group_id, None)
        getattr(plugin, "_pending_end_notifications", {}).pop(group_id, None)
        tasks = getattr(plugin, "achievement_poll_tasks", {})
        for key in [k for k in list(tasks.keys()) if k[0] == group_id]:
            task = tasks.pop(key, None)
            if task:
                plugin._monitor_batch.after_commit.append(task.cancel)

    @monitor_mutation
    def ensure_running(self, group_id: str, notify_session: Optional[str] = None) -> bool:
        """addid 自动启动：开开关并加入 running，不水合。已在跑则 False。"""
        plugin = self._plugin
        if (group_id in plugin.running_groups or not getattr(plugin, "API_KEY", "")
                or not plugin.group_steam_ids.get(group_id)
                or not accepts_binding(plugin, group_id, notify_session)):
            return False
        plugin.group_monitor_enabled[group_id] = True
        plugin._save_group_switches()
        plugin.running_groups.add(group_id)
        if not hasattr(plugin, "notify_sessions"):
            plugin.notify_sessions = {}
        if notify_session and not plugin.notify_sessions.get(group_id):
            plugin.notify_sessions[group_id] = notify_session
            plugin._save_notify_session()
        if group_id not in plugin.group_last_states:
            plugin.group_last_states[group_id] = {}
        return True

    async def start(self, group_id: str, notify_session: Optional[str] = None) -> MonitorControlResult:
        # Same exclusion boundary as scheduled, startup and Dashboard polls.
        gate = getattr(self._plugin, "_poll_gate", None)
        if gate is None:
            gate = vars(self._plugin).setdefault("_poll_execution_lock", asyncio.Lock())
        if gate.locked() or getattr(self._plugin, "_poll_stopping", False):
            return MonitorControlResult(False, "busy", "轮询或停机处理中，请稍后重试。")
        async with gate:
            return await self._start_locked(group_id, notify_session)

    async def _start_locked(self, group_id, notify_session):
        plugin = self._plugin
        if not is_valid_group_id(group_id):
            return MonitorControlResult(False, "invalid_group", "请在群聊中使用该命令，私聊无法启动群监控。")
        if not accepts_binding(plugin, group_id, notify_session):
            return MonitorControlResult(False, "account_conflict", BINDING_CONFLICT)
        steam_ids = tuple(plugin.group_steam_ids.get(group_id, ()))
        if not any(isinstance(s, str) and s.strip() for s in steam_ids):
            if not any(group_id in targets for targets in (getattr(plugin, "push_groups", {}) or {}).values()):
                return MonitorControlResult(False, "empty_watchlist", "本群尚未添加监控或分发玩家。")
            with monitor_batch(plugin):
                if notify_session and not plugin.notify_sessions.get(group_id):
                    plugin.notify_sessions[group_id] = notify_session
                    plugin._save_notify_session()
                plugin.group_monitor_enabled[group_id] = True
                plugin._save_group_switches()
                plugin.running_groups.discard(group_id)
            return MonitorControlResult(True, "route_enabled", "已开启本群分发接收，轮询由主监控群负责。")
        if not getattr(plugin, "API_KEY", ""):
            return MonitorControlResult(False, "missing_api_key", "未配置 Steam API Key，监控开关未改变。")
        if not self.ensure_running(group_id, notify_session):
            return MonitorControlResult(False, "already_running", "本群Steam监控已在运行。")
        status_map = await plugin.fetch_player_statuses_batch(steam_ids) if steam_ids else {}
        now = int(time.time())
        for sid in steam_ids:
            if (getattr(plugin, "_poll_stopping", False) or group_id not in plugin.running_groups
                    or sid not in plugin.group_steam_ids.get(group_id, ())):
                continue
            status = status_map.get(sid)
            if not status:
                continue
            if hasattr(plugin, "check_status_change"):
                await plugin.check_status_change(group_id, single_sid=sid, status_override=status, skip_push=True)
                continue
            # Manual hydration can initialize the game session, but an unknown
            # Persona must not overwrite the group's last known Presence.
            if is_online(status) is not None:
                plugin.group_last_states[group_id][sid] = status
            await plugin.session_service.handle(
                group_id,
                sid,
                status.get("gameid"),
                now,
                player_name=status.get("name") or sid,
                current_game_name=status.get("gameextrainfo") or "未知游戏",
                status=status,
                skip_push=True,
            )
        return MonitorControlResult(True, "started", "本群Steam状态监控启动完成喔！ヾ(≧ω≦)ゞ")
