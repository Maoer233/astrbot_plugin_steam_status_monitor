import asyncio
import time
from asyncio import Lock as _AsyncLock
from collections.abc import Mapping
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from math import ceil
from time import monotonic
from uuid import uuid4

from ...domain.monitoring.notification_policy import resolve_notification_policy
from ...domain.monitoring.polling import PollRound
from ...infrastructure.clients.status_keys import available_index, unavailable_reason
from ...shared.logging import logger


MANUAL_POLL_INTERVAL = 60
POLL_ALERT_THRESHOLD = 3
POLL_ALERT_TIMEOUT = 3


def valid_alert_recipient(context, target):
    """Only an explicit, verifiable administrator private session may receive alerts."""
    parts = target.split(":") if isinstance(target, str) else []
    if (len(parts) != 3 or parts[1] != "FriendMessage"
            or not all(part and part.isprintable() and not any(c.isspace() for c in part)
                       for part in parts)):
        return False
    try:
        admins = context.get_config(target).get("admins_id")
    except Exception:
        return False
    return isinstance(admins, (list, tuple)) and any(
        type(uid) in (str, int) and str(uid) == parts[2] for uid in admins
    )


def _auto_rank_enabled(plugin):
    from ...shared.config_policy import config_bool
    return config_bool(getattr(plugin, "config", None), "rank_push_enabled")


