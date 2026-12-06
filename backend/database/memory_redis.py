"""Process-local Redis-compatible state store used by the embedded Android backend.

The adapter deliberately keeps cache and operational state in memory. PostgreSQL
remains authoritative for account and filesystem metadata; transient upload state
is allowed to disappear when the Android-local API process stops.
"""

from __future__ import annotations

import asyncio
from time import time
from typing import Mapping


class LockError(RuntimeError):
    """Local lock acquisition or ownership failure."""


class LockNotOwnedError(LockError):
    """The caller does not own the local lock."""


class _MemoryLock:
    """Async lock wrapper compatible with the redis.asyncio lock usage in this app."""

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
            raise LockNotOwnedError("Cannot release an unowned lock")
        self._acquired = False
        self._lock.release()

    async def __aenter__(self) -> "_MemoryLock":
        if not await self.acquire():
            raise LockError("Could not acquire lock before blocking timeout")
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.release()


class _MemoryPipeline:
    """Small pipeline implementation for the hash operations used by Redis._set."""

    def __init__(self, client: "MemoryRedisClient", transaction: bool) -> None:
        self._client = client
        self.transaction = transaction
        self._commands: list[tuple[str, tuple[object, ...], dict[str, object]]] = []

    def hgetall(self, name: str) -> "_MemoryPipeline":
        self._commands.append(("hgetall", (name,), {}))
        return self

    def delete(self, *names: str) -> "_MemoryPipeline":
        self._commands.append(("delete", names, {}))
        return self

    def hset(
        self,
        name: str,
        key: str | None = None,
        value: object | None = None,
        mapping: Mapping[str, object] | None = None,
        items: list[object] | None = None,
    ) -> "_MemoryPipeline":
        self._commands.append(("hset", (name,), {
            "key": key,
            "value": value,
            "mapping": mapping,
            "items": items,
        }))
        return self

    async def execute(self) -> list[object]:
        commands, self._commands = self._commands, []
        return await self._client._execute_pipeline(commands)


