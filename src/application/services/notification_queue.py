"""普通状态通知：有界内存队列、稳定目标和路由来源。"""

from collections import Counter
import time

from ...shared.logging import logger
from ...shared.utils.notify_session import group_notification_target, notification_adapter


TTL_SECONDS = 1800
PER_SESSION_LIMIT = 100
GLOBAL_LIMIT = 1000


def _get(mapping, key, default=None):
    if key in mapping:
        return mapping[key]
    return next((value for raw, value in mapping.items() if str(raw) == key), default)


def _enabled(plugin, gid):
    return _get(getattr(plugin, "group_monitor_enabled", {}) or {}, gid, True)


def _direct(plugin, gid, sid):
    groups = getattr(plugin, "group_steam_ids", None)
    return groups is None or any(str(value) == sid for value in (_get(groups, gid) or ()))


def _links(plugin, sid):
    return _get(getattr(plugin, "push_groups", {}) or {}, sid) or ()


def target_for_session(plugin, session, gid=None):
    adapter = notification_adapter(getattr(plugin, "context", None), session)
    return group_notification_target(session, adapter=adapter, group_id=gid)


def _group_session(plugin, gid):
    if not _enabled(plugin, gid):
        return None
    return _get(getattr(plugin, "notify_sessions", {}) or {}, gid)


def notification_routes(plugin, group_id, sid):
    """产出 (目标键, 来源, 当前 UMO)。直订/联动即使同目标也分别保留。"""
    gid, sid = str(group_id), str(sid)
    sources = []
    if _direct(plugin, gid, sid):
        sources.append(("direct", gid))
    sources.extend(("linked", str(dest)) for dest in _links(plugin, sid))
    for source in dict.fromkeys(sources):
        session = _group_session(plugin, source[1])
        if session and (target := target_for_session(plugin, session, source[1])):
            yield target, source, session


def current_delivery_session(plugin, notification):
    """发送前只解析本投递已拥有、且依然有效的来源；不改投其它实例/群。"""
    target, sid = notification["_target_key"], str(notification.get("sid"))
    links = {str(gid) for gid in _links(plugin, sid)}
    for kind, gid in notification["_sources"]:
        if kind == "direct" and not _direct(plugin, gid, sid):
            continue
        if kind == "linked" and gid not in links:
            continue
        session = _group_session(plugin, gid)
        if session and target_for_session(plugin, session, gid) == target:
            return session
    return None


def _token(value):
    """逻辑 ID 支持标量/元组以及 JSON 往返后的列表。"""
    if isinstance(value, (tuple, list)):
        return tuple(_token(item) for item in value)
    if isinstance(value, dict):
        return tuple((key, _token(item)) for key, item in sorted(value.items(), key=lambda pair: str(pair[0])))
    return value


def notification_event_key(notification, target):
    kind = notification.get("type")
    sid = str(notification.get("sid"))
    if notification.get("_event_id") is not None:
        return target, sid, "event_id", str(kind), _token(notification["_event_id"])

    # 兼容普通旧调用和游戏库已持久化的事件（同一批的页码不能混淆）。
    time_field = {
        "start": "start_time", "end": "quit_time",
        "owned": "added_at", "owned_batch": "added_at",
    }.get(kind, "event_time")
    event_time = notification.get(time_field, notification.get("event_time"))
    identifier = notification.get("gameid")
    if kind == "owned_batch":
        identifier = "p{0}/{1}".format(notification.get("page") or 1, notification.get("pages") or 1)
    try:
        event_time = int(event_time) if event_time is not None else None
    except (TypeError, ValueError, OverflowError):
        event_time = str(event_time)
    return target, sid, str(identifier), str(kind), event_time


def _normalise_delivery(plugin, gid, notification):
    item = dict(notification)
    if "_target_key" in item and "_sources" in item:
        # 游戏库的重试经过 JSON，元组会变成列表。
        item["_target_key"] = tuple(item["_target_key"])
        item["_sources"] = tuple(tuple(source) for source in item["_sources"])
        if current_delivery_session(plugin, item):
            yield gid, item
        return

    legacy_session = item.pop("_target_session", None)
    legacy_target = target_for_session(plugin, legacy_session, gid) if legacy_session else None
    for target, source, _ in notification_routes(plugin, gid, item.get("sid")):
        if legacy_session and target != legacy_target:
            continue
        # 队列外层保留群桶以兼容现有监控清理；身份、容量和投递均用稳定键。
        yield source[1], dict(item, _target_key=target, _sources=(source,))


def merge_sources(kept, other):
    # 保持直订优先和原路由顺序，同时保留所有等价路由。
    sources = dict.fromkeys((*kept["_sources"], *other["_sources"]))
    kept["_sources"] = tuple(sorted(sources, key=lambda source: source[0] != "direct"))


def delivery_records(plugin, groups):
    """把跨群候选归并成单个目标/事件投递。"""
    records = {}
    for gid, notifications in groups.items():
        for notification in notifications:
            for bucket, item in _normalise_delivery(plugin, str(gid), notification):
                key = notification_event_key(item, item["_target_key"])
                if key in records:
                    merge_sources(records[key][1], item)
                else:
                    records[key] = (bucket, item)
    return records


def _stamp(plugin, notification, now):
    notification.setdefault("_enqueued_at", now)
    if "_queue_order" not in notification:
        plugin._notification_queue_sequence = getattr(plugin, "_notification_queue_sequence", 0) + 1
        notification["_queue_order"] = plugin._notification_queue_sequence


def enqueue_notifications(plugin, group_id, notifications):
    if not notifications:
        return
    now = time.time()
    queue = plugin._pending_end_notifications
    for notification in notifications:
        item = dict(notification)
        _stamp(plugin, item, now)
        queue.setdefault(str(group_id), []).append(item)
    trim_notifications(plugin, now)


def queue_order(item):
    return item.get("_enqueued_at", 0), item.get("_queue_order", 0)


def trim_notifications(plugin, now=None):
    now = time.time() if now is None else now
    queue = plugin._pending_end_notifications
    if not queue:
        return 0
    fresh = {}
    expired = 0
    for gid, items in queue.items():
        for item in items:
            _stamp(plugin, item, now)
            if now - item["_enqueued_at"] >= TTL_SECONDS:
                expired += 1
            else:
                fresh.setdefault(gid, []).append(item)

    if not hasattr(plugin, "notify_sessions"):
        # 不带通知路由的 SessionService 调用方仍可观察原始入队事件。
        records = {(gid, item["_queue_order"]): (gid, item)
                   for gid, items in fresh.items() for item in items}
    else:
        records = delivery_records(plugin, fresh)
    active = getattr(plugin, "_active_notification_flush", {})
    counts = Counter(item["_target_key"] for _, item in active.values())
    kept = []
    dropped = 0
    # 保留最新，向发送端交付时仍从最早开始。重试复用原时间和顺序号。
    for key, (bucket, item) in sorted(records.items(), key=lambda record: queue_order(record[1][1]), reverse=True):
        if key in active:
            merge_sources(active[key][1], item)
            continue
        target = item.get("_target_key", bucket)
        if counts[target] >= PER_SESSION_LIMIT or len(kept) + len(active) >= GLOBAL_LIMIT:
            dropped += 1
            continue
        counts[target] += 1
        kept.append((bucket, item))
    queue.clear()
    for bucket, item in reversed(kept):
        queue.setdefault(bucket, []).append(item)
    if expired or dropped:
        logger.info("通知队列清理: expired=%s, dropped=%s, pending=%s, active=%s",
                    expired, dropped, len(kept), len(active))
    return expired + dropped
