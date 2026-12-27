"""Download URL, media, and torrent links into StoreLimitless storage."""

from __future__ import annotations

from asyncio import CancelledError, Task, create_task, gather, sleep, to_thread
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from html import unescape
import inspect
import math
import os
import re
from pathlib import Path, PurePosixPath
from shutil import rmtree
from re import fullmatch
from time import monotonic
from traceback import format_exc
from typing import cast
from urllib.parse import urlparse, parse_qs
from uuid import uuid4

import gdown
try:
    import libtorrent
except ImportError:
    # Android uses the embedded local API without the desktop Python extension.
    # Torrent routes fail explicitly until an Android-native engine is installed.
    libtorrent = None  # type: ignore[assignment]
from requests import Response
from core.ingestion.public_http import get
from requests.exceptions import RequestException
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

from backend.database.models import Directory, File
from core.config import TRANSFER_PATH
from core.ingestion.youtube_auth import youtube_auth_options, YoutubeAuthenticationError, is_youtube_auth_challenge
from core.discord_storage import Discord
from core.utils import JsonObject, get_file_mime_type, sanitize_sensitive_urls, write_log
from core.transfers.progress import Progress, TransferRateTracker, chunk_payload_slot, sample_transfer_rate
from core.torrent.performance import create_torrent_session
from core.torrent.metadata import MetadataDiscovery
from core.ingestion.queue import (
    staging_root, guarded_write, GuardedWriter, guard_media_progress, guard_disk_space,
    run_staging_thread,
)
from core.ingestion.groups import (
    new_group_id, member_ticket_id, ensure_group_parent, register_group_file_task,
    sync_group_file_task, start_group_member, group_file_slot,
    drain_group_members, probe_size,
)


# Process-local metadata discovery cache shared by preview and torrent imports.
_metadata_discovery: MetadataDiscovery | None = None


@dataclass
class ProcessedDownloadProgress:
    """Track the currently active YouTube download stage."""

    video: Progress
    audio: Progress
    merge: Progress
    current: Progress
    rate_trackers: dict[str, TransferRateTracker] = field(default_factory=dict)
    expected_streams: dict[str, int] = field(default_factory=dict)
    finished_streams: set[str] = field(default_factory=set)


def safe_filename(name: str) -> str:
    """Reduce a remote filename to a plain filename component."""

    name = name.replace("\\", "/").rsplit("/", 1)[-1].strip()
    return name if name not in {"", ".", ".."} else "download"


def download_google_drive_file(link: str, output: Path) -> None:
    """Stream a Google Drive file directly into ``output`` for concurrent upload."""

    # Passing a path to gdown makes it write to a temporary .part file and rename
    # it only after the download completes. The upload worker watches ``output``
    # for growing chunks, so that behavior silently turns streaming into a
    # download-then-upload operation. A file-like destination disables gdown's
    # staging rename. Unbuffered writes make each received chunk visible to the
    # concurrent reader immediately.
    parsed = urlparse(link)
    file_id = parsed.path.split("/file/d/", 1)[1].split("/", 1)[0] if "/file/d/" in parsed.path else parse_qs(parsed.query).get("id", [""])[0]
    if not re.fullmatch(r"[A-Za-z0-9_-]+", file_id):
        raise ValueError("Invalid Google Drive file ID")
    try:
        with output.open("wb", buffering=0) as destination:
            downloaded = gdown.download(
                id=file_id,
                output=GuardedWriter(destination),
                quiet=True,
                use_cookies=False,
            )
            destination.flush()
            if downloaded is None:
                raise OSError("Google Drive download failed")
    except Exception:
        output.unlink(missing_ok=True)
        raise

    if not output.is_file():
        raise OSError("Google Drive download failed")



# Compatibility imports for existing HTTP ingestion callers.
from core.ingestion.http_stream import (
    MAX_STREAM_RETRIES, STREAM_RETRY_MAX_DELAY, IncompleteDownloadResponseError,
    DownloadResumeNotSupportedError, _content_range, stream_response,
)


def update_progress_name(file: File, name: str, progress_state: ProcessedDownloadProgress) -> None:
    """Keep the database file and all download progress stages consistently named."""

    if not name:
        return

    file.name = name
    progress_state.video.name = name
    progress_state.audio.name = name
    progress_state.merge.name = name
    progress_state.current.name = name


def get_download_name(data: Mapping[str, object]) -> str | None:
    """Derive a stable output filename from yt-dlp's hook data."""

    info: JsonObject = data.get("info_dict") or {}
    raw_filename: str = str(data.get("tmpfilename") or data.get("filename") or "")

    if not raw_filename:
        return None

    filename: str = Path(raw_filename).name

    if filename.endswith(".part"):
        filename = filename[:-len(".part")]

    temp_path: Path = Path(filename)
    extension: str = temp_path.suffix
    title: str | None = info.get("title")
    vcodec: str | None = info.get("vcodec")
    acodec: str | None = info.get("acodec")
    separate_stream: bool = (vcodec not in (None, "none") and acodec == "none") or (acodec not in (None, "none") and vcodec == "none")

    if separate_stream:
        extension = ".mkv"

    if title:
        return f"{title}{extension}" if extension else title

    stem: str = temp_path.stem
    format_id: str = str(info.get("format_id") or "")

    if format_id:
        for marker in (f".f{format_id}", f".{format_id}"):
            if stem.endswith(marker):
                stem = stem[:-len(marker)]
                break

    else:
        possible_id: list[str] = stem.rsplit(".f", 1)

        if len(possible_id) == 2 and possible_id[1].isdigit():
            stem = possible_id[0]

    return f"{stem}{extension}" if extension else stem


