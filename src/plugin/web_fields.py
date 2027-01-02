"""Public summaries and the write-only contract shared by chat and Dashboard."""
from importlib.util import find_spec

_policy = None
if find_spec("..shared.config_policy", __package__) is not None:
    from ..shared import config_policy as _policy

MASK = _policy.SECRET_MASK if _policy else "******"


def is_masked(value):
    if _policy:
        return _policy.is_masked(value)
    return isinstance(value, str) and value.startswith(MASK)


def parse_bool(value):
    if _policy:
        return _policy.parse_bool(value)
    word = str(value).strip().lower()
    if word in {"1", "true", "on", "yes", "开启", "启用"}:
        return True
    if word in {"0", "false", "off", "no", "关闭", "禁用"}:
        return False
    raise ValueError("类型错误，应为布尔值")


def normalize_render_settings(config):
    """Use the render package's own saved-value rules only when installed."""
    if _policy is None:
        return
    from .runtime_config import SETTINGS_SCHEMA
    if "image_render_style" not in SETTINGS_SCHEMA:
        return
    for key in _policy.BOOL_DEFAULTS.keys() & config.keys() & SETTINGS_SCHEMA.keys():
        config[key] = _policy.config_bool(config, key)
    config["image_render_style"] = _policy.resolve_render_style(config)


WRITE_ONLY = frozenset("""
    steam_api_key itad_api_key sgdb_api_key proxy_url ssl_ca_file font_pack_url poll_alert_session
    itad_api_base steam_api_base steam_store_base sgdb_api_base
""".split())
QQ_PRIVATE = frozenset({"qq_official_secret", "qq_official_callback_url"})
# Explicit: adding a config field does not make it public by default.
READABLE = frozenset("""
    enable_failure_blacklist price_currency price_region price_compare_regions
    fixed_poll_interval smart_poll_intervals retry_times max_group_size detailed_poll_log
    enable_achievement_poll enable_steam_style enable_game_start_notify enable_game_end_notify
    enable_network_fluctuation_notify enable_user_online_notify enable_user_offline_notify
    notify_send_image notify_send_text notify_quiet_hours enable_proxy font_download_enabled
    font_download_timeout_sec cache_avatar_hours cache_avatar_frame_hours cache_cover_vertical_hours
    cache_cover_horizontal_hours game_filter_mode game_filter_ids daily_monitor_backups
    rank_push_enabled rank_push_hour rank_push_minute enable_owned_games_notify owned_games_poll_interval
    owned_games_include_free owned_games_max_per_notify owned_games_daily_budget
    owned_games_ignore_appids owned_games_grace_days owned_games_notify_style
    owned_games_auto_compact_threshold owned_games_compact_page_size owned_games_compact_max_pages
    owned_games_compact_cover_concurrency
    superpower_wordlist superpower_custom_words
""".split())


def public_summary(config):
    lines = ["当前配置摘要（群聊和玩家偏好可单独覆盖）"]
    from .runtime_config import SETTINGS_SCHEMA
    for key, label in (
        ("enable_game_start_notify", "开始游戏"),
        ("enable_game_end_notify", "结束游戏"),
        ("enable_user_online_notify", "上线"),
        ("enable_user_offline_notify", "下线"),
        ("enable_owned_games_notify", "游戏入库"),
        ("enable_achievement_poll", "成就轮询"),
    ):
        state = config.get(key, SETTINGS_SCHEMA[key]["default"])
        lines.append(label + "：" + ("开启" if state is True else "关闭" if state is False else "待核对"))
    return "\n".join(lines)


def presence_options(config):
    from .runtime_config import SETTINGS_SCHEMA
    if not _policy or "enable_presence_image" not in SETTINGS_SCHEMA:
        return config.get("notify_send_text", True), False
    return _policy.presence_channels(config)


def renderer_options(plugin):
    from .runtime_config import SETTINGS_SCHEMA
    if not _policy or "image_render_style" not in SETTINGS_SCHEMA:
        return {}
    return {"style": _policy.resolve_plugin_style(getattr(plugin, "config", None))}


def web_settings_payload(config):
    result = {k: config[k] for k in READABLE if k in config}
    result.setdefault("daily_monitor_backups", 0)
    result["write_only_fields"] = sorted(WRITE_ONLY)
    result["configured_fields"] = sorted(k for k in WRITE_ONLY if config.get(k))
    # Older clients use a fixed marker for configured keys.
    for key in result["configured_fields"]:
        if not _policy and key.endswith("_key"):
            result[key] = MASK
    from .runtime_config import SETTINGS_SCHEMA
    if _policy and "enable_presence_image" in SETTINGS_SCHEMA:
        result["enable_presence_image"] = _policy.config_bool(config, "enable_presence_image")
    return result


def resolve_private_fields(data, allowed=WRITE_ONLY):
    """Blank/old masked values preserve credentials. Clearing must be explicit."""
    patch = dict(data)
    clear = patch.pop("clear_fields", [])
    if not isinstance(clear, list) or any(not isinstance(k, str) or k not in allowed for k in clear):
        raise ValueError("不支持清空该配置项")
    for key in allowed & patch.keys():
        value = patch[key]
        if key == "steam_api_key" and isinstance(value, list):
            if not value:
                del patch[key]
            elif not all(isinstance(v, str) and v.strip() and not is_masked(v.strip()) for v in value):
                raise ValueError("请核对 Steam Key 列表")
            continue
        if not isinstance(value, str):
            raise ValueError("受保护的配置必须为文本")
        if key == "steam_api_key" and is_masked(value.strip()) and ("," in value or "，" in value):
            raise ValueError("请勿混用密钥占位符和新 Key")
        if not value.strip() or is_masked(value.strip()):
            del patch[key]
    for key in set(clear):
        if key in patch:
            raise ValueError("不能同时更新并清空同一项")
        patch[key] = ""
    return patch
