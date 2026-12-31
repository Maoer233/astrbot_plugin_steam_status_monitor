import asyncio
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from enum import Enum, auto
import math
import time

from astrbot.api.event import MessageChain
from astrbot.api.message_components import Plain, Image

from .notification_queue import (
    TTL_SECONDS,
    _token,
    current_delivery_session,
    delivery_records,
    enqueue_notifications,
    notification_event_key,
    queue_order,
    target_for_session,
    trim_notifications,
)
from ...domain.monitoring.game_filter import should_skip_game
from ...domain.monitoring.notification_policy import resolve_notification_policy
from ...shared.config_policy import config_bool, presence_channels, resolve_render_style
from ...shared.fonts import resolve_font_path
from ...shared.logging import logger
from ...shared.utils.notify_session import (
    delivery_block_reason, group_transport_block_reason, notification_adapter,
    send_group_message, session_group,
)
from ...shared.utils.quiet_hours import hour_in_window, in_quiet_hours
from ...presentation.formatters.status import format_play_duration
from ...presentation.renderers.game_start import render_game_start
from ...presentation.renderers.game_end import render_game_end
from ...presentation.renderers.owned_game import render_owned_game
from ...presentation.renderers.owned_games_batch import render_owned_games_batch
from ...presentation.renderers.presence import render_presence


SEND_TIMEOUT = 20
SEND_CONCURRENCY = 8
RENDER_CONCURRENCY = 4
BATCH_SIZE = 5
_PRESENCE = {"online", "offline"}
_OWNED = {"owned", "owned_batch"}
_POLICY_KINDS = frozenset((*_PRESENCE, *_OWNED, "start", "end"))
_POLICY_SWITCHES = (
    "enable_game_start_notify", "enable_game_end_notify",
    "enable_user_online_notify", "enable_user_offline_notify", "enable_owned_games_notify",
)


class _Outcome(Enum):
    DELIVERED = auto()
    SKIPPED = auto()
    RENDER_FAILED = auto()
    TRANSPORT_FAILED = auto()


@dataclass(frozen=True)
class _Policy:
    session: str
    text: bool
    image: bool
    style: str
    send_image: bool  # 全局图片开关，不受单条通知的渲染条件影响


class _RenderTasks:
    """本轮登记 Task 后才等待。同事件不同渲染输入分槽，所有目标用完即释放。"""

    def __init__(self, plugin, records):
        self.plugin = plugin
        self.tasks = defaultdict(dict)
        self.uses = Counter(key[1:] for key in records)
        self.running = set()

    def get(self, key, item, style):
        event = key[1:]
        fingerprint = self.plugin._render_input_key(item, style)
        tasks = self.tasks[event]
        if fingerprint not in tasks:
            task = asyncio.create_task(self._render(item, style))
            tasks[fingerprint] = task
            self.running.add(task)
            task.add_done_callback(self.running.discard)
        return tasks[fingerprint]

    async def _render(self, item, style):
        try:
            async with self.plugin._notification_render_slots:
                return await self.plugin._render_notification_image(item, style=style)
        except Exception as exc:
            logger.warning("通知图片暂时不可用 (type=%s, error=%s)", item.get("type"), type(exc).__name__)
            return None

    def release(self, keys):
        for key in keys:
            event = key[1:]
            self.uses[event] -= 1
            if self.uses[event] <= 0:
                self.uses.pop(event, None)
                self.tasks.pop(event, None)

    async def close(self):
        tasks = tuple(self.running)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.tasks.clear()


def _on_cooldown(cooldowns, key):
    return time.monotonic() < cooldowns.get(key, (0, 0))[1]


def _back_off(cooldowns, key):
    attempts = min(cooldowns.get(key, (0, 0))[0] + 1, 5)
    delay = min(30 * 2 ** (attempts - 1), 300)
    cooldowns[key] = attempts, time.monotonic() + delay
    return delay


def _pairing_key(item):
    if item.get("_round_id") is not None:
        return str(item.get("sid")), _token(item["_round_id"])
    return None


