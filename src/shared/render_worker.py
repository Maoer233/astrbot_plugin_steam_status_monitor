"""Bounded CPU/image work shared by asynchronous renderers."""
from __future__ import annotations

import asyncio
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import copy_context
from threading import BoundedSemaphore, Event
from typing import Callable, ParamSpec, TypeVar

P = ParamSpec("P")
T = TypeVar("T")

RENDER_WORKERS = 2
RENDER_MAX_WAITING = 8


class RenderBusyError(RuntimeError):
    """All render threads and waiting slots are occupied; retry later."""


# 面向用户的统一提示：命令入口捕获 RenderBusyError 后回复，避免异常直接抛给框架。
RENDER_BUSY_HINT = "图片渲染繁忙，请稍后再试。"


class _RenderWorker:
    def __init__(self, max_workers: int, max_waiting: int) -> None:
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="steam-render")
        self._slots = BoundedSemaphore(max_workers + max_waiting)

    async def run(self, work: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> T:
        if not self._slots.acquire(blocking=False):
            raise RenderBusyError("Steam render queue is full")

        loop = asyncio.get_running_loop()
        result = loop.create_future()
        abandoned = Event()
        context = copy_context()

        def execute() -> T | None:
            # Keep abandoned entries in the admission budget until the executor
            # dequeues them; cancelling executor Futures could leave an unbounded
            # number of cancelled entries in its internal queue.
            if abandoned.is_set():
                return None
            return context.run(work, *args, **kwargs)

        def done(job: Future) -> None:
            self._slots.release()

            def deliver() -> None:
                if not result.done():
                    error = job.exception()
                    if error is None:
                        result.set_result(job.result())
                    else:
                        result.set_exception(error)

            try:
                loop.call_soon_threadsafe(deliver)
            except RuntimeError:
                # The plugin's event loop can close while a thread winds down.
                pass

        try:
            job = self._executor.submit(execute)
        except BaseException:
            self._slots.release()
            raise
        job.add_done_callback(done)
        try:
            return await result
        except asyncio.CancelledError:
            # No cooperative thread kill. Running work retains its slot until
            # done(); queued work will be skipped once a thread dequeues it.
            abandoned.set()
            raise


_worker = _RenderWorker(RENDER_WORKERS, RENDER_MAX_WAITING)


async def run_render(work: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> T:
    """Run synchronous image work off-loop or raise RenderBusyError at capacity."""
    return await _worker.run(work, *args, **kwargs)