class PollingTrackingMixin:
    """Global polling scheduling and startup initialization orchestration."""

    @property
    def _poll_gate(self):
        if not hasattr(self, "_poll_execution_lock"):
            lock = getattr(asyncio, "Lock", None)
            self._poll_execution_lock = lock() if lock is not None else _AsyncLock()
        return self._poll_execution_lock

    @_poll_gate.setter
    def _poll_gate(self, value):
        self._poll_execution_lock = value

    # ------------------------------------------------------------------
    # PR74：共享轮询范围、多 Key 调度、手动刷新与诊断
    # ------------------------------------------------------------------

    def _poll_targets(self):
        """与主循环共用同一范围；读取计划不创建空调度表。"""
        for gid in list(self.running_groups):
            if self.group_monitor_enabled.get(gid, True):
                schedule = self.next_poll_time.get(gid, {})
                for sid in self.group_steam_ids.get(gid, ()):
                    yield gid, sid, schedule.get(sid, 0)

    def _due_players(self, now):
        pending = getattr(self, "_presence_pending_offline", None) or {}
        due = {}
        for gid, sid, deadline in self._poll_targets():
            # Presence 待定（下线防抖）中的玩家每个整分钟都要复查，即使自然档位未到。
            if now is None or deadline <= now or str(sid) in pending:
                due.setdefault(gid, {})[sid] = None
        return {gid: list(players) for gid, players in due.items()}

    def poll_diagnostics(self):
        """下次计划是主循环检查到期玩家的整分钟，不承诺此时一定有可用 Key。"""
        earliest = min((due for _, _, due in self._poll_targets()), default=None)
        next_at = None
        if earliest is not None:
            resume = max(time.time(), getattr(self, "_poll_pause_until", 0))
            next_at = max(int(resume) // 60 + 1, ceil(earliest / 60)) * 60
        last = getattr(self, "_last_poll_round", None)
        return {
            "in_progress": self._poll_gate.locked() or bool(getattr(self, "_polls_in_progress", 0)),
            "last": last.snapshot() if last else None,
            "next_poll_at": next_at,
        }

    @asynccontextmanager
    async def _poll_round(self, source, ids):
        current = PollRound(source, time.time(), len(ids))
        self._polls_in_progress = getattr(self, "_polls_in_progress", 0) + 1
        self._latest_poll = current
        try:
            yield current
        except asyncio.CancelledError:
            current.reasons.add("cancelled")
            raise
        except Exception:
            current.reasons.add(current.stage)
            raise
        finally:
            self._polls_in_progress -= 1
            current.finished_at = time.time()
            # 启动初始化与整分钟轮询可能重叠，较早的慢请求不覆盖新结果。
            if self._latest_poll is current:
                self._last_poll_round = current
                if source in ("scheduled", "manual"):
                    await self._observe_poll_health(current.snapshot())

    async def _observe_poll_health(self, result):
        """每次持续故障只在跨过阈值时尝试一次；不把发送异常算进轮询。"""
        outcome = result["outcome"]
        if outcome == "cancelled" or result["reasons"] == ["scope_changed"]:
            return
        previous = getattr(self, "_poll_failure_streak", 0)
        if outcome == "success":
            self._poll_failure_streak = 0
            if previous >= POLL_ALERT_THRESHOLD:
                logger.info("[轮询] 状态轮询已恢复")
            return
        self._poll_failure_streak = previous + 1
        if self._poll_failure_streak != POLL_ALERT_THRESHOLD:
            return

        # 仅使用既有分类生成固定文案，不转发异常、标识符或服务端响应。
        reasons = result["reasons"]
        if "all_cooling" in reasons:
            detail = "全部 Key 冷却中，请等待冷却结束"
        elif "auth" in reasons or "no_key" in reasons or "disabled" in reasons:
            detail = "请检查 Key 和请求次数配置"
        elif "rate_limited" in reasons:
            detail = "请求受限，请检查轮询频率"
        elif "process" in reasons or "settle" in reasons:
            detail = "请检查状态处理、结算和通知日志"
        elif "missing_players" in reasons:
            detail = "部分玩家未返回，请检查监控关系与可见性"
        else:
            detail = "请检查请求状态和网络连接"
        message = (
            f"[Steam 监控] 连续 {POLL_ALERT_THRESHOLD} 轮未全部成功，"
            f"最近一轮返回 {result['received']}/{result['requested']} 人。"
            f"{detail}。详情见连接测试 → 轮询诊断。"
        )
        logger.warning(message)
        target = getattr(self, "config", {}).get("poll_alert_session")
        if not target or getattr(self, "_poll_stopping", False):
            return
        try:
            if not valid_alert_recipient(self.context, target):
                logger.warning("[轮询] 未确认收件人为宿主管理员，已跳过，本次故障不再补发")
                return
            from astrbot.api.event import MessageChain
            from astrbot.api.message_components import Plain

            sent = await asyncio.wait_for(
                self.context.send_message(target, MessageChain([Plain(message)])),
                timeout=POLL_ALERT_TIMEOUT,
            )
            if sent is False:
                logger.warning("[轮询] 管理员提醒未送达，本次故障不再补发")
        except Exception:
            logger.warning("[轮询] 管理员身份核验或提醒发送异常，本次故障不再补发")

    def manual_poll_wait(self):
        return max(0, ceil(getattr(self, "_manual_poll_after", 0) - monotonic()))

    async def manual_poll(self, *, steam_id=None):
        """只允许当前运行中的主监控目标；拒绝并发请求，不排队补发。"""
        startup = getattr(self, "_init_poll_task", None)
        if getattr(self, "_poll_stopping", False) or (startup is not None and not startup.done()):
            return "busy", None
        if self._poll_gate.locked() or getattr(self, "_polls_in_progress", 0):
            return "busy", None
        async with self._poll_gate:
            if self.manual_poll_wait():
                return "waiting", None
            if self.RETRY_TIMES <= 0:
                return "disabled", None
            if available_index(self) is None:
                return unavailable_reason(self), None
            targets = self._due_players(None)
            if steam_id is not None:
                targets = {gid: [steam_id] for gid, ids in targets.items() if steam_id in ids}
                if len(targets) != 1:
                    return "empty", None
            if not targets:
                return "empty", None
            # 跨管理员共享额度。失败或取消也不退还；子任务由请求等待，卸载时可单独取消。
            self._manual_poll_after = monotonic() + MANUAL_POLL_INTERVAL
            self._manual_poll_single = steam_id is not None
            self._manual_poll_task = asyncio.create_task(self._run_shared_poll(targets, "manual"))
            try:
                return "accepted", await self._manual_poll_task
            finally:
                self._manual_poll_task = None
                self._manual_poll_single = False

    async def _run_scheduled_poll(self, group_sids=None):
        # 手动轮询覆盖全部运行目标，并负责到期结算；不积压整分钟的旧快照。
        if getattr(self, "_manual_poll_task", None) is not None and not getattr(self, "_manual_poll_single", False):
            return None
        async with self._poll_gate:
            if group_sids is None:
                group_sids = self._due_players(time.time())
            return await self._run_shared_poll(group_sids, "scheduled")

    async def _tick_and_flush(self):
        # 离线玩家可能数十分钟才再次入轮询。先结算并发送结束卡，避免迟于下一局开始。
        await self.session_service.tick_due(int(time.time()))
        await self._flush_pending_end_notifications()

    async def _run_shared_poll(self, group_sids, source):
        all_sids = list(dict.fromkeys(sid for ids in group_sids.values() for sid in ids))
        if not all_sids:
            await self._tick_and_flush()
            return None
        round_id = uuid4().hex
        async with self._poll_round(source, all_sids) as current:
            current.stage = "settle"
            await self._tick_and_flush()
            current.stage = "fetch"
            started_at = time.time()
            if source == "manual":
                global_status_map = await self._fetch_statuses_while_ticking(all_sids, retry=1)
            else:
                global_status_map = await self._fetch_statuses_while_ticking(all_sids)
            observed_at = time.time()
            if not isinstance(global_status_map, Mapping):
                global_status_map = {}
            current.observe_batch(all_sids, global_status_map)
            # 主轮询路径：同一 SID 的 Presence 只应用一次，先于逐群会话/推送处理。
            # 裸 fake 只绑定本方法时没有该 helper，跳过 Presence 批处理仍可完成会话处理。
            watchers_fn = getattr(self, "_poll_watchers", None)
            apply_presence = getattr(self, "_apply_presence_observations", None)
            if callable(watchers_fn) and callable(apply_presence):
                watchers = watchers_fn(self.running_groups)
                observed_watchers = {sid: watchers[sid] for sid in all_sids if sid in watchers}
                apply_presence(
                    global_status_map, observed_watchers, observed_at=observed_at,
                    request_started_at=started_at, round_id=round_id,
                )

            processed = set()

            async def query_one_group(gid, sids):
                def active(sid):
                    return (gid in self.running_groups and self.group_monitor_enabled.get(gid, True)
                            and sid in getattr(self, "group_steam_ids", {gid: sids}).get(gid, ()))

                selected = [sid for sid in sids if active(sid)]
                if len(selected) != len(sids):
                    current.reasons.add("scope_changed")
                sids = selected
                tasks = [
                    self.check_status_change(
                        gid, single_sid=sid, status_override=global_status_map.get(sid),
                        observed_at=observed_at, round_id=round_id,
                    )
                    for sid in sids
                ]
                results = await asyncio.gather(*tasks, return_exceptions=True)
                lines = []
                for sid, msg in zip(sids, results):
                    if not active(sid):
                        current.reasons.add("scope_changed")
                        continue
                    if hasattr(self, "group_steam_ids"):
                        history = self.__dict__.setdefault("_player_poll", {})
                        entry = history.setdefault(sid, {})
                        entry["attempt"] = int(time.time())
                        if isinstance(msg, BaseException) or not global_status_map.get(sid):
                            entry["failures"] = entry.get("failures", 0) + 1
                            entry["reason"] = ("processing" if isinstance(msg, BaseException) else
                                               ", ".join(sorted(current.reasons)) or "missing_players")
                        else:
                            entry.update(success=entry["attempt"], failures=0, reason="")
                    if isinstance(msg, BaseException):
                        current.processing_errors += 1
                        continue
                    if global_status_map.get(sid):
                        processed.add(sid)
                        current.processed = len(processed)
                    if msg:
                        lines.append(msg)
                if lines and source == "scheduled":
                    round_logs = getattr(self, "_last_round_logs", None)
                    if round_logs is not None:
                        round_logs.append((gid, "\n".join(lines)))

            groups = [query_one_group(gid, sids) for gid, sids in group_sids.items()]
            results = await asyncio.gather(*groups, return_exceptions=True)
            current.processing_errors += sum(isinstance(result, BaseException) for result in results)
            if current.processing_errors:
                logger.error("[轮询] 状态处理异常：%s 项", current.processing_errors)
            current.stage = "settle"
            # 本轮快照已刷新 last_seen_offline_at，再结算下线待定：
            # 避免用上一轮旧快照在窗口末尾误报离线，也避免重启后首轮快照前误结算。
            self._settle_pending_offline_presence(int(time.time()))
            # 统一 flush 本轮收集的所有通知（开始游戏 + 延迟退出的结束游戏 + 上下线），合并发送
            await self._flush_pending_end_notifications()
        return current.snapshot()

    # ------------------------------------------------------------------
    # 启动初始化：与 PR74 的 PollRound/诊断对齐，保留 PR73 的 SID 级 Presence
    # ------------------------------------------------------------------

    async def init_poll_time_once(self):
        self._startup_unobserved = {
            (str(group_id), str(sid))
            for group_id, steam_ids in self.group_steam_ids.items()
            for sid in steam_ids
        }
        is_stale = getattr(self, "_is_group_state_stale", None)
        self._startup_stale_groups = (
            {gid: is_stale(gid) for gid in self.group_steam_ids} if callable(is_stale) else {}
        )
        try:
            await asyncio.sleep(10)
            async with self._poll_gate:
                await self._init_poll_baseline()
        except asyncio.CancelledError:
            raise
        except Exception:
            # Failed or missing SIDs remain uninitialized. Their first known sample
            # silently rebuilds the baseline instead of replaying disk snapshots.
            logger.exception("[SteamStatusMonitor] 初始化查询失败，从后续有效快照安全重建基线")
        finally:
            getattr(self, "_startup_stale_groups", {}).clear()

    async def _init_poll_baseline(self):
        """Hydrate both Presence and per-group session baselines without notifications."""
        groups_by_sid = self._poll_watchers(self.group_steam_ids)
        unique_sids = list(groups_by_sid)
        async with self._poll_round("startup", unique_sids) as current:
            status_map = await self.fetch_player_statuses_batch(unique_sids) if unique_sids else {}
            if not isinstance(status_map, Mapping):
                status_map = {}
            current.observe_batch(unique_sids, status_map)
            # Disabled/removed records must not be reintroduced by a late response.
            current_watchers = self._poll_watchers(self.group_steam_ids)
            group_sids = self._polled_groups(groups_by_sid, current_watchers)
            observed_watchers = {sid: current_watchers[sid] for sid in groups_by_sid if sid in current_watchers}
            now = time.time()
            self._apply_presence_observations(status_map, observed_watchers, observed_at=now, skip_push=True)
            logs = await self._apply_group_observations(group_sids, status_map, now, skip_push=True)
            current.processed = len({sid for sid in unique_sids if status_map.get(sid)})
            if logs:
                logger.info("====== Steam状态监控初始化日志 ======\n" + "\n".join(
                    f"群{gid}：\n{lines}" for gid, lines in logs
                ) + "\n=====================================================")

    # ------------------------------------------------------------------
    # PR73（main）：SID 级 watcher 快照、Presence 批应用与逐群会话处理
    # ------------------------------------------------------------------

    def _poll_watchers(self, group_ids):
        """Snapshot unique watching groups per SID, preserving configured order."""
        groups_by_sid = {}
        for group_id in group_ids:
            if not self.group_monitor_enabled.get(str(group_id), True):
                continue
            for sid in dict.fromkeys(map(str, self.group_steam_ids.get(group_id, []))):
                groups_by_sid.setdefault(sid, []).append(group_id)
        return groups_by_sid

    @staticmethod
    def _polled_groups(selected, current_watchers):
        """Revalidate group membership after the network wait before applying snapshots."""
        group_sids = {}
        for sid, groups in selected.items():
            current_groups = current_watchers.get(sid, ())
            for group_id in groups:
                if group_id in current_groups:
                    group_sids.setdefault(group_id, []).append(sid)
        return group_sids

    async def _apply_group_observations(self, group_sids, status_map, observed_at, *, round_id=None, skip_push=False):
        checks = [(gid, sid) for gid, sids in group_sids.items() for sid in sids]
        results = await asyncio.gather(*(
            self.check_status_change(
                gid, single_sid=sid, status_override=status_map.get(sid),
                observed_at=observed_at, round_id=round_id, skip_push=skip_push,
            ) for gid, sid in checks
        ), return_exceptions=True)
        lines = {}
        for (gid, _), msg in zip(checks, results):
            if isinstance(msg, Exception):
                logger.error("[轮询] check_status_change 异常: %s (gid=%s)", msg, gid)
            elif msg:
                lines.setdefault(gid, []).append(msg)
        return [(gid, "\n".join(messages)) for gid, messages in lines.items()]

    def _select_polling_sids(self, now, watchers):
        """A pending SID is due at every whole-minute poll, even without normal polls."""
        pending = getattr(self, "_presence_pending_offline", None) or {}
        return {
            sid: due_groups
            for sid, groups in watchers.items()
            if (due_groups := [
                gid for gid in groups
                if sid in pending or now >= self.next_poll_time.get(gid, {}).get(sid, 0)
            ])
        }

    async def _poll_steam_batch(self, selected):
        if not selected:
            return []
        round_id = uuid4().hex
        status_map, started_at, observed_at = await self._fetch_status_batch(selected)
        watchers = self._poll_watchers(self.running_groups)
        group_sids = self._polled_groups(selected, watchers)
        # A single, synchronous SID update before any per-group await. The candidate
        # goes to every current watcher, including groups with longer natural polls.
        observed_watchers = {sid: watchers[sid] for sid in selected if sid in watchers}
        self._apply_presence_observations(
            status_map, observed_watchers, observed_at=observed_at,
            request_started_at=started_at, round_id=round_id,
        )
        return await self._apply_group_observations(group_sids, status_map, observed_at, round_id=round_id)

    async def _fetch_status_batch(self, selected):
        # Timestamp the start of this logical batch (before its first Steam request),
        # not the tick/selection time nor the time the response was consumed. A batch
        # spanning the deadline conservatively waits for the next post-deadline query.
        started_at = time.time()
        try:
            status_map = await self._fetch_statuses_while_ticking(list(selected))
        except Exception:
            logger.exception("[SteamStatusMonitor] 批量状态查询失败，本轮状态未知")
            status_map = {}
        return status_map if isinstance(status_map, Mapping) else {}, started_at, time.time()

    # ------------------------------------------------------------------
    # 每日排行榜调度与备份（PR74）
    # ------------------------------------------------------------------

    def _rank_push_allowed(self, now_dt, group_id=None):
        """榜单没有单个玩家；不指定接收群时只检查全局默认值。"""
        return _auto_rank_enabled(self) and resolve_notification_policy(
            getattr(self, "config", None), recipient_group_id=group_id, kind="rank",
            overrides=getattr(self, "notification_overrides", None) if group_id is not None else None,
        ).allows(now_dt)

    def _schedule_daily_rank(self, now_dt):
        if not _auto_rank_enabled(self):
            return
        due = now_dt.replace(hour=getattr(self, "rank_push_hour", 8),
                             minute=getattr(self, "rank_push_minute", 30), second=0, microsecond=0)
        if due > now_dt:
            due -= timedelta(days=1)
        if now_dt - due >= timedelta(minutes=5):
            return
        ranking = getattr(self, "ranking_service", None)
        if ranking is None or not getattr(self, "rank_push_groups", None):
            return
        date_key = ranking.day_key(-1, now=due)
        if due.hour != now_dt.hour and ranking.day_key(-1, now=now_dt) != date_key:
            return  # 不跨榜单换日边界补发
        if not date_key or self._last_rank_push_date == date_key:
            return

        # 按同一个 04:00 换日时钟先占位，全静默或部分失败均不补发。
        previous = self._last_rank_push_date
        self._last_rank_push_date = date_key
        try:
            if hasattr(self, "_save_rank_push_groups"):
                if self._save_rank_push_groups() is False:
                    raise OSError("rank schedule persistence failed")
        except OSError:
            self._last_rank_push_date = previous
            raise
        targets = self.rank_view.scheduled_targets(due)
        if due.hour != now_dt.hour:
            current = self.rank_view.scheduled_targets(now_dt)
            targets = {k: v for k, v in targets.items() if current.get(k) == v}
        if not targets:
            logger.info(f"[排行榜] 无可投递的订阅群，跳过自动推送 date={date_key}")
            return
        logger.info(f"[排行榜] 开始每日自动推送 date={date_key} 目标数={len(targets)}")
        self._rank_delivery_task = asyncio.create_task(self.rank_view.push_daily(scheduled_targets=targets))

    def _schedule_backup(self, now):
        keep = self.config.get("daily_monitor_backups", 0)
        day = now.date().isoformat()
        if type(keep) is not int or not 1 <= keep <= 30:
            self._backup_status = {"state": "disabled"}
            return
        last = getattr(self, "_backup_status", {})
        if (last.get("day"), last.get("keep")) != (day, keep):
            last = {}
        attempts = last.get("attempts", 0)
        if last.get("state") == "ok" or attempts >= 3:
            return
        from ...infrastructure.persistence.monitor_backup_store import MonitorBackupStore
        status = {"day": day, "keep": keep, "attempts": attempts + 1}
        store = MonitorBackupStore(self.data_dir)
        try:
            status["latest"] = store.daily(self, day, keep)
        except Exception as exc:
            status["state"] = "failed" if attempts >= 2 else "retry"
            status["reason"] = ("目录权限或磁盘写入失败" if isinstance(exc, OSError)
                                else "快照、来源索引或监控基线校验失败")
            if getattr(store, "latest", None):
                status["latest"] = store.latest
                status["reason"] = "新快照已核实，旧备份清理失败，请检查目录权限"
            logger.warning("[监控备份] 快照或清理失败（%s），请检查监控健康、目录权限和磁盘空间", type(exc).__name__)
        else:
            status["state"] = "ok"
            if getattr(store, "isolated", 0):
                status["isolated"] = store.isolated
                status["reason"] = f"已保留 {store.isolated} 份异常旧副本，请检查备份列表"
        self._backup_status = status

    async def daily_rank_loop(self):
        """Share one minute timer, not the failure or retry state."""
        while True:
            now = datetime.now()
            try:
                self._schedule_daily_rank(now)
            except Exception:
                logger.error("[排行榜] 调度失败，请检查推送配置及文件权限")
            try:
                PollingTrackingMixin._schedule_backup(self, now)
            except Exception:
                logger.error("[监控备份] 调度异常，请检查备份配置")
            await asyncio.sleep(60 - time.time() % 60)

    # ------------------------------------------------------------------
    # 主循环
    # ------------------------------------------------------------------

    async def global_poll_and_log_loop(self):
        '''全局定时并发查询所有群Steam状态，按动态间隔判断是否需要查询，40秒统一输出日志'''
        # Both tasks are explicitly owned by the plugin. Shielding avoids cancelling
        # hydration indirectly when the normal loop itself is cancelled.
        hydration_task = getattr(self, "_init_poll_task", None)
        if hydration_task is not None:
            await asyncio.shield(hydration_task)
        while True:
            try:
                # 计算距离下一个整分钟0秒的秒数
                now = time.time()
                next_minute = (int(now) // 60 + 1) * 60
                await asyncio.sleep(max(0, next_minute - now))
                now2 = time.time()
                # Do this even when no ordinary group poll is due, and before taking
                # fresh observations so an over-age pending item can never be revived.
                discard_pending = getattr(self, "_discard_stale_pending_presence", None)
                if callable(discard_pending) and discard_pending(now2):
                    self._save_presence_state()
                # 每日排行榜自动推送（以凌晨4:00为一天分界，推送时间可在配置中设定）
                now_dt = datetime.now()
                try:
                    self._schedule_daily_rank(now_dt)
                except Exception:
                    logger.error("[排行榜] 调度失败，请检查推送配置及文件权限")
                try:
                    PollingTrackingMixin._schedule_backup(self, now_dt)
                except Exception:
                    logger.error("[监控备份] 调度异常，请检查备份配置")
                # 节流保存：本轮有脏数据且超过间隔则落盘，避免每次 check_status_change 都写盘
                if getattr(self, '_data_dirty', False) and (time.time() - getattr(self, '_last_save_time', 0)) >= getattr(self, '_save_interval', 300):
                    try:
                        self._save_persistent_data(force=True)
                    except Exception as e:
                        logger.error(f"[SteamStatusMonitor] 节流保存失败: {e}")
                # 离线玩家可能数十分钟才再入轮询，deadline 必须每分钟单独检查。
                # 必须在 Steam 请求之前结算并立刻 flush，否则超时会把结束卡拖到下一局开始才发出。
                result = await self._run_scheduled_poll()
                # 保留本轮原有的 40 秒等待，供诊断计算慢请求后的实际下一个整分钟。
                self._poll_pause_until = time.time() + 40
                await asyncio.sleep(40)
                if result is None:
                    continue
                if self._last_round_logs:
                    if self.detailed_poll_log:
                        all_logs = []
                        for group_id, logstr in self._last_round_logs:
                            all_logs.append(f"群{group_id}：\n" + logstr)
                        logger.info("====== Steam状态监控轮询日志 ======\n" + "\n".join(all_logs) + "\n=====================================================")
                    elif result["outcome"] == "success":
                        logger.info("周期轮询成功")
                    else:
                        logger.warning("[轮询] 本轮未全部完成：%s", ", ".join(result["reasons"]))
                self._last_round_logs.clear()
            except asyncio.CancelledError:
                # terminate 主动取消，正常退出循环，不要吞掉
                logger.info("[SteamStatusMonitor] 主轮询循环已取消")
                raise
            except Exception:
                # 请求异常可能包含完整 URL，只在诊断中记录所处阶段。
                logger.error("[SteamStatusMonitor] 主轮询循环异常，5 秒后继续")
                self._poll_pause_until = time.time() + 5
                await asyncio.sleep(5)

    async def _fetch_statuses_while_ticking(self, steam_ids, tick_interval=1.0, *, retry=None):
        """拉取 Steam 状态期间继续结算到期会话，避免超时把结束卡堵住。"""
        if not steam_ids:
            return {}
        options = {} if retry is None else {"retry": retry}
        fetch_task = asyncio.create_task(self.fetch_player_statuses_batch(steam_ids, **options))
        try:
            while not fetch_task.done():
                try:
                    return await asyncio.wait_for(asyncio.shield(fetch_task), timeout=tick_interval)
                except asyncio.TimeoutError:
                    await self._tick_and_flush()
            return fetch_task.result()
        finally:
            # A failing tick/flush can abort this wait just like explicit cancellation.
            # Never leave an old batch alive after the polling loop moves on.
            if not fetch_task.done():
                fetch_task.cancel()
            await asyncio.gather(fetch_task, return_exceptions=True)
