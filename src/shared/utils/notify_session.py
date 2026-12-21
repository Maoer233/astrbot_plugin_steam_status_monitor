"""QQ 群通知会话校验。

AstrBot aiocqhttp 主动推送时会把 GroupMessage 的 session_id 按下划线拆出最后一段，
并要求它是纯数字群号。空群号会被补成 `platform:GroupMessage:0_`，拆完就是空字符串，
触发 `无法发送消息：缺少有效的数字 session_id()`。

QQ 官方机器人群标识是 OpenID（字母数字及 `_`/`-`），会话格式为
`platform:GroupMessage:<group_openid>`，不能再按下划线拆，也不能要求末段必须是数字。
"""

from __future__ import annotations

import re
import sys
import time

_OPENID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_RESERVED_GROUP_IDS = {"default"}


def is_valid_group_id(group_id) -> bool:
    text = str(group_id or "").strip()
    if not text or text.lower() in _RESERVED_GROUP_IDS:
        return False
    if text.isascii() and text.isdigit():
        return True
    return bool(_OPENID_RE.fullmatch(text))


_ONEBOT = {"aiocqhttp", "onebot", "onebot_v11"}
_QQ_OFFICIAL = {"qq_official", "qqofficial", "qq_official_webhook"}


def notification_adapter(context, session):
    """The UMO starts with an instance id, which need not identify the protocol."""
    pid = str(session or "").partition(":")[0]
    lookup = getattr(context, "get_platform_inst", None)
    if pid and callable(lookup):
        try:
            instance = lookup(pid)
            name = instance.meta().name if instance is not None else None
            if isinstance(name, str) and name:
                return name.lower()
        except (AttributeError, KeyError, TypeError, RuntimeError):
            pass
    return pid.lower() if pid.lower() in _ONEBOT | _QQ_OFFICIAL else None


def group_transport_block_reason(adapter, group_id):
    # AstrBot 4.29.4 through 4.30.5 can truncate these IDs after plugin validation.
    # Only allow SDK implementations verified to preserve the complete OpenID.
    version = getattr(sys.modules.get("astrbot.core.config.default"), "VERSION", None)
    if adapter in _QQ_OFFICIAL and "_" in group_id and version not in ("4.24.2", "4.27.5"):
        return "qq_official_sdk_truncates_group_openid"
    return None


def extract_group_session_id(session, *, adapter=None, group_id=None) -> str:
    text = str(session or "").strip()
    if not text:
        return ""
    parts = text.split(":", 2)
    session_id = parts[2] if len(parts) == 3 else text
    session_id = session_id.strip()
    if not session_id:
        return ""
    if adapter in _ONEBOT:
        tail = session_id.rsplit("_", 1)[-1]
        return tail if tail.isascii() and tail.isdigit() else ""
    if adapter is None and group_id != session_id:
        legacy = re.fullmatch(r"-?[0-9]+_([0-9]*)", session_id)
        if legacy:
            return legacy[1]
    return session_id


def session_group(plugin, session):
    return extract_group_session_id(
        session, adapter=notification_adapter(getattr(plugin, "context", None), session)
    )


def group_notification_target(session, *, adapter=None, group_id=None):
    parts = str(session or "").strip().split(":", 2)
    if len(parts) != 3 or not parts[0].strip() or parts[1] != "GroupMessage":
        return None
    gid = extract_group_session_id(session, adapter=adapter, group_id=group_id)
    if is_valid_group_id(gid):
        return parts[0].strip(), gid
    return None


def parse_group_target(plugin, raw):
    """A bare ID or an instance-bound UMO, shared by migration and WebUI."""
    text = str(raw or "").strip()
    if ":" not in text:
        return text, ""
    adapter = notification_adapter(getattr(plugin, "context", None), text)
    target = group_notification_target(text, adapter=adapter)
    return (target[1], text) if target else ("", "")


def is_sendable_group_session(session, *, adapter=None, group_id=None) -> bool:
    return group_notification_target(session, adapter=adapter, group_id=group_id) is not None


def bound_group_platform(session, group_id: str, *, adapter=None) -> str:
    """仅对可发送且确实指向该群的会话返回绑定账号。"""
    target = group_notification_target(session, adapter=adapter, group_id=group_id)
    return target[0] if target and target[1] == group_id else ""


def delivery_block_reason(plugin, session, group_id):
    adapter = notification_adapter(getattr(plugin, "context", None), session)
    if not bound_group_platform(session, group_id, adapter=adapter):
        return "invalid_session"
    return group_transport_block_reason(adapter, group_id)


def build_group_notify_session(platform_id: str, group_id, *, adapter=None) -> str:
    gid = str(group_id).strip()
    if gid.isascii() and gid.isdigit() and adapter not in _QQ_OFFICIAL:
        return f"{platform_id}:GroupMessage:0_{gid}"
    return f"{platform_id}:GroupMessage:{gid}"


def compatible_session(gid, current, session):
    if not session:
        return True
    pid = bound_group_platform(session, gid)
    return bool(pid and (not current or pid == bound_group_platform(current, gid)))


def accepts_binding(plugin, gid, session):
    """No implicit account changes; OneBot's message prefix may vary on the same account."""
    if session:
        adapter = notification_adapter(getattr(plugin, "context", None), session)
        if not bound_group_platform(session, gid, adapter=adapter):
            return False
    return compatible_session(gid, (getattr(plugin, "notify_sessions", None) or {}).get(gid), session)


BINDING_CONFLICT = "群聊与投递账号不匹配，请核对原绑定和当前机器人账号。"


async def send_group_message(plugin, session, chain):
    """False means no matching platform. None remains valid for legacy SDKs."""
    adapter = notification_adapter(getattr(plugin, "context", None), session)
    gid = extract_group_session_id(session, adapter=adapter)

    def record(code):
        plugin._last_delivery = {"at": int(time.time()), "result": code}

    if group_transport_block_reason(adapter, gid):
        record("blocked")
        return False
    try:
        sent = await plugin.context.send_message(session, chain)
    except Exception:
        record("failed")
        raise
    record("rejected" if sent is False else "submitted")
    return sent is not False
