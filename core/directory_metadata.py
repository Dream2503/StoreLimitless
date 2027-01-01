"""Directory-scoped preview generation and ZIP packaging.

Archives are derived cache data for the immediate files of one directory only.
No directory is scanned recursively by this module.
"""
from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
import json
import mimetypes
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from core.discord_storage import Discord
from urllib.request import Request, urlopen

MAX_THUMBNAIL_EDGE = 360
MAX_TEXT_BYTES = 16 * 1024
MAX_FILES_PER_SHARD = 40
MAX_PREVIEW_ASSET_BYTES = 32 * 1024 * 1024
MAX_SHARD_BYTES = 48 * 1024 * 1024
VIDEO_SAMPLE_FRACTIONS = tuple(value / 10 for value in range(1, 10))
VIDEO_SAMPLE_SECONDS = 1.0
SHORT_VIDEO_PREVIEW_MAX_SECONDS = 9.0
# Keep remote range requests and HEVC decoding bounded while sampling independently.
BACKFILL_VIDEO_SAMPLE_CONCURRENCY = 1
DIRECTORY_PREVIEW_SAMPLE_CONCURRENCY = 1
DIRECTORY_PREVIEW_REFRESH_DEBOUNCE_SECONDS = 3.0
DIRECTORY_PREVIEW_REFRESH_MIN_INTERVAL_SECONDS = 10.0
_DIRECTORY_PREVIEW_WORKER_LOCK: asyncio.Lock | None = None
_DIRECTORY_PREVIEW_REFRESH_TASKS: dict[tuple[str, int], asyncio.Task] = {}
_DIRECTORY_PREVIEW_REFRESH_PENDING: set[tuple[str, int]] = set()
_DIRECTORY_PREVIEW_LAST_REFRESH_STARTED_AT = 0.0
VIDEO_WIDTH = 426
VIDEO_HEIGHT = 240
VIDEO_PREVIEW_CONTRACT_VERSION = 3
VIDEO_SCENE_THRESHOLD = 0.28
VIDEO_SCENE_WINDOW_SECONDS = 0.65
BYTE_RANGE_PATTERN = re.compile(r"bytes=(\d+)-(\d*)")


def _probe_range_api(base_url: str, share_id: str, *, timeout: float = 4.0) -> str:
    """Return a stream URL only when the candidate backend is actually reachable."""
    parsed = urlsplit(base_url)
    if (
        parsed.scheme not in {"http", "https"} or not parsed.hostname
        or parsed.username or parsed.password or parsed.query or parsed.fragment
    ):
        raise ValueError("API URL must be an absolute HTTP(S) origin without credentials/query/fragment")
    base = base_url.rstrip("/")
    stream_url = f"{base}/public/stream/{share_id}?external=1"
    request = Request(stream_url, method="HEAD", headers={"Accept": "*/*"})
    try:
        with urlopen(request, timeout=timeout) as response:
            status = int(getattr(response, "status", response.getcode()))
            if status not in {200, 206, 302, 307, 308}:
                raise ConnectionError(f"API health probe returned HTTP {status}")
            accept_ranges = (response.headers.get("Accept-Ranges") or "").casefold()
            if accept_ranges and accept_ranges != "bytes":
                raise ConnectionError("API stream endpoint does not advertise byte-range support")
    except Exception as error:
        raise ConnectionError(f"Backend probe failed for {base}: {type(error).__name__}: {error}") from error
    return stream_url


def resolve_public_stream_url(share_id: str) -> str:
    """Resolve a public stream through the fixed LAN StoreLimitless API."""
    if not re.fullmatch(r"[0-9a-f]{32}", str(share_id)):
        raise ValueError("Invalid StoreLimitless public share ID")

    # Backfill scripts run on the same LAN as the API host. Keep this fixed
    # rather than routing through a public address or dynamic registry.
    base = "http://10.0.1.91:8000"
    return _probe_range_api(base, share_id)


def _run(command: list[str], *, timeout: int = 180) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(command, check=True, capture_output=True, timeout=timeout)
    except subprocess.CalledProcessError as error:
        stderr = (error.stderr or b"").decode("utf-8", "replace").strip()
        stdout = (error.stdout or b"").decode("utf-8", "replace").strip()
        detail = stderr or stdout or "no diagnostic output"
        executable = Path(command[0]).name if command else "subprocess"
        raise RuntimeError(
            f"{executable} exited with status {error.returncode}: {detail[-1600:]}"
        ) from error


def _probe(path: Path) -> dict[str, Any]:
    try:
        result = _run([
            "ffprobe", "-v", "error", "-show_format", "-show_streams",
            "-show_chapters", "-of", "json", str(path),
        ], timeout=60)
        data = json.loads(result.stdout.decode("utf-8", "replace"))
        streams = data.get("streams") or []
        video = [item for item in streams if item.get("codec_type") == "video"]
        audio = [item for item in streams if item.get("codec_type") == "audio"]
        subtitles = [item for item in streams if item.get("codec_type") == "subtitle"]
        fmt = data.get("format") or {}
        duration = float(fmt.get("duration") or next(
            (item.get("duration") for item in streams if item.get("duration")), 0
        ) or 0)
        return {
            "duration_seconds": max(0, duration),
            "format": fmt.get("format_name"),
            "bit_rate": _int_or_none(fmt.get("bit_rate")),
            "video": [_stream_summary(item) for item in video],
            "audio": [_stream_summary(item) for item in audio],
            "subtitles": [_stream_summary(item) for item in subtitles],
            "chapters": data.get("chapters") or [],
        }
    except Exception as error:
        return {"probe_error": type(error).__name__, "video": [], "audio": [], "subtitles": []}


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _stream_summary(stream: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "index", "codec_name", "codec_long_name", "profile", "width", "height",
        "pix_fmt", "avg_frame_rate", "r_frame_rate", "sample_rate", "channels",
        "channel_layout", "language", "title", "disposition",
    )
    return {key: stream.get(key) for key in keys if stream.get(key) is not None}


def _sample_times(duration: float) -> list[float]:
    """Return starts for one-second clips centred on the 10%-90% timeline points."""
    if duration <= 0:
        return []
    if duration <= VIDEO_SAMPLE_SECONDS:
        return [0.0]
    final_start = max(0.0, float(duration) - VIDEO_SAMPLE_SECONDS)
    return [
        min(max(0.0, float(duration) * fraction - VIDEO_SAMPLE_SECONDS / 2), final_start)
        for fraction in VIDEO_SAMPLE_FRACTIONS
    ]


def _preview_plan(duration: float) -> tuple[str, list[tuple[float, float]]]:
    """Use the complete video through 9 seconds; sample only longer sources."""
    if duration <= 0:
        return "none", []
    if duration <= SHORT_VIDEO_PREVIEW_MAX_SECONDS:
        return "full_video", [(0.0, duration)]
    return "sampled_montage", [
        (timestamp, VIDEO_SAMPLE_SECONDS) for timestamp in _sample_times(duration)
    ]


def _range_sampling_unavailable_record(file_record: dict[str, Any], reason: str) -> dict[str, Any]:
    """Create explicit metadata when safe partial video extraction is unavailable."""
    return {
        "file_id": int(file_record["id"]),
        "name": str(file_record.get("name") or ""),
        "type": str(file_record.get("type") or "application/octet-stream"),
        "size": max(0, int(file_record.get("size") or 0)),
        "kind": "video",
        "video_preview": None,
        "preview_warnings": {"video_preview": reason},
        "video_metadata": {"preview_strategy": "matroska_http_range"},
    }


class _PreviewByteBudgetExceeded(RuntimeError):
    """The video preview has reached its bounded Discord-download budget."""


