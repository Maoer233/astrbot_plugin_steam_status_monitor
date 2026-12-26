"""状态查询与辅助请求共享的内存调度。Key 只留在原配置池中，快照按当前序号展示。"""
from dataclasses import dataclass, field
from hashlib import sha256
from math import ceil
from secrets import token_hex
from time import monotonic, time


PROBE_INTERVAL = 5
KEY_PROBE_INTERVAL = 60


@dataclass
class StatusKeyState:
    elapsed_ms: float = 0
    last_success_at: int = 0
    auxiliary: dict = field(default_factory=dict)
    auxiliary_busy: int = 0
    auxiliary_limits: int = 0
    auxiliary_error: str = ""
    requests: int = 0
    successes: int = 0
    failures: int = 0
    rate_limits: int = 0
    cancelled: int = 0
    streak: int = 0
    last_error: str = ""
    cooldown_until: float = 0
    probe_after: float = 0

    @property
    def in_flight(self):
        return self.auxiliary_busy + self.requests - self.successes - self.failures - self.cancelled

    def available(self, now):
        # 冷却到期后只允许一个探测请求；普通查询仍可并发。
        return now >= self.cooldown_until and not (self.cooldown_until and self.in_flight)

    def succeed(self, failures_at_start):
        self.last_success_at = int(time())
        self.successes += 1
        # 并发的旧请求晚到时，不解除另一个请求刚触发的冷却。
        if self.failures == failures_at_start and self.cooldown_until <= monotonic():
            self.streak = 0
            self.last_error = ""
            self.cooldown_until = 0

    def cool(self, cooldown):
        if cooldown:
            self.cooldown_until = max(self.cooldown_until, monotonic() + max(1, cooldown))

    def fail(self, reason, cooldown):
        self.failures += 1
        self.streak += 1
        self.last_error = reason
        if reason == "rate_limited":
            self.rate_limits += 1
        self.cool(cooldown)

    def snapshot(self, number, now):
        complete = self.successes + self.failures
        remaining = max(0, ceil(self.cooldown_until - now))
        if remaining:
            health = "cooling"
        elif self.streak:
            health = "degraded"
        else:
            health = "healthy" if self.successes else "unknown"
        return {
            "success_percent": round(self.successes * 100 / complete, 1) if complete else None,
            "average_ms": round(self.elapsed_ms / complete) if complete else None,
            "last_success_at": self.last_success_at or None,
            "number": number, "health": health, "cooldown_seconds": remaining,
            "requests": self.requests, "successes": self.successes, "failures": self.failures,
            "rate_limits": self.rate_limits, "cancelled": self.cancelled, "in_flight": self.in_flight,
            "consecutive_failures": self.streak, "last_error": self.last_error,
        }


def sync_status_keys(owner, pool):
    """按原值迁移状态，不按位置继承；在途请求仍指向原状态对象。"""
    previous = getattr(owner, "steam_api_keys", None) or []
    now = monotonic()
    # Keep only state for requests still in flight or subject to a deadline, not removed secrets.
    retired = {k: v for k, v in getattr(owner, "_retired_key_states", {}).items()
               if v.in_flight or max(v.cooldown_until, v.probe_after) > now}
    retained = dict(zip(previous, getattr(owner, "_status_keys", ())))
    for key, state in retained.items():
        if key not in pool and (state.in_flight or max(state.cooldown_until, state.probe_after) > now):
            retired[sha256(key.encode()).digest()] = state
    if previous != pool or not hasattr(owner, "steam_key_cursor"):
        owner.steam_key_cursor = 0
    if previous != pool or not hasattr(owner, "_status_key_revision"):
        owner._status_key_revision = token_hex(12)
    owner.steam_api_keys = pool
    owner._status_keys = [retained.get(key) or retired.pop(sha256(key.encode()).digest(), None)
                          or StatusKeyState() for key in pool]
    owner._retired_key_states = retired


def status_keys(owner):
    if not hasattr(owner, "_status_keys"):
        # 兼容仅设置 API_KEY 的旧客户端。
        key = getattr(owner, "API_KEY", "")
        sync_status_keys(owner, getattr(owner, "steam_api_keys", None) or ([key] if key else []))
    return owner._status_keys


def available_index(owner):
    states = status_keys(owner)
    now = monotonic()
    probing = getattr(owner, "_status_probe", None)
    for offset in range(len(states)):
        index = (owner.steam_key_cursor + offset) % len(states)
        if states[index] is not probing and states[index].available(now):
            return index
    return None


def take_index(owner):
    index = available_index(owner)
    if index is not None:
        owner.steam_key_cursor = (index + 1) % len(owner.steam_api_keys)
    return index


def unavailable_reason(owner):
    """仅在没有可选 Key 时调用；管理检测占用不等于整池冷却。"""
    states = status_keys(owner)
    if not states:
        return "no_key"
    now = monotonic()
    return "all_cooling" if all(s.cooldown_until > now for s in states) else "key_busy"


def status_key_stats(owner):
    now = monotonic()
    return [state.snapshot(i, now) for i, state in enumerate(status_keys(owner), 1)]


def _probe_wait(owner, state, now):
    until = max(state.cooldown_until, state.probe_after, getattr(owner, "_status_probe_after", 0))
    return max(0, ceil(until - now))


def status_key_report(owner):
    rows = status_key_stats(owner)
    now = monotonic()
    for state, row in zip(status_keys(owner), rows):
        row["probe_wait_seconds"] = _probe_wait(owner, state, now)
        if state.auxiliary:
            row["auxiliary"] = dict(state.auxiliary)
            row["auxiliary_limits"] = state.auxiliary_limits
            row["auxiliary_error"] = state.auxiliary_error
    return {
        "revision": owner._status_key_revision,
        "keys": rows,
        "probe_busy": getattr(owner, "_status_probe", None) is not None,
        "probe_enabled": getattr(owner, "RETRY_TIMES", 3) > 0,
    }


async def probe_status_key(owner, number, revision):
    """按当前序号检测一次。占位与预算扣除之间不让出事件循环。"""
    states = status_keys(owner)
    if revision != owner._status_key_revision:
        return "changed"
    if type(number) is not int or not 1 <= number <= len(states):
        return "missing"
    if getattr(owner, "RETRY_TIMES", 3) <= 0:
        return "disabled"
    state = states[number - 1]
    if getattr(owner, "_status_probe", None) is not None or state.in_flight:
        return "busy"
    now = monotonic()
    if _probe_wait(owner, state, now):
        return "waiting"
    owner._status_probe = state
    owner._status_probe_after = now + PROBE_INTERVAL
    state.probe_after = now + KEY_PROBE_INTERVAL
    failures = state.failures
    try:
        players = await owner._fetch_status_players("0", 1, probe=(number - 1, revision))
        if revision != owner._status_key_revision:
            return "changed"
        if players is not None:
            return "ok"
        return state.last_error if state.failures > failures else "network"
    finally:
        owner._status_probe = None
