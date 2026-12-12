"""Discord-backed storage client for chunk upload and retrieval."""

from __future__ import annotations

import os

from asyncio import AbstractEventLoop, TimeoutError as AsyncTimeoutError, get_running_loop, run_coroutine_threadsafe, sleep, wrap_future
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from io import IOBase
from logging import Filter, LogRecord, getLogger
from math import isfinite
import re
from secrets import token_hex
from traceback import format_exc
from typing import ClassVar
from urllib.parse import urlsplit
from weakref import WeakKeyDictionary

import discord
from aiohttp import ClientConnectionError, ClientPayloadError, ClientSession, ClientTimeout, TCPConnector, TraceConfig
from discord import Intents, Message, TextChannel
from discord.ext.commands import Bot

from core.storage import ConfigMeta, Storage
from core.resources.manager import resource_manager
from core.utils import sanitize_sensitive_urls, write_log
from core.utils.env import DISCORD_FILE_DUMP_IDS, DISCORD_TOKEN
from core.transfers.progress import Progress
from core.transfers.upload_scheduler import FairUploadScheduler


# Logging-only state shared by the chunks of one logical upload. Weak keys
# keep diagnostics out of persisted progress records and expire with the upload.
@dataclass
class _UploadRateLimitStats:
    upload_id: str = field(default_factory=lambda: token_hex(6))
    count: int = 0
    total_wait: float = 0.0


_upload_log_context: ContextVar[Progress | None] = ContextVar("discord_upload_log_context", default=None)
_upload_rate_limits: WeakKeyDictionary[Progress, _UploadRateLimitStats] = WeakKeyDictionary()
_RATE_LIMIT_HEADERS = (
    "X-RateLimit-Scope",
    "X-RateLimit-Limit",
    "X-RateLimit-Remaining",
    "X-RateLimit-Reset-After",
    "X-RateLimit-Bucket",
    "Retry-After",
    "X-RateLimit-Global",
)


def _safe_endpoint(path: str) -> str:
    """Log the route only, never a signed URL, webhook token or attachment name."""

    path = re.sub(r"(/(?:webhooks|interactions)/[^/]+/)[^/]+", r"\1<redacted>", path)
    path = re.sub(r"(/invites/)[^/]+", r"\1<redacted>", path)
    path = re.sub(r"(/(?:ephemeral-)?attachments/[^/]+/[^/]+/).*", r"\1<redacted>", path)
    if DISCORD_TOKEN:
        path = path.replace(DISCORD_TOKEN, "<redacted>")
    return path or "/"


def _safe_rate_limit_header(name: str, value: str | None) -> str:
    """Allow only the expected header value shapes; missing values stay explicit."""

    if value is None or not value.strip():
        return "n/a"
    value = value.strip()
    if DISCORD_TOKEN and DISCORD_TOKEN in value:
        return "<redacted>"
    if name == "X-RateLimit-Scope":
        return value if value in {"user", "shared", "global"} else "<invalid>"
    if name == "X-RateLimit-Global":
        return value if value.lower() in {"true", "false", "0", "1"} else "<invalid>"
    if name == "X-RateLimit-Bucket":
        return value if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) else "<invalid>"
    return value if re.fullmatch(r"\d+(?:\.\d+)?", value) else "<invalid>"


def _current_upload_stats() -> _UploadRateLimitStats | None:
    progress = _upload_log_context.get()
    if progress is None:
        return None
    stats = _upload_rate_limits.get(progress)
    if stats is None:
        stats = _UploadRateLimitStats()
        _upload_rate_limits[progress] = stats
    return stats


