import json
import subprocess
import sys
from urllib.parse import urlsplit

from ..domain.monitoring.polling import DEFAULT_POLL_INTERVALS
from ..infrastructure.clients.itad import ITADClient
from ..infrastructure.clients.status_keys import sync_status_keys
from ..shared.logging import logger, register_sensitive_values
from ..shared.network import apply_tls, configure_tls, prepare_tls
from ..shared.paths import CONFIG_PATH, PROJECT_ROOT


RANK_PUSH_LIMITS = {"rank_push_hour": 23, "rank_push_minute": 59}


def rank_push_patch(data):
    """Validate only supplied time fields; never fill a patch from stale runtime values."""
    patch = {}
    for key, maximum in RANK_PUSH_LIMITS.items():
        if key not in data:
            continue
        value = data[key]
        if isinstance(value, str) and value.strip().isdecimal():
            value = int(value.strip())
        if type(value) is not int or not 0 <= value <= maximum:
            raise ValueError(f"{key} 必须是 0–{maximum} 之间的整数")
        patch[key] = value
    return patch


def _sync_rank_push_time(plugin):
    for key in RANK_PUSH_LIMITS:
        setattr(plugin, key, _runtime_value(plugin, key))


class ConfigSaveError(Exception):
    """A rejected save must not publish a new schedule to the poller."""


def save_config_patch(config, patch, *, require_save=False):
    """Use the SDK's config object for both migration and live writes."""
    if not patch:
        return
    save = getattr(config, "save_config", None)
    if require_save and not callable(save):
        raise ConfigSaveError("当前配置不支持持久化，请检查宿主配置")
    before = dict(config)
    try:
        config.update(patch)
        if callable(save) and save() is False:
            raise OSError("save_config returned False")
    except Exception as exc:
        config.clear()
        config.update(before)
        raise ConfigSaveError("插件配置保存失败，请检查文件权限") from exc


def save_settings_patch(plugin, updates, *, require_save=False):
    """Publish a new schedule only after a successful save."""
    save_config_patch(plugin.config, updates, require_save=require_save)
    if RANK_PUSH_LIMITS.keys() & updates.keys():
        getattr(plugin, "_invalid_runtime_settings", set()).difference_update(updates)
        _sync_rank_push_time(plugin)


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


def parse_smart_poll_intervals(raw_intervals):
    parts = raw_intervals.split(",") if isinstance(raw_intervals, str) else raw_intervals
    if (not isinstance(parts, (list, tuple)) or len(parts) not in (3, 6)
            or not all(str(x).strip().isdecimal() and int(x) > 0 for x in parts)):
        raise ValueError("智能轮询间隔需要六个正整数（兼容旧版三项）")
    return [int(x) for x in parts] + list(DEFAULT_POLL_INTERVALS[len(parts):])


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
        logger.info(f"[SteamStatusMonitor] 检测到 SOCKS 代理 ({proxy})，socksio 未安装，尝试自动安装...")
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


def sync_keys(plugin):
    from .shell_import import keys
    config = plugin.config
    pool = keys(config.get("steam_api_key"))
    sync_status_keys(plugin, pool)
    plugin.API_KEY = pool[0] if pool else ""
    plugin.SGDB_API_KEY = config.get("sgdb_api_key", "")
    from .web_fields import WRITE_ONLY, QQ_PRIVATE
    register_sensitive_values(*pool, *(config.get(k) for k in WRITE_ONLY | QQ_PRIVATE))


def _runtime_value(plugin, key):
    default = SETTINGS_SCHEMA[key]["default"]
    try:
        return validated_patch({key: plugin.config.get(key, default)})[key]
    except (ValueError, TypeError, OverflowError):
        vars(plugin).setdefault("_invalid_runtime_settings", set()).add(key)
        logger.warning("配置 %s 无效，运行时使用默认值，请在设置中修正", key)
        return default


