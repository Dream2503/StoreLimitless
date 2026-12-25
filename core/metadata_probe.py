"""Bounded, seekable loopback transport for FFprobe. Never stage a video on disk."""
from __future__ import annotations

import asyncio
import json
import math
import os
import re
import shutil
import uuid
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


def _safe_int(value, default=None):
    try:
        number = int(value)
        return number if number >= 0 else default
    except (TypeError, ValueError, OverflowError):
        return default


def _safe_float(value, default=None):
    try:
        number = float(value)
        return number if math.isfinite(number) and number >= 0 else default
    except (TypeError, ValueError, OverflowError):
        return default


def _ratio(value):
    if not value or value == "N/A":
        return None
    try:
        left, right = str(value).split("/", 1)
        denominator = float(right)
        result = float(left) / denominator if denominator else 0
        return result if math.isfinite(result) and result > 0 else None
    except (ValueError, ZeroDivisionError):
        return None


def _track_record(item, kind, ordinal):
    disposition = item.get("disposition") or {}
    tags = item.get("tags") or {}
    record = {
        "index": _safe_int(item.get("index"), ordinal),
        "type": kind,
        "codec": item.get("codec_name"),
        "codec_long_name": item.get("codec_long_name"),
        "profile": item.get("profile"),
        "language": tags.get("language") or tags.get("LANGUAGE") or "und",
        "title": tags.get("title") or tags.get("TITLE") or "",
        "default": bool(disposition.get("default")),
        "forced": bool(disposition.get("forced")),
    }
    if kind == "video":
        record.update({
            "width": _safe_int(item.get("width")),
            "height": _safe_int(item.get("height")),
            "coded_width": _safe_int(item.get("coded_width")),
            "coded_height": _safe_int(item.get("coded_height")),
            "pixel_format": item.get("pix_fmt"),
            "frame_rate": _ratio(item.get("avg_frame_rate")) or _ratio(item.get("r_frame_rate")),
            "bit_rate": _safe_int(item.get("bit_rate")),
            "pixel_aspect_ratio": _ratio(item.get("sample_aspect_ratio")),
            "rotation": _safe_int((item.get("tags") or {}).get("rotate"), 0),
            "color_space": item.get("color_space"),
            "color_transfer": item.get("color_transfer"),
            "color_primaries": item.get("color_primaries"),
            "color_range": item.get("color_range"),
            "bits_per_raw_sample": _safe_int(item.get("bits_per_raw_sample")),
            "attached_picture": bool(disposition.get("attached_pic")),
        })
    elif kind == "audio":
        record.update({
            "channels": _safe_int(item.get("channels")),
            "channel_layout": item.get("channel_layout"),
            "sample_rate": _safe_int(item.get("sample_rate")),
            "bit_rate": _safe_int(item.get("bit_rate")),
        })
    elif kind == "subtitle":
        record["bitmap"] = str(item.get("codec_name") or "").lower() in {
            "hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle"
        }
    return {key: value for key, value in record.items() if value is not None}


def build_video_metadata(data):
    """Build a startup inventory from FFprobe's format, streams, and chapter output."""
    streams = data.get("streams") or []
    primary_video = next((
        item for item in streams
        if item.get("codec_type") == "video"
        and not (item.get("disposition") or {}).get("attached_pic")
    ), None)
    format_data = data.get("format") or {}
    duration = parse_duration(data)
    metadata = {
        "schema_version": 2,
        "metadata_status": "complete",
        "duration_seconds": round(duration, 3) if duration is not None else None,
        "container": format_data.get("format_name"),
        "format_long_name": format_data.get("format_long_name"),
        "format_bit_rate": _safe_int(format_data.get("bit_rate")),
        "start_time": _safe_float(format_data.get("start_time")),
        "size_bytes": _safe_int(format_data.get("size")),
        "video": _track_record(primary_video, "video", 0) if primary_video else None,
        "audio_tracks": [],
        "subtitle_tracks": [],
        "attachments": [],
        "other_streams": [],
        "chapters": [],
        "metadata_warnings": [],
    }
    if primary_video:
        metadata.update({
            "width": _safe_int(primary_video.get("width")),
            "height": _safe_int(primary_video.get("height")),
            "video_codec": primary_video.get("codec_name"),
            "video_profile": primary_video.get("profile"),
            "pixel_format": primary_video.get("pix_fmt"),
            "frame_rate": _ratio(primary_video.get("avg_frame_rate")) or _ratio(primary_video.get("r_frame_rate")),
        })
    for ordinal, item in enumerate(streams):
        kind = item.get("codec_type") or "unknown"
        if kind == "video":
            continue
        record = _track_record(item, kind, ordinal)
        if kind == "audio":
            metadata["audio_tracks"].append(record)
        elif kind == "subtitle":
            metadata["subtitle_tracks"].append(record)
        elif kind == "attachment":
            metadata["attachments"].append(record)
        else:
            metadata["other_streams"].append(record)
    for chapter in data.get("chapters") or []:
        metadata["chapters"].append({
            "id": _safe_int(chapter.get("id")),
            "start_time": _safe_float(chapter.get("start_time")),
            "end_time": _safe_float(chapter.get("end_time")),
            "title": (chapter.get("tags") or {}).get("title") or "",
        })
    if primary_video is None:
        metadata["metadata_warnings"].append("No primary video stream was identified.")
    if duration is None:
        metadata["metadata_warnings"].append("Container duration was not available during inspection.")
    return {key: value for key, value in metadata.items() if value is not None}


