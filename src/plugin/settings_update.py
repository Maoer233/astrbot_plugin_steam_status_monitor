"""Validation and commit boundary for interactive plugin settings."""

import json
import re
from urllib.parse import urlsplit

from ..domain.monitoring.game_filter import format_appids, parse_appids
from ..shared.config_policy import (
    BOOL_DEFAULTS, config_bool, is_masked, parse_bool,
    parse_render_style,
)
from ..shared.logging import logger, register_sensitive_values
from ..shared.network import apply_tls, prepare_tls
from ..presentation.renderers.superpower import normalize_custom_words

_BASE_URLS = {
    "steam_api_base": ("STEAM_API_BASE", "https://api.steampowered.com"),
    "steam_store_base": ("STEAM_STORE_BASE", "https://store.steampowered.com"),
    "sgdb_api_base": ("SGDB_API_BASE", "https://www.steamgriddb.com"),
}
_SECRET_KEYS = {"steam_api_key", "sgdb_api_key", "itad_api_key", "qq_official_secret"}
# Treat endpoint/CA inputs as write-only, including legacy values with credentials.
WRITE_ONLY = {"steam_api_key", "sgdb_api_key", "proxy_url", "ssl_ca_file", *_BASE_URLS}
_ENUMS = {
    "owned_games_notify_style": ("auto", "detailed", "compact"),
    "game_filter_mode": ("全部游戏", "白名单", "黑名单"),
    "superpower_wordlist": ("all_ages", "legacy", "custom"),
}
WEB_INT_RANGES = {
    "owned_games_auto_compact_threshold": (1, 20),
    "owned_games_compact_page_size": (1, 20),
    "owned_games_compact_max_pages": (1, 10),
    "owned_games_compact_cover_concurrency": (1, 8),
    "owned_games_max_per_notify": (1, 20),
}
_INT_RANGES = {
    **WEB_INT_RANGES,
    "fixed_poll_interval": (0, None),
    "retry_times": (0, None),
    "max_group_size": (1, None),
    "rank_push_hour": (0, 23),
    "rank_push_minute": (0, 59),
    "cache_avatar_hours": (0, None),
    "cache_avatar_frame_hours": (0, None),
    "owned_games_poll_interval": (600, None),
    "owned_games_daily_budget": (1, None),
    "owned_games_grace_days": (0, None),
}
_WEB_BOOL = (
    "detailed_poll_log", "enable_presence_image", "enable_achievement_poll",
    "enable_steam_style", "enable_game_start_notify", "enable_game_end_notify",
    "enable_network_fluctuation_notify", "enable_user_online_notify",
    "enable_user_offline_notify", "notify_send_text", "notify_send_image", "rank_push_enabled",
    "enable_proxy", "enable_owned_games_notify",
)
_WEB_DEFAULTS = {
    "image_render_style": "classic",
    "superpower_wordlist": "all_ages",
    "superpower_custom_words": "",
    "smart_poll_intervals": "1,3,5,10,20,30",
    "fixed_poll_interval": 0,
    "retry_times": 3,
    "max_group_size": 20,
    "notify_quiet_hours": "0,0",
    "game_filter_mode": "全部游戏",
    "game_filter_ids": "",
    "rank_push_hour": 8,
    "rank_push_minute": 30,
    "cache_avatar_hours": 24,
    "cache_avatar_frame_hours": 720,
    "owned_games_notify_style": "auto",
    "owned_games_auto_compact_threshold": 3,
    "owned_games_compact_page_size": 8,
    "owned_games_compact_max_pages": 3,
    "owned_games_compact_cover_concurrency": 4,
    "owned_games_max_per_notify": 5,
    "owned_games_ignore_appids": "",
}
_WEB_FIELDS = set(_WEB_DEFAULTS) | set(_WEB_BOOL) | WRITE_ONLY


class SettingsSaveError(RuntimeError):
    pass


def _integer(value):
    if type(value) is int or (isinstance(value, str) and re.fullmatch(r"[+-]?[0-9]+", value.strip())):
        return int(value)
    raise ValueError("类型错误，应为整数")


