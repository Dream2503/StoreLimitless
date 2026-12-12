"""Bounded, seekable loopback transport for FFprobe. Never stage a video on disk."""
from __future__ import annotations

import asyncio
import json
import math
import os
import re
import shutil
import uuid

from core.runtime.media_process import media_operation, run_ffprobe_json, terminate_process
from pathlib import Path


def ffprobe_executable():
    found = shutil.which("ffprobe")
    if found:
        return found
    if os.name == "nt":
        path = Path.home() / "AppData/Local/StoreLimitless/ffmpeg/ffprobe.exe"
        if path.is_file():
            return str(path)
    return None


def media_format(name, mime):
    ext = Path(name).suffix.lower()
    if ext in {".mp4", ".m4a", ".m4v", ".mov", ".3gp", ".3g2"} or mime in {"video/mp4", "audio/mp4", "video/quicktime"}:
        return "mov"
    if ext in {".mkv", ".webm", ".mka"} or mime in {"video/x-matroska", "audio/x-matroska", "video/webm", "audio/webm"}:
        return "matroska"
    if ext == ".avi":
        return "avi"
    if ext in {".ts", ".m2ts"}:
        return "mpegts"
    if ext in {".mpg", ".mpeg"}:
        return "mpeg"
    if ext in {".mp3", ".aac", ".flac", ".wav", ".ogg", ".flv"}:
        return ext[1:]
    if ext == ".opus":
        return "ogg"
    if ext in {".wmv", ".wma"}:
        return "asf"
    return None


def container_format(header):
    """Identify common containers from bytes rather than a possibly wrong suffix."""
    if header.startswith(b"\x1a\x45\xdf\xa3"):
        return "matroska"
    if len(header) >= 8 and header[4:8] in {b"ftyp", b"moov", b"mdat", b"free", b"wide", b"skip", b"styp"}:
        return "mov"
    if header.startswith(b"RIFF") and len(header) >= 12:
        return {b"AVI ": "avi", b"WAVE": "wav"}.get(header[8:12])
    if header.startswith(b"OggS"):
        return "ogg"
    if header.startswith(b"fLaC"):
        return "flac"
    if header.startswith(b"FLV"):
        return "flv"
    if header.startswith(b"\x30\x26\xb2\x75\x8e\x66\xcf\x11"):
        return "asf"
    if len(header) >= 377 and header[0] == header[188] == header[376] == 0x47:
        return "mpegts"
    if header.startswith(b"\x00\x00\x01\xba"):
        return "mpeg"
    return None


def safe_probe_error(stderr):
    """Return a recognized error, not raw FFmpeg output (may contain URLs)."""
    message = stderr.decode("utf-8", "replace").lower()
    for needle, label in (
        ("moov atom not found", "MP4 movie metadata (moov) not found"),
        ("ebml header parsing failed", "invalid Matroska EBML header"),
        ("invalid as first byte", "invalid EBML element"),
        ("invalid data found", "invalid container data"),
        ("error reading header", "container header read failed"),
        ("partial file", "partial or truncated media"),
        ("end of file", "unexpected end of media"),
        ("input/output error", "media read failed"),
        ("protocol not on whitelist", "unsupported nested protocol"),
        ("could not find codec parameters", "missing codec parameters"),
    ):
        if needle in message:
            return label
    return "unclassified decoder error"


def parse_duration(data):
    def positive(value):
        try:
            number = float(value)
            return number if math.isfinite(number) and number > 0 else None
        except (ValueError, TypeError):
            return None
    duration = positive(data.get("format", {}).get("duration"))
    if duration is not None:
        return duration
    values = []
    for item in data.get("streams", []):
        if item.get("codec_type") not in {"video", "audio"}:
            continue
        duration = positive(item.get("duration"))
        if duration is None:
            for key, value in item.get("tags", {}).items():
                if key.upper() != "DURATION":
                    continue
                match = re.fullmatch(r"(\d+):([0-5]\d):([0-5]\d(?:\.\d+)?)", str(value))
                if match:
                    duration = positive(int(match[1])*3600 + int(match[2])*60 + float(match[3]))
                    if duration is not None:
                        break
        if duration is not None:
            values.append(duration)
    return max(values) if values else None


def parse_video_dimensions(data):
    """Return the first valid video stream's encoded pixel dimensions."""
    for item in data.get("streams", []):
        if item.get("codec_type") != "video" or item.get("disposition", {}).get("attached_pic"):
            continue
        try:
            width, height = int(item.get("width", 0)), int(item.get("height", 0))
        except (TypeError, ValueError):
            continue
        if width > 0 and height > 0:
            return width, height
    return None, None


