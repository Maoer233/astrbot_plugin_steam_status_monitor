"""QQ 官方机器人后台配置的默认值、清洗与校验。"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

from ...shared.config_policy import SECRET_MASK, is_masked, parse_bool

DEFAULT_QQ_MENU_COMMANDS = [
    {"command": "/steam help", "description": "查看 Steam 插件指令帮助"},
    {"command": "/steam list", "description": "查看本群玩家当前状态"},
    {"command": "/steam rank", "description": "查看本群今日时长排行"},
    {"command": "/steam rank 7", "description": "查看本群最近七天排行"},
    {"command": "/steam rank 30", "description": "查看本群最近三十天排行"},
]

QQ_OFFICIAL_DEFAULTS: dict[str, Any] = {
    "qq_official_enabled": False,
    "qq_official_appid": "",
    "qq_official_secret": "",
    "qq_official_callback_url": "",
    "qq_official_message_format": "plain",
    "qq_menu_enabled": False,
    "qq_menu_scope": "group",
    "qq_menu_group_openids": [],
    "qq_menu_commands": DEFAULT_QQ_MENU_COMMANDS,
}

_APPID_RE = re.compile(r"^[0-9]{5,20}$")
_OPENID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")


def mask_secret(secret: Any) -> str:
    return SECRET_MASK if secret else ""


def normalise_qq_official_settings(
    data: dict[str, Any],
    *,
    current_secret: str = "",
    current: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """按现有配置叠加局部更新；密钥用显式操作清空。"""
    if set(data) - set(QQ_OFFICIAL_DEFAULTS) - {"clear_secret", "clear_callback"}:
        raise ValueError("请求包含不支持的 QQ 配置项")
    prior = {key: (current or {}).get(key, default) for key, default in QQ_OFFICIAL_DEFAULTS.items()}
    prior["qq_official_secret"] = (current or {}).get("qq_official_secret", current_secret)
    clear_secret = parse_bool(data.get("clear_secret", False))
    clear_callback = parse_bool(data.get("clear_callback", False))
    data = {**prior, **data}
    result = dict(QQ_OFFICIAL_DEFAULTS)
    result["qq_official_enabled"] = parse_bool(data["qq_official_enabled"])
    result["qq_official_appid"] = str(data.get("qq_official_appid", "") or "").strip()

    raw_secret = data["qq_official_secret"]
    if not isinstance(raw_secret, str):
        raise ValueError("机器人密钥必须是文本")
    if clear_secret:
        result["qq_official_secret"] = ""
    elif is_masked(raw_secret) or not raw_secret.strip():
        result["qq_official_secret"] = prior["qq_official_secret"]
    else:
        result["qq_official_secret"] = raw_secret.strip()
    raw_callback = data["qq_official_callback_url"]
    if not isinstance(raw_callback, str):
        raise ValueError("回调地址必须是文本")
    if clear_callback:
        result["qq_official_callback_url"] = ""
    elif is_masked(raw_callback) or not raw_callback.strip():
        result["qq_official_callback_url"] = prior["qq_official_callback_url"]
    else:
        result["qq_official_callback_url"] = raw_callback.strip()
    result["qq_official_message_format"] = str(
        data.get("qq_official_message_format", "plain") or "plain"
    ).strip().lower()
    result["qq_menu_enabled"] = parse_bool(data["qq_menu_enabled"])
    result["qq_menu_scope"] = str(
        data.get("qq_menu_scope", "group") or "group"
    ).strip().lower()

    raw_openids = data.get("qq_menu_group_openids", [])
    if isinstance(raw_openids, str):
        values = re.split(r"[,\n]", raw_openids)
    elif isinstance(raw_openids, list):
        values = raw_openids
    else:
        raise ValueError("目标群 OpenID 必须是列表或逗号/换行分隔的文本")
    result["qq_menu_group_openids"] = list(
        dict.fromkeys(str(value).strip() for value in values if str(value).strip())
    )

    raw_commands = data.get("qq_menu_commands", DEFAULT_QQ_MENU_COMMANDS)
    if not isinstance(raw_commands, list):
        raise ValueError("菜单指令必须是列表")
    commands: list[dict[str, str]] = []
    seen_commands: set[str] = set()
    for item in raw_commands:
        if not isinstance(item, dict):
            raise ValueError("每个菜单项必须包含指令和说明")
        command = str(item.get("command", "") or "").strip()
        description = str(item.get("description", "") or "").strip()
        if not command and not description:
            continue
        if not command.startswith("/") or len(command) > 100:
            raise ValueError("菜单指令格式无效")
        if not description or len(description) > 100:
            raise ValueError("菜单指令说明格式无效")
        if command in seen_commands:
            raise ValueError("菜单指令不能重复")
        seen_commands.add(command)
        commands.append({"command": command, "description": description})
    if len(commands) > 20:
        raise ValueError("菜单指令最多配置 20 项")
    result["qq_menu_commands"] = commands

    appid = result["qq_official_appid"]
    secret = result["qq_official_secret"]
    if appid and not _APPID_RE.fullmatch(appid):
        raise ValueError("机器人 AppID 必须为 5 至 20 位数字")
    if secret and (len(secret) < 8 or len(secret) > 256 or any(ch.isspace() for ch in secret)):
        raise ValueError("机器人密钥必须为 8 至 256 个不含空白的字符")
    if result["qq_official_enabled"] and (not appid or not secret):
        raise ValueError("启用 QQ 官方机器人配置时必须填写 AppID 和密钥")

    callback_url = result["qq_official_callback_url"]
    if callback_url:
        try:
            parsed = urlparse(callback_url)
            if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.port == 0
                    or any(ch.isspace() or ord(ch) < 32 for ch in callback_url)):
                raise ValueError
        except ValueError:
            raise ValueError("回调地址必须是完整的 HTTP 或 HTTPS URL") from None
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("回调地址不能包含用户名或密码")

    if result["qq_official_message_format"] not in {"plain", "markdown"}:
        raise ValueError("消息格式只支持 plain 或 markdown")
    if result["qq_menu_scope"] not in {"group", "c2c"}:
        raise ValueError("指令面板场景只支持 group 或 c2c")
    for openid in result["qq_menu_group_openids"]:
        if not _OPENID_RE.fullmatch(openid):
            raise ValueError("群 OpenID 格式无效")

    return result
