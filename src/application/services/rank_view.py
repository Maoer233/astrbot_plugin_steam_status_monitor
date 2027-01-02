import os
import tempfile
from dataclasses import dataclass
from datetime import datetime
from typing import List, Optional, Tuple

from ...domain.ranking.push_scopes import build_rank_push_scopes
from ...presentation.renderers.game_start import get_avatar_frame_path, get_avatar_frame_url
from ...presentation.renderers.glass_theme import resolve_plugin_style
from ...presentation.renderers.rank import render_rank_image
from ...shared.config_policy import config_bool
from ...shared.fonts import resolve_font_path
from ...shared.logging import logger
from ...shared.utils.notify_session import (
    delivery_block_reason, group_notification_target, group_transport_block_reason,
    is_valid_group_id, notification_adapter, send_group_message,
)


def update_rank_push(plugin, *, add=(), remove=(), global_scope=None):
    from ...infrastructure.persistence.monitor_write import monitor_batch

    try:
        with monitor_batch(plugin) as batch:
            old_groups = plugin.rank_push_groups
            removed = set(remove)
            plugin.rank_push_groups = list(dict.fromkeys(
                gid for gid in [*old_groups, *add] if gid not in removed
            ))
            if global_scope is not None:
                plugin.rank_push_all = global_scope
            batch.save(plugin._save_rank_push_groups)
    except Exception as exc:
        raise OSError("订阅保存失败，请检查插件数据目录权限及可用空间。") from exc


def parse_rank_period(period: str = "") -> Tuple[int, str]:
    period = (period or "").strip().lower()
    if period == "week":
        return 7, "最近7天"
    if period == "month":
        return 30, "最近30天"
    if period.isdigit():
        days = int(period) or 1
        if days <= 0:
            days = 1
        return days, f"最近{days}天"
    return 1, "今日"


def lookup_top_game_id(play_records, ranking, sid, top_name, days, base_day_offset) -> Optional[str]:
    for index in range(days):
        day_data = play_records.get(ranking.day_key(base_day_offset - index), {})
        for game_id, game_info in day_data.get(sid, {}).items():
            if game_info.get("name") == top_name:
                return game_id
    return None