class DiscordRangeVideoSource:
    """Private, disk-cached HTTP range source backed by Discord storage parts.

    Preserve the original filename extension and video MIME type so FFmpeg can
    identify MP4, Matroska, WebM, and other containers correctly while seeking.
    Each Discord storage part is fetched at most once per preview job.
    """

    def __init__(self, file, *, max_bytes: int = 256 * 1024 * 1024):
        self.file = file
        self.max_bytes = max(0, int(max_bytes))
        self.runner = None
        self.url = None
        self.budget = {"used": 0, "parts_downloaded": 0}
        self._budget_lock = None
        self._part_locks = {}
        self._temporary_directory = None
        self._cache_root = None
        self._size = max(0, int(file.size or 0))
        self._chunk_size = 0
        filename = str(getattr(file, "name", "") or "")
        suffix = Path(filename).suffix.casefold()
        if not re.fullmatch(r"\.[a-z0-9]{1,8}", suffix):
            suffix = ""
        guessed_type = mimetypes.guess_type(filename)[0] if filename else None
        supplied_type = str(getattr(file, "type", "") or "").split(";", 1)[0].strip().casefold()
        self._content_type = (
            guessed_type if guessed_type and guessed_type.startswith("video/")
            else supplied_type if supplied_type.startswith("video/")
            else guessed_type or supplied_type or "application/octet-stream"
        )
        if not suffix:
            suffix = mimetypes.guess_extension(self._content_type) or ".bin"
        self._source_path = f"/source{suffix}"

    async def __aenter__(self):
        from aiohttp import web
        from asyncio import Lock
        from core.discord_storage import Discord

        self._budget_lock = Lock()
        self._chunk_size = int(Discord.MAX_SIZE)
        if self._chunk_size <= 0:
            raise ValueError("Discord storage chunk size must be positive")
        if self._size <= 0:
            raise ValueError("Cannot create a range source for an empty file")
        self._temporary_directory = tempfile.TemporaryDirectory(prefix="sl-range-parts-")
        self._cache_root = Path(self._temporary_directory.name)

        async def handle(request):
            if request.method == "HEAD":
                return web.Response(headers={
                    "Accept-Ranges": "bytes",
                    "Content-Length": str(self._size),
                    "Content-Type": self._content_type,
                })
            if request.method != "GET":
                return web.Response(status=405)
            match = BYTE_RANGE_PATTERN.fullmatch(request.headers.get("Range", ""))
            if match is None:
                return web.Response(status=416, headers={"Content-Range": f"bytes */{self._size}"})
            start = int(match.group(1))
            end = int(match.group(2)) if match.group(2) else self._size - 1
            if start >= self._size or end < start:
                return web.Response(status=416, headers={"Content-Range": f"bytes */{self._size}"})
            end = min(end, self._size - 1)
            length = end - start + 1
            iterator = self.stream_range(start, end)
            try:
                first_block = await anext(iterator)
            except StopAsyncIteration:
                await iterator.aclose()
                return web.Response(status=502, text="Discord range source returned no data")
            except _PreviewByteBudgetExceeded as error:
                await iterator.aclose()
                return web.Response(status=509, text=str(error))
            except Exception as error:
                await iterator.aclose()
                print(
                    f"[directory-preview] cached range request {start}-{end} failed: "
                    f"{type(error).__name__}: {error}",
                    flush=True,
                )
                return web.Response(
                    status=503,
                    text=f"Discord chunk source temporarily unavailable: {type(error).__name__}",
                )

            response = web.StreamResponse(status=206, headers={
                "Accept-Ranges": "bytes",
                "Content-Range": f"bytes {start}-{end}/{self._size}",
                "Content-Length": str(length),
                "Content-Type": self._content_type,
            })
            await response.prepare(request)
            try:
                await response.write(first_block)
                async for block in iterator:
                    await response.write(block)
                await response.write_eof()
            except (ConnectionError, asyncio.CancelledError):
                # FFmpeg abandons older HTTP requests while seeking to another
                # cluster. Do not treat a closed client connection as a source
                # failure. Actual task cancellation still propagates.
                response.force_close()
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    raise
            except Exception as error:
                transport = request.transport
                if transport is None or transport.is_closing():
                    response.force_close()
                else:
                    print(
                        f"[directory-preview] cached range response {start}-{end} failed: "
                        f"{type(error).__name__}: {error}",
                        flush=True,
                    )
                    response.force_close()
                    raise
            finally:
                await iterator.aclose()
            return response

        app = web.Application(client_max_size=1024)
        app.router.add_route("*", self._source_path, handle)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        sockets = site._server.sockets
        if not sockets:
            raise RuntimeError("Could not bind local video range source")
        self.url = f"http://127.0.0.1:{sockets[0].getsockname()[1]}{self._source_path}"
        return self

    def _part_path(self, part_index: int) -> Path:
        if self._cache_root is None:
            raise RuntimeError("Discord range source is not active")
        return self._cache_root / f"part-{part_index:06d}.bin"

    async def _load_part(self, part_index: int) -> Path:
        from core.discord_storage import Discord

        if part_index < 0:
            raise ValueError("Discord part index cannot be negative")
        expected_parts = (self._size + self._chunk_size - 1) // self._chunk_size
        if part_index >= expected_parts:
            raise IndexError("Requested Discord part is outside the source file")

        lock = self._part_locks.setdefault(part_index, asyncio.Lock())
        async with lock:
            target = self._part_path(part_index)
            part_start = part_index * self._chunk_size
            expected_size = min(self._chunk_size, self._size - part_start)
            if target.is_file() and target.stat().st_size == expected_size:
                return target
            target.unlink(missing_ok=True)

            async with self._budget_lock:
                if self.budget["used"] + expected_size > self.max_bytes:
                    raise _PreviewByteBudgetExceeded(
                        f"Video preview requires another {expected_size} bytes, "
                        f"but its {self.max_bytes}-byte Discord read budget is exhausted"
                    )
                self.budget["used"] += expected_size

            temporary = target.with_suffix(".tmp")
            try:
                # One complete Discord storage part is fetched at most once per
                # preview. It is bounded by Discord.MAX_SIZE and written to disk
                # immediately, so repeated FFmpeg seeks do not repeat API/CDN work.
                payload = None
                last_error = None
                for attempt in range(2):
                    try:
                        payload = await self.file.download_part(part_index, expected_size)
                        break
                    except asyncio.CancelledError:
                        raise
                    except Exception as error:
                        last_error = error
                        if attempt == 0:
                            # Discord's attachment CDN occasionally returns
                            # transient 5xx responses. The storage downloader
                            # already performs its own bounded retries; this
                            # single outer retry refreshes the attachment URL
                            # once more after a short recovery window.
                            await asyncio.sleep(2)
                if payload is None:
                    raise OSError(
                        f"Could not fetch Discord preview part {part_index + 1} after a retry: "
                        f"{type(last_error).__name__}: {last_error}"
                    ) from last_error
                if len(payload) != expected_size:
                    raise OSError(
                        f"Discord part {part_index + 1} returned {len(payload)} bytes; "
                        f"expected {expected_size}"
                    )
                await asyncio.to_thread(temporary.write_bytes, payload)
                await asyncio.to_thread(os.replace, temporary, target)
                self.budget["parts_downloaded"] += 1
                return target
            except BaseException:
                temporary.unlink(missing_ok=True)
                async with self._budget_lock:
                    self.budget["used"] = max(0, self.budget["used"] - expected_size)
                raise

    async def stream_range(self, start: int, end: int):
        """Yield an inclusive file range from cached local Discord parts."""
        if start < 0 or end < start or end >= self._size:
            raise ValueError("Requested file byte range is invalid")
        first_part = start // self._chunk_size
        last_part = end // self._chunk_size

        for part_index in range(first_part, last_part + 1):
            part_start = part_index * self._chunk_size
            part_size = min(self._chunk_size, self._size - part_start)
            local_start = max(start, part_start) - part_start
            local_end = min(end, part_start + part_size - 1) - part_start
            expected = local_end - local_start + 1
            path = await self._load_part(part_index)
            with path.open("rb") as source:
                await asyncio.to_thread(source.seek, local_start)
                remaining = expected
                while remaining:
                    block = await asyncio.to_thread(source.read, min(256 * 1024, remaining))
                    if not block:
                        raise OSError(
                            f"Cached Discord part {part_index + 1} ended before the requested range"
                        )
                    remaining -= len(block)
                    yield block

    async def __aexit__(self, exc_type, exc, tb):
        if self.runner is not None:
            await self.runner.cleanup()
        self.runner = None
        if self._temporary_directory is not None:
            self._temporary_directory.cleanup()
        self._temporary_directory = None
        self._cache_root = None


async def _validate_preview_stream_url(source_url: str) -> None:
    """Accept direct StoreLimitless public streams from trusted API hosts."""
    import ipaddress

    try:
        parsed = urlsplit(source_url)
        hostname = (parsed.hostname or "").casefold()
        port = parsed.port
        is_local_host = hostname == "localhost"
        if hostname:
            try:
                is_local_host = is_local_host or ipaddress.ip_address(hostname).is_loopback
            except ValueError:
                pass
        is_local = parsed.scheme == "http" and is_local_host
        is_lan_api = (
            parsed.scheme == "http"
            and hostname == "10.0.1.91"
            and port == 8000
        )
        is_cloud = (
            parsed.scheme == "https"
            and hostname == "cdn.storelimitless.workers.dev"
            and port is None
        )
        if (
            not (is_local or is_lan_api or is_cloud)
            or not hostname
            or parsed.username or parsed.password
            or ((is_local or is_lan_api) and port is not None and not 1 <= port <= 65535)
            or not re.fullmatch(r"/public/stream/[0-9a-f]{32}", parsed.path)
            or parsed.query != "external=1"
            or parsed.fragment
        ):
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError(
            "Video preview source must be a direct StoreLimitless backend stream URL "
            "(HTTPS workers.dev gateway, HTTP loopback, or configured LAN API)"
        ) from None



_SCENE_PTS_PATTERN = re.compile(r"pts_time:([0-9]+(?:\.[0-9]+)?)")


def _select_scene_sample_times(
    input_url: str, duration: float, anchor_times: list[float],
) -> tuple[list[float], list[str]]:
    """Prefer nearby scene boundaries while keeping nine non-overlapping samples.

    Each search decodes only a small window around its timeline anchor. If a
    window has no detected scene change or FFmpeg cannot inspect it, the
    original anchor is retained. The function never changes frame rate.
    """
    selected: list[float] = []
    methods: list[str] = []
    total = len(anchor_times)
    final_start = max(0.0, float(duration) - VIDEO_SAMPLE_SECONDS)

    for index, anchor in enumerate(anchor_times):
        remaining = total - index - 1
        minimum = selected[-1] + VIDEO_SAMPLE_SECONDS if selected else 0.0
        maximum = max(minimum, final_start - remaining * VIDEO_SAMPLE_SECONDS)
        target = min(max(float(anchor), minimum), maximum)
        low = max(minimum, target - VIDEO_SCENE_WINDOW_SECONDS)
        high = min(maximum, target + VIDEO_SCENE_WINDOW_SECONDS)

        candidates: list[float] = []
        if high - low >= 0.08:
            command = [
                "ffmpeg", "-hide_banner", "-loglevel", "info",
                "-ss", f"{low:.3f}", "-i", input_url,
                "-t", f"{(high - low):.3f}",
                "-vf", f"select='gt(scene,{VIDEO_SCENE_THRESHOLD:.2f})',showinfo",
                "-an", "-f", "null", "-",
            ]
            try:
                result = _run(command, timeout=45)
                stderr = result.stderr or b""
                if isinstance(stderr, bytes):
                    stderr = stderr.decode("utf-8", "replace")
                for raw_time in _SCENE_PTS_PATTERN.findall(str(stderr)):
                    point = float(raw_time)
                    # Depending on demuxer timestamp origin, showinfo may
                    # report a window-relative or source-relative timestamp.
                    absolute = point if low - 0.05 <= point <= high + 0.05 else low + point
                    if low - 0.05 <= absolute <= high + 0.05:
                        absolute = min(max(absolute, minimum), maximum)
                        if not selected or absolute - selected[-1] >= VIDEO_SAMPLE_SECONDS - 0.001:
                            candidates.append(absolute)
            except Exception:
                # Scene detection is a preference, not a reason to lose an
                # otherwise valid one-second sample.
                candidates = []

        if candidates:
            chosen = min(candidates, key=lambda value: abs(value - float(anchor)))
            methods.append("scene_change")
        else:
            chosen = target
            methods.append("timeline_fallback")

        chosen = min(max(chosen, minimum), maximum)
        chosen = round(chosen, 3)
        if selected and chosen < selected[-1] + VIDEO_SAMPLE_SECONDS:
            chosen = round(min(maximum, selected[-1] + VIDEO_SAMPLE_SECONDS), 3)
        selected.append(chosen)

    return selected, methods


