import asyncio
import time
from datetime import datetime

from astrbot.api.event import MessageChain
from astrbot.api.message_components import Image, Plain

from ...domain.monitoring.notification_policy import resolve_notification_policy
from ...shared.config_policy import config_bool
from ...shared.fonts import resolve_font_path
from ...shared.logging import logger
from ...shared.utils.notify_session import (
    group_notification_target, group_transport_block_reason, notification_adapter,
    send_group_message, session_group,
)
from ...shared.utils.quiet_hours import hour_in_window, in_quiet_hours
from ...infrastructure.persistence.achievement_blacklist_store import (
    REASON_FETCH_FAILED,
    SOURCE_AUTO,
)
from ...presentation.renderers.glass_theme import resolve_plugin_style


class _PendingSnapshot(list):
    """仍可作为旧版成就列表比较；失败目标跟随同局快照迁移、结束和清理。"""

    def __init__(self, baseline, pending):
        super().__init__(baseline)
        self.pending = pending


class AchievementTrackingMixin:
    """成就轮询、结束补偿和成就通知的应用层编排。"""

    async def achievement_periodic_check(self, group_id, sid, gameid, player_name, game_name):
        key = (group_id, sid, gameid)
        try:
            while True:
                await asyncio.sleep(1200)
                if self._achievement_is_blacklisted(gameid):
                    logger.info(f"[成就定时对比] 游戏 {gameid} 已在黑名单，跳过轮询")
                    break
                achievements_a = self.achievement_snapshots.get(key)
                achievements_b = await self.achievement_monitor.get_player_achievements(
                    self.API_KEY, group_id, sid, gameid, game_name=game_name
                )
                today = time.strftime('%Y-%m-%d')
                fail_key = (gameid, today)
                if achievements_b is None:
                    cnt = self.achievement_fail_count.get(fail_key, 0) + 1
                    self.achievement_fail_count[fail_key] = cnt
                    if cnt >= 10 and getattr(self, "config", {}).get("enable_failure_blacklist", True):
                        self._blacklist_game(gameid, game_name)
                        break
                    continue
                if achievements_a is not None:
                    new_achievements = set(achievements_b) - set(achievements_a)
                    if new_achievements:
                        logger.info(f"[成就定时对比] {player_name} 在 {game_name} 解锁新成就：{', '.join(new_achievements)}")
                        delivered = await self.notify_new_achievements(
                            group_id, sid, player_name, gameid, game_name, new_achievements,
                            baseline=achievements_a,
                        )
                        if delivered and self.achievement_snapshots.get(key) is achievements_a:
                            self.achievement_snapshots[key] = list(achievements_b)
                    else:
                        logger.info(f"[成就定时对比] {player_name} 在 {game_name} 未发现新成就")
        except asyncio.CancelledError:
            logger.info(f"[成就定时对比] 任务已取消 group_id={group_id} sid={sid} gameid={gameid}")
        except Exception as e:
            logger.error(f"[成就定时对比] group_id={group_id} sid={sid} gameid={gameid} 异常: {e}")
        finally:
            task = getattr(self, "achievement_poll_tasks", {}).get(key)
            if task is asyncio.current_task():
                self.achievement_poll_tasks.pop(key, None)

    async def achievement_delayed_final_check(self, group_id, sid, gameid, player_name, game_name, achievements_a=None):
        key = (group_id, sid, gameid)
        await asyncio.sleep(300)
        if self._achievement_is_blacklisted(gameid):
            logger.info(f"[成就结束冗余对比] 游戏 {gameid} 已在黑名单，跳过轮询")
            return
        # 优先使用结束瞬间捕获的基准；未传（兼容旧调用）则读全局快照
        if achievements_a is None:
            achievements_a = self.achievement_snapshots.get(key)
        achievements_b = await self.achievement_monitor.get_player_achievements(
            self.API_KEY, group_id, sid, gameid, game_name=game_name
        )
        fail_key = (gameid, time.strftime('%Y-%m-%d'))
        if achievements_b is None:
            cnt = self.achievement_fail_count.get(fail_key, 0) + 1
            self.achievement_fail_count[fail_key] = cnt
            if cnt >= 10:
                self._blacklist_game(gameid, game_name)
            return
        delivered = True
        if achievements_a is not None:
            new_achievements = set(achievements_b) - set(achievements_a)
            if new_achievements:
                logger.info(f"[成就结束冗余对比] {player_name} 在 {game_name} 解锁新成就：{', '.join(new_achievements)}")
                delivered = await self.notify_new_achievements(
                    group_id, sid, player_name, gameid, game_name, new_achievements,
                    baseline=achievements_a,
                )
            else:
                logger.info(f"[成就结束冗余对比] {player_name} 在 {game_name} 未发现新成就")
        # 若该 key 已被新的成就轮询/会话占用（如重开同游戏或 A→B→A 切回），则跳过清理，避免误清新局数据。
        if key in getattr(self, "achievement_poll_tasks", {}):
            return
        if delivered:
            self.achievement_snapshots.pop(key, None)
            self.achievement_monitor.clear_game_achievements(group_id, sid, gameid)

    def _achievement_sessions(self, group_id, steamid):
        resolver = getattr(self, "_get_notify_sessions", None)
        if callable(resolver):
            return resolver(group_id, steamid)
        # 仅承载成就编排、未混入通知路由的调用方：保留直订群 + 推送群的旧解析。
        sessions = {}
        routes = getattr(self, "notify_sessions", {}) or {}
        push_groups = (getattr(self, "push_groups", {}) or {}).get(steamid, [])
        for gid in (group_id, *push_groups):
            session = routes.get(gid)
            adapter = notification_adapter(getattr(self, "context", None), session)
            target = group_notification_target(session, adapter=adapter, group_id=gid)
            if target is not None and not group_transport_block_reason(adapter, target[1]):
                sessions.setdefault(target, session)
        return list(sessions.values())

    def _achievement_targets(self, group_id, steamid):
        sessions = self._achievement_sessions(group_id, steamid)
        config = getattr(self, "config", None) or {}
        global_quiet = in_quiet_hours(config)
        now = datetime.now()
        overrides = getattr(self, "notification_overrides", None)
        group_achievement = getattr(self, "group_achievement_enabled", None)
        allowed = []
        for session in sessions:
            policy = resolve_notification_policy(
                config, recipient_group_id=session_group(self, session),
                sid=steamid, kind="achievement", overrides=overrides,
                group_achievement_enabled=group_achievement,
            )
            if not policy.enabled:
                continue
            if policy.quiet_source == "global":
                quiet = global_quiet
            else:
                quiet = policy.quiet_hours is not None and hour_in_window(
                    policy.quiet_hours[0], policy.quiet_hours[1], now.hour,
                )
            if not quiet:
                allowed.append(session)
        return sessions, allowed

    async def notify_new_achievements(
        self, group_id, steamid, player_name, gameid, game_name, new_achievements, *, baseline=None,
    ):
        if not new_achievements:
            return True
        if not getattr(self, "notification_overrides", None) and in_quiet_hours(self.config):
            return True
        sessions, allowed = self._achievement_targets(group_id, steamid)
        if not sessions:
            logger.warning("成就通知无有效会话，已跳过")
            return False

        key = (group_id, steamid, gameid)
        snapshots = getattr(self, "achievement_snapshots", {})
        if baseline is None:
            baseline = snapshots.get(key)
        pending = getattr(baseline, "pending", {})
        # 已成功或静默消费的旧成就不再广播；新成就仍面向所有当前可投递目标。
        batches = {}
        for session in allowed:
            items = tuple(item for item in new_achievements if item not in pending or session in pending[item])
            if items:
                batches.setdefault(items, []).append(session)
        if not batches:
            return True

        details = self.achievement_monitor.details_cache.get((group_id, gameid))
        if not details:
            try:
                details = await self.achievement_monitor.get_achievement_details(
                    group_id, gameid, lang="schinese", api_key=self.API_KEY, steamid=steamid
                )
            except Exception:
                details = None
                logger.warning("获取成就详情失败")
        if details and game_name:
            for detail in details.values():
                detail["game_name"] = game_name

        send_image = config_bool(getattr(self, "config", None) or {}, "notify_send_image")
        unlocked_set = None
        if send_image and details:
            unlocked_set = await self.achievement_monitor.get_player_achievements(
                self.API_KEY, group_id, steamid, gameid, game_name=game_name
            )
            if not unlocked_set:
                unlocked_set = set(baseline or ())

        async def send_one(session, parts):
            try:
                return await send_group_message(self, session, MessageChain(parts))
            except Exception:
                logger.error("发送成就通知失败")
                return False

        # 空集合也要保留：同批另一项失败时，已消费的成就不能再次发给任何群。
        remaining = {item: set() for item in new_achievements}
        for items, targets in batches.items():
            parts = await self._achievement_message(
                group_id, steamid, player_name, gameid, game_name, details, unlocked_set,
                items[:self.max_achievement_notifications], send_image,
            )
            # 查询详情、渲染或上批发送期间可能撤销分发关系或进入静默。
            _, current = self._achievement_targets(group_id, steamid)
            targets = [session for session in targets if session in current]
            if parts:
                results = await asyncio.gather(*(send_one(session, parts) for session in targets))
                targets = [session for session, ok in zip(targets, results) if not ok]
            for item in items:
                remaining[item].update(targets)

        if not any(remaining.values()):
            return True
        if baseline is not None and snapshots.get(key) is baseline:
            snapshots[key] = _PendingSnapshot(baseline, remaining)
        return False

    async def _achievement_message(
        self, group_id, steamid, player_name, gameid, game_name, details, unlocked_set,
        achievements_to_notify, send_image,
    ):
        config = getattr(self, "config", None) or {}
        msg_parts = []
        if config_bool(config, "notify_send_text"):
            text = f"🏆【{player_name}】在 {game_name} 解锁成就："
            if not send_image and achievements_to_notify:
                details_by_name = details or {}
                text += "\n" + "\n".join(
                    f"• {details_by_name.get(apiname, {}).get('name') or apiname}"
                    for apiname in achievements_to_notify
                )
            msg_parts.append(Plain(text))

        if send_image and details:
            try:
                img_bytes = await self.achievement_monitor.render_achievement_image(
                    details, set(achievements_to_notify), player_name=player_name,
                    steamid=steamid, appid=gameid, unlocked_set=unlocked_set or set(),
                    font_path=resolve_font_path("NotoSansHans-Regular.otf"),
                    group_id=group_id,
                    style=resolve_plugin_style(getattr(self, "config", None)),
                    version=getattr(self, "_plugin_version", None),
                )
                if img_bytes:
                    msg_parts.append(Image.fromBytes(img_bytes))
            except Exception as e:
                logger.error(f"成就图片渲染失败: {e}")

        if not msg_parts:
            logger.warning("成就通知没有可发送内容 (group_id=%s, steamid=%s)", group_id, steamid)
        return msg_parts

    def _achievement_is_blacklisted(self, gameid) -> bool:
        """黑名单判断统一走 AchievementMonitor，避免插件级与监视器两套集合不同步。"""
        monitor = getattr(self, "achievement_monitor", None)
        if monitor is None:
            return False
        checker = getattr(monitor, "is_blacklisted", None)
        if callable(checker):
            return bool(checker(gameid))
        return str(gameid) in getattr(monitor, "achievement_blacklist", set())

    def _blacklist_game(self, gameid, game_name: str = "") -> bool:
        """当天失败 10 次后拉黑并落盘（含原因与游戏名，重启后保留）。"""
        monitor = getattr(self, "achievement_monitor", None)
        if not getattr(self, "config", {}).get("enable_failure_blacklist", True):
            return False
        adder = getattr(monitor, "add_to_blacklist", None) if monitor is not None else None
        if not callable(adder):
            logger.warning(f"[成就黑名单] 成就监控未初始化，无法持久化 gameid={gameid}")
            return False
        added = adder(
            gameid,
            reason=REASON_FETCH_FAILED,
            game_name=game_name,
            source=SOURCE_AUTO,
        )
        logger.info(
            f"[成就黑名单] 游戏 {gameid} 当天累计获取失败10次"
            f"{'，已加入黑名单' if added else '，已在黑名单中'}"
        )
        return bool(added)

    def purge_achievement_runtime_state(self, appids) -> None:
        """删除黑名单条目后同步清理失败计数与成就详情缓存，避免立即被重新拉黑。"""
        wanted = {str(item) for item in (appids or [])}
        if not wanted:
            return

        fail_count = getattr(self, "achievement_fail_count", None)
        if isinstance(fail_count, dict):
            for key in list(fail_count):
                gameid = key[0] if isinstance(key, (tuple, list)) and key else key
                if str(gameid) in wanted:
                    fail_count.pop(key, None)

        monitor = getattr(self, "achievement_monitor", None)
        cache = getattr(monitor, "details_cache", None)
        if isinstance(cache, dict):
            for key in list(cache):
                appid = key[1] if isinstance(key, (tuple, list)) and len(key) > 1 else key
                if str(appid) in wanted:
                    cache.pop(key, None)
