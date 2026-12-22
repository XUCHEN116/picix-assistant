"""进程内异步缓存：单飞合并（single-flight）+ 过期先行返回（SWR）+ 失效代际防回写。"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

log = logging.getLogger("picix.cache")


@dataclass
class _Entry:
    value: Any
    updated_at: float
    ttl: float


class ResponseCache:
    """面向只读上游接口的轻量进程内 SWR 缓存。"""

    def __init__(self) -> None:
        self._entries: dict[str, _Entry] = {}
        self._inflight: dict[str, asyncio.Task[Any]] = {}
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._epochs: dict[str, int] = {}
        self._global_epoch: int = 0

    def _epoch_for(self, key: str) -> tuple[int, int]:
        return (self._global_epoch, self._epochs.get(key, 0))

    def peek(self, key: str) -> tuple[Any, bool]:
        entry = self._entries.get(key)
        if entry is None:
            return None, False
        fresh = (time.monotonic() - entry.updated_at) < entry.ttl
        return entry.value, fresh

    def set(self, key: str, value: Any, ttl: float) -> None:
        self._entries[key] = _Entry(value=value, updated_at=time.monotonic(), ttl=ttl)

    def set_stale(self, key: str, value: Any, ttl: float) -> None:
        """植入冷启动持久化快照（立即可用，但视为过期以触发后台实时刷新）。"""
        self._entries[key] = _Entry(value=value, updated_at=time.monotonic() - max(ttl, 1.0) - 1.0, ttl=ttl)

    def invalidate(self, *keys: str) -> None:
        for key in keys:
            self._entries.pop(key, None)
            self._inflight.pop(key, None)
            self._epochs[key] = self._epochs.get(key, 0) + 1

    def clear(self) -> None:
        self._entries.clear()
        self._inflight.clear()
        self._global_epoch += 1

    def _start_singleflight(
        self,
        key: str,
        ttl: float,
        fetcher: Callable[[], Awaitable[Any]],
        should_cache: Callable[[Any], bool],
    ) -> asyncio.Task[Any]:
        existing = self._inflight.get(key)
        if existing is not None and not existing.done():
            return existing
        epoch = self._epoch_for(key)

        async def _run() -> Any:
            try:
                value = await fetcher()
                if self._epoch_for(key) == epoch and should_cache(value):
                    self.set(key, value, ttl)
                return value
            finally:
                if self._inflight.get(key) is task:
                    self._inflight.pop(key, None)

        task = asyncio.create_task(_run())
        self._inflight[key] = task
        self._bg_tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._bg_tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    log.debug("单飞刷新任务失败 key=%s: %r", key, exc)

        task.add_done_callback(_done)
        return task

    def _spawn_background(
        self,
        key: str,
        ttl: float,
        fetcher: Callable[[], Awaitable[Any]],
        should_cache: Callable[[Any], bool],
    ) -> None:
        self._start_singleflight(key, ttl, fetcher, should_cache)

    async def get_or_fetch(
        self,
        key: str,
        ttl: float,
        fetcher: Callable[[], Awaitable[Any]],
        *,
        force: bool = False,
        allow_stale: bool = True,
        should_cache: Callable[[Any], bool] | None = None,
    ) -> tuple[Any, str]:
        """返回 (value, source)，source 为 'cache' | 'stale' | 'live'。"""
        predicate = should_cache or (lambda _: True)
        if not force:
            val, fresh = self.peek(key)
            if fresh:
                return val, "cache"
            if val is not None and allow_stale:
                self._spawn_background(key, ttl, fetcher, predicate)
                return val, "stale"
        task = self._start_singleflight(key, ttl, fetcher, predicate)
        return await asyncio.shield(task), "live"

    async def close(self) -> None:
        tasks = list(self._bg_tasks | set(self._inflight.values()))
        self._bg_tasks.clear()
        self._inflight.clear()
        for t in tasks:
            if not t.done():
                t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