async def _probe_remote_video_inventory(reader, name, mime, timeout=90):
    """FFprobe sees a normal seekable HTTP file backed by the SAME byte budget.

    Only a random loopback URL is exposed. A forced demuxer and restricted
    protocol list prevent interpreting arbitrary files as external playlists.
    The request body is streamed in small bounded reads, never materialized.
    """
    from aiohttp import web
    executable = ffprobe_executable()
    if executable is None:
        return None, "ffprobe not installed"
    def read_header():
        reader.seek(0)
        return reader.read(4096)
    header = await asyncio.to_thread(read_header)
    detected = container_format(header)
    demuxer = detected or media_format(name, mime)
    if demuxer is None:
        return None, "no safe FFprobe demuxer for format"
    length = reader.file.size
    if length <= 0:
        return None, "empty media file"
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
        process = await asyncio.create_subprocess_exec(
            executable, "-v", "error", "-protocol_whitelist", "http,tcp",
            "-f", demuxer, "-probesize", "2097152", "-analyzeduration", "3000000",
            "-show_format", "-show_streams", "-show_chapters", "-of", "json",
            f"http://127.0.0.1:{port}/{token}",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env,
        )
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
        if process.returncode != 0:
            return None, "FFprobe: " + safe_probe_error(stderr) + (f" ({failed})" if failed else "")
        data = json.loads(stdout)
        metadata = build_video_metadata(data)
        if not metadata.get("video"):
            metadata["metadata_status"] = "partial"
        return metadata, reason
    except asyncio.TimeoutError:
        return None, "FFprobe timed out"
    except Exception as exc:
        return None, "FFprobe: " + type(exc).__name__
    finally:
        if process is not None and process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.communicate()
        await runner.cleanup()



async def probe_remote_video_inventory(reader, name, mime, timeout=90):
    """Return the full versioned startup inventory for a video."""
    return await _probe_remote_video_inventory(reader, name, mime, timeout)


async def probe_remote_metadata(reader, name, mime, timeout=90):
    """Backward-compatible dimensions/duration probe."""
    metadata, reason = await _probe_remote_video_inventory(reader, name, mime, timeout)
    video = metadata.get("video") if isinstance(metadata, dict) else None
    return (
        (metadata or {}).get("duration_seconds"),
        (video or {}).get("width") or (metadata or {}).get("width"),
        (video or {}).get("height") or (metadata or {}).get("height"),
        reason,
    )

async def probe_remote_duration

async def probe_remote_video_inventory(reader, name, mime, timeout=90):
    """Return the full versioned startup inventory for a video."""
    return await _probe_remote_video_inventory(reader, name, mime, timeout)


async def probe_remote_metadata(reader, name, mime, timeout=90):
    """Backward-compatible dimensions/duration probe."""
    metadata, reason = await _probe_remote_video_inventory(reader, name, mime, timeout)
    video = metadata.get("video") if isinstance(metadata, dict) else None
    return (
        (metadata or {}).get("duration_seconds"),
        (video or {}).get("width") or (metadata or {}).get("width"),
        (video or {}).get("height") or (metadata or {}).get("height"),
        reason,
    )
(reader, name, mime, timeout=90):
    """Backward-compatible duration-only wrapper for existing callers."""
    duration, _width, _height, reason = await probe_remote_metadata(reader, name, mime, timeout)
    return duration, reason
