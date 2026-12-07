"""Process-local in-memory state store shared by desktop and Android backends.

The state client keeps cache and operational state in ordinary Python data structures. PostgreSQL
remains authoritative for account and filesystem metadata; transient upload state is discarded whenever the backend process stops.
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
    """Async lock wrapper compatible with the async state client lock usage in this app."""

    def __init__(self, lock: asyncio.Lock, blocking_timeout: float | None = None) -> None:
        self._lock = lock
        self._blocking_timeout = blocking_timeout
        self._acquired = False

    async def acquire(self, blocking: bool = True, blocking_timeout: float | None = None, **kwargs: object) -> bool:
        del kwargs
        timeout = self._blocking_timeout if blocking_timeout is None else blocking_timeout
        if not blocking:
            if self._lock.locked():
                return False
            await self._lock.acquire()
            self._acquired = True
            return True

        if timeout is None:
            await self._lock.acquire()
        else:
            try:
                await asyncio.wait_for(self._lock.acquire(), timeout=max(0.0, float(timeout)))
            except asyncio.TimeoutError:
                return False
        self._acquired = True
        return True

    async def release(self) -> None:
        if not self._acquired:
            raise StateLockNotOwnedError("Cannot release an unowned lock")
        self._acquired = False
        self._lock.release()

    async def __aenter__(self) -> "_StateLock":
        if not await self.acquire():
            raise StateLockError("Could not acquire lock before blocking timeout")
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.release()


class _StateTransaction:
    """Small in-memory transaction for grouped metadata collection updates."""

    def __init__(self, client: "MemoryStateClient", transaction: bool) -> None:
        self._client = client
        self.transaction = transaction
        self._commands: list[tuple[str, tuple[object, ...], dict[str, object]]] = []

    def hash_get_all(self, name: str) -> "_StateTransaction":
        self._commands.append(("hash_get_all", (name,), {}))
        return self

    def delete(self, *names: str) -> "_StateTransaction":
        self._commands.append(("delete", names, {}))
        return self

    def hash_set(
        self,
        name: str,
        key: str | None = None,
        value: object | None = None,
        mapping: Mapping[str, object] | None = None,
        items: list[object] | None = None,
    ) -> "_StateTransaction":
        self._commands.append(("hash_set", (name,), {
            "key": key,
            "value": value,
            "mapping": mapping,
            "items": items,
        }))
        return self

    async def execute(self) -> list[object]:
        commands, self._commands = self._commands, []
        return await self._client._execute_transaction(commands)


class MemoryStateClient:
    """Native Python state client used by every StoreLimitless backend."""

    def __init__(self) -> None:
        self._data: dict[str, dict[str, object]] = {}
        self._guard = asyncio.Lock()
        self._locks: dict[str, asyncio.Lock] = {}
        self._closed = False
        self._cleanup_task: asyncio.Task[None] | None = None
        self._cleanup_interval = 30.0

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("In-memory state adapter is closed")

    def _entry(self, name: str) -> dict[str, object] | None:
        key = str(name)
        entry = self._data.get(key)
        expires_at = entry.get("expires_at") if entry is not None else None
        if expires_at is not None and float(expires_at) <= time():
            self._data.pop(key, None)
            return None
        return entry

    def _ensure_type(self, name: str, kind: str) -> dict[str, object]:
        entry = self._entry(name)
        if entry is not None:
            if entry["kind"] != kind:
                raise TypeError("Invalid state value type")
            return entry
        value: object
        if kind == "hash":
            value = {}
        elif kind == "set":
            value = set()
        else:
            value = ""
        entry = {"kind": kind, "value": value, "expires_at": None}
        self._data[str(name)] = entry
        return entry

    @staticmethod
    def _expiry(ttl_seconds: int | float | None) -> float | None:
        return time() + float(ttl_seconds) if ttl_seconds is not None else None

    def _delete_unlocked(self, names: tuple[object, ...]) -> int:
        deleted = 0
        for name in names:
            key = str(name)
            self._entry(key)
            if self._data.pop(key, None) is not None:
                deleted += 1
        return deleted

    def _hash_get_all_unlocked(self, name: str) -> dict[str, str]:
        entry = self._entry(name)
        if entry is None:
            return {}
        if entry["kind"] != "hash":
            raise TypeError("Invalid state value type")
        return dict(entry["value"])  # type: ignore[arg-type]

    def _hash_set_unlocked(
        self,
        name: str,
        key: str | None,
        value: object | None,
        mapping: Mapping[str, object] | None,
        items: list[object] | None,
    ) -> int:
        entries: dict[str, object] = dict(mapping or {})
        if key is not None:
            if value is None:
                raise TypeError("hash_set() requires a value when a field is supplied")
            entries[str(key)] = value
        if items:
            if len(items) % 2:
                raise ValueError("hash_set items must contain field/value pairs")
            entries.update({str(items[index]): items[index + 1] for index in range(0, len(items), 2)})
        if not entries:
            return 0

        target = self._ensure_type(name, "hash")["value"]
        assert isinstance(target, dict)
        added = sum(1 for field in entries if str(field) not in target)
        target.update({str(field): str(item_value) for field, item_value in entries.items()})
        return added

    async def initialize(self) -> None:
        """Verify the store and start its bounded periodic expiration sweep."""
        await self.ping()
        if self._cleanup_task is None or self._cleanup_task.done():
            self._cleanup_task = asyncio.create_task(
                self._cleanup_loop(),
                name="storelimitless-memory-state-cleanup",
            )

    async def ping(self) -> bool:
        async with self._guard:
            self._ensure_open()
            return True

    async def _cleanup_loop(self) -> None:
        """Release expired entries and unused per-key locks without blocking requests."""
        try:
            while True:
                await asyncio.sleep(self._cleanup_interval)
                async with self._guard:
                    if self._closed:
                        return

                    now = time()
                    expired = [
                        key for key, entry in self._data.items()
                        if entry.get("expires_at") is not None
                        and float(entry["expires_at"]) <= now
                    ]
                    for key in expired:
                        self._data.pop(key, None)

                    # A lock is safe to forget only when it is unlocked and has
                    # no queued waiters. Active holders/waiters retain the same
                    # lock object and therefore preserve mutual exclusion.
                    unused_locks = []
                    for key, lock in self._locks.items():
                        waiters = getattr(lock, "_waiters", None)
                        if not lock.locked() and not waiters:
                            unused_locks.append(key)
                    for key in unused_locks:
                        self._locks.pop(key, None)
        except asyncio.CancelledError:
            raise

    async def aclose(self) -> None:
        """Stop expiration cleanup and release all process-local keys and locks."""
        cleanup_task, self._cleanup_task = self._cleanup_task, None
        if cleanup_task is not None and cleanup_task is not asyncio.current_task():
            cleanup_task.cancel()
            try:
                await cleanup_task
            except asyncio.CancelledError:
                pass

        async with self._guard:
            self._closed = True
            self._data.clear()
            self._locks.clear()

    async def get(self, name: str) -> str | None:
        async with self._guard:
            self._ensure_open()
            entry = self._entry(name)
            if entry is None:
                return None
            if entry["kind"] != "string":
                raise TypeError("Invalid state value type")
            return str(entry["value"])

    async def set(self, name: str, value: object, *, ttl_seconds: int | float | None = None) -> bool:
        async with self._guard:
            self._ensure_open()
            self._data[str(name)] = {
                "kind": "string",
                "value": str(value),
                "expires_at": self._expiry(ttl_seconds),
            }
            return True

    async def delete(self, *names: str) -> int:
        async with self._guard:
            self._ensure_open()
            return self._delete_unlocked(names)

    async def key_exists(self, *names: str) -> int:
        async with self._guard:
            self._ensure_open()
            return sum(1 for name in names if self._entry(name) is not None)

    async def set_ttl(self, name: str, ttl_seconds: int | float) -> bool:
        async with self._guard:
            self._ensure_open()
            entry = self._entry(name)
            if entry is None:
                return False
            entry["expires_at"] = self._expiry(ttl_seconds)
            return True

    async def hash_get_all(self, name: str) -> dict[str, str]:
        async with self._guard:
            self._ensure_open()
            return self._hash_get_all_unlocked(name)

    async def hash_get_all_many(self, names: tuple[str, ...] | list[str]) -> dict[str, dict[str, str]]:
        normalized = tuple(dict.fromkeys(str(name) for name in names))
        async with self._guard:
            self._ensure_open()
            return {name: self._hash_get_all_unlocked(name) for name in normalized}

    async def hash_get(self, name: str, key: str) -> str | None:
        async with self._guard:
            self._ensure_open()
            entry = self._entry(name)
            if entry is None:
                return None
            if entry["kind"] != "hash":
                raise TypeError("Invalid state value type")
            values = entry["value"]
            assert isinstance(values, dict)
            value = values.get(str(key))
            return str(value) if value is not None else None

    async def hash_set(
        self,
        name: str,
        key: str | None = None,
        value: object | None = None,
        mapping: Mapping[str, object] | None = None,
        items: list[object] | None = None,
    ) -> int:
        async with self._guard:
            self._ensure_open()
            return self._hash_set_unlocked(name, key, value, mapping, items)

    async def replace_hashes(self, hashes: Mapping[str, Mapping[str, object]]) -> None:
        """Atomically replace the supplied hashes, leaving all unrelated keys intact."""
        async with self._guard:
            self._ensure_open()
            for name, mapping in hashes.items():
                key = str(name)
                if not mapping:
                    self._data.pop(key, None)
                    continue
                self._data[key] = {
                    "kind": "hash",
                    "value": {str(field): str(value) for field, value in mapping.items()},
                    "expires_at": None,
                }

    async def hash_delete(self, name: str, *keys: str) -> int:
        async with self._guard:
            self._ensure_open()
            entry = self._entry(name)
            if entry is None:
                return 0
            if entry["kind"] != "hash":
                raise TypeError("Invalid state value type")
            values = entry["value"]
            assert isinstance(values, dict)
            removed = sum(1 for key in keys if values.pop(str(key), None) is not None)
            if not values:
                self._data.pop(str(name), None)
            return removed

    async def hash_contains(self, name: str, key: str) -> bool:
        async with self._guard:
            self._ensure_open()
            entry = self._entry(name)
            if entry is None:
                return False
            if entry["kind"] != "hash":
                raise TypeError("Invalid state value type")
            values = entry["value"]
            assert isinstance(values, dict)
            return str(key) in values

    async def set_add(self, name: str, *values: str) -> int:
        async with self._guard:
            self._ensure_open()
            members = self._ensure_type(name, "set")["value"]
            assert isinstance(members, set)
            original = len(members)
            members.update(str(value) for value in values)
            return len(members) - original

    async def set_remove(self, name: str, *values: str) -> int:
        async with self._guard:
            self._ensure_open()
            entry = self._entry(name)
            if entry is None:
                return 0
            if entry["kind"] != "set":
                raise TypeError("Invalid state value type")
            members = entry["value"]
            assert isinstance(members, set)
            removed = 0
            for value in values:
                member = str(value)
                if member in members:
                    members.remove(member)
                    removed += 1
            if not members:
                self._data.pop(str(name), None)
            return removed

    async def set_members(self, name: str) -> set[str]:
        async with self._guard:
            self._ensure_open()
            entry = self._entry(name)
            if entry is None:
                return set()
            if entry["kind"] != "set":
                raise TypeError("Invalid state value type")
            members = entry["value"]
            assert isinstance(members, set)
            return set(members)

    def lock(
        self,
        name: str,
        timeout: float | None = None,
        blocking_timeout: float | None = None,
        **kwargs: object,
    ) -> _StateLock:
        del timeout, kwargs
        key = str(name)
        lock = self._locks.setdefault(key, asyncio.Lock())
        return _StateLock(lock, blocking_timeout)

    def transaction(self, transaction: bool = True, shard_hint: object | None = None) -> _StateTransaction:
        del shard_hint
        return _StateTransaction(self, transaction)

    async def _execute_transaction(
        self,
        commands: list[tuple[str, tuple[object, ...], dict[str, object]]],
    ) -> list[object]:
        async with self._guard:
            self._ensure_open()
            results: list[object] = []
            for command, args, kwargs in commands:
                if command == "hash_get_all":
                    results.append(self._hash_get_all_unlocked(str(args[0])))
                elif command == "delete":
                    results.append(self._delete_unlocked(args))
                elif command == "hash_set":
                    results.append(self._hash_set_unlocked(str(args[0]), **kwargs))  # type: ignore[arg-type]
                else:
                    raise NotImplementedError(f"Unsupported in-memory transaction command: {command}")
            return results

