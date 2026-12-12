"""Fair, bounded scheduling for ready Discord part uploads.

Payload factories run only after a global upload slot is assigned. This keeps
waiting parts as lightweight callbacks instead of retaining chunk-sized buffers.
"""

from __future__ import annotations

from asyncio import CancelledError, Future, Task, create_task, get_running_loop, shield
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Generic, TypeVar

from core.resources.manager import MemoryReservation, MemoryResourceManager

PayloadT = TypeVar("PayloadT")
ResultT = TypeVar("ResultT")


@dataclass(eq=False)
class _UploadJob(Generic[PayloadT, ResultT]):
    producer: object
    load_payload: Callable[[], Awaitable[PayloadT]]
    upload_payload: Callable[[PayloadT], Awaitable[ResultT]]
    result: Future[ResultT]
    worker: Task[None] | None = None
    payload_bytes: int = 0
    payload_active: bool = False
    memory_reservation: MemoryReservation | None = None


class FairUploadScheduler(Generic[PayloadT, ResultT]):
    """Round-robin ready-part dispatcher with one global in-flight limit."""

    def __init__(
        self,
        limit: int = 48,
        *,
        memory_manager: MemoryResourceManager | None = None,
        payload_reservation_bytes: int = 0,
        resource_category: str = "upload_payload",
        resource_priority: int = 50,
        resource_continuation: bool = False,
    ) -> None:
        self.limit = max(1, int(limit))
        self._memory_manager = memory_manager
        self._payload_reservation_bytes = max(0, int(payload_reservation_bytes))
        self._resource_category = resource_category
        self._resource_priority = int(resource_priority)
        self._resource_continuation = bool(resource_continuation)
        self._queues: dict[int, deque[_UploadJob[PayloadT, ResultT]]] = {}
        self._rotation: deque[int] = deque()
        # Admission waiters are deliberately separate from real upload slots.
        # Resource Manager may block a payload reservation under memory pressure;
        # that wait must not be reported as an active Discord send.
        self._admitting = 0
        self._active = 0
        self._active_payload_bytes = 0
        self._active_payload_count = 0
        self._peak_payload_bytes = 0

    @property
    def active_count(self) -> int:
        return self._active

    @property
    def pending_count(self) -> int:
        return sum(len(queue) for queue in self._queues.values())

    @property
    def admitting_count(self) -> int:
        """Jobs waiting for memory admission before they own an upload slot."""
        return self._admitting

    @property
    def active_payload_count(self) -> int:
        """Number of admitted workers that have completed payload loading."""
        return self._active_payload_count

    @property
    def active_payload_bytes(self) -> int:
        """Bytes held by payload objects currently inside admitted workers."""
        return self._active_payload_bytes

    @property
    def peak_payload_bytes(self) -> int:
        """Peak admitted payload bytes since this scheduler was created."""
        return self._peak_payload_bytes

    async def submit(
        self,
        producer: object,
        load_payload: Callable[[], Awaitable[PayloadT]],
        upload_payload: Callable[[PayloadT], Awaitable[ResultT]],
    ) -> ResultT:
        loop = get_running_loop()
        result: Future[ResultT] = loop.create_future()
        job = _UploadJob(producer, load_payload, upload_payload, result)
        key = id(producer)
        queue = self._queues.get(key)
        if queue is None:
            queue = self._queues[key] = deque()
            self._rotation.append(key)
        queue.append(job)
        self._pump()
        try:
            return await result
        except CancelledError:
            self._cancel(job, key)
            raise

    def _pump(self) -> None:
        # Bound both memory-admission waiters and active sends by the one global
        # limit, but do not count a waiter as a live upload slot. This matters on
        # low-memory hosts: reserve() can wait while no Discord request exists.
        while self._active + self._admitting < self.limit and self._rotation:
            key = self._rotation.popleft()
            queue = self._queues.get(key)
            if not queue:
                self._queues.pop(key, None)
                continue

            job = queue.popleft()
            if queue:
                self._rotation.append(key)
            else:
                self._queues.pop(key, None)

            if job.result.cancelled():
                continue

            self._admitting += 1
            job.worker = create_task(self._run(job))

    async def _run(self, job: _UploadJob[PayloadT, ResultT]) -> None:
        value: ResultT | None = None
        failure: Exception | None = None
        cancelled = False
        payload: PayloadT | None = None
        payload_size = 0
        owns_slot = False
        try:
            # Memory admission is separate from network-slot admission. A job
            # waiting for RAM must not consume one of the process-wide send slots.
            if self._memory_manager is not None and self._payload_reservation_bytes:
                job.memory_reservation = await self._memory_manager.reserve(
                    self._payload_reservation_bytes,
                    category=self._resource_category,
                    priority=self._resource_priority,
                    continuation=self._resource_continuation,
                )
            self._admitting = max(0, self._admitting - 1)
            self._active += 1
            owns_slot = True
            self._pump()
            # No payload object is created until both the global send slot and
            # RAM reservation are held. Keep both for the whole send/retry life.
            payload = await job.load_payload()
            payload_size = len(payload) if isinstance(payload, (bytes, bytearray, memoryview)) else 0
            job.payload_bytes = payload_size
            job.payload_active = True
            self._active_payload_count += 1
            self._active_payload_bytes += payload_size
            self._peak_payload_bytes = max(self._peak_payload_bytes, self._active_payload_bytes)
            if self._memory_manager is not None and job.memory_reservation is not None:
                await self._memory_manager.observe(job.memory_reservation, payload_size)
            value = await job.upload_payload(payload)
        except CancelledError:
            cancelled = True
        except Exception as error:
            failure = error
        finally:
            # Drop the worker's strong reference before making the reservation
            # available to another waiter. Any transport-owned view must have
            # been closed by the upload callback by this point.
            payload = None
            if job.payload_active:
                self._active_payload_count = max(0, self._active_payload_count - 1)
                job.payload_active = False
            if job.payload_bytes:
                self._active_payload_bytes = max(0, self._active_payload_bytes - job.payload_bytes)
                job.payload_bytes = 0
            if self._memory_manager is not None and job.memory_reservation is not None:
                reservation, job.memory_reservation = job.memory_reservation, None
                try:
                    await shield(self._memory_manager.release(
                        reservation,
                        cancelled=cancelled,
                        actual_bytes=payload_size,
                    ))
                except Exception as error:
                    if failure is None:
                        failure = error
            if owns_slot:
                self._active = max(0, self._active - 1)
            else:
                self._admitting = max(0, self._admitting - 1)
            self._pump()

        # Completion is signalled only after payload memory has been accounted
        # for and the reservation has been released.
        if cancelled:
            if not job.result.done():
                job.result.cancel()
            raise CancelledError
        if failure is not None:
            if not job.result.done():
                job.result.set_exception(failure)
        elif not job.result.done():
            job.result.set_result(value)
    def _cancel(self, job: _UploadJob[PayloadT, ResultT], key: int) -> None:
        if job.worker is not None:
            job.worker.cancel()
            return

        queue = self._queues.get(key)
        if queue is not None:
            try:
                queue.remove(job)
            except ValueError:
                pass
            if not queue:
                self._queues.pop(key, None)
                try:
                    self._rotation.remove(key)
                except ValueError:
                    pass
        self._pump()