def youtube_progress_hook(data: Mapping[str, object], *, file: File, progress_state: ProcessedDownloadProgress) -> None:
    """Update video/audio progress from yt-dlp's download hook."""

    guard_media_progress()
    info: JsonObject = data.get("info_dict") or {}
    resolved_name: str | None = get_download_name(data)

    if resolved_name is not None and resolved_name != file.name:
        update_progress_name(file, cast("str", resolved_name), progress_state)

    filename: str = str(data.get("filename") or "")

    if filename.endswith((".vtt", ".srt", ".ass", ".ttml", ".srv1", ".srv2", ".srv3")):
        return

    vcodec: str | None = info.get("vcodec")
    acodec: str | None = info.get("acodec")

    if vcodec not in (None, "none") and acodec == "none":
        progress_state.current = progress_state.video
        progress_state.video.message = "Downloading Video"

    elif acodec not in (None, "none") and vcodec == "none":
        progress_state.current = progress_state.audio
        progress_state.audio.message = "Downloading Audio"

    progress: Progress = progress_state.current
    phase_name = "video" if progress is progress_state.video else "audio"
    # yt-dlp may expose both stream sizes on the first hook. Keep estimates
    # separate from actual received bytes, and never count merging as network I/O.
    for fmt in info.get("requested_formats") or []:
        if not isinstance(fmt, dict):
            continue
        stream = "audio" if fmt.get("vcodec") == "none" else "video"
        estimate = fmt.get("filesize") or fmt.get("filesize_approx") or 0
        if stream not in progress_state.finished_streams and estimate:
            progress_state.expected_streams.setdefault(stream, max(0, int(estimate)))
    if vcodec not in (None, "none") and acodec == "none":
        progress_state.expected_streams.setdefault("audio", 0)
    progress_state.expected_streams.setdefault(phase_name, 0)
    rate_tracker = progress_state.rate_trackers.setdefault(phase_name, TransferRateTracker())

    if data.get("status") == "downloading":
        progress.transfer = max(0, int(data.get("downloaded_bytes", 0) or 0))
        reported_total = int(data.get("total_bytes") or data.get("total_bytes_estimate") or progress_state.expected_streams.get(phase_name) or 0)
        progress.total = max(progress.transfer, reported_total) if reported_total > 0 else 0
        progress_state.expected_streams[phase_name] = progress.total
        progress.download_total = progress.total
        progress.download_transfer = progress.transfer
        progress.download_active = True
        progress.download_speed, _ = rate_tracker.sample(
            progress.download_transfer,
            0,
            active=True,
            now=monotonic(),
        )
        # Native yt-dlp speed is useful before the rolling estimator has enough samples.
        native_speed = data.get("speed")
        if progress.download_speed <= 0 and isinstance(native_speed, (int, float)) and math.isfinite(native_speed) and native_speed > 0:
            progress.download_speed = float(native_speed)
        remaining = max(0, progress.download_total - progress.download_transfer)
        progress.download_eta = (
            remaining / progress.download_speed
            if remaining > 0 and progress.download_speed > 0
            else None
        )

    elif data.get("status") == "finished":
        finished_bytes = max(
            progress.transfer,
            int(data.get("downloaded_bytes", 0) or 0),
        )
        if finished_bytes > 0:
            progress.total = finished_bytes
        progress.transfer = progress.total
        progress.download_total = progress.total
        progress.download_transfer = progress.total
        progress.download_active = False
        progress_state.expected_streams[phase_name] = progress.total
        progress_state.finished_streams.add(phase_name)
        rate_tracker.sample(progress.download_transfer, progress.download_total, active=False, now=monotonic())
        progress.download_speed = 0.0
        progress.download_eta = None


def youtube_postprocessor_hook(data: Mapping[str, object], *, progress_state: ProcessedDownloadProgress) -> None:
    """Update progress while yt-dlp merges audio and video streams."""

    if data.get("status") == "started":
        guard_media_progress(merging=True)
        progress_state.current = progress_state.merge
        progress_state.merge.message = "Merging Audio and Video"

    elif data.get("status") == "finished":
        progress_state.merge.transfer = progress_state.merge.total