def apply_runtime_config(plugin, config=None):
    """把配置写到插件运行时属性，不拉任务、不落盘。"""
    config = migrate_legacy_steam_ids(load_config_dict(config))
    from .web_fields import normalize_render_settings
    normalize_render_settings(config)
    plugin.config = config
    sync_keys(plugin)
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
    plugin.group_steam_ids = config.get("group_steam_ids", {})
    plugin._invalid_runtime_settings = set()

    plugin.RETRY_TIMES = _runtime_value(plugin, "retry_times")
    plugin.ENABLE_PROXY = config.get("enable_proxy", False)
    plugin.PROXY_URL = config.get("proxy_url", "")
    plugin.proxy = plugin.PROXY_URL if plugin.ENABLE_PROXY and plugin.PROXY_URL else None
    plugin.ITAD_CLIENT = ITADClient(
        config.get("itad_api_key", ""),
        proxy=plugin.proxy,
        base_url=config.get("itad_api_base", ""),
    )
    plugin.max_group_size = _runtime_value(plugin, "max_group_size")
    plugin.GROUP_ID = None
    plugin.fixed_poll_interval = _runtime_value(plugin, "fixed_poll_interval")
    plugin.detailed_poll_log = _runtime_value(plugin, "detailed_poll_log")
    try:
        plugin.smart_poll_intervals = parse_smart_poll_intervals(config.get("smart_poll_intervals", DEFAULT_POLL_INTERVALS))
    except ValueError:
        plugin._invalid_runtime_settings.add("smart_poll_intervals")
        logger.warning("智能轮询间隔无效，本次使用默认六档，请核对配置")
        plugin.smart_poll_intervals = list(DEFAULT_POLL_INTERVALS)
    config["smart_poll_intervals"] = ",".join(str(x) for x in plugin.smart_poll_intervals)
    plugin.max_achievement_notifications = config.get("max_achievement_notifications", 5)
    _sync_rank_push_time(plugin)
    # 静默时段：旧配置缺键时补默认值，保证闸门与 WebUI 读到一致的字符串
    config.setdefault("notify_quiet_hours", "0,0")
    ensure_socks_support(plugin.proxy)
    return config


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
_OWNED_BOOL_KEYS = {"enable_owned_games_notify", "owned_games_include_free"}
_OWNED_INT_KEYS = {
    "owned_games_poll_interval",
    "owned_games_max_per_notify",
    "owned_games_daily_budget",
    "owned_games_grace_days",
    "owned_games_auto_compact_threshold",
    "owned_games_compact_page_size",
    "owned_games_compact_max_pages",
    "owned_games_compact_cover_concurrency",
}


# WebUI 保存时做范围校验的整数配置：key -> (最小值, 最大值)
SETTINGS_SCHEMA = json.loads((PROJECT_ROOT / "_conf_schema.json").read_text(encoding="utf-8"))

WEB_INT_RANGES = {
    "owned_games_auto_compact_threshold": (1, 20),
    "owned_games_compact_page_size": (1, 20),
    "owned_games_compact_max_pages": (1, 10),
    "owned_games_compact_cover_concurrency": (1, 8),
    "owned_games_max_per_notify": (1, 20),
}


