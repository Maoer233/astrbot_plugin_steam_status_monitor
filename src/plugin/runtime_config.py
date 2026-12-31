import json
import os
from urllib.parse import urlsplit

from ..domain.monitoring.polling import DEFAULT_POLL_INTERVALS
from ..infrastructure.clients.itad import ITADClient
from ..infrastructure.clients.status_keys import sync_status_keys
from ..shared.config_policy import (
    BOOL_DEFAULTS, DEFAULT_RENDER_STYLE, config_bool, parse_bool, parse_render_style,
)
from ..shared.logging import logger, register_sensitive_values
from ..shared.network import apply_tls, configure_tls, prepare_tls
from ..shared.paths import CONFIG_PATH, PROJECT_ROOT
from .settings_update import SettingsSaveError, parse_setting, public_update_value


# PR74 的多 Key 池与 main 的发布版设置边界共用一个失败类型：
# 调用方（WebAdminAPI / commands / maintenance）无论从哪一侧导入都能捕获保存失败。
ConfigSaveError = SettingsSaveError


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


def save_config_patch(config, patch, *, require_save=False):
    """Persist one validated patch through the host config object.

    A refused save (``False``) is a failure just like an exception: memory is
    rolled back to the previous values for the touched keys and
    :class:`ConfigSaveError` is raised, so callers never publish runtime state
    that was not written to disk.  The SDK config object is reused (not
    replaced) so its save machinery and existing references stay valid.
    """
    if not patch:
        return
    save = getattr(config, "save_config", None)
    if not callable(save) and require_save:
        raise ConfigSaveError("当前配置不支持持久化，请检查宿主配置")
    missing = object()
    before = {key: config[key] if key in config else missing for key in patch}
    try:
        # 内存中的配置始终随补丁更新（无 save_config 的纯 dict 只在内存生效）；
        # 只有 require_save=True 时才要求可持久化。
        config.update(patch)
        if callable(save) and save() is False:
            raise OSError("save_config returned False")
    except Exception as exc:
        for key, value in before.items():
            if value is missing:
                config.pop(key, None)
            else:
                config[key] = value
        logger.warning("配置保存失败：%s", type(exc).__name__)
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
    """解析智能轮询间隔：六个正整数，旧版三项会补齐为六档默认档位。"""
    parts = raw_intervals.split(",") if isinstance(raw_intervals, str) else raw_intervals
    if (not isinstance(parts, (list, tuple)) or len(parts) not in (3, 6)
            or not all(str(x).strip().isdecimal() and int(x) > 0 for x in parts)):
        raise ValueError("智能轮询间隔需要六个正整数（兼容旧版三项）")
    return [int(x) for x in parts] + list(DEFAULT_POLL_INTERVALS[len(parts):])


# main 把间隔解析收口到了 settings_update；PR74 在 runtime_config 里补了
# “旧三项补齐六档”的规则。两份同名实现会让 WebUI（settings_update）和
# 指令热更新（runtime_config）算出不同的规范值，这里让发布版入口复用同一规则。
from . import settings_update as _settings_update  # noqa: E402

_settings_update.parse_smart_poll_intervals = parse_smart_poll_intervals


def ensure_socks_support(proxy):
    """仅在用户配置了 SOCKS 代理且缺少 socksio 时给出手动安装提示。

    安全边界（供静态审计参考）：
    - 不调用 pip / 不联网下载 / 不修改运行环境；V3.1.10 引入的运行时
      ``subprocess...pip install httpx[socks]`` 自动安装分支已彻底移除。
    - socksio 来自 requirements.txt 中已声明的 ``httpx[socks]``，由用户正常安装插件时安装；
      缺失时这里只记录一条 ``pip install httpx[socks]`` 的手动安装提示。
    - 缺 socksio 且启用 socks 代理时，httpx 创建客户端会抛 ImportError（“Using SOCKS proxy,
      but the 'socksio' package is not installed”），Steam 轮询/封面/价格等网络请求会失败；
      未启用 SOCKS 代理、或已按 requirements 安装的用户不受影响。
    """
    if not (proxy and str(proxy).startswith("socks")):
        return
    try:
        import socksio  # noqa: F401
    except ImportError:
        logger.warning(
            "[SteamStatusMonitor] 已启用 SOCKS 代理但缺少 socksio；"
            "请手动在 AstrBot 使用的 Python 环境执行: pip install httpx[socks]。"
            "安装前 SOCKS 网络请求会失败（插件不会自动安装依赖）"
        )


def sync_keys(plugin):
    """把配置里的 Key 池同步到运行时（多 Key 轮询状态、首批 Key、敏感值登记）。"""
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


