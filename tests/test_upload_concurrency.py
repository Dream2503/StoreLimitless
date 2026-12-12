"""Regression tests for the process-wide fair Discord part scheduler."""

from __future__ import annotations

import asyncio
import sys
import unittest
from types import ModuleType
from unittest.mock import patch

from core.transfers.upload_scheduler import FairUploadScheduler
from core.resources.manager import MemoryResourceManager, ResourceManagerConfig
from core.transfers.progress import Progress

# env.py is intentionally local-only. Load Discord with harmless placeholders
# without leaving a process-wide sys.modules patch active for other test files.
_test_env = ModuleType("core.utils.env")
_test_env.DISCORD_TOKEN = ""
_test_env.DISCORD_FILE_DUMP_IDS = ()
_test_env.DATABASE_URL = ""
_test_connection = ModuleType("backend.database.connection")
_test_connection.POOL = object()
_test_connection.UserDict = dict
_test_connection.DirectoryDict = dict
_test_connection.FileDict = dict
_MISSING = object()
_previous_modules = {
    name: sys.modules.get(name, _MISSING)
    for name in ("core.utils.env", "backend.database.connection")
}
sys.modules["core.utils.env"] = _test_env
sys.modules["backend.database.connection"] = _test_connection
try:
    import importlib
    _discord_storage = importlib.import_module("core.discord_storage")
    Discord = _discord_storage.Discord
finally:
    for _name, _module in _previous_modules.items():
        if _module is _MISSING:
            sys.modules.pop(_name, None)
        else:
            sys.modules[_name] = _module