def parse_smart_poll_intervals(raw):
    if isinstance(raw, str):
        raw = [item for item in raw.split(",") if item.strip()]
    if not isinstance(raw, (list, tuple)) or not raw:
        raise ValueError("智能轮询间隔必须是逗号分隔的正整数")
    values = [_integer(item) for item in raw]
    if any(n <= 0 for n in values):
        raise ValueError("智能轮询间隔必须是正整数")
    return values


def _parse_url(key, text, *, proxy=False):
    if not text:
        return ""
    try:
        parsed = urlsplit(text)
        allowed = {"http", "https", "socks5", "socks5h"} if proxy else {"http", "https"}
        if (parsed.scheme not in allowed or not parsed.hostname
                or any(ch.isspace() or ord(ch) < 32 for ch in text)
                or "\\" in text or parsed.port == 0):
            raise ValueError
        if parsed.query or parsed.fragment:
            raise ValueError
        if not proxy and (parsed.username is not None or parsed.password is not None):
            raise ValueError
        if proxy and parsed.path not in {"", "/"}:
            raise ValueError
    except ValueError:
        schemes = "HTTP/HTTPS/SOCKS5" if proxy else "HTTP/HTTPS（不能带认证信息）"
        raise ValueError(f"{key} 必须是有效的 {schemes} 地址") from None
    return text.rstrip("/")


def parse_setting(key, value, old=None):
    if key in BOOL_DEFAULTS:
        return parse_bool(value)
    if key == "image_render_style":
        return parse_render_style(value)
    if key == "superpower_custom_words":
        # WebUI 自定义词条：仅文本；逐条去空白、去重并做数量/长度校验。
        return normalize_custom_words(value)
    if key in _ENUMS:
        text = value.strip().lower() if isinstance(value, str) else ""
        if text not in _ENUMS[key]:
            raise ValueError(f"{key} 仅支持 {'、'.join(_ENUMS[key])}")
        return text
    if key in _INT_RANGES:
        number = _integer(value)
        low, high = _INT_RANGES[key]
        if (low is not None and number < low) or (high is not None and number > high):
            bounds = f"{low}–{high}" if high is not None else f"不小于 {low}"
            raise ValueError(f"{key} 取值须{bounds}")
        return number
    if key == "smart_poll_intervals":
        return ",".join(map(str, parse_smart_poll_intervals(value)))
    if key in _WEB_FIELDS or key in _SECRET_KEYS or key == "itad_api_base":
        if not isinstance(value, str):
            raise ValueError(f"{key} 必须是文本")
        text = value.strip()
        if key in _BASE_URLS or key in {"proxy_url", "itad_api_base"}:
            return _parse_url(key, text, proxy=key == "proxy_url")
        if key in _SECRET_KEYS and any(ch.isspace() for ch in text):
            raise ValueError(f"{key} 不能包含空白字符")
        if key in {"game_filter_ids", "owned_games_ignore_appids"}:
            appids, invalid = parse_appids(text)
            if invalid:
                raise ValueError(f"{key} 必须是逗号分隔的 Steam AppID")
            return format_appids(appids)
        if key == "notify_quiet_hours":
            if not text:
                return "0,0"
            hours = re.split(r"[,，、;；\s]+", text)
            if len(hours) != 2 or any(not hour.isascii() or not hour.isdigit() for hour in hours):
                raise ValueError("静默时段需要填写两个 0–23 的小时")
            values = [_integer(hour) for hour in hours]
            if any(n > 23 for n in values):
                raise ValueError("静默时段需要填写两个 0–23 的小时")
            return ",".join(map(str, values))
        return text
    if isinstance(old, bool):
        return parse_bool(value)
    if type(old) is int:
        return _integer(value)
    if type(old) is float:
        try:
            return float(value)
        except (TypeError, ValueError):
            raise ValueError("类型错误，应为浮点数") from None
    if isinstance(old, list):
        if not isinstance(value, str):
            raise ValueError("类型错误，应为列表")
        return [_integer(item) for item in value.split(",") if item.strip()]
    if isinstance(old, dict):
        raise ValueError("不支持通过聊天修改映射，请在管理面板中设置")
    return value


def web_settings_payload(config):
    payload = {}
    for key, default in _WEB_DEFAULTS.items():
        try:
            payload[key] = parse_setting(key, config.get(key, default))
        except ValueError:
            payload[key] = default
    payload.update({key: config_bool(config, key) for key in _WEB_BOOL})
    payload["configured_fields"] = sorted(key for key in WRITE_ONLY if config.get(key))
    return payload