def _download_and_mux_android_youtube_streams(
        link: str,
        temp_dir: Path,
        options: JsonObject,
        file: File,
        progress_state: ProcessedDownloadProgress,
) -> None:
    """Download separate AVC/AAC streams and mux them with Android's native media APIs."""

    pair_options: JsonObject = dict(options)
    pair_options.update({
        # A comma selects two independent downloads. Unlike '+', it does not
        # ask yt-dlp to invoke FFmpeg's merger.
        "format": (
            "bestvideo[ext=mp4][vcodec^=avc1],"
            "bestaudio[ext=m4a][acodec^=mp4a]"
        ),
        "outtmpl": str(temp_dir / "%(title)s.%(format_id)s.%(ext)s"),
        "fixup": "never",
    })

    try:
        with YoutubeDL(pair_options) as ydl:
            ydl.download([link])
    except DownloadError as error:
        if "requested format is not available" in str(error).lower():
            raise RuntimeError(
                "This YouTube video does not expose separate AVC/MP4 video and "
                "AAC/M4A audio streams which Android can combine. Try another "
                "video or import this source using the desktop version."
            ) from error
        raise

    downloaded_files: list[Path] = [
        path for path in temp_dir.iterdir()
        if path.is_file() and not path.name.endswith((".part", ".ytdl"))
    ]
    video_files: list[Path] = [
        path for path in downloaded_files if path.suffix.lower() == ".mp4"
    ]
    audio_files: list[Path] = [
        path for path in downloaded_files if path.suffix.lower() == ".m4a"
    ]

    if len(video_files) != 1 or len(audio_files) != 1:
        raise RuntimeError(
            "Android downloaded the separate YouTube streams, but could not "
            "identify exactly one AVC video file and one AAC audio file."
        )

    video_path: Path = video_files[0]
    audio_path: Path = audio_files[0]
    output_name: str = safe_filename(Path(file.name).stem or "youtube-video")
    output_path: Path = temp_dir / f"{output_name}.mp4"
    merge_size: int = video_path.stat().st_size + audio_path.stat().st_size
    guard_media_progress(merging=True)

    progress_state.current = progress_state.merge
    progress_state.merge.message = "Merging Audio and Video"
    progress_state.merge.total = merge_size
    progress_state.merge.transfer = 0
    progress_state.merge.download_active = False
    progress_state.merge.download_speed = 0.0
    progress_state.merge.download_eta = None

    try:
        # Chaquopy exposes the Android class through java.jclass. The Kotlin
        # helper copies encoded samples with MediaExtractor/MediaMuxer: no
        # FFmpeg binary, codec re-encoding, or extra pip dependency is needed.
        from java import jclass

        native_muxer = jclass("com.storelimitless.mobile.YouTubeMediaMuxer")
        native_muxer.muxAvcAac(
            str(video_path),
            str(audio_path),
            str(output_path),
        )
    except Exception as error:
        raise RuntimeError(
            "Android could not combine the separate YouTube AVC/AAC streams: "
            f"{error}"
        ) from error

    if not output_path.is_file() or output_path.stat().st_size <= 0:
        raise RuntimeError("Android YouTube merging completed without producing a valid MP4 file.")

    video_path.unlink(missing_ok=True)
    audio_path.unlink(missing_ok=True)
    progress_state.merge.transfer = progress_state.merge.total


def canonical_youtube_video(link: str) -> str:
    parsed = urlparse(link)
    host = (parsed.hostname or "").lower()
    if host == "youtu.be":
        video_id = parsed.path.strip("/")
    elif host == "youtube.com" or host.endswith(".youtube.com"):
        parts = parsed.path.strip("/").split("/")
        video_id = parse_qs(parsed.query).get("v", [""])[0] if parsed.path == "/watch" else (
            parts[1] if len(parts) == 2 and parts[0] in {"shorts", "embed", "live", "v"} else ""
        )
    else:
        video_id = ""
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        raise ValueError("Expected a valid YouTube video URL")
    return "https://www.youtube.com/watch?v=" + video_id


def download_youtube_file(link: str, temp_dir: Path, ffmpeg_path: Path | None, file: File, progress_state: ProcessedDownloadProgress) -> None:
    """Run yt-dlp synchronously; the caller runs this helper in a worker thread.

    Desktop uses separate video/audio streams and FFmpeg. Android first prefers a
    progressive single-file format, then natively muxes separate AVC/AAC streams.
    """

    link = canonical_youtube_video(link)
    options: JsonObject = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "outtmpl": str(temp_dir / "%(title)s.%(ext)s"),
        "socket_timeout": 60,
        "retries": 10,
        "progress_hooks": [partial(youtube_progress_hook, file=file, progress_state=progress_state)],
    }

    if ffmpeg_path is None:
        # Prefer a progressive MP4 (AVC + AAC), then any other single-file
        # audio/video format. Only if none exists do we download an AVC/AAC pair
        # and pass it to Android's native MediaExtractor/MediaMuxer implementation.
        options.update({
            "format": (
                "best[ext=mp4][vcodec^=avc1][acodec^=mp4a]/"
                "best[ext=mp4][vcodec!=none][acodec!=none]/"
                "best[vcodec!=none][acodec!=none]"
            ),
            "fixup": "never",
        })
    else:
        options.update({
            "format": "bestvideo[vcodec^=avc1]+bestaudio[acodec^=mp4a]/best",
            "merge_output_format": "mkv",
            "ffmpeg_location": str(ffmpeg_path.parent),
            "postprocessor_hooks": [
                partial(youtube_postprocessor_hook, progress_state=progress_state)
            ],
        })

    options.update(youtube_auth_options(file.username, link))
    try:
        try:
            with YoutubeDL(options) as ydl:
                ydl.download([link])
        except DownloadError as error:
            if (ffmpeg_path is None and not is_youtube_auth_challenge(error)
                    and "requested format is not available" in str(error).lower()):
                # Obtain a fresh in-memory cookie jar for a separate downloader.
                options.update(youtube_auth_options(file.username, link))
                _download_and_mux_android_youtube_streams(
                    link,
                    temp_dir,
                    options,
                    file,
                    progress_state,
                )
                return
            raise
    except DownloadError as error:
        if is_youtube_auth_challenge(error):
            raise YoutubeAuthenticationError.for_challenge(file.username) from None
        raise