class FairUploadSchedulerTests(unittest.IsolatedAsyncioTestCase):
    async def test_production_scheduler_stress_across_many_sources_never_exceeds_configured_limit(self):
        scheduler = FairUploadScheduler(Discord.MAX_PARALLEL_UPLOADS)
        gate = asyncio.Event()
        first_wave = asyncio.Event()
        active = 0
        peak = 0
        loaded = 0
        producer_count = 24
        parts_per_producer = 3

        async def send_one(producer_index, part_index):
            producer = (producer_index, object())

            async def load():
                nonlocal loaded
                loaded += 1
                return bytes(1024 + part_index)

            async def send(payload):
                nonlocal active, peak
                active += 1
                peak = max(peak, active)
                if active >= Discord.MAX_PARALLEL_UPLOADS:
                    first_wave.set()
                try:
                    await gate.wait()
                    return len(payload)
                finally:
                    active -= 1

            return await scheduler.submit(producer, load, send)

        async def run_producer(producer_index):
            return await asyncio.gather(*[
                send_one(producer_index, part)
                for part in range(parts_per_producer)
            ])

        producers = [
            asyncio.create_task(run_producer(producer))
            for producer in range(producer_count)
        ]
        try:
            await asyncio.wait_for(first_wave.wait(), 3)
            self.assertEqual(peak, Discord.MAX_PARALLEL_UPLOADS)
            self.assertEqual(scheduler.active_count, Discord.MAX_PARALLEL_UPLOADS)
            self.assertEqual(scheduler.active_payload_count, Discord.MAX_PARALLEL_UPLOADS)
            self.assertEqual(
                scheduler.pending_count,
                producer_count * parts_per_producer - Discord.MAX_PARALLEL_UPLOADS,
            )
            self.assertEqual(loaded, Discord.MAX_PARALLEL_UPLOADS)
            self.assertLessEqual(peak, Discord.MAX_PARALLEL_UPLOADS)
        finally:
            gate.set()
            await asyncio.gather(*producers, return_exceptions=True)
        self.assertEqual(scheduler.active_count, 0)
        self.assertEqual(scheduler.pending_count, 0)
        self.assertEqual(scheduler.active_payload_bytes, 0)

    async def test_payload_factory_is_not_called_while_waiting_for_slot(self):
        scheduler = FairUploadScheduler(1)
        release = asyncio.Event()
        first_loaded = asyncio.Event()
        second_loaded = False

        async def first():
            async def load():
                first_loaded.set()
                return bytearray(1024)
            async def send(payload):
                await release.wait()
                return len(payload)
            return await scheduler.submit("first", load, send)

        async def second():
            async def load():
                nonlocal second_loaded
                second_loaded = True
                return bytearray(2048)
            async def send(payload):
                return len(payload)
            return await scheduler.submit("second", load, send)

        first_task = asyncio.create_task(first())
        await asyncio.wait_for(first_loaded.wait(), 2)
        second_task = asyncio.create_task(second())
        for _ in range(20):
            if scheduler.pending_count == 1:
                break
            await asyncio.sleep(0)
        self.assertEqual(scheduler.pending_count, 1)
        self.assertFalse(second_loaded)
        self.assertEqual(scheduler.active_payload_bytes, 1024)
        release.set()
        self.assertEqual(await first_task, 1024)
        self.assertEqual(await second_task, 2048)
        self.assertEqual(scheduler.active_payload_bytes, 0)

    async def test_memory_admission_wait_does_not_consume_upload_slot(self):
        class BlockingMemoryManager:
            def __init__(self):
                self.started = asyncio.Event()
                self.release_admission = asyncio.Event()
                self.released = 0

            async def reserve(self, *args, **kwargs):
                self.started.set()
                await self.release_admission.wait()
                return object()

            async def observe(self, reservation, payload_size):
                return None

            async def release(self, reservation, **kwargs):
                self.released += 1

        memory = BlockingMemoryManager()
        scheduler = FairUploadScheduler(
            1, memory_manager=memory, payload_reservation_bytes=1024,
        )
        send_started = asyncio.Event()

        async def load():
            return b"payload"

        async def send(payload):
            send_started.set()
            return len(payload)

        task = asyncio.create_task(scheduler.submit("torrent-file", load, send))
        await asyncio.wait_for(memory.started.wait(), 2)
        self.assertEqual(scheduler.active_count, 0)
        self.assertEqual(scheduler.admitting_count, 1)
        self.assertEqual(scheduler.active_payload_count, 0)
        self.assertFalse(send_started.is_set())

        memory.release_admission.set()
        self.assertEqual(await asyncio.wait_for(task, 2), len(b"payload"))
        self.assertTrue(send_started.is_set())
        self.assertEqual(scheduler.active_count, 0)
        self.assertEqual(scheduler.admitting_count, 0)
        self.assertEqual(memory.released, 1)

    async def test_cancellation_while_waiting_for_memory_does_not_leak_admission(self):
        class BlockingMemoryManager:
            def __init__(self):
                self.started = asyncio.Event()

            async def reserve(self, *args, **kwargs):
                self.started.set()
                await asyncio.Event().wait()

        memory = BlockingMemoryManager()
        scheduler = FairUploadScheduler(
            1, memory_manager=memory, payload_reservation_bytes=1024,
        )
        task = asyncio.create_task(scheduler.submit("torrent-file", lambda: b"x", lambda payload: payload))
        await asyncio.wait_for(memory.started.wait(), 2)
        self.assertEqual(scheduler.active_count, 0)
        self.assertEqual(scheduler.admitting_count, 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0)
        self.assertEqual(scheduler.active_count, 0)
        self.assertEqual(scheduler.admitting_count, 0)
        self.assertEqual(scheduler.pending_count, 0)

    async def test_production_discord_scheduler_uses_global_resource_manager(self):
        from core.resources.manager import resource_manager
        scheduler = Discord._get_upload_scheduler()
        self.assertEqual(scheduler.limit, Discord.MAX_PARALLEL_UPLOADS)
        self.assertIs(scheduler._memory_manager, resource_manager)
        self.assertEqual(scheduler._payload_reservation_bytes, Discord.MAX_SIZE)
    def test_immutable_bytes_reader_rejects_mutable_payloads(self):
        from core.discord_storage import _ImmutableBytesReader
        with self.assertRaisesRegex(TypeError, "immutable bytes"):
            _ImmutableBytesReader(bytearray(b"mutable"))

    def test_immutable_bytes_reader_accepts_readonly_memoryview_and_preserves_retry_source(self):
        from core.discord_storage import _ImmutableBytesReader

        backing = bytearray(b"torrent-payload")
        payload = memoryview(backing).toreadonly()
        # Each outer retry creates and closes a fresh wrapper, but the
        # scheduler-owned source view must remain usable for the next attempt.
        for _ in range(2):
            reader = _ImmutableBytesReader(payload)
            self.assertTrue(reader.seekable())
            self.assertTrue(reader.readable())
            self.assertEqual(reader.read(7), b"torrent")
            reader.seek(0)
            self.assertEqual(reader.read(), b"torrent-payload")
            reader.close()
            self.assertEqual(payload.tobytes(), b"torrent-payload")
        payload.release()
    def test_immutable_bytes_reader_is_seekable_without_bytesio_copy(self):
        from io import BytesIO
        from core.discord_storage import _ImmutableBytesReader
        payload = b"payload-data" * 1024
        reader = _ImmutableBytesReader(payload)
        self.assertTrue(reader.seekable())
        self.assertTrue(reader.readable())
        self.assertFalse(reader.writable())
        self.assertEqual(reader.tell(), 0)
        self.assertEqual(reader.read(7), payload[:7])
        self.assertEqual(reader.tell(), 7)
        reader.seek(0)
        self.assertEqual(reader.read(), payload)
        reader.seek(-4, 2)
        self.assertEqual(reader.read(), payload[-4:])
        reader.seek(len(payload) + 8)
        self.assertEqual(reader.tell(), len(payload) + 8)
        self.assertEqual(reader.read(), b"")
        self.assertIs(reader._data, payload)
        self.assertFalse(isinstance(reader, BytesIO))
        reader.close()
        self.assertTrue(reader.closed)
        with self.assertRaises(ValueError):
            reader.read(1)

    async def test_outer_discord_retry_recreates_closed_file_wrapper(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        _ImmutableBytesReader = _discord_storage._ImmutableBytesReader

        payload = b"upload-payload" * 100
        wrappers = []
        reader_backings = []
        sent_payloads = []

        class FakeDiscordFile:
            def __init__(self, fp, filename):
                self.fp = fp
                self.filename = filename
                self.closed = False
                wrappers.append(self)
                reader_backings.append(fp._data)
            def close(self):
                self.closed = True
                self.fp.close()

        async def send(*, file):
            sent_payloads.append(file.fp.read())
            if len(sent_payloads) == 1:
                raise TimeoutError("simulated transient failure")
            return SimpleNamespace(id=123, attachments=[object()])

        fake_channel = SimpleNamespace(id=456, send=send)
        discord_file = patch.object(_discord_storage.discord, "File", FakeDiscordFile)
        run_threadsafe = patch.object(
            _discord_storage, "run_coroutine_threadsafe",
            side_effect=lambda coro, loop: asyncio.get_running_loop().create_task(coro),
        )
        wrap = patch.object(_discord_storage, "wrap_future", side_effect=lambda future: future)
        sleep = patch.object(_discord_storage, "sleep", new=AsyncMock())
        loop = patch.object(Discord, "LOOP", asyncio.get_running_loop(), create=True)
        with discord_file, run_threadsafe, wrap, sleep, loop:
            reference = await Discord._upload_to_channel(fake_channel, payload, "opaque.bin", Progress("x", "upload", len(payload)))

        self.assertEqual(reference, "456/123")
        self.assertEqual(sent_payloads, [payload, payload])
        self.assertEqual(len(wrappers), 2)
        self.assertTrue(all(item.closed for item in wrappers))
        self.assertIsInstance(wrappers[0].fp, _ImmutableBytesReader)
        self.assertIsInstance(wrappers[1].fp, _ImmutableBytesReader)
        self.assertEqual(wrappers[0].filename, wrappers[1].filename)
        self.assertIs(reader_backings[0], payload)
        self.assertIs(reader_backings[1], payload)
        self.assertEqual(wrappers[0].fp._data, b"")
        self.assertEqual(wrappers[1].fp._data, b"")
    def test_production_upload_limit_uses_configured_default(self):
        self.assertEqual(Discord.MAX_PARALLEL_UPLOADS, 24)

    async def test_low_memory_profile_limit_is_eight_across_many_producers(self):
        scheduler = FairUploadScheduler(8)
        release = asyncio.Event()
        full = asyncio.Event()
        active = peak = 0

        async def submit(producer, index):
            async def load():
                return index

            async def send(payload):
                nonlocal active, peak
                active += 1
                peak = max(peak, active)
                if active == 8:
                    full.set()
                await release.wait()
                active -= 1
                return str(payload)

            return await scheduler.submit(producer, load, send)

        producers = [object() for _ in range(8)]
        tasks = [
            asyncio.create_task(submit(producers[index % len(producers)], index))
            for index in range(80)
        ]
        await asyncio.wait_for(full.wait(), 2)
        self.assertEqual(scheduler.active_count, 8)
        self.assertEqual(peak, 8)
        release.set()
        results = await asyncio.wait_for(asyncio.gather(*tasks), 3)
        self.assertEqual(len(results), 80)
        self.assertEqual(peak, 8)
        self.assertEqual(scheduler.active_count, 0)

    async def test_fewer_than_capacity_all_start_without_batch_fill(self):
        scheduler = FairUploadScheduler(48)
        entered = [asyncio.Event() for _ in range(5)]
        release = asyncio.Event()

        async def submit(index):
            async def load():
                return index

            async def send(payload):
                entered[payload].set()
                await release.wait()
                return payload

            return await scheduler.submit(object(), load, send)

        tasks = [asyncio.create_task(submit(index)) for index in range(5)]
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in entered)), 2)
        self.assertEqual(scheduler.active_count, 5)
        release.set()
        await asyncio.gather(*tasks)

    async def test_multiple_files_and_sources_share_the_same_slots(self):
        scheduler = FairUploadScheduler(48)
        release = asyncio.Event()
        full = asyncio.Event()
        active = 0

        async def submit(source, file_id, part):
            async def load():
                return (source, file_id, part)

            async def send(payload):
                nonlocal active
                active += 1
                if active == 48:
                    full.set()
                await release.wait()
                active -= 1
                return payload

            return await scheduler.submit((source, file_id), load, send)

        tasks = [
            asyncio.create_task(submit(source, file_id, part))
            for source in ("browser", "http", "drive", "youtube", "torrent", "local")
            for file_id in range(4)
            for part in range(4)
        ]
        await asyncio.wait_for(full.wait(), 2)
        self.assertEqual(scheduler.active_count, 48)
        release.set()
        self.assertEqual(len(await asyncio.gather(*tasks)), 96)

    async def test_newly_freed_slot_starts_next_ready_part(self):
        scheduler = FairUploadScheduler(1)
        first_release = asyncio.Event()
        second_entered = asyncio.Event()

        async def submit(index):
            async def load():
                return index

            async def send(payload):
                if payload == 0:
                    await first_release.wait()
                else:
                    second_entered.set()
                return payload

            return await scheduler.submit(object(), load, send)

        first = asyncio.create_task(submit(0))
        await asyncio.sleep(0)
        second = asyncio.create_task(submit(1))
        await asyncio.sleep(0)
        self.assertFalse(second_entered.is_set())
        first_release.set()
        await asyncio.wait_for(second_entered.wait(), 2)
        self.assertEqual(await first, 0)
        self.assertEqual(await second, 1)

    async def test_exceptions_release_capacity(self):
        scheduler = FairUploadScheduler(1)
        entered = asyncio.Event()

        async def submit(index):
            async def load():
                return index

            async def send(payload):
                if payload == 0:
                    raise OSError("temporary failure")
                entered.set()
                return payload

            return await scheduler.submit("same-file", load, send)

        failed = asyncio.create_task(submit(0))
        waiting = asyncio.create_task(submit(1))
        with self.assertRaisesRegex(OSError, "temporary failure"):
            await failed
        self.assertEqual(await asyncio.wait_for(waiting, 2), 1)
        self.assertTrue(entered.is_set())
        self.assertEqual(scheduler.active_count, 0)

    async def test_cancellation_releases_active_slot_and_skips_queued_job(self):
        scheduler = FairUploadScheduler(1)
        started = asyncio.Event()
        queued_loaded = False

        async def submit(index):
            async def load():
                nonlocal queued_loaded
                if index == 1:
                    queued_loaded = True
                return index

            async def send(payload):
                started.set()
                await asyncio.Event().wait()

            return await scheduler.submit("producer", load, send)

        active = asyncio.create_task(submit(0))
        await asyncio.wait_for(started.wait(), 2)
        queued = asyncio.create_task(submit(1))
        for _ in range(20):
            if scheduler.pending_count == 1:
                break
            await asyncio.sleep(0)
        self.assertEqual(scheduler.pending_count, 1)
        # Cancel the queued request before releasing the active slot; once
        # the slot opens, the scheduler must immediately start the next live job.
        queued.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await queued
        self.assertFalse(queued_loaded)
        active.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await active
        self.assertEqual(scheduler.active_count, 0)
        self.assertEqual(scheduler.pending_count, 0)

    async def test_retry_keeps_one_slot_and_never_exceeds_limit(self):
        scheduler = FairUploadScheduler(3)
        release = asyncio.Event()
        entered = 0
        peak = 0

        async def submit(index):
            async def load():
                return index

            async def send(payload):
                nonlocal entered, peak
                # A retry loop is inside the scheduled operation and retains
                # the same slot while it backs off.
                for attempt in range(2):
                    entered += 1
                    peak = max(peak, scheduler.active_count)
                    if attempt == 0:
                        # Simulate retry backoff while retaining the same slot.
                        await asyncio.sleep(0.01)
                    await release.wait()
                return payload

            return await scheduler.submit(object(), load, send)

        tasks = [asyncio.create_task(submit(index)) for index in range(9)]
        await asyncio.sleep(0)
        self.assertLessEqual(scheduler.active_count, 3)
        release.set()
        await asyncio.gather(*tasks)
        self.assertLessEqual(peak, 3)
        self.assertEqual(scheduler.active_count, 0)

    async def test_payload_bytes_are_counted_only_after_admission_and_released(self):
        scheduler = FairUploadScheduler(1)
        release = asyncio.Event()
        loaded = asyncio.Event()

        async def submit(payload):
            async def load():
                loaded.set()
                return bytearray(payload)

            async def send(data):
                await release.wait()
                return len(data)

            return await scheduler.submit("single", load, send)

        first = asyncio.create_task(submit(1024))
        await asyncio.wait_for(loaded.wait(), 2)
        second = asyncio.create_task(submit(2048))
        await asyncio.sleep(0)
        self.assertEqual(scheduler.active_payload_bytes, 1024)
        self.assertEqual(scheduler.pending_count, 1)
        release.set()
        self.assertEqual(await first, 1024)
        self.assertEqual(await second, 2048)
        self.assertEqual(scheduler.active_payload_bytes, 0)
        self.assertEqual(scheduler.peak_payload_bytes, 2048)

    async def test_payload_bytes_are_released_after_send_exception_and_cancellation(self):
        scheduler = FairUploadScheduler(1)

        async def failed():
            async def load():
                return bytearray(4096)
            async def send(payload):
                raise OSError("send failed")
            return await scheduler.submit("failure", load, send)

        with self.assertRaisesRegex(OSError, "send failed"):
            await failed()
        self.assertEqual(scheduler.active_payload_bytes, 0)

        entered = asyncio.Event()
        async def cancelled():
            async def load():
                return bytearray(2048)
            async def send(payload):
                entered.set()
                await asyncio.Event().wait()
            return await scheduler.submit("cancel", load, send)

        task = asyncio.create_task(cancelled())
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0)
        self.assertEqual(scheduler.active_payload_bytes, 0)

    async def test_active_payload_count_is_distinct_from_admitted_slots(self):
        scheduler = FairUploadScheduler(1)
        release = asyncio.Event()
        loaded = asyncio.Event()

        async def submit():
            async def load():
                return bytearray(512)
            async def send(payload):
                loaded.set()
                await release.wait()
                return len(payload)
            return await scheduler.submit("payload-count", load, send)

        task = asyncio.create_task(submit())
        await asyncio.wait_for(loaded.wait(), 2)
        self.assertEqual(scheduler.active_count, 1)
        self.assertEqual(scheduler.active_payload_count, 1)
        self.assertEqual(scheduler.active_payload_bytes, 512)
        release.set()
        await task
        self.assertEqual(scheduler.active_payload_count, 0)
        self.assertEqual(scheduler.active_payload_bytes, 0)
    def _resource_manager(self):
        config = ResourceManagerConfig(
            budget_bytes=512 * 1024 * 1024,
            emergency_headroom_bytes=256 * 1024 * 1024,
            minimum_available_bytes=64 * 1024 * 1024,
            elevated_available_bytes=512 * 1024 * 1024,
            high_available_bytes=320 * 1024 * 1024,
            critical_available_bytes=192 * 1024 * 1024,
            elevated_process_rss_bytes=384 * 1024 * 1024,
            high_process_rss_bytes=448 * 1024 * 1024,
            critical_process_rss_bytes=512 * 1024 * 1024,
        )
        environment = {
            "system_available_bytes": 1024 * 1024 * 1024,
            "cgroup_available_bytes": None,
            "effective_available_bytes": 1024 * 1024 * 1024,
            "process_rss_bytes": 1024 * 1024,
            "system_total_bytes": 2 * 1024 * 1024 * 1024,
        }
        return MemoryResourceManager(config, memory_reader=lambda: environment.copy())

    async def test_memory_is_reserved_before_lazy_payload_factory_runs(self):
        manager = self._resource_manager()
        scheduler = FairUploadScheduler(
            1, memory_manager=manager, payload_reservation_bytes=2048,
            resource_category="test_upload_payload",
        )
        sending = asyncio.Event()
        finish = asyncio.Event()

        async def load():
            self.assertEqual(manager.reserved_bytes, 2048)
            return bytearray(1024)

        async def send(payload):
            self.assertEqual(manager.reserved_bytes, 2048)
            sending.set()
            await finish.wait()
            return len(payload)

        task = asyncio.create_task(scheduler.submit(object(), load, send))
        await asyncio.wait_for(sending.wait(), 2)
        snapshot = await manager.snapshot()
        self.assertEqual(snapshot["reserved_bytes"], 2048)
        self.assertEqual(snapshot["reservations"][0]["category"], "test_upload_payload")
        self.assertEqual(scheduler.active_payload_count, 1)
        self.assertEqual(scheduler.active_payload_bytes, 1024)
        finish.set()
        self.assertEqual(await asyncio.wait_for(task, 2), 1024)
        self.assertEqual(manager.reserved_bytes, 0)
        self.assertEqual(scheduler.active_payload_count, 0)
        self.assertEqual(scheduler.active_payload_bytes, 0)

    async def test_memory_reservation_released_after_factory_error_and_cancellation(self):
        manager = self._resource_manager()
        scheduler = FairUploadScheduler(
            1, memory_manager=manager, payload_reservation_bytes=2048,
        )

        async def fail_load():
            async def load():
                raise OSError("load failed")
            async def send(payload):
                return "unused"
            return await scheduler.submit("failure", load, send)

        with self.assertRaisesRegex(OSError, "load failed"):
            await fail_load()
        self.assertEqual(manager.reserved_bytes, 0)

        entered = asyncio.Event()
        async def load():
            return bytearray(512)
        async def send(payload):
            entered.set()
            await asyncio.Event().wait()
        task = asyncio.create_task(scheduler.submit("cancel", load, send))
        await asyncio.wait_for(entered.wait(), 2)
        self.assertEqual(manager.reserved_bytes, 2048)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        for _ in range(20):
            if manager.reserved_bytes == 0:
                break
            await asyncio.sleep(0)
        self.assertEqual(manager.reserved_bytes, 0)
    async def test_already_admitted_upload_can_continue_under_critical_pressure(self):
        config = ResourceManagerConfig(
            budget_bytes=512 * 1024 * 1024,
            emergency_headroom_bytes=256 * 1024 * 1024,
            minimum_available_bytes=64 * 1024 * 1024,
            continuation_min_available_bytes=64 * 1024 * 1024,
            elevated_available_bytes=512 * 1024 * 1024,
            high_available_bytes=320 * 1024 * 1024,
            critical_available_bytes=192 * 1024 * 1024,
            elevated_process_rss_bytes=384 * 1024 * 1024,
            high_process_rss_bytes=448 * 1024 * 1024,
            critical_process_rss_bytes=512 * 1024 * 1024,
        )
        environment = {
            "system_available_bytes": 128 * 1024 * 1024,
            "cgroup_available_bytes": None,
            "effective_available_bytes": 128 * 1024 * 1024,
            "process_rss_bytes": 1024 * 1024,
            "system_total_bytes": 1024 * 1024 * 1024,
        }
        manager = MemoryResourceManager(config, memory_reader=lambda: environment.copy())
        self.assertEqual(manager.pressure.value, "CRITICAL")
        with self.assertRaises(asyncio.TimeoutError):
            await manager.reserve(256 * 1024, category="new-operation", timeout=0.01)

        scheduler = FairUploadScheduler(
            1, memory_manager=manager, payload_reservation_bytes=512 * 1024,
            resource_priority=90, resource_continuation=True,
        )
        async def load():
            self.assertEqual(manager.reserved_bytes, 512 * 1024)
            return b"continuation-payload"
        async def send(payload):
            return str(len(payload))

        result = await asyncio.wait_for(scheduler.submit(object(), load, send), 1)
        self.assertEqual(result, str(len(b"continuation-payload")))
        self.assertEqual(manager.reserved_bytes, 0)
    async def test_waiting_jobs_do_not_load_or_retain_payloads(self):
        scheduler = FairUploadScheduler(48)
        release = asyncio.Event()
        full = asyncio.Event()
        loaded = 0

        async def submit(index):
            async def load():
                nonlocal loaded
                loaded += 1
                return bytearray(1024 * 1024)

            async def send(payload):
                if scheduler.active_count == 48:
                    full.set()
                await release.wait()
                return len(payload)

            return await scheduler.submit(index, load, send)

        tasks = [asyncio.create_task(submit(index)) for index in range(80)]
        await asyncio.wait_for(full.wait(), 2)
        self.assertEqual(loaded, 48)
        self.assertEqual(scheduler.pending_count, 32)
        release.set()
        await asyncio.gather(*tasks)
        self.assertEqual(loaded, 80)

    async def test_out_of_order_completions_keep_part_reference_order(self):
        scheduler = FairUploadScheduler(4)
        results = {}

        async def submit(index, delay):
            async def load():
                return index

            async def send(payload):
                await asyncio.sleep(delay)
                return f"message-{payload}"

            reference = await scheduler.submit(object(), load, send)
            results[index] = reference

        await asyncio.gather(
            *(submit(index, delay) for index, delay in enumerate((0.04, 0.01, 0.03, 0.0)))
        )
        self.assertEqual(
            [results[index] for index in sorted(results)],
            ["message-0", "message-1", "message-2", "message-3"],
        )

    async def test_same_producer_is_round_robin_fair_with_other_producers(self):
        scheduler = FairUploadScheduler(1)
        release = [asyncio.Event() for _ in range(4)]
        started = []
        second_entered = asyncio.Event()

        async def submit(producer, index):
            async def load():
                return index

            async def send(payload):
                started.append((producer, payload))
                if payload == 3:
                    second_entered.set()
                await release[payload].wait()
                return payload

            return await scheduler.submit(producer, load, send)

        first_producer = object()
        second_producer = object()
        tasks = [
            asyncio.create_task(submit(first_producer, 0)),
            asyncio.create_task(submit(first_producer, 1)),
            asyncio.create_task(submit(first_producer, 2)),
        ]
        await asyncio.sleep(0)
        tasks.append(asyncio.create_task(submit(second_producer, 3)))
        await asyncio.sleep(0)
        release[0].set()
        await asyncio.sleep(0)
        release[1].set()
        await asyncio.wait_for(second_entered.wait(), 2)
        self.assertIn((second_producer, 3), started)
        for event in release:
            event.set()
        await asyncio.gather(*tasks)


    async def test_download_attachment_uses_single_buffer_and_validates_bounds(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from aiohttp import ClientTimeout
        from core.discord_storage import Discord
        from core.resources.manager import resource_manager

        payload = b"a" * (700 * 1024 + 17)
        class Content:
            async def iter_chunked(self, size):
                self.chunk_sizes = []
                for offset in range(0, len(payload), size):
                    chunk = payload[offset:offset + size]
                    self.chunk_sizes.append(len(chunk))
                    yield chunk
        content = Content()
        response = SimpleNamespace(status=200, content=content)
        class ResponseContext:
            async def __aenter__(self): return response
            async def __aexit__(self, *args): return False
        session = SimpleNamespace(get=lambda *args, **kwargs: ResponseContext())
        before = resource_manager.reserved_bytes
        with patch.object(Discord, "_get_download_session", new=AsyncMock(return_value=session)):
            data = await Discord._download_attachment("https://example.invalid/file", ClientTimeout(total=None), len(payload))
        self.assertEqual(data, payload)
        self.assertEqual(resource_manager.reserved_bytes, before)
        self.assertTrue(max(content.chunk_sizes) <= 256 * 1024)

    async def test_download_attachment_rejects_overlong_and_short_payloads(self):
        from unittest.mock import AsyncMock
        from aiohttp import ClientTimeout
        from core.discord_storage import Discord

        async def run(payload, expected):
            class Content:
                async def iter_chunked(self, size):
                    yield payload
            response = type("Response", (), {"status": 200, "content": Content()})()
            class Context:
                async def __aenter__(self): return response
                async def __aexit__(self, *args): return False
            session = type("Session", (), {"get": lambda self, *args, **kwargs: Context()})()
            with patch.object(Discord, "_get_download_session", new=AsyncMock(return_value=session)):
                return await Discord._download_attachment("https://example.invalid/file", ClientTimeout(total=None), expected)

        with self.assertRaisesRegex(OSError, "exceeded expected length"):
            await run(b"too-long", 3)
        with self.assertRaisesRegex(OSError, "expected 8"):
            await run(b"short", 8)

    async def test_download_attachment_rejects_empty_response(self):
        from unittest.mock import AsyncMock
        from aiohttp import ClientTimeout
        from core.discord_storage import Discord

        class Content:
            async def iter_chunked(self, size):
                if False:
                    yield b""
        class Context:
            async def __aenter__(self): return type("Response", (), {"status": 200, "content": Content()})()
            async def __aexit__(self, *args): return False
        session = type("Session", (), {"get": lambda self, *args, **kwargs: Context()})()
        with patch.object(Discord, "_get_download_session", new=AsyncMock(return_value=session)):
            with self.assertRaisesRegex(OSError, "empty attachment"):
                await Discord._download_attachment("https://example.invalid/file", ClientTimeout(total=None), None)

    async def test_download_attachment_accepts_response_without_content_length(self):
        from unittest.mock import AsyncMock
        from aiohttp import ClientTimeout
        from core.discord_storage import Discord

        payload = b"attachment-without-length"
        class Content:
            async def iter_chunked(self, size):
                yield payload
        class Context:
            async def __aenter__(self):
                return type("Response", (), {"status": 200, "content": Content()})()
            async def __aexit__(self, *args):
                return False
        session = type("Session", (), {"get": lambda self, *args, **kwargs: Context()})()
        with patch.object(Discord, "_get_download_session", new=AsyncMock(return_value=session)):
            data = await Discord._download_attachment(
                "https://example.invalid/file", ClientTimeout(total=None), None,
            )
        self.assertEqual(data, payload)


if __name__ == "__main__":
    unittest.main()