def _apply_superpower_config(plugin, config):
    """应用超能力词条设置（默认全年龄健康词条），并执行旧安装的过渡继承。

    缺键 / 空值 / 非法值 → ``all_ages``（assets/abilities_all_ages.txt，健康词条）。
    ``legacy`` 只有用户显式选择、或旧安装升级继承（见下方）才生效；``custom`` 为空回退全年龄。
    """
    _inherit_old_superpower_wordlist(plugin, config)
    from ..presentation.renderers.superpower import (
        DEFAULT_WORDLIST, normalize_custom_words, normalize_wordlist,
    )
    mode = normalize_wordlist(config.get("superpower_wordlist", DEFAULT_WORDLIST))
    try:
        custom = normalize_custom_words(config.get("superpower_custom_words", ""))
    except ValueError:
        logger.warning("自定义超能力词条无效（为空以外的格式/数量问题），已回退全年龄词条")
        custom = ""
    config["superpower_wordlist"] = mode
    config["superpower_custom_words"] = custom
    picker = getattr(plugin, "superpower", None)
    if picker is not None and hasattr(picker, "configure"):
        picker.configure(wordlist=mode, custom_words=custom)


def _inherit_old_superpower_wordlist(plugin, config):
    """V5.0.3 老用户升级过渡：旧安装的旧版 assets/abilities.txt → 继续使用旧版词条。

    新安装的包内只有 assets/abilities_all_ages.txt，没有 assets/abilities.txt，因此保持
    默认 all_ages。旧版用户升级时旧 abilities.txt 仍留在原处（新包不占该路径、不覆盖），
    这里把它复制到插件数据目录作为本地 legacy 词条，并自动将词条来源设为 legacy。
    过渡只执行一次（数据目录写标记），之后用户改回全年龄也不会被重置。
    """
    data_dir = getattr(plugin, "data_dir", None)
    if not data_dir:
        return
    from ..infrastructure.clients.legacy_wordlist import (
        adopt_legacy_installation, inherit_marker_path, old_installation_wordlist,
    )
    from ..presentation.renderers.superpower import normalize_wordlist
    marker = inherit_marker_path(data_dir)
    if os.path.exists(marker):
        return
    inherited = adopt_legacy_installation(data_dir)
    if inherited and normalize_wordlist(config.get("superpower_wordlist")) == "all_ages":
        # 老用户此前一直使用旧版词条（旧版默认），升级后自动沿用。
        try:
            save_config_patch(config, {"superpower_wordlist": "legacy"})
        except ConfigSaveError:
            logger.warning("旧版词条过渡设置的持久化失败，本次仍按 legacy 使用")
        config["superpower_wordlist"] = "legacy"
    if inherited or old_installation_wordlist() is None:
        try:
            with open(marker, "w", encoding="utf-8") as stream:
                stream.write("1\n")
        except OSError:
            logger.warning("写入旧版词条过渡标记失败，下次启动将重试")


def apply_runtime_config(plugin, config=None):
    """把配置写到插件运行时属性，不拉任务、不落盘。"""
    config = migrate_legacy_steam_ids(load_config_dict(config))
    from .web_fields import normalize_render_settings
    normalize_render_settings(config)
    plugin.config = config
    # main 的发布版规范化：旧配置里的字符串布尔/主题写回标准值，WebUI 与渲染器一致。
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
    plugin._invalid_runtime_settings = set()
    # 超能力词条：默认 all_ages（全年龄健康词条），空值/旧配置缺键同样回退该默认。
    _apply_superpower_config(plugin, config)
    # PR74：多 Key 池、SGDB Key、敏感值登记统一从配置同步。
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

    plugin.RETRY_TIMES = _runtime_value(plugin, "retry_times")
    plugin.ENABLE_PROXY = config_bool(config, "enable_proxy")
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
        plugin.smart_poll_intervals = parse_smart_poll_intervals(
            config.get("smart_poll_intervals", DEFAULT_POLL_INTERVALS)
        )
    except ValueError:
        plugin._invalid_runtime_settings.add("smart_poll_intervals")
        logger.warning("智能轮询间隔无效，本次使用默认六档，请核对配置")
        plugin.smart_poll_intervals = list(DEFAULT_POLL_INTERVALS)
    config["smart_poll_intervals"] = ",".join(str(x) for x in plugin.smart_poll_intervals)
    plugin.max_achievement_notifications = config.get("max_achievement_notifications", 5)
    _sync_rank_push_time(plugin)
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
    """Validate side conditions, persist once, then publish runtime attributes.

    PR74 的 WebUI/指令热更新流水线（容量校验、CA 预检、多 Key 池、调度失效）
    与 main 的发布版提交边界（保存失败回滚、API_KEY/SGDB_KEY/敏感值/监控客户端同步）
    在这里合流；保存失败时不会发布任何运行时属性。
    """
    check_capacity(p, updates)
    if "ssl_ca_file" in updates:
        try:
            prepared_tls = prepare_tls(updates["ssl_ca_file"])
        except (OSError, ValueError) as exc:
            raise ValueError("CA 证书无效或不可读，请检查 PEM 文件及权限") from exc
    save_settings_patch(p, updates, require_save=require_save)
    # ── 自此处起补丁已落盘：只发布运行时属性 ──
    if "ssl_ca_file" in updates:
        apply_tls(prepared_tls)
        p.SSL_CA_FILE = updates["ssl_ca_file"]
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
    if "enable_proxy" in updates or "proxy_url" in updates:
        p.ENABLE_PROXY = config_bool(p.config, "enable_proxy")
        p.PROXY_URL = p.config.get("proxy_url", "") or ""
        p.proxy = (p.PROXY_URL or None) if p.ENABLE_PROXY else None
        ensure_socks_support(p.proxy)
    if hasattr(p, "achievement_monitor") and hasattr(p, "STEAM_API_BASE"):
        p.achievement_monitor.proxy = p.proxy
        p.achievement_monitor.steam_api_base = p.STEAM_API_BASE
    sync_keys(p)
    if hasattr(p, "achievement_monitor") and hasattr(p, "API_KEY"):
        p.achievement_monitor.api_key = p.API_KEY
    if "steam_api_key" in updates:
        resume_groups(p)
    if "steam_ids" in updates:
        p.STEAM_IDS = p.config.get("steam_ids")
    if "notify_group_id" in updates:
        p.GROUP_ID = p.config.get("notify_group_id")
    for key, attr in (("fixed_poll_interval", "fixed_poll_interval"), ("retry_times", "RETRY_TIMES"), ("max_group_size", "max_group_size"),
                      ("detailed_poll_log", "detailed_poll_log")):
        if key in updates:
            setattr(p, attr, p.config[key])
    if "max_achievement_notifications" in updates:
        p.max_achievement_notifications = updates["max_achievement_notifications"]
    if {"superpower_custom_words", "superpower_wordlist"} & updates.keys():
        _apply_superpower_config(p, p.config)
    getattr(p, "_invalid_runtime_settings", set()).difference_update(updates)
    if {"fixed_poll_interval", "smart_poll_intervals"} & updates.keys():
        # Drop obsolete deadlines without touching presence/session state. The
        # next normal minute tick will establish a fresh plan; no extra job.
        getattr(p, "next_poll_time", {}).clear()
        for item in getattr(p, "_player_poll", {}).values():
            item.pop("schedule", None)
            item.pop("interval", None)