def _delivery_batches(keys, records):
    """保持目标内顺序，避免同轮上线和同 SID 开局被五条边界拆开。"""
    starts = {}
    online = defaultdict(list)
    for index, key in enumerate(keys):
        item = records[key][1]
        pair = _pairing_key(item)
        if pair is None:
            continue
        if item.get("type") == "start":
            starts.setdefault(pair, []).append(index)
        elif item.get("type") == "online":
            online[pair].append(index)
    # 先让一个顺序切片包含该切片已遇到的全部配对；切片过长时由组装端再拆传输链。
    ends = {}
    for pair, indices in online.items():
        related = starts.get(pair)
        if related:
            first, last = min(related[0], indices[0]), max(related[-1], indices[-1])
            ends[first] = max(last, ends.get(first, -1))
    offset = 0
    while offset < len(keys):
        end = min(len(keys), offset + BATCH_SIZE)
        index = offset
        while index < end:
            end = max(end, ends.get(index, -1) + 1)
            index += 1
        yield keys[offset:end]
        offset = end


def _legacy_notification_packets(plugin, group_id, notifications):
    """旧式/裸队列项尚未归并稳定目标键时，按来源群的当前路由展开为逐会话副本。"""
    resolver = getattr(plugin, "_get_notify_sessions", None)
    packets = []
    for notification in notifications:
        if "_target_key" in notification:
            packets.append(dict(notification))
            continue
        targets = resolver(group_id, notification.get("sid")) if callable(resolver) else [str(group_id)]
        if notification.get("_target_session") is not None:
            targets = [target for target in targets if target == notification["_target_session"]]
        for target in dict.fromkeys(targets):
            packets.append(dict(notification, _target_session=target))
    return packets


async def _flush_legacy_notifications(plugin, pending):
    """不带稳定目标键的旧式队列（含外部最小桩）：逐群交给直发入口并原样回填失败项。"""
    groups = list(pending.items())
    plugin._pending_end_notifications = {}
    plugin._active_notification_flush = {}
    enabled = getattr(plugin, "group_monitor_enabled", {}) or {}
    key_fn = getattr(plugin, "_notification_event_key", None)
    try:
        for index, (group_id, notifications) in enumerate(groups):
            if not enabled.get(str(group_id), True):
                continue
            packets = _legacy_notification_packets(plugin, group_id, notifications)
            if not packets:
                continue
            try:
                failed = await plugin._send_merged_notification(group_id, packets)
            except BaseException:
                sent = getattr(plugin, "_sent_notification_events", None) or {}
                for rest_group, rest in groups[index:]:
                    base = packets if rest_group == group_id else _legacy_notification_packets(plugin, rest_group, rest)
                    unsent = [
                        item for item in base
                        if key_fn is None or item.get("_target_session") is None
                        or key_fn(item, item["_target_session"]) not in sent
                    ]
                    if unsent:
                        enqueue_notifications(plugin, rest_group, unsent)
                raise
            if failed:
                enqueue_notifications(plugin, group_id, failed)
    finally:
        plugin._active_notification_flush = {}