def safe_torrent_component(component: str) -> str:
    """Convert an untrusted torrent path component into a portable name."""

    cleaned: str = "".join(
        "_" if character in '<>:"|?*\\/' or ord(character) < 32 else character
        for character in str(component)
    ).strip().rstrip(" .")

    if cleaned in {"", ".", ".."}:
        raise ValueError(f"Torrent contains an invalid path component: {component!r}")

    return cleaned


def torrent_relative_parts(raw_path: str) -> tuple[str, ...]:
    """Validate a torrent-relative path before using it on disk or in the virtual tree."""

    path: PurePosixPath = PurePosixPath(raw_path)
    parts: tuple[str, ...] = tuple(part for part in path.parts if part not in {"", "."})

    if path.is_absolute() or not parts or any(part == ".." or "\\" in part or "\x00" in part for part in parts):
        raise ValueError(f"Torrent contains an unsafe file path: {raw_path!r}")

    return parts


async def ensure_torrent_directory(
        username: str,
        base_directory: Directory,
        relative_directory_parts: tuple[str, ...],
) -> Directory:
    """Create or restore each missing directory beneath the selected destination."""

    current: Directory = base_directory

    for component in relative_directory_parts:
        next_path: Path = current.path / safe_torrent_component(component)
        child: Directory | None = await Directory.get(username, path=next_path)

        if child is None:
            child = await Directory.get(username, path=next_path, trash=True)

            if child is not None:
                await child.restore()

            else:
                child = Directory(path=next_path, username=username)
                await child.save()

        current = cast("Directory", child)

    return current


def raise_torrent_error(status: object) -> None:
    """Raise only for a non-zero libtorrent error code.

    Some libtorrent bindings expose ``errc`` as an error_code object whose
    truthiness does not reliably indicate failure. In particular, a successful
    code can stringify to ``Success`` while still evaluating as truthy.
    """

    error_code: object | None = getattr(status, "errc", None)

    if error_code is None:
        return

    code_value: object | None = getattr(error_code, "value", None)

    if callable(code_value):
        try:
            code_value = code_value()

        except Exception:
            code_value = None

    if code_value is not None:
        try:
            if int(code_value) == 0:
                return

        except (TypeError, ValueError):
            pass

    try:
        detail: str = str(error_code.message()).strip()

    except Exception:
        detail = str(error_code).strip()

    if not detail or detail.casefold() == "success":
        return

    raise OSError(f"Torrent engine error: {detail}")


def torrent_metadata_discovery() -> MetadataDiscovery:
    global _metadata_discovery
    if libtorrent is None:
        raise RuntimeError("Torrent preview is unavailable in this Android build; use a server with the torrent engine enabled.")
    if _metadata_discovery is None:
        _metadata_discovery = MetadataDiscovery(libtorrent, TRANSFER_PATH / "torrent-preview", raise_torrent_error)
    return _metadata_discovery


def warm_torrent_metadata_discovery() -> None:
    if libtorrent is not None:
        torrent_metadata_discovery().warm()


def close_torrent_metadata_discovery() -> None:
    global _metadata_discovery
    _metadata_discovery = None


async def preview_torrent_files(link: str, timeout_seconds: int = 120) -> JsonObject:
    """Read verified magnet metadata without requesting the torrent payload."""
    info, _ = await torrent_metadata_discovery().resolve(link, timeout_seconds)
    torrent_files = info.files()
    torrent_name = safe_torrent_component(str(info.name()))
    padding_check = getattr(torrent_files, "pad_file_at", None)
    entries: list[JsonObject] = []
    piece_length = max(1, int(info.piece_length()))
    for index in range(int(torrent_files.num_files())):
        if callable(padding_check) and padding_check(index):
            continue
        parts = torrent_relative_parts(str(torrent_files.file_path(index)))
        display_parts = parts[1:] if len(parts) > 1 and parts[0] == str(info.name()) else parts
        entries.append({"index": index, "path": "/".join(parts), "relative_path": "/".join(display_parts), "size": int(torrent_files.file_size(index))})
    return {
        "name": torrent_name,
        "files": entries,
    }