async def generate_range_video_preview(
    file, file_record: dict[str, Any], workspace: str | Path,
    *, source_url: str | None = None,
    max_bytes: int = 256 * 1024 * 1024,
    progress_callback: Callable[[str, dict[str, Any]], None] | None = None,
    sample_concurrency: int = BACKFILL_VIDEO_SAMPLE_CONCURRENCY,
) -> dict[str, Any]:
    """Generate nine scene-aware one-second samples without changing source FPS."""

    def report(stage: str, **details: Any) -> None:
        if progress_callback is not None:
            try:
                progress_callback(stage, details)
            except Exception:
                pass

    output_dir = Path(workspace)
    file_id = str(int(file_record["id"]))
    root = output_dir / "files" / file_id
    root.mkdir(parents=True, exist_ok=True)
    record = {
        "file_id": int(file_record["id"]),
        "name": str(file_record.get("name") or ""),
        "type": str(file_record.get("type") or ""),
        "size": max(0, int(file_record.get("size") or 0)),
        "kind": "video",
        "video_metadata": {"preview_strategy": "discord_chunk_http_range"},
    }
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        record["preview_warnings"] = {"video_preview": "ffmpeg_unavailable"}
    else:
        range_source = None
        try:
            async with AsyncExitStack() as stack:
                report("range_server_starting", source="discord_chunks")
                await file.ensure_links()
                expected_size = max(0, int(file.size or 0))
                expected_parts = (expected_size + int(Discord.MAX_SIZE) - 1) // int(Discord.MAX_SIZE)
                if len(file.links) != expected_parts:
                    raise OSError(
                        f"File {file_record['id']} has {len(file.links)} stored chunks; "
                        f"expected {expected_parts} for {expected_size} bytes"
                    )
                range_source = await stack.enter_async_context(
                    DiscordRangeVideoSource(file, max_bytes=max_bytes)
                )
                # Always source preview bytes from the authoritative Discord chunks.
                # This avoids public-link lookup, routing and worker-cache dependencies.
                input_url = range_source.url

                report("ffprobe_started", source="discord_range" if range_source else "public_stream")
                probe = await asyncio.to_thread(_run, [
                    "ffprobe", "-v", "error", "-show_format", "-show_streams",
                    "-show_chapters", "-of", "json", "-seekable", "1",
                    "-rw_timeout", "15000000", input_url,
                ], timeout=180)
                info = json.loads(probe.stdout.decode("utf-8", "replace"))
                streams = info.get("streams") or []
                fmt = info.get("format") or {}
                duration = float(fmt.get("duration") or 0)
                report("ffprobe_complete", duration_seconds=duration, stream_count=len(streams))
                video_streams = [
                    stream for stream in streams
                    if stream.get("codec_type") == "video"
                    and int((stream.get("disposition") or {}).get("attached_pic") or 0) != 1
                ]
                if not video_streams:
                    raise ValueError("Source contains no playable video stream")
                primary_video = video_streams[0]
                primary_video_index = _int_or_none(primary_video.get("index"))
                video_stream_selector = (
                    f"0:{primary_video_index}" if primary_video_index is not None else "0:v:0"
                )
                record["video_metadata"] = {
                    "preview_contract_version": VIDEO_PREVIEW_CONTRACT_VERSION,
                    "frame_rate_policy": "source_passthrough_vfr",
                    "duration_seconds": max(0.0, duration),
                    "format": fmt.get("format_name"),
                    "bit_rate": _int_or_none(fmt.get("bit_rate")),
                    "source_frame_rate": (
                        primary_video.get("avg_frame_rate")
                        or primary_video.get("r_frame_rate")
                    ),
                    "source_r_frame_rate": primary_video.get("r_frame_rate"),
                    "preview_stream_index": primary_video_index,
                    "video": [_stream_summary(s) for s in streams if s.get("codec_type") == "video"],
                    "audio": [_stream_summary(s) for s in streams if s.get("codec_type") == "audio"],
                    "subtitles": [_stream_summary(s) for s in streams if s.get("codec_type") == "subtitle"],
                    "chapters": info.get("chapters") or [],
                }
                if duration <= 0:
                    raise ValueError("Matroska duration could not be determined")
                clips_dir = Path(tempfile.mkdtemp(prefix="sl-range-clips-"))
                clips = []
                try:
                    preview_mode, preview_segments = _preview_plan(duration)
                    record["video_metadata"]["preview_mode"] = preview_mode
                    if preview_mode == "sampled_montage":
                        # Each clip is centred on the exact 10%, 20%, ..., 90%
                        # timeline point. Samples may overlap slightly for sources
                        # between 9 and 10 seconds; that is intentional and does
                        # not change the one-second duration of any sample.
                        sample_points = [
                            duration * fraction for fraction in VIDEO_SAMPLE_FRACTIONS
                        ]
                        selected_times = _sample_times(duration)
                        preview_segments = [
                            (timestamp, VIDEO_SAMPLE_SECONDS) for timestamp in selected_times
                        ]
                        if len(preview_segments) != 9:
                            raise RuntimeError(
                                f"Expected exactly 9 one-second sample positions; got {len(preview_segments)}"
                            )
                        record["video_metadata"]["sample_points_percent"] = [
                            int(round(fraction * 100)) for fraction in VIDEO_SAMPLE_FRACTIONS
                        ]
                        record["video_metadata"]["sample_point_timestamps_seconds"] = sample_points
                        record["video_metadata"]["sample_timestamps_seconds"] = selected_times
                        record["video_metadata"]["sample_durations_seconds"] = [
                            VIDEO_SAMPLE_SECONDS
                        ] * 9
                        record["video_metadata"]["sample_selection_methods"] = [
                            "timeline_percentage_centered"
                        ] * 9
                    if preview_mode == "full_video":
                        report("short_video_preview_started", duration_seconds=round(duration, 3))
                    else:
                        report("montage_sampling_started", samples=len(preview_segments))
                    requested_concurrency = max(1, int(sample_concurrency))
                    sample_semaphore = asyncio.Semaphore(
                        1 if preview_mode == "full_video" else requested_concurrency
                    )
                    completed_samples = 0
                    sample_frame_counts: list[int] = [0] * len(preview_segments)
                    sample_actual_durations: list[float] = [0.0] * len(preview_segments)
                    sample_actual_frame_rates: list[str | None] = [None] * len(preview_segments)

                    failed_samples: list[tuple[int, float, float, str]] = []

                    async def encode_sample(
                        index: int, timestamp: float, clip_duration: float, *,
                        retry: bool = False,
                    ):
                        nonlocal completed_samples
                        clip = clips_dir / f"{index:02d}.mp4"
                        async with sample_semaphore:
                            if preview_mode == "full_video":
                                report("full_video_preview_encoding", duration_seconds=round(duration, 3))
                            else:
                                report(
                                    "sample_retry_started" if retry else "sample_started",
                                    sample=index + 1, samples=len(preview_segments),
                                    timestamp_seconds=round(timestamp, 3),
                                    attempt=2 if retry else 1,
                                )
                            clip.unlink(missing_ok=True)
                            command = [
                                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                                "-ss", f"{timestamp:.3f}", "-seekable", "1",
                                "-rw_timeout", "15000000", "-i", input_url,
                                "-t", f"{clip_duration:.6f}", "-map", video_stream_selector, "-an", "-sn",
                                "-vf", f"scale='min({VIDEO_WIDTH},iw)':'min({VIDEO_HEIGHT},ih)':force_original_aspect_ratio=decrease,pad={VIDEO_WIDTH}:{VIDEO_HEIGHT}:(ow-iw)/2:(oh-ih)/2",
                                "-fps_mode", "passthrough", "-c:v", "libx264", "-preset", "veryfast",
                                "-crf", "30", "-pix_fmt", "yuv420p", "-threads", "1", str(clip),
                            ]
                            try:
                                await asyncio.to_thread(_run, command, timeout=180 if retry else 120)
                            except Exception as error:
                                clip.unlink(missing_ok=True)
                                if not retry:
                                    return (index, timestamp, clip_duration, str(error)[:500])
                                report(
                                    "sample_failed", sample=index + 1, samples=len(preview_segments),
                                    error=str(error)[:500],
                                )
                                return None
                            if clip.is_file() and clip.stat().st_size:
                                # A tiny MP4 may contain only headers and no
                                # decodable frame after an interrupted range read.
                                # Validate the encoded output before accepting it.
                                try:
                                    validation = await asyncio.to_thread(_run, [
                                        "ffprobe", "-v", "error", "-select_streams", "v:0",
                                        "-count_frames",
                                        "-show_entries", "stream=codec_type,width,height,avg_frame_rate,r_frame_rate,nb_read_frames:format=duration",
                                        "-of", "json", str(clip),
                                    ], timeout=30)
                                    validation_data = json.loads(
                                        validation.stdout.decode("utf-8", "replace")
                                    )
                                    video_streams = validation_data.get("streams") or []
                                    if not video_streams or not video_streams[0].get("width") or not video_streams[0].get("height"):
                                        raise RuntimeError("sample contains no valid video stream")
                                    encoded_duration = float(
                                        (validation_data.get("format") or {}).get("duration") or 0
                                    )
                                    frame_count = _int_or_none(video_streams[0].get("nb_read_frames")) or 0
                                    if frame_count <= 0:
                                        raise RuntimeError("sample contains no counted video frames")
                                    if preview_mode == "sampled_montage" and abs(encoded_duration - 1.0) > 0.05:
                                        raise RuntimeError(
                                            f"sample duration is {encoded_duration:.3f}s; expected 1.000s"
                                        )
                                    sample_frame_counts[index] = frame_count
                                    sample_actual_durations[index] = encoded_duration
                                    sample_actual_frame_rates[index] = (
                                        video_streams[0].get("avg_frame_rate")
                                        or video_streams[0].get("r_frame_rate")
                                    )
                                except Exception as validation_error:
                                    clip.unlink(missing_ok=True)
                                    if not retry:
                                        return (
                                            index, timestamp, clip_duration,
                                            f"invalid sample: {validation_error}"[:500],
                                        )
                                    report(
                                        "sample_failed", sample=index + 1,
                                        samples=len(preview_segments),
                                        error=f"invalid_sample: {validation_error}"[:500],
                                    )
                                    return None
                                completed_samples += 1
                                details = {
                                    "sample": index + 1, "samples": len(preview_segments),
                                    "clip_bytes": clip.stat().st_size,
                                    "completed_samples": completed_samples,
                                }
                                report("full_video_preview_encoded" if preview_mode == "full_video" else "sample_complete", **details)
                                return clip
                            if not retry:
                                return (index, timestamp, clip_duration, "FFmpeg produced an empty clip")
                            report("sample_failed", sample=index + 1, samples=len(preview_segments), error="empty_clip")
                            return None

                    # Launch all requested samples concurrently. A timed-out or failed
                    # sample is retried once after the initial batch, avoiding a single
                    # slow seek aborting the entire directory archive.
                    sample_tasks = [
                        asyncio.create_task(
                            encode_sample(index, timestamp, clip_duration),
                            name=f"directory-preview-sample-{file_id}-{index + 1}",
                        )
                        for index, (timestamp, clip_duration) in enumerate(preview_segments)
                    ]
                    try:
                        # return_exceptions prevents an individual FFmpeg task
                        # failure from cancelling sibling samples. encode_sample
                        # already converts ordinary failures into retry records;
                        # this also protects against unexpected task exceptions.
                        raw_results = await asyncio.gather(
                            *sample_tasks, return_exceptions=True
                        )
                    except asyncio.CancelledError:
                        for task in sample_tasks:
                            if not task.done():
                                task.cancel()
                        await asyncio.gather(*sample_tasks, return_exceptions=True)
                        raise
                    sample_results = []
                    for index, result in enumerate(raw_results):
                        if isinstance(result, BaseException):
                            timestamp, clip_duration = preview_segments[index]
                            sample_results.append((
                                index, timestamp, clip_duration,
                                f"{type(result).__name__}: {result}"[:500],
                            ))
                        else:
                            sample_results.append(result)
                    retry_jobs = [item for item in sample_results if isinstance(item, tuple)]
                    clips = [item for item in sample_results if isinstance(item, Path)]
                    for index, timestamp, clip_duration, first_error in retry_jobs:
                        report(
                            "sample_retry", sample=index + 1, samples=len(preview_segments),
                            reason=first_error,
                        )
                        retried = await encode_sample(index, timestamp, clip_duration, retry=True)
                        if retried is not None:
                            clips.append(retried)
                        else:
                            failed_samples.append((index + 1, timestamp, clip_duration, first_error))
                    clips.sort(key=lambda item: int(item.stem))
                    if not clips:
                        raise RuntimeError("FFmpeg could not produce any preview clips after retrying failed samples")
                    if preview_mode == "sampled_montage" and (
                        len(clips) != 9 or failed_samples or len(preview_segments) != 9
                    ):
                        raise RuntimeError(
                            "Incomplete video montage: expected 9 validated one-second samples, "
                            f"got {len(clips)} clips and {len(failed_samples)} failed samples"
                        )
                    record["video_metadata"]["requested_samples"] = len(preview_segments)
                    record["video_metadata"]["completed_samples"] = len(clips)
                    record["video_metadata"]["failed_samples"] = [item[0] for item in failed_samples]
                    record["video_metadata"]["sample_frame_counts"] = sample_frame_counts
                    record["video_metadata"]["sample_actual_durations_seconds"] = [
                        round(value, 6) for value in sample_actual_durations
                    ]
                    record["video_metadata"]["sample_actual_frame_rates"] = sample_actual_frame_rates
                    if failed_samples:
                        record.setdefault("preview_warnings", {})["video_preview"] = "partial_montage"
                        report(
                            "montage_partial", completed_samples=len(clips),
                            failed_samples=[item[0] for item in failed_samples],
                        )
                    report("assembling_preview", completed_samples=len(clips))
                    preview = root / "preview.mp4"
                    if preview_mode == "full_video" and len(clips) == 1:
                        # Preserve the original timeline and frame cadence for short sources.
                        await asyncio.to_thread(shutil.copy2, clips[0], preview)
                    else:
                        concat = clips_dir / "concat.txt"
                        concat.write_text("".join(f"file '{clip.as_posix()}'\n" for clip in clips), encoding="utf-8")
                        await asyncio.to_thread(_run, [
                            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                            "-f", "concat", "-safe", "0", "-i", str(concat),
                            # VFR preserves the timestamps and source cadence of the
                            # independently encoded samples. Never inject an FPS filter
                            # or -r value here.
                            "-an", "-fps_mode", "vfr",
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "30",
                            "-pix_fmt", "yuv420p", "-threads", "1",
                            "-movflags", "+faststart", str(preview),
                        ], timeout=180)

                    final_probe = await asyncio.to_thread(_run, [
                        "ffprobe", "-v", "error", "-select_streams", "v:0",
                        "-count_frames",
                        "-show_entries", "stream=avg_frame_rate,r_frame_rate,nb_read_frames,width,height:format=duration",
                        "-of", "json", str(preview),
                    ], timeout=45)
                    final_data = json.loads(final_probe.stdout.decode("utf-8", "replace"))
                    final_streams = final_data.get("streams") or []
                    if not final_streams or not final_streams[0].get("width") or not final_streams[0].get("height"):
                        preview.unlink(missing_ok=True)
                        raise RuntimeError("Final preview contains no valid video stream")
                    final_duration = float((final_data.get("format") or {}).get("duration") or 0)
                    final_frame_count = _int_or_none(final_streams[0].get("nb_read_frames")) or 0
                    expected_frame_count = sum(sample_frame_counts)
                    if final_frame_count <= 0:
                        preview.unlink(missing_ok=True)
                        raise RuntimeError("Final preview contains no counted video frames")
                    if preview_mode == "sampled_montage":
                        if len(clips) != 9 or len(preview_segments) != 9 or failed_samples:
                            preview.unlink(missing_ok=True)
                            raise RuntimeError("Refusing to publish an incomplete nine-sample montage")
                        if abs(final_duration - 9.0) > 0.15:
                            preview.unlink(missing_ok=True)
                            raise RuntimeError(
                                f"Montage duration is {final_duration:.3f}s; expected 9.000s"
                            )
                        if final_frame_count != expected_frame_count:
                            preview.unlink(missing_ok=True)
                            raise RuntimeError(
                                f"Montage has {final_frame_count} frames; the nine source-rate samples "
                                f"contain {expected_frame_count} frames"
                            )
                    record["video_metadata"]["preview_duration_seconds"] = final_duration
                    record["video_metadata"]["preview_frame_count"] = final_frame_count
                    record["video_metadata"]["preview_frame_rate"] = (
                        final_streams[0].get("avg_frame_rate")
                        or final_streams[0].get("r_frame_rate")
                    )
                    record["video_metadata"]["preview_r_frame_rate"] = final_streams[0].get("r_frame_rate")
                    report("thumbnail_started")
                    thumbnail = root / "thumbnail.webp"
                    # The preview samples are already local. Extracting embedded
                    # cover art from the remote stream can trigger another long
                    # seek (and often times out on multi-track MKV files), so use
                    # the first successfully sampled clip instead.
                    thumbnail_source = "generated_frame"
                    await asyncio.to_thread(_run, [
                        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                        "-i", str(clips[0]), "-frames:v", "1",
                        "-vf", f"scale='min({MAX_THUMBNAIL_EDGE},iw)':'min({MAX_THUMBNAIL_EDGE},ih)':force_original_aspect_ratio=decrease",
                        "-an", "-c:v", "libwebp", "-quality", "72", "-threads", "1", str(thumbnail),
                    ], timeout=45)
                    report(
                        "thumbnail_complete",
                        thumbnail_bytes=thumbnail.stat().st_size if thumbnail.exists() else 0,
                        thumbnail_source=thumbnail_source,
                    )
                    record["video_preview"] = preview.relative_to(output_dir).as_posix()
                    record["thumbnail"] = thumbnail.relative_to(output_dir).as_posix()
                    record["video_metadata"]["thumbnail_source"] = thumbnail_source
                    record["video_metadata"]["range_bytes_read"] = range_source.budget["used"] if range_source else None
                    report(
                        "preview_complete",
                        preview_bytes=preview.stat().st_size,
                        range_bytes_read=record["video_metadata"]["range_bytes_read"],
                    )
                finally:
                    shutil.rmtree(clips_dir, ignore_errors=True)
        except asyncio.CancelledError:
            # Cancellation (normally Ctrl+C/shutdown) must stop FFmpeg work and
            # propagate to the caller; never rewrite it as a failed preview.
            report("preview_cancelled", reason="task_cancelled")
            raise
        except Exception as error:
            if range_source is not None:
                record["video_metadata"]["range_bytes_read"] = range_source.budget["used"]
                record["video_metadata"]["range_parts_downloaded"] = range_source.budget["parts_downloaded"]
            report("preview_failed", error=str(error)[:800])
            record["preview_warnings"] = {
                "video_preview": "range_sampling_failed",
                "error": str(error)[:1600],
            }
            record["video_metadata"]["range_sampling_error"] = str(error)[:1600]
    _enforce_preview_asset_size(record, output_dir)
    metadata_path = root / "metadata.json"
    metadata_path.write_text(json.dumps(record, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    record["metadata"] = metadata_path.relative_to(output_dir).as_posix()
    return record


def _video_montage(source: Path, destination: Path, duration: float) -> bool:
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None or duration <= 0:
        return False
    clip_dir = Path(tempfile.mkdtemp(prefix="sl-video-clips-"))
    clips: list[Path] = []
    try:
        preview_mode, preview_segments = _preview_plan(duration)
        if preview_mode == "sampled_montage":
            anchors = [start for start, _ in preview_segments]
            selected_times, _selection_methods = _select_scene_sample_times(
                str(source), duration, anchors
            )
            preview_segments = [
                (timestamp, VIDEO_SAMPLE_SECONDS) for timestamp in selected_times
            ]
        for index, (start, clip_duration) in enumerate(preview_segments):
            output = clip_dir / f"{index:02d}.mp4"
            command = [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-ss", f"{start:.3f}", "-i", str(source), "-t", f"{clip_duration:.6f}",
                "-an", "-vf",
                f"scale='min({VIDEO_WIDTH},iw)':'min({VIDEO_HEIGHT},ih)':force_original_aspect_ratio=decrease,"
                f"pad={VIDEO_WIDTH}:{VIDEO_HEIGHT}:(ow-iw)/2:(oh-ih)/2",
                "-fps_mode", "passthrough", "-c:v", "libx264", "-preset", "veryfast",
                "-crf", "30", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                "-threads", "1", str(output),
            ]
            _run(command, timeout=60)
            if not output.exists() or not output.stat().st_size:
                raise RuntimeError(f"Sample {index + 1} produced no preview asset")
            sample_probe = _run([
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=width,height:format=duration",
                "-of", "json", str(output),
            ], timeout=30)
            sample_data = json.loads(sample_probe.stdout.decode("utf-8", "replace"))
            sample_streams = sample_data.get("streams") or []
            sample_duration = float((sample_data.get("format") or {}).get("duration") or 0)
            if not sample_streams or not sample_streams[0].get("width") or not sample_streams[0].get("height"):
                raise RuntimeError(f"Sample {index + 1} contains no valid video stream")
            if preview_mode == "sampled_montage" and abs(sample_duration - 1.0) > 0.05:
                raise RuntimeError(
                    f"Sample {index + 1} is {sample_duration:.3f}s instead of 1.000s"
                )
            clips.append(output)

        if preview_mode == "sampled_montage" and len(clips) != 9:
            raise RuntimeError(f"Refusing to publish {len(clips)} of 9 required samples")

        if preview_mode == "full_video" and len(clips) == 1:
            shutil.copy2(clips[0], destination)
        else:
            concat_file = clip_dir / "concat.txt"
            concat_file.write_text("".join(f"file '{clip.as_posix()}'\n" for clip in clips), encoding="utf-8")
            _run([
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-f", "concat", "-safe", "0", "-i", str(concat_file),
                "-an", "-fps_mode", "vfr", "-c:v", "libx264",
                "-preset", "veryfast", "-crf", "30", "-pix_fmt", "yuv420p",
                "-threads", "1", "-movflags", "+faststart", str(destination),
            ], timeout=180)

        final_probe = _run([
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height:format=duration",
            "-of", "json", str(destination),
        ], timeout=30)
        final_data = json.loads(final_probe.stdout.decode("utf-8", "replace"))
        final_streams = final_data.get("streams") or []
        final_duration = float((final_data.get("format") or {}).get("duration") or 0)
        if not final_streams or not final_streams[0].get("width") or not final_streams[0].get("height"):
            raise RuntimeError("Final preview contains no valid video stream")
        if preview_mode == "sampled_montage" and abs(final_duration - 9.0) > 0.15:
            raise RuntimeError(
                f"Final montage is {final_duration:.3f}s instead of 9.000s"
            )
        return destination.exists() and destination.stat().st_size > 0
    except Exception:
        destination.unlink(missing_ok=True)
        return False
    finally:
        shutil.rmtree(clip_dir, ignore_errors=True)


def _video_thumbnail(source: Path, destination: Path, duration: float) -> bool:
    """Extract one low-resolution representative frame for the grid card."""
    if shutil.which("ffmpeg") is None or duration <= 0:
        return False
    timestamp = min(max(0.0, duration * 0.1), max(0.0, duration - 0.05))
    try:
        _run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-ss", f"{timestamp:.3f}", "-i", str(source), "-frames:v", "1",
            "-vf", f"scale='min({MAX_THUMBNAIL_EDGE},iw)':'min({MAX_THUMBNAIL_EDGE},ih)':force_original_aspect_ratio=decrease",
            "-an", "-c:v", "libwebp", "-quality", "72", "-threads", "1", str(destination),
        ], timeout=45)
        return destination.exists() and destination.stat().st_size > 0
    except Exception:
        destination.unlink(missing_ok=True)
        return False


