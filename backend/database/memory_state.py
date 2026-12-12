"""Native process-local state storage shared by desktop and Android.

All values live in ordinary Python dictionaries, sets, and asyncio locks. The
store is intentionally volatile: PostgreSQL remains authoritative for account
and filesystem metadata, while transient jobs and progress disappear on restart.
"""

from __future__ import annotations

import asyncio
from time import time
from typing import Mapping


class StateLockError(RuntimeError):
    """Local lock acquisition or ownership failure."""


class StateLockNotOwnedError(StateLockError):
    """The caller does not own the local lock."""


class _StateLock:
    """Async context manager for one referenced process-local keyed lock."""

    def __init__(
        self,
        owner: "ProcessMemory",
        key: str,
        lock: asyncio.Lock,
        blocking_timeout: float | None = None,
    ) -> None:
        self._owner = owner
        self._key = key
        self._lock = lock
        self._blocking_timeout = blocking_timeout
        self._acquired = False
        self._released_handle = False

    async def acquire(self, blocking: bool = True, blocking_timeout: float | None = None, **kwargs: object) -> bool:
        del kwargs
        if self._released_handle:
            raise StateLockError("Lock handle is already released")
        timeout = self._blocking_timeout if blocking_timeout is None else blocking_timeout
        try:
            if not blocking:
                if self._lock.locked():
                    return False
                await self._lock.acquire()
            elif timeout is None:
                await self._lock.acquire()
            else:
                await asyncio.wait_for(self._lock.acquire(), timeout=max(0.0, float(timeout)))
        except asyncio.TimeoutError:
            await self._drop_handle()
            return False
        except BaseException:
            await self._drop_handle()
            raise
        self._acquired = True
        return True

    async def release(self) -> None:
        if not self._acquired:
            raise StateLockNotOwnedError("Cannot release an unowned lock")
        self._acquired = False
        self._lock.release()
        await self._drop_handle()

    async def _drop_handle(self) -> None:
        if self._released_handle:
            return
        self._released_handle = True
        await self._owner._release_lock_handle(self._key, self._lock)

    async def __aenter__(self) -> "_StateLock":
        if not await self.acquire():
            raise StateLockError("Could not acquire lock before blocking timeout")
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.release()

    def __del__(self) -> None:
        if self._released_handle:
            return
        self._released_handle = True
        self._owner._release_lock_handle_nowait(self._key, self._lock)