def is_google_drive_folder_url(link: str) -> bool:
    """Return whether a URL identifies a Google Drive folder rather than a single file."""

    parsed = urlparse(str(link or "").strip())
    return (
        parsed.scheme.lower() in {"http", "https"}
        and (parsed.hostname or "").lower().removeprefix("www.") == "drive.google.com"
        and re.search(r"/drive/folders/[-\w]+(?:/view)?/?$", parsed.path or "") is not None
    )


def _public_google_drive_folder_title(link: str) -> str:
    """Resolve a public folder title when its public listing contains no files."""

    parsed = urlparse(link)
    folder_match = re.search(r"/drive/folders/([-\w]+)", parsed.path or "")
    if folder_match is None:
        raise ValueError("Could not determine the Google Drive folder ID from the URL")
    folder_id = folder_match.group(1)
    response: Response = get(
        f"https://drive.google.com/embeddedfolderview?id={folder_id}",
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=(15, 30),
    )

    try:
        response.raise_for_status()
        title_match = fullmatch(r"(?is).*?<title[^>]*>(.*?)</title>.*", response.text)
        if title_match is None:
            raise OSError("Google Drive did not return a folder title for this public link")
        title = unescape(re.sub(r"<[^>]+>", "", title_match.group(1))).strip()
        title = re.sub(r"\s+-\s+Google Drive$", "", title, flags=re.IGNORECASE).strip()
        if not title:
            raise OSError("Google Drive returned an empty folder name")
        return title
    finally:
        response.close()


def _download_google_drive_entry(
        file_id: str,
        output_path: Path,
        item: JsonObject,
) -> Path:
    """Download one public Google Drive file using gdown into a unique staging path."""

    parameters = inspect.signature(gdown.download).parameters
    output: str = str(output_path) if output_path.suffix else f"{output_path.parent}{os.sep}"

    kwargs: JsonObject = {
        "id": file_id,
        "output": output,
        "quiet": True,
        # The job only accepts public links; do not silently use an unrelated server login.
        "use_cookies": False,
    }
    if "resume" in parameters:
        kwargs["resume"] = True

    if "progress" in parameters:
        def report_download(downloaded: int, total: int | None) -> None:
            item["download_transfer"] = max(0, int(downloaded or 0))
            if total is not None:
                item["download_total"] = max(0, int(total))
                item["total"] = max(int(item.get("total") or 0), int(total))
                item["size"] = max(int(item.get("size") or 0), int(total))
            item["message"] = "Downloading file"

        kwargs["progress"] = report_download

    # The listing already provides the destination name. A file-like writer
    # allows a hard byte check even on gdown versions without progress hooks.
    with output_path.open("wb", buffering=0) as destination:
        kwargs["output"] = GuardedWriter(destination)
        result = gdown.download(**kwargs)
    if not result:
        raise OSError("Google Drive did not produce a downloadable file")

    actual_path = Path(result) if isinstance(result, (str, os.PathLike)) else output_path
    if not actual_path.is_file():
        if output_path.is_file():
            actual_path = output_path
        else:
            raise OSError("Google Drive download ended without producing a complete file")

    actual_size = actual_path.stat().st_size
    expected_size = max(0, int(item.get("download_total") or 0))
    if expected_size > 0 and actual_size != expected_size:
        raise OSError(f"Google Drive download was incomplete ({actual_size} of {expected_size} bytes)")

    item["download_transfer"] = actual_size
    item["download_total"] = actual_size
    item["total"] = actual_size
    item["size"] = actual_size
    return actual_path



async def list_google_drive_folder(link: str) -> tuple[str, list[tuple[str, tuple[str, ...]]]]:
    """Inspect public metadata only; gdown's path is relative to the folder root."""
    folder_match = re.search(r"/drive/folders/([A-Za-z0-9_-]+)", urlparse(link).path)
    if not is_google_drive_folder_url(link) or not folder_match:
        raise ValueError("Invalid Google Drive folder URL")

    entries = await to_thread(
        gdown.download_folder,
        url=link,
        quiet=True,
        skip_download=True,
        use_cookies=False,
    )
    if not isinstance(entries, list):
        raise OSError("Google Drive did not return a folder file listing")
    root_name = safe_torrent_component(await to_thread(_public_google_drive_folder_title, link))
    descriptors = []
    for entry in entries:
        file_id = str(getattr(entry, "id", "") or "")
        raw_path = str(getattr(entry, "path", "") or "").replace(os.sep, "/")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", file_id):
            raise OSError("Google Drive returned an invalid file ID")
        parts = tuple(safe_torrent_component(part) for part in torrent_relative_parts(raw_path))
        descriptors.append((file_id, parts))
    return root_name, descriptors


async def preview_google_drive_folder(link: str) -> JsonObject:
    """List selectable files without downloading payloads or creating directories."""
    root_name, descriptors = await list_google_drive_folder(link)
    return {
        "name": root_name,
        "source_type": "google-drive-folder",
        "files": [
            {"index": index, "drive_id": file_id, "path": "/".join(parts),
             "relative_path": "/".join(parts), "name": parts[-1], "size": 0, "size_known": False}
            for index, (file_id, parts) in enumerate(descriptors)
        ],
    }


