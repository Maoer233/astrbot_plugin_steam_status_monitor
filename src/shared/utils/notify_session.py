"""把群 UMO 解析为与单条消息无关的通知目标。"""

from __future__ import annotations

import re

_OPENID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_LEGACY_ONEBOT_RE = re.compile(r"-?[0-9]+_([0-9]*)\Z")
_QQ_OFFICIAL = {"qq_official", "qq_official_webhook"}
_ONEBOT = {"aiocqhttp", "onebot", "onebot_v11"}
_RESERVED_GROUP_IDS = {"default"}


def _numeric(text: str) -> bool:
    return text.isascii() and text.isdigit()


def is_valid_group_id(group_id) -> bool:
    text = str(group_id or "").strip()
    if not text or text.lower() in _RESERVED_GROUP_IDS:
        return False
    return _numeric(text) or bool(_OPENID_RE.fullmatch(text))


def _parse_group_id(session_id: str, adapter: str | None, group_id=None) -> str:
    if adapter in _ONEBOT:
        # OneBot v11 send_by_session 使用最后一段；仅 OneBot 可无条件这样做。
        tail = session_id.rsplit("_", 1)[-1]
        return tail if _numeric(tail) else ""
    if adapter is None and str(group_id or "") != session_id:
        # 未加载适配器（如启动时读取旧文件）：只回退到已知的数字组合格式。
        legacy = _LEGACY_ONEBOT_RE.fullmatch(session_id)
        if legacy:
            return legacy[1]
    # 官方群的 OpenID（包括全部下划线）就是完整 ID。
    return session_id


def extract_group_session_id(session, *, adapter=None, group_id=None) -> str:
    text = str(session or "").strip()
    parts = text.split(":", 2)
    session_id = (parts[2] if len(parts) == 3 else text).strip()
    return _parse_group_id(session_id, adapter, group_id)


def group_notification_target(session, *, adapter=None, group_id=None):
    text = str(session or "").strip()
    parts = text.split(":", 2)
    if len(parts) != 3 or not parts[0] or parts[1] != "GroupMessage":
        return None
    gid = _parse_group_id(parts[2].strip(), adapter, group_id)
    if is_valid_group_id(gid):
        return parts[0], gid
    return None


def is_sendable_group_session(session, *, adapter=None, group_id=None) -> bool:
    return group_notification_target(session, adapter=adapter, group_id=group_id) is not None


def notification_adapter(context, session):
    """使用 SDK 的实例元数据识别协议；UMO 第一段是实例 ID，不是协议名。"""
    platform_id = str(session or "").partition(":")[0]
    lookup = getattr(context, "get_platform_inst", None)
    if callable(lookup) and platform_id:
        platform = lookup(platform_id)
        if platform is not None:
            return platform.meta().name
    # 兼容未启动实例和用协议名作实例名的旧配置。
    return platform_id if platform_id in _QQ_OFFICIAL | _ONEBOT else None


def group_transport_block_reason(adapter, group_id):
    # AstrBot 4.29.4 / 4.30.3（WS、Webhook 共用）的主动发送会再次对
    # GroupMessage 无条件 rsplit('_', 1)。安全起见保持拦截，直到确认 SDK 已修复。
    if adapter in _QQ_OFFICIAL and "_" in group_id:
        return "qq_official_sdk_truncates_group_openid"
    return None


def build_group_notify_session(platform_id: str, group_id) -> str:
    gid = str(group_id).strip()
    if _numeric(gid):
        return f"{platform_id}:GroupMessage:0_{gid}"
    return f"{platform_id}:GroupMessage:{gid}"
