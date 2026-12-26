"""Steam 游戏库同步、新入库差分检测与播报编排。

独立于主状态轮询的专用后台路径（不阻塞 bot 正常运行）：
- 独立 asyncio task，默认 30 分钟一轮（可配），与主循环零共享调度状态；
- 每轮对被监控玩家去重后各拉取一次 GetOwnedGames（仅取 appid），差分出新增入库；
- 仅新增项懒加载游戏名/商店详情/评价（复用价格查询管线与缓存）；
- 复用既有通知管线（_send_merged_notification）推送，失败按会话粒度持久化补发。
"""
import asyncio
import time
from datetime import datetime, timedelta

from ...domain.monitoring.game_filter import should_skip_game
from ...infrastructure.clients.itad import ITADGame
from ...infrastructure.clients.steam import (
    OwnedGamesInvisible,
    OwnedGamesRateLimited,
    SteamClientError,
)
from ...infrastructure.persistence.owned_games_store import OwnedGamesStore
from ...shared.logging import logger
from .notification_queue import target_allows

PENDING_MAX_TRIES = 5
MIN_INTERVAL_SECONDS = 600
DEFAULT_INTERVAL_SECONDS = 1800
DEFAULT_DAILY_BUDGET = 3000
DEFAULT_MAX_PER_NOTIFY = 5
DEFAULT_GRACE_DAYS = 7
RECENT_HISTORY_LIMIT = 20
DAY_ROLLOVER_HOUR = 4

NOTIFY_STYLES = ("auto", "detailed", "compact")
DEFAULT_NOTIFY_STYLE = "auto"
DEFAULT_AUTO_COMPACT_THRESHOLD = 3
DEFAULT_COMPACT_PAGE_SIZE = 8
DEFAULT_COMPACT_MAX_PAGES = 3
DEFAULT_COMPACT_COVER_CONCURRENCY = 4
BATCH_KIND = "owned_batch"


def resolve_notify_style(style, added_count, threshold):
    """把配置里的样式解析成本轮真正使用的 detailed / compact。

    auto 模式下按本轮新增数量二选一：达到阈值就用合并图（省消息数），
    否则沿用逐款富卡（信息更全，单款时体验更好）。
    """
    value = str(style or DEFAULT_NOTIFY_STYLE).strip().lower()
    if value not in NOTIFY_STYLES:
        value = DEFAULT_NOTIFY_STYLE
    if value != "auto":
        return value
    try:
        limit = max(1, int(threshold))
    except (TypeError, ValueError):
        limit = DEFAULT_AUTO_COMPACT_THRESHOLD
    try:
        count = len(added_count) if not isinstance(added_count, int) else added_count
    except TypeError:
        count = 0
    return "compact" if count >= limit else "detailed"


def paginate_compact_entries(entries, page_size, max_pages=None):
    """把本轮新增条目切成页；返回 [[entry, ...], ...]，至少一页。

    page_size 夹在 1..20；max_pages 为 None 表示不截断。超出 max_pages 的条目
    本轮不播报（但调用方已先把它们记入 state["recent"]，历史列表保持完整）。
    """
    items = list(entries or [])
    try:
        size = max(1, min(20, int(page_size)))
    except (TypeError, ValueError):
        size = DEFAULT_COMPACT_PAGE_SIZE
    chunks = [items[index:index + size] for index in range(0, len(items), size)] or [[]]
    if max_pages is not None:
        try:
            limit = max(1, min(10, int(max_pages)))
        except (TypeError, ValueError):
            limit = DEFAULT_COMPACT_MAX_PAGES
        chunks = chunks[:limit]
    return chunks


