"""在线状态（presence）判定：与游戏会话状态机正交，只看 Steam 快照本身。

Steam 隐身（invisible）通常表现为 personastate=0，无法和真正离线区分；
在游戏中则以游戏状态为准，视为在线。缺失或无效的状态不是离线。
"""

from dataclasses import dataclass
from typing import Any, Mapping, Optional

# 180 秒是确认下限，不是发送时限；必须等待截止时或之后发起的有效查询。
PRESENCE_OFFLINE_DEBOUNCE_SECONDS = 180
# 超过该时长没有有效离线观测，放弃待定（包括跨重启的旧待定）。
PRESENCE_PENDING_MAX_STALE_SECONDS = 900


@dataclass(frozen=True)
class PresenceEvent:
    """一次在线状态转换；kind 取 "online" 或 "offline"。"""

    kind: str


def normalize_personastate(value: Any) -> Optional[int]:
    """Accept Steam's 0–6 enum; missing, malformed and out-of-range values stay unknown."""
    if type(value) is int and 0 <= value <= 6:
        return value
    return None


def presence_gameid(value: Any) -> Optional[str]:
    # Steam uses strings for game IDs. Also accept integer IDs from old snapshots.
    if type(value) is int and value > 0:
        return str(value)
    if isinstance(value, str) and value.strip() not in ("", "0"):
        return value.strip()
    return None


def is_online(snapshot: Optional[Mapping[str, Any]]) -> Optional[bool]:
    """True for online, False for explicitly offline, None for unknown."""
    if not isinstance(snapshot, Mapping):
        return None
    if presence_gameid(snapshot.get("gameid")) is not None:
        return True
    state = normalize_personastate(snapshot.get("personastate"))
    return None if state is None else state > 0


def presence_transition(previous: Optional[Mapping[str, Any]], current: Mapping[str, Any]) -> Optional[PresenceEvent]:
    """Only two differing known observations form a transition."""
    was_online = is_online(previous)
    currently_online = is_online(current)
    if was_online is None or currently_online is None or was_online == currently_online:
        return None
    return PresenceEvent("online" if currently_online else "offline")