def build_web_patch(data):
    if not isinstance(data, dict):
        raise ValueError("配置内容必须是对象")
    clear = data.get("clear_fields", [])
    if (not isinstance(clear, list)
            or any(not isinstance(key, str) or key not in WRITE_ONLY for key in clear)):
        raise ValueError("clear_fields 包含不支持清空的配置项")
    patch = {}
    for key, value in data.items():
        if key == "clear_fields":
            continue
        if key not in _WEB_FIELDS:
            raise ValueError("请求包含不支持的配置项")
        if key in WRITE_ONLY and isinstance(value, str) and (is_masked(value.strip()) or not value.strip()):
            continue
        if key in clear:
            raise ValueError("不能同时更新和清空同一配置项")
        patch[key] = parse_setting(key, value)
    return {**patch, **dict.fromkeys(clear, "")}


def save_config_patch(config, patch, *, require_save=False):
    """Retain the SDK dict object, including its save machinery and existing references."""
    if not patch:
        return
    save = getattr(config, "save_config", None)
    if not callable(save) and require_save:
        raise SettingsSaveError("配置存储不可用，未保存")
    missing = object()
    before = {key: config.get(key, missing) for key in patch}
    try:
        config.update(patch)
        if callable(save):
            save()
    except Exception as exc:
        for key, value in before.items():
            if value is missing:
                config.pop(key, None)
            else:
                config[key] = value
        logger.warning("配置保存失败：%s", type(exc).__name__)
        raise SettingsSaveError("配置保存失败，未应用更改") from None


def commit_runtime_patch(plugin, patch, *, require_save=False):
    """Prepare runtime changes, persist the patch, then publish without further I/O."""
    candidate = {**plugin.config, **patch}
    prepared_tls = prepare_tls(candidate["ssl_ca_file"]) if "ssl_ca_file" in patch else None
    runtime = {}
    for key, (attr, default) in _BASE_URLS.items():
        if key in patch:
            runtime[attr] = candidate[key] or default
    for key, attr in (
        ("steam_api_key", "API_KEY"), ("sgdb_api_key", "SGDB_API_KEY"),
        ("steam_ids", "STEAM_IDS"), ("retry_times", "RETRY_TIMES"),
        ("notify_group_id", "GROUP_ID"), ("fixed_poll_interval", "fixed_poll_interval"),
        ("rank_push_hour", "rank_push_hour"), ("rank_push_minute", "rank_push_minute"),
        ("max_group_size", "max_group_size"), ("detailed_poll_log", "detailed_poll_log"),
        ("ssl_ca_file", "SSL_CA_FILE"),
    ):
        if key in patch:
            runtime[attr] = candidate[key]
    if "smart_poll_intervals" in patch:
        runtime["smart_poll_intervals"] = parse_smart_poll_intervals(candidate["smart_poll_intervals"])
    if {"enable_proxy", "proxy_url"} & patch.keys():
        enabled = config_bool(candidate, "enable_proxy")
        url = candidate.get("proxy_url", "")
        if enabled and url:
            if not isinstance(url, str):
                raise ValueError("proxy_url 必须是有效的代理地址")
            url = _parse_url("proxy_url", url, proxy=True)
        runtime.update(ENABLE_PROXY=enabled, PROXY_URL=url, proxy=(url or None) if enabled else None)

    save_config_patch(plugin.config, patch, require_save=require_save)
    for attr, value in runtime.items():
        setattr(plugin, attr, value)
    if prepared_tls is not None:
        apply_tls(prepared_tls)
    monitor = getattr(plugin, "achievement_monitor", None)
    if monitor is not None:
        for attr, target in (("STEAM_API_BASE", "steam_api_base"), ("proxy", "proxy"), ("API_KEY", "api_key")):
            if attr in runtime:
                setattr(monitor, target, runtime[attr])
    register_sensitive_values(*(patch[key] for key in _SECRET_KEYS & patch.keys()))


def public_update_value(key, value):
    if key in BOOL_DEFAULTS or key == "image_render_style":
        return f" = {value}"
    return ""