class NotificationTrackingMixin:
    """按稳定目标编排渲染、发送和独立结算。"""

    def _compact_cover_concurrency(self) -> int:
        service = getattr(self, "owned_games", None)
        getter = getattr(service, "_compact_cover_concurrency", None)
        return getter() if callable(getter) else 4

    def _get_notify_sessions(self, group_id, sid):
        def lookup(table, key):
            # Legacy in-memory tables may still contain integer keys.
            text = str(key)
            if text in table:
                return table[text]
            if text.isascii() and text.isdigit() and len(text) <= 20 and not text.startswith("0"):
                return table.get(int(text))
            return None

        bindings = getattr(self, "notify_sessions", {}) or {}
        enabled = getattr(self, "group_monitor_enabled", {}) or {}
        routes = lookup(getattr(self, "push_groups", {}) or {}, sid) or ()
        result = {}
        for target in (group_id, *routes):
            gid = str(target)
            session = lookup(bindings, gid)
            monitor_state = lookup(enabled, gid)
            if not session or (monitor_state is not None and not monitor_state):
                continue
            # 只接受确实绑定到该群、且当前 SDK 可安全发送的会话；错绑与截断 OpenID 丢弃。
            if not delivery_block_reason(self, session, gid):
                result[session] = None
        return list(result)

    def _render_input_key(self, item, style):
        # 只取影响像素的输入，避免群快照附带字段阻止单飞，也不把路由元数据当成素材。
        kind = item.get("type")
        fields = {
            "start": ("gameid", "game"),
            "end": ("gameid", "game", "quit_time", "duration_min", "tip_text"),
            "online": ("event_time", "online_minutes"),
            "offline": ("event_time", "online_minutes"),
            "owned": ("gameid", "game", "owned_count", "card_data", "added_at"),
            "owned_batch": ("items", "page", "pages", "owned_count", "added_count", "added_at", "page_size"),
        }[kind]
        status = item.get("status") or {}
        avatar = (status.get("avatarfull") or status.get("avatar")) if kind == "start" else item.get("avatar_url")
        name = item.get("name") or str(item.get("sid") or "")
        return style, str(item.get("sid")), name, avatar, _token([item.get(field) for field in fields])

    async def _render_notification_image(self, noti, *, style=None):
        cfg = getattr(self, "config", None) or {}
        if style is None:
            style = resolve_render_style(cfg)
            if noti["type"] in _PRESENCE and not presence_channels(cfg)[1]:
                return None
        if noti["type"] in _PRESENCE:
            return await render_presence(
                self.data_dir, noti["sid"], noti.get("name") or str(noti.get("sid") or ""),
                noti.get("avatar_url"), noti["type"], online_minutes=noti.get("online_minutes"),
                event_time=noti.get("event_time"), proxy=getattr(self, "proxy", None),
                version=getattr(self, "_plugin_version", None),
                font_path=resolve_font_path("NotoSansHans-Regular.otf"),
            )
        if noti["type"] == "owned_batch":
            if self._is_intentionally_unrendered(noti):
                return None
            return await render_owned_games_batch(
                self.data_dir, noti["sid"], noti["name"], noti.get("avatar_url"),
                items=noti.get("items") or [], page=noti.get("page") or 1, pages=noti.get("pages") or 1,
                owned_count=noti.get("owned_count") or 0, added_count=noti.get("added_count") or 0,
                added_at=noti.get("added_at"), page_size=noti.get("page_size") or 0,
                api_key=self.API_KEY, sgdb_api_key=self.SGDB_API_KEY,
                sgdb_api_base=self.SGDB_API_BASE, steam_store_base=self.STEAM_STORE_BASE,
                steam_api_base=self.STEAM_API_BASE, proxy=self.proxy, version=self._plugin_version,
                cover_concurrency=self._compact_cover_concurrency(), style=style,
            )
        if noti["type"] == "owned":
            if self._is_intentionally_unrendered(noti):
                return None
            return await render_owned_game(
                self.data_dir, noti["sid"], noti["name"], noti.get("avatar_url"),
                noti.get("gameid"), noti.get("game") or "未知游戏", owned_count=noti.get("owned_count") or 0,
                card_data=noti.get("card_data"), added_at=noti.get("added_at"),
                api_key=self.API_KEY, sgdb_api_key=self.SGDB_API_KEY,
                sgdb_api_base=self.SGDB_API_BASE, steam_store_base=self.STEAM_STORE_BASE,
                steam_api_base=self.STEAM_API_BASE, proxy=self.proxy, version=self._plugin_version, style=style,
            )
        zh_game_name, en_game_name = await self.get_game_names(noti["gameid"], noti["game"])
        if noti["type"] == "start":
            status = noti.get("status") or {}
            # 审核说明：默认使用全年龄健康词条（superpower_wordlist 默认 "all_ages"，
            # 来自 assets/abilities_all_ages.txt）；旧版含擦边词条不在发布包内，
            # 仅在用户显式选择 legacy（下载/继承到本地后）才启用。
            return await render_game_start(
                self.data_dir, noti["sid"], noti["name"], status.get("avatarfull") or status.get("avatar"),
                noti["gameid"], zh_game_name, api_key=self.API_KEY, superpower=self.superpower.get(noti["sid"]),
                font_path=resolve_font_path("NotoSansHans-Regular.otf"), sgdb_game_name=en_game_name,
                online_count=await self.get_game_online_count(noti["gameid"]), appid=noti["gameid"],
                proxy=self.proxy, version=self._plugin_version, sgdb_api_base=self.SGDB_API_BASE, style=style,
            )
        return await render_game_end(
            self.data_dir, noti["sid"], noti["name"], noti.get("avatar_url"),
            noti["gameid"], zh_game_name, datetime.fromtimestamp(noti["quit_time"]).strftime("%Y-%m-%d %H:%M"),
            noti.get("tip_text") or "你已经和椅子合为一体，成为传说中的'椅子精'了喵！",
            max(0, noti["duration_min"] / 60), sgdb_api_key=self.SGDB_API_KEY,
            font_path=resolve_font_path("NotoSansHans-Regular.otf"), sgdb_game_name=en_game_name,
            appid=noti["gameid"], proxy=self.proxy, api_key=self.API_KEY,
            sgdb_api_base=self.SGDB_API_BASE, steam_store_base=self.STEAM_STORE_BASE,
            version=self._plugin_version, style=style,
        )

    @staticmethod
    def _is_intentionally_unrendered(notification):
        return notification.get("type") in _OWNED and not notification.get("render", True)

    def _notification_event_key(self, notification, session):
        target = target_for_session(self, session) if isinstance(session, str) else None
        return notification_event_key(notification, target or session)

    def _dedup_state(self):
        if not hasattr(self, "_sent_notification_events"):
            self._sent_notification_events = {}
            self._inflight_notification_events = set()
        now = time.monotonic()
        for old_key, sent_at in list(self._sent_notification_events.items()):
            if now - sent_at >= TTL_SECONDS:
                self._sent_notification_events.pop(old_key, None)
        return self._sent_notification_events, self._inflight_notification_events

    def _should_send_notification(self, notification, session):
        sent, inflight = self._dedup_state()
        key = self._notification_event_key(notification, session)
        if key in sent or key in inflight:
            return False
        inflight.add(key)
        return True

    def _finish_notification(self, notification, session, *, success):
        key = self._notification_event_key(notification, session)
        self._inflight_notification_events.discard(key)
        if success:
            self._sent_notification_events[key] = time.monotonic()

    @staticmethod
    def _policy_config(config):
        # 旧配置可能把开关存成字符串（如 "off"），先按共享规则归一为布尔再交给策略解析。
        try:
            normalized = dict(config)
        except (TypeError, ValueError):
            return {}
        for key in _POLICY_SWITCHES:
            if key in normalized:
                normalized[key] = config_bool(normalized, key)
        return normalized

    def _recipient_block_reason(self, item, session, *, config, global_quiet, now):
        """按实际接收群与该群玩家解析播报类型开关和静默时段（缺省继承全局）。"""
        kind = item.get("type")
        if kind not in _POLICY_KINDS:
            return "quiet_hours" if global_quiet else None
        recipient = resolve_notification_policy(
            self._policy_config(config), recipient_group_id=session_group(self, session),
            sid=item.get("sid"), kind=kind, overrides=getattr(self, "notification_overrides", None),
        )
        if not recipient.enabled:
            return "direction_disabled"
        if recipient.quiet_source == "global":
            quiet = global_quiet
        else:
            quiet = recipient.quiet_hours is not None and hour_in_window(
                recipient.quiet_hours[0], recipient.quiet_hours[1], now.hour,
            )
        return "quiet_hours" if quiet else None

    def _policy(self, item, *, managed):
        config = getattr(self, "config", None) or {}
        kind = item.get("type")
        if managed and time.time() - item["_enqueued_at"] >= TTL_SECONDS:
            return None, "ttl_expired"
        session = current_delivery_session(self, item)
        if not session:
            return None, "route_removed"
        global_quiet = in_quiet_hours(config)
        overrides = getattr(self, "notification_overrides", None)
        if kind in _OWNED and not overrides and "enable_owned_games_notify" not in config:
            # 旧调用方未声明游戏库播报开关也无偏好：沿用仅全局静默与通道开关的历史语义。
            if global_quiet:
                return None, "quiet_hours"
        else:
            reason = self._recipient_block_reason(
                item, session, config=config, global_quiet=global_quiet, now=datetime.now(),
            )
            if reason:
                return None, reason
        if kind in ("start", "end") and should_skip_game(config, item.get("gameid")):
            return None, "game_filtered"
        adapter = notification_adapter(getattr(self, "context", None), session)
        blocked = group_transport_block_reason(adapter, item["_target_key"][1])
        if blocked:
            return None, blocked
        send_image = config_bool(config, "notify_send_image")
        if kind in _PRESENCE:
            text, image = presence_channels(config)
        else:
            text = config_bool(config, "notify_send_text")
            image = send_image and not self._is_intentionally_unrendered(item)
        if not text and not image:
            return None, "no_channel"
        return _Policy(session, text, image, resolve_render_style(config), send_image), None

    @staticmethod
    def _invalid_image(item):
        kind = item.get("type")
        if not item.get("sid") or kind not in (*_PRESENCE, *_OWNED, "start", "end"):
            return "missing_sid_or_unsupported_type"
        if kind in ("start", "end", "owned") and not item.get("gameid"):
            return "missing_appid"
        if kind == "start" and not isinstance(item.get("status") or {}, dict):
            return "invalid_status"
        if kind == "end":
            try:
                datetime.fromtimestamp(item.get("quit_time"))
                if not math.isfinite(item.get("duration_min")):
                    return "invalid_duration"
            except (TypeError, ValueError, OverflowError, OSError):
                return "invalid_end_time_or_duration"
        return None

    @staticmethod
    def _notification_text(item, *, send_image):
        name = item.get("name") or str(item.get("sid") or "")
        game = item.get("game") or "未知游戏"
        kind = item.get("type")
        if kind == "start":
            return f"🟢【{name}】开始游玩 {game}\n"
        if kind == "end":
            return f"👋 {name} 不玩 {game}，游玩时间 {item.get('duration_str') or '未知'}\n"
        if kind == "online":
            return f"🔵【{name}】已上线\n"
        if kind == "offline":
            minutes = item.get("online_minutes")
            suffix = f"（本次在线 {format_play_duration(minutes)}）" if isinstance(minutes, (float, int)) and math.isfinite(minutes) else ""
            return f"🌑【{name}】已离线{suffix}\n"
        if kind == "owned":
            return f"📚【{name}】新入库 {game}（当前共 {item.get('owned_count') or 0} 款）\n"
        if kind == "owned_batch":
            items = item.get("items") or []
            count = item.get("added_count") or len(items)
            page = item.get("page") or 1
            pages = item.get("pages") or 1
            line = f"📚【{name}】新入库 {count} 款（当前共 {item.get('owned_count') or 0} 款）\n"
            if page == 1 or not send_image:
                line += f"第 {page}/{pages} 页\n"
            if not send_image:
                for entry in items:
                    game_name = entry.get("name") or f"AppID {entry['appid']}"
                    line += f"• {game_name}\n"
                shown = item.get("shown_count") or 0
                if page == 1 and 0 < shown < count:
                    line += f"另有 {count - shown} 款未列出（达到播报页数上限）\n"
            return line
        return None

    def _batch_plan(self, keys, records, images, image_cooldowns, *, managed, transport_ready):
        """无 await 的最终判定；需要的新图用 Task 先登记，等待后再从当前策略重建。"""
        plan = {}
        viable_starts = {}
        waiting = set()
        # 优先看开局，只有该目标、该轮、该 SID 的实际内容可用才合并上线。
        ordered = sorted(keys, key=lambda key: records[key][1].get("type") != "start")
        sent = getattr(self, "_sent_notification_events", {})
        for key in ordered:
            item = records[key][1]
            if key in sent:
                plan[key] = (_Outcome.DELIVERED, "duplicate")
                continue
            policy, reason = self._policy(item, managed=managed)
            if not policy:
                plan[key] = (_Outcome.SKIPPED, reason)
                continue
            if not transport_ready:
                continue
            kind = item.get("type")
            pair = _pairing_key(item)
            if kind == "online" and pair in viable_starts:
                plan[key] = (None, "merged_online")
                continue
            components = []
            if policy.text and (line := self._notification_text(item, send_image=policy.send_image)):
                components.append(Plain(line))
            image_reason = None
            if policy.image:
                image_reason = self._invalid_image(item)
                if not image_reason and managed and _on_cooldown(image_cooldowns, (key, policy.style)):
                    image_reason = "image_backoff"
                if not image_reason:
                    task = images.get(key, item, policy.style)
                    if not task.done():
                        waiting.add(task)
                        # 先等待可能补齐开局的图片，避免提前渲染本可合并的上线。
                        if kind == "start" and pair is not None:
                            viable_starts[pair] = key
                        continue
                    data = task.result()
                    if isinstance(data, bytes) and data:
                        components.append(Image.fromBytes(data))
                    else:
                        image_reason = "image_unavailable"
            if components:
                plan[key] = (components, policy.session)
                if kind == "start" and pair is not None:
                    viable_starts[pair] = key
            elif image_reason:
                plan[key] = (_Outcome.RENDER_FAILED, image_reason)
            else:
                plan[key] = (_Outcome.SKIPPED, "no_content")
        return plan, viable_starts, waiting

    async def _deliver_target(self, keys, remaining, images, cooldowns, image_cooldowns, *, managed):
        target = keys[0][0]
        for batch_keys in _delivery_batches(keys, remaining):
            try:
                transport_ready = not managed or not _on_cooldown(cooldowns, target)
                result = await self._deliver_batch(
                    batch_keys, remaining, images, image_cooldowns,
                    managed=managed, transport_ready=transport_ready,
                )
                if result is _Outcome.TRANSPORT_FAILED:
                    if managed:
                        delay = _back_off(cooldowns, target)
                        logger.warning("通知目标传输退避 (target=%s, delay=%s)", target, delay)
                    return
                if managed and result is _Outcome.DELIVERED:
                    cooldowns.pop(target, None)
            finally:
                images.release(batch_keys)

    async def _deliver_batch(self, batch, remaining, images, image_cooldowns, *, managed, transport_ready):
        result = None
        while batch:
            plan, _, waiting = self._batch_plan(
                batch, remaining, images, image_cooldowns, managed=managed, transport_ready=transport_ready,
            )
            if waiting:
                # 一个目标的取消不取消其它目标正在共享的渲染 Task。
                await asyncio.wait(waiting)
                continue
            if not transport_ready:
                self._settle_plan(plan, remaining, image_cooldowns, managed=managed)
                break
            async with self._notification_send_slots:
                # 等待槽位期间设置/UMO/素材可以改变，不发送等待前组装的旧链。
                plan, starts, waiting = self._batch_plan(
                    batch, remaining, images, image_cooldowns, managed=managed, transport_ready=True,
                )
                if waiting:
                    continue
                self._settle_plan(plan, remaining, image_cooldowns, managed=managed)
                ready = [key for key in batch if isinstance(plan.get(key, (None,))[0], list)]
                if not ready:
                    break
                selected = ready[:BATCH_SIZE]
                merged = {key: starts[_pairing_key(remaining[key][1])] for key in batch
                          if plan.get(key) == (None, "merged_online")}
                status = await self._send_batch(selected, merged, remaining, plan)
                if status is _Outcome.TRANSPORT_FAILED:
                    return status
                if status is _Outcome.DELIVERED:
                    result = status
                    for key in (*selected, *merged):
                        if key not in remaining:
                            for style in ("glass", "classic"):
                                image_cooldowns.pop((key, style), None)
                if len(ready) <= BATCH_SIZE:
                    break
            # 中间成功只确认本次发送；下一个小批重新判定策略。
            batch = [key for key in batch if key in remaining and key not in selected]
        return result

    def _settle_plan(self, plan, remaining, image_cooldowns, *, managed):
        for key, (state, reason) in plan.items():
            if state is _Outcome.RENDER_FAILED:
                if reason in ("image_backoff", "image_unavailable"):
                    if managed and reason == "image_unavailable":
                        style = resolve_render_style(getattr(self, "config", None))
                        delay = _back_off(image_cooldowns, (key, style))
                        logger.info("通知图片独立重试 (type=%s, delay=%s)", remaining[key][1].get("type"), delay)
                    continue
                logger.warning("丢弃不可渲染的通知 (type=%s, reason=%s)", remaining[key][1].get("type"), reason)
            elif state is _Outcome.SKIPPED:
                if reason == "qq_official_sdk_truncates_group_openid":
                    logger.warning("跳过 QQ 官方群通知：当前 AstrBot SDK 会截断含下划线的 OpenID")
                else:
                    logger.debug("通知按策略跳过 (type=%s, reason=%s)", remaining[key][1].get("type"), reason)
            elif state is not _Outcome.DELIVERED:
                continue
            remaining.pop(key, None)

    async def _send_batch(self, selected, merged, remaining, plan):
        claimed = []
        included = set()
        try:
            for key in selected:
                item = remaining[key][1]
                if self._should_send_notification(item, key[0]):
                    claimed.append((key, item))
                    included.add(key)
            if not included:
                return None
            for key, start in merged.items():
                if start in included:
                    item = remaining[key][1]
                    if self._should_send_notification(item, key[0]):
                        claimed.append((key, item))
            included = [key for key in selected if key in included]
            # 同一目标的别名可能有不同 UMO；此刻仍有效的任一个均指向同一群。
            session = plan[included[0]][1]
            chain = MessageChain([component for key in included for component in plan[key][0]])
            try:
                # 不启动额外发送子任务：最后一次检查后在同一协程进入 SDK。
                # 经统一发送入口记录 _last_delivery，并在进入 SDK 前再次拦截不受支持的会话。
                async with asyncio.timeout(SEND_TIMEOUT):
                    response = await send_group_message(self, session, chain)
                # AstrBot 4.29.4 返回是否匹配实例的 bool；旧版/适配封装可正常返回 None。
                if response is False:
                    logger.warning("通知 SDK 未接受发送 (target=%s)", included[0][0])
                    return _Outcome.TRANSPORT_FAILED
            except TimeoutError:
                logger.warning("通知发送超时，平台可能已收到 (target=%s)", included[0][0])
                return _Outcome.TRANSPORT_FAILED
            except Exception as exc:
                logger.warning("通知传输异常 (target=%s, error=%s)", included[0][0], type(exc).__name__)
                return _Outcome.TRANSPORT_FAILED
            for key, item in claimed:
                self._finish_notification(item, key[0], success=True)
                remaining.pop(key, None)
            return _Outcome.DELIVERED
        finally:
            for key, item in claimed:
                self._finish_notification(item, key[0], success=False)

    async def _deliver_records(self, remaining, *, managed):
        if not remaining:
            return
        if not hasattr(self, "_notification_send_slots"):
            self._notification_send_slots = asyncio.Semaphore(SEND_CONCURRENCY)
            self._notification_render_slots = asyncio.Semaphore(RENDER_CONCURRENCY)
        cooldowns = getattr(self, "_notification_cooldowns", {})
        image_cooldowns = getattr(self, "_notification_image_cooldowns", {})
        if managed:
            self._notification_cooldowns = cooldowns
            self._notification_image_cooldowns = image_cooldowns
            for entries in (cooldowns, image_cooldowns):
                for key, (_, expires) in list(entries.items()):
                    if time.monotonic() - expires >= TTL_SECONDS:
                        entries.pop(key, None)
        targets = defaultdict(list)
        for key in sorted(remaining, key=lambda key: queue_order(remaining[key][1])):
            targets[key[0]].append(key)
        images = _RenderTasks(self, remaining)
        tasks = []
        try:
            for keys in targets.values():
                tasks.append(asyncio.create_task(self._deliver_target(
                    keys, remaining, images, cooldowns, image_cooldowns, managed=managed,
                )))
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            await images.close()

    async def _send_merged_notification(self, group_id, notifications):
        """单群直调：游戏库自己持久化失败目标，不套普通队列的 TTL/退避。"""
        if not notifications:
            return []
        # 全局静默且没有任何按群/玩家偏好可覆盖时直接消费；否则逐目标按实际接收群策略判定。
        if in_quiet_hours(getattr(self, "config", None) or {}) and not getattr(self, "notification_overrides", None):
            return []
        remaining = delivery_records(self, {str(group_id): notifications})
        await self._deliver_records(remaining, managed=False)
        return [item for _, item in remaining.values()]

    async def _flush_pending_end_notifications(self):
        lock = getattr(self, "_notification_flush_lock", None)
        if lock is None:
            lock = self._notification_flush_lock = asyncio.Lock()
        async with lock:
            trim_notifications(self)
            pending = self._pending_end_notifications
            if not pending:
                return
            if not hasattr(self, "_deliver_records") or any(
                "_target_key" not in item for items in pending.values() for item in items
            ):
                await _flush_legacy_notifications(self, pending)
                return
            remaining = {notification_event_key(item, item["_target_key"]): (gid, item)
                         for gid, items in pending.items() for item in items if "_target_key" in item}
            self._pending_end_notifications = {}
            self._active_notification_flush = remaining
            try:
                await self._deliver_records(remaining, managed=True)
            finally:
                self._active_notification_flush = {}
                # 包括未开始的子任务、未知送达状态和暂时性失败；已结算项不在 remaining 中。
                for gid, item in remaining.values():
                    self._pending_end_notifications.setdefault(gid, []).append(item)
                trim_notifications(self)