class MemoryRedisClient:
    """In-memory subset of redis.asyncio used by StoreLimitless on Android."""

    def __init__(self) -> None:
        self._data: dict[str, dict[str, object]] = {}
        self._guard = asyncio.Lock()
        self._locks: dict[str, asyncio.Lock] = {}
        self._closed = False

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("In-memory Redis adapter is closed")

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
                raise TypeError("WRONGTYPE Operation against a key holding the wrong kind of value")
            return entry
        value: object
        if kind == "hash":
            value = {}
        elif kind == "set":
            value = set()
        elif kind == "zset":
            value = {}
        else:
            value = ""
        entry = {"kind": kind, "value": value, "expires_at": None}
        self._data[str(name)] = entry
        return entry

    @staticmethod
    def _expiry(ex: int | float | None) -> float | None:
        return time() + float(ex) if ex is not None else None

    def _delete_unlocked(self, names: tuple[object, ...]) -> int:
        deleted = 0
        for name in names:
            key = str(name)
            self._entry(key)
            if self._data.pop(key, None) is not None:
                deleted += 1
        return deleted

    def _hgetall_unlocked(self, name: str) -> dict[str, str]:
        entry = self._entry(name)
        if entry is None:
            return {}
        if entry["kind"] != "hash":
            raise TypeError("WRONGTYPE Operation against a key holding the wrong kind of value")
        return dict(entry["value"])  # type: ignore[arg-type]

    def _hset_unlocked(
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
                raise TypeError("hset() requires a value when a field is supplied")
            entries[str(key)] = value
        if items:
            if len(items) % 2:
                raise ValueError("hset items must contain field/value pairs")
            entries.update({str(items[index]): items[index + 1] for index in range(0, len(items), 2)})
        if not entries:
            return 0

        target = self._ensure_type(name, "hash")["value"]
        assert isinstance(target, dict)
        added = sum(1 for field in entries if str(field) not in target)
        target.update({str(field): str(item_value) for field, item_value in entries.items()})
        return added

    async def initialize(self) -> None:
        """Verify that the process-local state store is available."""
        await self.ping()

    async def ping(self) -> bool:
        async with self._guard:
            self._ensure_open()
            return True

    async def aclose(self) -> None:
        """Close the adapter and release all process-local keys and locks."""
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
                raise TypeError("WRONGTYPE Operation against a key holding the wrong kind of value")
            return str(entry["value"])

    async def set(
        self,
        name: str,
        value: object,
        ex: int | float | None = None,
        nx: bool = False,
        xx: bool = False,
        **kwargs: object,
    ) -> str | None:
        del kwargs
        async with self._guard:
            self._ensure_open()
            key = str(name)
            exists = self._entry(key) is not None
            if (nx and exists) or (xx and not exists):
                return None
            self._data[key] = {
                "kind": "string",
                "value": str(value),
                "expires_at": self._expiry(ex),
            }
            return "OK"

    async def delete(self, *names: str) -> int:
        async with self._guard:
            self._ensure_open()
            return self._delete_unlocked(names)

    async def exists(self, *names: str) -> int:
        async with self._guard:
            self._ensure_open()
            return sum(1 for name in names if self._entry(name) is not None)

    async def expire(self, name: str, time_seconds: int | float) -> bool:
        async with self._guard:
            self._ensure_open()
            entry = self._entry(name)
            if entry is None:
                return False
            entry["expires_at"] = self._expiry(time_seconds)
            return True

    async def incr(self, name: str, amount: int = 1) -> int:
        async with self._guard:
            self._ensure_open()
            key = str(name)
            entry = self._entry(key)
            if entry is not None and entry["kind"] != "string":
                raise TypeError("WRONGTYPE Operation against a key holding the wrong kind of value")
            current = int(entry["value"]) if entry is not None else 0
            expires_at = entry.get("expires_at") if entry is not None else None
            updated = current + int(amount)
            self._data[key] = {"kind": "string", "value": str(updated), "expires_at": expires_at}
            return updated

    async def hgetall(self, name: str) -> dict[str, str]:
        async with self._guard:
            self._ensure_open()
            return self._hgetall_unlocked(name)

    async def hgetall_many(self, names: tuple[str, ...] | list[str]) -> dict[str, dict[str, str]]:
        normalized = tuple(dict.fromkeys(str(name) for name in names))
        async with self._guard:
            self._ensure_open()
            return {name: self._hgetall_unlocked(name) for name in normalized}

    async def hget(self, name: str, key: str) -> str | None:
        async with self._guard:
            self._ensure_open()
            entry = self._entry(name)
            if entry is None:
                return None
            if entry["kind"] != "hash":
                raise TypeError("WRONGTYPE Operation against a key holding the wrong kind of value")
            values = entry["value"]
            assert isinstance(values, dict)
            value = values.get(str(key))
            return str(value) if value is not None else None

    async def hset(
        self,
        name: str,
        key: str | None = None,
        value: object | None = None,
        mapping: Mapping[str, object] | None = None,
        items: list[object] | None = None,
    ) -> int:
        async with self._guard:
            self._ensure_open()
            return self._hset_unlocked(name, key, value, mapping, items)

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

    async def hdel(self, name: str, *keys: str) -> int:
        async with self._guard:
            self._ensure_open()
            entry = self._entry(name)
            if entry is None:
                return 0
            if entry["kind"] != "hash":
                raise TypeError("WRONGTYPE Operation against a key holding the wrong kind of value")
            values = entry["value"]
            assert isinstance(values, dict)
            removed = sum(1 for key in keys if values.pop(str(key), None) is not None)
            if not values:
                self._data.pop(str(name), None)
            return removed

    async def hexists(self, name: str, key: str) -> bool:
        async with self._guard:
            self._ensure_open()
            entry = self._entry(name)
            if entry is None:
                return False
            if entry["kind"] != "hash":
                raise TypeError("WRONGTYPE Operation against a key holding the wrong kind of value")
            values = entry["value"]
            assert isinstance(values, dict)
            return str(key) in values

    async def sadd(self, name: str, *values: str) -> int:
        async with self._guard:
            self._ensure_open()
            members = self._ensure_type(name, "set")["value"]
            assert isinstance(members, set)
            original = len(members)
            members.update(str(value) for value in values)
            return len(members) - original

    async def srem(self, name: str, *values: str) -> int:
        async with self._guard:
            self._ensure_open()
            entry = self._entry(name)
            if entry is None:
                return 0
            if entry["kind"] != "set":
                raise TypeError("WRONGTYPE Operation against a key holding the wrong kind of value")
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

    async def smembers(self, name: str) -> set[str]:
        async with self._guard:
            self._ensure_open()
            entry = self._entry(name)
            if entry is None:
                return set()
            if entry["kind"] != "set":
                raise TypeError("WRONGTYPE Operation against a key holding the wrong kind of value")
            members = entry["value"]
            assert isinstance(members, set)
            return set(members)

    async def zadd(self, name: str, mapping: Mapping[str, float]) -> int:
        async with self._guard:
            self._ensure_open()
            scores = self._ensure_type(name, "zset")["value"]
            assert isinstance(scores, dict)
            added = sum(1 for member in mapping if str(member) not in scores)
            scores.update({str(member): float(score) for member, score in mapping.items()})
            return added

    async def zrange(
        self,
        name: str,
        start: int,
        end: int,
        withscores: bool = False,
    ) -> list[Any]:
        async with self._guard:
            self._ensure_open()
            entry = self._entry(name)
            if entry is None:
                return []
            if entry["kind"] != "zset":
                raise TypeError("WRONGTYPE Operation against a key holding the wrong kind of value")
            scores = entry["value"]
            assert isinstance(scores, dict)
            values = sorted(((member, float(score)) for member, score in scores.items()), key=lambda pair: (pair[1], pair[0]))
            length = len(values)
            first = max(0, start if start >= 0 else length + start)
            last = min(length - 1, end if end >= 0 else length + end)
            if last < first:
                return []
            selected = values[first:last + 1]
            return selected if withscores else [member for member, _ in selected]

    async def zrem(self, name: str, *values: str) -> int:
        async with self._guard:
            self._ensure_open()
            entry = self._entry(name)
            if entry is None:
                return 0
            if entry["kind"] != "zset":
                raise TypeError("WRONGTYPE Operation against a key holding the wrong kind of value")
            scores = entry["value"]
            assert isinstance(scores, dict)
            removed = sum(1 for value in values if scores.pop(str(value), None) is not None)
            if not scores:
                self._data.pop(str(name), None)
            return removed

    async def zcard(self, name: str) -> int:
        async with self._guard:
            self._ensure_open()
            entry = self._entry(name)
            if entry is None:
                return 0
            if entry["kind"] != "zset":
                raise TypeError("WRONGTYPE Operation against a key holding the wrong kind of value")
            scores = entry["value"]
            assert isinstance(scores, dict)
            return len(scores)

    async def zscore(self, name: str, value: str) -> float | None:
        async with self._guard:
            self._ensure_open()
            entry = self._entry(name)
            if entry is None:
                return None
            if entry["kind"] != "zset":
                raise TypeError("WRONGTYPE Operation against a key holding the wrong kind of value")
            scores = entry["value"]
            assert isinstance(scores, dict)
            score = scores.get(str(value))
            return float(score) if score is not None else None

    @staticmethod
    def _score_bound(value: object) -> float:
        normalized = str(value).lower()
        if normalized in {"-inf", "-infinity"}:
            return float("-inf")
        if normalized in {"+inf", "inf", "+infinity", "infinity"}:
            return float("inf")
        return float(value)

    async def zremrangebyscore(self, name: str, minimum: object, maximum: object) -> int:
        low = self._score_bound(minimum)
        high = self._score_bound(maximum)
        async with self._guard:
            self._ensure_open()
            entry = self._entry(name)
            if entry is None:
                return 0
            if entry["kind"] != "zset":
                raise TypeError("WRONGTYPE Operation against a key holding the wrong kind of value")
            scores = entry["value"]
            assert isinstance(scores, dict)
            members = [member for member, score in scores.items() if low <= float(score) <= high]
            for member in members:
                scores.pop(member, None)
            if not scores:
                self._data.pop(str(name), None)
            return len(members)

    def lock(
        self,
        name: str,
        timeout: float | None = None,
        blocking_timeout: float | None = None,
        **kwargs: object,
    ) -> _MemoryLock:
        del timeout, kwargs
        key = str(name)
        lock = self._locks.setdefault(key, asyncio.Lock())
        return _MemoryLock(lock, blocking_timeout)

    def pipeline(self, transaction: bool = True, shard_hint: object | None = None) -> _MemoryPipeline:
        del shard_hint
        return _MemoryPipeline(self, transaction)

    async def _execute_pipeline(
        self,
        commands: list[tuple[str, tuple[object, ...], dict[str, object]]],
    ) -> list[object]:
        async with self._guard:
            self._ensure_open()
            results: list[object] = []
            for command, args, kwargs in commands:
                if command == "hgetall":
                    results.append(self._hgetall_unlocked(str(args[0])))
                elif command == "delete":
                    results.append(self._delete_unlocked(args))
                elif command == "hset":
                    results.append(self._hset_unlocked(str(args[0]), **kwargs))  # type: ignore[arg-type]
                else:
                    raise NotImplementedError(f"Unsupported in-memory pipeline command: {command}")
            return results

    async def eval(self, script: str, numkeys: int, *keys_and_args: object) -> int:
        """Keep compatibility with the previous adapter's ingestion queue scripts."""
        markers = (
            "storelimitless-ingestion-enqueue",
            "storelimitless-ingestion-renew-ticket",
            "storelimitless-ingestion-claim",
            "storelimitless-ingestion-renew-lease",
            "storelimitless-ingestion-release-lease",
            "storelimitless-ingestion-cancel-ticket",
            "storelimitless-ingestion-reap-expired-leases",
        )
        marker = next((item for item in markers if item in script), None)
        if marker is None:
            raise NotImplementedError("In-memory Redis adapter only supports the StoreLimitless ingestion scripts")

        keys = [str(item) for item in keys_and_args[:int(numkeys)]]
        args = keys_and_args[int(numkeys):]
        async with self._guard:
            self._ensure_open()

            def remove_empty_zset(key: str) -> None:
                entry = self._entry(key)
                if entry is not None and entry["kind"] == "zset" and not entry["value"]:
                    self._data.pop(key, None)

            if marker == "storelimitless-ingestion-enqueue":
                queue_key, sequence_key, ticket_key = keys
                sequence_entry = self._ensure_type(sequence_key, "string")
                sequence = int(sequence_entry["value"]) + 1
                sequence_entry["value"] = str(sequence)
                ticket_entry = self._ensure_type(ticket_key, "string")
                ticket_entry["value"] = str(args[0])
                ticket_entry["expires_at"] = self._expiry(float(args[1]))
                queue_entry = self._ensure_type(queue_key, "zset")
                queue_scores = queue_entry["value"]
                assert isinstance(queue_scores, dict)
                queue_scores[str(args[0])] = float(sequence)
                return sequence

            if marker == "storelimitless-ingestion-renew-ticket":
                ticket_key = keys[0]
                ticket_entry = self._entry(ticket_key)
                if ticket_entry is None:
                    return 0
                ticket_entry["expires_at"] = self._expiry(float(args[0]))
                return 1

            if marker == "storelimitless-ingestion-claim":
                queue_key, active_key, ticket_key = keys
                ticket_id = str(args[0])
                now_ms = float(args[1])
                concurrency = int(args[2])
                prefix = str(args[3])
                lease_ttl_ms = float(args[4])

                queue_entry = self._entry(queue_key)
                queue_scores: dict[str, float] = {}
                if queue_entry is not None:
                    if queue_entry["kind"] != "zset":
                        raise TypeError("WRONGTYPE Operation against a key holding the wrong kind of value")
                    queue_scores = queue_entry["value"]  # type: ignore[assignment]
                    for queued_id in list(queue_scores):
                        if self._entry(prefix + queued_id) is None:
                            queue_scores.pop(queued_id, None)
                if self._entry(ticket_key) is None:
                    queue_scores.pop(ticket_id, None)
                    remove_empty_zset(queue_key)
                    return -2

                head = min(queue_scores, key=lambda member: (queue_scores[member], member)) if queue_scores else None
                if head is None:
                    return -1
                if head != ticket_id:
                    return 0

                active_entry = self._entry(active_key)
                active_scores: dict[str, float] = {}
                if active_entry is not None:
                    if active_entry["kind"] != "zset":
                        raise TypeError("WRONGTYPE Operation against a key holding the wrong kind of value")
                    active_scores = active_entry["value"]  # type: ignore[assignment]
                    for member, score in list(active_scores.items()):
                        if float(score) <= now_ms - lease_ttl_ms:
                            active_scores.pop(member, None)
                if len(active_scores) >= concurrency:
                    remove_empty_zset(active_key)
                    return 0

                active_entry = self._ensure_type(active_key, "zset")
                active_scores = active_entry["value"]  # type: ignore[assignment]
                active_scores[ticket_id] = now_ms
                queue_scores.pop(ticket_id, None)
                remove_empty_zset(queue_key)
                self._data.pop(ticket_key, None)
                return 1

            if marker == "storelimitless-ingestion-renew-lease":
                active_key = keys[0]
                ticket_id, now_ms = str(args[0]), float(args[1])
                active_entry = self._entry(active_key)
                if active_entry is None:
                    return 0
                if active_entry["kind"] != "zset":
                    raise TypeError("WRONGTYPE Operation against a key holding the wrong kind of value")
                active_scores = active_entry["value"]
                assert isinstance(active_scores, dict)
                if ticket_id not in active_scores:
                    return 0
                active_scores[ticket_id] = now_ms
                return 1

            if marker == "storelimitless-ingestion-release-lease":
                active_key = keys[0]
                active_entry = self._entry(active_key)
                if active_entry is None:
                    return 0
                if active_entry["kind"] != "zset":
                    raise TypeError("WRONGTYPE Operation against a key holding the wrong kind of value")
                active_scores = active_entry["value"]
                assert isinstance(active_scores, dict)
                removed = int(active_scores.pop(str(args[0]), None) is not None)
                remove_empty_zset(active_key)
                return removed

            if marker == "storelimitless-ingestion-cancel-ticket":
                queue_key, ticket_key = keys
                ticket_id = str(args[0])
                queue_entry = self._entry(queue_key)
                removed = 0
                if queue_entry is not None:
                    if queue_entry["kind"] != "zset":
                        raise TypeError("WRONGTYPE Operation against a key holding the wrong kind of value")
                    queue_scores = queue_entry["value"]
                    assert isinstance(queue_scores, dict)
                    removed += int(queue_scores.pop(ticket_id, None) is not None)
                    remove_empty_zset(queue_key)
                removed += int(self._data.pop(ticket_key, None) is not None)
                return removed

            if marker == "storelimitless-ingestion-reap-expired-leases":
                active_key = keys[0]
                active_entry = self._entry(active_key)
                if active_entry is None:
                    return 0
                if active_entry["kind"] != "zset":
                    raise TypeError("WRONGTYPE Operation against a key holding the wrong kind of value")
                active_scores = active_entry["value"]
                assert isinstance(active_scores, dict)
                expired = [member for member, score in active_scores.items() if float(score) <= float(args[0])]
                for member in expired:
                    active_scores.pop(member, None)
                remove_empty_zset(active_key)
                return len(expired)

        return 0
