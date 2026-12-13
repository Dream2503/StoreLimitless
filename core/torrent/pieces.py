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

from core.utils import write_log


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
        """Return each newly ready part once, in original file order."""
        ready = []
        for part in self.parts:
            if part.index not in submitted and self.part_ready(handle, part):
                ready.append(part)
        return tuple(ready)

    def all_pieces_ready(self, handle) -> bool:
        return all(bool(handle.have_piece(piece)) for piece in self.file_pieces)


class TorrentDownloadWindow:
    """Make every selected-file piece eligible for libtorrent's peer-aware picker."""

    def __init__(self, handle, layout: TorrentPieceLayout, piece_count: int, *, chunks_ahead: int = 2, pieces_ahead: int = 8):
        self.handle = handle
        self.layout = layout
        self.piece_count = int(piece_count)
        # Keep old keyword arguments for call-site compatibility. The complete
        # selected file and its boundary allowance are already reserved on disk.
        self.chunks_ahead = max(1, int(chunks_ahead))
        self.pieces_ahead = max(1, int(pieces_ahead))
        self.window_bytes = self.chunks_ahead * layout.chunk_size + 2 * layout.piece_length
        self.uploaded_bytes = 0
        self.acknowledged_parts: set[int] = set()
        self.active_pieces: frozenset[int] = frozenset()
        self._priorities: tuple[int, ...] | None = None
        if self.piece_count < 0 or any(piece >= self.piece_count for piece in layout.file_pieces):
            raise ValueError("Torrent piece count does not cover the selected file")
        if not callable(getattr(handle, "prioritize_pieces", None)):
            raise RuntimeError("Installed libtorrent binding must support prioritize_pieces")
        self.update_priorities()

    def update_priorities(self) -> tuple[int, ...]:
        """Give every selected-file piece equal priority; disable all others."""
        priorities = [0] * self.piece_count
        for piece in self.layout.file_pieces:
            priorities[piece] = 4
        result = tuple(priorities)
        if result != self._priorities:
            if self.piece_count:
                self.handle.prioritize_pieces(list(result))
            self._priorities = result
        self.active_pieces = frozenset(
            piece for piece in self.layout.file_pieces if not self.handle.have_piece(piece)
        )
        return result

    def update_uploaded_bytes(self, uploaded_bytes: int) -> tuple[int, ...]:
        acknowledged = int(uploaded_bytes)
        if acknowledged < self.uploaded_bytes or acknowledged > self.layout.file_size:
            raise ValueError("Acknowledged torrent bytes must be monotonic and within the file size")
        self.uploaded_bytes = acknowledged
        return self.update_priorities()

    def acknowledge_part(self, part_index: int) -> int:
        """Count out-of-order acknowledgements by original part index."""
        index = int(part_index)
        if index < 0 or index >= len(self.layout.parts):
            raise ValueError("Acknowledged torrent part index is outside the file layout")
        self.acknowledged_parts.add(index)
        self.uploaded_bytes = sum(
            part.length for part in self.layout.parts if part.index in self.acknowledged_parts
        )
        self.update_priorities()
        return self.uploaded_bytes

    def piece_completed(self, piece: int) -> tuple[int, ...]:
        """Refresh missing-piece state after libtorrent verifies a piece."""
        if int(piece) not in self.layout.file_pieces:
            return tuple(self._priorities or ())
        self.active_pieces = frozenset(
            candidate for candidate in self.layout.file_pieces if not self.handle.have_piece(candidate)
        )
        return tuple(self._priorities or ())




class TorrentPieceRetryableError(OSError):
    """A hash-rejected piece that libtorrent may successfully download again."""


