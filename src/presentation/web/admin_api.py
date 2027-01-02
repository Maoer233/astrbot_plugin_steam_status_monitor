# -*- coding: utf-8 -*-
"""AstrBot Plugin Pages API for the Steam Monitor dashboard."""
import asyncio
import base64
import hashlib
import json
import mimetypes
import os
from datetime import datetime
from functools import wraps

from astrbot.api.web import error_response, json_response, request

from .qqofficial_settings import (
    QQ_OFFICIAL_DEFAULTS,
    mask_secret,
    normalise_qq_official_settings,
)
from .response_cache import AsyncTTLCache
from ...application.services.monitor_admin import MonitorAdminService
from ...application.services.monitor_backup import MonitorBackupError, project_monitor_payload
from ...application.services.monitor_groups import MonitorGroups
from ...application.services.monitor_health import build_monitor_health, runtime_issues
from ...application.services.monitor_restore import ConfirmationTickets, RestoreConfirmations
from ...domain.monitoring.notification_policy import (
    is_notification_group, normalize_notification_overrides, notification_defaults,
)
from ...domain.ranking.push_scopes import build_rank_push_scopes
from ...infrastructure.clients.status_keys import probe_status_key, status_key_report
from ...infrastructure.persistence.monitor_backup_store import MonitorBackupStore
from ...infrastructure.persistence.monitor_write import MonitorWriteError, check_storage, monitor_batch
from ...plugin.runtime_config import (
    ConfigSaveError, resume_groups, rank_push_patch, save_settings_patch, validated_patch, publish_patch,
    SETTINGS_SCHEMA as SETTINGS_SCHEMA, WEB_INT_RANGES as WEB_INT_RANGES,  # legacy imports
)
from ...plugin.settings_update import parse_setting
from ...plugin.settings_update import web_settings_payload as _typed_web_settings_payload
from ...plugin.web_fields import (
    QQ_PRIVATE, WRITE_ONLY as WEB_WRITE_ONLY, renderer_options, resolve_private_fields,
    web_settings_payload as _fields_web_settings_payload,
)
from ...shared.config_policy import config_bool, parse_bool, resolve_plugin_style
from ...shared.network import httpx_client_kwargs
from ...shared.logging import logger, register_sensitive_values
from ...application.services.rank_view import update_rank_push
from ...shared.utils.notify_session import (
    accepts_binding, bound_group_platform, compatible_session, delivery_block_reason,
    is_valid_group_id, parse_group_target,
)
from .group_names import promotion_membership
from .statistics import (
    MAX_PROFILE_DAYS,
    _session_interval,
    build_active_profile,
    build_dashboard_stats,
    build_groups,
    build_heatmap_data,
    build_player_search_index,
    build_report_window,
    player_groups,
    report_entries,
    report_totals,
    round_minutes,
)
from astrbot.core.star.command_management import (
    list_commands,
    update_command_permission,
)

# 尝试导入父包的工具函数（运行时可能因 AstrBot 加载机制失败，优雅降级）
try:
    from ..renderers.rank import render_rank_image
except ImportError:
    render_rank_image = None

PLUGIN_NAME = "steam_status_monitor_V3"

def _get_player_display_name(p, sid, *, primary_state=None):
    """获取玩家显示名：绑定备注 > Steam昵称 > SteamID"""
    # 1) 从绑定表查
    bind_data = getattr(p, "_bind_data", {}) or {}
    for qq, info in bind_data.items():
        if info.get("sid") == str(sid):
            nick = info.get("nickname", "")
            if nick and nick != "*":
                return nick
            break
    if primary_state is not None:
        return primary_state.get("name") or primary_state.get("personaname") or str(sid)
    # 2) 从 last_states 查 Steam 用户名
    for gid_states in (getattr(p, "group_last_states", {}) or {}).values():
        state = gid_states.get(str(sid), {})
        if state.get("name"):
            return state["name"]
    # 3) 递归查（部分数据 group_id 可能不同）
    for gid_states in (getattr(p, "group_last_states", {}) or {}).values():
        for _sid, state in gid_states.items():
            if str(_sid) == str(sid) and state.get("name"):
                return state["name"]
    return str(sid)


def _flatten_commands(commands):
    """递归展开框架返回的命令树。"""
    flattened = []
    for command in commands or []:
        flattened.append(command)
        flattened.extend(_flatten_commands(command.get("sub_commands") or []))
    return flattened


def _command_descriptor_to_dict(descriptor):
    """将框架更新函数返回的 CommandDescriptor 转为可 JSON 序列化字典。"""
    return {
        "handler_full_name": descriptor.handler_full_name,
        "handler_name": descriptor.handler_name,
        "plugin": descriptor.plugin_name,
        "plugin_display_name": descriptor.plugin_display_name,
        "module_path": descriptor.module_path,
        "description": descriptor.description,
        "type": descriptor.command_type,
        "parent_signature": descriptor.parent_signature,
        "parent_group_handler": descriptor.parent_group_handler,
        "original_command": descriptor.original_command,
        "current_fragment": descriptor.current_fragment,
        "effective_command": descriptor.effective_command,
        "aliases": descriptor.aliases,
        "permission": descriptor.permission,
        "enabled": descriptor.enabled,
        "is_group": descriptor.is_group,
        "has_conflict": descriptor.has_conflict,
        "reserved": descriptor.reserved,
        "sub_commands": [
            _command_descriptor_to_dict(child)
            for child in descriptor.sub_commands
        ],
    }


class _PluginPageRequest:
    """Expose the subset of aiohttp's request API used by the legacy handlers."""

    @property
    def username(self):
        # Only the identity bound by Dashboard is trusted, never request parameters.
        try:
            return getattr(request, "username", None)
        except RuntimeError:  # No Plugin Pages request context.
            return None

    @property
    def query(self):
        return request.query

    @property
    def match_info(self):
        return request.path_params or {}

    async def json(self):
        payload = await request.json(default=None)
        if not isinstance(payload, dict):
            raise ValueError("request body must be a JSON object")
        return payload


def _settings_conflict():
    return error_response("配置已在别处更改，请先核对并重新读取，再提交修改", status_code=409)


def _logged_in(req):
    username = getattr(req, "username", None)
    return isinstance(username, str) and bool(username.strip())


def safe_api(handler, *, require_login=False):
    """Catch handler failures and return a consistent Plugin Pages error."""

    @wraps(handler)
    async def wrapper(*_args, **_kwargs):
        try:
            req = _PluginPageRequest()
            if require_login and not _logged_in(req):
                return error_response("请先登录 AstrBot 管理后台", status_code=401,
                                      headers={"Cache-Control": "no-store"})
            response = await handler(req)
            if require_login and hasattr(response, "headers"):
                response.headers["Cache-Control"] = "no-store"
            return response
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("[WebAdmin] API 异常 %s: %s", handler.__name__, type(exc).__name__)
            return error_response("操作失败，请查看插件日志", status_code=500)

    return wrapper


def _dashboard_api(failure_message):
    """在解析请求和访问敏感资源前验证 Dashboard 身份，不让异常进入通用回显。"""
    def decorate(handler):
        @wraps(handler)
        async def wrapper(self, req):
            headers = {"Cache-Control": "no-store"}
            try:
                if not _logged_in(req):
                    return error_response("请先登录 AstrBot 管理后台", status_code=401, headers=headers)
                return await handler(self, req, headers=headers)
            except Exception:
                logger.error(f"[WebAdmin] {failure_message}")
                return error_response(failure_message, status_code=500, headers=headers)

        return wrapper
    return decorate


class _GraphConflict(Exception):
    """A confirmation no longer identifies the same relationships."""


def _report_write_failure(handler):
    @wraps(handler)
    async def wrapper(*args, **kwargs):
        try:
            return await handler(*args, **kwargs)
        except _GraphConflict:
            return _monitor_error("群绑定、玩家关系或监控配置已变化，请撤销旧草稿并重新核对。")
        except MonitorWriteError as exc:
            return _monitor_error(str(exc), status_code=500)

    return wrapper


def _monitor_error(message, status_code=409):
    # Keep the AstrBot error envelope and the monitor page's "error" field.
    return json_response(
        {"status": "error", "message": message, "data": None, "ok": False, "error": message},
        status_code=status_code,
    )


def apply_key_edits(plugin, data):
    """Resolve one-based slots against the same key pool shown to the operator."""
    from ...plugin.shell_import import keys

    if "key_edits" not in data:
        return data
    edits = data["key_edits"]
    if ("steam_api_key" in data or not isinstance(edits, dict)
            or set(edits) != {"revision", "slots", "add"}):
        raise ValueError("请重新读取密钥列表")
    revision = edits["revision"]
    pool = list(getattr(plugin, "steam_api_keys", []))
    if (not revision or revision != getattr(plugin, "_status_key_revision", None)
            or pool != keys(plugin.config.get("steam_api_key"))):
        raise ValueError("密钥列表已变化，请重新读取后核对编号")
    slots, extra = edits["slots"], edits["add"]
    if not isinstance(slots, dict) or not isinstance(extra, str):
        raise ValueError("密钥修改格式错误")
    indices = {str(i + 1): i for i in range(len(pool))}
    for number, value in slots.items():
        if number not in indices or (value is not None and (
                not isinstance(value, str) or keys(value) != [value])):
            raise ValueError("请核对编号，每项仅可替换一个密钥")
        pool[indices[number]] = value
    updated = [k for k in pool if k] + keys(extra)
    if not updated or any(k.startswith("******") for k in updated):
        raise ValueError("请保留至少一个有效的 Steam Key")
    if len(set(updated)) != len(updated):
        raise ValueError("密钥重复，请核对修改")
    return {**{k: v for k, v in data.items() if k != "key_edits"}, "steam_api_key": updated}


def _normalise_settings_values(data, config):
    """Normalise a settings patch with main's typed parsers before schema validation.

    ``parse_setting`` is the single authority for the shared web fields (bool
    words, theme names, integer ranges, URLs, quiet hours, ...).  Fields that
    only PR74's schema knows are left untouched for ``validated_patch``.
    """
    normalised = {}
    for key, value in data.items():
        field = SETTINGS_SCHEMA.get(key)
        if not field or field.get("type") == "list":
            normalised[key] = value
            continue
        if key == "steam_api_key" and not isinstance(value, str):
            # 多 Key 池（key_edits 的结果）由 validated_patch 自己拆分校验。
            normalised[key] = value
            continue
        value = parse_setting(key, value, config.get(key))
        kind = field.get("type")
        if kind == "bool" and isinstance(value, str):
            value = parse_bool(value)
        elif kind == "int" and isinstance(value, str):
            text = value.strip()
            if not text or not text.lstrip("+-").isdigit():
                raise ValueError(f"{key} 应为整数")
            value = int(text)
        normalised[key] = value
    return normalised


