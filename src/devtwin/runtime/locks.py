"""Distributed and in-process keyed locks for thread and resource serialization.

Implementations:
* ``MemoryLockProvider`` — in-process per-key ``asyncio.Lock`` with reference-counted eviction so
  unlocked keys do not accumulate unboundedly.
* ``PostgresLockProvider`` — session-level Postgres advisory locks (``pg_advisory_lock`` /
  ``pg_advisory_unlock``) keyed by a 64-bit blake2b hash on an ``AsyncConnectionPool``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from typing import Any


def advisory_lock_id(key: str) -> int:
    """Hash an arbitrary string key to a signed 64-bit integer for Postgres advisory locks."""
    digest = hashlib.blake2b(key.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, byteorder="big", signed=True)


class LockProvider(ABC):
    name: str = ""

    @abstractmethod
    def acquire(self, key: str) -> contextlib.AbstractAsyncContextManager[None]:
        """Acquire an exclusive lock for ``key``."""


class MemoryLockProvider(LockProvider):
    """In-process keyed async lock that evicts unlocked entries once no waiters remain."""

    name = "memory"

    def __init__(self, settings: dict[str, Any] | None = None, **_kwargs: Any) -> None:
        self.settings = settings or {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._refs: dict[str, int] = {}

    @contextlib.asynccontextmanager
    async def acquire(self, key: str) -> AsyncIterator[None]:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        self._refs[key] = self._refs.get(key, 0) + 1
        try:
            async with lock:
                yield
        finally:
            remaining = self._refs.get(key, 1) - 1
            if remaining <= 0:
                self._refs.pop(key, None)
                if not lock.locked():
                    self._locks.pop(key, None)
            else:
                self._refs[key] = remaining

    def __len__(self) -> int:
        return len(self._locks)


class PostgresLockProvider(LockProvider):
    """Cross-process keyed lock backed by Postgres session-level advisory locks."""

    name = "postgres"

    def __init__(self, pool: Any = None, settings: dict[str, Any] | None = None, **_kwargs: Any) -> None:
        self.pool = pool
        self.settings = settings or {}

    @contextlib.asynccontextmanager
    async def acquire(self, key: str) -> AsyncIterator[None]:
        if self.pool is None:
            raise RuntimeError("PostgresLockProvider requires an AsyncConnectionPool")
        lock_id = advisory_lock_id(key)
        async with self.pool.connection() as conn:
            await conn.execute("SELECT pg_advisory_lock(%s)", (lock_id,))
            try:
                yield
            finally:
                await conn.execute("SELECT pg_advisory_unlock(%s)", (lock_id,))