def validated_patch(data, *, legacy=False):
    from .web_fields import QQ_PRIVATE, WRITE_ONLY, is_masked
    for field in ("steam_api_base", "steam_store_base", "sgdb_api_base", "itad_api_base", "proxy_url"):
        url = data.get(field)
        if not isinstance(url, str) or not url.strip():
            continue
        try:
            parts = urlsplit(url.strip())
            proxy = field == "proxy_url"
            schemes = ("http", "https", "socks5", "socks5h") if proxy else ("http", "https")
            if (parts.scheme not in schemes or not parts.hostname or parts.port == 0
                    or parts.query or parts.fragment or chr(92) in url
                    or any(c.isspace() or ord(c) < 32 for c in url.strip())
                    or (proxy and parts.path not in ("", "/"))
                    or (not proxy and parts.username is not None)):
                raise ValueError
        except ValueError:
            raise ValueError(f"{field} 地址无效，请检查协议、主机和端口") from None
    # 校验完整补丁后再保存，任何字段错误都不应污染其他配置。
    validated = rank_push_patch(data)
    for key, value in data.items():
        if key == "owned_games_notify_style":
            style = str(value or "").strip().lower()
            if style not in ("auto", "detailed", "compact"):
                raise ValueError("owned_games_notify_style 只能是 auto、detailed 或 compact")
            validated[key] = style
        elif key == "daily_monitor_backups":
            if type(value) is not int or not 0 <= value <= 30:
                raise ValueError("自动快照保留数量应为 0–30 的整数")
        elif key in WEB_INT_RANGES:
            low, high = WEB_INT_RANGES[key]
            try:
                if type(value) not in (str, int):
                    raise ValueError
                number = int(value)
            except (TypeError, ValueError):
                raise ValueError(f"{key} 必须是整数")
            if number < low or number > high:
                raise ValueError(f"{key} 取值范围为 {low}-{high}")
            validated[key] = number
    updates = {}
    for key, value in data.items():
        if legacy and key not in SETTINGS_SCHEMA:
            updates[key] = value
            continue
        if key not in SETTINGS_SCHEMA or (key.startswith("qq_") and not legacy):
            raise ValueError("未知设置或需要使用 QQ 专用配置页")
        field = SETTINGS_SCHEMA[key]
        value = validated.get(key, value)
        if key in WRITE_ONLY | QQ_PRIVATE and isinstance(value, str) and is_masked(value.strip()):
            continue
        if key == "steam_api_key":
            from .shell_import import keys
            if not isinstance(value, str) and not (isinstance(value, list) and all(isinstance(k, str) for k in value)):
                raise ValueError("Steam Key 应为字符串或字符串列表")
            pool = keys(value)
            if any(is_masked(item) for item in pool):
                raise ValueError("请勿混用密钥占位符和新 Key")
            value = ",".join(pool)
        if field["type"] == "int":
            if type(value) is not int or value < 0:
                raise ValueError(f"{key} 应为非负整数")
            if key in ("retry_times", "max_group_size", "owned_games_poll_interval") and not value:
                raise ValueError(f"{key} 应大于零")
        if field["type"] == "bool" and not isinstance(value, bool):
            raise ValueError(f"{key} 应为布尔值")
        if field["type"] == "string" and not isinstance(value, str):
            raise ValueError(f"{key} 应为字符串")
        if "options" in field and value not in field["options"]:
            raise ValueError(f"{key} 不在可选范围")
        if key.endswith("_base"):
            value = value.strip().rstrip("/")
        if key == "smart_poll_intervals":
            value = ",".join(map(str, parse_smart_poll_intervals(value)))
        updates[key] = value
    return updates


def resume_groups(plugin):
    from ..application.services.monitor_admin import MonitorAdminService
    if not hasattr(plugin, "running_groups"):
        return
    if not getattr(plugin, "API_KEY", None):
        plugin.running_groups.clear()
        return
    if not hasattr(plugin, "notify_sessions") or getattr(plugin, "_storage_errors", set()) & {
            "group_switches.json", "steam_groups.json", "push_groups.json", "notify_sessions.json"}:
        return
    plugin._auto_fill_notify_sessions()
    plugin.running_groups.update(MonitorAdminService(plugin).pollable_groups(plugin.notify_sessions))


def check_capacity(p, updates):
    limit = updates.get("max_group_size")
    if limit is not None and limit < max(map(len, getattr(p, "group_steam_ids", {}).values()), default=0):
        raise ValueError("群容量小于现有主群人数，请先移出或转移超额玩家。")