async def _probe_remote_metadata_impl(reader, name, mime, timeout=90):
    """FFprobe sees a normal seekable HTTP file backed by the SAME byte budget.

    Only a random loopback URL is exposed. A forced demuxer and restricted
    protocol list prevent interpreting arbitrary files as external playlists.
    The request body is streamed in small bounded reads, never materialized.
    """
    from aiohttp import web
    executable = ffprobe_executable()
    if executable is None:
        return None, None, None, "ffprobe not installed"
    def read_header():
        reader.seek(0)
        return reader.read(4096)
    header = await asyncio.to_thread(read_header)
    detected = container_format(header)
    demuxer = detected or media_format(name, mime)
    if demuxer is None:
        return None, None, None, "no safe FFprobe demuxer for format"
    length = reader.file.size
    if length <= 0:
        return None, None, None, "empty media file"
    token = uuid.uuid4().hex
    lock = asyncio.Lock()
    failed = None

    async def serve(request):
        nonlocal failed
        start, end = 0, length - 1
        range_header = request.headers.get("Range")
        if range_header:
            match = re.fullmatch(r"bytes=(\d+)-(\d*)", range_header)
            if not match:
                return web.Response(status=416, headers={"Content-Range": f"bytes */{length}"})
            start = int(match[1])
            end = min(end, int(match[2])) if match[2] else end
            if start > end or start >= length:
                return web.Response(status=416, headers={"Content-Range": f"bytes */{length}"})
        headers = {"Accept-Ranges":"bytes", "Content-Length":str(end-start+1),
                   "Content-Type":"application/octet-stream", "Cache-Control":"no-store"}
        if range_header:
            headers["Content-Range"] = f"bytes {start}-{end}/{length}"
        response = web.StreamResponse(status=206 if range_header else 200, headers=headers)
        await response.prepare(request)
        if request.method == "HEAD":
            await response.write_eof()
            return response
        position = start
        try:
            while position <= end:
                async with lock:
                    def read():
                        reader.seek(position)
                        return reader.read(min(128*1024, end-position+1))
                    # A seek can disconnect the old HTTP request while its
                    # blocking reader is still running. Do not release the
                    # cursor lock until that read has actually stopped.
                    task = asyncio.create_task(asyncio.to_thread(read))
                    try:
                        chunk = await asyncio.shield(task)
                    except asyncio.CancelledError:
                        await asyncio.gather(task, return_exceptions=True)
                        raise
                if not chunk:
                    raise OSError("Unexpected end of storage range")
                await response.write(chunk)
                position += len(chunk)
            await response.write_eof()
        except (ConnectionResetError, BrokenPipeError):
            # FFprobe closes a response when it seeks or has enough metadata.
            pass
        except Exception as exc:
            failed = type(exc).__name__
            response.force_close()
            if request.transport is not None:
                request.transport.close()
        return response

    app = web.Application()
    app.router.add_get("/" + token, serve)
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=2, handler_cancellation=True)
    process = None
    try:
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        env = {k:v for k,v in os.environ.items() if k.lower() not in {"http_proxy","https_proxy","all_proxy"}}
        env["NO_PROXY"] = "127.0.0.1"
        async with media_operation(
            category="ffprobe_remote_metadata",
            reservation_bytes=64 * 1024 * 1024,
            priority=35,
            timeout=timeout,
        ):
            result = await run_ffprobe_json(
                executable, "-v", "error", "-protocol_whitelist", "http,tcp",
                "-f", demuxer, "-probesize", "2097152", "-analyzeduration", "3000000",
                "-show_entries", "format=duration:stream=duration,codec_type,width,height:stream_tags=DURATION", "-of", "json",
                f"http://127.0.0.1:{port}/{token}",
                timeout=timeout,
                env=env,
            )
        if result.returncode != 0:
            return None, None, None, "FFprobe: " + safe_probe_error(result.stderr) + (f" ({failed})" if failed else "")
        if result.stdout_truncated:
            return None, None, None, "FFprobe metadata exceeded its output limit"
        data = json.loads(result.stdout)
        duration = parse_duration(data)
        width, height = parse_video_dimensions(data)
        reason = "FFprobe" if width and height else ("FFprobe found no video dimensions")
        return duration, width, height, reason
    except asyncio.TimeoutError:
        return None, None, None, "FFprobe timed out"
    except Exception as exc:
        return None, None, None, "FFprobe: " + type(exc).__name__
    finally:
        if process is not None and process.returncode is None:
            await terminate_process(process)
        await runner.cleanup()


async def probe_remote_metadata(reader, name, mime, timeout=90):
    """Run FFprobe through the globally admitted media-process supervisor."""
    return await _probe_remote_metadata_impl(reader, name, mime, timeout)

async def probe_remote_duration(reader, name, mime, timeout=90):
    """Backward-compatible duration-only wrapper for existing callers."""
    duration, _width, _height, reason = await probe_remote_metadata(reader, name, mime, timeout)
    return duration, reason