def _image_preview(source: Path, destination: Path) -> dict[str, int] | None:
    """Create a visually faithful, aspect-ratio-preserving WebP thumbnail."""
    try:
        from PIL import Image, ImageOps
        with Image.open(source) as original:
            image = ImageOps.exif_transpose(original)
            source_width, source_height = image.size
            has_alpha = (
                image.mode in {"RGBA", "LA"}
                or "transparency" in getattr(image, "info", {})
            )
            image = image.convert("RGBA" if has_alpha else "RGB")
            image.thumbnail(
                (MAX_THUMBNAIL_EDGE, MAX_THUMBNAIL_EDGE),
                Image.Resampling.LANCZOS,
            )
            preview_width, preview_height = image.size
            image.save(destination, "WEBP", quality=82, method=4)
        if not destination.is_file() or destination.stat().st_size <= 0:
            return None
        return {
            "source_width": int(source_width),
            "source_height": int(source_height),
            "preview_width": int(preview_width),
            "preview_height": int(preview_height),
        }
    except Exception:
        destination.unlink(missing_ok=True)
        return None


def _pdf_preview(source: Path, destination: Path) -> bool:
    """Render the first PDF page to a bounded WebP thumbnail."""
    try:
        import fitz
        from PIL import Image
        document = fitz.open(source)
        try:
            if not document.page_count:
                return False
            page = document.load_page(0)
            scale = min(1.0, MAX_THUMBNAIL_EDGE / max(page.rect.width, page.rect.height))
            pixmap = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
            image = Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
            image.save(destination, "WEBP", quality=74, method=4)
            return destination.is_file() and destination.stat().st_size > 0
        finally:
            document.close()
    except Exception:
        try:
            _run([
                "pdftoppm", "-f", "1", "-singlefile", "-scale-to", str(MAX_THUMBNAIL_EDGE),
                "-webp", str(source), str(destination.with_suffix("")),
            ], timeout=60)
            produced = destination.with_suffix(".webp")
            if produced.is_file() and produced.stat().st_size:
                produced.replace(destination)
                return True
        except Exception:
            pass
        destination.unlink(missing_ok=True)
        return False