class RankViewService:
    """排行展示：补昵称/头像/主玩游戏，再出图。不记账。"""

    def __init__(self, plugin):
        self._plugin = plugin

    async def enrich(self, rank_data: List[dict], *, days: int, base_day_offset: int = 0) -> List[dict]:
        plugin = self._plugin
        ranking = plugin.ranking_service
        sid_set = {player["sid"] for player in rank_data}
        sid_info = {}
        if sid_set:
            status_map = await plugin.fetch_player_statuses_batch(list(sid_set))
            for sid, info in status_map.items():
                sid_info[sid] = {
                    "name": info.get("name") or sid,
                    "avatar_url": info.get("avatarfull") or info.get("avatar"),
                }
        play_records = getattr(plugin, "play_records", {}) or {}
        for player in rank_data:
            sid = player["sid"]
            info = sid_info.get(sid, {})
            fallback = info.get("name", sid[-8:] if len(sid) >= 8 else sid)
            player["name"] = plugin._resolve_bind_name(sid, fallback)
            player["avatar_url"] = info.get("avatar_url")
            player["top_game_id"] = None
            games = player.get("games") or []
            if not games:
                continue
            player["top_game_id"] = lookup_top_game_id(
                play_records,
                ranking,
                sid,
                games[0]["name"],
                days,
                base_day_offset,
            )
            for game in games:
                gid = game.get("gameid")
                if not gid:
                    continue
                resolved = await plugin.get_chinese_game_name(str(gid), game.get("name"))
                if resolved:
                    game["name"] = resolved
        return rank_data

    async def collect_frames(self, rank_data: List[dict]) -> dict:
        plugin = self._plugin
        avatar_frame_paths = {}
        for player in rank_data:
            sid = player.get("sid", "")
            if not sid:
                continue
            frame_path = await get_avatar_frame_path(plugin.data_dir, sid, proxy=plugin.proxy)
            if not frame_path:
                frame_url = await get_avatar_frame_url(sid, proxy=plugin.proxy)
                if frame_url:
                    frame_path = await get_avatar_frame_path(
                        plugin.data_dir,
                        sid,
                        frame_url,
                        proxy=plugin.proxy,
                    )
            if frame_path:
                avatar_frame_paths[sid] = frame_path
        return avatar_frame_paths

    async def render_bytes(
        self, rank_data: List[dict], period_label: str, *, style: Optional[str] = None,
    ) -> Optional[bytes]:
        plugin = self._plugin
        effective_style = resolve_plugin_style(getattr(plugin, "config", None), override=style)
        avatar_frame_paths = await self.collect_frames(rank_data)

        async def cover_fetcher(gameid):
            return await plugin.get_game_cover_url(gameid)

        font_path = resolve_font_path("NotoSansHans-Regular.otf")
        from ...plugin.web_fields import renderer_options
        # 主题策略仍由 renderer_options 提供扩展位；本轮已解析的 effective_style 优先。
        renderer_kwargs = dict(renderer_options(plugin))
        renderer_kwargs["style"] = effective_style
        img_bytes = await render_rank_image(
            plugin.data_dir,
            rank_data,
            period_label,
            font_path=font_path,
            proxy=plugin.proxy,
            cover_fetcher=cover_fetcher, **renderer_kwargs,
            avatar_frame_paths=avatar_frame_paths,
            version=getattr(plugin, "_plugin_version", None),
        )
        return img_bytes or None

    async def render_file(
        self, rank_data: List[dict], period_label: str, *, style: Optional[str] = None,
    ) -> Optional[str]:
        return self._write_image(await self.render_bytes(rank_data, period_label, style=style))

    @staticmethod
    def _write_image(png: Optional[bytes]) -> Optional[str]:
        if not png:
            return None
        with tempfile.NamedTemporaryFile(delete=False, suffix=".png") as tmp:
            tmp.write(png)
            return tmp.name

    async def render_aggregated_bytes(
        self,
        *,
        days: int,
        period_label: str,
        group_id: Optional[str] = None,
        base_day_offset: int = 0,
        style: Optional[str] = None,
    ) -> Optional[bytes]:
        plugin = self._plugin
        effective_style = resolve_plugin_style(getattr(plugin, "config", None), override=style)
        ranking = plugin.ranking_service
        rank_data = ranking.aggregate(
            days=days,
            sids=ranking.target_sids(group_id),
            base_day_offset=base_day_offset,
        )
        if not rank_data:
            return None
        await self.enrich(rank_data, days=days, base_day_offset=base_day_offset)
        png = await self.render_bytes(rank_data, period_label, style=effective_style)
        if not png:
            raise RuntimeError("渲染图片失败")
        return png

    async def render_aggregated(
        self, *, days: int, period_label: str, group_id: Optional[str] = None,
        base_day_offset: int = 0, style: Optional[str] = None,
    ) -> Optional[str]:
        """保留每日推送等待上传结束后清理的路径契约。"""
        png = await self.render_aggregated_bytes(
            days=days, period_label=period_label, group_id=group_id,
            base_day_offset=base_day_offset, style=style,
        )
        return self._write_image(png)

    def configure_push(self, param: str, group_id: Optional[str] = None) -> "RankPushConfigResult":
        plugin = self._plugin
        raw = (param or "").strip()
        action = raw.split()[0].lower() if raw else ""
        groups = list(getattr(plugin, "rank_push_groups", []) or [])
        paused = not config_bool(getattr(plugin, "config", None), "rank_push_enabled")
        pause_hint = "自动推送已暂停，请在插件设置「每日排行榜」中开启。"
        if action == "list":
            if groups:
                mode = "全局" if getattr(plugin, "rank_push_all", False) else "分群"
                return RankPushConfigResult(
                    f"当前排行榜推送模式：{mode}排行，推送群：{', '.join(groups)}"
                    + ("\n" + pause_hint if paused else "")
                )
            return RankPushConfigResult(
                "当前未开启任何排行榜推送。使用 /steam rank_on 或 /steam rank_on all 开启。"
            )
        if action == "test":
            return RankPushConfigResult("正在生成昨日排行榜，稍等...", should_push=True)
        if action.startswith("del"):
            parts = raw.split()
            target = parts[1] if len(parts) >= 2 else (group_id or "default")
            if target in plugin.rank_push_groups:
                try:
                    update_rank_push(plugin, remove=[target])
                except OSError as exc:
                    return RankPushConfigResult(str(exc))
                return RankPushConfigResult(f"已关闭群 {target} 的每日排行榜推送。")
            return RankPushConfigResult(f"群 {target} 未在推送列表中。")
        if not is_valid_group_id(group_id):
            return RankPushConfigResult("请在群聊中开启排行榜推送。")
        try:
            update_rank_push(plugin, add=[group_id], global_scope=action == "all")
        except OSError as exc:
            return RankPushConfigResult(str(exc))
        if paused:
            return RankPushConfigResult("已保存排行榜订阅。" + pause_hint)
        if plugin.rank_push_all:
            return RankPushConfigResult("已开启每日排行榜自动推送（全局排行）")
        return RankPushConfigResult("已开启本群每日排行榜自动推送。")

    def _push_scopes(self):
        return build_rank_push_scopes(
            getattr(self._plugin, "rank_push_groups", []),
            use_global_rank=getattr(self._plugin, "rank_push_all", False),
        )

    def scheduled_targets(self, now_dt):
        """锁定本轮允许的 (接收群, 数据范围) 和实际会话，静默结束后不扩大发送。"""
        plugin = self._plugin
        sessions = getattr(plugin, "notify_sessions", {})
        targets = {}
        for scope in self._push_scopes():
            group_id, _ = scope
            session = sessions.get(group_id)
            if (not delivery_block_reason(plugin, session, group_id)
                    and (now_dt is None or plugin._rank_push_allowed(now_dt, group_id))):
                targets[scope] = session
        return targets

    async def push_daily(self, *, scheduled_targets=None) -> None:
        """手动测试不传快照；自动发送仅允许收窄调度时的目标。"""
        plugin = self._plugin
        # 一轮推送的所有目标共享同一主题；下一轮重新读取设置。
        round_style = resolve_plugin_style(getattr(plugin, "config", None))
        scopes = self._push_scopes()
        if not scopes:
            logger.warning(
                "[排行榜] 没有目标群可推送"
                "（请先使用 /steam rank_on 或 /steam rank_on all 开启推送）"
            )
            return

        # Manual tests bypass quiet hours only, never account/scope checks.
        targets = self.scheduled_targets(None) if scheduled_targets is None else dict(scheduled_targets)
        rendered_files = {}
        try:
            for scope in scopes:
                target_group_id, data_group_id = scope
                if scope not in targets:
                    continue
                render_key = (
                    ("global", None)
                    if data_group_id is None
                    else ("group", data_group_id)
                )
                if render_key not in rendered_files:
                    try:
                        tmp_path = await self.render_aggregated(
                            days=1,
                            period_label="昨日",
                            group_id=data_group_id,
                            base_day_offset=-1,
                            style=round_style,
                        )
                        if not tmp_path:
                            scope_label = (
                                "全部群"
                                if data_group_id is None
                                else f"群 {data_group_id}"
                            )
                            logger.info(f"[排行榜] {scope_label}昨日无游玩记录，跳过推送")
                        rendered_files[render_key] = tmp_path
                    except Exception as exc:
                        logger.error(
                            f"[排行榜] 渲染群 {data_group_id or '全局'} 昨日榜单失败: {type(exc).__name__}"
                        )
                        rendered_files[render_key] = None

                tmp_path = rendered_files[render_key]
                if not tmp_path:
                    continue
                try:
                    session = getattr(plugin, "notify_sessions", {}).get(target_group_id)
                    # 渲染期间订阅、会话、群开关或通知偏好都可能变化；发送前按当前状态复核。
                    if (session != targets[scope] or scope not in self._push_scopes()
                            or delivery_block_reason(plugin, session, target_group_id)
                            or (scheduled_targets is not None
                                and not plugin._rank_push_allowed(datetime.now(), target_group_id))):
                        continue
                    adapter = notification_adapter(getattr(plugin, "context", None), session)
                    target = group_notification_target(session, adapter=adapter, group_id=target_group_id)
                    if not target:
                        logger.warning(f"[排行榜] 群 {target_group_id} 未找到有效推送会话，跳过")
                        continue
                    if group_transport_block_reason(adapter, target[1]):
                        logger.warning("[排行榜] 跳过不受当前 SDK 支持的 QQ 官方群（群 OpenID 含下划线）")
                        continue
                    if await self.send_rank_image(session, tmp_path) is False:
                        logger.warning("[排行榜] 未匹配投递平台或投递被拦截，请核对账号和群会话")
                        continue
                    logger.info(f"[排行榜] 已推送昨日排行榜到群 {target_group_id}")
                except Exception as exc:
                    logger.error(f"[排行榜] 推送群 {target_group_id} 失败: {type(exc).__name__}")
        except Exception as exc:
            logger.error(f"[排行榜] 每日推送异常: {type(exc).__name__}")
        finally:
            for tmp_path in {path for path in rendered_files.values() if path}:
                try:
                    os.unlink(tmp_path)
                except OSError as exc:
                    logger.warning(f"[排行榜] 清理临时图片失败 {tmp_path}: {exc}")

    async def send_rank_image(self, session: str, tmp_path: str) -> bool:
        from astrbot.api.event import MessageChain
        from astrbot.api.message_components import Image, Plain

        return await send_group_message(
            self._plugin, session,
            MessageChain([
                Plain("📊 昨日游戏时长排行榜来啦！\n"),
                Image.fromFileSystem(tmp_path),
            ]),
        )


@dataclass(frozen=True)
class RankPushConfigResult:
    message: str
    should_push: bool = False
