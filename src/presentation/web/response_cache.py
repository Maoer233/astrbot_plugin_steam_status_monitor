import asyncio
from collections import OrderedDict


class AsyncTTLCache:
    """进程内 TTL 缓存，并合并相同键的并发计算。"""

    def __init__(self, capacity=64):
        self._capacity = max(1, capacity)
        self._values = OrderedDict()
        self._inflight = {}
        self._lock = asyncio.Lock()
        self._expiry = None

    def _expire(self):
        # One timer per cache, including idle periods with no subsequent GET.
        self._expiry = None
        loop = asyncio.get_running_loop()
        now = loop.time()
        for key, (until, _) in list(self._values.items()):
            if until <= now:
                self._values.pop(key, None)
        if self._values:
            self._expiry = loop.call_at(min(v[0] for v in self._values.values()), self._expire)

    async def get_or_create(self, key, ttl, factory):
        loop = asyncio.get_running_loop()
        async with self._lock:
            now = loop.time()
            cached = self._values.get(key)
            if cached and cached[0] > now:
                self._values.move_to_end(key)
                return cached[1]

            task = self._inflight.get(key)
            if task is None:
                task = asyncio.create_task(factory())
                self._inflight[key] = task
                task.add_done_callback(
                    lambda completed, cache_key=key: asyncio.create_task(
                        self._complete(cache_key, completed, ttl)
                    )
                )

        return await asyncio.shield(task)

    async def _complete(self, key, task, ttl):
        async with self._lock:
            if self._inflight.get(key) is not task:
                return
            self._inflight.pop(key, None)
            if ttl > 0 and not task.cancelled() and task.exception() is None:
                while len(self._values) >= self._capacity:
                    self._values.popitem(last=False)
                loop = asyncio.get_running_loop()
                expires = loop.time() + ttl
                self._values[key] = (expires, task.result())
                if self._expiry is None or expires < self._expiry.when():
                    if self._expiry is not None:
                        self._expiry.cancel()
                    self._expiry = loop.call_at(expires, self._expire)

    def invalidate(self, *names):
        targets = set(names)
        # 旧请求仍可完成，但新请求不复用它，_complete 的身份检查会阻止旧结果回填。
        for entries in (self._values, self._inflight):
            for key in list(entries):
                if not targets or (isinstance(key, tuple) and key and key[0] in targets):
                    del entries[key]