def select_google_drive_entries(entries: list[tuple[str, tuple[str, ...]]],
                                selected: dict[int, tuple[str, str]] | None):
    """Keep preview indexes stable and reject removed or ambiguous selections."""
    if selected is None:
        return [(index, file_id, parts) for index, (file_id, parts) in enumerate(entries)]
    by_identity = {}
    for file_id, parts in entries:
        by_identity.setdefault((file_id, "/".join(parts)), []).append(parts)
    result = []
    for index, identity in sorted(selected.items()):
        matches = by_identity.get(identity, [])
        if len(matches) != 1:
            raise ValueError("A selected Google Drive file changed or is no longer available; inspect the folder again")
        result.append((index, identity[0], matches[0]))
    return result


async def download_google_drive_folder(file: File, link: str, *, group_id: str | None = None, selected_files: dict[int, tuple[str, str]] | None = None) -> AsyncGenerator[Progress]:
    """Admit each public Drive file independently using the global disk scheduler."""

    group_id = group_id or new_group_id()

    from core.transfer import file_upload

    storage = Discord

    base_directory: Directory | None = await Directory.get(file.username, did=file.directory_id)
    if base_directory is None or base_directory.id is None:
        raise ValueError("The destination directory no longer exists")
    ensure_group_parent(
        group_id, username=file.username, source_type="google_drive_folder",
        name=file.name or "Google Drive folder",
        destination_directory=str(base_directory.path),
    )

    temp_dir: Path = (staging_root(TRANSFER_PATH / file.username / "google-drive-folder") / uuid4().hex).resolve()
    temp_dir.mkdir(parents=True, exist_ok=True)
    progress = Progress(file.name or "Google Drive folder", "Discovering folder contents", 0)
    progress.ingestion_type = "google_drive_folder"
    progress.download_active = True
    items: list[JsonObject] = []
    work_items: list[tuple[int, str, tuple[str, ...], Directory, JsonObject]] = []
    download_workers: list[Task[None]] = []
    root_name = ""

    def refresh_snapshot(message: str | None = None) -> None:
        """Update backend-visible job and per-file progress from worker snapshots."""

        sample_at = monotonic()
        total_bytes = sum(max(0, int(item.get("total") or item.get("size") or 0)) for item in items)
        download_bytes = 0
        upload_bytes = 0
        known_download_total = 0
        known_upload_total = total_bytes

        for item in items:
            sync_group_file_task(item)
            size = max(0, int(item.get("total") or item.get("size") or 0))
            status = str(item.get("status") or "queued")

            # gdown versions without a progress callback still write to a staging
            # file before atomically publishing the finished destination. Observe
            # those staged bytes so progress stays backend-driven on every version.
            if status == "downloading":
                staging_value = str(item.get("_staging_dir") or "")
                if staging_value:
                    staging_path = Path(staging_value)
                    try:
                        staged_bytes = sum(
                            candidate.stat().st_size
                            for candidate in staging_path.rglob("*")
                            if candidate.is_file()
                        )
                    except OSError:
                        staged_bytes = 0
                    item["download_transfer"] = max(
                        int(item.get("download_transfer") or 0),
                        staged_bytes,
                    )

            downloaded = max(0, int(item.get("download_transfer") or 0))
            uploaded = max(0, int(item.get("upload_transfer") or 0))
            if status in {"waiting_upload", "uploading", "completed"}:
                downloaded = max(downloaded, size)
            if status == "completed":
                uploaded = size
            item["download_transfer"] = downloaded
            item["upload_transfer"] = uploaded

            for phase, counter, phase_total in (
                ("download", downloaded, max(0, int(item.get("download_total") or 0))),
                ("upload", uploaded, max(0, int(item.get("upload_total") or 0))),
            ):
                phase_active = (
                    status == "downloading" if phase == "download" else status == "uploading"
                )
                
                rate_state, speed, eta = sample_transfer_rate(
                    item.get(f"_{phase}_rate"), counter, phase_total, sample_at,
                    active=phase_active,
                    initial_speed=float(item.get(f"{phase}_speed") or 0),
                )
                item[f"_{phase}_rate"] = rate_state
                item[f"{phase}_speed"] = speed
                item[f"{phase}_eta"] = eta

            download_bytes += min(size, downloaded) if size > 0 else downloaded
            upload_bytes += min(size, uploaded) if size > 0 else uploaded
            known_download_total += max(0, int(item.get("download_total") or 0))

        aggregate_download_speed = sum(
            max(0.0, float(item.get("download_speed") or 0))
            for item in items
        )
        aggregate_upload_speed = sum(
            max(0.0, float(item.get("upload_speed") or 0))
            for item in items
        )

        progress.name = root_name or progress.name
        progress.ingestion_type = "google_drive_folder"
        progress.download_active = any(item.get("status") == "downloading" for item in items)
        progress.download_transfer = download_bytes
        progress.download_total = known_download_total
        progress.download_speed = aggregate_download_speed
        download_remaining = max(0, known_download_total - download_bytes)
        progress.download_eta = (
            download_remaining / aggregate_download_speed
            if download_remaining > 0 and aggregate_download_speed > 0
            else None
        )
        progress.transfer = upload_bytes
        progress.total = known_upload_total
        progress.upload_speed = aggregate_upload_speed
        upload_remaining = max(0, known_upload_total - upload_bytes)
        progress.upload_eta = (
            upload_remaining / aggregate_upload_speed
            if upload_remaining > 0 and aggregate_upload_speed > 0
            else None
        )
        progress.torrent_items = [
            {key: value for key, value in item.items() if not key.startswith("_")}
            for item in items
        ]
        progress.file_counts = {
            "discovered": len(items),
            "pending": sum(item.get("status") in {"queued", "pending", "available", "waiting_slot"} for item in items),
            "waiting_slot": sum(item.get("status") == "waiting_slot" for item in items),
            "downloading": sum(item.get("status") == "downloading" for item in items),
            "downloaded": sum(item.get("status") in {"downloaded", "waiting_upload", "uploading", "completed"} for item in items),
            "waiting_upload": sum(item.get("status") == "waiting_upload" for item in items),
            "uploading": sum(item.get("status") == "uploading" for item in items),
            "completed": sum(item.get("status") == "completed" for item in items),
            "failed": sum(item.get("status") == "error" for item in items),
            "cancelled": sum(item.get("status") in {"cancelled", "skipped"} for item in items),
        }
        if message:
            progress.message = message

    async def download_worker(entry) -> None:
        from core.ingestion.space_estimate import _drive_size

        index, file_id, relative_parts, target_directory, item = entry
        try:
            relative_path = "/".join((root_name, *relative_parts))
            item.update(status="connecting", message="Preparing download")
            size = await probe_size(_drive_size, "https://drive.google.com/open?id=" + file_id)
            if size is not None:
                item.update(size=size, total=size, download_total=size, upload_total=size)
            task_id = str(item.get("_task_id") or member_ticket_id(group_id, index))
            staging_dir = staging_root(temp_dir / "payload" / task_id)
            async with group_file_slot(
                group_id, item, file.username, size,
                shared_unknown=True, source_type="google_drive_folder",
                destination_directory=str(target_directory.path), root=staging_dir,
                source_metadata={"drive_id": file_id, "relative_path": relative_path},
            ):
                try:
                    staging_dir.mkdir(parents=True, exist_ok=True)
                    proposed_path = staging_dir / relative_parts[-1]
                    item["_staging_dir"] = str(staging_dir)
                    item["status"] = "downloading"
                    item["message"] = "Downloading file"

                    actual_path = await run_staging_thread(
                        _download_google_drive_entry,
                        file_id,
                        proposed_path,
                        item,
                    )
                    actual_size = actual_path.stat().st_size
                    actual_name = actual_path.name
                    relative_path = "/".join((root_name, *relative_parts[:-1], actual_name))
                    item.update({
                        "name": relative_path,
                        "path": relative_path,
                        "size": actual_size,
                        "total": actual_size,
                        "download_transfer": actual_size,
                        "download_total": actual_size,
                        "download_complete": True,
                        "download_speed": 0.0,
                        "download_eta": None,
                        "upload_transfer": 0,
                        "upload_total": actual_size,
                        "status": "uploading",
                        "message": "Download complete · uploading",
                    })

                    remote_file = File(
                        directory_id=cast("int", target_directory.id),
                        name=actual_name,
                        type=get_file_mime_type(actual_name),
                        size=actual_size,
                        modified_at=datetime.now(timezone.utc),
                        links=[],
                        username=file.username,
                    )
                    async with aclosing(
                        file_upload(
                            remote_file,
                            actual_path,
                            intermediate=True,
                            queue_slot_held=True,
                        )
                    ) as upload_stream:
                        async for upload_progress in upload_stream:
                            transferred = min(
                                actual_size,
                                max(0, int(upload_progress.transfer or 0)),
                            )
                            item.update({
                                "transfer": transferred,
                                "total": actual_size,
                                "size": actual_size,
                                "download_transfer": actual_size,
                                "download_total": actual_size,
                                "download_complete": True,
                                "upload_transfer": transferred,
                                "upload_total": actual_size,
                                "status": "uploading",
                                "message": (
                                    f"Uploading · {transferred * 100 / actual_size:.1f}%"
                                    if actual_size else "Uploading file"
                                ),
                            })
                            await sleep(0)

                    item["_finalizing"] = True
                    await remote_file.save(source_path=actual_path)
                    try:
                        from core.directory_metadata import schedule_directory_archive_refresh
                        await schedule_directory_archive_refresh(remote_file)
                    except Exception as metadata_error:
                        write_log(
                            "WARNING", Discord, "DIRECTORY PREVIEW", file.username,
                            f"Imported-source preview generation deferred for file_id={remote_file.id}: {type(metadata_error).__name__}",
                        )
                    # Match the database conflict-resolution name if a duplicate existed.
                    final_name = remote_file.name
                    if final_name != actual_name:
                        relative_path = "/".join((root_name, *relative_parts[:-1], final_name))
                        item["name"] = relative_path
                        item["path"] = relative_path

                    actual_path.unlink(missing_ok=True)
                    item.update({
                        "transfer": actual_size,
                        "total": actual_size,
                        "size": actual_size,
                        "download_transfer": actual_size,
                        "download_total": actual_size,
                        "download_complete": True,
                        "upload_transfer": actual_size,
                        "upload_total": actual_size,
                        "download_speed": 0.0,
                        "download_eta": None,
                        "upload_speed": 0.0,
                        "upload_eta": None,
                        "status": "completed",
                        "message": "Completed",
                    })
                    write_log(
                        "INFO",
                        storage,
                        "GOOGLE DRIVE",
                        file.username,
                        f"Imported folder file index={index} path={relative_path!r} size={actual_size}",
                    )
                finally:
                    rmtree(staging_dir, ignore_errors=True)
        except CancelledError:
            raise
        except Exception as error:
            item.update({
                "status": "error",
                "message": f"Download/upload failed: {sanitize_sensitive_urls(str(error))[:180]}",
            })
            write_log(
                "ERROR",
                storage,
                "GOOGLE DRIVE",
                file.username,
                f"Failed to import folder entry {item.get('path')}: {sanitize_sensitive_urls(str(error))}",
            )

    try:
        root_name, entries = await list_google_drive_folder(link)
        selected_entries = select_google_drive_entries(entries, selected_files)
        progress.name = root_name
        progress.message = "Creating directories"
        base_directory = cast("Directory", await Directory.get(file.username, did=file.directory_id))
        await ensure_torrent_directory(file.username, base_directory, (root_name,))

        for index, file_id, relative_parts in selected_entries:
            target_directory = await ensure_torrent_directory(
                file.username,
                base_directory,
                (root_name, *relative_parts[:-1]),
            )
            item = {
                "file_index": index,
                "name": "/".join((root_name, *relative_parts)),
                "path": "/".join((root_name, *relative_parts)),
                "size": 0,
                "total": 0,
                "transfer": 0,
                "download_transfer": 0,
                "download_total": 0,
                "download_speed": 0.0,
                "download_eta": None,
                "upload_transfer": 0,
                "upload_total": 0,
                "upload_speed": 0.0,
                "upload_eta": None,
                "download_complete": False,
                "status": "queued",
                "message": "Queued for download",
            }
            items.append(item)
            task_id = member_ticket_id(group_id, index)
            task_root = staging_root(temp_dir / "payload" / task_id)
            await register_group_file_task(
                group_id, item, username=file.username, source_type="google_drive_folder",
                destination_directory=str(target_directory.path), root=task_root,
                source_metadata={"drive_id": file_id, "relative_path": item["path"]},
            )
            work_items.append((index, file_id, relative_parts, target_directory, item))

        progress.torrent_items = [dict(item) for item in items]
        progress.message = "Downloading files" if selected_entries else "Google Drive folder import complete"
        if not selected_entries:
            refresh_snapshot("Google Drive folder import complete")
            yield progress
            return

        for work in work_items:
            download_workers.append(start_group_member(group_id, work[4], lambda work=work: download_worker(work)))

        while any(not worker.done() for worker in download_workers):
            downloading = any(item.get("status") == "downloading" for item in items)
            uploading = any(item.get("status") == "uploading" for item in items)
            waiting = any(item.get("status") == "waiting_slot" for item in items)
            if downloading and uploading:
                stage = "Downloading and uploading files"
            elif downloading:
                stage = "Downloading files"
            elif uploading:
                stage = "Uploading files"
            elif waiting:
                stage = "Waiting for transfer slot"
            else:
                stage = "Processing folder queue"
            refresh_snapshot(stage)
            yield progress
            await sleep(0.25)

        await gather(*download_workers, return_exceptions=True)
        failures = sum(item.get("status") == "error" for item in items)
        all_cancelled = all(item.get("status") in {"cancelled", "skipped"} for item in items)
        refresh_snapshot(
            f"Upload failed: {failures} of {len(items)} Google Drive folder files failed"
            if failures else "Upload cancelled" if all_cancelled else "Google Drive folder import complete"
        )
        yield progress
        write_log(
            "INFO" if not failures else "WARNING",
            storage,
            "GOOGLE DRIVE",
            file.username,
            f"Folder import finished for {root_name}: {len(items) - failures} succeeded, {failures} failed",
        )
    finally:
        await drain_group_members(download_workers)
        rmtree(temp_dir, ignore_errors=True)


async def download_torrent(
        file: File, link: str, selected_indices: set[int] | None = None,
        *, group_id: str | None = None,
) -> AsyncGenerator[Progress]:
    """Download selected torrent files through independent Upload Manager tasks."""
    if libtorrent is None:
        raise RuntimeError("Torrent downloading requires a server with libtorrent enabled")
    from core.torrent.tasks import download_torrent_tasks

    async for progress_value in download_torrent_tasks(
        file, link, selected_indices, group_id=group_id,
    ):
        yield progress_value
