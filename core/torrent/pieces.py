"""Piece-aware torrent part planning and progressive upload primitives.

A part is eligible only after every libtorrent piece intersecting its absolute
torrent byte range is complete and hash-verified. Payload bytes are obtained
through read_piece_alert, not by reading a file that libtorrent may still be
writing. Native staging is retained until the handle is closed and every part
has been acknowledged; no unsafe per-piece truncation is attempted.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from time import monotonic
from typing import Callable

from core.transfers.progress import (UPLOAD_PART_ATTEMPT_TIMEOUT_SECONDS, UPLOAD_PART_MAX_ATTEMPTS, chunk_payload_slot, upload_retry_delay)


def torrent_peak_staging_requirement(file_size: int, piece_length: int) -> int:
    """Peak native disk bytes: selected file plus two possible boundary pieces.

    Libtorrent can retain unselected neighbor bytes from the first and last
    selected pieces in its per-torrent part-file. The part-file lives inside the
    same task root, so both boundary allowances belong to this file's lease.
    The Upload Manager adds its filesystem-allocation safety margin separately.
    """
    size = int(file_size)
    piece = int(piece_length)
    if size < 0 or piece <= 0:
        raise ValueError("Torrent file size must be non-negative and piece length positive")
    return size + (2 * piece if size else 0)


@dataclass(frozen=True, slots=True)
class TorrentPart:
    """One immutable file-relative upload range and its absolute torrent pieces."""

    index: int
    offset: int
    length: int
    pieces: tuple[int, ...]


class TorrentPieceLayout:
    """Map file-relative Discord parts to the absolute libtorrent piece indexes."""

    def __init__(self, file_offset: int, file_size: int, piece_length: int, chunk_size: int):
        self.file_offset = int(file_offset)
        self.file_size = int(file_size)
        self.piece_length = int(piece_length)
        self.chunk_size = int(chunk_size)
        if self.file_offset < 0 or self.file_size < 0:
            raise ValueError("Torrent file offset and size must be non-negative")
        if self.piece_length <= 0 or self.chunk_size <= 0:
            raise ValueError("Torrent piece length and upload chunk size must be positive")

        parts = []
        for index, offset in enumerate(range(0, self.file_size, self.chunk_size)):
            length = min(self.chunk_size, self.file_size - offset)
            absolute_start = self.file_offset + offset
            absolute_end = absolute_start + length
            first_piece = absolute_start // self.piece_length
            last_piece = (absolute_end - 1) // self.piece_length
            parts.append(TorrentPart(
                index=index,
                offset=offset,
                length=length,
                pieces=tuple(range(first_piece, last_piece + 1)),
            ))
        self.parts = tuple(parts)
        if sum(part.length for part in self.parts) != self.file_size:
            raise RuntimeError("Torrent part layout does not cover the selected file exactly")

        if self.file_size:
            first_piece = self.file_offset // self.piece_length
            last_piece = (self.file_offset + self.file_size - 1) // self.piece_length
            self.file_pieces = tuple(range(first_piece, last_piece + 1))
        else:
            self.file_pieces = ()

    def part_ready(self, handle, part: TorrentPart) -> bool:
        """have_piece() is the readiness gate; file_progress is never sufficient."""
        return all(bool(handle.have_piece(piece)) for piece in part.pieces)

    def ready_parts(self, handle, submitted: set[int]) -> tuple[TorrentPart, ...]:
        """Return every independently-ready, not-yet-submitted part.

        Readiness is local to a part: all of its overlapping absolute torrent
        pieces must be complete and hash-verified. No earlier part or upload
        acknowledgement is required. The submitted set is the dispatch
        de-duplication boundary and is updated by the uploader before scheduling.
        """
        return tuple(
            part for part in self.parts
            if part.index not in submitted and self.part_ready(handle, part)
        )

    def all_pieces_ready(self, handle) -> bool:
        return all(bool(handle.have_piece(piece)) for piece in self.file_pieces)


class TorrentPieceReadError(RuntimeError):
    """A transient libtorrent piece-read failure safe to retry by part index."""


class TorrentPieceReader:
    """Read verified piece buffers from libtorrent without racing native writes."""

    def __init__(self, handle, session, layout: TorrentPieceLayout, *, timeout: float = 45.0):
        self.handle = handle
        self.session = session
        self.layout = layout
        self.timeout = float(timeout)
        self._request_lock = asyncio.Lock()
        self._alert_lock = asyncio.Lock()
        self._readable_pieces: set[int] = set()
        # One full piece at most per selected-file reader. This small cache is
        # consumed into the destination part buffer and then released.
        self._piece_cache: OrderedDict[int, bytes] = OrderedDict()
        self._pending_reads: dict[int, asyncio.Future[bytes]] = {}
        self._closed = False

    @staticmethod
    def _has_error(error) -> bool:
        if error is None:
            return False
        value = getattr(error, "value", None)
        value = value() if callable(value) else value
        if value is not None:
            try:
                return int(value) != 0
            except (TypeError, ValueError, OverflowError):
                pass
        message = getattr(error, "message", None)
        message = message() if callable(message) else message
        if str(message or "").strip().lower() in {"success", "success: 0"}:
            return False
        return bool(error)

    @staticmethod
    def _alert_bytes(alert, piece: int) -> bytes:
        error = getattr(alert, "error", getattr(alert, "ec", None))
        if TorrentPieceReader._has_error(error):
            raise TorrentPieceReadError(f"libtorrent could not read verified torrent piece {piece}: {error}")
        buffer = getattr(alert, "buffer", None)
        size = int(getattr(alert, "size", 0) or 0)
        if buffer is None or size <= 0:
            raise TorrentPieceReadError(f"libtorrent returned an empty buffer for verified torrent piece {piece}")
        try:
            view = memoryview(buffer)
            if view.nbytes < size:
                raise RuntimeError(
                    f"libtorrent returned a truncated torrent piece {piece}: expected={size}, got={view.nbytes}"
                )
            # Convert the exact exported range once. Do not slice a second
            # immutable bytes object after copying a potentially oversized view.
            data = view[:size].tobytes()
        except RuntimeError:
            raise
        except (TypeError, ValueError, BufferError) as error:
            raise TorrentPieceReadError(f"libtorrent returned an invalid buffer for torrent piece {piece}") from error
        if len(data) != size:
            raise RuntimeError(
                f"libtorrent returned a truncated torrent piece {piece}: expected={size}, got={len(data)}"
            )
        return data

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("Torrent piece reader is closed")

    async def _dispatch_alerts(self) -> None:
        """Resolve pending piece reads from the native session alert queue."""
        self._ensure_open()
        async with self._alert_lock:
            self._ensure_open()
            for alert in self.session.pop_alerts():
                name = type(alert).__name__
                if name == "read_piece_alert":
                    piece = int(alert.piece)
                    try:
                        data = self._alert_bytes(alert, piece)
                    except Exception as error:
                        data = None
                        failure = error
                    else:
                        failure = None
                    async with self._request_lock:
                        future = self._pending_reads.pop(piece, None)
                        if future is not None and not future.done():
                            if failure is not None:
                                future.set_exception(failure)
                            else:
                                self._piece_cache[piece] = data
                                self._piece_cache.move_to_end(piece)
                                while len(self._piece_cache) > 1:
                                    self._piece_cache.popitem(last=False)
                                future.set_result(data)
                elif name in {"file_error_alert", "hash_failed_alert"}:
                    failure = RuntimeError(
                        "libtorrent reported a torrent storage or hash failure while reading a verified piece"
                    )
                    async with self._request_lock:
                        pending = tuple(self._pending_reads.values())
                        self._pending_reads.clear()
                        for future in pending:
                            if not future.done():
                                future.set_exception(failure)

    async def _read_piece(self, piece: int) -> bytes:
        self._ensure_open()
        if not self.handle.have_piece(piece):
            raise RuntimeError(f"Torrent piece {piece} is not complete and hash-verified")
        if piece not in self._readable_pieces:
            raise RuntimeError(f"Torrent piece {piece} has not been prepared for native reading")
        async with self._request_lock:
            self._ensure_open()
            cached = self._piece_cache.get(piece)
            if cached is not None:
                self._piece_cache.move_to_end(piece)
                return cached
            future = self._pending_reads.get(piece)
            if future is None:
                future = asyncio.get_running_loop().create_future()
                self._pending_reads[piece] = future
                try:
                    self.handle.read_piece(piece)
                except Exception as error:
                    self._pending_reads.pop(piece, None)
                    failure = RuntimeError(f"Could not request verified torrent piece {piece}")
                    future.set_exception(failure)
                    future.exception()
                    raise failure from error

        deadline = monotonic() + self.timeout
        try:
            while not future.done() and monotonic() < deadline:
                self._ensure_open()
                await self._dispatch_alerts()
                if not future.done():
                    await asyncio.sleep(0.005)
            if not future.done():
                async with self._request_lock:
                    if self._pending_reads.get(piece) is future:
                        self._pending_reads.pop(piece, None)
                    if not future.done():
                        future.set_exception(TimeoutError(f"Timed out reading verified torrent piece {piece}"))
            return await asyncio.shield(future)
        except BaseException:
            # A cancelled/failed part must not leave a pending future pinning a
            # full piece buffer after its consumer has gone away.
            async with self._request_lock:
                if self._pending_reads.get(piece) is future:
                    self._pending_reads.pop(piece, None)
                if future.done() and not future.cancelled():
                    try:
                        future.exception()
                    except Exception:
                        pass
                self._piece_cache.pop(piece, None)
            raise

    async def prepare_verified_pieces(self, pieces: set[int] | tuple[int, ...]) -> None:
        """Allow reads of complete, hash-verified pieces without flushing the cache.

        libtorrent's read_piece() is itself an asynchronous storage read and
        completes through read_piece_alert. Await that operation instead of
        forcing a torrent-wide cache flush before every progressive upload
        batch. Repeated flush_cache() calls flush the entire torrent cache and
        close file handles, adding expensive disk barriers to the hot path.
        Reserve flush_cache() for final native handle shutdown, where the
        importer must verify the staged file on disk.
        """
        self._ensure_open()
        required = {int(piece) for piece in pieces}
        if not required:
            return
        if any(not self.handle.have_piece(piece) for piece in required):
            raise RuntimeError("Cannot read a torrent piece before it is complete and hash-verified")
        self._readable_pieces.update(required)

    async def read_part(self, part: TorrentPart) -> bytes | memoryview:
        """Assemble one file-relative part into one scheduler-owned backing buffer.

        A read-only memoryview keeps the assembled 10 MiB payload in one buffer.
        The shared Discord scheduler holds the memory reservation before this
        factory runs and owns the view until the file wrapper has closed.
        """
        self._ensure_open()
        if not self.layout.part_ready(self.handle, part):
            raise RuntimeError(f"Torrent upload part {part.index + 1} was requested before all pieces were ready")
        if not set(part.pieces).issubset(self._readable_pieces):
            raise RuntimeError(f"Torrent upload part {part.index + 1} has not been prepared for native reading")
        if part.length <= 0:
            return b""
        if not self.layout.part_ready(self.handle, part):
            raise RuntimeError(f"Torrent upload part {part.index + 1} lost piece readiness")

        absolute_start = self.layout.file_offset + part.offset
        absolute_end = absolute_start + part.length
        payload = bytearray(part.length)
        copied = 0
        try:
            for piece in part.pieces:
                piece_data = await self._read_piece(piece)
                piece_start = piece * self.layout.piece_length
                overlap_start = max(absolute_start, piece_start)
                overlap_end = min(absolute_end, piece_start + len(piece_data))
                if overlap_end <= overlap_start:
                    raise RuntimeError(f"Verified torrent piece {piece} does not cover its expected byte range")
                source_start = overlap_start - piece_start
                destination_start = overlap_start - absolute_start
                amount = overlap_end - overlap_start
                if source_start < 0 or source_start + amount > len(piece_data):
                    raise RuntimeError(f"Verified torrent piece {piece} returned an incomplete file range")
                payload_view = memoryview(payload)
                payload_view[destination_start:destination_start + amount] = memoryview(piece_data)[source_start:source_start + amount]
                del payload_view
                copied += amount
                # The completed part owns this range; release the full piece
                # buffer immediately so a part task does not retain both.
                async with self._request_lock:
                    self._piece_cache.pop(piece, None)
            if copied != part.length:
                raise RuntimeError(
                    f"Torrent part {part.index + 1} assembled {copied} bytes; expected {part.length}"
                )
            # The view is read-only: callers can read/seek it through the
            # existing upload file adapter but cannot mutate the payload.
            return memoryview(payload).toreadonly()
        except BaseException:
            # Failed reads/cancellation must not leave either the piece cache
            # or an incomplete part buffer reachable from reader state.
            payload = None
            raise

    async def close(self) -> None:
        """Reject new reads and drain all read futures before native handle removal."""
        if self._closed:
            return
        self._closed = True
        async with self._request_lock:
            pending = tuple(self._pending_reads.values())
            self._pending_reads.clear()
            self._piece_cache.clear()
            self._readable_pieces.clear()
            # The uploader can remain reachable for progress/reference
            # finalization after native handle removal. Drop both strong
            # references here so the detached session/handle can be reclaimed.
            self.handle = None
            self.session = None
            failure = RuntimeError("Torrent piece reader closed before native storage detached")
            for future in pending:
                if not future.done():
                    future.set_exception(failure)
        # All pending consumers are owned by ProgressiveTorrentUploader and
        # must be drained before reader close. Awaiting them here would invert
        # ownership and can deadlock if the uploader itself invokes close().
        return


class ProgressiveTorrentUploader:
    """Schedule newly-ready torrent parts on the shared Discord part scheduler."""

    def __init__(
        self,
        *,
        handle,
        session,
        layout: TorrentPieceLayout,
        storage,
        filename: str,
        progress,
        producer,
        on_acknowledged: Callable[[int], None] | None = None,
        retry_delay: float = 2.0,
    ):
        self.layout = layout
        self.reader = TorrentPieceReader(handle, session, layout)
        self.storage = storage
        self.filename = filename
        self.progress = progress
        self.producer = producer
        self.on_acknowledged = on_acknowledged
        self.retry_delay = max(0.0, float(retry_delay))
        self.submitted: set[int] = set()
        self.references: dict[int, str] = {}
        self.uploaded_bytes = 0
        # Bound producer-side task objects. Discord's shared scheduler remains
        # the authoritative process-wide 48-payload limit; this is only a
        # per-uploader dispatch batch bound, not another upload semaphore.
        self._max_scheduled_parts = max(
            1, int(getattr(storage, "MAX_PARALLEL_UPLOADS", 48)),
        )
        self._tasks: dict[int, asyncio.Task] = {}
        self._dispatch_lock = asyncio.Lock()

    @property
    def complete(self) -> bool:
        return (
            len(self.references) == len(self.layout.parts)
            and not self._tasks
            and self.uploaded_bytes == self.layout.file_size
        )

    async def submit_ready_parts(self) -> int:
        """Dispatch every newly-ready part as capacity becomes available.

        Parts are independent: a later part is not held behind an earlier
        download or acknowledgement. Producer task creation is kept bounded;
        Discord's shared fair scheduler separately enforces the application-wide
        48 active-payload limit and lazily invokes each payload factory.
        """
        # The native flush is an await point. Serialize readiness discovery through
        # task registration so concurrent pollers cannot both dispatch the same part.
        async with self._dispatch_lock:
            available = self._max_scheduled_parts - len(self._tasks)
            if available <= 0:
                return 0
            ready = self.layout.ready_parts(self.reader.handle, self.submitted)
            if not ready:
                return 0
            dispatch = ready[:available]
            required_pieces = {
                piece for part in dispatch for piece in part.pieces
            }
            await self.reader.prepare_verified_pieces(required_pieces)
            added = 0
            for part in dispatch:
                if part.index in self.submitted:
                    continue
                self.submitted.add(part.index)
                self._tasks[part.index] = asyncio.create_task(self._upload_part(part))
                added += 1
            return added

    async def _upload_part(self, part: TorrentPart) -> str:
        part_number = part.index + 1
        filename = f"{self.filename}.part{part_number:03d}"
        for attempt in range(1, UPLOAD_PART_MAX_ATTEMPTS + 1):
            schedule = getattr(self.storage, "upload_part", None)
            try:
                if callable(schedule):
                    reference = await asyncio.wait_for(
                        schedule(
                            lambda: self.reader.read_part(part),
                            filename,
                            self.progress,
                            producer=self.producer,
                        ),
                        timeout=UPLOAD_PART_ATTEMPT_TIMEOUT_SECONDS,
                    )
                else:
                    # Compatibility adapters cannot defer payload reads until
                    # scheduler admission. Use the existing shared payload
                    # budget rather than retaining an unbounded set of chunks.
                    async with chunk_payload_slot(self.storage):
                        payload = await self.reader.read_part(part)
                        # Legacy adapters that expose only upload() predate
                        # the scheduler's bytes-like payload contract. Preserve
                        # their immutable-bytes API; production Discord uses
                        # upload_part() above and keeps the single backing view.
                        if isinstance(payload, memoryview):
                            payload = payload.tobytes()
                        reference = await asyncio.wait_for(
                            self.storage.upload(payload, filename, self.progress),
                            timeout=UPLOAD_PART_ATTEMPT_TIMEOUT_SECONDS,
                        )
            except Exception as error:
                # A piece reader can be imported by more than one legacy module
                # path in mixed test/runtime launchers. Match the dedicated
                # exception by its class hierarchy name as well as identity,
                # while leaving arbitrary RuntimeError/storage failures terminal.
                retryable_piece_read = any(
                    base.__name__ == "TorrentPieceReadError"
                    for base in type(error).__mro__
                )
                if not isinstance(error, (OSError, TimeoutError)) and not retryable_piece_read:
                    raise
                if attempt >= UPLOAD_PART_MAX_ATTEMPTS:
                    raise RuntimeError(
                        f"{self.storage.NAME} upload failed for torrent part {part_number} "
                        f"after {UPLOAD_PART_MAX_ATTEMPTS} attempts "
                        f"(last error: {type(error).__name__}: {error})"
                    ) from error
                # The failed worker released its payload and RAM reservation.
                # Retry the same verified part index with fresh bytes.
                await asyncio.sleep(max(self.retry_delay, upload_retry_delay(attempt)))
            else:
                if not isinstance(reference, str) or not reference:
                    raise RuntimeError(
                        f"{self.storage.NAME} must return a non-empty Discord reference for {filename}"
                    )
                return reference
        raise RuntimeError(f"Upload retry policy exited unexpectedly for {filename}")

    async def collect_completed(self) -> int:
        """Collect finished part tasks without retaining failed task/payload state."""
        completed = 0
        failure: BaseException | None = None
        for index, task in tuple(self._tasks.items()):
            if not task.done():
                continue
            del self._tasks[index]
            try:
                reference = task.result()
            except BaseException as error:
                # A terminal task failure must not leave the part marked as
                # submitted forever. The caller fails this file worker, while
                # cleanup can now drain siblings and clear all producer state.
                self.submitted.discard(index)
                if failure is None:
                    failure = error
                continue
            if index in self.references:
                raise RuntimeError(f"Duplicate torrent upload acknowledgement for part {index + 1}")
            part = self.layout.parts[index]
            self.references[index] = reference
            self.uploaded_bytes += part.length
            completed += part.length
            if self.on_acknowledged is not None:
                self.on_acknowledged(self.uploaded_bytes)
        if failure is not None:
            raise failure
        return completed

    def ordered_references(self) -> list[str]:
        """Validate all acknowledgements and return references in file byte order."""
        expected_parts = len(self.layout.parts)
        expected_bytes = sum(part.length for part in self.layout.parts)
        if self._tasks or len(self.references) != expected_parts:
            raise RuntimeError(
                f"Torrent upload acknowledged {len(self.references)}/{expected_parts} parts"
            )
        if self.uploaded_bytes != self.layout.file_size or expected_bytes != self.layout.file_size:
            raise RuntimeError(
                f"Torrent upload acknowledged {self.uploaded_bytes} bytes; expected {self.layout.file_size}"
            )
        if set(self.references) != set(range(expected_parts)):
            raise RuntimeError("Torrent upload acknowledgements contain missing or unexpected part indexes")
        return [self.references[index] for index in range(expected_parts)]

    async def close(self) -> None:
        """Cancel and drain part uploads and native piece readers before handle removal."""
        pending = tuple(self._tasks.values())
        for task in pending:
            if not task.done():
                task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._tasks.clear()
        await self.reader.close()
        self.submitted.clear()
