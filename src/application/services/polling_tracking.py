import asyncio
import time
from collections.abc import Mapping
from datetime import datetime
from uuid import uuid4

from ...shared.logging import logger
from ...shared.utils.quiet_hours import in_quiet_hours


class PollingTrackingMixin:
    """Global polling scheduling and startup initialization orchestration."""

    def _poll_watchers(self, group_ids):
        """Snapshot unique watching groups per SID, preserving configured order."""
        groups_by_sid = {}
        for group_id in group_ids:
            if not self.group_monitor_enabled.get(str(group_id), True):
                continue
            for sid in dict.fromkeys(map(str, self.group_steam_ids.get(group_id, []))):
                groups_by_sid.setdefault(sid, []).append(group_id)
        return groups_by_sid

    async def init_poll_time_once(self):
        """Hydrate both Presence and per-group session baselines without notifications."""
        self._startup_unobserved = {
            (str(group_id), str(sid))
            for group_id, steam_ids in self.group_steam_ids.items()
            for sid in steam_ids
        }
        try:
            await asyncio.sleep(10)
            groups_by_sid = self._poll_watchers(self.group_steam_ids)
            status_map = await self.fetch_player_statuses_batch(list(groups_by_sid)) if groups_by_sid else {}
            if not isinstance(status_map, Mapping):
                status_map = {}
            # Disabled/removed records must not be reintroduced by a late response.
            current_watchers = self._poll_watchers(self.group_steam_ids)
            group_sids = self._polled_groups(groups_by_sid, current_watchers)
            observed_watchers = {sid: current_watchers[sid] for sid in groups_by_sid if sid in current_watchers}
            now = time.time()
            self._apply_presence_observations(status_map, observed_watchers, observed_at=now, skip_push=True)
            logs = await self._apply_group_observations(group_sids, status_map, now, skip_push=True)
            if logs:
                logger.info("====== Steam状态监控初始化日志 ======\n" + "\n".join(
                    f"群{gid}：\n{lines}" for gid, lines in logs
                ) + "\n=====================================================")
        except asyncio.CancelledError:
            raise
        except Exception:
            # Failed or missing SIDs remain uninitialized. Their first known sample
            # silently rebuilds the baseline instead of replaying disk snapshots.
            logger.exception("[SteamStatusMonitor] 初始化查询失败，从后续有效快照安全重建基线")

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
        pending = self._presence_pending_offline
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

    def _rank_push_allowed(self, now_dt):
        """每日排行榜自动推送的静默时段闸门（手动 /steam rank_on test 不经过本判定）。"""
        return not in_quiet_hours(getattr(self, "config", {}) or {}, now=now_dt)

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
                if self._discard_stale_pending_presence(now2):
                    self._save_presence_state()
                watchers = self._poll_watchers(self.running_groups)
                selected = self._select_polling_sids(now2, watchers)
                # 每日排行榜自动推送（以凌晨4:00为一天分界，推送时间可在配置中设定）
                # 注意：此检查必须放在 continue 之前，否则当没有玩家需要轮询时会跳过排行榜推送
                now_dt = datetime.now()
                push_hour = getattr(self, 'rank_push_hour', 8)
                push_minute = getattr(self, 'rank_push_minute', 30)
                if now_dt.hour == push_hour and now_dt.minute == push_minute:
                    ranking = getattr(self, "ranking_service", None)
                    push_date_key = ranking.day_key(-1) if ranking is not None else None
                    if push_date_key and self._last_rank_push_date != push_date_key and hasattr(self, 'rank_push_groups') and (self.rank_push_groups or getattr(self, 'rank_push_all', False)):
                        # 先占位：无论真正推送还是静默丢弃，本日均不再重复判定（丢弃不排队）
                        self._last_rank_push_date = push_date_key
                        if not self._rank_push_allowed(now_dt):
                            logger.info(f"[排行榜] 静默时段内，跳过本次自动推送 date={push_date_key}")
                        else:
                            logger.info(f"[排行榜] 开始每日自动推送，时间={push_hour}:{push_minute:02d}，目标群: {self.rank_push_groups if self.rank_push_groups else '全部群(rank_push_all)'}")
                            asyncio.create_task(self.rank_view.push_daily())
                # 节流保存：本轮有脏数据且超过间隔则落盘，避免每次 check_status_change 都写盘
                if getattr(self, '_data_dirty', False) and (time.time() - getattr(self, '_last_save_time', 0)) >= getattr(self, '_save_interval', 300):
                    try:
                        self._save_persistent_data(force=True)
                    except Exception as e:
                        logger.error(f"[SteamStatusMonitor] 节流保存失败: {e}")
                # 离线玩家可能数十分钟才再入轮询，deadline 必须每分钟单独检查。
                # 必须在 Steam 请求之前结算并立刻 flush，否则超时会把结束卡拖到下一局开始才发出。
                await self.session_service.tick_due(int(now2))
                await self._flush_pending_end_notifications()
                if not selected:
                    await asyncio.sleep(40)  # 本轮无到点，跳过
                    continue
                self._last_round_logs.extend(await self._poll_steam_batch(selected))
                # Both Presence and same-round session candidates are available to R3 now.
                await self._flush_pending_end_notifications()
                # 40秒统一输出日志
                await asyncio.sleep(40)
                if self._last_round_logs:
                    if self.detailed_poll_log:
                        all_logs = []
                        for group_id, logstr in self._last_round_logs:
                            all_logs.append(f"群{group_id}：\n" + logstr)
                        logger.info("====== Steam状态监控轮询日志 ======\n" + "\n".join(all_logs) + "\n=====================================================")
                    else:
                        logger.info("周期轮询成功")
                self._last_round_logs.clear()
            except asyncio.CancelledError:
                # terminate 主动取消，正常退出循环，不要吞掉
                logger.info("[SteamStatusMonitor] 主轮询循环已取消")
                raise
            except Exception:
                # 其他异常：保留堆栈后继续循环，防止单次异常导致轮询彻底失效
                logger.exception("[SteamStatusMonitor] 主轮询循环异常，5 秒后继续")
                await asyncio.sleep(5)

    async def _fetch_statuses_while_ticking(self, steam_ids, tick_interval=1.0):
        """拉取 Steam 状态期间继续结算到期会话，避免超时把结束卡堵住。"""
        if not steam_ids:
            return {}
        fetch_task = asyncio.create_task(self.fetch_player_statuses_batch(steam_ids))
        try:
            while not fetch_task.done():
                try:
                    return await asyncio.wait_for(asyncio.shield(fetch_task), timeout=tick_interval)
                except asyncio.TimeoutError:
                    await self.session_service.tick_due(int(time.time()))
                    await self._flush_pending_end_notifications()
            return fetch_task.result()
        finally:
            # A failing tick/flush can abort this wait just like explicit cancellation.
            # Never leave an old batch alive after the polling loop moves on.
            if not fetch_task.done():
                fetch_task.cancel()
            await asyncio.gather(fetch_task, return_exceptions=True)

