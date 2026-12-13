"""Integration regressions for ordinary staged uploads sharing the global scheduler."""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from core.transfers.progress import Progress, upload_growing_file
from core.transfers.upload_scheduler import FairUploadScheduler


ROOT = Path(__file__).resolve().parents[1]


class _SharedStorage:
    """Small storage adapter that exercises upload_growing_file's real scheduler contract."""

    MAX_SIZE = 4
    MAX_PARALLEL_UPLOADS = 48
    NAME = "Discord"
    scheduler: FairUploadScheduler[bytes, str]
    active = 0
    peak = 0
    loaded = 0
    full: asyncio.Event
    release: asyncio.Event

    @classmethod
    async def upload_part(cls, payload_factory, filename, progress, *, producer=None):
        async def load_payload():
            cls.loaded += 1
            return await payload_factory()

        async def send_payload(payload: bytes) -> str:
            cls.active += 1
            cls.peak = max(cls.peak, cls.active)
            if cls.active == cls.MAX_PARALLEL_UPLOADS:
                cls.full.set()
            try:
                await cls.release.wait()
                part_index = int(filename.rsplit(".part", 1)[1].split(".", 1)[0])
                # Deliberately finish chunks out of order. The final metadata
                # references must still follow the original part indexes.
                await asyncio.sleep((part_index % 7) * 0.0005)
                return f"{filename.rsplit('.part', 1)[0]}:{part_index}"
            finally:
                cls.active -= 1

        return await cls.scheduler.submit(
            producer if producer is not None else progress,
            load_payload,
            send_payload,
        )


