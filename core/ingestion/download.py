"""Backward-compatible import path for link download helpers."""

from __future__ import annotations

from asyncio import Task, create_task, sleep, to_thread, shield, gather, CancelledError
from datetime import datetime, timezone
from email.message import Message
from pathlib import Path
from shutil import rmtree
import re
from traceback import format_exc
from typing import cast
from collections.abc import AsyncGenerator
from contextlib import aclosing, asynccontextmanager
from urllib.parse import parse_qs, unquote, urljoin, urlparse, ParseResult
from uuid import uuid4

from requests import Response
from core.ingestion.public_http import get

from backend.database.models import File
from core.config import IS_ANDROID, TRANSFER_PATH
from core.discord_storage import Discord
from core.utils import get_file_mime_type, sanitize_sensitive_urls, write_log
from core.runtime.binaries import get_ffmpeg_path
from core.ingestion.sources import (
    download_torrent,
    ProcessedDownloadProgress,
    download_youtube_file,
    update_progress_name,
    safe_filename,
    download_google_drive_file,
    stream_response
)
from core.utils.env import GOOGLE_API_KEY
from core.transfers.progress import Progress
from core.ingestion.queue import (
    upload_manager, staging_root, stop_staging, run_staging_thread,
    drain_task, require_staging_size, guard_reserved_space, _active_leases,
)
from core.ingestion.task_models import FileTaskStatus, TERMINAL_TASK_STATUSES
from core.media_process import media_operation, run_blocking_drained


_MEDIAFIRE_HOSTS = {"mediafire.com", "www.mediafire.com"}
_MEDIAFIRE_QUICK_KEY = re.compile(r"^[A-Za-z0-9]{8,32}$")
_MEDIAFIRE_DIRECT_HOST = re.compile(r"^download[0-9]+\\.mediafire\\.com$", re.IGNORECASE)
_MEDIAFIRE_LINK_PATTERN = re.compile(
    r"""(?:href|data-scrambled-url)\\s*=\\s*["']([^"']+)["']""", re.IGNORECASE,
)


def _is_mediafire_share_url(url: str) -> bool:
    parsed = urlparse(url)
    return (parsed.scheme in {"http", "https"}
            and (parsed.hostname or "").lower().removeprefix("www.") == "mediafire.com"
            and bool(re.match(r"^/(?:file|view|download)/", parsed.path, re.IGNORECASE)))


def _resolve_mediafire_download_url(url: str) -> tuple[str, Response]:
    """Resolve a public MediaFire share page to its provider-issued file URL.

    All requests use the public-address-pinned transport. The resolver does not
    bypass login, CAPTCHA, private-file or network restrictions.
    """
    from html import unescape
    from core.ingestion.public_http import validate_public_url

    page = get(
        url,
        stream=False,
        allow_redirects=True,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
        timeout=(20, 30),
    )
    try:
        if page.status_code == 403:
            raise OSError(
                "MediaFire refused the public share page with HTTP 403. "
                "The file may require a signed-in session, CAPTCHA, or access from an allowed network."
            )
        page.raise_for_status()
        if urlparse(page.url).hostname not in _MEDIAFIRE_HOSTS:
            raise ValueError("MediaFire share page redirected outside the MediaFire website")

        html = page.text
        candidates: list[str] = []
        # MediaFire currently renders the signed file URL as the download button
        # href or its data-scrambled-url attribute. Read only those attributes.
        for match in _MEDIAFIRE_LINK_PATTERN.finditer(html):
            raw = unescape(match.group(1)).replace("\\/", "/").strip()
            if "mediafire.com" not in raw.lower():
                continue
            candidate = urljoin(page.url, raw)
            parsed = urlparse(candidate)
            if (parsed.scheme in {"http", "https"} and parsed.hostname
                    and _MEDIAFIRE_DIRECT_HOST.fullmatch(parsed.hostname.lower())):
                candidates.append(candidate)
        if not candidates:
            raise OSError(
                "MediaFire did not provide a public direct-download URL. "
                "The link may be private, expired, CAPTCHA-protected, or blocked for this server."
            )
        direct_url = candidates[0]
        validate_public_url(direct_url)
    finally:
        page.close()

    response = get(
        direct_url,
        stream=True,
        allow_redirects=True,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "*/*",
            "Accept-Encoding": "identity",
            "Referer": url,
        },
        timeout=(30, 60),
    )
    final_host = (urlparse(response.url).hostname or "").lower()
    if response.status_code == 403:
        response.close()
        raise OSError(
            "MediaFire issued a download URL but its download host returned HTTP 403. "
            "The temporary link may have expired or the server network may be blocked."
        )
    if not response.ok:
        status, reason = response.status_code, response.reason or "Request rejected"
        response.close()
        raise OSError(f"MediaFire download host returned HTTP {status} {reason}")
    if not (_MEDIAFIRE_DIRECT_HOST.fullmatch(final_host) or final_host in _MEDIAFIRE_HOSTS):
        response.close()
        raise ValueError("MediaFire download redirected outside the MediaFire delivery network")
    return direct_url, response