def _powerpoint_preview(source: Path, destination: Path) -> bool:
    """Render slide one through LibreOffice, then convert it to WebP."""
    executable = shutil.which("libreoffice") or shutil.which("soffice")
    if not executable:
        return False
    with tempfile.TemporaryDirectory(prefix="sl-ppt-preview-") as temporary:
        root = Path(temporary)
        profile = root / "lo-profile"
        rendered = root / "rendered"
        rendered.mkdir()
        try:
            _run([
                executable, "-env:UserInstallation=" + profile.as_uri(),
                "--headless", "--convert-to", "pdf", "--outdir", str(rendered), str(source),
            ], timeout=90)
            pdf_path = rendered / (source.stem + ".pdf")
            if not pdf_path.is_file() or not pdf_path.stat().st_size:
                return False
            return _pdf_preview(pdf_path, destination)
        except Exception:
            destination.unlink(missing_ok=True)
            return False


def _text_preview(source: Path, destination: Path) -> dict[str, int] | None:
    """Keep a small, readable text excerpt with a strict line/character bound."""
    try:
        with source.open("rb") as stream:
            raw = stream.read(MAX_TEXT_BYTES)
        decoded = raw.decode("utf-8-sig", "replace")
        lines = decoded.splitlines()[:12]
        preview_text = "\n".join(lines)[:4000]
        if not preview_text:
            preview_text = "(Empty text file)"
        destination.write_text(preview_text, encoding="utf-8")
        return {
            "preview_lines": len(preview_text.splitlines()),
            "preview_characters": len(preview_text),
            "source_bytes_read": len(raw),
        }
    except Exception:
        destination.unlink(missing_ok=True)
        return None


def _kind(name: str, mime: str) -> str:
    suffix = Path(name).suffix.casefold()
    content_type = (mime or mimetypes.guess_type(name)[0] or "").casefold()
    image_extensions = {
        ".jpg", ".jpeg", ".jpe", ".jfif", ".png", ".apng", ".gif", ".webp",
        ".bmp", ".dib", ".tif", ".tiff", ".avif", ".heic", ".heif", ".ico",
    }
    if content_type.startswith("image/") or suffix in image_extensions:
        return "image"
    if content_type == "application/pdf" or suffix == ".pdf":
        return "pdf"
    if suffix in {".ppt", ".pptx"} or content_type in {
        "application/vnd.ms-powerpoint",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    }:
        return "presentation"
    if content_type.startswith("video/") or suffix in {
        ".mkv", ".mp4", ".mov", ".webm", ".avi", ".m4v", ".ts", ".mpg", ".mpeg",
        ".m2ts", ".flv", ".wmv", ".3gp", ".3g2",
    }:
        return "video"
    if content_type.startswith("text/") or suffix in {
        ".txt", ".text", ".log", ".csv", ".tsv", ".json", ".jsonl", ".xml",
        ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".env",
        ".html", ".htm", ".css", ".scss", ".sass", ".js", ".jsx", ".mjs", ".cjs",
        ".ts", ".tsx", ".py", ".pyw", ".ipynb", ".c", ".h", ".cc", ".cpp",
        ".cxx", ".hpp", ".hh", ".hxx", ".rs", ".go", ".java", ".kt", ".kts",
        ".swift", ".rb", ".php", ".sh", ".bash", ".zsh", ".fish", ".sql",
        ".r", ".lua", ".pl", ".pm", ".ex", ".exs", ".erl", ".hrl", ".hs",
        ".lhs", ".scala", ".sc", ".dart", ".vue", ".svelte", ".graphql",
        ".gql", ".proto", ".make", ".cmake", ".dockerfile", ".gitignore",
        ".editorconfig", ".diff", ".patch", ".properties", ".gradle", ".md5",
        ".url", ".bat", ".cmd", ".md", ".markdown", ".mdown", ".mkd",
    }:
        return "text"
    return "other"


def _enforce_preview_asset_size(record: dict[str, Any], output_dir: Path) -> None:
    """Drop a single oversized/unavailable preview without invalidating its ZIP shard."""
    warnings = {}
    for key in ("thumbnail", "video_preview", "text_preview"):
        relative = record.get(key)
        if not relative:
            continue
        asset_path = output_dir / str(relative)
        try:
            asset_size = asset_path.stat().st_size
        except OSError:
            record.pop(key, None)
            warnings[key] = "asset_unavailable"
            continue
        if asset_size > MAX_PREVIEW_ASSET_BYTES:
            asset_path.unlink(missing_ok=True)
            record.pop(key, None)
            warnings[key] = "asset_too_large"
    if warnings:
        record.setdefault("preview_warnings", {}).update(warnings)


