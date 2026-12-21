"""Resolve display names without changing notification routing."""
import asyncio
import inspect

from ...application.services.monitor_groups import MonitorGroups
from ...shared.utils.notify_session import (
    build_group_notify_session, extract_group_session_id, is_valid_group_id,
)

from ...shared.logging import logger


def _platform(plugin, session):
    context = plugin.context
    platform_id = session.partition(":")[0]
    if platform_id:
        lookup = getattr(context, "get_platform_inst", None)
        bound = lookup(platform_id) if callable(lookup) else None
        if bound is not None:
            return bound
    # Without a binding never guess between different accounts.
    manager = getattr(context, "platform_manager", None)
    candidates = list(getattr(manager, "platform_insts", ()) or ())
    if platform_id:
        # Older Shell bindings sometimes store the adapter type instead of its instance ID.
        candidates = [p for p in candidates if callable(getattr(p, "meta", None))
                      and platform_id in (getattr(p.meta(), "id", None), getattr(p.meta(), "name", None))]
    return candidates[0] if len(candidates) == 1 else None


async def _lookup(platform, gid, session, refresh):
    direct = getattr(platform, "get_group_info", None)
    if callable(direct):
        info = direct(gid)
    elif gid.isascii() and gid.isdigit():
        getter = getattr(platform, "get_client", None)
        client = getter() if callable(getter) else getattr(platform, "bot", None)
        action = getattr(client, "call_action", None)
        kwargs = {"group_id": int(gid)}
        if refresh:
            kwargs["no_cache"] = True
        if callable(action):
            account, sep, target = session.rsplit(":", 1)[-1].partition("_")
            if sep and target == gid and account.isdigit() and int(account):
                kwargs["self_id"] = account
            info = action("get_group_info", **kwargs)
        elif callable(getattr(client, "get_group_info", None)):
            info = client.get_group_info(**kwargs)
        else:
            return None
    else:
        return None
    if inspect.isawaitable(info):
        info = await info
    if isinstance(info, dict):
        info = info.get("data", info)
    name = info.get("group_name") if isinstance(info, dict) else getattr(info, "group_name", None)
    return name.strip() if isinstance(name, str) else None


async def resolve_names(plugin, refresh=False, known=None, *, visible=None):
    if visible is None:
        visible = MonitorGroups(plugin).members
    sessions = getattr(plugin, "notify_sessions", {}) or {}
    names = dict(known or {})
    limit = asyncio.Semaphore(4)

    async def resolve(gid):
        session = sessions.get(gid, "")
        try:
            platform = _platform(plugin, session)
            if platform is None:
                return
            async with limit:
                name = await asyncio.wait_for(_lookup(platform, gid, session, refresh), 3)
            if name:
                names[gid] = name
        except Exception as exc:
            logger.debug(f"群 {gid} 名称查询失败：{type(exc).__name__}")

    tasks = [asyncio.create_task(resolve(gid)) for gid in visible if gid not in names]
    if tasks:
        try:
            await asyncio.wait(tasks, timeout=6)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    return names


async def _joined(platform, refresh):
    direct = getattr(platform, "get_group_list", None)
    if callable(direct):
        result = direct()
    else:
        getter = getattr(platform, "get_client", None)
        client = getter() if callable(getter) else getattr(platform, "bot", None)
        action = getattr(client, "call_action", None)
        if callable(action):
            result = action("get_group_list", **({"no_cache": True} if refresh else {}))
        elif callable(getattr(client, "get_group_list", None)):
            result = client.get_group_list()
        else:
            return None
    if inspect.isawaitable(result):
        result = await result
    if isinstance(result, dict):
        if result.get("status") == "failed" or result.get("retcode", 0) not in (0, "0"):
            return None
        result = result.get("data")
    return result if isinstance(result, (list, tuple)) else None


async def promotion_membership(plugin):
    """A missing account means unknown membership, not an empty directory."""
    membership = {}
    await group_directory(plugin, refresh=True, include_names=False, membership=membership)
    return membership


async def group_directory(plugin, refresh=False, *, platform_id=None, include_names=True, membership=None):
    """Read-only directory: never add groups or change bindings during discovery."""
    manager = getattr(getattr(plugin, "context", None), "platform_manager", None)
    platforms = list(getattr(manager, "platform_insts", ()) or ())
    sessions = getattr(plugin, "notify_sessions", {}) or {}
    joined = {}
    known = {}
    visible = MonitorGroups(plugin).members if include_names else {}

    seen, ambiguous, complete_ids = set(), set(), set()

    async def collect(platform):
        try:
            pid = str(platform.meta().id or "").strip()
            if pid in seen:
                ambiguous.add(pid)
            seen.add(pid)
            if not pid or ":" in pid or (platform_id is not None and pid != platform_id):
                return False
            groups = await asyncio.wait_for(_joined(platform, refresh), 4)
            if groups is None:
                return False
            ids = set()
            complete = True
            for group in groups:
                def field(key):
                    return group.get(key) if isinstance(group, dict) else getattr(group, key, None)

                gid = str(field("group_id") or "").strip()
                if not is_valid_group_id(gid):
                    complete = False
                    continue
                ids.add(gid)
                name = str(field("group_name") or "").strip()
                bound = sessions.get(gid, "")
                session = build_group_notify_session(pid, gid, adapter=getattr(platform.meta(), "name", None))
                conflict = False
                if bound:
                    if (isinstance(bound, str) and _platform(plugin, bound) is platform
                            and extract_group_session_id(bound, adapter=getattr(platform.meta(), "name", None), group_id=gid) == gid):
                        session = bound
                    else:
                        conflict = True
                if name and not conflict and gid in visible and (bound or len(platforms) == 1):
                    known[gid] = name
                joined[pid, gid] = {"id": gid, "name": name, "platform": pid,
                                    "session": session, "conflict": conflict}
            if membership is not None and complete:
                membership[pid] = ids
            if complete:
                complete_ids.add(pid)
            return True
        except Exception as exc:
            logger.debug(f"平台群列表查询失败：{type(exc).__name__}")
            return False

    results = await asyncio.gather(*(collect(platform) for platform in platforms))
    if membership is not None:
        for pid in ambiguous:
            membership.pop(pid, None)
    names = known
    if include_names and platform_id is None:
        names = await resolve_names(plugin, refresh, known, visible=visible)
    return {"group_names": names, "joined_groups": list(joined.values()),
            "complete_count": len(complete_ids - ambiguous), "platform_count": len(results), "available_count": sum(results)}
