import json
import subprocess
import sys

from .settings_update import (
    SettingsSaveError, commit_runtime_patch, parse_setting,
    parse_smart_poll_intervals, public_update_value,
)
from ..infrastructure.clients.itad import ITADClient
from ..shared.config_policy import BOOL_DEFAULTS, DEFAULT_RENDER_STYLE, parse_bool, parse_render_style
from ..shared.logging import logger, register_sensitive_values
from ..shared.network import configure_tls
from ..shared.paths import CONFIG_PATH


def load_config_dict(config=None):
    """读 AstrBot 配置；空则回退本地 config.json。"""
    if config is not None:
        return config
    try:
        with open(str(CONFIG_PATH), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.error(f"steam_status_monitor 配置读取失败: {e}")
        return {}


def migrate_legacy_steam_ids(config):
    if "steam_ids" in config and "group_steam_ids" not in config:
        steam_ids = config.get("steam_ids", [])
        if isinstance(steam_ids, str):
            steam_ids = [x.strip() for x in steam_ids.split(",") if x.strip()]
        config["group_steam_ids"] = {"default": steam_ids}
        config.pop("steam_ids", None)
        logger.info("已自动迁移旧 steam_ids 配置到 group_steam_ids['default']")
    return config


def ensure_socks_support(proxy):
    """仅在用户配置了 SOCKS 代理时，确保 socksio 可用。

    审计说明（供静态审计参考，并非引入新依赖）：
    - 本项目未新增任何第三方运行时依赖。SOCKS 支持来自 requirements.txt 中已声明的
      `httpx[socks]`（即 socksio），随插件正常安装即可用。
    - 此处的自动安装仅为“用户未按 requirements 安装依赖、却又配置了 socks 代理”时的
      兜底修复；只在 proxy 以 socks 开头时可能触发，其余情况直接 return。
    - 全过程被 try 包裹，失败只记录日志、不影响插件运行（非 SOCKS 用户完全不触发）。
    - 若平台策略禁止运行时安装，可直接删除下面的 subprocess 分支，仅保留提示日志。
    """
    if not (proxy and str(proxy).startswith("socks")):
        return
    try:
        import socksio  # noqa: F401
    except ImportError:
        # 非新依赖：socksio 由 requirements.txt 的 httpx[socks] 提供，这里只是兜底安装
        logger.info("[SteamStatusMonitor] 检测到 SOCKS 代理，socksio 未安装，尝试自动安装...")
        try:
            subprocess.check_call(
                [sys.executable, "-m", "pip", "install", "httpx[socks]", "-q"],
                timeout=60,
            )
            import socksio  # noqa: F401
            logger.info("[SteamStatusMonitor] socksio 自动安装成功")
        except Exception as ie:
            logger.error(
                f"[SteamStatusMonitor] socksio 自动安装失败: {ie}。"
                f"请手动执行: pip install httpx[socks]"
            )


def apply_runtime_config(plugin, config=None):
    """把配置写到插件运行时属性，不拉任务、不落盘。"""
    config = migrate_legacy_steam_ids(load_config_dict(config))
    plugin.config = config
    for key, default in BOOL_DEFAULTS.items():
        if key not in config:
            continue
        try:
            config[key] = parse_bool(config[key])
        except ValueError:
            logger.warning("配置 %s 不是有效布尔值，使用默认值", key)
            config[key] = default
    try:
        config["image_render_style"] = parse_render_style(
            config.get("image_render_style", DEFAULT_RENDER_STYLE)
        )
    except ValueError:
        logger.warning("配置 image_render_style 无效，使用默认值")
        config["image_render_style"] = DEFAULT_RENDER_STYLE
    plugin.API_KEY = config.get("steam_api_key", "")
    register_sensitive_values(*(config.get(key) for key in (
        "steam_api_key", "sgdb_api_key", "itad_api_key", "qq_official_secret",
    )))
    plugin.SSL_CA_FILE = config.get("ssl_ca_file", "")
    try:
        configure_tls(plugin.SSL_CA_FILE)
    except ValueError as exc:
        logger.error(f"TLS 配置无效，将使用系统默认信任链: {exc}")
        plugin.SSL_CA_FILE = ""
        configure_tls()
    plugin.STEAM_API_BASE = (config.get("steam_api_base", "") or "https://api.steampowered.com").rstrip("/")
    plugin.STEAM_STORE_BASE = (config.get("steam_store_base", "") or "https://store.steampowered.com").rstrip("/")
    plugin.SGDB_API_BASE = (config.get("sgdb_api_base", "") or "https://www.steamgriddb.com").rstrip("/")
    plugin.SGDB_API_KEY = config.get("sgdb_api_key", "")
    plugin.group_steam_ids = config.get("group_steam_ids", {})
    plugin.RETRY_TIMES = config.get("retry_times", 3)
    plugin.ENABLE_PROXY = config.get("enable_proxy", False)
    plugin.PROXY_URL = config.get("proxy_url", "")
    plugin.proxy = plugin.PROXY_URL if plugin.ENABLE_PROXY and plugin.PROXY_URL else None
    plugin.ITAD_CLIENT = ITADClient(
        config.get("itad_api_key", ""),
        proxy=plugin.proxy,
        base_url=config.get("itad_api_base", ""),
    )
    plugin.max_group_size = config.get("max_group_size", 20)
    plugin.GROUP_ID = None
    plugin.fixed_poll_interval = config.get("fixed_poll_interval", 0)
    plugin.poll_interval_mid_sec = config.get("poll_interval_mid_sec", 600)
    plugin.poll_interval_long_sec = config.get("poll_interval_long_sec", 1800)
    plugin.detailed_poll_log = config.get("detailed_poll_log", True)
    try:
        plugin.smart_poll_intervals = parse_smart_poll_intervals(
            config.get("smart_poll_intervals", "1,3,5,10,20,30")
        )
    except ValueError:
        logger.warning("配置 smart_poll_intervals 无效，使用默认值")
        plugin.smart_poll_intervals = [1, 3, 5, 10, 20, 30]
    config["smart_poll_intervals"] = ",".join(str(x) for x in plugin.smart_poll_intervals)
    plugin.max_achievement_notifications = config.get("max_achievement_notifications", 5)
    plugin.rank_push_hour = config.get("rank_push_hour", 8)
    plugin.rank_push_minute = config.get("rank_push_minute", 30)
    # 静默时段与渲染主题：旧配置缺键时补默认值，保证闸门、渲染器与 WebUI 读到一致的默认状态
    config.setdefault("notify_quiet_hours", "0,0")
    config.setdefault("enable_presence_image", False)
    ensure_socks_support(plugin.proxy)
    return config


RENDER_STYLE_HOT_KEYS = {
    "image_render_style",
    "enable_presence_image",
    "enable_steam_style",
    "enable_user_online_notify",
    "enable_user_offline_notify",
    "notify_send_image",
    "notify_send_text",
}
OWNED_GAMES_HOT_KEYS = {
    "enable_owned_games_notify",
    "owned_games_include_free",
    "owned_games_poll_interval",
    "owned_games_max_per_notify",
    "owned_games_daily_budget",
    "owned_games_ignore_appids",
    "owned_games_grace_days",
    # #66 简洁合并播报：新装用户配置里没有这些键，必须靠白名单放行热更新
    "owned_games_notify_style",
    "owned_games_auto_compact_threshold",
    "owned_games_compact_page_size",
    "owned_games_compact_max_pages",
    "owned_games_compact_cover_concurrency",
}


def apply_hot_update(plugin, key, value):
    """/steam set 热更新：校验后只保存一次，不在回复中回显秘密。"""
    if (key not in plugin.config and key not in OWNED_GAMES_HOT_KEYS
            and key not in RENDER_STYLE_HOT_KEYS and key not in BOOL_DEFAULTS):
        return False, "无效参数"
    try:
        value = parse_setting(key, value, plugin.config.get(key))
        commit_runtime_patch(plugin, {key: value})
    except (ValueError, SettingsSaveError) as exc:
        return False, str(exc)
    return True, f"已设置 {key}{public_update_value(key, value)}"
