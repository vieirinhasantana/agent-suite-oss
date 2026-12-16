"""Keyed in-flight concurrency locks for serializing idempotent ledger operations."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager


class KeyedAsyncLock:
    """Serializes concurrent async coroutines sharing the same logical key."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, tuple[asyncio.Lock, int]] = {}

    @asynccontextmanager
    async def hold(self, key: str) -> AsyncIterator[None]:
        """Acquire and hold the async lock associated with key."""
        with self._guard:
            lock, waiters = self._locks.get(key, (asyncio.Lock(), 0))
            self._locks[key] = (lock, waiters + 1)
        try:
            async with lock:
                yield
        finally:
            with self._guard:
                cur_lock, cur_waiters = self._locks[key]
                if cur_waiters <= 1:
                    self._locks.pop(key, None)
                else:
                    self._locks[key] = (cur_lock, cur_waiters - 1)


class KeyedThreadLock:
    """Serializes concurrent threads sharing the same logical key."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, tuple[threading.RLock, int]] = {}

    @contextmanager
    def hold(self, key: str) -> Iterator[None]:
        """Acquire and hold the reentrant thread lock associated with key."""
        with self._guard:
            lock, waiters = self._locks.get(key, (threading.RLock(), 0))
            self._locks[key] = (lock, waiters + 1)
        try:
            with lock:
                yield
        finally:
            with self._guard:
                cur_lock, cur_waiters = self._locks[key]
                if cur_waiters <= 1:
                    self._locks.pop(key, None)
                else:
                    self._locks[key] = (cur_lock, cur_waiters - 1)