@asynccontextmanager
async def _empty_upload_slot():
    """Reuse a caller-owned upload slot without admitting or releasing another lease."""
    yield


async def download_processed_link(file: File, link: str, selected_torrent_files: set[int] | None = None, *, playlist_metrics: bool = False, queue_slot_held: bool = False, staging_directory: Path | None = None) -> AsyncGenerator[Progress]:
    """Download and upload a YouTube media URL or a torrent magnet URI."""

    from core.transfer import file_upload

    parsed: ParseResult = urlparse(link)

    if parsed.scheme.lower() == "magnet":
        exact_topics: list[str | bytes] = parse_qs(parsed.query).get("xt", [])
        has_info_hash: bool = any(topic.lower().startswith(("urn:btih:", "urn:btmh:")) for topic in exact_topics)

        if not link.lower().startswith("magnet:?") or not has_info_hash:
            raise ValueError("Expected a valid torrent magnet URI with an xt info-hash topic")

        async for progress_value in download_torrent(file, link, selected_torrent_files):
            yield progress_value

        return

    # A direct YouTube invocation still enters the same global scheduler. The
    # source routes that already own a file-task lease pass queue_slot_held=True.
    if not queue_slot_held:
        async with upload_manager.file_task_slot(
            label=file.name, username=file.username, size=None,
            shared_unknown=True, source_type="youtube",
        ):
            async for progress_value in download_processed_link(
                file, link, selected_torrent_files,
                playlist_metrics=playlist_metrics,
                queue_slot_held=True,
                staging_directory=staging_root(TRANSFER_PATH),
            ):
                yield progress_value
        return

    # Android's Chaquopy runtime is not a desktop Linux environment: it has
    # no apt-get, and the APK does not bundle the FFmpeg/FFprobe CLI tools.
    # The Android downloader therefore selects a single muxed YouTube format.
    ffmpeg_path: Path | None
    if IS_ANDROID:
        ffmpeg_path = None
        write_log(
            "INFO", Discord, "YOUTUBE", file.username,
            "Android import uses a muxed audio/video format because external FFmpeg is not available in the APK.",
        )
    else:
        ffmpeg_path = get_ffmpeg_path()

    temp_dir: Path = (
        staging_root(staging_directory) if staging_directory is not None
        else staging_root(TRANSFER_PATH / file.username / "yt-dlp") / uuid4().hex
    )
    temp_dir.mkdir(parents=True, exist_ok=True)
    download_progress: Progress = Progress(file.name, "Downloading Video", 0)
    audio_progress: Progress = Progress(file.name, "Downloading Audio", 0)
    merge_progress: Progress = Progress(file.name, "Merging Audio and Video", 0)
    progress_state: ProcessedDownloadProgress = ProcessedDownloadProgress(download_progress, audio_progress, merge_progress, download_progress)

    def source_snapshot() -> Progress:
        current = progress_state.current
        if not playlist_metrics:
            return current
        # Keep the aggregate network counter across video, audio and merge stages.
        # Copy values rather than changing the stage objects owned by yt-dlp.
        snapshot = Progress(current.name, current.message, 0)
        streams = {"video": progress_state.video, "audio": progress_state.audio}
        estimates = dict(progress_state.expected_streams)
        received = sum(max(0, int(p.download_transfer or 0)) for p in streams.values())
        known = bool(estimates) and all(value > 0 for value in estimates.values())
        total = sum(max(estimates.get(key, 0), p.download_transfer) for key, p in streams.items()) if known else 0
        snapshot.download_transfer = received
        snapshot.download_total = total
        # If a separate audio stream has no estimate yet, still expose the
        # current stage's real denominator for the individual video row.
        snapshot.transfer = current.download_transfer
        snapshot.total = current.download_total
        snapshot.download_active = current is not progress_state.merge and current.download_active
        snapshot.download_speed = current.download_speed if snapshot.download_active else 0.0
        snapshot.download_eta = ((total - received) / snapshot.download_speed
                                 if total > received and snapshot.download_speed > 0 else current.download_eta if not total else None)
        return snapshot

    download_task: Task[None] | None = None
    try:
        # The Upload Manager disk lease is already held by this task. Acquire
        # process RAM second, immediately before yt-dlp/FFmpeg allocates native
        # and Python media-processing buffers. Release it before Discord upload.
        async with media_operation(
            category="youtube_media_processing",
            reservation_bytes=128 * 1024 * 1024,
            priority=50,
        ):
            download_task = create_task(run_staging_thread(download_youtube_file, link, temp_dir, ffmpeg_path, file, progress_state))
            try:
                while not download_task.done():
                    yield source_snapshot()
                    await sleep(0.1)
                await shield(download_task)
            finally:
                if download_task is not None and not download_task.done():
                    stop_staging()
                    await drain_task(download_task)

        files: list[Path] = [path for path in temp_dir.iterdir() if path.is_file()]
        if not files:
            raise OSError("YouTube download produced no file")

        output: Path = max(files, key=lambda path: path.stat().st_size)
        # yt-dlp/FFmpeg writes natively rather than through GuardedWriter. The
        # download hooks reserve the stream/merge peak; verify the complete
        # generated workspace still fits before beginning the Discord upload.
        guard_reserved_space()
        update_progress_name(file, output.name, progress_state)
        file.size = output.stat().st_size
        file.type = get_file_mime_type(file.name)
        file.modified_at = datetime.now(timezone.utc)
        if playlist_metrics:
            ready = Progress(file.name, "Waiting to upload", file.size)
            ready.download_transfer = ready.download_total = file.size
            ready.transfer = file.size
            yield ready
        else:
            yield progress_state.current

        async for progress_value in file_upload(
            file, output, intermediate=True, queue_slot_held=queue_slot_held,
        ):
            yield progress_value

    finally:
        if download_task is not None and not download_task.done():
            stop_staging()
            await drain_task(download_task)
        rmtree(temp_dir, ignore_errors=True)