class OwnedGamesService:
    """游戏库新入库检测服务：独立循环、差分、补发与查询支撑。"""

    def __init__(self, plugin):
        self.plugin = plugin
        self.store = OwnedGamesStore(plugin.data_dir)
        self._locks = {}
        self._semaphore = asyncio.Semaphore(2)
        self._enrich_lock = asyncio.Lock()
        self._fail_until = {}
        self._rate_limit_streak = 0
        self._backoff_until = 0.0
        self._day_key = None
        self._day_calls = 0
        self._dirty = False

    # ================= 对外数据访问（命令 / 管理钩子） =================

    @property
    def players(self):
        return self.store.players

    def forget(self, sid) -> bool:
        return self.store.forget(sid)

    def forget_many(self, sids) -> bool:
        changed = False
        for sid in sids or []:
            changed = self.store.forget(sid) or changed
        return changed

    def clear(self) -> None:
        self.store.clear()

    def forget_and_flush(self, sid) -> bool:
        """移除单个玩家快照并立即落盘（名单删除钩子用）。"""
        changed = self.store.forget(sid)
        if changed:
            self._flush_now()
        return changed

    def prune_orphans(self) -> list:
        """删除不在监控名单中的玩家快照并落盘（群删除钩子用）。"""
        stale = self.store.prune(self._known_sids())
        if stale:
            self._dirty = True
            self._flush_now()
        return stale

    def clear_and_flush(self) -> None:
        """清空全部快照并立即落盘（清空名单/重置钩子用）。"""
        self.store.clear()
        self._flush_now()

    def _flush_now(self) -> None:
        try:
            self.store.flush()
            self._dirty = False
        except Exception:
            logger.exception("[游戏库] 快照落盘失败")

    # ================= 配置读取 =================

    def _enabled(self) -> bool:
        return bool((self.plugin.config or {}).get("enable_owned_games_notify", False))

    def _interval(self) -> int:
        try:
            seconds = int(self.plugin.config.get("owned_games_poll_interval", DEFAULT_INTERVAL_SECONDS))
        except (TypeError, ValueError):
            seconds = DEFAULT_INTERVAL_SECONDS
        return max(MIN_INTERVAL_SECONDS, seconds or DEFAULT_INTERVAL_SECONDS)

    def _max_per_notify(self) -> int:
        try:
            value = int(self.plugin.config.get("owned_games_max_per_notify", DEFAULT_MAX_PER_NOTIFY))
        except (TypeError, ValueError):
            value = DEFAULT_MAX_PER_NOTIFY
        return min(20, max(1, value or DEFAULT_MAX_PER_NOTIFY))

    def _include_free(self) -> bool:
        return bool(self.plugin.config.get("owned_games_include_free", True))

    def _style(self) -> str:
        """配置里的播报样式原始值：auto（默认）/ detailed / compact。

        auto 需要知道本轮新增数量才能定夺，真正的二选一见 _effective_style()。
        """
        raw = (self.plugin.config or {}).get("owned_games_notify_style")
        value = str(raw or DEFAULT_NOTIFY_STYLE).strip().lower()
        return value if value in NOTIFY_STYLES else DEFAULT_NOTIFY_STYLE

    def _auto_threshold(self) -> int:
        try:
            value = int(
                self.plugin.config.get(
                    "owned_games_auto_compact_threshold", DEFAULT_AUTO_COMPACT_THRESHOLD
                )
            )
        except (TypeError, ValueError):
            value = DEFAULT_AUTO_COMPACT_THRESHOLD
        return min(20, max(1, value or DEFAULT_AUTO_COMPACT_THRESHOLD))

    def _effective_style(self, added_count) -> str:
        """本轮实际使用的样式（已把 auto 解析成 detailed / compact）。"""
        return resolve_notify_style(self._style(), added_count, self._auto_threshold())

    def _compact_page_size(self) -> int:
        try:
            value = int(
                self.plugin.config.get("owned_games_compact_page_size", DEFAULT_COMPACT_PAGE_SIZE)
            )
        except (TypeError, ValueError):
            value = DEFAULT_COMPACT_PAGE_SIZE
        return min(20, max(1, value or DEFAULT_COMPACT_PAGE_SIZE))

    def _compact_max_pages(self) -> int:
        try:
            value = int(
                self.plugin.config.get("owned_games_compact_max_pages", DEFAULT_COMPACT_MAX_PAGES)
            )
        except (TypeError, ValueError):
            value = DEFAULT_COMPACT_MAX_PAGES
        return min(10, max(1, value or DEFAULT_COMPACT_MAX_PAGES))

    def _compact_cover_concurrency(self) -> int:
        try:
            value = int(
                self.plugin.config.get(
                    "owned_games_compact_cover_concurrency", DEFAULT_COMPACT_COVER_CONCURRENCY
                )
            )
        except (TypeError, ValueError):
            value = DEFAULT_COMPACT_COVER_CONCURRENCY
        return min(8, max(1, value or DEFAULT_COMPACT_COVER_CONCURRENCY))

    def _grace_seconds(self) -> int:
        try:
            days = int(self.plugin.config.get("owned_games_grace_days", DEFAULT_GRACE_DAYS))
        except (TypeError, ValueError):
            days = DEFAULT_GRACE_DAYS
        return max(0, days) * 86400

    def _ignore_appids(self) -> set:
        raw = str(self.plugin.config.get("owned_games_ignore_appids", "") or "")
        return {token.strip() for token in raw.split(",") if token.strip()}

    # ================= 后台循环 =================

    async def run_loop(self):
        """独立后台循环：60s 后首轮同步（新玩家静默建基线；已有基线者补播停机期间新增），随后按周期同步（默认 1800s）。"""
        logger.info(
            f"[游戏库] 新入库播报服务启动：间隔 {self._interval()}s，"
            f"全局播报默认{'开启' if self._enabled() else '关闭'}，"
            f"已加载 {len(self.store.players)} 位玩家快照，60 秒后执行首轮同步"
        )
        await asyncio.sleep(60)
        try:
            await self.sync_all()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[游戏库] 首轮同步失败，将按周期重试")
        while True:
            try:
                if time.time() < self._backoff_until:
                    await asyncio.sleep(min(300.0, max(5.0, self._backoff_until - time.time())))
                    continue
                if not self._budget_available():
                    logger.warning(
                        f"[游戏库] 今日 API 调用预算已用尽（{self._day_calls}/{self._daily_budget()}），"
                        f"暂停采集，待 {DAY_ROLLOVER_HOUR}:00 统计日切换后自动恢复"
                    )
                    await asyncio.sleep(self._seconds_to_next_day())
                    continue
                await self.retry_pending()
                await self.sync_all()
            except asyncio.CancelledError:
                logger.info("[游戏库] 后台循环已取消")
                raise
            except Exception:
                logger.exception("[游戏库] 本轮异常，将在下轮继续")
            finally:
                if self._dirty:
                    try:
                        self.store.flush()
                        self._dirty = False
                    except Exception:
                        logger.exception("[游戏库] 快照落盘失败")
            await asyncio.sleep(self._interval())

    # ================= 同步与差分 =================

    def _routing(self):
        """{sid: [group_id, ...]}：仅统计已启动且启用监控的群（与主轮询口径一致）。"""
        plugin = self.plugin
        running = {str(gid) for gid in (getattr(plugin, "running_groups", set()) or set())}
        enabled = getattr(plugin, "group_monitor_enabled", {}) or {}
        routing = {}
        for group_id, ids in (getattr(plugin, "group_steam_ids", {}) or {}).items():
            gid = str(group_id)
            if gid not in running or not enabled.get(gid, True):
                continue
            for sid in ids or []:
                sid = str(sid)
                targets = routing.setdefault(sid, [])
                if gid not in targets:
                    targets.append(gid)
        return routing

    def _known_sids(self):
        sids = set()
        for ids in (getattr(self.plugin, "group_steam_ids", {}) or {}).values():
            for sid in ids or []:
                sids.add(str(sid))
        return sids

    async def sync_all(self, baseline_only=False):
        routing = self._routing()
        stale = self.store.prune(self._known_sids())
        if stale:
            self._dirty = True
            logger.info(f"[游戏库] 已清理 {len(stale)} 个不在监控名单中的玩家快照")
        sids = [sid for sid in routing if self._sid_ready(sid)]
        summary = {"players": len(sids), "added": 0, "baselines": 0, "failed": 0}
        if not sids:
            logger.info("[游戏库] 本轮同步：当前没有处于监控中的玩家，跳过")
            return summary

        async def one(sid):
            async with self._semaphore:
                return await self.sync_player(sid, routing[sid], baseline_only=baseline_only)

        results = await asyncio.gather(*(one(sid) for sid in sids), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                summary["failed"] += 1
                continue
            if not isinstance(result, dict):
                continue
            summary["added"] += int(result.get("added", 0))
            summary["baselines"] += int(bool(result.get("baseline")))
            summary["failed"] += int(bool(result.get("failed")))
        if summary["added"] or summary["failed"] or summary["baselines"]:
            logger.info(
                f"[游戏库] 本轮同步：玩家 {summary['players']}，新入库 {summary['added']}，"
                f"新建基线 {summary['baselines']}，失败 {summary['failed']}"
            )
        else:
            logger.info(f"[游戏库] 本轮同步完成：{summary['players']} 位玩家，无新增播报")
        return summary

    async def sync_player(self, sid, groups, baseline_only=False):
        sid = str(sid)
        lock = self._locks.setdefault(sid, asyncio.Lock())
        async with lock:
            return await self._sync_player(sid, groups, baseline_only)

    async def _sync_player(self, sid, groups, baseline_only):
        sid = str(sid)
        try:
            games = await self.plugin.fetch_owned_games(
                sid, include_played_free_games=self._include_free(),
            )
        except OwnedGamesRateLimited:
            self._on_rate_limited()
            self._mark_fail(sid)
            return {"baseline": False, "added": 0, "failed": True}
        except OwnedGamesInvisible as exc:
            self._mark_fail(sid)
            logger.info(f"[游戏库] {sid} 游戏详情不可见，本轮跳过且不影响已有基线: {exc}")
            return {"baseline": False, "added": 0, "failed": True}
        except SteamClientError as exc:
            self._mark_fail(sid)
            logger.warning(f"[游戏库] {sid} 读取失败，本轮跳过: {exc}")
            return {"baseline": False, "added": 0, "failed": True}

        self._count_call()
        self._rate_limit_streak = 0
        now = int(time.time())
        state = self.store.players.setdefault(sid, OwnedGamesStore.new_state())
        state["fail_count"] = 0
        state["last_ok_at"] = now
        self._fail_until.pop(sid, None)

        current_ids = sorted({
            int(game["appid"]) for game in games
            if isinstance(game, dict) and isinstance(game.get("appid"), int)
        })
        if not state.get("baseline_at"):
            state["ids"] = current_ids
            state["baseline_at"] = now
            self._dirty = True
            logger.info(f"[游戏库] {sid} 首轮基线已建立：{len(current_ids)} 款（不播报）")
            return {"baseline": True, "added": 0, "failed": False}

        previous = {int(appid) for appid in state.get("ids") or []}
        current = set(current_ids)
        added_ids = sorted(current - previous)
        removed_ids = previous - current

        grace = state.setdefault("grace", {})
        grace_seconds = self._grace_seconds()
        effective = self._filter_new_appids(added_ids, grace, now, grace_seconds)
        for appid in removed_ids:
            grace[str(appid)] = now
        self._prune_grace(grace, now, grace_seconds)

        state["ids"] = current_ids
        self._dirty = True
        if effective:
            self._record_recent(state, effective, now)
        if removed_ids:
            logger.info(f"[游戏库] {sid} 检出 {len(removed_ids)} 款移出游戏库（退款/移除等，不播报）")
        if baseline_only or not effective:
            return {"baseline": False, "added": 0, "failed": False}
        announced = await self._announce(sid, groups, effective, state)
        return {"baseline": False, "added": announced, "failed": False}

    def _filter_new_appids(self, added_ids, grace, now, grace_seconds):
        """过滤抖动重现与黑白名单/忽略名单，返回真正需要播报的新增。"""
        effective = []
        ignored = self._ignore_appids()
        for appid in added_ids:
            key = str(appid)
            stamp = grace.get(key)
            if stamp is not None and (now - int(stamp)) <= grace_seconds:
                continue  # 抖动窗口内重现（如免费周末），不重复播报
            if key in ignored:
                continue
            if should_skip_game(self.plugin.config or {}, appid):
                continue
            effective.append(appid)
        return effective

    @staticmethod
    def _prune_grace(grace, now, grace_seconds):
        keep = max(grace_seconds * 2, 14 * 86400)
        for key in [k for k, v in grace.items() if now - int(v) > keep]:
            grace.pop(key, None)

    @staticmethod
    def _record_recent(state, appids, now):
        recent = state.setdefault("recent", [])
        for appid in appids:
            recent.append({"appid": str(appid), "name": f"AppID {appid}", "added_at": now})
        del recent[:-RECENT_HISTORY_LIMIT]

    # ================= 播报与补发 =================

    def _allowed_targets(self, group_id, sid, now):
        """从主群展开实际会话。只筛选播报，不影响游戏库采集、差分和预算。"""
        plugin = self.plugin
        if not (getattr(plugin, "group_monitor_enabled", {}) or {}).get(group_id, True):
            return []
        players = (getattr(plugin, "group_steam_ids", {}) or {}).get(group_id, ())
        if not any(str(player) == sid for player in players):
            return []
        event = {"sid": sid, "type": "owned"}
        route = getattr(plugin, "_get_notify_sessions", None)
        if route is None:
            # 仅有群级发送接口时，不伪造会话标识。
            return [None] if target_allows(plugin, group_id, event, now) else []
        return [
            target for target in route(group_id, sid)
            if target_allows(plugin, target, event, now)
        ]

    async def _announce(self, sid, groups, appids, state):
        """把新增项转为播报任务：懒加载名称与商店数据，立即投递，失败进持久化补发队列。"""
        observed = datetime.now()
        routes = {}
        for gid in groups:
            targets = self._allowed_targets(str(gid), sid, observed)
            if targets:
                routes[str(gid)] = targets
        if not routes:
            logger.info("[游戏库] 无需播报，仅更新本地快照")
            return 0
        if self._effective_style(len(appids)) == "compact":
            return await self._announce_compact(sid, routes, appids, state)
        max_cards = self._max_per_notify()
        now = int(time.time())
        items = []
        for index, appid in enumerate(appids):
            render = index < max_cards
            card_data = await self._enrich_card(appid) if render else None
            name = (card_data or {}).get("name")
            if not name:
                try:
                    name, _english = await self.plugin.get_game_names(appid)
                except Exception as exc:
                    logger.warning(f"[游戏库] 获取游戏名失败（appid={appid}）: {exc}")
                    name = None
            name = str(name or f"AppID {appid}")
            logger.info(f"[游戏库] {sid} 检出新增：{name}（appid={appid}）")
            items.append({
                "appid": str(appid),
                "name": name,
                "added_at": now,
                "tries": 0,
                "render": render,
                "groups": list(routes),
                "deliveries": [],
                "card_data": card_data if isinstance(card_data, dict) else None,
            })
            for entry in state.get("recent") or []:
                if entry.get("appid") == str(appid):
                    entry["name"] = name
        state.setdefault("pending", []).extend(items)
        self._dirty = True
        for item in items:
            try:
                await self._flush_item_once(sid, state, item, routes)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(f"[游戏库] 首次播报异常（sid={sid}, appid={item.get('appid')}）")
        state["pending"] = [
            item for item in state["pending"]
            if item.get("groups") or item.get("deliveries")
        ]
        return len(items)

    async def _announce_compact(self, sid, routes, appids, state):
        """简洁模式：本轮新增按页合并成清单图，逐页投递。

        与详细模式的关键差异：**不调用 _enrich_card**，因此不会为每款游戏
        请求商店详情与双语言评价；只取游戏名（走既有名称缓存），封面在渲染
        阶段按需从 covers_h / covers_v 缓存取，未命中才下载。
        """
        now = int(time.time())
        entries = []
        for appid in appids:
            name = None
            try:
                name, _english = await self.plugin.get_game_names(appid)
            except Exception as exc:
                logger.warning(f"[游戏库] 获取游戏名失败（appid={appid}）: {exc}")
            name = str(name or f"AppID {appid}")
            entries.append({"appid": str(appid), "name": name})
            logger.info(f"[游戏库] {sid} 检出新增：{name}（appid={appid}）")
            for entry in state.get("recent") or []:
                if entry.get("appid") == str(appid):
                    entry["name"] = name

        chunks = paginate_compact_entries(
            entries, self._compact_page_size(), self._compact_max_pages()
        )
        page_size = self._compact_page_size()
        # pages 表示「本轮新增的真实总页数」，不受 max_pages 截断影响，
        # 这样页码显示的是真实进度，而不是被截断后的名义页数。
        pages = max(1, -(-len(entries) // page_size))
        shown = sum(len(chunk) for chunk in chunks)
        items = []
        for page, chunk in enumerate(chunks, start=1):
            items.append({
                "kind": BATCH_KIND,
                "added_at": now,
                "tries": 0,
                "render": True,
                "page": page,
                "pages": pages,
                "added_count": len(entries),
                "shown_count": shown,
                "page_size": page_size,
                "groups": list(routes),
                "deliveries": [],
                "items": chunk,
            })
        state.setdefault("pending", []).extend(items)
        self._dirty = True
        for item in items:
            try:
                await self._flush_item_once(sid, state, item, routes)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    f"[游戏库] 合并播报异常（sid={sid}, page={item.get('page')}/{pages}）"
                )
        state["pending"] = [
            item for item in state["pending"]
            if item.get("groups") or item.get("deliveries")
        ]
        logger.info(
            f"[游戏库] {sid} 简洁模式播报：新增 {len(entries)} 款，共 {pages} 页"
        )
        return len(entries)

    async def _enrich_card(self, appid):
        """懒加载商店详情 + 双语言评价（复用价格查询管线与缓存）；失败降级返回 None。"""
        service = getattr(self.plugin, "price_query", None)
        if service is None:
            return None
        async with self._enrich_lock:
            try:
                game = ITADGame(id="", title="", appid=str(appid))
                card = await service.build_card(game, include_itad=False, include_reviews=True)
                return card.card_data or None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[游戏库] 商店详情/评价获取失败（appid={appid}），卡片将降级: {exc}")
                return None

    def _build_item_noti(self, sid, item, status, owned_count):
        """把 pending item 转成通知字典：按 kind 分派详细卡片 / 合并清单页。"""
        plugin = self.plugin
        noti = {
            "sid": str(sid),
            "name": plugin._resolve_bind_name(sid, status.get("name") or str(sid)),
            "avatar_url": status.get("avatarfull") or status.get("avatar"),
            "added_at": int(item.get("added_at") or 0),
            "owned_count": owned_count,
            "render": bool(item.get("render", True)),
        }
        if item.get("kind") == BATCH_KIND:
            noti.update({
                "type": BATCH_KIND,
                "page": max(1, int(item.get("page") or 1)),
                "pages": max(1, int(item.get("pages") or 1)),
                "added_count": max(0, int(item.get("added_count") or 0)),
                "shown_count": max(0, int(item.get("shown_count") or 0)),
                "page_size": max(0, int(item.get("page_size") or 0)),
                "items": [
                    {"appid": str(entry.get("appid")), "name": str(entry.get("name") or "")}
                    for entry in (item.get("items") or [])
                    if isinstance(entry, dict) and entry.get("appid") is not None
                ],
            })
            return noti
        noti.update({
            "type": "owned",
            "gameid": str(item.get("appid")),
            "game": item.get("name") or f"AppID {item.get('appid')}",
            "status": status,
            "card_data": item.get("card_data"),
        })
        return noti

    async def _flush_item_once(self, sid, state, item, routes=None):
        """按 item['groups'] 执行首次投递；失败按会话粒度记入 item['deliveries']。"""
        groups = [str(group_id) for group_id in item.get("groups") or []]
        if not groups:
            return
        plugin = self.plugin
        owned_count = len(state.get("ids") or [])
        is_batch = item.get("kind") == BATCH_KIND
        label = (
            f"第 {item.get('page')}/{item.get('pages')} 页"
            if is_batch else (item.get("name") or f"AppID {item.get('appid')}")
        )
        for group_id in groups:
            status = ((getattr(plugin, "group_last_states", {}) or {}).get(group_id) or {}).get(str(sid)) or {}
            noti = self._build_item_noti(sid, item, status, owned_count)
            failed = await self._send_to_group(group_id, noti, routes)
            if failed:
                logger.warning(f"[游戏库] 播报发送失败：{label} → 群 {group_id}，已进入补发队列")
            else:
                logger.info("[游戏库] 本次播报已处理")
            for failed_noti in failed:
                item.setdefault("deliveries", []).append({
                    "group_id": str(group_id),
                    "noti": failed_noti,
                })
        item["groups"] = []
        self._dirty = True

    async def _send_to_group(self, group_id, noti, routes=None):
        """只允许收窄发现时的目标或已持久化的失败会话，不能在重试时重新广播。"""
        group_id = str(group_id)
        targets = self._allowed_targets(group_id, str(noti.get("sid")), datetime.now())
        packets = []
        for target in targets:
            if routes is not None and target not in routes.get(group_id, ()):
                continue
            if target is None:
                packets.append(dict(noti))
            elif noti.get("_target_session", target) == target:
                packets.append(dict(noti, _target_session=target))
        if not packets:
            return []
        try:
            failed = await self.plugin._send_merged_notification(group_id, packets)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("[游戏库] 播报发送异常，保留原目标")
            return packets
        return [dict(item) for item in (failed or [])]

    async def retry_pending(self):
        """补发上一轮失败/未完成的播报（持久化队列，重启后照常补发）。"""
        delivered = 0
        for sid, state in list(self.store.players.items()):
            if not state.get("pending"):
                continue
            lock = self._locks.setdefault(sid, asyncio.Lock())
            async with lock:
                pending = state.get("pending") or []
                remaining = []
                for item in pending:
                    try:
                        still_pending = await self._retry_item(sid, state, item)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception(f"[游戏库] 补发播报异常 (sid={sid})")
                        still_pending = True
                    if not still_pending:
                        delivered += 1
                        continue
                    item["tries"] = int(item.get("tries") or 0) + 1
                    if item["tries"] > PENDING_MAX_TRIES:
                        logger.warning(
                            f"[游戏库] {sid} 的新入库播报（appid={item.get('appid')}）"
                            f"连续失败 {item['tries']} 次，放弃补发"
                        )
                        continue
                    remaining.append(item)
                state["pending"] = remaining
                self._dirty = True
        if delivered:
            logger.info(f"[游戏库] 已处理 {delivered} 条待补发的新入库播报")
        return delivered

    async def _retry_item(self, sid, state, item):
        if item.get("groups"):
            # 崩溃前尚未完成首次投递的孤儿任务：本轮补做首次投递，不立即二次发送
            await self._flush_item_once(sid, state, item)
            return bool(item.get("groups")) or bool(item.get("deliveries"))
        new_deliveries = []
        for delivery in item.get("deliveries") or []:
            noti = delivery.get("noti") or {}
            if str(noti.get("sid")) != str(sid) or noti.get("type") not in ("owned", BATCH_KIND):
                logger.warning("[游戏库] 已跳过与玩家或播报类型不符的补发记录")
                continue
            failed = await self._send_to_group(delivery.get("group_id"), noti)
            for failed_noti in failed:
                new_deliveries.append({
                    "group_id": str(delivery.get("group_id") or ""),
                    "noti": failed_noti,
                })
        item["deliveries"] = new_deliveries
        return bool(item.get("deliveries"))

    # ================= 手动同步与查询 =================

    async def sync_group_with_report(self, group_id, announce=False):
        """手动同步当前群的主监控玩家；默认只更新基线不播报（announce=True 立即播报）。"""
        gid = str(group_id)
        sids = list(dict.fromkeys(
            str(sid) for sid in (getattr(self.plugin, "group_steam_ids", {}).get(gid) or [])
        ))
        result = {"players": len(sids), "baselines": 0, "added": 0, "failed": 0}
        for sid in sids:
            try:
                outcome = await self.sync_player(sid, [gid], baseline_only=not announce)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(f"[游戏库] 手动同步异常 (sid={sid})")
                result["failed"] += 1
                continue
            if not isinstance(outcome, dict) or outcome.get("failed"):
                result["failed"] += 1
                continue
            result["baselines"] += int(bool(outcome.get("baseline")))
            result["added"] += int(outcome.get("added", 0))
        self.store.flush()
        self._dirty = False
        logger.info(
            f"[游戏库] 手动同步（群 {gid}）：玩家 {result['players']}，新入库 {result['added']}，"
            f"新建基线 {result['baselines']}，失败 {result['failed']}"
        )
        return result

    async def list_for_sender(self, sender_id, query="", offset=0, limit=20):
        """只允许查询消息发送者本人绑定；绝不接受外部传入的其他 QQ/SteamID。"""
        binding = (getattr(self.plugin, "_bind_data", {}) or {}).get(str(sender_id))
        sid = str(binding.get("sid")) if isinstance(binding, dict) and binding.get("sid") else None
        if not sid:
            return {"error": "当前用户尚未绑定 Steam 账号；请在群内使用 /steam addid SteamID @用户 绑定。"}
        state = self.store.players.get(sid)
        cached_total = len(state.get("ids") or []) if state else None
        synced_at = int(state.get("last_ok_at") or 0) if state else 0
        query_text = str(query or "").strip()
        if not query_text and cached_total is not None:
            return {
                "steam_id": sid,
                "total_owned": cached_total,
                "synced_at": synced_at,
                "recent": list(reversed((state.get("recent") or [])[-RECENT_HISTORY_LIMIT:])),
                "games": [],
                "note": "如需按名称检索具体游戏，请附带关键词。",
            }
        try:
            games = await self.plugin.fetch_owned_games(sid, include_appinfo=True)
        except SteamClientError as exc:
            if cached_total is None:
                return {"error": f"无法读取 Steam 游戏库：{exc}"}
            return {
                "steam_id": sid,
                "total_owned": cached_total,
                "synced_at": synced_at,
                "games": [],
                "error": "实时读取失败，仅返回缓存统计。",
            }
        self._count_call()
        needle = query_text.casefold()
        matched = [game for game in games if needle in str(game.get("name") or "").casefold()]
        try:
            start = max(0, int(offset))
            page_size = min(50, max(1, int(limit)))
        except (TypeError, ValueError):
            start, page_size = 0, 20
        page = matched[start:start + page_size]
        return {
            "steam_id": sid,
            "total_owned": len(games),
            "matched": len(matched),
            "offset": start,
            "next_offset": start + len(page) if start + len(page) < len(matched) else None,
            "games": [
                {"appid": game.get("appid"), "name": game.get("name") or f"AppID {game.get('appid')}"}
                for game in page
            ],
        }

    # ================= 退避 / 预算 =================

    def _mark_fail(self, sid):
        sid = str(sid)
        state = self.store.players.setdefault(sid, OwnedGamesStore.new_state())
        state["fail_count"] = int(state.get("fail_count") or 0) + 1
        cooldown = min(21600, 300 * (2 ** min(state["fail_count"] - 1, 6)))
        self._fail_until[sid] = time.time() + cooldown
        self._dirty = True
        if state["fail_count"] >= 2:
            logger.warning(
                f"[游戏库] {sid} 连续失败 {state['fail_count']} 次，该玩家暂停同步 {max(1, int(cooldown) // 60)} 分钟"
            )

    def _sid_ready(self, sid) -> bool:
        return time.time() >= self._fail_until.get(str(sid), 0.0)

    def _on_rate_limited(self):
        self._rate_limit_streak += 1
        delay = min(3600, 60 * (2 ** min(self._rate_limit_streak, 6)))
        self._backoff_until = time.time() + delay
        logger.warning(f"[游戏库] Steam 接口限流（429），全局退避 {delay}s")

    def _daily_budget(self) -> int:
        try:
            value = int(self.plugin.config.get("owned_games_daily_budget", DEFAULT_DAILY_BUDGET))
        except (TypeError, ValueError):
            value = DEFAULT_DAILY_BUDGET
        return max(50, value or DEFAULT_DAILY_BUDGET)

    def _current_day_key(self):
        ranking = getattr(self.plugin, "ranking_service", None)
        if ranking is not None:
            try:
                return ranking.day_key(0)
            except Exception:
                pass
        now = datetime.now()
        if now.hour < DAY_ROLLOVER_HOUR:
            now = now - timedelta(days=1)
        return now.strftime("%Y-%m-%d")

    def _budget_available(self) -> bool:
        key = self._current_day_key()
        if key != self._day_key:
            self._day_key = key
            self._day_calls = 0
        return self._day_calls < self._daily_budget()

    def _count_call(self):
        self._day_calls += 1

    def _seconds_to_next_day(self) -> int:
        now = datetime.now()
        target = now.replace(hour=DAY_ROLLOVER_HOUR, minute=0, second=0, microsecond=0)
        if now >= target:
            target = target + timedelta(days=1)
        return max(60, int((target - now).total_seconds()) + 60)