class ProcessMemory:
    """Typed, TTL-aware process memory for application records and collections."""

    def __init__(self) -> None:
        self._values: dict[str, object] = {}
        self._expires_at: dict[str, float] = {}
        self._guard = asyncio.Lock()
        self._locks: dict[str, asyncio.Lock] = {}
        self._lock_handles: dict[str, int] = {}
        self._closed = False
        self._cleanup_task: asyncio.Task[None] | None = None
        self._cleanup_interval = 30.0

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("Process memory is closed")

    def _value(self, key: str) -> object | None:
        name = str(key)
        expiry = self._expires_at.get(name)
        if expiry is not None and expiry <= time():
            self._values.pop(name, None)
            self._expires_at.pop(name, None)
            return None
        return self._values.get(name)

    @staticmethod
    def _expiry(ttl_seconds: int | float | None) -> float | None:
        return time() + float(ttl_seconds) if ttl_seconds is not None else None

    async def initialize(self) -> None:
        """Start periodic cleanup for expired values and unused keyed locks."""
        self._ensure_open()
        if self._cleanup_task is None or self._cleanup_task.done():
            self._cleanup_task = asyncio.create_task(
                self._cleanup_loop(),
                name="storelimitless-process-memory-cleanup",
            )

    async def ping(self) -> bool:
        async with self._guard:
            self._ensure_open()
            return True

    async def _sweep_expired_locked(self, now: float, limit: int = 256) -> int:
        """Remove at most a bounded number of expired records."""
        if limit <= 0:
            return 0
        removed = 0
        # Iterate over a bounded snapshot so deleting an expired entry cannot
        # invalidate the dictionary iterator. Only the requested batch is
        # copied, keeping cleanup work and temporary memory bounded.
        candidates = list(self._expires_at.items())[:limit]
        for key, expiry in candidates:
            if expiry > now:
                continue
            self._values.pop(key, None)
            self._expires_at.pop(key, None)
            removed += 1
        return removed

    async def _cleanup_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(self._cleanup_interval)
                async with self._guard:
                    if self._closed:
                        return
                    await self._sweep_expired_locked(time(), limit=256)
        except asyncio.CancelledError:
            raise




    async def aclose(self) -> None:
        """Stop expiry cleanup and release volatile state; safe to call repeatedly."""
        task = self._cleanup_task
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            finally:
                if self._cleanup_task is task:
                    self._cleanup_task = None
        async with self._guard:
            if self._closed:
                return
            self._closed = True
            self._values.clear()
            self._expires_at.clear()
            self._locks.clear()
            self._lock_handles.clear()

    async def get_value(self, key: str) -> str | None:
        async with self._guard:
            self._ensure_open()
            value = self._value(key)
            if value is None:
                return None
            if not isinstance(value, str):
                raise TypeError("Stored value is not a string")
            return value

    async def set_value(self, key: str, value: object, *, ttl_seconds: int | float | None = None) -> bool:
        async with self._guard:
            self._ensure_open()
            name = str(key)
            self._values[name] = str(value)
            expiry = self._expiry(ttl_seconds)
            if expiry is None:
                self._expires_at.pop(name, None)
            else:
                self._expires_at[name] = expiry
            return True

    async def delete(self, *keys: str) -> int:
        async with self._guard:
            self._ensure_open()
            removed = 0
            for key in keys:
                name = str(key)
                self._value(name)
                if name in self._values:
                    self._values.pop(name, None)
                    removed += 1
                self._expires_at.pop(name, None)
            return removed

    async def contains_key(self, *keys: str) -> int:
        async with self._guard:
            self._ensure_open()
            return sum(1 for key in keys if self._value(str(key)) is not None)

    async def set_expiry(self, key: str, ttl_seconds: int | float) -> bool:
        async with self._guard:
            self._ensure_open()
            name = str(key)
            if self._value(name) is None:
                return False
            self._expires_at[name] = self._expiry(ttl_seconds) or time()
            return True

    def _mapping(self, key: str, *, create: bool = False) -> dict[str, str] | None:
        value = self._value(key)
        if value is None and create:
            value = {}
            self._values[str(key)] = value
        if value is None:
            return None
        if not isinstance(value, dict) or any(not isinstance(field, str) for field in value):
            raise TypeError("Stored value is not a string-keyed mapping")
        return value

    async def get_mapping(self, key: str) -> dict[str, str]:
        async with self._guard:
            self._ensure_open()
            return dict(self._mapping(key) or {})

    async def get_mappings(self, keys: tuple[str, ...] | list[str]) -> dict[str, dict[str, str]]:
        names = tuple(dict.fromkeys(str(key) for key in keys))
        async with self._guard:
            self._ensure_open()
            return {name: dict(self._mapping(name) or {}) for name in names}

    async def get_field(self, key: str, field: str) -> str | None:
        async with self._guard:
            self._ensure_open()
            mapping = self._mapping(key)
            return mapping.get(str(field)) if mapping is not None else None

    async def set_mapping(
        self,
        key: str,
        field: str | None = None,
        value: object | None = None,
        *,
        mapping: Mapping[str, object] | None = None,
    ) -> int:
        entries = {str(name): str(item) for name, item in (mapping or {}).items()}
        if field is not None:
            if value is None:
                raise TypeError("A value is required when a field is supplied")
            entries[str(field)] = str(value)
        if not entries:
            return 0
        async with self._guard:
            self._ensure_open()
            target = self._mapping(key, create=True)
            assert target is not None
            added = sum(1 for name in entries if name not in target)
            target.update(entries)
            return added

    async def replace_mappings(self, mappings: Mapping[str, Mapping[str, object]]) -> None:
        """Atomically replace selected mapping records while preserving unrelated values."""
        async with self._guard:
            self._ensure_open()
            for key, mapping in mappings.items():
                name = str(key)
                if not mapping:
                    self._values.pop(name, None)
                    self._expires_at.pop(name, None)
                    continue
                self._values[name] = {str(field): str(value) for field, value in mapping.items()}
                self._expires_at.pop(name, None)

    async def remove_fields(self, key: str, *fields: str) -> int:
        async with self._guard:
            self._ensure_open()
            mapping = self._mapping(key)
            if mapping is None:
                return 0
            removed = sum(1 for field in fields if mapping.pop(str(field), None) is not None)
            if not mapping:
                self._values.pop(str(key), None)
                self._expires_at.pop(str(key), None)
            return removed

    async def contains_field(self, key: str, field: str) -> bool:
        async with self._guard:
            self._ensure_open()
            mapping = self._mapping(key)
            return mapping is not None and str(field) in mapping

    def _members(self, key: str, *, create: bool = False) -> set[str] | None:
        value = self._value(key)
        if value is None and create:
            value = set()
            self._values[str(key)] = value
        if value is None:
            return None
        if not isinstance(value, set):
            raise TypeError("Stored value is not a set")
        return value

    async def get_members(self, key: str) -> set[str]:
        async with self._guard:
            self._ensure_open()
            return set(self._members(key) or set())

    async def add_members(self, key: str, *values: str) -> int:
        async with self._guard:
            self._ensure_open()
            members = self._members(key, create=True)
            assert members is not None
            before = len(members)
            members.update(str(value) for value in values)
            return len(members) - before

    async def remove_members(self, key: str, *values: str) -> int:
        async with self._guard:
            self._ensure_open()
            members = self._members(key)
            if members is None:
                return 0
            removed = 0
            for value in values:
                member = str(value)
                if member in members:
                    members.remove(member)
                    removed += 1
            if not members:
                self._values.pop(str(key), None)
                self._expires_at.pop(str(key), None)
            return removed

    def lock(self, key: str, timeout: float | None = None, blocking_timeout: float | None = None, **kwargs: object) -> _StateLock:
        """Return a lock handle tracked until its holder/waiter releases it."""
        del timeout, kwargs
        name = str(key)
        lock = self._locks.setdefault(name, asyncio.Lock())
        self._lock_handles[name] = self._lock_handles.get(name, 0) + 1
        return _StateLock(self, name, lock, blocking_timeout)

    async def _release_lock_handle(self, key: str, lock: asyncio.Lock) -> None:
        async with self._guard:
            self._release_lock_handle_locked(key, lock)

    def _release_lock_handle_locked(self, key: str, lock: asyncio.Lock) -> None:
        if self._locks.get(key) is not lock:
            return
        references = self._lock_handles.get(key, 0) - 1
        if references <= 0:
            self._lock_handles.pop(key, None)
            if not lock.locked():
                self._locks.pop(key, None)
        else:
            self._lock_handles[key] = references

    def _release_lock_handle_nowait(self, key: str, lock: asyncio.Lock) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if loop.is_closed():
            return

        async def release() -> None:
            await self._release_lock_handle(key, lock)

        loop.create_task(release(), name="storelimitless-release-lock-handle")