async def _trace_rate_limit(session, trace_context, params) -> None:
    """Observe every HTTP 429, including responses retried inside discord.py."""

    if params.response.status != 429:
        return
    try:
        stats = _current_upload_stats()
        if stats is not None:
            stats.count += 1
        headers = params.response.headers
        details = " ".join(
            f"{name}={_safe_rate_limit_header(name, headers.get(name))}"
            for name in _RATE_LIMIT_HEADERS
        )
        totals = (
            f"upload_id={stats.upload_id} rate_limit_count={stats.count} "
            f"total_wait_s_before_retry={stats.total_wait:.3f}"
            if stats is not None
            else "upload_id=n/a rate_limit_count=n/a total_wait_s_before_retry=n/a"
        )
        write_log(
            "WARNING", Discord, "RATE LIMIT", "",
            f"HTTP 429 {params.method} {_safe_endpoint(params.url.raw_path)} | {details} | {totals}",
        )
    except Exception:
        # Diagnostics must never interfere with a response or its retry handling.
        pass


def _rate_limit_trace() -> TraceConfig:
    trace = TraceConfig()
    trace.on_request_end.append(_trace_rate_limit)
    return trace


class _RateLimitRetryLog(Filter):
    """Enrich the existing retry warning with the delay actually chosen by discord.py."""

    def filter(self, record: LogRecord) -> bool:
        try:
            # The library logs this immediately before its existing rate-limit sleep.
            # Use that delay rather than guessing from headers (which may be missing).
            if (
                record.msg == "We are being rate limited. %s %s responded with 429. Retrying in %.2f seconds."
                and isinstance(record.args, tuple)
                and len(record.args) == 3
            ):
                method, url, delay = record.args
                delay = float(delay)
                endpoint = _safe_endpoint(urlsplit(str(url)).path)
                stats = _current_upload_stats()
                suffix = ""
                if stats is not None and isfinite(delay) and delay >= 0:
                    stats.total_wait += delay
                    suffix = (
                        f" | upload_id={stats.upload_id} rate_limit_count={stats.count}"
                        f" total_wait_s={stats.total_wait:.3f}"
                    )
                record.msg = (
                    f"We are being rate limited. {method} {endpoint} responded with 429. "
                    f"Retrying in {delay:.2f} seconds.{suffix}"
                )
                record.args = ()
        except Exception:
            # Never let diagnostic accounting change discord.py's retry behavior.
            pass
        return True


class _ImmutableBytesReader(IOBase):
    """Seekable read-only IOBase view over immutable bytes or a read-only view.

    discord.File requires a readable and seekable IOBase. BytesIO(bytes) copies
    the complete chunk, so this adapter serves the small interface aiohttp
    consumes while retaining the scheduler-owned payload/view.
    """

    __slots__ = ("_data", "_position", "_closed")

    def __init__(self, data: bytes | memoryview) -> None:
        # Initialize every field before validation: IOBase may call close() on
        # a partially constructed instance when the payload type is rejected.
        super().__init__()
        self._data = b""
        self._position = 0
        self._closed = False
        if isinstance(data, bytes):
            self._data = data
        elif isinstance(data, memoryview) and data.readonly:
            # Own an independent view: discord.py closes this reader between
            # send attempts, while the scheduler retains the original view
            # until the whole upload worker has finished.
            self._data = memoryview(data)
        else:
            raise TypeError("Discord upload payload must be immutable bytes or a read-only memoryview")
    def readable(self) -> bool:
        return not self._closed

    def seekable(self) -> bool:
        return not self._closed

    def writable(self) -> bool:
        return False

    def tell(self) -> int:
        self._checkClosed()
        return self._position

    def seek(self, offset: int, whence: int = 0) -> int:
        self._checkClosed()
        if whence == 0:
            position = offset
        elif whence == 1:
            position = self._position + offset
        elif whence == 2:
            position = len(self._data) + offset
        else:
            raise ValueError("Invalid seek whence")
        if position < 0:
            raise ValueError("Negative seek position")
        self._position = position
        return self._position

    def read(self, size: int = -1) -> bytes:
        self._checkClosed()
        if size is None or size < 0:
            end = len(self._data)
        else:
            end = min(len(self._data), self._position + size)
        start = self._position
        self._position = end
        return bytes(self._data[start:end])

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            if isinstance(self._data, memoryview):
                self._data.release()
            self._data = b""
            self._position = 0
        super().close()

    def _checkClosed(self) -> None:
        if self._closed:
            raise ValueError("I/O operation on closed upload payload")

