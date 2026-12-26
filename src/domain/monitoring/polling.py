from dataclasses import dataclass, field
from typing import Optional, Sequence, Tuple


DEFAULT_POLL_INTERVALS = (1, 3, 5, 10, 20, 30)


_BATCH_REASONS = frozenset({
    "no_key", "disabled", "all_cooling", "key_busy", "rate_limited", "auth",
    "http", "network", "invalid_response", "missing_players",
})


@dataclass
class PollRound:
    """一次共享轮询的汇总，不保留玩家、群、响应内容或异常对象。"""

    source: str
    started_at: float
    requested: int
    received: int = 0
    processing_errors: int = 0
    processed: int = 0
    finished_at: Optional[float] = None
    reasons: set = field(default_factory=set)
    stage: str = "fetch"

    def observe_batch(self, ids, statuses):
        self.received = sum(bool(statuses.get(sid)) for sid in ids)
        if self.received < self.requested:
            self.reasons.update(_BATCH_REASONS.intersection(getattr(statuses, "failure_reasons", ())))
            if not self.reasons:
                self.reasons.add("missing_players")
        self.stage = "process"

    def snapshot(self):
        reasons = set(self.reasons)
        if self.processing_errors:
            reasons.add("process")
        if "cancelled" in reasons:
            outcome = "cancelled"
        elif not reasons:
            outcome = "success"
        else:
            outcome = "partial" if self.processed else "failed"
        return {
            "source": self.source, "started_at": self.started_at, "finished_at": self.finished_at,
            "requested": self.requested, "received": self.received, "processed": self.processed,
            "processing_errors": self.processing_errors, "outcome": outcome, "reasons": sorted(reasons),
        }


def next_poll_deadline(now, seconds, fixed, intervals):
    # The global ticker wakes at minute boundaries. Fixed delays must never be shortened.
    if fixed > 0:
        return ((now + seconds + 59) // 60) * 60
    minutes = max(1, (seconds + 59) // 60)
    if minutes in list(intervals or DEFAULT_POLL_INTERVALS)[1:]:
        return (now // (minutes * 60) + 1) * minutes * 60
    return (now // 60 + minutes) * 60


def calculate_poll_schedule(
    *,
    now: int,
    gameid: Optional[str],
    personastate: object,
    lastlogoff: object,
    fixed_interval: int,
    intervals: Optional[Sequence[int]] = None,
) -> Tuple[int, str]:
    """根据玩家状态计算下一次轮询间隔。

    该函数只处理轮询策略，不依赖 AstrBot、Steam 客户端或插件实例，
    便于独立测试及未来复用。
    """
    configured = list(intervals or DEFAULT_POLL_INTERVALS)
    if len(configured) != 6:
        configured = list(DEFAULT_POLL_INTERVALS)

    if fixed_interval and fixed_interval > 0:
        label = (
            f"固定{fixed_interval // 60 if fixed_interval % 60 == 0 else fixed_interval}"
            f"{'分钟' if fixed_interval % 60 == 0 else '秒'}轮询"
        )
        return fixed_interval, label

    if gameid:
        level = 0
    elif personastate and int(personastate) > 0:
        level = 1
    elif lastlogoff:
        minutes_ago = (now - int(lastlogoff)) / 60
        if minutes_ago <= 12:
            level = 1
        elif minutes_ago <= 180:
            level = 2
        elif minutes_ago <= 1440:
            level = 3
        elif minutes_ago <= 2880:
            level = 4
        else:
            level = 5
    else:
        level = 5

    minutes = configured[level]
    return minutes * 60, f"{minutes}分钟轮询"