class TorrentPieceReader:
    """Read verified piece buffers from libtorrent without racing native writes."""

    def __init__(
        self, handle, session, layout: TorrentPieceLayout, *,
        staged_path=None, timeout: float = 45.0,
    ):
        self.handle = handle
        self.session = session
        self.layout = layout
        self.staged_path = staged_path
        self.timeout = float(timeout)
        self._request_lock = asyncio.Lock()
        self._alert_lock = asyncio.Lock()
        self._flush_lock = asyncio.Lock()
        self._flush_future: asyncio.Future | None = None
        self._flushed_pieces: set[int] = set()
        # The production torrent path reads hash-verified ranges from libtorrent's
        # disk-backed staging file. Keep the bounded piece cache only for the
        # compatibility/test reader that has no staging path.
        self._piece_cache: OrderedDict[int, bytes] = OrderedDict()
        self._pending_reads: dict[int, asyncio.Future[bytes]] = {}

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
            raise RuntimeError(f"libtorrent could not read verified torrent piece {piece}: {error}")
        buffer = getattr(alert, "buffer", None)
        size = int(getattr(alert, "size", 0) or 0)
        if buffer is None or size <= 0:
            raise RuntimeError(f"libtorrent returned an empty buffer for verified torrent piece {piece}")
        try:
            data = bytes(buffer)[:size]
        except (TypeError, ValueError, BufferError) as error:
            raise RuntimeError(f"libtorrent returned an invalid buffer for torrent piece {piece}") from error
        if len(data) != size:
            raise RuntimeError(
                f"libtorrent returned a truncated torrent piece {piece}: expected={size}, got={len(data)}"
            )
        return data

    def _alert_belongs_to_handle(self, alert) -> bool:
        """Ignore session alerts emitted for another torrent handle."""
        alert_handle = getattr(alert, "handle", None)
        if alert_handle is None:
            return False
        try:
            return bool(alert_handle == self.handle)
        except Exception:
            return alert_handle is self.handle

    @staticmethod
    def _alert_failure(alert, *, operation: str) -> Exception:
        """Preserve native libtorrent diagnostics instead of hiding the failing stage."""
        name = type(alert).__name__
        message = getattr(alert, "message", None)
        message = message() if callable(message) else message
        message = str(message or alert).strip()
        if name == "hash_failed_alert":
            piece = getattr(alert, "piece_index", getattr(alert, "piece", "unknown"))
            return RuntimeError(
                f"Torrent piece {piece} failed its hash check during {operation}: {message}"
            )
        if name == "file_error_alert":
            error = getattr(alert, "error", getattr(alert, "ec", None))
            filename = getattr(alert, "filename", None)
            filename = filename() if callable(filename) else filename
            op = getattr(alert, "op", None)
            return OSError(
                f"Torrent storage I/O failed during {operation}"
                f" (file={filename or 'unknown'}, op={op or 'unknown'}, error={error}): {message}"
            )
        return RuntimeError(f"Torrent native operation failed during {operation}: {message}")

    async def _fail_pending(self, failure: Exception) -> None:
        async with self._request_lock:
            pending = tuple(self._pending_reads.values())
            self._pending_reads.clear()
            for future in pending:
                if not future.done():
                    future.set_exception(failure)
        future = self._flush_future
        if future is not None and not future.done():
            future.set_exception(failure)

    async def _dispatch_alerts(self) -> None:
        """Demultiplex native alerts; peer hash rejects are retryable, not disk failures."""
        async with self._alert_lock:
            for alert in self.session.pop_alerts():
                name = type(alert).__name__
                if name in {"read_piece_alert", "cache_flushed_alert", "file_error_alert", "hash_failed_alert"}:
                    if not self._alert_belongs_to_handle(alert):
                        continue
                if name == "read_piece_alert":
                    piece = int(alert.piece)
                    try:
                        data = self._alert_bytes(alert, piece)
                    except Exception as error:
                        data, failure = None, error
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
                                while len(self._piece_cache) > 2:
                                    self._piece_cache.popitem(last=False)
                                future.set_result(data)
                elif name == "cache_flushed_alert":
                    future = self._flush_future
                    if future is not None and not future.done():
                        future.set_result(None)
                elif name == "hash_failed_alert":
                    # Libtorrent discards peer data that fails SHA verification
                    # and requests it again. Invalidate only the affected piece.
                    piece = int(getattr(alert, "piece_index", getattr(alert, "piece", -1)))
                    self._flushed_pieces.discard(piece)
                    self._piece_cache.pop(piece, None)
                    async with self._request_lock:
                        future = self._pending_reads.pop(piece, None)
                        if future is not None and not future.done():
                            message = getattr(alert, "message", None)
                            message = message() if callable(message) else message
                            future.set_exception(TorrentPieceRetryableError(
                                f"Torrent piece {piece} failed hash verification and must be re-downloaded: {str(message or alert)}"
                            ))
                elif name == "file_error_alert":
                    await self._fail_pending(
                        self._alert_failure(alert, operation="verified-piece read/flush")
                    )


    async def _read_piece(self, piece: int) -> bytes:
        if not self.handle.have_piece(piece):
            raise TorrentPieceRetryableError(
                f"Torrent piece {piece} is awaiting hash verification after a peer retry"
            )
        if piece not in self._flushed_pieces:
            raise TorrentPieceRetryableError(
                f"Torrent piece {piece} needs a fresh native cache flush"
            )
        async with self._request_lock:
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
        while not future.done() and monotonic() < deadline:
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

    async def flush_verified_pieces(self, pieces: set[int] | tuple[int, ...]) -> None:
        """Wait for hash-rejected pieces to be re-downloaded, then flush verified data."""
        required = {int(piece) for piece in pieces}
        if not required:
            return
        deadline = monotonic() + self.timeout
        async with self._flush_lock:
            while True:
                missing = {piece for piece in required if not self.handle.have_piece(piece)}
                if missing:
                    self._flushed_pieces.difference_update(missing)
                    for piece in missing:
                        self._piece_cache.pop(piece, None)
                    while missing and monotonic() < deadline:
                        await self._dispatch_alerts()
                        missing = {piece for piece in required if not self.handle.have_piece(piece)}
                        if missing:
                            await asyncio.sleep(0.05)
                    if missing:
                        raise TimeoutError(
                            "Timed out waiting for libtorrent to re-download hash-rejected "
                            f"torrent pieces {sorted(missing)}"
                        )
                if required.issubset(self._flushed_pieces):
                    return
                future = asyncio.get_running_loop().create_future()
                self._flush_future = future
                try:
                    self.handle.flush_cache()
                    while not future.done() and monotonic() < deadline:
                        await self._dispatch_alerts()
                        if not future.done():
                            await asyncio.sleep(0.005)
                    if not future.done():
                        raise TimeoutError("Timed out waiting for torrent cache_flushed_alert")
                    await asyncio.shield(future)
                    # A hash_failed_alert may be delivered in the same alert batch
                    # as cache_flushed_alert. Do not mark a rejected piece flushed.
                    if all(self.handle.have_piece(piece) for piece in required):
                        self._flushed_pieces.update(required)
                        return
                finally:
                    if self._flush_future is future:
                        self._flush_future = None
                if monotonic() >= deadline:
                    raise TimeoutError("Timed out waiting for hash-verified torrent pieces after cache flush")


    def _read_staged_part(self, part: TorrentPart) -> bytes:
        """Read one verified file-relative part directly from its staged file."""
        from pathlib import Path

        path = Path(self.staged_path)
        with path.open("rb", buffering=0) as source:
            source.seek(part.offset)
            payload = source.read(part.length)
        if len(payload) != part.length:
            raise OSError(
                f"Staged torrent range for part {part.index + 1} is incomplete: "
                f"expected={part.length}, got={len(payload)}"
            )
        return payload

    async def read_part(self, part: TorrentPart) -> bytes:
        """Assemble exactly one file-relative part from its verified absolute pieces."""
        if not self.layout.part_ready(self.handle, part):
            raise TorrentPieceRetryableError(f"Torrent upload part {part.index + 1} is waiting for hash-verified pieces")
        if not set(part.pieces).issubset(self._flushed_pieces):
            raise TorrentPieceRetryableError(f"Torrent upload part {part.index + 1} needs a fresh native cache flush")
        if part.length <= 0:
            return b""

        # Production reads from the native staging file after have_piece() and
        # cache_flushed_alert have confirmed that the complete range is verified
        # and persisted. This avoids retaining piece buffers and assembling a
        # second full-size bytearray in Python memory.
        if self.staged_path is not None:
            return await asyncio.to_thread(self._read_staged_part, part)

        # Recheck immediately before requesting buffers. A progress counter or
        # piece-finished alert is not a substitute for have_piece() readiness.
        if not self.layout.part_ready(self.handle, part):
            raise TorrentPieceRetryableError(
                f"Torrent upload part {part.index + 1} lost piece readiness during read"
            )
        absolute_start = self.layout.file_offset + part.offset
        absolute_end = absolute_start + part.length
        payload = bytearray(part.length)
        copied = 0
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
            payload[destination_start:destination_start + amount] = piece_data[source_start:source_start + amount]
            copied += amount
        if copied != part.length:
            raise RuntimeError(
                f"Torrent part {part.index + 1} assembled {copied} bytes; expected {part.length}"
            )
        return bytes(payload)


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
        username: str = "torrent",
        on_acknowledged: Callable[[int], None] | None = None,
        on_part_acknowledged: Callable[[int, int], None] | None = None,
        retry_delay: float = 2.0,
        staged_path=None,
        max_in_flight_parts: int = 48,
    ):
        self.layout = layout
        self.reader = TorrentPieceReader(
            handle, session, layout, staged_path=staged_path,
        )
        self.max_in_flight_parts = max(1, int(max_in_flight_parts))
        self.storage = storage
        self.filename = filename
        self.progress = progress
        self.producer = producer
        self.username = str(username or "torrent")
        self.on_acknowledged = on_acknowledged
        self.on_part_acknowledged = on_part_acknowledged
        self.retry_delay = max(0.0, float(retry_delay))
        self.submitted: set[int] = set()
        self.references: dict[int, str] = {}
        self.uploaded_bytes = 0
        self._tasks: dict[int, asyncio.Task] = {}

    @property
    def complete(self) -> bool:
        return (
            len(self.references) == len(self.layout.parts)
            and not self._tasks
            and self.uploaded_bytes == self.layout.file_size
        )

    async def submit_ready_parts(self) -> int:
        """Flush and submit newly safe parts without loading payloads while queued."""
        capacity = self.max_in_flight_parts - len(self._tasks)
        if capacity <= 0:
            return 0
        ready = self.layout.ready_parts(self.reader.handle, self.submitted)[:capacity]
        if not ready:
            return 0
        required_pieces = {
            piece for part in ready for piece in part.pieces
        }
        await self.reader.flush_verified_pieces(required_pieces)
        added = 0
        for part in ready:
            if part.index in self.submitted:
                continue
            self.submitted.add(part.index)
            self._tasks[part.index] = asyncio.create_task(self._upload_part(part))
            added += 1
        return added

    async def _upload_part(self, part: TorrentPart) -> str:
        part_number = part.index + 1
        filename = f"{self.filename}.part{part_number:03d}"
        while True:
            try:
                # Re-verify and flush before occupying a shared Discord slot.
                await self.reader.flush_verified_pieces(set(part.pieces))
                schedule = getattr(self.storage, "upload_part", None)
                if callable(schedule):
                    reference = await schedule(
                        lambda: self.reader.read_part(part),
                        filename,
                        self.progress,
                        producer=self.producer,
                    )
                else:
                    payload = await self.reader.read_part(part)
                    reference = await self.storage.upload(payload, filename, self.progress)
                if not isinstance(reference, str) or not reference:
                    raise RuntimeError(
                        f"{self.storage.NAME} must return a non-empty Discord reference for {filename}"
                    )
                total_parts = len(self.layout.parts)
                write_log(
                    "INFO",
                    self.storage,
                    "UPLOAD",
                    self.username,
                    f"Uploaded torrent part={part_number}/{total_parts} "
                    f"bytes={part.length} file={self.filename}",
                )
                return reference
            except OSError:
                # Match the ordinary growing-file retry contract: the failed
                # scheduler attempt has released its slot before this part retries.
                await asyncio.sleep(self.retry_delay)

    async def collect_completed(self) -> int:
        """Collect successful acknowledgements once, regardless of completion order."""
        completed = 0
        for index, task in tuple(self._tasks.items()):
            if not task.done():
                continue
            del self._tasks[index]
            reference = task.result()
            if index in self.references:
                raise RuntimeError(f"Duplicate torrent upload acknowledgement for part {index + 1}")
            part = self.layout.parts[index]
            self.references[index] = reference
            self.uploaded_bytes += part.length
            completed += part.length
            if self.on_part_acknowledged is not None:
                self.on_part_acknowledged(index, self.uploaded_bytes)
            if self.on_acknowledged is not None:
                self.on_acknowledged(self.uploaded_bytes)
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
        """Cancel and drain every scheduled part before native storage can be removed."""
        pending = tuple(self._tasks.values())
        self._tasks.clear()
        for task in pending:
            if not task.done():
                task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
