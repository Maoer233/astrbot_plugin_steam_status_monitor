import asyncio
import os
import tempfile
from typing import Optional

from ...presentation.renderers.steam_list import render_steam_list_image
from ...presentation.renderers.game_start import get_avatar_frame_url, get_avatar_frame_path
from ...shared.config_policy import STYLE_GLASS, resolve_plugin_style
from ...shared.message_images import image_bytes_result
from ...shared.render_worker import RENDER_BUSY_HINT, RenderBusyError
from ...shared.utils.mentions import qq_avatar_url
from .player_status_view import PlayerStatusViewService, build_player_row

__all__ = [
    "build_player_row",
    "handle_steam_list",
    "render_user_list_bytes",
    "render_user_list_image",
    "list_parent",
    "resolve_list_parent",
]


def list_parent(event):
    """返回 (触发者昵称, QQ头像URL)；获取失败返回 (None, None)。"""
    try:
        sender_id = event.get_sender_id()
        sender_name = event.get_sender_name()
    except Exception:
        return None, None
    url = qq_avatar_url(sender_id)
    return sender_name, url


def _find_cached_steam_avatar_url(plugin, sid: str, user_list=None) -> Optional[str]:
    """优先从当前列表行或内存状态缓存中提取指定 SteamID 的头像 URL。"""
    for row in (user_list or ()):
        if isinstance(row, dict) and str(row.get("sid") or "") == sid:
            url = str(row.get("avatar_url") or "").strip()
            if url:
                return url

    last_states = getattr(plugin, "group_last_states", None) or {}
    if isinstance(last_states, dict):
        for group_map in last_states.values():
            if not isinstance(group_map, dict):
                continue
            state = group_map.get(sid)
            if isinstance(state, dict):
                url = str(state.get("avatarfull") or state.get("avatar_url") or "").strip()
                if url:
                    return url
    return None


async def resolve_list_parent(plugin, event, user_list=None):
    """解析列表顶栏展示信息：(发起者昵称, 首选头像URL, 绑定SteamID, 回退ID头像URL)。

    规则：
    1. 若发起者 ID 已在 _bind_data 中绑定 SteamID，则优先使用其绑定的 Steam 头像
       （依次查找本轮 user_list -> group_last_states -> fetch_player_status -> 本地 sid 缓存）；
    2. 若发起者未绑定 SteamID，或无法取得任何 Steam 头像，则回退使用当前发起者 ID 头像（如 QQ 头像）。
    """
    try:
        raw_sender_id = event.get_sender_id()
        sender_name = event.get_sender_name()
    except Exception:
        return None, None, None, None

    sender_id = str(raw_sender_id or "").strip()
    sender_avatar_url = qq_avatar_url(sender_id)
    if not sender_id:
        return sender_name, sender_avatar_url, None, sender_avatar_url

    bind_data = getattr(plugin, "_bind_data", None) or {}
    bind_info = bind_data.get(sender_id) if isinstance(bind_data, dict) else None
    bound_sid = str((bind_info or {}).get("sid") or "").strip() if isinstance(bind_info, dict) else ""
    if not bound_sid:
        return sender_name, sender_avatar_url, None, sender_avatar_url

    steam_avatar_url = _find_cached_steam_avatar_url(plugin, bound_sid, user_list=user_list)
    if not steam_avatar_url:
        fetcher = getattr(plugin, "fetch_player_status", None)
        if callable(fetcher):
            try:
                status = await fetcher(bound_sid)
                if isinstance(status, dict):
                    steam_avatar_url = str(
                        status.get("avatarfull") or status.get("avatar_url") or ""
                    ).strip() or None
            except Exception:
                steam_avatar_url = None

    if steam_avatar_url:
        return sender_name, steam_avatar_url, bound_sid, sender_avatar_url

    data_dir = str(getattr(plugin, "data_dir", "") or "")
    if data_dir and os.path.exists(os.path.join(data_dir, "avatars", f"{bound_sid}.jpg")):
        return sender_name, None, bound_sid, sender_avatar_url

    return sender_name, sender_avatar_url, bound_sid, sender_avatar_url


