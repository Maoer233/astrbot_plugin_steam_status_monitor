import asyncio
import time
from collections import defaultdict
from datetime import datetime
from typing import Any, Dict, Optional, Tuple

from ...domain.monitoring.game_filter import should_skip_game
from ...domain.monitoring.session import PlayingSession, apply
from .notification_queue import enqueue_notifications, has_enabled_recipient, target_allows
from ...presentation.formatters.status import format_play_duration
from ...shared.utils.quiet_hours import in_quiet_hours


SessionKey = Tuple[str, str]


class SessionService:
    """一局游戏的唯一应用层入口：apply、记账、发事件。"""

    def __init__(self, plugin):
        self._plugin = plugin
        self._locks: Dict[SessionKey, asyncio.Lock] = defaultdict(asyncio.Lock)

    def is_busy(self, group_id, sid):
        lock = self._locks.get(self._key(group_id, sid))
        return bool(lock and lock.locked())

    def get(self, group_id, sid) -> Optional[PlayingSession]:
        return self._sessions().get(self._key(group_id, sid))

    def started_at(self, group_id, sid, gameid=None) -> Optional[int]:
        session = self.get(group_id, sid)
        if session is not None and session.state in ("playing", "confirming_exit"):
            if gameid is None or str(gameid) == str(session.gameid):
                return session.started_at
        return None

    async def handle(
        self,
        group_id,
        sid,
        observed_gameid,
        now,
        *,
        player_name="",
        current_game_name="未知游戏",
        status=None,
        skip_push=False,
        round_id=None,
    ):
        key = self._key(group_id, sid)
        async with self._locks[key]:
            if hasattr(self._plugin, "monitor_admin") and sid not in self._plugin.group_steam_ids.get(group_id, ()):
                return None, []
            current = self._sessions().get(key)
            snapshot = {"steamid": str(sid), "group_id": str(group_id), "gameid": observed_gameid}
            next_session, events = apply(
                current,
                snapshot,
                int(now),
                sid=str(sid),
                group_id=str(group_id),
            )
            self._store(group_id, sid, next_session)
            for event in events:
                await self._dispatch(
                    event,
                    player_name=player_name,
                    current_game_name=current_game_name,
                    status=status,
                    skip_push=skip_push,
                    round_id=round_id,
                )
            if (
                next_session is not None
                and next_session.state == "playing"
                and not skip_push
            ):
                await self._ensure_achievement_poll(
                    next_session,
                    player_name=player_name,
                    game_name=current_game_name,
                )
            if events:
                self._plugin._data_dirty = True
            return next_session, events

    async def tick_due(self, now: int):
        due = [
            (key, session)
            for key, session in list(self._sessions().items())
            if session.state == "confirming_exit"
            and session.exit_deadline is not None
            and int(now) >= session.exit_deadline
        ]
        for (group_id, sid), session in due:
            key = self._key(group_id, sid)
            async with self._locks[key]:
                # 双重检查：锁内再次确认会话状态未变
                current = self._sessions().get(key)
                if current is None or current.state != "confirming_exit":
                    continue
                next_session, events = apply(
                    current,
                    {"steamid": sid, "group_id": group_id, "gameid": None},
                    int(now),
                    sid=sid,
                    group_id=group_id,
                )
                self._store(group_id, sid, next_session)
                for event in events:
                    if event.kind == "closed":
                        self._apply_closed(event, skip_push=False)
                if events:
                    self._plugin._data_dirty = True

    def discard_group(self, group_id):
        group_id = str(group_id)
        for key in [key for key in self._sessions() if key[0] == group_id]:
            self._sessions().pop(key, None)
            self._meta().pop(key, None)

    def discard_player(self, steam_id):
        steam_id = str(steam_id)
        for key in [key for key in self._sessions() if key[1] == steam_id]:
            self._sessions().pop(key, None)
            self._meta().pop(key, None)

    def hydrate_from_legacy(self, pending_all=None, start_all=None, last_all=None):
        pending_all = pending_all or {}
        start_all = start_all or {}
        last_all = last_all if last_all is not None else (getattr(self._plugin, "group_last_states", {}) or {})
        for group_id, pending_sids in pending_all.items():
            for sid, games in (pending_sids or {}).items():
                if self.get(group_id, sid) is not None:
                    continue
                if not isinstance(games, dict) or not all(isinstance(v, dict) for v in games.values()):
                    raise ValueError("旧版待退出会话格式异常")
                info = next(((k, v) for k, v in games.items() if v and not v.get("notified")), None)
                if not info:
                    continue
                gameid, payload = info
                started_at = int(payload.get("start_time") or 0)
                if not started_at:
                    sid_times = (start_all.get(group_id) or {}).get(sid) or {}
                    if isinstance(sid_times, dict):
                        started_at = int(sid_times.get(gameid) or sid_times.get(str(gameid)) or 0)
                    elif sid_times:
                        started_at = int(sid_times)
                if not started_at:
                    continue
                quit_time = int(payload.get("quit_time") or started_at)
                if quit_time < started_at:
                    raise ValueError("退出时间早于开始时间")
                session = PlayingSession(
                    sid=str(sid),
                    gameid=str(gameid),
                    started_at=started_at,
                    state="confirming_exit",
                    group_id=str(group_id),
                    exit_deadline=quit_time + 180,
                    exited_at=quit_time,
                )
                self._store(group_id, sid, session)
                self._meta()[self._key(group_id, sid)] = {
                    "player_name": payload.get("name") or str(sid),
                    "game_name": payload.get("game_name") or "未知游戏",
                    "avatar_url": None,
                }
        for group_id, sid_times in start_all.items():
            for sid, games in (sid_times or {}).items():
                if type(games) not in (dict, int, str, float):
                    raise ValueError("旧版游戏时间格式异常")
                if self.get(group_id, sid) is not None:
                    continue
                last = (last_all.get(group_id) or {}).get(sid) or {}
                current_gameid = str(last.get("gameid") or "") or None
                if not current_gameid or current_gameid == "0":
                    continue
                started_at = None
                if isinstance(games, dict):
                    started_at = games.get(current_gameid) or games.get(str(current_gameid))
                elif games:
                    started_at = games
                if not started_at:
                    continue
                session = PlayingSession(
                    sid=str(sid),
                    gameid=str(current_gameid),
                    started_at=int(started_at),
                    state="playing",
                    group_id=str(group_id),
                )
                self._store(group_id, sid, session)
                self._meta()[self._key(group_id, sid)] = {
                    "player_name": last.get("name") or str(sid),
                    "game_name": last.get("gameextrainfo") or "未知游戏",
                    "avatar_url": last.get("avatarfull") or last.get("avatar"),
                }

    def dump(self) -> Dict[str, Dict[str, Dict[str, Any]]]:
        payload = {}
        for (group_id, sid), session in self._sessions().items():
            if session.state == "closed":
                continue
            item = {
                "sid": session.sid,
                "gameid": session.gameid,
                "started_at": session.started_at,
                "state": session.state,
                "group_id": session.group_id,
                "exit_deadline": session.exit_deadline,
                "exited_at": session.exited_at,
                "closed_at": session.closed_at,
            }
            item.update(self._meta().get((group_id, sid), {}))
            payload.setdefault(group_id, {})[sid] = item
        return payload

    def load(self, payload: Optional[Dict[str, Any]]):
        restored, meta = {}, {}
        for group_id, sids in (payload or {}).items():
            if not isinstance(sids, dict):
                raise ValueError("群会话格式异常")
            for sid, item in sids.items():
                if not isinstance(item, dict):
                    raise ValueError("游戏会话格式异常")
                state = item.get("state", "playing")
                if state == "closed":
                    continue
                session = PlayingSession(
                    sid=str(item.get("sid") or sid),
                    gameid=str(item.get("gameid") or ""),
                    started_at=int(item.get("started_at") or 0),
                    state=state,
                    group_id=str(item.get("group_id") or group_id),
                    exit_deadline=item.get("exit_deadline"),
                    exited_at=item.get("exited_at"),
                    closed_at=item.get("closed_at"),
                )
                if (type(item.get("gameid")) not in (str, int)
                        or type(item.get("started_at")) not in (str, int)
                        or any(item.get(field) is not None and not isinstance(item[field], str)
                               for field in ("player_name", "game_name", "avatar_url"))
                        or not session.gameid.strip() or session.gameid == "0" or session.started_at <= 0
                        or session.group_id != group_id or session.sid != sid
                        or state not in ("playing", "confirming_exit")
                        or (state == "confirming_exit" and type(session.exit_deadline) is not int)
                        or any(value is not None and type(value) is not int
                               for value in (session.exit_deadline, session.exited_at, session.closed_at))):
                    raise ValueError("游戏会话缺少有效字段")
                restored[self._key(group_id, sid)] = session
                meta[self._key(group_id, sid)] = {
                    "player_name": item.get("player_name") or str(sid),
                    "game_name": item.get("game_name") or "未知游戏",
                    "avatar_url": item.get("avatar_url"),
                }

        self._sessions().clear()
        self._sessions().update(restored)
        self._meta().clear()
        self._meta().update(meta)

    def _sessions(self) -> Dict[SessionKey, PlayingSession]:
        sessions = getattr(self._plugin, "playing_sessions", None)
        if sessions is None:
            sessions = {}
            self._plugin.playing_sessions = sessions
        return sessions

    def _meta(self) -> Dict[SessionKey, Dict[str, Any]]:
        meta = getattr(self._plugin, "_session_meta", None)
        if meta is None:
            meta = {}
            self._plugin._session_meta = meta
        return meta

    @staticmethod
    def _key(group_id, sid) -> SessionKey:
        return (str(group_id), str(sid))

    def _store(self, group_id, sid, session: Optional[PlayingSession]):
        key = self._key(group_id, sid)
        if session is None or session.state == "closed":
            self._sessions().pop(key, None)
        else:
            self._sessions()[key] = session

    def _apply_closed(self, event, *, skip_push):
        self._on_closed(event.session, skip_push=skip_push)
        self._meta().pop(self._key(event.session.group_id, event.session.sid), None)

    async def _dispatch(self, event, *, player_name, current_game_name, status, skip_push, round_id=None):
        if event.kind == "closed":
            self._apply_closed(event, skip_push=skip_push)
            return
        if event.kind == "started":
            key = self._key(event.session.group_id, event.session.sid)
            self._meta()[key] = {
                "player_name": player_name or event.session.sid,
                "game_name": current_game_name or "未知游戏",
                "avatar_url": (status or {}).get("avatarfull") or (status or {}).get("avatar"),
            }
            await self._on_started(
                event.session,
                player_name=player_name,
                game_name=current_game_name,
                status=status,
                skip_push=skip_push,
                round_id=round_id,
            )
            return
        if event.kind == "fluctuation":
            self._on_resumed(event.session, player_name=player_name, skip_push=skip_push)

    def _on_closed(self, session: PlayingSession, *, skip_push: bool):
        plugin = self._plugin
        key = self._key(session.group_id, session.sid)
        meta = self._meta().get(key, {})
        game_name = meta.get("game_name") or "未知游戏"
        player_name = meta.get("player_name") or session.sid
        duration_min = session.duration_min
        ranking = getattr(plugin, "ranking_service", None)
        if ranking is not None:
            ranking.record_closed(
                session.sid,
                session.gameid,
                game_name,
                session.started_at,
                session.exited_at or session.closed_at,
                duration_min,
                session.group_id,
            )
        else:
            record_playtime = getattr(plugin, "_record_playtime", None)
            record_session = getattr(plugin, "_record_session", None)
            if callable(record_playtime):
                record_playtime(session.sid, session.gameid, game_name, duration_min)
            if callable(record_session):
                record_session(
                    sid=session.sid,
                    gameid=session.gameid,
                    game_name=game_name,
                    start_time=session.started_at,
                    end_time=session.exited_at or session.closed_at,
                    duration_min=duration_min,
                    group_id=session.group_id,
                )
        last_quit = plugin.group_last_quit_times.setdefault(session.group_id, {})
        last_quit.setdefault(session.sid, {})[session.gameid] = int(session.closed_at or session.exited_at or 0)

        task_key = (session.group_id, session.sid, session.gameid)
        poll_task = getattr(plugin, "achievement_poll_tasks", {}).pop(task_key, None)
        if poll_task:
            poll_task.cancel()
        # 结束瞬间捕获旧成就快照，传给延迟补偿作为对比基准（不被下面的 pop 清掉）
        snap = getattr(plugin, "achievement_snapshots", {}).get(task_key)
        getattr(plugin, "achievement_snapshots", {}).pop(task_key, None)
        achievement_monitor = getattr(plugin, "achievement_monitor", None)
        if achievement_monitor is not None:
            achievement_monitor.clear_game_achievements(session.group_id, session.sid, session.gameid)

        monitor_on = getattr(plugin, "group_monitor_enabled", {}).get(session.group_id, True)
        if (not skip_push and monitor_on and not self._skip_game(session.gameid)
                and has_enabled_recipient(plugin, session.group_id, session.sid, "end")):
            last_state = plugin.group_last_states.get(session.group_id, {}).get(session.sid) or {}
            enqueue_notifications(plugin, session.group_id, [{
                "type": "end",
                "name": player_name,
                "game": game_name,
                "duration_str": format_play_duration(duration_min),
                "sid": session.sid,
                "gameid": session.gameid,
                "quit_time": session.exited_at or session.closed_at,
                "duration_min": duration_min,
                "avatar_url": meta.get("avatar_url") or last_state.get("avatarfull") or last_state.get("avatar"),
                "tip_text": plugin._end_game_tip(duration_min),
            }])
        if not skip_push and monitor_on:
            delayed = getattr(plugin, "achievement_delayed_final_check", None)
            if delayed is not None:
                result = delayed(session.group_id, session.sid, session.gameid, player_name, game_name, achievements_a=snap)
                if asyncio.iscoroutine(result):
                    try:
                        asyncio.get_running_loop()
                    except RuntimeError:
                        pass
                    else:
                        asyncio.create_task(result)

    def _duplicate_start(self, session):
        now = time.monotonic()
        recent = getattr(self, "_recent_starts", {})
        key = (session.group_id, session.sid, session.gameid)
        if key in recent and now - recent[key] < 10:
            return True
        self._recent_starts = {k: t for k, t in recent.items() if now - t < 10}
        self._recent_starts[key] = now
        return False

    async def _on_started(self, session: PlayingSession, *, player_name, game_name, status, skip_push, round_id):
        plugin = self._plugin
        recent = plugin.group_recent_games.setdefault(session.group_id, [])
        if session.gameid not in recent:
            recent.append(session.gameid)
            if len(recent) > 8:
                recent.pop(0)
        monitor_on = getattr(plugin, "group_monitor_enabled", {}).get(session.group_id, True)
        if (not skip_push and monitor_on and not self._skip_game(session.gameid)
                and has_enabled_recipient(plugin, session.group_id, session.sid, "start")
                and not self._duplicate_start(session)):
            enqueue_notifications(plugin, session.group_id, [{
                "type": "start",
                "name": player_name or session.sid,
                "game": game_name or "未知游戏",
                "sid": session.sid,
                "gameid": session.gameid,
                "status": status or {},
                "start_time": session.started_at,
                "_event_id": ("start", session.sid, session.gameid, session.started_at),
                "_round_id": round_id,
            }])

    async def _ensure_achievement_poll(self, session: PlayingSession, *, player_name, game_name):
        plugin = self._plugin
        if not plugin.config.get("enable_achievement_poll", True):
            return
        if self._skip_game(session.gameid):
            return
        key = (session.group_id, session.sid, session.gameid)
        if key in getattr(plugin, "achievement_poll_tasks", {}):
            return
        monitor = getattr(plugin, "achievement_monitor", None)
        if monitor is None:
            return
        achievements = await monitor.get_player_achievements(
            plugin.API_KEY, session.group_id, session.sid, session.gameid,
            game_name=game_name,
        )
        if (self.get(session.group_id, session.sid) is not session or getattr(plugin, "_poll_stopping", False)
                or not getattr(plugin, "group_monitor_enabled", {}).get(session.group_id, True)
                or (hasattr(plugin, "monitor_admin") and (
                    session.group_id not in plugin.running_groups
                    or session.sid not in plugin.group_steam_ids.get(session.group_id, ())))):
            return
        plugin.achievement_snapshots[key] = list(achievements or [])
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        plugin.achievement_poll_tasks[key] = asyncio.create_task(
            plugin.achievement_periodic_check(
                session.group_id, session.sid, session.gameid, player_name, game_name
            )
        )

    def _on_resumed(self, session: PlayingSession, *, player_name, skip_push):
        plugin = self._plugin
        if skip_push or self._skip_game(session.gameid):
            return
        # 无覆盖时保留旧配置的快速退出；有覆盖时不能在展开分发群前截断。
        overrides = getattr(plugin, "notification_overrides", None)
        if not overrides and (
            not plugin.config.get("enable_network_fluctuation_notify", True)
            or in_quiet_hours(plugin.config)
        ):
            return
        event = {"type": "network", "sid": session.sid}
        notify_sessions = plugin._get_notify_sessions(session.group_id, session.sid)
        if overrides:
            now = datetime.now()
            notify_sessions = [
                target for target in notify_sessions if target_allows(plugin, target, event, now)
            ]
        if not notify_sessions:
            return
        # 取当前游戏名（来自开始会话时缓存的 meta）
        _meta = self._meta().get(self._key(session.group_id, session.sid), {}) or {}
        game_name = _meta.get("game_name") or session.gameid

        async def _notify():
            from astrbot.api.event import MessageChain
            from astrbot.api.message_components import Plain

            name = player_name or session.sid
            for session_key in notify_sessions:
                try:
                    # 前一个目标发送期间可能进入静默或关闭播报，已筛掉的目标不补发。
                    if not target_allows(plugin, session_key, event, datetime.now()):
                        continue
                    if session_key not in plugin._get_notify_sessions(session.group_id, session.sid):
                        continue
                    from ...shared.utils.notify_session import send_group_message
                    await send_group_message(
                        plugin, session_key,
                        MessageChain([Plain(f"📡 网络波动：{name} 在游玩 {game_name} 时重启游戏/网络波动了")]),
                    )
                except Exception:
                    pass

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        asyncio.create_task(_notify())

    def _skip_game(self, gameid) -> bool:
        plugin = self._plugin
        return should_skip_game(getattr(plugin, "config", {}) or {}, gameid)
