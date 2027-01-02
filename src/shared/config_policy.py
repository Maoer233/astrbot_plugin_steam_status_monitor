"""主题和通知配置的共享解析，不依赖 AstrBot 或绘图库。"""

STYLE_GLASS = "glass"
STYLE_CLASSIC = "classic"
VALID_RENDER_STYLES = (STYLE_GLASS, STYLE_CLASSIC)
# 默认使用经典原版主题；毛玻璃主题需要用户显式切换（/steam style glass 或 WebUI）。
DEFAULT_RENDER_STYLE = STYLE_CLASSIC

# 与配置 schema 的默认值保持一致；旧配置可能存了字符串布尔值。
BOOL_DEFAULTS = {
    "detailed_poll_log": True,
    "enable_achievement_poll": True,
    "enable_presence_image": False,
    "enable_steam_style": False,
    "enable_game_start_notify": True,
    "enable_game_end_notify": True,
    "enable_network_fluctuation_notify": True,
    "enable_user_online_notify": False,
    "enable_user_offline_notify": False,
    "notify_send_image": True,
    "rank_push_enabled": True,
    "notify_send_text": True,
    "enable_proxy": False,
    "font_download_enabled": True,
    "qq_official_enabled": False,
    "qq_menu_enabled": False,
    "enable_owned_games_notify": False,
    "owned_games_include_free": True,
}

_TRUE_WORDS = {"1", "true", "on", "yes", "开启", "启用"}
_FALSE_WORDS = {"0", "false", "off", "no", "关闭", "禁用"}
SECRET_MASK = "******"


def parse_bool(value):
    if isinstance(value, bool):
        return value
    token = str(value).strip().lower()
    if token in _TRUE_WORDS:
        return True
    if token in _FALSE_WORDS:
        return False
    raise ValueError("类型错误，应为布尔值（true/false）")


def config_bool(config, key):
    default = BOOL_DEFAULTS[key]
    try:
        return parse_bool((config or {}).get(key, default))
    except ValueError:
        return default


def parse_render_style(value):
    style = value.strip().lower() if isinstance(value, str) else ""
    if style not in VALID_RENDER_STYLES:
        raise ValueError("image_render_style 仅支持 glass 或 classic")
    return style


def normalize_render_style(value, default=DEFAULT_RENDER_STYLE):
    try:
        return parse_render_style(value)
    except ValueError:
        return default if default in VALID_RENDER_STYLES else DEFAULT_RENDER_STYLE


def resolve_render_style(config, fallback=DEFAULT_RENDER_STYLE):
    return normalize_render_style((config or {}).get("image_render_style"), fallback)


def resolve_plugin_style(config, override=None):
    return normalize_render_style(override, resolve_render_style(config))


def presence_channels(config):
    """返回 (文字, 图片)，上线／下线方向和静默另行判断。"""
    return config_bool(config, "notify_send_text"), (
        resolve_render_style(config) == STYLE_GLASS
        and config_bool(config, "notify_send_image")
        and config_bool(config, "enable_presence_image")
    )


def should_render_presence_image(config):
    return presence_channels(config)[1]


def presence_channel_label(config):
    return {
        (True, True): "图文",
        (False, True): "仅图",
        (True, False): "仅文",
        (False, False): "不推送",
    }[presence_channels(config)]


def is_masked(value):
    # 兼容旧页面手中的带尾缀掩码，但读取时不再生成这种掩码。
    return isinstance(value, str) and value.startswith(SECRET_MASK)