class OrdinaryUploadSchedulerTests(unittest.IsolatedAsyncioTestCase):
    async def test_ordinary_upload_retries_transient_errors_then_completes(self):
        class RetryStorage:
            NAME = "retry-storage"
            MAX_SIZE = 4
            MAX_PARALLEL_UPLOADS = 1

            def __init__(self):
                self.attempts = 0

            async def upload_part(self, payload_factory, filename, progress, *, producer=None):
                await payload_factory()
                self.attempts += 1
                if self.attempts < 3:
                    raise OSError("temporary network failure")
                return "channel/message-1"

        storage = RetryStorage()
        from core.transfers import progress as progress_module
        with TemporaryDirectory() as temporary, patch(
            "core.file_metadata.describe_local", new=AsyncMock(return_value=None)
        ), patch.object(progress_module, "UPLOAD_PART_MAX_ATTEMPTS", 3), patch.object(
            progress_module, "UPLOAD_PART_ATTEMPT_TIMEOUT_SECONDS", 0.05
        ):
            path = Path(temporary) / "retry.bin"
            path.write_bytes(b"data")
            file = SimpleNamespace(name=path.name, username="retry-test", size=0,
                                   type="application/octet-stream", links=[], description=None,
                                   metadata_checked=False)
            progress = Progress(file.name, "Uploading", 4)
            async for _ in upload_growing_file(file, path, storage, progress, total_size=4):
                pass
        self.assertEqual(storage.attempts, 3)
        self.assertEqual(file.links, ["channel/message-1"])
        self.assertEqual(progress.transfer, 4)

    async def test_ordinary_upload_deadline_and_retry_limit_prevent_permanent_stall(self):
        class HangingStorage:
            NAME = "hanging-storage"
            MAX_SIZE = 4
            MAX_PARALLEL_UPLOADS = 1

            def __init__(self):
                self.attempts = 0

            async def upload_part(self, payload_factory, filename, progress, *, producer=None):
                await payload_factory()
                self.attempts += 1
                await asyncio.Event().wait()

        storage = HangingStorage()
        from core.transfers import progress as progress_module
        with TemporaryDirectory() as temporary, patch(
            "core.file_metadata.describe_local", new=AsyncMock(return_value=None)
        ), patch.object(progress_module, "UPLOAD_PART_MAX_ATTEMPTS", 3), patch.object(
            progress_module, "UPLOAD_PART_ATTEMPT_TIMEOUT_SECONDS", 0.01
        ):
            path = Path(temporary) / "hanging.bin"
            path.write_bytes(b"data")
            file = SimpleNamespace(name=path.name, username="retry-test", size=0,
                                   type="application/octet-stream", links=[], description=None,
                                   metadata_checked=False)
            progress = Progress(file.name, "Uploading", 4)
            with self.assertRaisesRegex(RuntimeError, "after 3 attempts"):
                async for _ in upload_growing_file(file, path, storage, progress, total_size=4):
                    pass
        self.assertEqual(storage.attempts, 3)


    async def test_mixed_ordinary_sources_share_exactly_48_slots_and_keep_ordered_progress(self):
        _SharedStorage.scheduler = FairUploadScheduler(48)
        _SharedStorage.active = 0
        _SharedStorage.peak = 0
        _SharedStorage.loaded = 0
        _SharedStorage.full = asyncio.Event()
        _SharedStorage.release = asyncio.Event()

        source_names = ("browser", "direct-http", "google-drive", "youtube")
        chunk_count = 60
        chunk_size = _SharedStorage.MAX_SIZE

        with TemporaryDirectory() as temporary, patch(
            "core.file_metadata.describe_local", new=AsyncMock(return_value=None)
        ):
            root = Path(temporary)
            jobs = []
            files = []
            progresses = []

            for source_index, source_name in enumerate(source_names, start=1):
                path = root / f"{source_name}.bin"
                path.write_bytes(bytes([source_index]) * chunk_count * chunk_size)
                file = SimpleNamespace(
                    name=path.name,
                    username="scheduler-test",
                    size=0,
                    type="application/octet-stream",
                    links=[],
                    description=None,
                    metadata_checked=False,
                )
                progress = Progress(file.name, "Uploading", chunk_count * chunk_size)
                files.append(file)
                progresses.append(progress)

                async def run_upload(file=file, path=path, progress=progress):
                    async for _ in upload_growing_file(
                        file,
                        path,
                        _SharedStorage,
                        progress,
                        total_size=path.stat().st_size,
                    ):
                        pass

                jobs.append(asyncio.create_task(run_upload()))

            await asyncio.wait_for(_SharedStorage.full.wait(), timeout=3)
            self.assertEqual(_SharedStorage.active, 48)
            self.assertEqual(_SharedStorage.scheduler.active_count, 48)
            # Payload factories run only after a slot has been granted.
            self.assertEqual(_SharedStorage.loaded, 48)

            _SharedStorage.release.set()
            await asyncio.wait_for(asyncio.gather(*jobs), timeout=10)

        self.assertEqual(_SharedStorage.peak, 48)
        self.assertEqual(_SharedStorage.active, 0)
        self.assertEqual(_SharedStorage.scheduler.active_count, 0)
        self.assertEqual(_SharedStorage.loaded, len(source_names) * chunk_count)

        for source_name, file, progress in zip(source_names, files, progresses):
            expected_size = chunk_count * chunk_size
            self.assertEqual(file.size, expected_size)
            self.assertEqual(progress.transfer, expected_size)
            self.assertEqual(progress.total, expected_size)
            self.assertEqual(
                file.links,
                [f"{source_name}.bin:{index}" for index in range(1, chunk_count + 1)],
            )

        # This is the parent-job aggregate byte invariant: every child contributes
        # only its acknowledged bytes, exactly once, regardless of completion order.
        self.assertEqual(
            sum(progress.transfer for progress in progresses),
            len(source_names) * chunk_count * chunk_size,
        )

    def test_ordinary_entrypoints_do_not_create_provider_upload_pools_or_bypass_file_upload(self):
        """Catch regressions where an ordinary source grows its own Discord sender."""

        ordinary_modules = (
            "core/ingestion/download.py",
            "core/ingestion/sources.py",
            "core/ingestion/http_directory.py",
            "core/ingestion/youtube_playlist.py",
            "backend/server/services/upload_state.py",
            "backend/server/routers/accounts.py",
            "backend/server/routers/directories.py",
        )
        for relative_path in ordinary_modules:
            source = (ROOT / relative_path).read_text(encoding="utf-8")
            tree = ast.parse(source, filename=relative_path)
            direct_upload_calls = [
                node for node in ast.walk(tree)
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "upload"
            ]
            self.assertEqual(
                direct_upload_calls,
                [],
                f"{relative_path} must submit ordinary parts through file_upload/Discord.upload_part",
            )

        transfer_source = (ROOT / "core/transfer.py").read_text(encoding="utf-8")
        transfer_tree = ast.parse(transfer_source)
        file_upload = next(
            node for node in transfer_tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "file_upload"
        )
        self.assertTrue(any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "upload_growing_file"
            for node in ast.walk(file_upload)
        ))

        download_source = (ROOT / "core/ingestion/download.py").read_text(encoding="utf-8")
        download_tree = ast.parse(download_source)
        direct_http = next(
            node for node in download_tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "download_unprocessed_link"
        )
        self.assertTrue(any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "file_upload"
            for node in ast.walk(direct_http)
        ))


if __name__ == "__main__":
    unittest.main()