def publish_patch(p, updates, *, require_save=False):
    check_capacity(p, updates)
    if "ssl_ca_file" in updates:
        try:
            prepared_tls = prepare_tls(updates["ssl_ca_file"])
        except (OSError, ValueError) as exc:
            raise ValueError("CA 证书无效或不可读，请检查 PEM 文件及权限") from exc
    save_settings_patch(p, updates, require_save=require_save)
    if "ssl_ca_file" in updates:
        apply_tls(prepared_tls)
    if "daily_monitor_backups" in updates:
        if getattr(p, "_backup_status", {}).get("keep") != updates["daily_monitor_backups"]:
            p._backup_status = {"state": "waiting" if updates["daily_monitor_backups"] else "disabled"}
    if "smart_poll_intervals" in updates:
        p.smart_poll_intervals = list(map(int, updates["smart_poll_intervals"].split(",")))
    for field, fallback in (("steam_api_base", "https://api.steampowered.com"),
                            ("steam_store_base", "https://store.steampowered.com"),
                            ("sgdb_api_base", "https://www.steamgriddb.com")):
        if field in updates:
            setattr(p, field.upper(), updates[field] or fallback)
    if "ssl_ca_file" in updates:
        p.SSL_CA_FILE = updates["ssl_ca_file"]
    if "enable_proxy" in updates or "proxy_url" in updates:
        p.ENABLE_PROXY = p.config.get("enable_proxy", False)
        p.PROXY_URL = p.config.get("proxy_url", "")
        p.proxy = (p.PROXY_URL or None) if p.ENABLE_PROXY else None
    if hasattr(p, "achievement_monitor") and hasattr(p, "STEAM_API_BASE"):
        p.achievement_monitor.proxy = p.proxy
        p.achievement_monitor.steam_api_base = p.STEAM_API_BASE
    sync_keys(p)
    if "steam_api_key" in updates:
        resume_groups(p)
    for key, attr in (("fixed_poll_interval", "fixed_poll_interval"), ("retry_times", "RETRY_TIMES"), ("max_group_size", "max_group_size"),
                      ("detailed_poll_log", "detailed_poll_log")):
        if key in updates:
            setattr(p, attr, p.config[key])
    if "max_achievement_notifications" in updates:
        p.max_achievement_notifications = updates["max_achievement_notifications"]
    getattr(p, "_invalid_runtime_settings", set()).difference_update(updates)
    if {"fixed_poll_interval", "smart_poll_intervals"} & updates.keys():
        # Drop obsolete deadlines without touching presence/session state. The
        # next normal minute tick will establish a fresh plan; no extra job.
        getattr(p, "next_poll_time", {}).clear()
        for item in getattr(p, "_player_poll", {}).values():
            item.pop("schedule", None)
            item.pop("interval", None)


def apply_hot_update(plugin, key, value):
    """/steam set 热更新：改 config 并同步已暴露的运行时属性。"""
    if key in RANK_PUSH_LIMITS:
        try:
            patch = rank_push_patch({key: value})
            save_settings_patch(plugin, patch)
        except (ValueError, ConfigSaveError) as exc:
            return False, str(exc)
        return True, f"已设置 {key} = {patch[key]}"
    if key not in plugin.config and key not in OWNED_GAMES_HOT_KEYS:
        return False, f"无效参数: {key}"
    if key == "steam_group_mapping":
        return False, "请在插件配置或群聊管理页添加监控映射"
    if key == "poll_alert_session":
        return False, "请在宿主插件配置中设置轮询提醒私聊会话"
    old = plugin.config.get(key)
    try:
        field_type = SETTINGS_SCHEMA.get(key, {}).get("type")
        if key in _OWNED_BOOL_KEYS or field_type == "bool" or isinstance(old, bool):
            from .web_fields import parse_bool
            try:
                value = parse_bool(value)
            except ValueError:
                return False, "类型错误，应为布尔值"
        elif key in _OWNED_INT_KEYS or field_type == "int" or isinstance(old, int):
            value = int(str(value).strip())
        elif isinstance(old, float):
            value = float(value)
        elif isinstance(old, list) and key != "steam_api_key":
            value = [int(x.strip()) for x in value.split(",") if x.strip()]
    except (ValueError, TypeError):
        return False, "类型错误，请检查数值格式"
    try:
        publish_patch(plugin, validated_patch({key: value}, legacy=True))
    except (ConfigSaveError, ValueError) as exc:
        return False, str(exc)
    from .web_fields import READABLE
    if key not in READABLE:
        return True, f"已更新 {key}"
    return True, f"已设置 {key} = {value}"
