import time
from collections.abc import Mapping

from ...domain.monitoring.polling import calculate_poll_schedule, next_poll_deadline
from ...domain.monitoring.presence import (
    PRESENCE_OFFLINE_DEBOUNCE_SECONDS,
    PRESENCE_PENDING_MAX_STALE_SECONDS,
    is_online,
    normalize_personastate,
    presence_gameid,
    presence_transition,
)
from ...presentation.formatters.status import format_player_status
from ...shared.logging import logger
from .notification_queue import enqueue_notifications, has_enabled_recipient

_STATUS_UNSET = object()

# 防抖窗口内的复查轮询间隔（秒）：离线玩家的自然档位赶不上 180 秒确认窗口。
_PRESENCE_RECHECK_INTERVAL_SECONDS = 60
# 结算要求「最后一次离线观测」足够新鲜：容忍一次 60 秒复查延迟。
_PRESENCE_SETTLE_FRESHNESS_SECONDS = 75
# 已结算离线事件的多群基线滞后抑制窗口（覆盖最大 30 分钟轮询档位）。
_PRESENCE_OFFLINE_SUPPRESS_SECONDS = 3600


class StatusChangeTrackingMixin:
    """Apply each batch's Presence once per SID; game sessions remain per group."""

    async def check_status_change(
        self, group_id, single_sid=None, status_override=_STATUS_UNSET,
        poll_level=None, skip_push=False, *, observed_at=None, round_id=None,
    ):
        """Consume an already-fetched snapshot for a group's game session and schedule."""
        now = int(time.time() if observed_at is None else observed_at)
        if not single_sid or not isinstance(status_override, Mapping) or not status_override:
            sids = [single_sid] if single_sid else self.group_steam_ids.get(group_id, [])
            # 日志/诊断只保留固定分类，不回显 SteamID 或原始响应。
            return "\n".join("玩家状态获取失败：本轮未返回" if single_sid and status_override is None
                             else "玩家状态获取失败：缺少批查结果" for _ in sids) or None

        sid = str(single_sid)
        status = status_override
        last_states = self.group_last_states.setdefault(group_id, {})
        startup_unobserved = getattr(self, "_startup_unobserved", set())
        startup_key = (str(group_id), sid)
        skip_push = (
            skip_push
            or startup_key in startup_unobserved
            or getattr(self, "_startup_stale_groups", {}).get(group_id, False)
            or not self.group_monitor_enabled.get(str(group_id), True)
        )
        current_gameid = presence_gameid(status.get("gameid"))
        current_game = status.get("gameextrainfo")
        current_game_name = await self.get_chinese_game_name(current_gameid, current_game) if current_gameid else (current_game or "")
        player_name = self._resolve_bind_name(sid, status.get("name") or sid)
        previous = last_states.get(sid)
        _, events = await self.session_service.handle(
            group_id,
            sid,
            current_gameid,
            now,
            player_name=player_name,
            current_game_name=current_game_name or "未知游戏",
            status=status,
            skip_push=skip_push,
            **({"round_id": round_id} if round_id is not None else {}),
        )
        self._data_dirty = True
        # 批查/会话处理期间可能发生主群切换、删玩家、停群或停机：不得回写旧群的基线或排期。
        if hasattr(self, "monitor_admin") and (
            sid not in self.group_steam_ids.get(group_id, ())
            or not self.group_monitor_enabled.get(group_id, True)
            or getattr(self, "_poll_stopping", False)
            or (not skip_push and group_id not in self.running_groups)
        ):
            return None
        online = is_online(status)
        personastate = normalize_personastate(status.get("personastate"))
        lastlogoff = status.get("lastlogoff")
        try:
            lastlogoff = int(lastlogoff) if lastlogoff is not None else None
        except (TypeError, ValueError, OverflowError):
            lastlogoff = None
        if online is not None:
            startup_unobserved.discard(startup_key)
            last_states[sid] = dict(status, gameid=current_gameid, lastlogoff=lastlogoff)
            # Also guard synthetic or malformed status overrides passed by internal callers.
            if personastate is None:
                last_states[sid].pop("personastate", None)
        # A real summary can inform game-session handling and the poll schedule even if
        # it lacks Persona. Keep the last known Presence when the online state is unknown.
        self._save_persistent_data()
        poll_interval, poll_level_str = calculate_poll_schedule(
            now=now,
            gameid=current_gameid,
            personastate=personastate,
            lastlogoff=lastlogoff,
            fixed_interval=self.fixed_poll_interval,
            intervals=self.smart_poll_intervals,
        )
        next_poll = self.next_poll_time.setdefault(group_id, {})
        next_poll[sid] = next_poll_deadline(
            now, poll_interval, self.fixed_poll_interval, self.smart_poll_intervals,
        )
        self.__dict__.setdefault("_player_poll", {}).setdefault(sid, {}).update(
            interval=poll_interval, schedule=poll_level_str,
        )
        if observed_at is None:
            # 直接调用（手动开启/兼容旧调用方）时本函数自己完成 Presence 转换；
            # 整分钟轮询已由 _apply_presence_observations 在批查后、逐群处理前统一应用。
            self._track_presence(
                group_id, sid, previous, status, events, player_name, now, skip_push, next_poll,
            )
        if online is None:
            return f"【{player_name}】在线状态未知"
        return format_player_status(
            name=player_name,
            game_name=current_game_name,
            gameid=current_gameid,
            personastate=personastate,
            lastlogoff=lastlogoff,
            now=now,
            poll_level=poll_level_str,
        )

    # ------------------------------------------------------------------
    # Presence：全局按 SID 结算（主轮询路径）
    # ------------------------------------------------------------------

    def _clear_presence_tracking(self, sid=None):
        """Forget Presence when the last watch is removed or all runtime caches are reset."""
        changed = False
        for mapping in (
            getattr(self, "_presence_known_online", {}),
            getattr(self, "_presence_online_since", {}),
            getattr(self, "_presence_pending_offline", {}),
            getattr(self, "_presence_settled_offline_at", {}),
        ):
            if sid is None:
                changed |= bool(mapping)
                mapping.clear()
            elif str(sid) in mapping:
                changed = True
                mapping.pop(str(sid))
        return changed

    def _discard_stale_pending_presence(self, now):
        """Check the old observation's age BEFORE a new observation can refresh it."""
        pending = getattr(self, "_presence_pending_offline", None)
        if not pending:
            return False
        online_since = getattr(self, "_presence_online_since", None)
        if online_since is None:
            online_since = {}
        changed = False
        for sid, item in list(pending.items()):
            if not isinstance(item, dict):
                pending.pop(sid, None)
                changed = True
                continue
            last_seen = item.get("last_seen_offline_at", item.get("detected_at", 0))
            stale = now - last_seen > PRESENCE_PENDING_MAX_STALE_SECONDS
            # 只有确实还有接收群开启下线播报时才保留待定；全部静音/关闭则直接放弃。
            if not stale and self._offline_notify_enabled(sid):
                continue
            pending.pop(sid, None)
            online_since.pop(sid, None)
            changed = True
            if stale:
                logger.info("[Presence] 离线复查超龄，放弃待定 (sid=%s)", sid)
        return changed

    def _apply_presence_observations(
        self, status_map, groups_by_sid, *, observed_at, request_started_at=None,
        round_id=None, skip_push=False,
    ):
        """Update SID state synchronously and commit once, before projecting notifications.

        Offline proof is local to this call: only an actual current batch, started at
        or after the deadline, can settle. A persisted last-seen time is never proof.
        """
        online_since = getattr(self, "_presence_online_since", None)
        pending = getattr(self, "_presence_pending_offline", None)
        known = getattr(self, "_presence_known_online", None)
        if online_since is None or pending is None or known is None:
            # 仅测试替身会缺少 Presence 状态；没有状态就不产生任何转换。
            return
        changed = self._discard_stale_pending_presence(observed_at)
        candidates = []
        for sid, groups in groups_by_sid.items():
            status = status_map.get(sid)
            online = is_online(status)
            if online is None:
                continue
            previous = known.get(sid)  # Never seed from a group's possibly stale snapshot.
            known[sid] = online
            item = pending.get(sid)
            notify = None

            if online:
                if item is not None:
                    pending.pop(sid)
                    # Nothing announced the departure; keep it silent even if the first
                    # post-deadline proof was online. Only an in-window return joins the clocks.
                    restored = item.get("online_since") if observed_at <= item["deadline"] else None
                    online_since[sid] = restored if restored is not None else observed_at
                    changed = True
                else:
                    if sid not in online_since or previous is False:
                        online_since[sid] = observed_at
                        changed = True
                    if previous is False and not skip_push:
                        notify = ("online", online_since[sid], None, None)
            else:
                start = online_since.pop(sid, None)
                changed |= start is not None
                if item is not None:
                    if item.get("last_seen_offline_at") != observed_at:
                        item["last_seen_offline_at"] = observed_at
                        changed = True
                    if not item.get("avatar_url"):
                        avatar_url = status.get("avatarfull") or status.get("avatar") or self._lookup_cached_avatar_url(sid)
                        if avatar_url:
                            item["avatar_url"] = avatar_url
                            changed = True
                    if not skip_push and request_started_at is not None and request_started_at >= item["deadline"]:
                        pending.pop(sid)
                        changed = True
                        notify = ("offline", item["detected_at"], item.get("online_minutes"), item)
                elif previous is True and self._offline_notify_enabled(sid) and not skip_push:
                    pending[sid] = {
                        "detected_at": observed_at,
                        "deadline": observed_at + PRESENCE_OFFLINE_DEBOUNCE_SECONDS,
                        "last_seen_offline_at": observed_at,
                        "online_since": start,
                        "online_minutes": max(0.0, (observed_at - start) / 60) if start is not None else None,
                        "name": self._resolve_bind_name(sid, status.get("name") or sid),
                        "avatar_url": status.get("avatarfull") or status.get("avatar") or self._lookup_cached_avatar_url(sid),
                    }
                    changed = True

            if notify is not None:
                kind, event_time, minutes, payload = notify
                payload = payload or {}
                name = payload.get("name") or self._resolve_bind_name(sid, status.get("name") or sid)
                avatar_url = payload.get("avatar_url") or status.get("avatarfull") or status.get("avatar")
                candidates.append((groups, sid, name, kind, event_time, minutes, avatar_url))

        if changed or candidates:
            save = getattr(self, "_save_presence_state", None)
            if save is not None and save() is False:
                # Do not send an event based on a state transition that did not commit.
                # A later periodic save retries the snapshot, not the ordinary notification.
                return
        for groups, sid, name, kind, event_time, minutes, avatar_url in candidates:
            for group_id in groups:
                # 逐接收群/玩家偏好：静音的接收群不入队，避免多群合并后误发。
                if not has_enabled_recipient(self, group_id, sid, kind):
                    continue
                self._enqueue_presence(group_id, sid, name, event_time, kind, minutes, avatar_url, round_id=round_id)

    def _lookup_cached_avatar_url(self, sid):
        """Look in group snapshots when a migrated notification has no avatar URL."""
        for _, gid_states in sorted(self.group_last_states.items(), key=lambda pair: str(pair[0])):
            if not isinstance(gid_states, dict):
                continue
            state = gid_states.get(str(sid))
            if isinstance(state, dict):
                url = state.get("avatarfull") or state.get("avatar")
                if url:
                    return url
        return ""

    def _enqueue_presence(self, group_id, sid, player_name, event_time, kind, online_minutes, avatar_url="", *, round_id=None):
        """Keep candidates independent of channel, theme, and any bare game-start event."""
        enqueue_notifications(self, group_id, [{
            "type": kind,
            "sid": sid,
            "name": player_name,
            "event_time": event_time,
            "online_minutes": online_minutes,
            "avatar_url": avatar_url or self._lookup_cached_avatar_url(sid),
            "_event_id": f"presence:{kind}:{sid}:{event_time}",
            "_round_id": round_id,
        }])

    # ------------------------------------------------------------------
    # Presence：直接调用 / 防抖待定结算的兼容路径
    # ------------------------------------------------------------------

    def _presence_settled_map(self):
        settled_at = getattr(self, "_presence_settled_offline_at", None)
        if settled_at is None:
            settled_at = {}
            self._presence_settled_offline_at = settled_at
        return settled_at

    def _track_presence(self, group_id, sid, previous, status, events, player_name, now, skip_push, next_poll):
        """在线状态跟踪与推送入队（personastate 与游戏会话正交，不在 session 状态机内判定）。

        - 上线转换：推「已上线」（本轮开局已隐含上线的除外），并记录在线起始时间。
        - 下线转换：不即推——进 180 秒防抖待定（_presence_pending_offline，持久化），
          由主循环在本轮快照处理完后结算；窗口内回归上线则取消推送并恢复在线起始计时。
        - 多群：待定按 sid 全局合并，保留最早 detected_at/deadline 与已有在线时长，
          后检测的群只刷新 last_seen_offline_at，不覆盖先到群的结果。
        - skip_push（启动基线/陈旧群）：绝不删除其他群已建立的待定，只刷新离线观测时间。
        - 防抖待定存在时钳制该玩家的复查轮询（离线自然档位 3-30 分钟赶不上窗口）。
        """
        transition = presence_transition(previous, status)
        online_since = self._presence_online_since
        pending = self._presence_pending_offline
        settled_at = self._presence_settled_map()
        key = str(sid)

        if transition is None:
            if is_online(status):
                if key in pending:
                    # 待定未结算但快照已在线：上游写新基线等场景，直接取消
                    pending.pop(key, None)
                    self._save_presence_state()
                settled_at.pop(key, None)
                if key not in online_since:
                    online_since[key] = now
                    self._save_presence_state()
            elif key in pending:
                # 无转换的离线复查：只刷新新鲜度，不重建、不覆盖
                pending[key]["last_seen_offline_at"] = now
            self._clamp_recheck_poll(key, now, next_poll)
            return

        if transition.kind == "online":
            restored = pending.pop(key, None)
            if restored is not None:
                self._save_presence_state()
            # 窗口内回归：在线时长从原始起算时刻连续计算
            if restored and restored.get("online_since") is not None:
                online_since[key] = restored["online_since"]
            else:
                online_since.setdefault(key, now)
            settled_at.pop(key, None)
            if restored is not None:
                # 群里从没见过「已离线」，回归后单独推「已上线」是噪音，静默取消
                return
            if skip_push:
                return
            if any(event.kind == "started" for event in (events or ())):
                return
            if not has_enabled_recipient(self, group_id, sid, "online"):
                return
            # 用全局 online_since 作事件键：多群/联动推送共用同一去重键
            self._enqueue_presence(
                group_id, sid, player_name, online_since.get(key, now), "online", None,
            )
            return

        # 下线转换：进入 180 秒防抖待定（多群合并，不覆盖已有时长/截止时间）
        existing = pending.get(key)
        if not self._offline_notify_enabled(key, group_id):
            # 开关关闭：不建待定，已有待定也直接取消
            if existing is not None:
                pending.pop(key, None)
                self._save_presence_state()
            online_since.pop(key, None)
            self._clamp_recheck_poll(key, now, next_poll)
            return

        if skip_push:
            # 启动基线/陈旧群：只刷新最后离线观测时间，绝不删除其他群已建立的待定
            if existing is not None:
                existing["last_seen_offline_at"] = now
                if existing.get("online_since") is None and key in online_since:
                    start = online_since.pop(key)
                    existing["online_since"] = start
                    existing["online_minutes"] = max(0.0, (now - start) / 60)
                self._save_presence_state()
            self._clamp_recheck_poll(key, now, next_poll)
            return

        started_at = online_since.pop(key, None)
        last_settled = settled_at.get(key)
        if (
            existing is None
            and started_at is None
            and last_settled is not None
            and now - last_settled <= _PRESENCE_OFFLINE_SUPPRESS_SECONDS
        ):
            # 本次离线已由其他群结算；本群只是基线滞后，避免重复推送
            self._clamp_recheck_poll(key, now, next_poll)
            return

        if existing is not None:
            existing["last_seen_offline_at"] = now
            if existing.get("online_since") is None and started_at is not None:
                existing["online_since"] = started_at
                existing["online_minutes"] = max(0.0, (now - started_at) / 60)
            if not existing.get("name") or existing.get("name") == key:
                existing["name"] = player_name
        else:
            pending[key] = {
                "detected_at": now,
                "deadline": now + PRESENCE_OFFLINE_DEBOUNCE_SECONDS,
                "last_seen_offline_at": now,
                "online_since": started_at,
                "online_minutes": max(0.0, (now - started_at) / 60) if started_at is not None else None,
                "name": player_name,
            }
        self._save_presence_state()
        self._clamp_recheck_poll(key, now, next_poll)

    def _offline_notify_enabled(self, sid, group_id=None):
        """一名玩家只维护一个防抖窗口，旧多主群数据也不能由一个静音群取消其他群的待定。"""
        sid = str(sid)
        monitor_enabled = getattr(self, "group_monitor_enabled", {}) or {}
        if group_id is not None:
            groups = {str(group_id)}
            groups.update(str(gid) for gid, players in (getattr(self, "group_steam_ids", {}) or {}).items()
                          if any(str(player) == sid for player in players))
        else:
            groups = {str(gid) for gid, players in (getattr(self, "group_steam_ids", {}) or {}).items()
                      if any(str(player) == sid for player in players)}
        if not groups:
            return False
        return any(
            monitor_enabled.get(gid, True)
            and has_enabled_recipient(self, gid, sid, "offline")
            for gid in groups
        )

    def _clamp_recheck_poll(self, key, now, next_poll):
        """防抖窗口内把该玩家的下次轮询钳到 60 秒，确保窗口结束前有新鲜快照。"""
        pending = self._presence_pending_offline
        if key not in pending:
            return
        recheck_at = now + _PRESENCE_RECHECK_INTERVAL_SECONDS
        if next_poll.get(key, 0) > recheck_at:
            next_poll[key] = recheck_at

    def _settle_pending_offline_presence(self, now):
        """结算到期的下线防抖待定：对监控该玩家的运行中群入队 offline 通知。

        由主循环在本轮快照处理完之后调用：
        - last_seen_offline_at 必须是最近 75 秒内的离线观测，避免旧快照误报；
        - 超过 PRESENCE_PENDING_MAX_STALE_SECONDS 无新鲜证据则静默丢弃；
        - 只向 running_groups 且 group_monitor_enabled 的群推送。
        """
        pending = getattr(self, "_presence_pending_offline", None)
        if not pending:
            return
        online_since = self._presence_online_since
        settled_at = self._presence_settled_map()
        for sid, settled_time in list(settled_at.items()):
            if now - settled_time > _PRESENCE_OFFLINE_SUPPRESS_SECONDS:
                settled_at.pop(sid, None)

        running = getattr(self, "running_groups", None)
        running_set = {str(gid) for gid in running} if running is not None else None
        changed = False

        for key in list(pending):
            item = pending[key]
            if not isinstance(item, dict):
                pending.pop(key, None)
                changed = True
                continue
            if now < item.get("deadline", 0):
                continue

            if not self._offline_notify_enabled(key):
                pending.pop(key, None)
                online_since.pop(key, None)
                settled_at[key] = now
                changed = True
                continue

            last_seen = item.get("last_seen_offline_at") or item.get("detected_at") or 0
            age = now - int(last_seen)
            if age > _PRESENCE_SETTLE_FRESHNESS_SECONDS:
                if age > PRESENCE_PENDING_MAX_STALE_SECONDS:
                    # 长时间没有新鲜离线证据（API 持续失败/玩家已回归但基线未知）
                    pending.pop(key, None)
                    online_since.pop(key, None)
                    changed = True
                else:
                    # 等下一轮新鲜快照；同时把复查轮询钳到 60 秒
                    self._clamp_pending_recheck(key, now)
                continue

            pending.pop(key, None)
            online_since.pop(key, None)
            settled_at[key] = now
            changed = True

            for group_id, steam_ids in getattr(self, "group_steam_ids", {}).items():
                gid = str(group_id)
                if running_set is not None and gid not in running_set:
                    continue
                if not self.group_monitor_enabled.get(gid, True):
                    continue
                if key not in {str(sid) for sid in steam_ids}:
                    continue
                if not has_enabled_recipient(self, group_id, key, "offline"):
                    continue
                self._enqueue_presence(
                    group_id,
                    key,
                    item.get("name") or key,
                    item.get("detected_at") or now,
                    "offline",
                    item.get("online_minutes"),
                    item.get("avatar_url") or "",
                )

        if changed:
            save = getattr(self, "_save_presence_state", None)
            if save is not None:
                save()

    def _clamp_pending_recheck(self, key, now):
        """待定因新鲜度不足被推迟时，把所有运行中监控群的复查轮询钳到 60 秒。"""
        running = getattr(self, "running_groups", None)
        running_set = {str(gid) for gid in running} if running is not None else None
        for group_id, steam_ids in getattr(self, "group_steam_ids", {}).items():
            gid = str(group_id)
            if running_set is not None and gid not in running_set:
                continue
            if not self.group_monitor_enabled.get(gid, True):
                continue
            if key in {str(sid) for sid in steam_ids}:
                next_poll = self.next_poll_time.setdefault(group_id, {})
                self._clamp_recheck_poll(key, now, next_poll)
