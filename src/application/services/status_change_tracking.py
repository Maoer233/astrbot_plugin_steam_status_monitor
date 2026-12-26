import time
from collections.abc import Mapping

from ...domain.monitoring.polling import calculate_poll_schedule
from ...domain.monitoring.presence import (
    PRESENCE_OFFLINE_DEBOUNCE_SECONDS,
    PRESENCE_PENDING_MAX_STALE_SECONDS,
    is_online,
    normalize_personastate,
    presence_gameid,
)
from ...presentation.formatters.status import format_player_status
from ...shared.logging import logger
from .notification_queue import enqueue_notifications

_STATUS_UNSET = object()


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
            return "\n".join(f"{sid}: 获取失败" for sid in sids) or None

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
        await self.session_service.handle(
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
        if is_online(status) is None:
            # A real summary can inform game-session handling even if it lacks Persona.
            # Keep the last known Presence (also used by the group status displays).
            self._save_persistent_data()
            return f"【{player_name}】在线状态未知"

        startup_unobserved.discard(startup_key)
        personastate = normalize_personastate(status.get("personastate"))
        lastlogoff = status.get("lastlogoff")
        try:
            lastlogoff = int(lastlogoff) if lastlogoff is not None else None
        except (TypeError, ValueError, OverflowError):
            lastlogoff = None
        last_states[sid] = dict(status, gameid=current_gameid, lastlogoff=lastlogoff)
        # Also guard synthetic or malformed status overrides passed by internal callers.
        if personastate is None:
            last_states[sid].pop("personastate", None)
        self._save_persistent_data()
        poll_interval, poll_level_str = calculate_poll_schedule(
            now=now,
            gameid=current_gameid,
            personastate=personastate,
            lastlogoff=lastlogoff,
            fixed_interval=self.fixed_poll_interval,
            intervals=self.smart_poll_intervals,
        )
        interval_min = poll_interval // 60
        next_time = (now // 60 + max(1, (poll_interval + 59) // 60)) * 60
        if interval_min >= 1 and interval_min in list(self.smart_poll_intervals)[1:]:
            next_time = (now // 60 // interval_min + 1) * interval_min * 60
        self.next_poll_time.setdefault(group_id, {})[sid] = next_time
        return format_player_status(
            name=player_name,
            game_name=current_game_name,
            gameid=current_gameid,
            personastate=personastate,
            lastlogoff=lastlogoff,
            now=now,
            poll_level=poll_level_str,
        )

    def _clear_presence_tracking(self, sid=None):
        """Forget Presence when the last watch is removed or all runtime caches are reset."""
        changed = False
        for mapping in (self._presence_known_online, self._presence_online_since, self._presence_pending_offline):
            if sid is None:
                changed |= bool(mapping)
                mapping.clear()
            elif str(sid) in mapping:
                changed = True
                mapping.pop(str(sid))
        return changed

    def _discard_stale_pending_presence(self, now):
        """Check the old observation's age BEFORE a new observation can refresh it."""
        pending = self._presence_pending_offline
        changed = False
        for sid, item in list(pending.items()):
            last_seen = item.get("last_seen_offline_at", item["detected_at"])
            stale = now - last_seen > PRESENCE_PENDING_MAX_STALE_SECONDS
            if not stale and self.config.get("enable_user_offline_notify", False):
                continue
            pending.pop(sid)
            self._presence_online_since.pop(sid, None)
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
        changed = self._discard_stale_pending_presence(observed_at)
        online_since = self._presence_online_since
        pending = self._presence_pending_offline
        known = self._presence_known_online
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
                    if previous is False and self.config.get("enable_user_online_notify", False) and not skip_push:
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
                elif previous is True and self.config.get("enable_user_offline_notify", False) and not skip_push:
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

        if (changed or candidates) and self._save_presence_state() is False:
            # Do not send an event based on a state transition that did not commit.
            # A later periodic save retries the snapshot, not the ordinary notification.
            return
        for groups, sid, name, kind, event_time, minutes, avatar_url in candidates:
            for group_id in groups:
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