class WebAdminAPI:
    """Backend API registered into AstrBot's authenticated Dashboard."""

    _revision_key = os.urandom(32)

    def __init__(self, plugin_instance, admin_service=None):
        self.plugin = plugin_instance
        self.admin = admin_service or MonitorAdminService(plugin_instance)
        self._response_cache = AsyncTTLCache()
        self._restore_confirmations = None
        self._maintenance_tickets = ConfirmationTickets()

    async def _cached_response(self, key, ttl, builder):
        payload = await self._response_cache.get_or_create(
            key, ttl, lambda: asyncio.to_thread(builder)
        )
        return json_response(payload)

    def _invalidate_statistics_cache(self):
        """Invalidate cached responses affected by group/player mutations."""
        self._response_cache.invalidate("dashboard", "groups", "group_names", "heatmap", "player_search_index")

    def register_routes(self, context):
        """Register all routes used by ``pages/steam-monitor``."""

        def r(method, path, handler):
            context.register_web_api(
                f"/{PLUGIN_NAME}{path}",
                safe_api(handler, require_login=path.startswith(("/settings", "/qq-official/", "/push/"))),
                [method],
                f"Steam Monitor Page: {handler.__name__}",
            )

        # Plugin-local endpoints. The Page bridge adds the plugin prefix.
        r("GET", "/dashboard/stats", self._api_dashboard_stats)
        r("GET", "/poll/diagnostics", self._api_poll_diagnostics)
        r("GET", "/poll/player", self._api_player_poll)
        r("POST", "/poll/player", self._api_player_refresh)
        r("POST", "/poll/refresh", self._api_poll_refresh)
        r("GET", "/dashboard/rank-image", self._api_dashboard_rank_image)
        r("GET", "/gantt/data", self._api_gantt_data)
        r("GET", "/heatmap/data", self._api_heatmap_data)
        r("GET", "/heatmap/player/<steamid>", self._api_heatmap_player)
        r("GET", "/heatmap/activity", self._api_heatmap_activity)
        r("GET", "/groups", self._api_groups_list)
        r("GET", "/groups/names", self._api_groups_names)
        r("POST", "/groups/preferences", self._api_group_options)
        r("GET", "/groups/health", self._api_groups_health)
        r("POST", "/groups/maintenance", self._api_maintenance)
        r("GET", "/groups/notifications", self._api_notification_preferences)
        r("POST", "/groups/notifications", self._api_save_notification_preferences)
        r("GET", "/groups/backups", self._api_groups_backups)
        r("POST", "/groups/backups", self._api_groups_create_backup)
        r("POST", "/groups/backups/preview", self._api_restore_preview)
        r("POST", "/groups/backups/cancel", self._api_restore_cancel)
        r("POST", "/groups/backups/confirm", self._api_restore_confirm)
        r("POST", "/groups/add", self._api_groups_add)
        r("POST", "/groups/delete", self._api_groups_delete)
        r("POST", "/groups/delete-batch", self._api_groups_delete_batch)
        r("POST", "/groups/change-batch", self._api_groups_change_batch)
        r("POST", "/groups/edit-routes", self._api_groups_edit_routes)
        r("POST", "/groups/promote", self._api_groups_promote)
        r("POST", "/groups/add-group", self._api_groups_add_group)
        r("POST", "/groups/delete-group", self._api_groups_delete_group)
        r("POST", "/groups/import-batch", self._api_groups_import_batch)
        r("GET", "/groups/<group_id>/players", self._api_group_players)
        r("GET", "/bindings", self._api_bindings_list)
        r("POST", "/bindings/add", self._api_bindings_add)
        r("POST", "/bindings/delete", self._api_bindings_delete)
        r("POST", "/bindings/update", self._api_bindings_update)
        r("GET", "/push/settings", self._api_push_settings)
        r("POST", "/push/update", self._api_push_update)
        r("POST", "/push/groups/add", self._api_push_group_add)
        r("POST", "/push/groups/remove", self._api_push_group_remove)
        r("POST", "/push/rank-scope", self._api_push_rank_scope)
        r("GET", "/settings", self._api_settings_get)
        r("GET", "/settings/revision", self._api_settings_revision)
        r("GET", "/settings/mapping", self._api_settings_mapping)
        r("POST", "/settings/update", self._api_settings_update)
        r("POST", "/superpower/legacy/download", self._api_superpower_legacy_download)
        r("GET", "/qq-official/settings", self._api_qq_official_settings_get)
        r("POST", "/qq-official/settings", self._api_qq_official_settings_update)
        r("POST", "/qq-official/settings/reset", self._api_qq_official_settings_reset)
        r("GET", "/permissions", self._api_permissions_list)
        r("POST", "/permissions/update", self._api_permissions_update)
        r("GET", "/players/search", self._api_players_search)
        r("GET", "/players/avatar/<steamid>", self._api_player_avatar)
        r("GET", "/players/info/<steamid>", self._api_player_info)
        r("GET", "/games/cover/<gameid>", self._api_game_cover)
        r("GET", "/test/steam", self._api_test_steam)
        r("GET", "/test/steam/keys", self._api_status_keys)
        r("POST", "/test/steam/keys", self._api_probe_status_key)
        r("GET", "/test/cover", self._api_test_cover)
        r("GET", "/test/steamid/<steamid>", self._api_test_steamid)

    def _is_plugin_command(self, command):
        if command.get("plugin") == "steam_status_monitor_V3":
            return True
        module_path = command.get("module_path") or ""
        plugin_module = self.plugin.__class__.__module__
        return module_path == plugin_module or module_path.startswith(f"{plugin_module}.")

    async def _plugin_commands(self):
        commands = _flatten_commands(await list_commands())
        return [command for command in commands if self._is_plugin_command(command)]

    # ────── Command Permissions ──────

    async def _api_permissions_list(self, request):
        commands = await self._plugin_commands()
        return json_response({"commands": commands})

    async def _api_permissions_update(self, request):
        data = await request.json()
        handler_full_name = str(data.get("handler_full_name") or "").strip()
        permission = str(data.get("permission") or "").strip().lower()
        if permission not in {"admin", "member"}:
            return json_response(
                {"error": "permission 只允许 admin 或 member"},
                status_code=400,
            )

        commands = await self._plugin_commands()
        if not any(
            command.get("handler_full_name") == handler_full_name
            for command in commands
        ):
            return json_response(
                {"error": "指定指令不属于本插件"},
                status_code=404,
            )

        descriptor = await update_command_permission(handler_full_name, permission)
        return json_response({
            "ok": True,
            "command": _command_descriptor_to_dict(descriptor),
        })

    # ────── Dashboard Stats ──────

    async def _api_dashboard_stats(self, request):
        p = self.plugin
        ranking = getattr(p, "ranking_service", None)
        today = ranking.day_key(0) if ranking is not None else build_report_window(datetime.now(), 1, 0)[0].date().isoformat()
        last_update = datetime.now().strftime("%Y-%m-%d %H:%M")
        return await self._cached_response(
            ("dashboard", today),
            10,
            lambda: build_dashboard_stats(p, today, last_update),
        )

    # ────── Dashboard Rank Image ──────

    async def _api_dashboard_rank_image(self, request):
        """生成排行榜图片（参考 rank_render 渲染方式，使用本地缓存的封面/头像）"""
        p = self.plugin
        if not render_rank_image:
            return json_response(
                {"error": "rank_render not available"},
                status_code=500,
            )

        from datetime import datetime, timedelta
        try:
            days = int(request.query.get("days", "7"))
        except (ValueError, TypeError):
            days = 7
        try:
            offset = int(request.query.get("offset", "0"))
        except (ValueError, TypeError):
            offset = 0

        range_start, range_end = build_report_window(datetime.now(), days, offset)

        start_key = range_start.strftime("%Y-%m-%d")
        end_key = range_end.strftime("%Y-%m-%d")
        period_label = f"最近{days}天" if days > 1 else ("今天" if offset == 0 else "昨天")

        totals = report_totals(report_entries(p, start_key, end_key))
        player_agg = {
            sid: {"sid": sid, "name": _get_player_display_name(p, sid),
                  "total_minutes": row["minutes"], "games": list(row["games"].values())}
            for sid, row in totals.items()
        }
        rank_data = sorted(
            (item for item in player_agg.values() if item["total_minutes"] > 0),
            key=lambda x: -x["total_minutes"],
        )[:25]
        if not rank_data:
            return json_response({"error": "no data"}, status_code=404)

        # 补充头像 URL 和 top_game_id（与 rank 指令完全一致的渲染方式）
        avatar_map = {}
        for gid_states in (getattr(p, "group_last_states", {}) or {}).values():
            for sid, state in gid_states.items():
                if state.get("avatarfull") or state.get("avatar"):
                    avatar_map[sid] = state.get("avatarfull") or state.get("avatar")

        for pl in rank_data:
            pl["games"].sort(key=lambda game: -game.get("minutes", 0))
            top = pl["games"][0] if pl["games"] else None
            pl["top_game_id"] = top["gameid"] if top else ""
            pl["avatar_url"] = avatar_map.get(pl["sid"])

        # Cover fetcher — 复用插件实例的 get_game_cover_url（水平封面 from Steam Store）
        async def cover_fetcher(gameid):
            if hasattr(p, "get_game_cover_url"):
                try:
                    return await p.get_game_cover_url(gameid)
                except Exception:
                    pass
            return None

        font_path = None
        try:
            from ...shared.fonts import resolve_font_path
            font_path = resolve_font_path("NotoSansHans-Regular.otf")
        except Exception:
            pass

        try:
            rank_style = (
                resolve_plugin_style(getattr(p, "config", None))
                if callable(resolve_plugin_style)
                else "classic"
            )
            img_bytes = await render_rank_image(
                getattr(p, "data_dir", ""),
                rank_data, period_label,
                font_path=font_path,
                proxy=getattr(p, "proxy", None),
                cover_fetcher=cover_fetcher,
                style=rank_style,
                version=getattr(p, "_plugin_version", None),
            )
            encoded = base64.b64encode(img_bytes).decode("ascii")
            return json_response({"data_url": f"data:image/png;base64,{encoded}"})
        except Exception as exc:
            logger.error("[WebAdmin] rank_image 渲染失败: %s", type(exc).__name__)
            return error_response("排行榜图片渲染失败", status_code=500)

    # ────── Gantt ──────

    async def _api_gantt_data(self, request):
        p = self.plugin
        from datetime import datetime, timedelta

        try:
            days = int(request.query.get("days", "1"))
        except (ValueError, TypeError):
            days = 1
        try:
            offset = int(request.query.get("offset", "0"))
        except (ValueError, TypeError):
            offset = 0

        # 日期范围：以凌晨4:00为边界，从今天往回推 N 天
        range_start, range_end = build_report_window(datetime.now(), days, offset)

        start_key = range_start.strftime("%Y-%m-%d")
        end_key = range_end.strftime("%Y-%m-%d")

        player_map = {}
        offsets = {}
        for day, sid, gid, name, minutes, session in report_entries(p, start_key, end_key):
            interval = _session_interval(session)
            estimated = interval is None
            if interval:
                start, end = interval
            else:
                # Daily totals contain no exact clock time. Never present this as a real session.
                key = (day, sid)
                if key not in offsets:
                    offsets[key] = (datetime.fromisoformat(day) + timedelta(hours=4)).timestamp()
                start = offsets[key]
                end = offsets[key] = start + minutes * 60
            if sid not in player_map:
                player_map[sid] = {"sid": sid, "name": _get_player_display_name(p, sid), "sessions": []}
            player_map[sid]["sessions"].append({
                "gameid": gid, "game_name": name, "start": start, "end": end,
                "duration_min": minutes, "estimated": estimated,
            })
        players = sorted(player_map.values(), key=lambda row: (-sum(
            item["duration_min"] for item in row["sessions"]), row["sid"]))

        memberships = player_groups(MonitorGroups(p))
        for player in players:
            player["group_ids"] = memberships.get(player["sid"], [])

        # Aggregate by SteamID rather than the non-unique display name.
        game_details = {}
        for pl in players:
            for item in pl["sessions"]:
                gid = item["gameid"]
                if not gid:
                    continue
                info = game_details.setdefault(gid, {"name": item["game_name"], "players": {}})
                row = info["players"].setdefault(pl["sid"], {"name": pl["name"], "minutes": 0})
                row["minutes"] += item["duration_min"]

        # 取每款游戏 Top5
        for gid, info in game_details.items():
            info["players"] = sorted(info["players"].values(), key=lambda x: -x["minutes"])[:5]
            for player in info["players"]:
                player["minutes"] = round_minutes(player["minutes"])

        # 从游戏封面提取主色调（饼图着色用）
        game_colors = {}
        try:
            from PIL import Image
            data_dir = getattr(p, "data_dir", "")
            covers_dir = os.path.join(data_dir, "covers")
            for gid in game_details:
                cover_path = os.path.join(covers_dir, f"{gid}.jpg")
                if os.path.exists(cover_path):
                    with Image.open(cover_path) as img:
                        # 缩放到 1x1 取平均色
                        avg = img.resize((1, 1)).getpixel((0, 0))
                        game_colors[gid] = "#{:02x}{:02x}{:02x}".format(avg[0], avg[1], avg[2])
        except Exception:
            pass

        return json_response({
            "players": players,
            "time_range": {
                "start": range_start.strftime("%Y-%m-%d %H:%M"),
                "end": range_end.strftime("%Y-%m-%d %H:%M"),
            },
            "game_details": game_details,
            "game_colors": game_colors,
        })

    # ────── Heatmap ──────

    async def _api_heatmap_data(self, request):
        try:
            period = int(request.query.get("period", "30"))
        except (ValueError, TypeError):
            period = 30
        period = max(1, min(period, 366))
        group_id = str(request.query.get("group_id", "")).strip()
        if group_id and group_id not in MonitorGroups(self.plugin).members:
            return error_response("群组不存在", status_code=404)
        now = datetime.now()
        return await self._cached_response(
            ("heatmap", period, group_id or "all", now.strftime("%Y-%m-%d-%H")),
            30,
            lambda: build_heatmap_data(
                self.plugin, period, now, group_id or None
            ),
        )

    async def _api_heatmap_activity(self, request):
        """用户平均活跃热度：按 10 分钟时段统计平均同时游戏人数与峰值。"""
        try:
            period = int(request.query.get("period", "30"))
        except (ValueError, TypeError):
            period = 30
        period = max(1, min(period, 366))
        effective_days = min(period, MAX_PROFILE_DAYS)
        group_id = str(request.query.get("group_id", "")).strip()
        if group_id and group_id not in MonitorGroups(self.plugin).members:
            return error_response("群组不存在", status_code=404)
        now = datetime.now()
        return await self._cached_response(
            (
                "heatmap",
                "activity",
                effective_days,
                group_id or "all",
                now.strftime("%Y-%m-%d-%H"),
            ),
            60,
            lambda: build_active_profile(
                self.plugin, period, now, group_id or None
            ),
        )

    async def _api_heatmap_player(self, request):
        p = self.plugin
        from datetime import datetime, timedelta

        steamid = request.match_info.get("steamid", "")
        try:
            period = int(request.query.get("period", "30"))
        except (ValueError, TypeError):
            period = 30

        period = max(1, min(period, 366))
        start, end = build_report_window(datetime.now(), period, 0)
        entries = list(report_entries(p, start.date().isoformat(), end.date().isoformat(), {steamid}))
        totals = report_totals(entries).get(steamid, {"minutes": 0, "games": {}})
        total_minutes = totals["minutes"]
        game_totals = totals["games"]
        heatmap_daily = {(start + timedelta(days=i)).date().isoformat(): 0 for i in range(period)}
        heatmap_hourly = {}
        days_played = set()
        for day, _, _, _, minutes, session in entries:
            heatmap_daily[day] += minutes
            days_played.add(day)
            interval = _session_interval(session)
            if interval:
                hour = str(datetime.fromtimestamp(interval[0]).hour)
                hours = heatmap_hourly.setdefault(day, {})
                hours[hour] = hours.get(hour, 0) + minutes

        name = _get_player_display_name(p, steamid)
        avg_daily = round(total_minutes / max(period, 1), 1)
        top_games = sorted(
            [{"gameid": v["gameid"], "name": v["name"], "minutes": v["minutes"]} for v in game_totals.values()],
            key=lambda x: -x["minutes"],
        )[:10]
        top_games = [
            {
                "gameid": item["gameid"],
                "name": item["name"],
                "minutes": round_minutes(item["minutes"]),
            }
            for item in top_games
        ]
        heatmap_daily = {
            day_key: round_minutes(value) for day_key, value in heatmap_daily.items()
        }
        heatmap_hourly = {
            day_key: {
                hour_key: round_minutes(value)
                for hour_key, value in hours.items()
            }
            for day_key, hours in heatmap_hourly.items()
        }
        total_minutes = round_minutes(total_minutes)

        return json_response({
            "sid": steamid,
            "name": name,
            "heatmap_daily": heatmap_daily,
            "heatmap_hourly": heatmap_hourly,
            "total_minutes": total_minutes,
            "top_games": top_games,
            "avg_daily_minutes": avg_daily,
            "days_played": len(days_played),
        })

    # ────── Groups ──────

    async def _graph_request(self, request):
        from .maintenance import graph_revision
        data = await request.json()
        if not isinstance(data, dict):
            raise ValueError
        # Older integrations are pinned at request time, before any remote lookups.
        revision = data["graph_revision"] if "graph_revision" in data else graph_revision(self.plugin)
        return data, revision

    def _check_graph(self, revision):
        from .maintenance import graph_revision
        if revision != graph_revision(self.plugin):
            self._invalidate_statistics_cache()
            raise _GraphConflict

    async def _api_groups_list(self, request):
        compact = getattr(request, "query", {}).get("compact") == "1"
        async def snapshot():
            if not compact:
                return await asyncio.to_thread(build_groups, self.plugin)
            from .maintenance import graph_revision
            revision = graph_revision(self.plugin)
            result = await asyncio.to_thread(build_groups, self.plugin, compact=True)
            if graph_revision(self.plugin) != revision:
                raise ValueError("读取期间监控关系已变化，请刷新")
            return {**result, "graph_revision": revision}

        groups = await self._response_cache.get_or_create(("groups", compact), 10, snapshot)
        return json_response(groups if compact else {"groups": groups})

    async def _api_groups_names(self, request):
        from .group_names import group_directory

        refresh = request.query.get("refresh") == "1"
        if refresh:
            self._response_cache.invalidate("group_names")
        sessions = getattr(self.plugin, "notify_sessions", {}) or {}
        routes = tuple((gid, sessions.get(gid)) for gid in MonitorGroups(self.plugin).members)
        directory = await self._response_cache.get_or_create(
            ("group_names", routes), 60, lambda: group_directory(self.plugin, refresh)
        )
        # Overlay local labels after the cached platform lookup, never change identity.
        p = self.plugin
        members = MonitorGroups(p).members
        aliases = {g: v for g, v in getattr(p, "group_aliases", {}).items() if g in members}
        switches = getattr(p, "group_monitor_enabled", {})
        return json_response({
            **directory,
            "group_names": {**directory.get("group_names", {}), **aliases},
            "group_aliases": aliases,
            "group_enabled": {g: switches.get(g, True) for g in members},
            "joined_groups": [
                {**item, "name": aliases[item["id"]]} if item.get("id") in aliases
                and not item.get("conflict") else item for item in directory.get("joined_groups", [])
            ],
        }, headers={"Cache-Control": "no-store"})

    @_dashboard_api("群设置未确认，请刷新后核对，不要重复提交。")
    async def _api_group_options(self, request, *, headers):
        from ...infrastructure.persistence.plugin_data import set_group_alias
        p = self.plugin
        try:
            data, revision = await self._graph_request(request)
            gid = data.get("group_id")
            if not isinstance(gid, str) or not is_valid_group_id(gid) or gid not in MonitorGroups(p).members:
                raise ValueError
            if "graph_revision" not in data:
                raise _GraphConflict
            self._check_graph(revision)
            if set(data) == {"group_id", "graph_revision", "alias", "previous"}:
                if getattr(p, "group_aliases", {}).get(gid, "") != data["previous"]:
                    raise _GraphConflict
                set_group_alias(p, gid, data["alias"])
            elif set(data) == {"group_id", "graph_revision", "enabled"} and type(data["enabled"]) is bool:
                if p.group_monitor_enabled.get(gid, True) == data["enabled"]:
                    raise _GraphConflict
                if data["enabled"]:
                    result = await p.monitor_control.start(gid, p.notify_sessions.get(gid))
                else:
                    gate = getattr(p, "_poll_gate", None)
                    if (gate and gate.locked()) or getattr(p, "_poll_stopping", False):
                        return error_response("正在轮询或停机，请稍后再试", status_code=409, headers=headers)
                    result = p.monitor_control.stop(gid)
                if not result.ok:
                    return error_response(result.message, status_code=409, headers=headers)
            else:
                raise ValueError
        except _GraphConflict:
            return error_response("群设置已变化，请重新读取", status_code=409, headers=headers)
        except (ValueError, TypeError):
            return error_response("请选择有效群聊，备注限 48 个可见字符", status_code=400, headers=headers)
        except MonitorWriteError:
            return error_response("保存失败，请检查数据文件和权限", status_code=500, headers=headers)
        finally:
            self._invalidate_statistics_cache()
        return json_response({"ok": True}, headers=headers)

    @_dashboard_api("操作异常，请回读核对状态，勿重复提交。")
    async def _api_maintenance(self, request, *, headers):
        from .maintenance import maintenance
        try:
            result = await maintenance(self, request.username, await request.json())
        except (ValueError, KeyError, AttributeError, TypeError):
            return error_response("数据无效、快照不兼容或预览已过期，请刷新并重新预览。", status_code=409, headers=headers)
        except (OSError, ConfigSaveError):
            return error_response("保存失败，请检查目录权限和磁盘空间后回读核对。", status_code=500, headers=headers)
        return json_response(result, headers=headers)

    @_dashboard_api("监控健康检查失败，请稍后重试")
    async def _api_groups_health(self, request, *, headers):
        # Refresh membership per check; the names cache is not proof of membership.
        membership = await promotion_membership(self.plugin)
        try:
            check_storage(self.plugin, getattr(self.plugin, "_storage_versions", {}))
        except MonitorWriteError as exc:
            # check_storage marks the affected file; return a redacted issue in the report.
            logger.warning("%s", exc)
        report = build_monitor_health(self.plugin, membership)
        members = MonitorGroups(self.plugin).members
        report["issues"].extend(runtime_issues(self.plugin, members))
        from .maintenance import backup_status
        status = await backup_status(self.plugin)
        if status["state"] == "damaged":
            report["issues"].append({"code": "backup_damaged"})
        if status.get("isolated"):
            report["issues"].append({"code": "backup_isolated"})
        suggest = getattr(request, "query", {}).get("suggest") == "1"
        suggestions = []
        for issue in report["issues"] if suggest else ():
            if issue["code"] != "disabled":
                continue
            gid = issue["group_id"]
            for sid in self.plugin.group_steam_ids.get(gid, ()):
                try:
                    candidate = self.admin.plan_successors(
                        {}, {sid: [gid]}, {}, self.plugin.notify_sessions, membership=membership
                    ).get(sid)
                except ValueError:
                    continue
                if candidate:
                    suggestions.append({"code": "successor", "group_id": gid,
                                        "steamid": sid, "target": candidate})
        if suggestions:
            report["suggestions"] = suggestions
        for gid in getattr(self.plugin, "rank_push_groups", ()):
            if not members.get(gid):
                report["issues"].append({"code": "stale_subscription", "group_id": gid})
        now = datetime.now().timestamp()
        for gid in getattr(self.plugin, "running_groups", ()):
            for sid in self.plugin.group_steam_ids.get(gid, ()):
                due = self.plugin.next_poll_time.get(gid, {}).get(sid)
                stat = getattr(self.plugin, "_player_poll", {}).get(sid, {})
                if (due and due < now - 900) or stat.get("failures", 0) >= 3:
                    report["issues"].append({"code": "stale_poll", "group_id": gid, "steamid": sid})
        if hasattr(self.plugin, "steam_api_keys"):
            from ...infrastructure.clients.status_keys import available_index, unavailable_reason
            if available_index(self.plugin) is None and unavailable_reason(self.plugin) != "key_busy":
                report["issues"].append({"code": "keys_unavailable"})
        return json_response(report, headers=headers)

    def _notification_view(self, gid):
        """只投影当前接收群；不复用群列表缓存，也不返回账号会话或完整配置。"""
        plugin = self.plugin
        members = MonitorGroups(plugin).members
        subscribed = any(
            target == gid for target, _ in build_rank_push_scopes(getattr(plugin, "rank_push_groups", []))
        )
        if gid not in members and not subscribed:
            return None
        players = {sid for sid in members.get(gid, {}) if len(sid) == 17 and sid.isascii() and sid.isdigit()}
        settings = normalize_notification_overrides(
            {gid: plugin.notification_overrides.get(gid, {})}, strict=False,
        ).get(gid, {})
        visible = {sid: prefs for sid, prefs in settings.pop("players", {}).items() if sid in players}
        if visible:
            settings["players"] = visible
        view = {
            "group_id": gid, "players": sorted(players), "rank_subscribed": subscribed,
            "readonly": getattr(plugin, "_notification_overrides_readonly", True),
            "defaults": notification_defaults(
                plugin.config, gid, getattr(plugin, "group_achievement_enabled", None)
            ),
            "settings": settings,
        }
        # 版本仅用于识别过期草稿，覆盖群、可编辑玩家、偏好和继承基线。
        view["revision"] = hashlib.sha256(json.dumps(
            [view, getattr(plugin, "notify_sessions", {}).get(gid)], sort_keys=True
        ).encode()).hexdigest()
        return view

    @_dashboard_api("读取通知偏好失败，请刷新后重试。")
    async def _api_notification_preferences(self, request, *, headers):
        gid = request.query.get("group_id")
        if not is_notification_group(gid):
            return error_response("请指定有效的接收群。", status_code=400, headers=headers)
        view = self._notification_view(gid)
        if view is None:
            return error_response("接收群不存在，请刷新后重新选择。", status_code=404, headers=headers)
        return json_response(view, headers=headers)

    @_dashboard_api("保存通知偏好结果待核实，请刷新回读，勿重复提交。")
    async def _api_save_notification_preferences(self, request, *, headers):
        try:
            data = await request.json()
        except ValueError:
            data = None
        if (not isinstance(data, dict) or data.keys() != {"group_id", "revision", "settings"}
                or not is_notification_group(data["group_id"]) or not isinstance(data["settings"], dict)
                or not isinstance(data["revision"], str) or not data["revision"].strip()):
            return error_response("通知偏好请求参数无效，请重新读取。", status_code=400, headers=headers)

        # 从检查最新快照到同步事务提交之间不让出事件循环。
        gid = data["group_id"]
        view = self._notification_view(gid)
        if view is None or view["revision"] != data["revision"]:
            return error_response("接收范围或通知偏好已变化，请刷新后核对。", status_code=409, headers=headers)
        if view["readonly"]:
            return error_response("通知配置只读，请检查文件格式及权限后重载。", status_code=409, headers=headers)

        settings = dict(data["settings"])
        players = settings.get("players", {})
        active = set(view["players"])
        if not isinstance(players, dict) or not players.keys() <= active:
            return error_response("玩家不在该群接收范围内。", status_code=400, headers=headers)
        # 未投递到该群的历史偏好不显示，也不随当前草稿的清空而删除。
        previous = self.plugin.notification_overrides.get(gid, {}).get("players", {})
        retained = {sid: prefs for sid, prefs in previous.items() if sid not in active}
        if retained:
            settings["players"] = {**retained, **players}
        try:
            result = self.admin.set_notification_overrides(gid, settings)
        except ValueError:
            return error_response("请检查静默整点、播报类型及布尔开关，榜单仅支持群级设置。",
                                  status_code=400, headers=headers)
        except MonitorWriteError:
            return error_response("通知偏好保存失败，请检查数据目录权限、磁盘空间及未恢复批次后重载核对。",
                                  status_code=500, headers=headers)
        return json_response({"ok": True, "changed": result.changed, **self._notification_view(gid)},
                             headers=headers)

    @_dashboard_api("读取监控备份列表失败，请检查备份目录、链接和读取权限。")
    async def _api_groups_backups(self, request, *, headers):
        store = MonitorBackupStore(self.plugin.data_dir)
        items = store.list_backups(max_group_size=self.plugin.max_group_size,
                                   details=getattr(request, "query", {}).get("details") == "1")
        return json_response({"backups": items}, headers=headers)

    @_dashboard_api("创建监控备份异常，请先刷新列表核对结果，再检查目录权限和磁盘空间。")
    async def _api_groups_create_backup(self, request, *, headers):
        try:
            data = await request.json()
        except ValueError:
            data = None
        if data != {}:
            return error_response("创建备份仅接受空 JSON 对象，数据由服务端读取。", status_code=400, headers=headers)

        plugin = self.plugin
        store = MonitorBackupStore(plugin.data_dir)
        # 只备份已提交且与磁盘一致的关系。核对到发布保持同步，不接收客户端快照。
        try:
            current = project_monitor_payload(plugin)
        except MonitorBackupError:
            return error_response("监控关系无效或尚未提交，请先完成编辑并检查监控健康状态。",
                                  status_code=409, headers=headers)
        try:
            store.verify_baseline(plugin, current)
        except MonitorBackupError:
            return error_response("监控数据校验失败，可能存在未恢复批次或磁盘数据不一致，请检查数据目录并重载插件。",
                                  status_code=409, headers=headers)
        item = store.create(current, max_group_size=plugin.max_group_size)
        return json_response({"ok": True, "backup": item}, headers=headers)

    @_dashboard_api("恢复预览异常，请检查备份和群目录后重新预览。")
    async def _api_restore_preview(self, request, *, headers):
        return await self._restore_action(request, "preview", headers)

    @_dashboard_api("取消恢复预览异常，请刷新页面并重新预览。")
    async def _api_restore_cancel(self, request, *, headers):
        return await self._restore_action(request, "cancel", headers)

    @_dashboard_api("恢复结果待核实，请先刷新监控关系并检查备份和存储状态，勿重复提交。")
    async def _api_restore_confirm(self, request, *, headers):
        return await self._restore_action(request, "confirm", headers)

    async def _restore_action(self, request, action, headers):
        # 操作由注册路由指定。禁止客户端提交身份、目录、快照或预览结果。
        fields = {
            "preview": {"backup_id"},
            "cancel": {"backup_id", "token"},
            "confirm": {"backup_id", "token", "confirmed"},
        }[action]
        username = request.username
        try:
            data = await request.json()
        except ValueError:
            data = None
        if (not isinstance(data, dict) or data.keys() != fields
                or any(not isinstance(data[k], str) or not data[k].strip() for k in fields - {"confirmed"})):
            return error_response("恢复请求参数无效，请重新预览。", status_code=400, headers=headers)
        if action == "confirm" and data["confirmed"] is not True:
            return error_response("请明确确认恢复操作。", status_code=400, headers=headers)

        if self._restore_confirmations is None:
            self._restore_confirmations = RestoreConfirmations(self.plugin, MonitorBackupStore(self.plugin.data_dir))
        service = self._restore_confirmations
        try:
            if action == "cancel":
                service.cancel(username=username, **data)
                return json_response({"ok": True}, headers=headers)

            # 两次独立查验归属；最后一次查验至提交之间不得让出事件循环。
            membership = await promotion_membership(self.plugin)
            if action == "preview":
                result = service.preview(username=username, membership=membership, **data)
            else:
                try:
                    result = service.commit(username=username, membership=membership, **data)
                finally:
                    # 写后回读或清理失败时关系也可能已落盘，刷新时必须读取新状态。
                    self._invalidate_statistics_cache()
        except MonitorBackupError:
            return error_response(
                "恢复预览无效、已过期或数据冲突，请核对备份、监控关系和群归属后重新预览。",
                status_code=409, headers=headers,
            )
        return json_response({"ok": True, **result}, headers=headers)

    @_report_write_failure
    async def _api_groups_add(self, request):
        p = self.plugin
        try:
            data = await request.json()
        except Exception:
            return json_response({"error": "invalid JSON"}, status_code=400)
        gid = str(data.get("group_id", "")).strip()
        sid = str(data.get("steamid", ""))
        if not is_valid_group_id(gid):
            return json_response({"error": "invalid group_id"}, status_code=400)
        if not sid:
            return json_response({"error": "steamid required"}, status_code=400)
        try:
            resolved = await p.resolve_steam_input(sid)
        except Exception:
            resolved = None
        if not resolved or not resolved.isdigit() or len(resolved) != 17:
            return json_response(
                {"error": "无效SteamID，支持格式：17位SteamID64 / 个人资料链接 / 8位好友码"},
                status_code=400,
            )
        sid = resolved
        with monitor_batch(p):
            result = self.admin.add_player(gid, sid)
            if not result.changed:
                if result.message in {"already exists", "already push group"}:
                    return json_response({"ok": True, "message": result.message})
                return json_response({"error": result.message}, status_code=400)
            qq = str(data.get("qq", "")).strip()
            if qq:
                nick = str(data.get("nickname", "")).strip()
                self.admin.set_binding(qq, sid, nick or "*")
        self._invalidate_statistics_cache()
        return json_response({"ok": True, "message": result.message})

    @_report_write_failure
    async def _api_groups_edit_routes(self, request):
        from .group_names import group_directory

        try:
            data, revision = await self._graph_request(request)
        except Exception:
            return error_response("无效请求", status_code=400)
        owners = data.get("owners") if isinstance(data, dict) else None
        edits = data.get("edits") if isinstance(data, dict) else None
        if not isinstance(owners, dict) or not owners or not all(
            isinstance(sid, str) and sid.isdigit() and len(sid) == 17
            and isinstance(owner, str) and is_valid_group_id(owner)
            for sid, owner in owners.items()
        ):
            return error_response("请重新勾选已监控玩家", status_code=400)
        if not isinstance(edits, dict) or not edits:
            return error_response("请选择要修改的分发群", status_code=400)
        for gid, edit in edits.items():
            if not (isinstance(gid, str) and is_valid_group_id(gid) and isinstance(edit, dict)
                    and isinstance(edit.get("enabled"), bool)
                    and (not edit["enabled"] or isinstance(edit.get("platform"), str))):
                return error_response("分发群或玩家选择无效", status_code=400)
            if "add_only" in edit:
                ids = edit["add_only"]
                if not edit["enabled"] or not ids or "previous" in edit:
                    return error_response("补齐请求只能指定要新增的玩家", status_code=400)
            else:
                ids = edit.get("previous")
            if not isinstance(ids, list) or not all(isinstance(sid, str) and sid in owners for sid in ids):
                return error_response("分发玩家选择无效", status_code=400)
        sessions = {}
        if any(edit["enabled"] for edit in edits.values()):
            directory = await group_directory(self.plugin, refresh=True, include_names=False)
            for group in directory["joined_groups"]:
                gid = group["id"]
                if not group["conflict"] and edits.get(gid, {}).get("platform") == group["platform"]:
                    sessions[gid] = group["session"]
        self._check_graph(revision)
        try:
            added, removed = self.admin.edit_push_routes(owners, edits, sessions)
        except ValueError as exc:
            return error_response(f"{exc}。本批未修改。", status_code=409)
        if added or removed:
            self._invalidate_statistics_cache()
        return json_response({"ok": True, "added": added, "removed": removed})

    @_report_write_failure
    async def _api_groups_promote(self, request):
        try:
            data, revision = await self._graph_request(request)
        except Exception:
            return error_response("无效请求", status_code=400)
        target = data.get("target") if isinstance(data, dict) else None
        expected = data.get("owners") if isinstance(data, dict) else None
        if not isinstance(target, str) or not is_valid_group_id(target):
            return error_response("请选择目标群", status_code=400)
        if not isinstance(expected, dict) or not expected or not all(
            isinstance(sid, str) and sid.isdigit() and len(sid) == 17
            and isinstance(owner, str) and is_valid_group_id(owner)
            for sid, owner in expected.items()
        ):
            return error_response("请重新勾选监控玩家", status_code=400)
        keep_old = data.get("keep_old", True)
        if not isinstance(keep_old, bool):
            return error_response("保留原主群选项必须为布尔值", status_code=400)
        session = None
        membership = {}
        if "platform" in data:
            from .group_names import group_directory

            platform = data["platform"]
            if not isinstance(platform, str) or not platform.strip():
                return error_response("请选择机器人平台", status_code=400)
            directory = await group_directory(
                self.plugin, refresh=True, platform_id=platform, membership=membership
            )
            match = next((g for g in directory["joined_groups"]
                          if g["id"] == target and g["platform"] == platform), None)
            if match and not match["conflict"]:
                session = match["session"]
            else:
                # Without a directory, only an existing route on this account
                # may be promoted. Never manufacture a session for a new group.
                bound = self.plugin.notify_sessions.get(target) or ""
                if match or platform in membership or bound.partition(":")[0] != platform:
                    return _monitor_error("目标群不可用或会话冲突，请刷新机器人群列表。本批未切换。")
        else:
            membership = await promotion_membership(self.plugin)
        self._check_graph(revision)
        added = sum(old != target and target not in self.plugin.push_groups.get(sid, ())
                    for sid, old in expected.items())
        try:
            changed = self.admin.promote_players(
                target, expected, target_session=session, keep_old=keep_old, membership=membership
            )
        except ValueError as exc:
            return _monitor_error(f"{exc}。本批未切换。")
        if changed:
            self._invalidate_statistics_cache()
        return json_response({"ok": True, "target": target, "changed": changed, "added": added, "keep_old": keep_old,
                              "skipped": len(expected) - len(changed)})

    async def _api_groups_change_batch(self, request):
        # Use a distinct endpoint: a legacy delete-only handler must never
        # silently discard the additions that will take over a primary.
        return await self._api_groups_delete_batch(request, mixed=True)

    @_report_write_failure
    async def _api_groups_delete_batch(self, request, *, mixed=False):
        try:
            data, revision = await self._graph_request(request)
        except Exception:
            return error_response("无效请求", status_code=400)
        if not isinstance(data, dict):
            return error_response("无效请求", status_code=400)
        targets, inputs = data.get("group_ids"), data.get("steamids")
        preferred = data.get("preferred", {})
        if not isinstance(preferred, dict) or (preferred and "per_player" not in data):
            return error_response("新主监控群参数无效", status_code=400)
        if not (inputs and (targets or preferred) and all(
                isinstance(items, list) and all(isinstance(x, str) and x.strip() for x in items)
                for items in (targets, inputs))):
            return error_response("请明确指定目标群和监控 ID", status_code=400)
        players = set()
        for raw in dict.fromkeys(x.strip() for x in inputs):
            try:
                sid = await self.plugin.resolve_steam_input(raw)
            except Exception:
                sid = None
            if not sid or not sid.isdigit() or len(sid) != 17:
                return error_response(f"无法解析玩家 {raw}，本批未删除", status_code=400)
            players.add(sid)

        if not all(sid in players and isinstance(gid, str) and is_valid_group_id(gid)
                   for sid, gid in preferred.items()):
            return error_response("玩家或指定主监控群无效", status_code=400)

        additions = {}
        new_sessions = {}
        membership = {}
        adding = {sid: set() for sid in players}
        if mixed:
            from .group_names import group_directory

            raw_add = data.get("additions")
            if not isinstance(raw_add, dict) or not raw_add or "per_player" not in data:
                return error_response("请明确指定新增和移除关系", status_code=400)
            for gid, item in raw_add.items():
                if not (isinstance(gid, str) and is_valid_group_id(gid)
                        and isinstance(item, dict) and isinstance(item.get("platform"), str)
                        and isinstance(item.get("players"), list) and item["players"]
                        and all(isinstance(s, str) and s in players for s in item["players"])):
                    return error_response("新增玩家或目标群无效", status_code=400)
                for sid in item["players"]:
                    adding[sid].add(gid)
                additions[gid] = {"enabled": True, "add_only": item["players"]}
            directory = await group_directory(
                self.plugin, refresh=True, include_names=False, membership=membership
            )
            for group in directory["joined_groups"]:
                gid = group["id"]
                if gid in raw_add and not group["conflict"] and raw_add[gid]["platform"] == group["platform"]:
                    new_sessions[gid] = group["session"]
            if set(new_sessions) != set(additions):
                return error_response("新增目标群不可用或会话冲突，请刷新重选。本批未修改。", status_code=409)
        elif "additions" in data:
            return error_response("请使用批量增删入口", status_code=400)
        elif preferred or data.get("role") != "push":
            membership = await promotion_membership(self.plugin)

        self._check_graph(revision)
        sessions = getattr(self.plugin, "notify_sessions", {}) or {}
        groups = {}
        for raw in targets:
            gid, session = parse_group_target(self.plugin, raw)
            if not is_valid_group_id(gid):
                return error_response("目标群无效，本批未删除", status_code=400)
            if (not compatible_session(gid, groups.get(gid), session)
                    or not accepts_binding(self.plugin, gid, session)):
                return error_response(f"群 {gid} 会话冲突，请刷新群列表", status_code=400)
            groups[gid] = session

        role = data.get("role", "all")
        if role not in ("all", "primary", "push") or (role != "all" and "snapshot" not in data):
            return error_response("监控角色或确认范围无效", status_code=400)
        per_player = None
        if "per_player" in data:
            choices = data["per_player"]
            if "snapshot" not in data or not isinstance(choices, dict) or set(choices) != players:
                return error_response("请确认每位玩家要移除的群聊", status_code=400)
            per_player = {}
            for sid, gids in choices.items():
                if not isinstance(gids, list) or (not gids and not adding[sid] and sid not in preferred) or not all(
                    isinstance(gid, str) and gid in groups for gid in gids
                ):
                    return error_response("移除的群聊超出勾选范围", status_code=400)
                per_player[sid] = list(dict.fromkeys(gids))
            if set(groups) != {gid for gids in per_player.values() for gid in gids}:
                return error_response("目标群与勾选关系不一致", status_code=400)
        if "snapshot" in data:
            # Validate every confirmed relationship before any mutation.
            snapshot = data["snapshot"]
            if not isinstance(snapshot, dict) or set(snapshot) != players:
                return error_response("玩家选择无效，请刷新后重选", status_code=400)
            confirmed_groups = set()
            current_owners = MonitorGroups(self.plugin).primary
            for sid in players:
                owner = current_owners.get(sid, "")
                routes = {str(gid) for gid in self.plugin.push_groups.get(sid, ())}
                row = snapshot[sid]
                if not (isinstance(row, dict) and row.get("primary") == owner
                        and isinstance(row.get("routes"), list)
                        and all(isinstance(gid, str) for gid in row["routes"])
                        and set(row["routes"]) == routes and (owner or routes)):
                    return error_response(f"{sid} 的监控关系已变化，请刷新后重新确认。本批未删除。", status_code=409)
                if per_player is not None:
                    requested = set(per_player[sid])
                    if adding[sid].intersection(routes | {owner}):
                        return error_response("新增关系与现有监控冲突，本批未修改", status_code=409)
                    if (not requested.issubset(routes | {owner})
                            or (role == "primary" and requested and requested != {owner})
                            or (role == "push" and owner in requested)):
                        return error_response("玩家和勾选群的关系不匹配，本批未删除", status_code=409)
                    service = getattr(self.plugin, "_session_service", None)
                    if owner in requested and service and service.is_busy(owner, sid):
                        return error_response("玩家状态正在更新，请稍后重试。本批未删除。", status_code=409)
                    continue
                if ((role == "primary" and owner not in groups)
                        or (role == "push" and not routes.intersection(groups))):
                    return error_response("玩家与所选群的角色不匹配，本批未删除", status_code=409)
                if owner:
                    confirmed_groups.add(owner)
                confirmed_groups.update(routes)
            if per_player is None and role == "all" and set(groups) != confirmed_groups:
                return error_response("群聊范围与确认内容不一致，本批未删除", status_code=409)

        if "graph_revision" not in data:
            # A legacy request has no preview-time account fingerprint. Do not
            # silently discard bindings or act on a target outside the known account directory.
            for gid, session in groups.items():
                pid = bound_group_platform(sessions.get(gid), gid)
                if not session and pid and membership and pid not in membership:
                    return _monitor_error("目标账号未核实，请刷新群列表并重新确认。")
            if "snapshot" not in data:
                bound = {b.get("sid") for b in getattr(self.plugin, "_bind_data", {}).values()}
                for sid in bound & players:
                    if (self.admin.primary_group_of(sid) in groups
                            and not set(self.plugin.push_groups.get(sid, ())).difference(groups)):
                        return _monitor_error("删除最后一个监控会清除绑定，请刷新并核对当前快照。")
        policies = data.get("keep_old_by_player", {})
        if not isinstance(policies, dict) or any(
            per_player is None or sid not in players or not isinstance(keep, bool)
            for sid, keep in policies.items()
        ):
            return error_response("原主群保留选项无效，本批未修改", status_code=400)
        removals = per_player if per_player is not None else {sid: groups for sid in sorted(players)}
        try:
            successors = self.admin.plan_successors(
                preferred, removals, additions, {**sessions, **new_sessions}, role=role, membership=membership
            )
            for sid, keep in policies.items():
                if sid not in successors:
                    raise ValueError(f"{sid} 没有可切换的新主监控群")
                original = snapshot[sid]["primary"]
                if keep and not accepts_binding(self.plugin, original, sessions.get(original)):
                    raise ValueError(f"{sid} 原主群会话不匹配")
                if keep and not sessions.get(original):
                    raise ValueError(f"{sid} 原主群缺少有效推送会话")
        except ValueError as exc:
            return _monitor_error(f"{exc}。本批未修改。")

        # All network calls and snapshot checks are complete. New routes must
        # exist before the normal removal flow selects a surviving primary.
        added = 0
        try:
            with monitor_batch(self.plugin):
                if mixed:
                    owners = {sid: snapshot[sid]["primary"] for sid in players}
                    added, _ = self.admin.edit_push_routes(owners, additions, new_sessions)
                counts, promoted = self.admin.remove_players_from_groups(
                    groups, sorted(players), role=role, per_player=per_player, successors=successors,
                    keep_old_by_player=policies,
                )
                if promoted:
                    resume_groups(self.plugin)
        except ValueError as exc:
            return _monitor_error(f"{exc}。本批未修改。")
        removed = sum(row["removed"] for row in counts.values())
        if removed or added or promoted:
            self._invalidate_statistics_cache()
        return json_response({"ok": True, "added": added, "removed": removed, "groups": counts,
                              "skipped": sum(row["skipped"] for row in counts.values()),
                              "promoted": promoted})

    @_report_write_failure
    async def _api_groups_delete(self, request):
        p = self.plugin
        try:
            data, revision = await self._graph_request(request)
        except Exception:
            return json_response({"error": "invalid JSON"}, status_code=400)
        gid = str(data.get("group_id", ""))
        sid = str(data.get("steamid", ""))
        if not gid or not sid:
            return json_response(
                {"error": "invalid group_id or steamid"},
                status_code=400,
            )
        membership = await promotion_membership(p) if self.admin.primary_group_of(sid) == gid else {}
        self._check_graph(revision)
        with monitor_batch(p):
            result = self.admin.remove_player(gid, sid, membership=membership)
            if result.changed:
                resume_groups(p)
        if not result.changed:
            if result.message == "player not found":
                return json_response({"ok": False, "error": result.message}, status_code=404)
            return _monitor_error(result.message)
        self._invalidate_statistics_cache()
        return json_response({"ok": True, "message": result.message})

    @_report_write_failure
    async def _api_groups_add_group(self, request):
        """新增一个空群聊"""
        p = self.plugin
        try:
            data = await request.json()
        except Exception:
            return json_response({"error": "invalid JSON"}, status_code=400)
        gid = str(data.get("group_id", "")).strip()
        if not is_valid_group_id(gid):
            return json_response({"error": "invalid group_id"}, status_code=400)
        result = self.admin.add_group(gid)
        if result.changed:
            self._invalidate_statistics_cache()
        payload = {"ok": True}
        if result.message:
            payload["message"] = result.message
        return json_response(payload)

    @_report_write_failure
    async def _api_groups_delete_group(self, request):
        """删除一个群聊及其所有 SteamID"""
        p = self.plugin
        try:
            data, revision = await self._graph_request(request)
        except Exception:
            return json_response({"error": "invalid JSON"}, status_code=400)
        gid = str(data.get("group_id", "")).strip()
        if not gid:
            return json_response({"error": "invalid group_id"}, status_code=400)
        membership = await promotion_membership(p)
        self._check_graph(revision)
        # Older callers send only the group ID. The staged editor also confirms
        # the full affected set. Check it after the last await, before mutation.
        if "snapshot" in data:
            view = MonitorGroups(p)
            routes = getattr(p, "push_groups", {}) or {}
            current = {
                sid: {
                    "primary": view.primary.get(sid, ""),
                    "routes": sorted({str(target) for target in routes.get(sid, ())}),
                }
                for sid in view.members.get(gid, {})
            }
            if gid not in view.members or current != data["snapshot"]:
                self._invalidate_statistics_cache()
                return error_response("群成员或监控关系已变化，请重新核对。本批未删除。", status_code=409)
        result = self.admin.remove_group(gid, membership=membership)
        if result.blocked:
            return _monitor_error(result.message)
        if result.changed:
            self._invalidate_statistics_cache()
        return json_response({"ok": True, "promoted": result.promoted})

    @_report_write_failure
    async def _api_groups_import_batch(self, request):
        """批量导入：每行 steamid/链接 [qq] [备注]，空格分隔"""
        p = self.plugin
        try:
            data, revision = await self._graph_request(request)
        except Exception:
            return json_response({"error": "invalid JSON"}, status_code=400)

        raw_targets = data.get("group_ids", [data.get("group_id")])
        if not isinstance(raw_targets, list) or not raw_targets:
            return error_response("请选择目标群", status_code=400)
        targets = {}
        for raw in raw_targets:
            gid, session = parse_group_target(self.plugin, raw)
            if not is_valid_group_id(gid):
                return error_response("无效的群号或会话", status_code=400)
            if gid in targets and (not compatible_session(gid, targets[gid], session)
                                   or bool(targets[gid]) != bool(session)):
                return error_response(f"群 {gid} 命中多个会话，请只选一个平台", status_code=400)
            targets[gid] = session

        # Resolve each input once before touching any group, including URL aliases.
        players, errors, seen = {}, [], set()
        for i, line in enumerate(str(data.get("text") or "").splitlines(), 1):
            # The optional nickname is the rest of the row, including spaces.
            parts = line.strip().split(maxsplit=2)
            if not parts or parts[0].startswith("#") or parts[0] in seen:
                continue
            seen.add(parts[0])
            try:
                sid = await p.resolve_steam_input(parts[0])
            except Exception:
                errors.append(f"第{i}行: 解析失败，请检查链接和 API Key")
                continue
            if not sid or not sid.isdigit() or len(sid) != 17:
                errors.append(f"第{i}行: 无效SteamID - {parts[0]}")
                continue
            players.setdefault(sid, parts[1:])
        if not seen:
            return error_response("请填写玩家", status_code=400)

        self._check_graph(revision)
        # Recheck after asynchronous resolution. Do not overwrite another account.
        sessions = getattr(p, "notify_sessions", {}) or {}
        for gid, session in targets.items():
            if not accepts_binding(p, gid, session):
                return error_response(f"群 {gid} 已绑定其他会话，请确认目标平台", status_code=400)

        owners = MonitorGroups(p).primary
        # A stale player selection must never recreate a deleted primary monitor.
        if data.get("existing_only") and (errors or any(
            sid not in owners for sid in players
        )):
            return error_response("所选玩家已失去主监控或解析失败，请刷新后重选。本批未添加。", status_code=409)

        with monitor_batch(p) as batch:
            counts = {gid: {"primary": 0, "push": 0, "skipped": 0} for gid in targets}
            for sid, binding in players.items():
                # Try non-full groups first, then let upstream add routes even to full groups.
                order = sorted(targets, key=lambda g: len(self.admin.groups.get(g, ())) >= self.admin.max_group_size)
                changed = False
                for gid in order:
                    result = self.admin.add_player(gid, sid, primary_index=owners)
                    if result.changed:
                        kind = "primary" if result.message == "added as primary monitor" else "push"
                        counts[gid][kind] += 1
                        changed = True
                    elif result.message in ("already exists", "already push group"):
                        counts[gid]["skipped"] += 1
                    else:
                        errors.append(f"群 {gid} · {sid}：{result.message}")
                if changed and binding:
                    self.admin.set_binding(binding[0], sid, binding[1] if len(binding) > 1 else "*")

            totals = {key: sum(c[key] for c in counts.values()) for key in ("primary", "push", "skipped")}
            imported = totals["primary"] + totals["push"]
            if imported:
                for gid, session in targets.items():
                    if session and (counts[gid]["primary"] or counts[gid]["push"]):
                        p.notify_sessions.setdefault(gid, session)
                if any(targets.values()):
                    batch.save(p._save_notify_session)
                resume_groups(p)
        if imported:
            self._invalidate_statistics_cache()
        return json_response({
            "ok": True, "imported": imported, "errors": errors, "groups": counts, **totals,
            "monitoring": next(iter(targets)) in getattr(p, "running_groups", set()),
            "inactive": [gid for gid, c in counts.items()
                         if c["primary"] and gid not in getattr(p, "running_groups", set())],
        })

    async def _api_group_players(self, request):
        p = self.plugin
        group_id = request.match_info.get("group_id", "")
        result = []
        for player in self.admin.list_group_players(group_id):
            sid = player["sid"]
            state = player["state"]
            result.append({
                "sid": sid,
                "name": _get_player_display_name(p, sid, primary_state=state),
                "gameid": state.get("gameid", ""),
                "game": state.get("gameextrainfo", ""),
                "personastate": state.get("personastate", 0),
            })
        return json_response({"group_id": group_id, "players": result})

    # ────── Bindings ──────

    async def _api_bindings_list(self, request):
        p = self.plugin
        bind_data = getattr(p, "_bind_data", {}) or {}
        result = []
        for qq, info in bind_data.items():
            result.append({
                "qq": str(qq),
                "steamid": info.get("sid", ""),
                "nickname": info.get("nickname", ""),
            })
        return json_response({"bindings": result})

    @_report_write_failure
    async def _api_bindings_add(self, request):
        p = self.plugin
        try:
            data = await request.json()
        except Exception:
            return json_response({"error": "invalid JSON"}, status_code=400)
        qq = str(data.get("qq", ""))
        sid = str(data.get("steamid", ""))
        nickname = str(data.get("nickname", ""))
        if not qq or not sid:
            return json_response(
                {"error": "qq and steamid required"},
                status_code=400,
            )
        self.admin.set_binding(qq, sid, nickname)
        self._invalidate_statistics_cache()
        return json_response({"ok": True})

    @_report_write_failure
    async def _api_bindings_delete(self, request):
        p = self.plugin
        try:
            data = await request.json()
        except Exception:
            return json_response({"error": "invalid JSON"}, status_code=400)
        qq = str(data.get("qq", ""))
        self.admin.remove_binding(qq)
        self._invalidate_statistics_cache()
        return json_response({"ok": True})

    @_report_write_failure
    async def _api_bindings_update(self, request):
        p = self.plugin
        try:
            data = await request.json()
        except Exception:
            return json_response({"error": "invalid JSON"}, status_code=400)
        qq = str(data.get("qq", ""))
        nickname = str(data.get("nickname", ""))
        self.admin.update_binding_nickname(qq, nickname)
        self._invalidate_statistics_cache()
        return json_response({"ok": True})

    # ────── Push Settings ──────

    def _push_schedule(self):
        """Native settings and Plugin Pages share the same persisted schedule."""
        config = getattr(self.plugin, "config", None) or {}
        result = {"rank_push_enabled": config_bool(config, "rank_push_enabled")}
        for key in ("rank_push_hour", "rank_push_minute"):
            default = SETTINGS_SCHEMA[key]["default"]
            try:
                result[key] = parse_setting(key, config.get(key, getattr(self.plugin, key, default)))
            except ValueError:
                result[key] = default
        return result

    def _config_revision(self, scope):
        """Opaque snapshot of the exact source being edited, including write-only values."""
        p = self.plugin
        config = getattr(p, "config", {}) or {}
        if scope == "push":
            values = [self._push_schedule(), getattr(p, "rank_push_all", False),
                      getattr(p, "rank_push_groups", [])]
        elif scope == "mapping":
            values = config.get("steam_group_mapping", [])
        else:
            values = {key: config.get(key) for key in SETTINGS_SCHEMA
                      if key != "steam_group_mapping" and key.startswith("qq_") == (scope == "qqofficial")}
        raw = json.dumps([scope, values], sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.blake2b(raw.encode(), key=self._revision_key, digest_size=16).hexdigest()

    def _stale(self, data, scope):
        # Keep pre-revision clients compatible. New forms must not silently overwrite edits.
        return (isinstance(data, dict) and "config_revision" in data
                and data.pop("config_revision") != self._config_revision(scope))

    @_dashboard_api("读取配置版本失败，请稍后重试")
    async def _api_settings_revision(self, request, *, headers):
        scope = request.query.get("scope", "settings")
        if scope not in ("settings", "push", "qqofficial", "mapping"):
            return error_response("配置页面无效", status_code=400, headers=headers)
        return json_response({"config_revision": self._config_revision(scope)}, headers=headers)

    async def _api_push_settings(self, request):
        p = self.plugin
        members = [g for g, players in MonitorGroups(p).members.items() if players]
        subscriptions = getattr(p, "rank_push_groups", [])
        return json_response({
            "config_revision": self._config_revision("push"),
            **self._push_schedule(),
            "rank_push_groups": getattr(p, "rank_push_groups", []),
            "rank_push_all": getattr(p, "rank_push_all", False),
            "all_groups": list(dict.fromkeys(members + subscriptions)),
            "orphan_groups": sorted(set(subscriptions) - set(members)),
        })

    async def _api_push_update(self, request):
        p = self.plugin
        try:
            data = await request.json()
        except Exception:
            return json_response({"error": "invalid JSON"}, status_code=400)
        if not isinstance(data, dict):
            return json_response({"error": "需要推送时间对象"}, status_code=400)
        try:
            if self._stale(data, "push"):
                return _settings_conflict()
            patch = rank_push_patch(data)
            if "rank_push_enabled" in data:
                patch["rank_push_enabled"] = parse_bool(data["rank_push_enabled"])
            if not patch or patch.keys() != data.keys():
                raise ValueError("仅支持设置排行榜自动推送开关、小时和分钟")
            save_settings_patch(p, patch, require_save=True)
        except ValueError as exc:
            return json_response({"error": str(exc)}, status_code=400)
        except ConfigSaveError as exc:
            return json_response({"error": str(exc)}, status_code=500)
        return json_response({
            "ok": True, "config_revision": self._config_revision("push"),
            **self._push_schedule(),
        })

    async def _api_push_group_add(self, request):
        return await self._update_subscriptions(request, True)

    async def _api_push_group_remove(self, request):
        return await self._update_subscriptions(request, False)

    async def _update_subscriptions(self, request, enabled):
        try:
            data = await request.json()
            if self._stale(data, "push"):
                return _settings_conflict()
            gids = data.get("group_ids", [data.get("group_id")])
            if not isinstance(gids, list) or not gids or not all(
                    isinstance(gid, str) and is_valid_group_id(gid) for gid in gids):
                raise ValueError
        except (AttributeError, ValueError, TypeError):
            return error_response("请选择有效的群聊", status_code=400)
        try:
            if enabled:
                members = MonitorGroups(self.plugin).members
                if any(not members.get(g) and g not in self.plugin.rank_push_groups for g in gids):
                    return _monitor_error("请先为目标群添加监控，或刷新后重新选择。")
            update_rank_push(self.plugin, add=gids if enabled else (), remove=() if enabled else gids)
        except OSError as exc:
            return _monitor_error(str(exc), status_code=500)
        return json_response({"ok": True, "config_revision": self._config_revision("push")})

    async def _api_push_rank_scope(self, request):
        p = self.plugin
        try:
            data = await request.json()
        except Exception:
            return json_response({"error": "invalid JSON"}, status_code=400)
        if self._stale(data, "push"):
            return _settings_conflict()
        scope = str(data.get("scope", "")).strip().lower()
        if scope not in {"group", "global"}:
            return json_response(
                {"error": "scope must be group or global"},
                status_code=400,
            )
        try:
            update_rank_push(p, global_scope=scope == "global")
        except OSError as exc:
            return _monitor_error(str(exc), status_code=500)
        return json_response({
            "ok": True,
            "config_revision": self._config_revision("push"),
            "rank_push_all": p.rank_push_all,
            "scope": scope,
        })

    # ────── Settings ──────

    @_dashboard_api("读取监控映射失败")
    async def _api_settings_mapping(self, request, *, headers):
        return json_response({"config_revision": self._config_revision("mapping"),
                              "steam_group_mapping": self.plugin.config.get("steam_group_mapping", [])},
                             headers=headers)

    async def _api_settings_get(self, request):
        config = self.plugin.config
        # PR74 的公开投影给出字段清单（write_only_fields/configured_fields）；
        # main 的类型化载荷覆盖已校验的规范值（布尔/整数/主题等）。
        data = _fields_web_settings_payload(config)
        configured = data.get("configured_fields")
        data.update(_typed_web_settings_payload(config))
        if configured is not None:
            data["configured_fields"] = configured
        data["write_only_fields"] = sorted(WEB_WRITE_ONLY)
        data["config_revision"] = self._config_revision("settings")
        style = renderer_options(self.plugin).get("style")
        if style:
            data["image_render_style"] = style
        try:
            picker = getattr(self.plugin, "superpower", None)
            available = picker.legacy_available() if picker is not None else False
        except Exception:
            available = False
        data["superpower_legacy_downloaded"] = bool(available)
        return json_response(data)

    @_dashboard_api("下载旧版词条失败，请稍后重试。")
    async def _api_superpower_legacy_download(self, request, *, headers):
        """用户主动点击后才从 GitHub 独立 Release 下载旧版词条到插件数据目录。"""
        from ...infrastructure.clients.legacy_wordlist import (
            LegacyWordlistError, download_legacy_wordlist,
        )
        try:
            count = await download_legacy_wordlist(
                self.plugin.data_dir, proxy=getattr(self.plugin, "proxy", None),
            )
        except LegacyWordlistError as exc:
            return error_response(str(exc), status_code=502, headers=headers)
        picker = getattr(self.plugin, "superpower", None)
        if picker is not None and hasattr(picker, "refresh"):
            picker.refresh()
        return json_response({"ok": True, "words": count}, headers=headers)

    @_report_write_failure
    async def _api_settings_update(self, request):
        p = self.plugin
        try:
            data = await request.json()
        except Exception:
            return error_response("配置内容必须是有效 JSON 对象", status_code=400)
        if not isinstance(data, dict):
            return error_response("需要配置对象", status_code=400)
        from ...plugin.shell_import import mapping, import_rows
        scope = "mapping" if set(data) - {"config_revision"} == {"steam_group_mapping"} else "settings"
        if self._stale(data, scope):
            return _settings_conflict()
        if "steam_group_mapping" in data:
            entries = data["steam_group_mapping"]
            if not isinstance(entries, list) or not all(isinstance(v, str) for v in entries):
                return error_response("监控映射应为字符串列表", status_code=400)
            sessions = dict(getattr(p, "notify_sessions", {}))
            for index, row in enumerate(entries, 1):
                try:
                    _, gid, session = mapping(row, p)
                    if session and not compatible_session(gid, sessions.setdefault(gid, session), session):
                        return _monitor_error(f"第{index}行群 {gid} 会话冲突，请核对平台后重试。")
                except ValueError as exc:
                    return error_response(f"第{index}行：{exc}", status_code=400)
        try:
            # 先按写端口径解析占位符/显式清空，再用 main 的 parse_setting 规整类型，
            # 最后交给 PR74 的 schema 校验与 runtime_config 的发布/回滚流水线。
            resolved = resolve_private_fields(data)
            resolved = apply_key_edits(p, resolved)
            resolved = _normalise_settings_values(resolved, p.config)
            patch = validated_patch(resolved)
            if "poll_alert_session" in patch:
                from ...application.services.polling_tracking import valid_alert_recipient
                target = patch["poll_alert_session"].strip()
                if not _logged_in(request) or (target and not valid_alert_recipient(getattr(p, "context", None), target)):
                    raise ValueError("提醒对象须为该平台已配置的宿主管理员私聊，请核对实例 ID 和管理员 ID")
                patch["poll_alert_session"] = target
            if patch:
                publish_patch(p, patch, require_save=True)
        except ValueError as exc:
            return error_response(str(exc), status_code=400)
        except ConfigSaveError as exc:
            return error_response(str(exc), status_code=500)
        warning = ""
        if "steam_group_mapping" in data:
            try:
                imported = import_rows(p)
            except (OSError, ValueError, TypeError) as exc:
                logger.warning("[Shell] 配置已保存，映射导入失败：%s", type(exc).__name__)
                imported = False
            if not imported:
                p._shell_incomplete = True
                warning = "配置已保存，部分映射未导入，请检查账号绑定、群容量及文件权限后重载"
            self._invalidate_statistics_cache()
            resume_groups(p)
        return json_response({"ok": True, "warning": warning})

    # ────── QQ Official Settings ──────

    def _qq_official_settings_payload(self):
        config = self.plugin.config
        payload = {
            key: config.get(key, default)
            for key, default in QQ_OFFICIAL_DEFAULTS.items()
        }
        for key in QQ_PRIVATE:
            payload[key] = mask_secret(payload.get(key))
        payload["qq_menu_panel_id"] = str(config.get("qq_menu_panel_id") or "")
        payload["config_revision"] = self._config_revision("qqofficial")
        return payload

    async def _api_qq_official_settings_get(self, request):
        return json_response(self._qq_official_settings_payload())

    async def _api_qq_official_settings_update(self, request):
        try:
            data = await request.json()
        except Exception:
            return json_response({"error": "请求内容必须是有效 JSON"}, status_code=400)
        if not isinstance(data, dict):
            return json_response({"error": "配置内容必须是对象"}, status_code=400)

        try:
            if self._stale(data, "qqofficial"):
                return _settings_conflict()
            settings = normalise_qq_official_settings(data, current=self.plugin.config)
        except ValueError as exc:
            return error_response(str(exc), status_code=400)

        return self._save_qq_settings(settings)

    def _save_qq_settings(self, settings):
        try:
            save_settings_patch(self.plugin, settings, require_save=True)
        except ConfigSaveError as exc:
            return error_response(str(exc), status_code=500)
        register_sensitive_values(*(settings.get(key) or "" for key in QQ_PRIVATE))
        return json_response({"ok": True, "settings": self._qq_official_settings_payload()})

    async def _api_qq_official_settings_reset(self, request):
        if request is not None and callable(getattr(request, "json", None)):
            try:
                if self._stale(await request.json(), "qqofficial"):
                    return _settings_conflict()
            except ValueError:
                return error_response("请求格式无效", status_code=400)
        patch = {
            key: list(value) if isinstance(value, list) else value
            for key, value in QQ_OFFICIAL_DEFAULTS.items()
        }
        patch["qq_menu_panel_id"] = ""
        return self._save_qq_settings(patch)

    # ────── Search ──────

    async def _api_players_search(self, request):
        query = (request.query.get("q", "") or "").lower()
        index = await self._response_cache.get_or_create(
            ("player_search_index",),
            30,
            lambda: asyncio.to_thread(build_player_search_index, self.plugin),
        )
        results = await asyncio.to_thread(
            lambda: [
                item
                for item in index
                if not query
                or query in item["name"].lower()
                or query in item["sid"]
            ][:50]
        )
        return json_response({"results": results})

    # ────── Player Avatar / Info ──────

    async def _api_player_avatar(self, request):
        """获取玩家头像URL（从 last_states 缓存中读取，不触发网络请求）"""
        p = self.plugin
        steamid = request.match_info.get("steamid", "")
        avatar_url = ""
        # 从 last_states 获取头像 URL（纯内存操作，无网络请求）
        for gid_states in (getattr(p, "group_last_states", {}) or {}).values():
            state = gid_states.get(steamid, {})
            if state:
                avatar_url = state.get("avatarfull") or state.get("avatar") or ""
                if avatar_url:
                    break
        return json_response({"steamid": steamid, "avatar_url": avatar_url})

    async def _api_player_info(self, request):
        """获取玩家详细信息卡片数据"""
        p = self.plugin
        from datetime import datetime
        steamid = request.match_info.get("steamid", "")
        # 获取当前状态
        state = MonitorGroups(p).states.get(steamid, {})
        name = _get_player_display_name(p, steamid, primary_state=state)
        current_game = state.get("gameextrainfo", "")
        personastate = state.get("personastate", 0)

        ranking = getattr(p, "ranking_service", None)
        today = ranking.day_key(0) if ranking is not None else build_report_window(datetime.now(), 1, 0)[0].date().isoformat()
        entries = list(report_entries(p, "0001-01-01", "9999-12-31", {steamid}))
        total_minutes = sum(row[4] for row in entries)
        total_sessions = sum(bool(row[5]) for row in entries)
        today_data = report_totals(row for row in entries if row[0] == today)
        today_games = [
            {"name": game["name"], "minutes": round_minutes(game["minutes"])}
            for game in today_data.get(steamid, {}).get("games", {}).values()
        ]

        # Steam 个人资料链接 (通过 SteamID)
        sid_num = int(steamid) if steamid.isdigit() else None
        profile_url = f"https://steamcommunity.com/profiles/{sid_num}" if sid_num else ""

        return json_response({
            "steamid": steamid,
            "name": name,
            "current_game": current_game,
            "personastate": personastate,
            "total_minutes": round_minutes(total_minutes),
            "total_sessions": total_sessions,
            "today_games": today_games,
            "profile_url": profile_url,
        })

    async def _api_game_cover(self, request):
        """获取游戏横版封面图（水平封面，与 rank 一致）"""
        p = self.plugin
        gameid = request.match_info.get("gameid", "")
        if not gameid:
            return json_response({"error": "no gameid"}, status_code=400)
        try:
            if hasattr(p, "get_game_cover_url"):
                cover_path = await p.get_game_cover_url(gameid)
                if cover_path and os.path.exists(str(cover_path)):
                    path = str(cover_path)
                    mime = mimetypes.guess_type(path)[0] or "image/jpeg"
                    with open(path, "rb") as cover_file:
                        encoded = base64.b64encode(cover_file.read()).decode("ascii")
                    return json_response({
                        "gameid": gameid,
                        "data_url": f"data:{mime};base64,{encoded}",
                    })
        except Exception as e:
            logger.warning("[WebAdmin] 读取游戏封面失败 gameid=%s: %s", gameid, type(e).__name__)
        return json_response({"gameid": gameid, "data_url": ""})

    @_dashboard_api("玩家诊断读取失败，请刷新关系后重试。")
    async def _api_player_poll(self, request, *, headers):
        from ...domain.monitoring.notification_policy import resolve_notification_policy
        p = self.plugin
        sid = request.query.get("steamid")
        owner = self.admin.primary_group_of(sid)
        if not owner:
            return error_response("玩家已不在监控列表。", status_code=404, headers=headers)
        game = p.playing_sessions.get((owner, sid))
        policies = {}
        for gid in [owner, *p.push_groups.get(sid, ())]:
            policies[gid] = {}
            eligible = bool(p.group_monitor_enabled.get(gid, True)
                            and not delivery_block_reason(p, p.notify_sessions.get(gid), gid))
            for kind in ("start", "end", "network", "online", "offline", "owned", "achievement"):
                rule = resolve_notification_policy(p.config, recipient_group_id=gid, sid=sid, kind=kind,
                                                   overrides=p.notification_overrides,
                                                   group_achievement_enabled=p.group_achievement_enabled)
                policies[gid][kind] = {"enabled": rule.enabled, "allowed": eligible and rule.allows(),
                                       "eligible": eligible,
                                       "source": rule.enabled_source, "quiet": rule.quiet_hours}
        return json_response({
            "primary": owner, "running": owner in p.running_groups,
            "due": p.next_poll_time.get(owner, {}).get(sid), "policies": policies,
            "game": game.state if game else None, "exit_deadline": game.exit_deadline if game else None,
            "stats": getattr(p, "_player_poll", {}).get(sid, {}), "wait": p.manual_poll_wait(),
        }, headers=headers)

    @_dashboard_api("读取轮询诊断失败，请稍后刷新页面。")
    async def _api_poll_diagnostics(self, request, *, headers):
        # 只读本地快照，不沿用统计缓存；手动冷却与 Key 退避是独立的限制。
        return json_response({
            **self.plugin.poll_diagnostics(),
            **({"delivery": self.plugin._last_delivery} if getattr(self.plugin, "_last_delivery", None) else {}),
            "wait_seconds": self.plugin.manual_poll_wait(),
        }, headers=headers)

    @_dashboard_api("刷新结果待核实，请查看轮询记录，勿重复提交。")
    async def _api_poll_refresh(self, request, *, headers):
        return await self._refresh_poll(request, headers, single=False)

    @_dashboard_api("刷新结果待核实，请查看玩家诊断。")
    async def _api_player_refresh(self, request, *, headers):
        return await self._refresh_poll(request, headers, single=True)

    async def _refresh_poll(self, request, headers, *, single):
        try:
            data = await request.json()
        except ValueError:
            data = None
        if not single and data == {}:
            reason, result = await self.plugin.manual_poll()
        elif (single and isinstance(data, dict) and data.keys() == {"steamid"} and isinstance(data["steamid"], str)
              and len(data["steamid"]) == 17 and data["steamid"].isascii() and data["steamid"].isdigit()):
            reason, result = await self.plugin.manual_poll(steam_id=data["steamid"])
        else:
            return error_response("请提供单个 SteamID64 或空 JSON 对象。", status_code=400, headers=headers)
        if reason != "accepted":
            status, message = {
                "busy": (409, "正在初始化、轮询或停用，请稍后核对。"),
                "empty": (409, "没有运行中的监控玩家。"),
                "disabled": (409, "请求次数上限为零，刷新已停用。"),
                "no_key": (409, "请先配置 Steam API Key。"),
                "key_busy": (409, "可用 Key 正在检测，请稍后核对。"),
                "all_cooling": (429, "全部 Key 冷却中，请查看 Key 状态。"),
                "waiting": (429, "手动刷新间隔未结束，请稍后核对。"),
            }[reason]
            return error_response(message, status_code=status, headers=headers)
        self._invalidate_statistics_cache()
        return json_response({
            "ok": result["outcome"] == "success", "result": result,
            "wait_seconds": self.plugin.manual_poll_wait(),
        }, headers=headers)

    # ────── Test APIs ──────

    @_dashboard_api("读取 Key 状态失败，请刷新页面。")
    async def _api_status_keys(self, request, *, headers):
        return json_response(status_key_report(self.plugin), headers=headers)

    @_dashboard_api("检测结果待核实，请刷新 Key 状态，勿重复提交。")
    async def _api_probe_status_key(self, request, *, headers):
        try:
            data = await request.json()
        except ValueError:
            data = None
        if (not isinstance(data, dict) or data.keys() != {"number", "revision"}
                or type(data["number"]) is not int or not isinstance(data["revision"], str)):
            return error_response("请使用最新列表中的 Key 序号检测。", status_code=400, headers=headers)
        result = await probe_status_key(self.plugin, **data)
        rejected = {
            "missing": (400, "Key 序号无效，请刷新列表。"),
            "changed": (409, "Key 配置已变化，请刷新列表核对结果。"),
            "disabled": (409, "请求次数上限为零，检测已停用。"),
            "busy": (409, "检测或目标 Key 请求正在进行，请稍后刷新。"),
            "waiting": (429, "Key 冷却或检测间隔尚未结束，请刷新查看剩余时间。"),
        }
        if result in rejected:
            status, message = rejected[result]
            return error_response(message, status_code=status, headers=headers)
        return json_response({
            "ok": result == "ok", "result": result, "number": data["number"],
            **status_key_report(self.plugin),
        }, headers=headers)

    @_dashboard_api("连通性检测异常，请刷新状态后核对结果。")
    async def _api_test_steam(self, request, *, headers):
        """测试 Steam API、Steam Store（横版封面）、SGDB（竖版封面）连通性"""
        p = self.plugin
        import httpx
        results = {"steam_api": "unknown", "steam_store": "unknown", "cover_horizontal": "unknown", "sgdb": "unknown", "sgdb_cover": "unknown"}
        proxy = getattr(p, "proxy", None)
        sgdb_k = getattr(p, "SGDB_API_KEY", "")
        log = []

        # Steam API
        log.append("[Steam API] 开始测试...")
        report = status_key_report(p)
        if not report["keys"]:
            results["steam_api"] = "no_key"
            log.append("[Steam API] 未配置 API Key")
        else:
            results["steam_api"] = await probe_status_key(p, 1, report["revision"])
            log.append(f"[Steam API] {results['steam_api']}")

        # Steam Store + 横版封面
        log.append("[Steam Store] 开始测试...")
        try:
            async with httpx.AsyncClient(timeout=10, **httpx_client_kwargs(proxy)) as c:
                r = await c.get(f"{p.STEAM_STORE_BASE}/api/appdetails?appids=730")
                results["steam_store"] = "ok" if r.status_code == 200 else f"http_{r.status_code}"
                log.append(f"[Steam Store] HTTP {r.status_code}")
        except Exception:
            results["steam_store"] = "error"
            log.append("[Steam Store] 请求异常")
        log.append("[横版封面] 开始测试...")
        if hasattr(p, "get_game_cover_url"):
            try:
                path = await p.get_game_cover_url("730")
                if path and os.path.exists(str(path)):
                    results["cover_horizontal"] = "ok"
                    log.append("[横版封面] 成功")
                else:
                    results["cover_horizontal"] = "not_found"
                    log.append("[横版封面] 未找到本地缓存")
            except Exception:
                results["cover_horizontal"] = "error"
                log.append("[横版封面] 请求异常")
        else:
            log.append("[横版封面] get_game_cover_url 方法不存在")

        # SGDB API + 竖版封面
        if not sgdb_k:
            results["sgdb"] = results["sgdb_cover"] = "no_key"
            log.append("[SGDB] 未配置 API Key")
        else:
            try:
                async with httpx.AsyncClient(timeout=10, **httpx_client_kwargs(proxy)) as c:
                    r = await c.get(f"{p.SGDB_API_BASE}/api/v2/games/steam/385800", headers={"Authorization": f"Bearer {sgdb_k}"})
                    results["sgdb"] = "ok" if r.status_code == 200 else f"http_{r.status_code}"
                    log.append(f"[SGDB API] HTTP {r.status_code}, url=games/steam/385800")
            except Exception:
                results["sgdb"] = "error"
                log.append("[SGDB API] 请求异常")
            log.append("[竖版封面] 开始测试...")
            try:
                from ..renderers.game_start import get_sgdb_vertical_cover
                sgdb_url = await get_sgdb_vertical_cover("NEKOPARA Vol. 0", sgdb_api_key=sgdb_k, appid="385800", proxy=proxy)
                if sgdb_url:
                    results["sgdb_cover"] = "ok"
                    log.append("[竖版封面] 成功")
                else:
                    results["sgdb_cover"] = "not_found"
                    log.append("[竖版封面] SGDB 未收录或下载失败")
            except Exception:
                results["sgdb_cover"] = "error"
                log.append("[竖版封面] 请求异常")

        for line in log:
            logger.info("[WebAdmin] 测试: %s", line)

        return json_response(results, headers=headers)

    async def _api_test_cover(self, request):
        """测试游戏封面获取"""
        p = self.plugin
        test_gid = "730"  # CS2
        if hasattr(p, "get_game_cover_url"):
            try:
                path = await p.get_game_cover_url(test_gid)
                if path and os.path.exists(str(path)):
                    return json_response({
                        "cover": "ok",
                        "size_kb": round(os.path.getsize(str(path)) / 1024, 1),
                    })
                return json_response({"cover": "not_found"})
            except Exception as e:
                return json_response({"cover": "error", "message": type(e).__name__})
        return json_response({"cover": "method_not_found"})

    async def _api_test_steamid(self, request):
        """测试 SteamID 查询"""
        p = self.plugin
        steamid = request.match_info.get("steamid", "")
        if not steamid.isdigit():
            return json_response({"error": "invalid steamid"}, status_code=400)
        import httpx
        try:
            # 直接从 last_states 读取缓存
            for gid_states in (getattr(p, "group_last_states", {}) or {}).values():
                state = gid_states.get(steamid, {})
                if state:
                    return json_response({
                        "from_cache": True,
                        "name": state.get("name"),
                        "game": state.get("gameextrainfo"),
                        "personastate": state.get("personastate"),
                        "avatar": state.get("avatarfull") or state.get("avatar"),
                    })
            # 未缓存则调用 Steam API
            ak = getattr(p, "API_KEY", "")
            if not ak:
                return json_response({"error": "no api key"})
            url = f"{p.STEAM_API_BASE}/ISteamUser/GetPlayerSummaries/v2/?key={ak}&steamids={steamid}"
            async with httpx.AsyncClient(timeout=10, **httpx_client_kwargs(getattr(p, "proxy", None))) as c:
                r = await c.get(url)
                if r.status_code == 200:
                    players = r.json().get("response", {}).get("players", [])
                    if players:
                        return json_response({"from_api": True, "player": players[0]})
                    return json_response({"error": "player_not_found"})
                return json_response({"error": f"http_{r.status_code}"})
        except Exception as e:
            logger.warning("[WebAdmin] SteamID 查询失败：%s", type(e).__name__)
            return json_response({"error": "SteamID 查询失败"})
