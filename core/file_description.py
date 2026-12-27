"""Shared local-source file description extraction."""
from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import zipfile
from pathlib import Path
from typing import Any

VIDEO_SUFFIXES = {
    ".mkv", ".mp4", ".mov", ".webm", ".avi", ".m4v", ".ts", ".mpg", ".mpeg",
    ".m2ts", ".flv", ".wmv", ".3gp", ".3g2",
}
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tiff", ".tif", ".avif"}
AUDIO_SUFFIXES = {".mp3", ".m4a", ".aac", ".flac", ".wav", ".ogg", ".opus", ".wma"}
TEXT_SUFFIXES = {
    ".txt", ".md", ".rst", ".csv", ".log", ".json", ".xml", ".yaml", ".yml", ".py",
    ".js", ".jsx", ".ts", ".tsx", ".html", ".css", ".sql", ".sh", ".toml", ".ini",
    ".bat", ".cmd", ".inf", ".md5", ".cue",
}


def _metadata_kind(name: str, mime_type: str) -> str | None:
    """Classify formats that describe_file() can handle without reading file contents.

    A None result means this format has no description metadata today. Such files
    must be skipped before resolving their Discord links or downloading any bytes.
    """

    suffix = Path(str(name)).suffix.casefold()
    mime = str(mime_type or "").casefold()
    if mime.startswith("image/") or suffix in IMAGE_SUFFIXES:
        return "image"
    if mime.startswith("video/") or suffix in VIDEO_SUFFIXES:
        return "video"
    if mime.startswith("audio/") or suffix in AUDIO_SUFFIXES:
        return "media"
    if mime == "application/pdf" or suffix == ".pdf":
        return "pdf"
    if suffix == ".pptx":
        return "pptx"
    if mime.startswith("text/") or suffix in TEXT_SUFFIXES:
        return "text"
    return None

def _probe_media(path: Path) -> dict[str, Any] | None:
    executable = shutil.which("ffprobe")
    if not executable:
        return None
    try:
        result = subprocess.run(
            [executable, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
            check=True, capture_output=True, text=True, timeout=90,
        )
        payload = json.loads(result.stdout)
        streams = payload.get("streams") or []
        video = next((item for item in streams if item.get("codec_type") == "video"), None)
        fmt = payload.get("format") or {}
        description: dict[str, Any] = {}
        if video:
            if video.get("width") is not None:
                description["width"] = int(video["width"])
            if video.get("height") is not None:
                description["height"] = int(video["height"])
        duration = fmt.get("duration") or next(
            (item.get("duration") for item in streams if item.get("duration")), None
        )
        if duration is not None:
            try:
                seconds = float(duration)
                if seconds > 0:
                    description["duration_seconds"] = round(seconds, 3)
            except (TypeError, ValueError):
                pass
        return description or None
    except (OSError, subprocess.SubprocessError, ValueError, json.JSONDecodeError):
        return None

def describe_file(path: Path, name: str, mime_type: str) -> dict[str, Any] | None:
    suffix = Path(name).suffix.casefold()
    mime = (mime_type or "").casefold()

    if mime.startswith("image/") or suffix in IMAGE_SUFFIXES:
        try:
            from PIL import Image
            with Image.open(path) as image:
                return {"width": int(image.width), "height": int(image.height), "format": str(image.format or "").casefold() or None}
        except Exception:
            return None

    # Media descriptions intentionally contain only duration and, for video, dimensions.
    # Codec and channel details are omitted to keep the description compact.
    if mime.startswith(("video/", "audio/")) or suffix in {
        *VIDEO_SUFFIXES, *AUDIO_SUFFIXES,
    }:
        return _probe_media(path)

    if mime == "application/pdf" or suffix == ".pdf":
        try:
            import fitz
            with fitz.open(path) as document:
                return {"pages": int(document.page_count)} if document.page_count >= 0 else None
        except Exception:
            return None

    if suffix == ".pptx":
        try:
            with zipfile.ZipFile(path) as archive:
                slides = sum(
                    1 for member in archive.namelist()
                    if re.fullmatch(r"ppt/slides/slide[0-9]+\.xml", member)
                )
            return {"slides": slides} if slides else None
        except (OSError, zipfile.BadZipFile):
            return None

    if mime.startswith("text/") or suffix in {
        *TEXT_SUFFIXES,
    }:
        try:
            lines = 0
            characters = 0
            with path.open("rb") as source:
                for raw_line in source:
                    line = raw_line.decode("utf-8", "replace").rstrip("\r\n")
                    lines += 1
                    characters += len(line)
            if lines:
                return {"lines": lines, "average_chars_per_line": round(characters / lines)}
            return {"lines": 0}
        except OSError:
            return None

    return None


def _populate_file_description_sync(file, source_path: str | Path, *, overwrite: bool = False) -> dict[str, Any] | None:
    """Extract metadata from an already-local source file; never download it."""

    if not overwrite and getattr(file, "description", None) is not None:
        return file.description
    if _metadata_kind(str(file.name), str(file.type or "")) is None:
        if overwrite or getattr(file, "description", None) is None:
            file.description = None
        return None
    path = Path(source_path)
    if not path.is_file():
        raise FileNotFoundError(f"Description source is not a regular file: {path}")
    description = describe_file(path, str(file.name), str(file.type or ""))
    if description is not None or overwrite:
        file.description = description
    return description


async def populate_file_description(file, source_path: str | Path, *, overwrite: bool = False) -> dict[str, Any] | None:
    """Populate a File model's description off the event loop from its staged source."""
    return await asyncio.to_thread(
        _populate_file_description_sync, file, source_path, overwrite=overwrite
    )