class Discord(Storage, metaclass=ConfigMeta):
    """Send and retrieve storage chunks through configured Discord text channels."""

    NAME: str = "Discord"
    # Start moderately high; tune further only after measuring attachment-download throughput.
    MAX_PARALLEL_DOWNLOADS: int = 4
    # Total concurrent chunk sends, independent of the number of dump channels.
    MAX_PARALLEL_UPLOADS: int = max(
        1, min(48, int(os.environ.get("STORELIMITLESS_DISCORD_UPLOAD_CONCURRENCY", "24")))
    )
    DOWNLOAD_CONNECTION_LIMIT: ClassVar[int] = 16
    DOWNLOAD_CONNECTIONS_PER_HOST: ClassVar[int] = 8
    DOWNLOAD_DNS_CACHE_TTL: ClassVar[int] = 300
    DOWNLOAD_KEEPALIVE_TIMEOUT: ClassVar[int] = 45
    _download_session: ClassVar[ClientSession | None] = None
    _download_session_loop: ClassVar[AbstractEventLoop | None] = None
    TOKEN: str = DISCORD_TOKEN
    FILE_DUMP_IDS: tuple[int, ...] = tuple(DISCORD_FILE_DUMP_IDS)
    FILE_DUMPS: ClassVar[dict[int, TextChannel]] = {}
    # Only for unqualified references created before the multi-channel migration.
    LEGACY_CHANNEL_ID: ClassVar[int] = 1399311590616203284
    _upload_scheduler: ClassVar[FairUploadScheduler[bytes | memoryview, str] | None] = None
    _upload_scheduler_loop: ClassVar[AbstractEventLoop | None] = None
    _active_uploads: ClassVar[dict[int, int]] = {}
    _upload_cursor: ClassVar[int] = 0
    LOOP: AbstractEventLoop
    startup_error: Exception | None = None
    INTENTS: Intents = Intents.default()
    INTENTS.messages = True
    INTENTS.message_content = True
    app: Bot = Bot(command_prefix="!", intents=INTENTS, help_command=None, heartbeat_timeout=36_000, http_trace=_rate_limit_trace())
    ready: bool = False

    @classmethod
    async def initialize_download_session(cls) -> None:
        """Create the reusable Discord attachment delivery HTTP connection pool on the API event loop."""

        loop = get_running_loop()
        current = cls._download_session

        if current is not None and not current.closed:
            if cls._download_session_loop is not loop:
                raise RuntimeError("Discord attachment HTTP session is already bound to a different event loop")
            return

        connector = TCPConnector(
            limit=cls.DOWNLOAD_CONNECTION_LIMIT,
            limit_per_host=cls.DOWNLOAD_CONNECTIONS_PER_HOST,
            ttl_dns_cache=cls.DOWNLOAD_DNS_CACHE_TTL,
            keepalive_timeout=cls.DOWNLOAD_KEEPALIVE_TIMEOUT,
            enable_cleanup_closed=True,
        )
        cls._download_session = ClientSession(
            connector=connector,
            timeout=ClientTimeout(total=None, sock_connect=30, sock_read=120),
            trust_env=False,
            trace_configs=[_rate_limit_trace()],
        )
        cls._download_session_loop = loop
        write_log(
            "INFO",
            Discord,
            "ATTACHMENT HTTP",
            "server",
            (
                "Initialized reusable attachment HTTP pool "
                f"connections={cls.DOWNLOAD_CONNECTION_LIMIT} "
                f"per_host={cls.DOWNLOAD_CONNECTIONS_PER_HOST} "
                f"dns_ttl={cls.DOWNLOAD_DNS_CACHE_TTL}s"
            ),
        )

    @classmethod
    async def _get_download_session(cls) -> ClientSession:
        """Return the shared session, lazily initializing it for test/utility callers."""

        loop = get_running_loop()
        session = cls._download_session

        if session is None or session.closed:
            await cls.initialize_download_session()
            session = cls._download_session

        if session is None:
            raise RuntimeError("Discord attachment HTTP session could not be initialized")
        if cls._download_session_loop is not loop:
            raise RuntimeError("Discord attachment HTTP session cannot be shared across event loops")

        return session

    @classmethod
    async def close_download_session(cls) -> None:
        """Close the shared attachment HTTP pool on its owner loop; idempotent."""
        session = cls._download_session
        session_loop = cls._download_session_loop
        if session is None:
            cls._download_session_loop = None
            return
        if session_loop is not get_running_loop():
            raise RuntimeError("Discord attachment HTTP session must be closed on its owning event loop")
        if not session.closed:
            await session.close()
        if session.closed and cls._download_session is session:
            cls._download_session = None
            cls._download_session_loop = None

    @classmethod
    def _select_upload_channel(cls) -> TextChannel:
        """Choose the least-loaded channel, rotating ties in configured order."""

        ids = cls.FILE_DUMP_IDS
        if not cls.ready or not ids or len(cls.FILE_DUMPS) != len(ids):
            raise RuntimeError("Discord dump channels are not ready")
        # Called on the upload event loop, with no await between selection and
        # reservation. A retry retains its original reservation and channel.
        start = cls._upload_cursor % len(ids)
        ordered = ids[start:] + ids[:start]
        channel_id = min(ordered, key=lambda cid: cls._active_uploads.get(cid, 0))
        cls._upload_cursor = (ids.index(channel_id) + 1) % len(ids)
        cls._active_uploads[channel_id] = cls._active_uploads.get(channel_id, 0) + 1
        return cls.FILE_DUMPS[channel_id]

    @classmethod
    def _get_upload_scheduler(cls) -> FairUploadScheduler[bytes | memoryview, str]:
        """Return the single process-wide ready-part scheduler on the API loop."""

        loop = get_running_loop()
        if cls._upload_scheduler is None or cls._upload_scheduler_loop is not loop:
            current = cls._upload_scheduler
            if current is not None and (
                current.active_count or current.pending_count
            ) and cls._upload_scheduler_loop is not None and not cls._upload_scheduler_loop.is_closed():
                raise RuntimeError("Discord upload scheduler is already active on another event loop")
            cls._upload_scheduler = FairUploadScheduler(
                max(1, int(cls.MAX_PARALLEL_UPLOADS)),
                memory_manager=resource_manager,
                payload_reservation_bytes=int(cls.MAX_SIZE),
                resource_category="discord_upload_payload",
                resource_priority=90,
                resource_continuation=True,
            )
            cls._upload_scheduler_loop = loop
        return cls._upload_scheduler

    @classmethod
    async def upload_part(
        cls,
        payload_factory: Callable[[], Awaitable[bytes | memoryview] | bytes | memoryview],
        filename: str,
        progress: Progress,
        *,
        producer: object | None = None,
    ) -> str:
        """Schedule a ready part fairly; load its bytes only after a global slot is assigned."""

        async def load_payload() -> bytes | memoryview:
            payload = payload_factory()
            if hasattr(payload, "__await__"):
                payload = await payload
            if not (
                isinstance(payload, bytes)
                or (isinstance(payload, memoryview) and payload.readonly)
            ):
                raise TypeError("Discord part payload factory must return immutable bytes or a read-only memoryview")
            return payload

        async def send_payload(chunk: bytes | memoryview) -> str:
            channel = cls._select_upload_channel()
            try:
                return await cls._upload_to_channel(channel, chunk, filename, progress)
            finally:
                remaining = cls._active_uploads[channel.id] - 1
                if remaining:
                    cls._active_uploads[channel.id] = remaining
                else:
                    del cls._active_uploads[channel.id]

        return await cls._get_upload_scheduler().submit(
            producer if producer is not None else progress,
            load_payload,
            send_payload,
        )

    @classmethod
    async def upload(cls, chunk: bytes, filename: str, progress: Progress) -> str:
        """Upload an already-loaded payload through the same global scheduler.

        Producers with a staged source should prefer upload_part() so the payload
        is not allocated until its fair scheduler slot is available.
        """

        async def load_payload() -> bytes:
            return chunk

        return await cls.upload_part(load_payload, filename, progress, producer=progress)

    @staticmethod
    async def _fetch_message(message_reference: str) -> Message:
        """Resolve the durable channel/message pair on the Discord bot loop."""

        reference = str(message_reference)
        if re.fullmatch(r"[0-9]+", reference):
            channel_id, message_id = Discord.LEGACY_CHANNEL_ID, int(reference)
        elif re.fullmatch(r"[0-9]+/[0-9]+", reference):
            channel_id, message_id = map(int, reference.split("/"))
        else:
            raise ValueError("Invalid Discord message reference")
        if channel_id <= 0 or message_id <= 0:
            raise ValueError("Invalid Discord channel or message ID")
        channel = Discord.FILE_DUMPS.get(channel_id)
        if channel is None:
            # A removed upload destination can still contain existing chunks.
            # The bot must retain permission to read historical channels.
            channel = Discord.app.get_partial_messageable(channel_id)
        return await channel.fetch_message(message_id)

    @staticmethod
    async def _upload_to_channel(
            channel: TextChannel, chunk: bytes | memoryview, filename: str, progress: Progress,
    ) -> str:
        """Upload an opaque attachment and return its durable channel/message reference."""

        # Each part gets an independent 192-bit random name. Do not expose the
        # original filename, extension, or part index in the Discord channel.
        # Keep the same opaque name across retries of this particular upload.
        attachment_name = f"{token_hex(24)}.bin"
        max_attempts: int = 5

        for attempt in range(1, max_attempts + 1):
            upload_file = discord.File(_ImmutableBytesReader(chunk), filename=attachment_name)
            send_future = None
            log_token = _upload_log_context.set(progress)
            try:
                # discord.py File instances are single-use. Construct a fresh
                # lightweight file view for every retry and let discord.py reset
                # it between its own internal HTTP attempts.
                send_future = run_coroutine_threadsafe(
                    channel.send(file=upload_file),
                    Discord.LOOP,
                )
                message: Message = await wrap_future(send_future)
                if not message.attachments:
                    raise RuntimeError(f"Discord upload returned message {message.id} without an attachment")

                # Store only the durable channel/message reference. The backend
                # resolves the current attachment URL from this message when reading.
                return f"{channel.id}/{message.id}"

            except (ClientPayloadError, ClientConnectionError, TimeoutError) as error:
                if attempt >= max_attempts:
                    raise
                write_log(
                    "WARNING", Discord, "UPLOAD", "",
                    f"Transient Discord connection error uploading {filename} "
                    f"(attempt {attempt}/{max_attempts}): {error}",
                )

            except discord.HTTPException as error:
                if not 500 <= error.status < 600 or attempt >= max_attempts:
                    raise
                write_log(
                    "WARNING", Discord, "UPLOAD", "",
                    f"Transient Discord HTTP {error.status} uploading {filename} "
                    f"(attempt {attempt}/{max_attempts})",
                )
            finally:
                # discord.py normally closes File after multipart handling;
                # explicitly close on every completion/error/cancellation path too.
                upload_file.close()
                _upload_log_context.reset(log_token)
            await sleep(min(2 ** (attempt - 1), 8))
        raise RuntimeError(f"Discord upload loop ended without a result for {filename}")

    @staticmethod
    async def _download_attachment(
            url: str,
            timeout: ClientTimeout,
            expected_size: int | None = None,
            *,
            on_request_started: Callable[[], None] | None = None,
            on_bytes_received: Callable[[int, int], None] | None = None,
    ) -> bytes:
        """Read a complete attachment, optionally reporting network byte offsets."""

        estimate = max(1, int(expected_size or Discord.MAX_SIZE))
        reservation_bytes = estimate * 2 + 256 * 1024
        async with resource_manager.reservation(
            reservation_bytes,
            category="discord_attachment_download",
            priority=55,
        ):
            session = await Discord._get_download_session()
            if on_request_started is not None:
                on_request_started()
            async with session.get(url, timeout=timeout) as response:
                    if response.status != 200:
                        raise OSError(f"Discord attachment delivery returned HTTP {response.status}")

                    expected_length = int(expected_size) if expected_size is not None else getattr(response, "content_length", None)
                    if expected_length is not None and expected_length < 0:
                        raise OSError("Discord attachment delivery returned an invalid content length")
                    # The caller explicitly requested one complete part. Reserve for the
                    # final immutable bytes plus one bounded incoming network chunk, not
                    # for a retained list of chunks and a second joined full-size copy.
                    buffer = bytearray()
                    remote_offset = 0
                    async for chunk in response.content.iter_chunked(256 * 1024):
                        if not chunk:
                            continue
                        next_size = len(buffer) + len(chunk)
                        if expected_length is not None and next_size > expected_length:
                            raise OSError(
                                f"Discord attachment delivery exceeded expected length {expected_length}"
                            )
                        if on_bytes_received is not None:
                            on_bytes_received(remote_offset, len(chunk))
                        remote_offset = next_size
                        buffer.extend(chunk)

                    if not buffer:
                        raise OSError("Discord attachment delivery returned an empty attachment")
                    if expected_length is not None and len(buffer) != expected_length:
                        raise OSError(
                            f"Discord attachment delivery returned {len(buffer)} bytes; expected {expected_length}"
                        )

                    # bytes(bytearray) is the sole final immutable conversion. The
                    # temporary mutable buffer is dropped before returning to callers.
                    return bytes(buffer)



    @staticmethod
    async def stream_download(
            message_reference: str,
            expected_size: int,
            range_start: int = 0,
            range_end: int | None = None,
            *,
            on_request_started: Callable[[], None] | None = None,
            on_bytes_received: Callable[[int, int], None] | None = None,
    ) -> AsyncGenerator[bytes]:
        """Stream a Discord range under a small bounded process-memory reservation."""
        async with resource_manager.reservation(
            512 * 1024,
            category="discord_attachment_stream",
            priority=90,
            continuation=True,
        ):
            async for chunk in Discord._stream_download_impl(
                message_reference, expected_size, range_start, range_end,
                on_request_started=on_request_started,
                on_bytes_received=on_bytes_received,
            ):
                yield chunk

    @staticmethod
    async def _stream_download_impl(
            message_reference: str,
            expected_size: int,
            range_start: int = 0,
            range_end: int | None = None,
            *,
            on_request_started: Callable[[], None] | None = None,
            on_bytes_received: Callable[[int, int], None] | None = None,
    ) -> AsyncGenerator[bytes]:
        """Yield a requested attachment range as response bytes arrive.

        A 206 response is validated against Content-Range. If the attachment endpoint ignores
        Range and sends 200, only requested bytes are yielded but all network
        bytes actually received are counted for diagnostics.
        """

        if expected_size <= 0:
            raise ValueError("Expected Discord attachment size must be positive")
        start = max(0, int(range_start))
        end = expected_size - 1 if range_end is None else min(int(range_end), expected_size - 1)
        if start > end:
            raise ValueError("Requested Discord attachment range is invalid")
        partial = start != 0 or end != expected_size - 1
        headers = {"Range": f"bytes={start}-{end}"} if partial else None
        requested_length = end - start + 1

        while not Discord.ready:
            await sleep(0.1)
        session = await Discord._get_download_session()
        timeout = ClientTimeout(total=None, sock_connect=30, sock_read=120)
        candidate_url = None
        last_error: Exception | None = None

        for attempt in range(5):
            if candidate_url is None:
                try:
                    fetch_future = run_coroutine_threadsafe(
                        Discord._fetch_message(message_reference),
                        Discord.LOOP,
                    )
                    message: Message = await wrap_future(fetch_future)
                    if not message.attachments:
                        raise OSError("Discord message has no attachment")
                    candidate_url = str(message.attachments[0].url)
                except Exception as error:
                    last_error = error
                    if attempt == 4:
                        break
                    await sleep(min(2 ** attempt, 8))
                    candidate_url = None
                    continue

            yielded = 0
            remote_offset = 0
            try:
                if on_request_started is not None:
                    on_request_started()
                async with session.get(candidate_url, timeout=timeout, headers=headers) as response:
                    if response.status not in {200, 206}:
                        raise OSError(f"Discord attachment delivery returned HTTP {response.status}")
                    response_is_partial = response.status == 206
                    if response_is_partial:
                        match = re.fullmatch(
                            r"bytes (\d+)-(\d+)/(\d+|\*)",
                            response.headers.get("Content-Range", ""),
                        )
                        if (
                            match is None
                            or int(match.group(1)) != start
                            or int(match.group(2)) != end
                            or (match.group(3) != "*" and int(match.group(3)) != expected_size)
                        ):
                            raise OSError("Discord attachment delivery returned an unexpected byte range")
                        remote_offset = start
                    else:
                        if response.content_length is not None and response.content_length != expected_size:
                            raise OSError("Discord attachment delivery returned an unexpected attachment length")
                        remote_offset = 0

                    async for remote_chunk in response.content.iter_chunked(256 * 1024):
                        if not remote_chunk:
                            continue
                        current_offset = remote_offset
                        remote_offset += len(remote_chunk)
                        if on_bytes_received is not None:
                            on_bytes_received(current_offset, len(remote_chunk))
                        if response_is_partial:
                            selected = remote_chunk
                        else:
                            overlap_start = max(start, current_offset)
                            overlap_end = min(end, remote_offset - 1)
                            selected = (
                                remote_chunk[overlap_start - current_offset:overlap_end - current_offset + 1]
                                if overlap_start <= overlap_end
                                else b""
                            )
                        if selected:
                            yielded += len(selected)
                            yield selected
                        if not response_is_partial and remote_offset > end:
                            break

                    if yielded != requested_length:
                        raise OSError(
                            f"Discord attachment delivery streamed {yielded} requested bytes; expected {requested_length}"
                        )
                    return
            except Exception as error:
                if yielded:
                    raise OSError("Discord attachment delivery stream failed after response bytes were emitted") from error
                last_error = error
                if attempt == 4:
                    break
                await sleep(min(2 ** attempt, 8))
                candidate_url = None

        raise OSError("Could not stream the Discord attachment after 5 attempts") from last_error

    @staticmethod
    async def download(
            message_reference: str,
            expected_size: int | None = None,
            *,
            on_request_started: Callable[[], None] | None = None,
            on_bytes_received: Callable[[int, int], None] | None = None,
    ) -> bytes:
        """Resolve the current Discord attachment URL for this request only."""

        while not Discord.ready:
            await sleep(0.1)

        timeout = ClientTimeout(total=None, sock_connect=30, sock_read=120)
        last_error: Exception | None = None
        for attempt in range(1, 6):
            try:
                fetch_future = run_coroutine_threadsafe(
                    Discord._fetch_message(message_reference),
                    Discord.LOOP,
                )
                message: Message = await wrap_future(fetch_future)

                if not message.attachments:
                    raise OSError(f"No attachment found in Discord message {message_reference}")

                attachment_url = str(message.attachments[0].url)
                return await Discord._download_attachment(
                    attachment_url,
                    timeout,
                    expected_size,
                    on_request_started=on_request_started,
                    on_bytes_received=on_bytes_received,
                )

            except (ClientPayloadError, ClientConnectionError, TimeoutError, OSError, discord.HTTPException) as error:
                last_error = error
                if attempt == 5:
                    break

                write_log(
                    "WARNING",
                    Discord,
                    "DOWNLOAD",
                    "",
                    f"Discord message/attachment read failed for {message_reference} "
                    f"(attempt {attempt}/5): {sanitize_sensitive_urls(str(error))[:250]}",
                )
                await sleep(min(2 ** (attempt - 1), 8))

        raise OSError(
            f"Could not retrieve Discord attachment for message {message_reference} after 5 attempts"
        ) from last_error

    @staticmethod
    @app.event
    async def on_ready() -> None:
        """Resolve every configured channel before allowing storage uploads."""

        try:
            Discord.LOOP = get_running_loop()
            ids = Discord.FILE_DUMP_IDS
            if not ids or any(type(cid) is not int or cid <= 0 for cid in ids) or len(set(ids)) != len(ids):
                raise ValueError("DISCORD_FILE_DUMP_IDS must contain unique positive integer channel IDs")
            channels: dict[int, TextChannel] = {}
            current_user = Discord.app.user
            identity: str = str(current_user) if current_user is not None else "unknown"
            for channel_id in ids:
                channel = Discord.app.get_channel(channel_id)
                if channel is None:
                    channel = await Discord.app.fetch_channel(channel_id)
                if not isinstance(channel, TextChannel):
                    raise RuntimeError(f"Configured dump channel {channel_id} is not a text channel")
                member = channel.guild.me
                if member is None:
                    raise RuntimeError(f"Could not resolve bot permissions for dump channel {channel_id}")
                permissions = channel.permissions_for(member)
                if not (permissions.view_channel and permissions.send_messages
                        and permissions.attach_files and permissions.read_message_history):
                    raise RuntimeError(f"Missing storage permissions for dump channel {channel_id}")
                channels[channel_id] = channel
                write_log("INFO", Discord, "INIT", identity,
                          f"Dump channel initialized: {channel.name} (id={channel_id}).")
            Discord.FILE_DUMPS = channels
            write_log("INFO", Discord, "INIT", identity,
                      f"Bot online and ready: dump_channels={len(channels)} "
                      f"parallel_uploads={Discord.MAX_PARALLEL_UPLOADS}.")
            Discord.ready = True
            Discord.startup_error = None

        except Exception as error:
            Discord.ready = False
            Discord.startup_error = error
            write_log("ERROR", Discord, "INIT", "", f"Initialization failure: {error}\n{format_exc()}")

    @staticmethod
    def main() -> None:
        """Run the Discord client in the calling worker thread."""

        try:
            write_log("INFO", Discord, "MAIN", "", "Starting Store Limitless Bot...")
            # Let discord.py messages propagate to the application's file logger.
            # Its default setup installs a console StreamHandler, which we don't want.
            Discord.app.run(Discord.TOKEN, log_handler=None)

        except Exception as error:
            Discord.startup_error = error
            write_log("ERROR", Discord, "MAIN", "", f"Critical startup failure: {error}\n{format_exc()}")
            raise

    @staticmethod
    async def shutdown() -> None:
        """Close the Discord client on the event loop that owns the client."""

        try:
            if Discord.app.is_closed():
                return

            loop: AbstractEventLoop | None = getattr(Discord, "LOOP", None)

            if loop is not None and loop.is_running():
                close_future = run_coroutine_threadsafe(Discord.app.close(), loop)
                await wrap_future(close_future)

            elif loop is None:
                write_log("WARNING", Discord, "SHUTDOWN", "", "Discord never initialized; no client loop to close.")

            else:
                write_log("WARNING", Discord, "SHUTDOWN", "", "Discord event loop is already stopped.")

            write_log("INFO", Discord, "SHUTDOWN", "", "Discord client stopped.")

        except Exception as error:
            write_log("ERROR", Discord, "SHUTDOWN", "", f"Shutdown failure: {error}\n{format_exc()}")
            raise


# Keep the existing discord.http warning and log level; only enrich its message.
getLogger("discord.http").addFilter(_RateLimitRetryLog())