async def collect_list_assets(plugin, user_list, *, proxy=None, style=None):
    cfg = getattr(plugin, "config", None) or {}
    steam_style = cfg.get("enable_steam_style", False)
    effective_style = resolve_plugin_style(cfg, override=style)
    need_covers = (effective_style == STYLE_GLASS) or (not steam_style)
    from ...presentation.renderers.game_start import get_cover_path
    from ...presentation.renderers.steam_list import MAX_LIST_ROWS

    limit = asyncio.Semaphore(4)

    async def collect_user_assets(user):
        sid = user.get("sid", "")
        gid = user.get("gameid", "")
        if not sid:
            return sid, None, None

        async def resolve_frame():
            fp = await get_avatar_frame_path(plugin.data_dir, sid, proxy=proxy)
            if fp:
                return fp
            frame_url = await get_avatar_frame_url(sid, proxy=proxy)
            if not frame_url:
                return None
            return await get_avatar_frame_path(plugin.data_dir, sid, frame_url, proxy=proxy)

        frame_task = resolve_frame()
        cover_task = (
            get_cover_path(
                plugin.data_dir,
                gid,
                user.get("game", ""),
                sgdb_api_key=getattr(plugin, "SGDB_API_KEY", None),
                appid=gid,
                proxy=proxy,
                api_key=getattr(plugin, "API_KEY", None),
                sgdb_api_base=getattr(plugin, "SGDB_API_BASE", None),
                steam_api_base=getattr(plugin, "STEAM_API_BASE", None),
            )
            if gid and need_covers
            else _async_none()
        )
        frame_path, cover_path = await asyncio.gather(frame_task, cover_task)
        return sid, frame_path, cover_path

    async def bounded_assets(user):
        async with limit:
            return await collect_user_assets(user)

    assets = await asyncio.gather(*(bounded_assets(user) for user in user_list[:MAX_LIST_ROWS]))
    avatar_frame_paths = {
        sid: frame_path for sid, frame_path, _ in assets if sid and frame_path
    }
    covers = {
        sid: cover_path for sid, _, cover_path in assets if sid and cover_path
    }
    return avatar_frame_paths, covers, steam_style


async def _async_none():
    return None


async def render_user_list_bytes(plugin, event, user_list, *, font_path: Optional[str] = None, proxy=None, style: Optional[str] = None):
    proxy = plugin.proxy if proxy is None else proxy
    effective_style = resolve_plugin_style(getattr(plugin, "config", None), override=style)
    assets = collect_list_assets(plugin, user_list, proxy=proxy, style=effective_style)
    parent_avatar_sid = parent_fallback_url = None
    if effective_style == STYLE_GLASS:
        (avatar_frame_paths, covers, steam_style), (
            parent_name, parent_avatar_url, parent_avatar_sid, parent_fallback_url,
        ) = await asyncio.gather(assets, resolve_list_parent(plugin, event, user_list=user_list))
    else:
        avatar_frame_paths, covers, steam_style = await assets
        # 经典好友列表沿用发起者 QQ 头像；V3 卡片没有顶栏。
        parent_name, parent_avatar_url = list_parent(event) if steam_style else (None, None)
    img_bytes = await render_steam_list_image(
        plugin.data_dir,
        user_list,
        font_path=font_path,
        proxy=proxy,
        avatar_frame_paths=avatar_frame_paths,
        covers=covers,
        steam_style=steam_style,
        parent_name=parent_name,
        parent_avatar_url=parent_avatar_url,
        parent_avatar_sid=parent_avatar_sid,
        parent_fallback_url=parent_fallback_url,
        style=effective_style,
        version=getattr(plugin, "_plugin_version", None),
    )
    return img_bytes or None


async def render_user_list_image(plugin, event, user_list, *, font_path: Optional[str] = None, proxy=None, style: Optional[str] = None):
    """兼容旧路径调用；新命令使用 bytes，由组件持有图片。"""
    png = await render_user_list_bytes(plugin, event, user_list, font_path=font_path, proxy=proxy, style=style)
    if not png:
        return None
    with tempfile.NamedTemporaryFile(delete=False, suffix=".png") as tmp:
        tmp.write(png)
        return tmp.name


async def handle_steam_list(
    self,
    event,
    *,
    group_id: Optional[str] = None,
    font_path: Optional[str] = None,
    proxy: str = None,
    **_kwargs,
):
    """列出所有玩家当前状态（图片美化版，分群支持）"""
    if not group_id:
        if hasattr(event, "get_group_id"):
            group_id = str(event.get_group_id() or "default")
        elif hasattr(event, "group_id"):
            group_id = str(event.group_id or "default")
        else:
            group_id = "default"
    view = getattr(self, "player_status_view", None) or PlayerStatusViewService(self)
    user_list = await view.build_group_rows(group_id)
    try:
        png = await render_user_list_bytes(self, event, user_list, font_path=font_path, proxy=proxy)
    except RenderBusyError:
        yield event.plain_result(RENDER_BUSY_HINT)
        return
    if png:
        yield image_bytes_result(event, png)
    else:
        yield event.plain_result("渲染图片失败")