def commit_runtime_patch(plugin, patch, *, require_save=False):
    """main 的发布版提交入口（settings_update.commit_runtime_patch 的超集）。

    合并后统一走 :func:`publish_patch`：除 main 原有的保存/回滚/基础属性发布外，
    还负责多 Key 池同步、Key 变更后的群恢复、容量校验与调度失效。
    """
    publish_patch(plugin, patch, require_save=require_save)


def _hot_value(key, value, old):
    """把聊天指令里的字符串规整为配置存储的类型与规范形式。

    发布版 ``settings_update.parse_setting`` 是已知字段（布尔、主题、枚举、整数区间、
    文本/URL、静默时段等）的权威解析；仅由 PR74 的 schema 声明的字段（监控/备份等）
    再按 ``_conf_schema.json`` 的类型回退转换。
    """
    normalized = parse_setting(key, value, old)
    if key == "smart_poll_intervals":
        return ",".join(str(x) for x in parse_smart_poll_intervals(normalized))
    field = SETTINGS_SCHEMA.get(key, {})
    field_type = field.get("type")
    if key in _OWNED_BOOL_KEYS or field_type == "bool" or isinstance(old, bool):
        try:
            return parse_bool(normalized)
        except ValueError:
            raise ValueError("类型错误，应为布尔值") from None
    if key in _OWNED_INT_KEYS or field_type == "int" or isinstance(old, int):
        try:
            return int(str(normalized).strip())
        except (ValueError, TypeError):
            raise ValueError("类型错误，请检查数值格式") from None
    if isinstance(old, float):
        try:
            return float(normalized)
        except (ValueError, TypeError):
            raise ValueError("类型错误，请检查数值格式") from None
    if isinstance(old, list) and key != "steam_api_key" and isinstance(normalized, str):
        try:
            return [int(x.strip()) for x in normalized.split(",") if x.strip()]
        except ValueError:
            raise ValueError("类型错误，请检查数值格式") from None
    return normalized


def apply_hot_update(plugin, key, value):
    """/steam set 热更新：校验后只保存一次，并同步运行时属性，不在回复中回显秘密。"""
    if key in RANK_PUSH_LIMITS:
        try:
            patch = rank_push_patch({key: value})
            save_settings_patch(plugin, patch)
        except (ValueError, ConfigSaveError) as exc:
            return False, str(exc)
        return True, f"已设置 {key} = {patch[key]}"
    if (key not in plugin.config and key not in OWNED_GAMES_HOT_KEYS
            and key not in RENDER_STYLE_HOT_KEYS and key not in BOOL_DEFAULTS):
        return False, "无效参数"
    if key == "steam_group_mapping":
        return False, "请在插件配置或群聊管理页添加监控映射"
    if key == "poll_alert_session":
        return False, "请在宿主插件配置中设置轮询提醒私聊会话"
    old = plugin.config.get(key)
    try:
        value = _hot_value(key, value, old)
        publish_patch(plugin, validated_patch({key: value}, legacy=True))
    except (ConfigSaveError, ValueError, TypeError) as exc:
        return False, str(exc)
    from .web_fields import READABLE
    suffix = public_update_value(key, value)
    if suffix or key in READABLE:
        return True, f"已设置 {key}{suffix}"
    return True, f"已更新 {key}"