async def download_unprocessed_link(
        file: File,
        link: str,
        initial_response: Response | None = None,
        referer: str | None = None,
        *, verify_reserved_size: bool = False,
        queue_slot_held: bool = False,
        staging_directory: Path | None = None,
) -> AsyncGenerator[Progress]:
    """Download a direct HTTP(S)/Google Drive file and upload its growing data under one transfer slot."""

    storage = Discord

    parsed = urlparse(link)

    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Expected a valid HTTP(S) download URL")

    is_google_drive: bool = parsed.hostname.lower().removeprefix("www.") == "drive.google.com"
    temp_dir: Path = (
        staging_root(staging_directory) if staging_directory is not None
        else staging_root(TRANSFER_PATH / file.username / "link-download") / uuid4().hex
    )
    temp_dir.mkdir(parents=True, exist_ok=True)
    download_task: Task[None] | None = None
    download_memory_reservation = None
    download_cancelled = False
    response: Response | None = initial_response
    task_id: str | None = None
    response_type: str | None = None
    request_headers = {"User-Agent": "Mozilla/5.0", "Accept-Encoding": "identity"}
    if referer:
        request_headers["Referer"] = referer

    output: Path | None = None
    total_size = max(0, int(file.size or 0))

    try:
        # Resolve the lightweight Drive metadata before queueing, but do not start
        # downloading the payload until an ingestion slot is actually acquired.
        if is_google_drive:
            file_id: str | None = None

            if "/file/d/" in parsed.path:
                file_id = parsed.path.split("/file/d/", 1)[1].split("/", 1)[0]

            if not file_id:
                file_id = parse_qs(parsed.query).get("id", [None])[0]

            if not file_id or not re.fullmatch(r"[A-Za-z0-9_-]+", file_id):
                raise ValueError("Could not determine a valid Google Drive file ID from the URL")

            metadata_response: Response = await to_thread(
                get,
                f"https://www.googleapis.com/drive/v3/files/{file_id}",
                params={"fields": "name,size", "key": GOOGLE_API_KEY},
                timeout=30,
            )

            try:
                if not metadata_response.ok:
                    raise OSError(f"Google Drive API error: {metadata_response.status_code}: {metadata_response.text}")
                metadata: dict[str, object] = cast("dict[str, object]", metadata_response.json())
            finally:
                metadata_response.close()

            if "size" not in metadata:
                raise OSError("Could not determine Google Drive file size")

            file.name = safe_filename(str(metadata.get("name") or file_id))
            total_size = max(0, int(metadata["size"]))
            output = temp_dir / file.name

        file.type = get_file_mime_type(file.name, file.type or "application/octet-stream") or "application/octet-stream"
        file.modified_at = datetime.now(timezone.utc)

        # A queued file must not download into an unmonitored staging file while
        # it waits for a global transfer slot. Publish that waiting state explicitly.
        progress = Progress(file.name, "Waiting for an available transfer slot", total_size)
        progress.download_active = False
        progress.download_total = total_size

        if not queue_slot_held:
            task_id = uuid4().hex
            task = await upload_manager.register_file_task(
                task_id=task_id, username=file.username, source_type="http",
                original_filename=file.name, estimated_size=total_size if total_size > 0 else None,
                peak_staging_requirement=total_size if total_size > 0 else None,
                root=temp_dir, shared_unknown=total_size <= 0, defer_admission=True,
            )
            await upload_manager.enqueue_file_task(
                task.task_id, estimated_size=total_size if total_size > 0 else None,
                peak_staging_requirement=total_size if total_size > 0 else None,
                root=temp_dir, shared_unknown=total_size <= 0, unknown_size=total_size <= 0,
            )
            write_log(
                "INFO", storage, "UPLOAD", file.username,
                f"Queued direct-link transfer name={file.name!r} "
                f"source_host={urlparse(link).hostname!r}; source download will start after a slot is acquired.",
            )
            yield progress

        slot_context = _empty_upload_slot() if queue_slot_held else upload_manager.admit_file_task(task_id)
        async with slot_context:
            if is_google_drive:
                if output is None:
                    raise RuntimeError("Google Drive download path was not initialized")
                if verify_reserved_size:
                    await require_staging_size(total_size)
                download_memory_reservation = await resource_manager.reserve(
                    2 * 1024 * 1024,
                    category="source_download_buffer",
                    priority=45,
                )
                output.touch()
                download_task = create_task(run_staging_thread(download_google_drive_file, link, output))
            else:
                # Distinguish connection setup from both queue waiting and active
                # byte transfer. This avoids displaying 0 B/s as if bytes were moving.
                progress.message = "Connecting to source"
                progress.download_active = False
                yield progress

                # Open the response only after this file owns a transfer slot. This
                # prevents remote hosts from sending bytes for files whose progress
                # cannot yet be sampled by upload_growing_file().
                if response is None:
                    if _is_mediafire_share_url(link):
                        _, response = await to_thread(_resolve_mediafire_download_url, link)
                    else:
                        response = await to_thread(
                            get,
                            link,
                            stream=True,
                            allow_redirects=True,
                            headers=request_headers,
                            timeout=(30, 60),
                        )

                if not response.ok:
                    remote_host = urlparse(response.url).hostname or parsed.hostname or "remote host"
                    status = response.status_code
                    reason = response.reason or "Request rejected"
                    if status == 403:
                        raise OSError(
                            f"Remote download host {remote_host} returned HTTP 403 Forbidden. "
                            "The host may require a valid download session or may reject requests "
                            "from this server's network."
                        )
                    raise OSError(f"Remote download host {remote_host} returned HTTP {status} {reason}.")

                disposition = Message()
                disposition["content-disposition"] = response.headers.get("Content-Disposition", "")
                header_name = disposition.get_filename()
                url_name = unquote(urlparse(response.url).path.rstrip("/").rsplit("/", 1)[-1])
                file.name = safe_filename(header_name or url_name or file.name)
                response_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip() or None
                file.type = get_file_mime_type(file.name, response_type or file.type or "application/octet-stream")

                if response_type == "text/html" and not header_name and Path(file.name).suffix.lower() not in {".html", ".htm"}:
                    raise ValueError("The URL returned an HTML page rather than a direct file download")

                try:
                    response_size = max(0, int(response.headers.get("Content-Length", "0")))
                except (TypeError, ValueError):
                    response_size = 0

                if verify_reserved_size:
                    raw_length = response.headers.get("Content-Length", "").strip()
                    exact_size = (int(raw_length) if response.status_code == 200
                                  and raw_length.isascii() and raw_length.isdecimal()
                                  and "chunked" not in response.headers.get("Transfer-Encoding", "").lower()
                                  and response.headers.get("Content-Encoding", "identity").strip().lower() == "identity"
                                  else None)
                    await require_staging_size(exact_size)
                    total_size = exact_size if exact_size is not None else 0
                else:
                    total_size = max(total_size, response_size)
                output = temp_dir / file.name
                output.touch()
                download_response = cast("Response", response)
                download_memory_reservation = await resource_manager.reserve(
                    2 * 1024 * 1024,
                    category="source_download_buffer",
                    priority=45,
                )
                download_task = create_task(
                    run_staging_thread(stream_response, download_response, output, link, extra_headers=request_headers)
                )

            if output is None or download_task is None:
                raise RuntimeError("Source download was not initialized")

            file.type = get_file_mime_type(
                file.name, response_type or file.type or "application/octet-stream"
            ) or "application/octet-stream"
            file.modified_at = datetime.now(timezone.utc)
            progress.name = file.name
            progress.total = total_size
            progress.message = "Downloading and uploading file"
            progress.download_active = True
            progress.download_total = total_size

            # Direct HTTP and Google Drive downloads use the same file-level
            # upload entry point as browser, local, folder and YouTube imports.
            # file_upload delegates chunk reads/sends to upload_growing_file, which
            # submits every ready part to Discord's single process-wide scheduler.
            from core.transfer import file_upload

            async with aclosing(file_upload(
                    file,
                    output,
                    upload_task=download_task,
                    intermediate=True,
                    track_download=True,
                    download_total=total_size,
                    queue_slot_held=True,
                    total_size=total_size,
                    download_from_path=True,
                    progress_state=progress,
            )) as upload_stream:
                async for progress_value in upload_stream:
                    yield progress_value

        if output is None:
            raise RuntimeError("Source download completed without an output path")

        file.size = output.stat().st_size
        original_type = file.type
        file.type = get_file_mime_type(file.name, response_type or file.type or "application/octet-stream")
        if file.description is None and file.type != original_type:
            from core.file_metadata import describe_local
            file.description = await describe_local(output, file.name, file.type, file.size)
            file.metadata_checked = True
        file.modified_at = datetime.now(timezone.utc)
        write_log(
            "INFO", storage, "UPLOAD", file.username,
            f"Direct-link original chunks uploaded name={file.name!r} size={file.size}.",
        )

    except (CancelledError, GeneratorExit):
        download_cancelled = True
        stop_staging()
        raise
    except Exception as error:
        write_log(
            "ERROR", storage, "UPLOAD", file.username,
            f"Remote download/upload failed name={file.name!r}: "
            f"{sanitize_sensitive_urls(str(error) + chr(10) + format_exc())}",
        )
        raise

    finally:
        if task_id is not None:
            task = upload_manager.get_file_task(task_id)
            if task is not None and task.status not in TERMINAL_TASK_STATUSES:
                await upload_manager.cancel_file_task(task_id, message="Direct HTTP transfer ended before completion")
        try:
            if response is not None:
                response.close()

            if download_task is not None:
                try:
                    await shield(download_task)
                except CancelledError:
                    stop_staging()
                    await drain_task(download_task)
                    raise
                except Exception:
                    pass
        finally:
            try:
                if download_memory_reservation is not None:
                    await shield(resource_manager.release(
                        download_memory_reservation, cancelled=download_cancelled,
                    ))
            finally:
                rmtree(temp_dir, ignore_errors=True)