def _generate_one(source: Path, file_record: dict[str, Any], output_dir: Path) -> dict[str, Any]:
    file_id = str(int(file_record["id"]))
    root = output_dir / "files" / file_id
    root.mkdir(parents=True, exist_ok=True)
    name = str(file_record.get("name") or source.name)
    mime = str(file_record.get("type") or "")
    kind = _kind(name, mime)
    sidecar = source.with_suffix(source.suffix + ".preview.json")
    if kind == "video" and sidecar.is_file():
        record = json.loads(sidecar.read_text(encoding="utf-8"))
        record["name"] = name
        record["type"] = mime
        record["size"] = int(file_record.get("size") or 0)
        _enforce_preview_asset_size(record, output_dir)
        metadata_path = root / "metadata.json"
        metadata_path.write_text(json.dumps(record, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        record["metadata"] = metadata_path.relative_to(output_dir).as_posix()
        return record
    record: dict[str, Any] = {
        "file_id": int(file_record["id"]),
        "name": name,
        "type": mime,
        "size": int(file_record.get("size") or source.stat().st_size),
        "kind": kind,
    }
    if kind == "image":
        target = root / "thumbnail.webp"
        image_metadata = _image_preview(source, target)
        if image_metadata:
            record["thumbnail"] = target.relative_to(output_dir).as_posix()
            record["image_metadata"] = image_metadata
        else:
            record["preview_warnings"] = {"thumbnail": "image_decode_or_resize_failed"}
    elif kind == "pdf":
        target = root / "first_page.webp"
        if _pdf_preview(source, target):
            record["thumbnail"] = target.relative_to(output_dir).as_posix()
            record["document_preview"] = {"kind": "pdf", "page": 1}
        else:
            record["preview_warnings"] = {"thumbnail": "pdf_render_failed_or_missing_renderer"}
    elif kind == "presentation":
        target = root / "first_slide.webp"
        if _powerpoint_preview(source, target):
            record["thumbnail"] = target.relative_to(output_dir).as_posix()
            record["document_preview"] = {"kind": "presentation", "slide": 1}
        else:
            record["preview_warnings"] = {
                "thumbnail": "presentation_render_failed_or_libreoffice_missing"
            }
    elif kind == "text":
        target = root / "text_preview.txt"
        text_metadata = _text_preview(source, target)
        if text_metadata:
            record["text_preview"] = target.relative_to(output_dir).as_posix()
            record["text_preview_metadata"] = text_metadata
    elif kind == "video":
        record["video_metadata"] = _probe(source)
        duration = float(record["video_metadata"].get("duration_seconds") or 0)
        record["video_metadata"]["preview_mode"] = _preview_plan(duration)[0]
        target = root / "preview.mp4"
        if _video_montage(source, target, duration):
            record["video_preview"] = target.relative_to(output_dir).as_posix()
        thumbnail = root / "thumbnail.webp"
        if _video_thumbnail(source, thumbnail, duration):
            record["thumbnail"] = thumbnail.relative_to(output_dir).as_posix()
    _enforce_preview_asset_size(record, output_dir)
    metadata_path = root / "metadata.json"
    metadata_path.write_text(json.dumps(record, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    record["metadata"] = metadata_path.relative_to(output_dir).as_posix()
    return record


def build_directory_archives(
    directory_id: int,
    directory_path: str,
    file_sources: list[tuple[dict[str, Any], str | Path]],
    workspace: str | Path,
    *,
    total_directories: int = 0,
    preserved_records: dict[int, dict[str, Any]] | None = None,
    preserved_root: str | Path | None = None,
) -> tuple[list[Path], dict[str, Any]]:
    """Build deterministic-size ZIP shards for the immediate file records only.

    file_sources consists of (file record, local source path) pairs supplied by
    either upload finalization or a directory backfill worker.
    """
    base = Path(workspace)
    base.mkdir(parents=True, exist_ok=True)
    files_dir = base / "payload"
    staged_assets = base / "staged-video-assets"
    staged_records: dict[str, dict[str, Any]] = {}
    if not staged_assets.exists():
        staged_assets = base.parent / "staged-video-assets"
    if staged_assets.exists():
        for staged_file in staged_assets.rglob("*"):
            if not staged_file.is_file() or staged_file.name != "metadata.json":
                continue
            try:
                record = json.loads(staged_file.read_text(encoding="utf-8"))
                staged_records[str(int(record["file_id"]))] = record
            except Exception:
                continue
    shutil.rmtree(files_dir, ignore_errors=True)
    files_dir.mkdir(parents=True, exist_ok=True)
    if staged_assets.exists():
        for staged_file in staged_assets.rglob("*"):
            if staged_file.is_file():
                relative = staged_file.relative_to(staged_assets)
                target = files_dir / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(staged_file, target)
    records = []
    preserved_records = preserved_records or {}
    preserved_root_path = Path(preserved_root) if preserved_root is not None else None
    for file_record, source_path in file_sources:
        file_id = str(int(file_record["id"]))
        preserved = preserved_records.get(int(file_id))
        if preserved is not None and preserved_root_path is not None:
            record = dict(preserved)
            record["name"] = str(file_record.get("name") or record.get("name") or "")
            record["type"] = str(file_record.get("type") or record.get("type") or "")
            record["size"] = max(0, int(file_record.get("size") or 0))
            for key in ("metadata", "thumbnail", "text_preview", "video_preview"):
                relative = record.get(key)
                if not relative:
                    continue
                source_asset = preserved_root_path / relative
                target_asset = files_dir / relative
                if not source_asset.is_file():
                    raise FileNotFoundError(f"Preserved preview member is missing: {relative}")
                target_asset.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source_asset, target_asset)
            records.append(record)
            continue
        source = Path(source_path)
        try:
            if not source.is_file():
                raise FileNotFoundError("The original source file is unavailable")
            file_id = str(int(file_record["id"]))
            staged_record = staged_records.get(file_id)
            if staged_record is not None and _kind(
                str(file_record.get("name") or source.name),
                str(file_record.get("type") or ""),
            ) == "video":
                staged_record["name"] = str(file_record.get("name") or source.name)
                staged_record["type"] = str(file_record.get("type") or "")
                staged_record["size"] = max(0, int(file_record.get("size") or 0))
                _enforce_preview_asset_size(staged_record, files_dir)
                metadata_path = files_dir / "files" / file_id / "metadata.json"
                metadata_path.parent.mkdir(parents=True, exist_ok=True)
                metadata_path.write_text(
                    json.dumps(staged_record, ensure_ascii=False, separators=(",", ":")),
                    encoding="utf-8",
                )
                staged_record["metadata"] = metadata_path.relative_to(files_dir).as_posix()
                records.append(staged_record)
            else:
                records.append(_generate_one(source, file_record, files_dir))
        except Exception as error:
            record = {
                "file_id": int(file_record["id"]),
                "name": str(file_record.get("name") or source.name),
                "type": str(file_record.get("type") or "application/octet-stream"),
                "size": max(0, int(file_record.get("size") or 0)),
                "kind": "other",
                "preview_error": type(error).__name__,
            }
            relative = f"files/{record['file_id']}/metadata.json"
            metadata_path = files_dir / relative
            metadata_path.parent.mkdir(parents=True, exist_ok=True)
            metadata_path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
            record["metadata"] = relative
            records.append(record)
    files = sorted(records, key=lambda item: item["file_id"])
    manifest = {
        "schema_version": 2,
        "directory_id": int(directory_id),
        "directory_path": directory_path,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "statistics": {
            "total_files": len(files),
            "total_directories": max(0, int(total_directories)),
        },
        "files": files,
    }
    shards: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    current_size = 0
    for record in files:
        record_size = sum(
            (files_dir / record[key]).stat().st_size
            for key in ("metadata", "thumbnail", "text_preview", "video_preview")
            if record.get(key) and (files_dir / record[key]).exists()
        )
        if current and (len(current) >= MAX_FILES_PER_SHARD or current_size + record_size > MAX_SHARD_BYTES):
            shards.append(current)
            current, current_size = [], 0
        current.append(record)
        current_size += record_size
    if current or not shards:
        shards.append(current)

    archive_paths: list[Path] = []
    for index, shard_records in enumerate(shards, start=1):
        shard_manifest = dict(manifest)
        shard_manifest["files"] = shard_records
        shard_manifest["shard"] = {"index": index, "count": len(shards)}
        archive = base / f"directory-{directory_id}-shard-{index:04d}.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=4) as zipped:
            zipped.writestr("manifest.json", json.dumps(shard_manifest, ensure_ascii=False, separators=(",", ":")))
            for record in shard_records:
                for key in ("metadata", "thumbnail", "text_preview", "video_preview"):
                    relative = record.get(key)
                    if relative:
                        path = files_dir / relative
                        if path.is_file():
                            zipped.write(path, relative)
        archive_paths.append(archive)
    return archive_paths, manifest


async def _upload_archive(path: Path, username: str, directory_id: int, shard_index: int) -> dict[str, Any]:
    """Upload a ZIP as ordered Discord chunks through the shared fair scheduler."""
    from core.discord_storage import Discord
    from core.transfers.progress import Progress
    import uuid
    size = path.stat().st_size
    progress = Progress(path.name, "Uploading directory preview archive", size)
    links: list[str] = []
    chunk_size = int(Discord.MAX_SIZE)
    for index, offset in enumerate(range(0, size, chunk_size)):
        length = min(chunk_size, size - offset)
        async def load(offset=offset, length=length):
            def read():
                with path.open("rb") as stream:
                    stream.seek(offset)
                    return stream.read(length)
            payload = await asyncio.to_thread(read)
            if len(payload) != length:
                raise OSError("Could not read complete archive chunk")
            return payload
        reference = await Discord.upload_part(
            load,
            f"sl-dir-{directory_id}-{shard_index}-{index}-{uuid.uuid4().hex}.bin",
            progress,
            producer=progress,
        )
        links.append(reference)
        progress.transfer += length
    return {
        "archive_id": f"{directory_id}-{shard_index}-{uuid.uuid4().hex[:8]}",
        "size": size,
        "links": links,
    }


async def upload_directory_archives(
    directory_id: int, username: str, archive_paths: list[Path], manifest: dict[str, Any],
) -> list[dict[str, Any]]:
    """Upload ZIP shards and atomically publish only their durable storage references."""
    archives = []
    for index, path in enumerate(archive_paths, start=1):
        archives.append(await _upload_archive(path, username, directory_id, index))
    from backend.database.models import Directory
    await Directory.set_metadata_archives(username, directory_id, archives, manifest)
    return archives

_DIRECTORY_PREVIEW_REBUILD_TASKS: dict[tuple[str, int], asyncio.Task] = {}
_DIRECTORY_PREVIEW_BACKGROUND_TASKS: set[asyncio.Task] = set()


async def _run_scheduled_directory_archive_refresh(key: tuple[str, int]) -> None:
    """Run coalesced new-file refreshes through one globally throttled preview worker."""
    global _DIRECTORY_PREVIEW_WORKER_LOCK, _DIRECTORY_PREVIEW_LAST_REFRESH_STARTED_AT
    username, directory_id = key
    first_run = True
    try:
        while key in _DIRECTORY_PREVIEW_REFRESH_PENDING:
            delay = (
                DIRECTORY_PREVIEW_REFRESH_DEBOUNCE_SECONDS
                if first_run else DIRECTORY_PREVIEW_REFRESH_MIN_INTERVAL_SECONDS
            )
            if delay > 0:
                await asyncio.sleep(delay)

            from core.ingestion.queue import (
                enqueue_background_ingestion_task, ingestion_upload_slot,
                cancel_ingestion_upload,
            )
            ticket = await enqueue_background_ingestion_task(
                f"Directory preview refresh · {directory_id}",
                username,
            )
            try:
                async with ingestion_upload_slot(ticket):
                    if _DIRECTORY_PREVIEW_WORKER_LOCK is None:
                        _DIRECTORY_PREVIEW_WORKER_LOCK = asyncio.Lock()
                    async with _DIRECTORY_PREVIEW_WORKER_LOCK:
                        loop = asyncio.get_running_loop()
                        remaining = (
                            DIRECTORY_PREVIEW_REFRESH_MIN_INTERVAL_SECONDS
                            - (loop.time() - _DIRECTORY_PREVIEW_LAST_REFRESH_STARTED_AT)
                        )
                        if remaining > 0:
                            await asyncio.sleep(remaining)
                        _DIRECTORY_PREVIEW_LAST_REFRESH_STARTED_AT = loop.time()
                        # Keep all temporary archive/source files inside the
                        # queue-owned workspace. It is removed before the next
                        # user-facing transfer receives the global slot.
                        if ticket.root is None:
                            raise RuntimeError("Preview maintenance task has no staging root")
                        ticket.root.mkdir(parents=True, exist_ok=True)
                        # Absorb every save that arrived while this low-priority
                        # ticket was waiting behind normal transfers. A save after
                        # this point is retained for one follow-up generation.
                        _DIRECTORY_PREVIEW_REFRESH_PENDING.discard(key)
                        # Reuse matching assets from the last generation; only
                        # new, changed, or invalid entries need actual processing.
                        await refresh_directory_archive_by_id(
                            username, directory_id, workspace=ticket.root
                        )
            finally:
                if not ticket.claimed:
                    await cancel_ingestion_upload(ticket)
            first_run = False
    except asyncio.CancelledError:
        _DIRECTORY_PREVIEW_REFRESH_PENDING.discard(key)
        # Do not leave the dashboard polling forever after a graceful shutdown.
        try:
            from backend.database.models import Directory
            directory = await Directory.get(username, did=directory_id)
            jobs = (
                directory.metadata.get("preview_jobs", {})
                if directory is not None and isinstance(directory.metadata, dict)
                else {}
            )
            for file_id, job in jobs.items():
                if isinstance(job, dict) and job.get("status") == "processing":
                    await Directory.set_metadata_preview_job(
                        username, directory_id, int(file_id),
                        status="failed",
                        message="Preview generation stopped before completion.",
                    )
        except Exception:
            pass
        raise
    except Exception as error:
        _DIRECTORY_PREVIEW_REFRESH_PENDING.discard(key)
        try:
            from backend.database.models import Directory
            directory = await Directory.get(username, did=directory_id)
            jobs = (
                directory.metadata.get("preview_jobs", {})
                if directory is not None and isinstance(directory.metadata, dict)
                else {}
            )
            for file_id, job in jobs.items():
                if isinstance(job, dict) and job.get("status") == "processing":
                    await Directory.set_metadata_preview_job(
                        username, directory_id, int(file_id),
                        status="failed",
                        message=f"Preview generation failed: {type(error).__name__}",
                    )
        except Exception:
            pass
        from core.storage import Database
        from core.utils import write_log
        write_log(
            "WARNING", Database, "DIRECTORY PREVIEW", username,
            f"Automatic preview refresh failed directory_id={directory_id}: "
            f"{type(error).__name__}: {str(error)[:240]}",
        )
    finally:
        current = asyncio.current_task()
        if _DIRECTORY_PREVIEW_REFRESH_TASKS.get(key) is current:
            _DIRECTORY_PREVIEW_REFRESH_TASKS.pop(key, None)
            # A new file can be committed as the current pass is finishing.
            # Preserve that notification by starting one follow-up pass.
            if key in _DIRECTORY_PREVIEW_REFRESH_PENDING:
                task = asyncio.create_task(
                    _run_scheduled_directory_archive_refresh(key),
                    name=f"directory-preview-refresh-{directory_id}",
                )
                _DIRECTORY_PREVIEW_REFRESH_TASKS[key] = task
                _DIRECTORY_PREVIEW_BACKGROUND_TASKS.add(task)
                task.add_done_callback(_DIRECTORY_PREVIEW_BACKGROUND_TASKS.discard)


async def schedule_directory_archive_refresh(
    username: str, directory_id: int, file_id: int,
) -> bool:
    """Queue a low-priority archive refresh after a new file is durably inserted."""
    from backend.database.models import Directory

    key = (str(username), int(directory_id))
    if not key[0] or key[1] <= 0 or int(file_id) <= 0:
        return False

    try:
        await Directory.set_metadata_preview_job(
            key[0], key[1], int(file_id),
            status="processing",
            message="Preview generation queued.",
        )
    except Exception as error:
        from core.storage import Database
        from core.utils import write_log
        write_log(
            "WARNING", Database, "DIRECTORY PREVIEW", key[0],
            f"Could not publish queued preview state for file_id={file_id}: {type(error).__name__}",
        )

    _DIRECTORY_PREVIEW_REFRESH_PENDING.add(key)
    active = _DIRECTORY_PREVIEW_REFRESH_TASKS.get(key)
    if active is not None and not active.done():
        return False

    task = asyncio.create_task(
        _run_scheduled_directory_archive_refresh(key),
        name=f"directory-preview-refresh-{directory_id}",
    )
    _DIRECTORY_PREVIEW_REFRESH_TASKS[key] = task
    _DIRECTORY_PREVIEW_BACKGROUND_TASKS.add(task)
    task.add_done_callback(_DIRECTORY_PREVIEW_BACKGROUND_TASKS.discard)
    return True


async def schedule_directory_archive_rebuild(username: str, directory_id: int) -> bool:
    """Queue an explicit directory rebuild behind the shared low-priority worker lock."""
    from backend.database.models import Directory
    from core.storage import Database
    from core.utils import write_log

    key = (str(username), int(directory_id))
    active = _DIRECTORY_PREVIEW_REBUILD_TASKS.get(key)
    if active is not None and not active.done():
        return False

    await Directory.set_metadata_recompute_state(username, directory_id, "processing")

    async def run_rebuild() -> None:
        global _DIRECTORY_PREVIEW_WORKER_LOCK
        try:
            if _DIRECTORY_PREVIEW_WORKER_LOCK is None:
                _DIRECTORY_PREVIEW_WORKER_LOCK = asyncio.Lock()
            # Explicit recomputes share one process-wide lock so simultaneous
            # manual requests cannot compete for CPU, memory, or Discord bandwidth.
            async with _DIRECTORY_PREVIEW_WORKER_LOCK:
                async def update_progress(progress: dict[str, Any]) -> None:
                    await Directory.set_metadata_recompute_state(
                        username, directory_id, "processing", progress=progress
                    )
                await refresh_directory_archive_by_id(
                    username, directory_id, progress_callback=update_progress
                )
            await Directory.set_metadata_recompute_state(
                username, directory_id, "complete",
                progress={"total": 0, "processed": 0, "skipped": 0, "stage": "complete"},
            )
            write_log(
                "INFO", Database, "DIRECTORY PREVIEW", username,
                f"Explicit metadata recompute completed directory_id={directory_id}",
            )
        except asyncio.CancelledError:
            try:
                await Directory.set_metadata_recompute_state(
                    username, directory_id, "cancelled",
                    message="Metadata recompute was cancelled during shutdown.",
                )
            except Exception:
                pass
            raise
        except Exception as error:
            message = f"{type(error).__name__}: {str(error)[:400]}"
            try:
                await Directory.set_metadata_recompute_state(
                    username, directory_id, "failed", message=message
                )
            except Exception as state_error:
                write_log(
                    "ERROR", Database, "DIRECTORY PREVIEW", username,
                    f"Could not persist recompute failure for directory_id={directory_id}: "
                    f"{type(state_error).__name__}",
                )
            write_log(
                "ERROR", Database, "DIRECTORY PREVIEW", username,
                f"Explicit metadata recompute failed directory_id={directory_id}: {message}",
            )
        finally:
            if _DIRECTORY_PREVIEW_REBUILD_TASKS.get(key) is asyncio.current_task():
                _DIRECTORY_PREVIEW_REBUILD_TASKS.pop(key, None)

    task = asyncio.create_task(
        run_rebuild(), name=f"directory-preview-rebuild-{directory_id}"
    )
    _DIRECTORY_PREVIEW_REBUILD_TASKS[key] = task
    _DIRECTORY_PREVIEW_BACKGROUND_TASKS.add(task)
    task.add_done_callback(_DIRECTORY_PREVIEW_BACKGROUND_TASKS.discard)
    return True


async def shutdown_directory_preview_workers() -> None:
    """Cancel and drain preview workers during a graceful application shutdown."""
    tasks = list(_DIRECTORY_PREVIEW_BACKGROUND_TASKS)
    for task in tasks:
        if not task.done() and not task.cancelling():
            task.cancel()
    for task in tasks:
        try:
            await task
        except asyncio.CancelledError:
            pass


async def refresh_directory_archive_by_id(
    username: str, directory_id: int,
    progress_callback: Callable[[dict[str, Any]], Any] | None = None,
    *, workspace: str | Path | None = None,
) -> None:
    """Rebuild and publish the current direct-child archive for one directory.

    This entry point also supports empty directories and does not need a file
    record as an indirect source of directory identity.
    """
    import tempfile
    from core.discord_storage import Discord
    from backend.database.models import Directory, File
    from backend.database.state_store import MemoryManager

    directory = await Directory.get(username, did=directory_id)
    if directory is None or directory.id is None or directory.username != username:
        return
    files = [item for item in await File.get_all(username, directory_id=directory_id)
             if item.id is not None and item.deleted_at is None
             and item.name not in {".clipboard.json", ".__folder__"}]
    total_files = len(files)
    processed_files = 0
    skipped_files = 0
    stored_metadata = getattr(directory, "metadata", {})
    current_metadata = stored_metadata if isinstance(stored_metadata, dict) else {}
    files_by_id = {int(item.id): item for item in files}

    async def report_progress(current_file: Any | None = None, *, skipped: bool = False, stage: str = "processing") -> None:
        nonlocal processed_files, skipped_files
        if current_file is not None:
            processed_files += 1
            if skipped:
                skipped_files += 1
        if progress_callback is not None:
            result = progress_callback({
                "total": total_files, "processed": processed_files,
                "skipped": skipped_files, "current_file": getattr(current_file, "name", None),
                "stage": stage,
            })
            if asyncio.iscoroutine(result):
                await result

    if progress_callback is not None:
        await report_progress(stage="starting")
    temporary_parent = Path(workspace) if workspace is not None else None
    if temporary_parent is not None:
        temporary_parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=f"sl-preview-{directory_id}-",
        dir=str(temporary_parent) if temporary_parent is not None else None,
    ) as temporary:
        root = Path(temporary)
        package_root = root / "package"
        staged_video_assets = package_root / "staged-video-assets"
        preserved_root = root / "preserved"
        preserved_records: dict[int, dict[str, Any]] = {}
        sources = []
        try:
            # Reuse valid per-file records/assets from the previous archive set.
            for archive in current_metadata.get("archives") or []:
                try:
                    with tempfile.TemporaryDirectory(
                        prefix=f"sl-preview-existing-{directory_id}-",
                        dir=str(root),
                    ) as shard_temp:
                        archive_path = await download_archive_shard(archive, shard_temp)
                        manifest = await asyncio.to_thread(read_archive_manifest, archive_path)
                        if int(manifest.get("directory_id", -1)) != directory_id:
                            continue
                        for record in manifest.get("files") or []:
                            try:
                                file_id = int(record.get("file_id") or 0)
                                item = files_by_id.get(file_id)
                                if item is None or file_id in preserved_records:
                                    continue
                                if (str(record.get("name") or "") != str(item.name)
                                    or str(record.get("type") or "") != str(item.type or "")
                                    or int(record.get("size") or 0) != max(0, int(item.size or 0))):
                                    continue
                                if not record.get("metadata"):
                                    continue
                                for key in ("metadata", "thumbnail", "text_preview", "video_preview"):
                                    relative = record.get(key)
                                    if not relative:
                                        continue
                                    payload, _ = await asyncio.to_thread(read_archive_asset, archive_path, relative)
                                    destination = preserved_root / relative
                                    destination.parent.mkdir(parents=True, exist_ok=True)
                                    destination.write_bytes(payload)
                                preserved_records[file_id] = dict(record)
                            except (KeyError, TypeError, ValueError, OSError, zipfile.BadZipFile):
                                continue
                except Exception:
                    # A damaged/unavailable old shard only makes its entries
                    # eligible for regeneration; it must not abort the rebuild.
                    continue
            for item in files:
                info = {"id": item.id, "name": item.name, "type": item.type, "size": item.size}
                if int(item.id) in preserved_records:
                    placeholder = root / f"{item.id}.preserved"
                    placeholder.write_bytes(b"")
                    sources.append((info, placeholder))
                    await report_progress(item, skipped=True, stage="skipped_existing")
                    continue
                if _kind(item.name, item.type or "") == "other":
                    # Unsupported payloads need only a lightweight manifest record.
                    # Never download large ISO/ZIP/installer/repack files just to
                    # establish that no thumbnail or text preview is supported.
                    placeholder = root / f"{item.id}.unsupported"
                    placeholder.write_bytes(b"")
                    sources.append((info, placeholder))
                    await report_progress(item, skipped=True, stage="skipped_unsupported")
                    continue
                if _kind(item.name, item.type or "") == "video":
                    # Explicit rebuilds use the authoritative Discord chunk references.
                    # Do not probe a stale hardcoded LAN public-stream address.
                    await item.ensure_links()
                    expected_size = max(0, int(item.size or 0))
                    expected_parts = (expected_size + int(Discord.MAX_SIZE) - 1) // int(Discord.MAX_SIZE)
                    if len(item.links) != expected_parts:
                        raise OSError(f"File {item.id} has {len(item.links)} chunks; expected {expected_parts}")
                    await generate_range_video_preview(item, info, staged_video_assets, source_url=None, sample_concurrency=DIRECTORY_PREVIEW_SAMPLE_CONCURRENCY)
                    source = root / f"{item.id}.source"
                    source.write_bytes(b"")
                    await report_progress(item, stage="video_complete")
                else:
                    source = root / f"{item.id}.source"
                    await item.ensure_links()
                    expected_size = max(0, int(item.size or 0))
                    expected_parts = (expected_size + int(Discord.MAX_SIZE) - 1) // int(Discord.MAX_SIZE)
                    if len(item.links) != expected_parts:
                        raise OSError(f"File {item.id} has {len(item.links)} chunks; expected {expected_parts}")
                    with source.open("wb") as output:
                        for index in range(expected_parts):
                            expected = min(int(Discord.MAX_SIZE), expected_size - index * int(Discord.MAX_SIZE))
                            chunk = await item.download_part(index, expected)
                            if len(chunk) != expected:
                                raise OSError(f"Could not reconstruct file {item.id} while building its directory archive")
                            output.write(chunk)
                    await MemoryManager.delete_key(MemoryManager._file_links_key(item))
                    await report_progress(item, stage="file_complete")
                sources.append((info, source))
            total_directories = len(await Directory.get_all(username, directory=directory.path))
            archives, manifest = await asyncio.to_thread(
                build_directory_archives, directory_id, str(directory.path), sources,
                package_root, total_directories=total_directories,
                preserved_records=preserved_records, preserved_root=preserved_root,
            )
            if progress_callback is not None:
                await report_progress(stage="uploading_archives")
            await upload_directory_archives(directory_id, username, archives, manifest)
            if progress_callback is not None:
                await report_progress(stage="complete")
        except Exception:
            from backend.database.connection import POOL
            def mark_stale():
                with POOL.connection() as connection:
                    connection.execute(
                        """UPDATE public.directories
                           SET metadata = jsonb_set(
                               COALESCE(metadata, '{"schema_version":2,"generation":0,"archives":[]}'::jsonb),
                               '{status}', '"stale"'::jsonb, TRUE)
                           WHERE id = %s AND username = %s AND deleted_at IS NULL""",
                        (directory_id, username),
                    )
                    connection.commit()
            await asyncio.to_thread(mark_stale)
            await MemoryManager.delete_key(f"user:{username}:directories {directory_id}")
            MemoryManager.mark_metadata_dirty(username)
            raise


async def refresh_directory_archive(file_record, source_path: str | Path | None = None) -> None:
    """Rebuild a directory archive without reconstructing large video originals."""
    import tempfile
    from core.discord_storage import Discord
    from backend.database.models import Directory, File
    from backend.database.state_store import MemoryManager

    directory = await Directory.get(file_record.username, did=file_record.directory_id)
    if directory is None or directory.id is None:
        return
    files = await File.get_all(file_record.username, directory_id=directory.id)
    with tempfile.TemporaryDirectory(prefix=f"sl-preview-{directory.id}-") as temporary:
        root = Path(temporary)
        package_root = root / "package"
        staged_video_assets = package_root / "staged-video-assets"
        sources = []
        try:
            for item in files:
                if item.id is None or item.name in {".clipboard.json", ".__folder__"}:
                    continue
                info = {"id": item.id, "name": item.name, "type": item.type, "size": item.size}
                local_source = Path(source_path) if source_path is not None and int(item.id) == int(file_record.id) else None
                if _kind(item.name, item.type or "") == "video" and not (
                    local_source is not None and local_source.is_file() and not local_source.is_symlink()
                ):
                    share_id = str(getattr(item, "public_slug", "") or "").strip()
                    source_url = resolve_public_stream_url(share_id) if re.fullmatch(r"[0-9a-f]{32}", share_id) else None
                    if source_url is None:
                        await item.ensure_links()
                        expected_parts = (max(0, int(item.size or 0)) + int(Discord.MAX_SIZE) - 1) // int(Discord.MAX_SIZE)
                        if len(item.links) != expected_parts:
                            raise OSError(f"File {item.id} has {len(item.links)} chunks; expected {expected_parts}")
                    await generate_range_video_preview(item, info, staged_video_assets, source_url=source_url)
                    source = root / f"{item.id}.source"
                    source.write_bytes(b"")
                    sources.append((info, source))
                    continue
                if local_source is not None and local_source.is_file() and not local_source.is_symlink():
                    source = local_source
                else:
                    source = root / f"{item.id}.source"
                    await item.ensure_links()
                    expected_size = max(0, int(item.size or 0))
                    expected_parts = (expected_size + int(Discord.MAX_SIZE) - 1) // int(Discord.MAX_SIZE)
                    if len(item.links) != expected_parts:
                        raise OSError(f"File {item.id} has {len(item.links)} chunks; expected {expected_parts}")
                    with source.open("wb") as output:
                        for index in range(expected_parts):
                            expected = min(int(Discord.MAX_SIZE), expected_size - index * int(Discord.MAX_SIZE))
                            chunk = await item.download_part(index, expected)
                            if len(chunk) != expected:
                                raise OSError(f"Could not reconstruct file {item.id} while building its directory archive")
                            output.write(chunk)
                    await MemoryManager.delete_key(MemoryManager._file_links_key(item))
                sources.append((info, source))
            total_directories = len(await Directory.get_all(file_record.username, directory=directory.path))
            archives, manifest = await asyncio.to_thread(
                build_directory_archives,
                directory.id,
                str(directory.path),
                sources,
                package_root,
                total_directories=total_directories,
            )
            await upload_directory_archives(directory.id, file_record.username, archives, manifest)
        except Exception:
            from backend.database.connection import POOL

            def mark_stale():
                with POOL.connection() as connection:
                    connection.execute(
                        """
                        UPDATE public.directories
                        SET metadata = jsonb_set(
                            COALESCE(metadata, '{"schema_version":2,"generation":0,"archives":[]}'::jsonb),
                            '{status}', '"stale"'::jsonb, TRUE
                        )
                        WHERE id = %s AND username = %s AND deleted_at IS NULL
                        """,
                        (directory.id, file_record.username),
                    )
                    connection.commit()
            await asyncio.to_thread(mark_stale)
            await MemoryManager.delete_key(f"user:{file_record.username}:directories {directory.id}")
            MemoryManager.mark_metadata_dirty(file_record.username)
            raise


async def generate_file_preview(source: str | Path, file_record: dict[str, Any], workspace: str | Path) -> dict[str, Any]:
    """Generate one file's assets in a worker thread."""
    return await asyncio.to_thread(_generate_one, Path(source), file_record, Path(workspace))


async def download_archive_shard(archive: dict[str, Any], workspace: str | Path) -> Path:
    """Reassemble one ZIP shard from its ordered durable Discord message references."""
    from core.discord_storage import Discord

    archive_id = str(archive.get("archive_id") or "directory")
    if not archive_id.replace("-", "").replace("_", "").isalnum():
        raise ValueError("Invalid directory archive identifier")
    expected_size = int(archive.get("size") or 0)
    links = archive.get("links") or []
    if expected_size <= 0 or not isinstance(links, list) or not links:
        raise ValueError("Directory archive reference is incomplete")
    expected_parts = (expected_size + int(Discord.MAX_SIZE) - 1) // int(Discord.MAX_SIZE)
    if len(links) != expected_parts:
        raise ValueError(
            f"Directory archive has {len(links)} chunk references; expected {expected_parts}"
        )
    destination = Path(workspace) / f"{archive_id}.zip"
    remaining = expected_size
    with destination.open("wb") as output:
        for reference in links:
            length = min(int(Discord.MAX_SIZE), remaining)
            if length <= 0:
                raise ValueError("Directory archive contains excess chunk references")
            chunk = await Discord.download(str(reference), length)
            if len(chunk) != length:
                raise OSError("Directory archive chunk has an unexpected size")
            output.write(chunk)
            remaining -= length
    if remaining:
        raise OSError("Directory archive is missing one or more chunks")
    return destination


def read_archive_manifest(path: str | Path) -> dict[str, Any]:
    """Read and validate the manifest at the root of a directory ZIP shard."""
    with zipfile.ZipFile(path, "r") as zipped:
        value = json.loads(zipped.read("manifest.json"))
    if not isinstance(value, dict) or not isinstance(value.get("files"), list):
        raise ValueError("Invalid directory preview archive manifest")
    if int(value.get("schema_version") or 0) < 2:
        raise ValueError("Unsupported directory preview archive schema version")
    return value


def read_archive_asset(path: str | Path, relative: str) -> tuple[bytes, str]:
    """Read a ZIP member after rejecting absolute paths and traversal components."""
    from pathlib import PurePosixPath

    candidate = PurePosixPath(str(relative))
    if "\\" in str(relative) or candidate.is_absolute() or not candidate.parts or any(
        part in {"", ".", ".."} for part in candidate.parts
    ):
        raise ValueError("Invalid directory preview asset path")
    with zipfile.ZipFile(path, "r") as zipped:
        info = zipped.getinfo(candidate.as_posix())
        if info.file_size > MAX_PREVIEW_ASSET_BYTES:
            raise ValueError("Preview asset exceeds the permitted size")
        payload = zipped.read(info)
    return payload, mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"


def cache_archive_assets(
    archive_path: str | Path, cache_root: str | Path, directory_id: int, generation: int,
) -> dict[str, Any]:
    """Extract only manifest-declared preview assets into a generation-scoped cache."""
    root = Path(cache_root) / str(int(directory_id)) / str(int(generation))
    manifest = read_archive_manifest(archive_path)
    if int(manifest.get("directory_id", -1)) != int(directory_id):
        raise ValueError("Directory preview archive belongs to a different directory")
    manifest_cache = root / f"{Path(archive_path).stem}.manifest.json"
    manifest_cache.parent.mkdir(parents=True, exist_ok=True)
    temporary_manifest = manifest_cache.with_name(manifest_cache.name + ".tmp")
    temporary_manifest.write_text(json.dumps(manifest, separators=(",", ":")), encoding="utf-8")
    os.replace(temporary_manifest, manifest_cache)
    declared_members = set()
    for record in manifest["files"]:
        file_id = int(record.get("file_id") or 0)
        if file_id <= 0:
            continue
        for key in ("thumbnail", "video_preview", "text_preview"):
            relative = record.get(key)
            if not relative:
                continue
            if relative in declared_members:
                raise ValueError("Directory preview manifest contains a duplicate asset path")
            declared_members.add(relative)
            payload, _ = read_archive_asset(archive_path, relative)
            if not payload:
                raise ValueError(f"Empty directory preview asset: file_id={file_id} asset={key}")
            suffix = Path(str(relative)).suffix.lower()
            target = root / str(file_id) / f"{key}{suffix}"
            target.parent.mkdir(parents=True, exist_ok=True)
            for stale in target.parent.glob(f"{key}.*"):
                if stale != target and stale.is_file():
                    stale.unlink()
            temporary = target.with_name(target.name + ".tmp")
            temporary.write_bytes(payload)
            os.replace(temporary, target)
    return manifest


def cached_asset_path(
    cache_root: str | Path, directory_id: int, generation: int, file_id: int, asset_name: str,
) -> Path | None:
    """Resolve a cache path for a supported asset without accepting user paths."""
    extensions = {"thumbnail": ".webp", "video_preview": ".mp4", "text_preview": ".txt"}
    suffix = extensions.get(asset_name)
    if suffix is None:
        return None
    asset_directory = (
        Path(cache_root) / str(int(directory_id)) / str(int(generation)) / str(int(file_id))
    )
    candidate = asset_directory / f"{asset_name}{suffix}"
    if candidate.is_file():
        return candidate
    alternatives = sorted(
        path for path in asset_directory.glob(f"{asset_name}.*")
        if path.is_file() and not path.name.endswith(".tmp")
    )
    return alternatives[0] if alternatives else None


async def get_directory_file_metadata(directory, file_id: int) -> dict[str, Any] | None:
    """Look up one file's metadata in its owning directory archive, using the local cache."""
    import tempfile
    from core.config import TRANSFER_PATH

    if directory is None or directory.id is None:
        return None
    metadata = directory.metadata if isinstance(directory.metadata, dict) else {}
    if metadata.get("status") != "ready" or int(metadata.get("schema_version") or 0) < 2:
        return None
    generation = max(0, int(metadata.get("generation") or 0))
    cache_root = TRANSFER_PATH / "directory-metadata"
    generation_root = cache_root / str(int(directory.id)) / str(generation)
    from backend.database.models import File
    current_files = await File.get_all(directory.username, directory_id=directory.id)
    if not any(int(item.id or 0) == int(file_id) and item.deleted_at is None for item in current_files):
        return None

    for archive in metadata.get("archives") or []:
        archive_id = str(archive.get("archive_id") or "")
        if not archive_id.replace("-", "").replace("_", "").isalnum():
            continue
        manifest_path = generation_root / f"{archive_id}.manifest.json"
        manifest = None
        if manifest_path.is_file():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if (
                    not isinstance(manifest, dict)
                    or int(manifest.get("schema_version") or 0) < 2
                    or not isinstance(manifest.get("files"), list)
                ):
                    manifest = None
            except Exception:
                manifest = None
        if manifest is None:
            with tempfile.TemporaryDirectory(prefix=f"sl-file-meta-{directory.id}-") as temporary:
                zip_path = await download_archive_shard(archive, temporary)
                manifest = await asyncio.to_thread(
                    cache_archive_assets, zip_path, cache_root, int(directory.id), generation
                )
        if int(manifest.get("directory_id", -1)) != int(directory.id):
            continue
        record = next(
            (item for item in manifest.get("files", []) if int(item.get("file_id", -1)) == int(file_id)),
            None,
        )
        if record is not None:
            return record
    return None
